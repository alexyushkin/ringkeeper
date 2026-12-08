"""What the email connections share: who a message goes to, and when that's bulk.

One message waits for approval. Many people at once is a mailing, which needs the
connection's name typed. A test to the connection's own test address runs by itself:
the agent can't choose where it goes.
"""

import imaplib
import re
from datetime import datetime
from email.message import EmailMessage
from typing import Annotated, Any, cast

from pydantic import Field

from ringkeeper.adapters.base import JSON, ToolError

ADDRESS_PATTERN = r"^[^@\s<>\"]+@[^@\s<>\"]+\.[^@\s<>\"]+$"
BULK = 10  # more recipients than this, on one message, is a mailing
MOST = 500
Address = Annotated[str, Field(pattern=ADDRESS_PATTERN)]
Recipients = Annotated[list[Address], Field(min_length=1, max_length=MOST)]
MoreRecipients = Annotated[list[Address] | None, Field(max_length=MOST)]
Subject = Annotated[str, Field(max_length=500)]
Body = Annotated[str, Field(max_length=100_000)]
Html = Annotated[str | None, Field(description="An HTML version, if any.", max_length=500_000)]


def delete_draft(conn: imaplib.IMAP4, folder: str, message_id: str) -> int:
    """Delete the draft with this Message-ID from `folder` (quoted). How many went."""
    status, _ = conn.select(folder)
    if status != "OK":
        raise ToolError("couldn't open the drafts folder")
    wanted = message_id.replace("\\", "").replace('"', "")
    status, found = conn.uid("SEARCH", "HEADER", "Message-ID", f'"{wanted}"')
    raw = found[0] if status == "OK" and found else b""
    uids = [u.decode() for u in raw.split()] if isinstance(raw, bytes) else []
    for uid in uids:
        conn.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    if uids:
        conn.expunge()
    return len(uids)


def _count(value: Any) -> int:
    return len(cast(list[Any], value)) if isinstance(value, list) else 0


def bulk_reason(args: JSON) -> str | None:
    """Why this send needs the name typed: it goes to many people at once."""
    total = sum(_count(args.get(k)) for k in ("to", "cc", "bcc"))
    return f"sends to {total} people at once" if total > BULK else None


def message(
    sender: str,
    to: list[str],
    subject: str,
    body: str,
    cc: list[str] | None = None,
    bcc: list[str] | None = None,
    html: str | None = None,
    in_reply_to: str | None = None,
    references: list[str] | None = None,
) -> EmailMessage:
    built = EmailMessage()
    built["From"] = sender
    built["To"] = ", ".join(to)
    if cc:
        built["Cc"] = ", ".join(cc)
    if bcc:
        built["Bcc"] = ", ".join(bcc)
    built["Subject"] = subject
    if in_reply_to:
        built["In-Reply-To"] = in_reply_to
    # The conversation so far, so mail apps keep the reply in it.
    chain = [*(references or []), *([in_reply_to] if in_reply_to else [])]
    if chain:
        built["References"] = " ".join(dict.fromkeys(chain))
    built.set_content(body)
    if html:
        built.add_alternative(html, subtype="html")
    return built


MESSAGE_ID = re.compile(r"<[^<>\s]+@[^<>\s]+>")
RE = re.compile(r"^(re|aw|sv|vs|antw|odp|ref|res|rif|ynt|отв|ответ)\s*(\[\d+\]|\(\d+\))?\s*:", re.I)


def message_ids(value: str) -> list[str]:
    """The Message-IDs in a References or In-Reply-To header, in order."""
    return MESSAGE_ID.findall(value or "")


def reply_subject(subject: str) -> str:
    """A reply's subject: "Re: " added once (not to one that starts with Re:, AW:, Sv:...)."""
    said = " ".join(subject.split())
    return said if RE.match(said) else f"Re: {said}"


def reply_references(references: list[str], in_reply_to: list[str], message_id: str) -> list[str]:
    """A reply's References: the earlier one's References (or In-Reply-To), then its own
    Message-ID. A very long thread keeps its first message and the 19 most recent."""
    chain = [*(references or in_reply_to), *([message_id] if message_id else [])]
    unique = [m for m in dict.fromkeys(chain) if MESSAGE_ID.fullmatch(m)]
    return [unique[0], *unique[-19:]] if len(unique) > 20 else unique


def reply_text(body: str, who: str, when: datetime | None, earlier: str) -> str:
    """The reply: what was written, then the earlier message quoted with ">" under
    "On <date>, <name> wrote:"."""
    said = f"On {when:%a, %d %b %Y at %H:%M}, {who} wrote:" if when else f"{who} wrote:"
    lines = earlier.replace("\r\n", "\n").rstrip().split("\n") if earlier.strip() else []
    quoted = [
        f">{line}" if line.startswith(">") else f"> {line}" if line else ">" for line in lines
    ]
    return "\n".join([body.rstrip(), "", said, *quoted])


def own_test_address(fields: JSON) -> str:
    """Where test sends go; the owner set it, and the agent can't change it."""
    address = str(fields.get("test_address") or "").strip()
    if not address:
        raise ToolError(
            "this connection has no test address: the owner can add one on its page, and "
            "until then a test has to be sent as a normal email, with approval"
        )
    return address
