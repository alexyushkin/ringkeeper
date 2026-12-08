"""Any mailbox over IMAP and SMTP. The secret is JSON:

    {"preset": "zoho", "address": "me@example.com", "password": "...", "test_address": ""}

`preset` fills in the servers; "custom" gives them: imap_host, imap_port, imap_security ("ssl",
or "starttls" to switch to encryption after connecting), smtp_host, smtp_port, smtp_security.
Most providers want an app password here. A custom mailbox without smtp_host can't send: it
reads and saves drafts only. `name` is the sender's name on drafts and mail; `drafts_folder`
names the Drafts folder when the server doesn't mark it.

Microsoft: Exchange Online turned password sign-in off for IMAP, so a work or school
Microsoft 365 mailbox can't be read this way. The Microsoft account tile is the way in
(the form and the login error say so).

Reading runs and never marks mail as read. Saving a draft runs and is logged (it reaches
nobody), unless the connection holds drafts too. Moving a message and sending wait for
approval; many recipients at once and deleting need the name typed. Folders are found by their
role (\\Drafts, \\Sent, \\Trash), so any language works.

A connection set to Drafts only (its config's `drafts_only`) never sends: the sending tools
aren't offered, and are refused if called. Ringkeeper Connect's Email (IMAP) comes over that way.
"""

import email
import email.message
import email.policy
import email.utils
import imaplib
import json
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Annotated, Any, Literal, cast

import anyio.to_thread
from pydantic import Field

from ringkeeper import netpolicy
from ringkeeper.adapters import files, mail, mail_text, smtp
from ringkeeper.adapters.base import (
    JSON,
    Adapter,
    Target,
    ToolError,
    Undoer,
    draft,
    final,
    held,
    read,
    saves,
    saves_draft,
    shows,
)
from ringkeeper.adapters.gmail import (
    ADDRESS_PATTERN,
    attachment_file,
    attachment_text,
    attachment_view,
    attachments_of,
    fetched,
    header_of,
    text_of,
    thread_key,
    thread_messages,
    thread_uids,
)
from ringkeeper.adapters.mail_text import (
    AttachmentId,
    IncludeQuoted,
    ThreadBody,
    ThreadLimit,
    ThreadOffset,
)
from ringkeeper.adapters.paging import PAGE_CHARS, Offset, PageLimit
from ringkeeper.models import InstanceType

TIMEOUT = 30
IMAP_PORT = 993
STARTTLS_PORT = 143  # plain at first, then encrypted before signing in


@dataclass(frozen=True)
class Preset:
    imap: str
    smtp: str
    smtp_port: int = 465
    security: str = "ssl"
    help: str = ""


PRESETS = {
    "gmail": Preset("imap.gmail.com", "smtp.gmail.com",
                    help="Gmail wants an app password: myaccount.google.com/apppasswords."),
    "outlook": Preset("outlook.office365.com", "smtp.office365.com", 587, "starttls",
                      help="For Microsoft 365, use the Microsoft account tile instead: "
                      "Microsoft has turned password sign-in off for IMAP there, and is doing "
                      "the same for SMTP."),
    "zoho": Preset("imap.zoho.com", "smtp.zoho.com",
                   help="Zoho wants an app password if two-factor sign-in is on, and IMAP "
                   "turned on in Mail settings."),
    "yahoo": Preset("imap.mail.yahoo.com", "smtp.mail.yahoo.com",
                    help="Yahoo wants an app password: Account security > Generate app password."),
    "privateemail": Preset("mail.privateemail.com", "mail.privateemail.com",
                           help="Private Email (Namecheap) wants IMAP turned on first: in its "
                           "webmail, Settings > Connect third-party apps."),
}  # fmt: skip
DRAFTS_ONLY = "drafts_only"  # in a connection's config: it never sends
SENDS = frozenset({"send_email", "send_test_email"})
Folder = Annotated[str, Field(min_length=1, max_length=200, description="From list_folders.")]
Uid = Annotated[int, Field(ge=1, description="The message's uid, from search_messages.")]
Date = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD.")]
Term = Annotated[str | None, Field(max_length=200)]
Role = Literal["drafts", "sent", "trash"]
ROLES: dict[Role, str] = {"drafts": "\\Drafts", "sent": "\\Sent", "trash": "\\Trash"}
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def settings(value: str) -> JSON:
    """The stored JSON with its servers filled in; raises ToolError if it can't be used."""
    try:
        data: Any = json.loads(value)
    except ValueError:
        raise ToolError("this mailbox's secret isn't in the expected form") from None
    fields = cast(JSON, data) if isinstance(data, dict) else {}
    address = str(fields.get("address") or "").strip()
    preset = PRESETS.get(str(fields.get("preset") or "custom"))
    password = str(fields.get("password") or "")
    if preset is not None:  # an app password is often shown in groups, and pasted that way
        password = "".join(password.split())
    if not re.fullmatch(ADDRESS_PATTERN, address) or not password:
        raise ToolError("this mailbox needs an address and a password")
    imap_host = preset.imap if preset else str(fields.get("imap_host") or "").strip()
    smtp_host = preset.smtp if preset else str(fields.get("smtp_host") or "").strip()
    if not imap_host:
        raise ToolError("this mailbox needs its IMAP server")
    security = preset.security if preset else str(fields.get("smtp_security") or "ssl")
    imap_security = "ssl" if preset else str(fields.get("imap_security") or "ssl")
    if imap_security not in ("ssl", "starttls"):
        raise ToolError("this mailbox's IMAP encryption is ssl or starttls")
    starttls = imap_security == "starttls"
    port = preset.smtp_port if preset else fields.get("smtp_port") or None
    username = str(fields.get("username") or "").strip() or address
    sending = {"host": smtp_host, "port": port, "security": security, "username": username,
               "password": password, "from_address": address}  # fmt: skip
    return {
        **fields, "address": address, "password": password, "username": username,
        "imap_host": imap_host, "imap_security": imap_security,
        "imap_port": int(fields.get("imap_port") or (STARTTLS_PORT if starttls else IMAP_PORT)),
        # No sending server: it reads and saves drafts only.
        "smtp": smtp.settings(json.dumps(sending)) if smtp_host else None,
    }  # fmt: skip


def drafts_only(config: JSON) -> bool:
    """The connection is set never to send."""
    return bool(config.get(DRAFTS_ONLY))


def offers(config: JSON, tool: str) -> bool:
    """A Drafts only connection has no sending tools."""
    return not (tool in SENDS and drafts_only(config))


def secret_fragments(value: str) -> list[str]:
    try:
        return [str(settings(value)["password"])]
    except ToolError:
        return []


# Tests swap these for fakes; production talks to the server.
def imap_factory(host: str, port: int) -> imaplib.IMAP4:
    return imaplib.IMAP4_SSL(host, port, timeout=TIMEOUT)


def imap_starttls_factory(host: str, port: int) -> imaplib.IMAP4:
    """Plain at first, then encrypted (STARTTLS) before the password is sent."""
    conn = imaplib.IMAP4(host, port, timeout=TIMEOUT)
    try:
        conn.starttls(ssl.create_default_context())
    except (imaplib.IMAP4.error, ssl.SSLError, OSError):
        conn.shutdown()
        raise ToolError(
            f"{host} didn't switch to an encrypted connection, so the password wasn't sent. "
            "Use SSL (usually port 993)."
        ) from None
    return conn


def login_problem(fields: JSON) -> str:
    preset = PRESETS.get(str(fields.get("preset") or ""))
    extra = f" {preset.help}" if preset and preset.help else ""
    return f"{fields['imap_host']} didn't accept this address and password.{extra}"


def _imap(target: Target) -> tuple[imaplib.IMAP4, JSON]:
    fields = settings(target.secret.reveal())
    netpolicy.check_host(str(fields["imap_host"]))
    opener = imap_starttls_factory if fields["imap_security"] == "starttls" else imap_factory
    try:
        conn = opener(fields["imap_host"], fields["imap_port"])
    except socket.gaierror:
        raise ToolError(f"there's no server called {fields['imap_host']}") from None
    except OSError as error:
        raise ToolError(f"cannot reach {fields['imap_host']}: {type(error).__name__}") from None
    try:
        conn.login(fields["username"], fields["password"])
    except imaplib.IMAP4.error:
        conn.shutdown()
        raise ToolError(login_problem(fields)) from None
    return conn, fields


def _folders(conn: imaplib.IMAP4) -> list[tuple[str, list[str]]]:
    """(name as the server gives it, its flags) for every folder."""
    _, lines = conn.list()
    found: list[tuple[str, list[str]]] = []
    for line in lines:
        text = line.decode(errors="replace") if isinstance(line, bytes) else str(line)
        match = re.match(r'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$', text)
        if match:
            found.append((match["name"].strip(), match["flags"].split()))
    return found


def _by_role(conn: imaplib.IMAP4, role: Role) -> str | None:
    folders = _folders(conn)
    by_name = re.compile(rf'^"?(.*[/.])?{role}"?$', re.IGNORECASE)
    return next((n for n, flags in folders if ROLES[role] in flags), None) or next(
        (n for n, _ in folders if by_name.match(n)), None
    )


def _drafts(conn: imaplib.IMAP4, fields: JSON) -> str | None:
    """The Drafts folder: the one named in the settings, else the one the server marks."""
    named = str(fields.get("drafts_folder") or "").strip()
    if not named:
        return _by_role(conn, "drafts")
    for name, _flags in _folders(conn):
        if name.strip('"').casefold() == named.casefold():
            return name
    raise ToolError(f"there's no folder called {named} in this mailbox: fix its Drafts folder")


def sender(fields: JSON) -> str:
    """From: the sender's name, if set, and the address."""
    name = str(fields.get("name") or "").strip()
    return (
        email.utils.formataddr((name, str(fields["address"]))) if name else str(fields["address"])
    )


def _quoted(name: str) -> str:
    return name if name.startswith('"') else '"' + name.replace('"', '\\"') + '"'


def _select(conn: imaplib.IMAP4, folder: str, *, write: bool = False) -> None:
    status, _ = conn.select(_quoted(folder), readonly=not write)
    if status != "OK":
        raise ToolError(f"couldn't open the folder {folder}")


def _blocking(fn: Callable[[], JSON]) -> Any:
    return anyio.to_thread.run_sync(fn)


def _session(target: Target, work: Callable[[imaplib.IMAP4, JSON], JSON]) -> Any:
    def run() -> JSON:
        conn, fields = _imap(target)
        try:
            return work(conn, fields)
        finally:
            conn.logout()

    return _blocking(run)


async def probe(target: Target) -> str:
    """Sign in to both servers and open the inbox (the Test button). Sends nothing."""

    def work(conn: imaplib.IMAP4, fields: JSON) -> JSON:
        _select(conn, "INBOX")
        return fields

    fields = await _session(target, work)
    if drafts_only(target.config):
        return (
            f"Connected to {fields['address']}: reading works. It's set to Drafts only, so it "
            "never sends."
        )
    if fields["smtp"] is None:
        return (
            f"Connected to {fields['address']}: reading works. It has no sending server, so it "
            "reads and saves drafts only."
        )

    def check_sending() -> JSON:
        smtp.with_server(fields["smtp"], lambda _s: None, "cannot reach the sending server")
        return {}

    await _blocking(check_sending)
    return f"Connected to {fields['address']}: reading and sending both work."


def _term(value: str) -> str:
    return '"' + " ".join(value.split()).replace("\\", "\\\\").replace('"', '\\"') + '"'


def criteria(
    conn: imaplib.IMAP4, text: str | None, sender: str | None, subject: str | None,
    since: str | None, unread: bool,
) -> tuple[list[str], bool]:  # fmt: skip
    """IMAP SEARCH words, and whether one goes as a literal (it isn't plain ASCII)."""
    found: list[str] = ["UNSEEN"] if unread else []
    if since:
        year, month, day = since.split("-")
        found += ["SINCE", f"{int(day)}-{MONTHS[int(month) - 1]}-{year}"]
    terms = [(k, v) for k, v in (("TEXT", text), ("FROM", sender), ("SUBJECT", subject)) if v]
    wide = [(key, value) for key, value in terms if not value.isascii()]
    if len(wide) > 1:
        raise ToolError("search one field at a time when it isn't in plain English letters")
    for key, value in terms:
        if value.isascii():
            found += [key, _term(value)]
    if wide:
        setattr(conn, "literal", wide[0][1].encode())  # noqa: B010 (sent as a literal: any text)
        found.append(wide[0][0])
    return found or ["ALL"], bool(wide)


@read
async def list_folders(target: Target) -> JSON:
    """The mailbox's folders, and which ones hold drafts, sent mail and the trash."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        roles = {role: (_by_role(conn, role) or "").strip('"') or None for role in ROLES}
        return {"folders": [name.strip('"') for name, _ in _folders(conn)], **roles}

    return await _session(target, work)


@read
async def search_messages(
    target: Target,
    text: Term = None,
    sender: Term = None,
    subject: Term = None,
    since: Date | None = None,
    unread: bool = False,
    folder: Folder = "INBOX",
    limit: Annotated[int, Field(ge=1, le=50)] = 20,
) -> JSON:
    """Find messages; newest first (uid, from, to, subject, date). Doesn't mark them read."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder)
        words, wide = criteria(conn, text, sender, subject, since, unread)
        status, data = conn.uid("SEARCH", *(("CHARSET", "UTF-8") if wide else ()), *words)
        if status != "OK":
            raise ToolError("the server couldn't run that search")
        found: list[JSON] = []
        for uid in (data[0] or b"").split()[-limit:][::-1]:
            _, parts = conn.uid(
                "FETCH", uid.decode(), "(BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])"
            )
            headers = email.message_from_bytes(fetched(parts) or b"", policy=email.policy.default)
            found.append(
                {"uid": int(uid)}
                | {k: header_of(headers, k.title()) for k in ("from", "to", "subject", "date")}
            )
        return {"messages": found}

    return await _session(target, work)


def _open(conn: imaplib.IMAP4, uid: int, folder: str) -> email.message.EmailMessage:
    status, parts = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    raw = fetched(parts) if status == "OK" else None
    if raw is None:
        raise ToolError(f"no message with uid {uid} in {folder}")
    return email.message_from_bytes(raw, policy=email.policy.default)


@read
async def get_message(
    target: Target,
    uid: Uid,
    folder: Folder = "INBOX",
    offset: Offset = 0,
    limit: PageLimit = PAGE_CHARS,
    include_quoted: IncludeQuoted = False,
) -> JSON:
    """Read one message: headers, its whole text and its attachments. Doesn't mark it read. A
    long message comes in parts: total_chars says how long, next_offset where the next part
    starts. Earlier messages a reply quotes are in `quoted` (include_quoted puts them in the
    body). read_attachment reads an attachment."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder)
        message = _open(conn, uid, folder)
        return {
            "uid": uid,
            **{k: header_of(message, k.title()) for k in ("from", "to", "cc", "subject", "date")},
            "message_id": header_of(message, "Message-ID"),
            **mail_text.body_fields(text_of(message), offset, limit, include_quoted),
            "attachments": attachments_of(message),
        }

    return await _session(target, work)


@read
async def read_attachment(
    target: Target,
    uid: Uid,
    attachment_id: AttachmentId,
    folder: Folder = "INBOX",
    pages: files.Pages = None,
    inside: files.Inside = None,
    offset: Offset = 0,
    limit: PageLimit = PAGE_CHARS,
) -> JSON:
    """Read one attachment's text: PDF, Word, Excel, PowerPoint, CSV, text, an attached email or
    a .zip (`inside` reads a file in it), and pictures where OCR is installed. A long file
    starts with its outline: read on with pages=. view_attachment shows a page as an image."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder)
        message = _open(conn, uid, folder)
        return attachment_text(message, attachment_id, offset, limit, pages, inside)

    return await _session(target, work)


@shows
async def view_attachment(
    target: Target,
    uid: Uid,
    attachment_id: AttachmentId,
    folder: Folder = "INBOX",
    page: files.PageNumber = 1,
    picture: files.PictureNumber = None,
    inside: files.Inside = None,
) -> JSON:
    """Look at one page of an attached PDF, or a picture (attached, or on a slide or in a Word
    document), as an image: better than its text for a table, a chart or a scan."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder)
        message = _open(conn, uid, folder)
        return attachment_view(message, attachment_id, page, picture, inside)

    return await _session(target, work)


@saves
async def save_attachment(
    target: Target,
    uid: Uid,
    attachment_id: AttachmentId,
    folder: Folder = "INBOX",
    inside: files.Inside = None,
) -> JSON:
    """Save a copy of an attachment in the project's folder (attachments/), to work on it there.
    Answers its path. Nothing changes in the mailbox."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder)
        name, data = attachment_file(_open(conn, uid, folder), attachment_id, inside)
        return {"name": name, "data": data}

    found = await _session(target, work)
    return await files.save(target.project, str(found["name"]), cast(bytes, found["data"]))


@read
async def get_thread(
    target: Target,
    uid: Uid,
    folder: Folder = "INBOX",
    offset: ThreadOffset = 0,
    limit: ThreadLimit = 20,
    body_chars: ThreadBody = mail_text.THREAD_BODY_CHARS,
) -> JSON:
    """Read the conversation a message belongs to, oldest message first. Each message shows the
    start of its text, with total_chars: get_message reads the rest of a long one. Only
    messages in this folder are found."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder)
        uids = thread_uids(conn, thread_key(_open(conn, uid, folder)))
        return thread_messages(conn, uids, offset, limit, body_chars)

    return await _session(target, work)


ReplyTo = Annotated[
    str | None, Field(description="message_id of the message this answers.", max_length=998)
]
References = Annotated[
    list[Annotated[str, Field(pattern=r"^<[^<>\s]+@[^<>\s]+>$")]] | None,
    Field(description="The Message-IDs of the earlier emails in the conversation.", max_length=50),
]


@saves_draft
async def create_draft(
    target: Target,
    to: mail.Recipients,
    subject: mail.Subject,
    body: mail.Body,
    cc: mail.MoreRecipients = None,
    in_reply_to: ReplyTo = None,
    bcc: mail.MoreRecipients = None,
    references: References = None,
) -> JSON:
    """Save an email as a draft for the user to check and send. Nothing is sent. To answer a
    message, draft_reply fills in who it goes to, the subject, the quote and the threading."""

    def work(conn: imaplib.IMAP4, fields: JSON) -> JSON:
        message = mail.message(
            sender(fields), to, subject, body, cc=cc, bcc=bcc, in_reply_to=in_reply_to,
            references=references,
        )  # fmt: skip
        drafts = _save_draft(conn, fields, message)
        return {
            "saved": "draft", "to": to, "subject": subject, "folder": drafts,
            "message_id": message["Message-ID"],
        }  # fmt: skip

    return await _session(target, work)


def _save_draft(conn: imaplib.IMAP4, fields: JSON, message: email.message.EmailMessage) -> str:
    """Into the Drafts folder, marked as a draft and as read. Returns the folder."""
    drafts = _drafts(conn, fields)
    if drafts is None:
        raise ToolError("this mailbox has no drafts folder over IMAP")
    message["Message-ID"] = email.utils.make_msgid(domain=str(fields["address"]).split("@")[-1])
    status, _ = conn.append(
        _quoted(drafts), "(\\Draft \\Seen)", imaplib.Time2Internaldate(time.time()),
        message.as_bytes(),
    )  # fmt: skip
    if status != "OK":
        raise ToolError("the server didn't save the draft")
    return drafts


QUOTED_CHARS = 50_000  # the earlier message quoted in a reply, at most


@saves_draft
async def draft_reply(
    target: Target,
    uid: Uid,
    body: mail.Body,
    folder: Folder = "INBOX",
    reply_all: Annotated[
        bool, Field(description="Also reply to everyone else it went to (not this mailbox).")
    ] = False,
    cc: mail.MoreRecipients = None,
) -> JSON:
    """Write a reply to a message and save it as a draft for the user to check and send.
    Nothing is sent. It fills in the reply itself: who it goes to (the Reply-To or the sender;
    with reply_all the others too, leaving out this mailbox), "Re: " once, the headers that
    keep it in the conversation, and the earlier message quoted below `body`."""

    def work(conn: imaplib.IMAP4, fields: JSON) -> JSON:
        _select(conn, folder)
        earlier = _open(conn, uid, folder)
        own = str(fields["address"]).casefold()
        seen: set[str] = set()

        def take(*headers: str) -> list[str]:
            found: list[str] = []
            for name, address in email.utils.getaddresses([header_of(earlier, h) for h in headers]):
                key = address.casefold()
                if not re.fullmatch(ADDRESS_PATTERN, address) or key == own or key in seen:
                    continue
                seen.add(key)
                found.append(email.utils.formataddr((name, address)) if name else address)
            return found

        primary = "Reply-To" if header_of(earlier, "Reply-To") else "From"
        to = take(primary)
        mine = not to and own in header_of(earlier, primary).casefold()
        if mine:  # answering this mailbox's own message: to the people it went to
            to = take("To")
        elif reply_all:
            to += take("To")
        if not to:
            raise ToolError("couldn't tell who to reply to: the message has no usable sender")
        copied = [*(take("Cc") if reply_all else []), *take_more(cc or [], seen, own)]
        message_id = header_of(earlier, "Message-ID").strip()
        chain = mail.reply_references(
            mail.message_ids(header_of(earlier, "References")),
            mail.message_ids(header_of(earlier, "In-Reply-To")),
            message_id,
        )
        who = email.utils.getaddresses([header_of(earlier, "From")])
        name, address = who[0] if who else ("", "")
        try:
            when = email.utils.parsedate_to_datetime(header_of(earlier, "Date")).astimezone()
        except (TypeError, ValueError):
            when = None
        text = text_of(earlier)
        cut = len(text) > QUOTED_CHARS
        quote = text[:QUOTED_CHARS] + (
            "\n[The rest of the earlier message isn't included here.]" if cut else ""
        )
        subject = mail.reply_subject(header_of(earlier, "Subject"))
        text = mail.reply_text(body, name or address or "Someone", when, quote)
        message = mail.message(
            sender(fields), to, subject, text,
            cc=copied or None, in_reply_to=message_id if message_id in chain else None,
            references=chain[:-1] if message_id in chain else chain,
        )  # fmt: skip
        drafts = _save_draft(conn, fields, message)
        return {
            "saved": "draft", "to": to, "cc": copied, "subject": subject, "folder": drafts,
            "message_id": message["Message-ID"], "replying_to": {"uid": uid, "folder": folder},
        }  # fmt: skip

    return await _session(target, work)


def take_more(extra: list[str], seen: set[str], own: str) -> list[str]:
    """More people to copy, without repeats or this mailbox."""
    found: list[str] = []
    for address in extra:
        key = address.casefold()
        if key != own and key not in seen:
            seen.add(key)
            found.append(address)
    return found


DRAFT_FIELDS = "(FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT TO CC DATE MESSAGE-ID)])"


def _flags_of(parts: list[Any]) -> list[str]:
    for part in parts:
        envelope: object = cast(tuple[Any, ...], part)[0] if isinstance(part, tuple) else part
        if isinstance(envelope, bytes) and (found := re.search(rb"FLAGS \(([^)]*)\)", envelope)):
            return [f.decode().casefold() for f in found[1].split()]
    return []


@read
async def list_drafts(
    target: Target,
    limit: Annotated[int, Field(ge=1, le=200, description="How many of the newest.")] = 50,
) -> JSON:
    """The drafts in the mailbox's Drafts folder, newest first: each one's uid (for
    delete_draft), subject, recipients and date."""

    def work(conn: imaplib.IMAP4, fields: JSON) -> JSON:
        drafts = _drafts(conn, fields)
        if drafts is None:
            raise ToolError("this mailbox has no drafts folder over IMAP")
        _select(conn, drafts)
        status, found = conn.uid("SEARCH", "ALL")
        raw = found[0] if status == "OK" and found else b""
        uids = sorted(int(u) for u in (raw or b"").split())[-limit:]
        listed: list[JSON] = []
        for uid in reversed(uids):
            status, parts = conn.uid("FETCH", str(uid), DRAFT_FIELDS)
            head = fetched(parts) if status == "OK" else None
            if head is None:
                continue
            message = email.message_from_bytes(head, policy=email.policy.default)
            listed.append({
                "uid": uid,
                **{k: header_of(message, k.title()) for k in ("subject", "to", "cc", "date")},
                "message_id": header_of(message, "Message-ID"),
                **({} if "\\draft" in _flags_of(parts) else {"not_marked_draft": True}),
            })  # fmt: skip
        return {"folder": drafts.strip('"'), "drafts": listed}

    return await _session(target, work)


@final("deletes a draft")
async def delete_draft(target: Target, uid: Uid) -> JSON:
    """Delete one draft from the Drafts folder for good, by its uid from list_drafts. Only a
    message in the Drafts folder that's marked as a draft; anything else is refused."""

    def work(conn: imaplib.IMAP4, fields: JSON) -> JSON:
        drafts = _drafts(conn, fields)
        if drafts is None:
            raise ToolError("this mailbox has no drafts folder over IMAP, so nothing was deleted")
        _select(conn, drafts, write=True)
        status, parts = conn.uid("FETCH", str(uid), DRAFT_FIELDS)
        if status != "OK" or fetched(parts) is None:
            raise ToolError(f"there's no message with uid {uid} in the Drafts folder")
        if "\\draft" not in _flags_of(parts):
            raise ToolError(
                f"message {uid} in the Drafts folder isn't marked as a draft, so it wasn't deleted"
            )
        conn.uid("STORE", str(uid), "+FLAGS", "(\\Deleted)")
        if "UIDPLUS" in getattr(conn, "capabilities", ()):
            conn.uid("EXPUNGE", str(uid))
        else:
            conn.expunge()
        return {"deleted": uid, "in": drafts.strip('"')}

    return await _session(target, work)


async def _send(target: Target, to: list[str], **parts: Any) -> JSON:
    if drafts_only(target.config):
        raise ToolError(
            f"{target.name} is set to Drafts only, so nothing was sent. Save it with "
            "create_draft instead: the user sends it from their mail app."
        )
    fields = settings(target.secret.reveal())
    if fields["smtp"] is None:
        raise ToolError(
            f"{target.name} has no sending server, so nothing was sent. Save it with "
            "create_draft instead: the user sends it from their mail app."
        )
    built = mail.message(fields["address"], to, **parts)

    def run() -> JSON:
        smtp.with_server(fields["smtp"], lambda s: s.send_message(built), "it wasn't sent")
        return {"sent": True, "to": to, "subject": parts["subject"]}

    return await _blocking(run)


@final(mail.bulk_reason)
async def send_email(
    target: Target,
    to: mail.Recipients,
    subject: mail.Subject,
    body: mail.Body,
    cc: mail.MoreRecipients = None,
    bcc: mail.MoreRecipients = None,
    in_reply_to: ReplyTo = None,
) -> JSON:
    """Send an email from this mailbox. Always waits for the user's approval; to more than
    10 people at once, they also have to type the connection's name."""
    return await _send(
        target, to, subject=subject, body=body, cc=cc, bcc=bcc, in_reply_to=in_reply_to
    )


@draft
async def send_test_email(target: Target, subject: mail.Subject, body: mail.Body) -> JSON:
    """Send a test to the mailbox's own test address, set by the user. It runs without
    asking, and can't go anywhere else."""
    to = mail.own_test_address(settings(target.secret.reveal()))
    return await _send(target, [to], subject=f"[Test] {subject}", body=body)


def _move(conn: imaplib.IMAP4, uid: int, destination: str) -> None:
    """MOVE where the server has it; else copy, then mark the original deleted."""
    if "MOVE" in conn.capabilities:
        status, _ = conn.uid("MOVE", str(uid), _quoted(destination))
    else:
        status, _ = conn.uid("COPY", str(uid), _quoted(destination))
        if status == "OK":
            status, _ = conn.uid("STORE", str(uid), "+FLAGS", "(\\Deleted)")
    if status != "OK":
        raise ToolError(f"the server couldn't move message {uid}")


@held
async def move_message(
    target: Target, uid: Uid, to_folder: Folder, folder: Folder = "INBOX"
) -> JSON:
    """Move a message to another folder. Waits for approval."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        _select(conn, folder, write=True)
        _move(conn, uid, to_folder)
        return {"moved": uid, "to": to_folder}

    return await _session(target, work)


@final("deletes an email")
async def delete_message(target: Target, uid: Uid, folder: Folder = "INBOX") -> JSON:
    """Move a message to the trash. Waits for approval, with the connection's name typed."""

    def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
        trash = _by_role(conn, "trash")
        if trash is None:
            raise ToolError("this mailbox has no trash folder over IMAP, so nothing was deleted")
        _select(conn, folder, write=True)
        _move(conn, uid, trash)
        return {"deleted": uid, "in": trash.strip('"')}

    return await _session(target, work)


class DraftUndo(Undoer):
    """Taking back a saved draft deletes it."""

    async def before(self, target: Target, args: JSON) -> JSON:
        return {"message_id": None, "folder": None, "subject": args.get("subject")}

    async def after(self, target: Target, args: JSON, before: JSON, result: JSON) -> JSON:
        before["message_id"] = result.get("message_id")
        before["folder"] = result.get("folder")
        return {"message_id": before["message_id"]}

    async def current(self, target: Target, kept: JSON) -> JSON:
        return {"message_id": kept.get("message_id")}

    async def restore(self, target: Target, kept: JSON) -> JSON:
        def work(conn: imaplib.IMAP4, _fields: JSON) -> JSON:
            folder = kept.get("folder") or _by_role(conn, "drafts")
            if not folder:
                raise ToolError("this mailbox has no drafts folder over IMAP")
            gone = mail.delete_draft(conn, _quoted(str(folder)), str(kept["message_id"]))
            return {"deleted": gone}

        return await _session(target, work)

    def describe(self, kept: JSON) -> str:
        return f"Deletes the draft it saved ({kept.get('subject') or 'no subject'})."


def _can_send(target: Target, args: JSON) -> JSON:
    """Sending from a Drafts only mailbox is refused before it's held for approval."""
    if drafts_only(target.config):
        raise ToolError(
            f"{target.name} is set to Drafts only, so nothing was sent. Save it with create_draft "
            "or draft_reply instead: the user sends it from their mail app."
        )
    return args


send_email = replace(send_email, screen=_can_send)
send_test_email = replace(send_test_email, screen=_can_send)
create_draft = replace(create_draft, undo=DraftUndo())
draft_reply = replace(draft_reply, undo=DraftUndo())


search_messages = replace(search_messages, rows="messages")  # a list tool (ToolSpec.rows)

ADAPTER = Adapter(
    service=InstanceType.MAILBOX,
    tools=(
        list_folders, search_messages, get_message, read_attachment, view_attachment,
        save_attachment, get_thread, create_draft, draft_reply, list_drafts, delete_draft,
        send_email, send_test_email,
        move_message, delete_message,
    ),
    secret_fragments=secret_fragments,
    offers=offers,
)  # fmt: skip
