"""Social accounts: Bluesky, Facebook Pages, Instagram and Threads.

Holds, by the user's rule: reading runs. Anything nobody can see yet waits for approval (a
scheduled or unpublished Page post, a media container). Publishing, editing what's live,
replying and deleting need the name typed.

A scheduled Page post goes out by itself at its time: that's the point of it, and approving it
is what allows that. Instagram and Threads have no drafts of their own, so a draft there is the
held card itself, or a container waiting to be published.

Facebook and Instagram sign in through the owner's Meta app, Threads through the same app's
Threads use case, and each takes its token as a form field or a query value, as Meta documents.
That token is a Page's: each Page has its own, and it never leaves the connection. So every read
names its fields in the operation's path, where a call can't change them: asked for
`access_token`, a Page would hand one back.

Left out on purpose:
- Direct messages, on all four. They need more of the vendor's review, and Bluesky a different
  kind of app password.
- Video on Bluesky. Its pictures come from a public address and are uploaded once the post is
  approved (_upload_pictures), as Instagram and Threads fetch theirs from a public address.
- Facebook: Page settings, roles, ads, and anything about a person's own profile.
- Following, likes and blocks: nobody asked for them, and each reaches a real person.
"""

import json
import re
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any, cast

import anyio.to_thread
import httpx2

from ringkeeper.adapters.base import ToolError
from ringkeeper.adapters.vendor_spec import (
    ANSWERED,
    JSON,
    Auth,
    Exchange,
    Secret,
    Vendor,
    final,
    held,
    reads,
)
from ringkeeper.remote import ScopeField

CATEGORY = "Social"
GRAPH = "https://graph.facebook.com/v27.0"
THREADS = "https://graph.threads.com/v1.0"
TOKEN_FIELD = "access_token"  # noqa: S105 (the field's name)
PUBLISHES = "publishes it for everyone to see"
REPLIES = "posts a reply in public"
EDITS = "changes a post people can already see"
DELETES = "deletes it for good"
NEEDS_REVIEW = (
    "Your own accounts work now. A client's account needs Meta's review of your app first."
)
SIGN_IN_UNTRIED = "Sign-in hasn't been tried against a real Meta app yet."


# --- Bluesky ---

BLUESKY_SERVICE = "https://bsky.social/xrpc"
POST = "app.bsky.feed.post"
MOST_LETTERS = 300  # Bluesky counts graphemes: this is close, and the service has the last word
HANDLE = r"^[a-zA-Z0-9][a-zA-Z0-9.-]{1,252}\.[a-zA-Z]{2,}$"
FOUR_GROUPS = r"^[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}$"
LINK = re.compile(r"https?://[^\s<>\"]+")


def _links(text: str) -> list[JSON]:
    """A link is only a link on Bluesky if the post says so, in bytes."""
    found: list[JSON] = []
    for match in LINK.finditer(text):
        url = match.group().rstrip(".,;:!?)")
        start = len(text[: match.start()].encode())
        found.append({
            "index": {"byteStart": start, "byteEnd": start + len(url.encode())},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url}],
        })  # fmt: skip
    return found


def _bluesky_post(body: JSON, _account: str | None) -> JSON:
    text = str(body.get("text") or "").strip()
    if not text:
        raise ToolError("a post needs its text")
    if len(text) > MOST_LETTERS:
        raise ToolError(f"Bluesky posts stop at {MOST_LETTERS} characters")
    record: JSON = {
        "$type": POST, "text": text, "createdAt": datetime.now(UTC).isoformat(),
    }  # fmt: skip
    if facets := _links(text):
        record["facets"] = facets
    for key in ("reply", "langs"):
        if body.get(key):
            record[key] = body[key]
    pictures = _pictures(body.get("images"))
    if pictures and body.get("link_card"):
        raise ToolError("a Bluesky post has pictures or a link card, not both")
    if card := cast(JSON | None, body.get("link_card")):
        record["embed"] = {"$type": "app.bsky.embed.external", "external": card}
    shaped: JSON = {"collection": POST, "record": record}
    # Uploaded once approved, just before it's posted (_upload_pictures).
    if pictures:
        shaped[PICTURES] = pictures
    if handles := sorted(set(MENTION.findall(text))):
        shaped[MENTIONS] = handles
    return shaped


PICTURES, MENTIONS = "pictures_to_upload", "mentions_to_link"
MOST_PICTURES = 4  # Bluesky's limit on one post
MOST_PICTURE_BYTES = 1_000_000  # Bluesky refuses a bigger picture
PICTURE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
MENTION = re.compile(r"(?<![\w@])@([a-zA-Z0-9][a-zA-Z0-9.-]{1,252}\.[a-zA-Z]{2,})")


PICTURE_SUFFIXES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                    ".webp": "image/webp", ".gif": "image/gif"}  # fmt: skip


def _file_name(value: Any) -> str:
    """A picture in the project's folder, by its path there (attachments/menu.jpg): checked for
    its form before the post is held; read once it's approved (_project_picture)."""
    name = str(value or "").strip().replace("\\", "/")
    parts = [p for p in name.split("/") if p]
    if not parts or name.startswith("/") or ":" in name or ".." in parts:
        raise ToolError(
            "a picture's file is its path in the project's folder, like attachments/menu.jpg"
        )
    if PurePosixPath(name).suffix.lower() not in PICTURE_SUFFIXES:
        raise ToolError(f"{name} isn't a picture this takes: JPEG, PNG, WebP or GIF")
    return "/".join(parts)


def _project_picture(project: str | None, name: str, most: int) -> tuple[bytes, str]:
    """A picture from the project's folder, read only inside it."""
    from ringkeeper.adapters import files  # noqa: PLC0415 (it reaches the database)

    if project is None:
        raise ToolError("a picture from a file needs a project: this call has none")
    root = files._root(project).resolve()  # pyright: ignore[reportPrivateUsage]
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ToolError(f"there's no file {name} in the project's folder")
    if path.stat().st_size > most:
        raise ToolError(f"{name} is over {most // 1_000_000} MB, which is too large here")
    return path.read_bytes(), PICTURE_SUFFIXES[path.suffix.lower()]


def _pictures(value: Any) -> list[JSON]:
    """Up to 4 pictures, each a public https address (url) or a file in the project's folder
    (file), with its alt text (what it shows, for people who can't see it)."""
    if not value:
        return []
    if not isinstance(value, list):
        raise ToolError('images is a list like [{"url": "https://...", "alt": "What it shows"}]')
    items = cast(list[Any], value)
    if len(items) > MOST_PICTURES:
        raise ToolError(f"a Bluesky post takes at most {MOST_PICTURES} pictures")
    found: list[JSON] = []
    for raw in items:
        item = cast(JSON, raw) if isinstance(raw, dict) else {}
        url, alt = str(item.get("url") or "").strip(), str(item.get("alt") or "").strip()
        if len(alt) > 2000:
            raise ToolError("a picture's alt text stops at 2,000 characters")
        if item.get("file"):
            found.append({"file": _file_name(item["file"]), "alt": alt})
            continue
        if not url.startswith("https://"):
            raise ToolError("each picture needs its public https address (url) or its file")
        found.append({"url": url, "alt": alt})
    return found


async def _fetch_picture(url: str) -> tuple[bytes, str]:
    from ringkeeper import netpolicy  # noqa: PLC0415
    from ringkeeper.adapters import rest, vendor  # noqa: PLC0415

    netpolicy.check_url(url)
    async with httpx2.AsyncClient(timeout=rest.TIMEOUT, transport=vendor.transport) as plain:
        try:
            response = await plain.get(url)
        except httpx2.HTTPError as error:
            raise ToolError(
                f"couldn't fetch the picture at {url}: {type(error).__name__}"
            ) from None
    kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if response.status_code >= 300:
        raise ToolError(f"the picture at {url} answered {response.status_code}")
    if kind not in PICTURE_TYPES:
        raise ToolError(
            f"the picture at {url} isn't a JPEG, PNG, WebP or GIF ({kind or 'unknown'})"
        )
    if len(response.content) > MOST_PICTURE_BYTES:
        raise ToolError(f"the picture at {url} is over 1 MB, which Bluesky refuses")
    return response.content, kind


async def _upload_pictures(client: Any, sent: JSON, context: JSON) -> JSON:
    """Once approved: each picture uploaded to Bluesky, and each @handle in the text linked to
    its account, so the post shows them. Its own client, with the same address and sign-in: the
    connection's sends the post itself."""
    from ringkeeper.adapters import rest, vendor  # noqa: PLC0415

    own = httpx2.AsyncClient(
        base_url=client.base_url, headers=client.headers, timeout=rest.TIMEOUT,
        transport=vendor.transport,
    )  # fmt: skip
    async with own:
        return await _uploaded(own, sent, cast(str | None, context.get("project")))


async def _uploaded(client: httpx2.AsyncClient, sent: JSON, project: str | None) -> JSON:
    sent = dict(sent)
    pictures = cast(list[JSON], sent.pop(PICTURES, None) or [])
    handles = cast(list[str], sent.pop(MENTIONS, None) or [])
    record = dict(cast(JSON, sent.get("record") or {}))
    if pictures:
        images: list[JSON] = []
        for picture in pictures:
            if picture.get("file"):
                data, kind = await anyio.to_thread.run_sync(
                    _project_picture, project, str(picture["file"]), MOST_PICTURE_BYTES
                )
            else:
                data, kind = await _fetch_picture(str(picture["url"]))
            answer = await client.post(
                "/com.atproto.repo.uploadBlob", content=data, headers={"Content-Type": kind}
            )
            if answer.status_code >= 300:
                raise ToolError(f"Bluesky didn't take the picture ({answer.status_code})")
            images.append({"alt": picture.get("alt") or "", "image": answer.json()["blob"]})
        record["embed"] = {"$type": "app.bsky.embed.images", "images": images}
    text = str(record.get("text") or "")
    facets = cast(list[JSON], record.get("facets") or [])
    for handle in handles:
        answer = await client.get("/com.atproto.identity.resolveHandle", params={"handle": handle})
        if answer.status_code >= 300:
            continue
        did = answer.json().get("did")
        for match in re.finditer(rf"(?<![\w@])@{re.escape(handle)}\b", text):
            start = len(text[: match.start()].encode())
            facets.append({
                "index": {"byteStart": start, "byteEnd": start + len(match.group().encode())},
                "features": [{"$type": "app.bsky.richtext.facet#mention", "did": did}],
            })  # fmt: skip
    if facets:
        record["facets"] = facets
    return {**sent, "record": record}


def _bluesky_delete(body: JSON, _account: str | None) -> JSON:
    rkey = str(body.get("rkey") or "")
    if not re.fullmatch(r"[A-Za-z0-9._~:-]{1,512}", rkey):
        raise ToolError("name the post by its rkey: the last part of its at:// address")
    return {"collection": POST, "rkey": rkey}


def _bluesky_who(found: JSON) -> str:
    return str(found.get("handle") or "the account")


BLUESKY = Vendor(
    "bluesky", "Bluesky", CATEGORY, "Posts, replies, notifications", BLUESKY_SERVICE,
    auth=Auth(field="session"),
    secrets=(
        Secret("repo", "Handle", "Like yourname.bsky.social.", hidden=False, pattern=HANDLE),
        Secret("app_password", "App password", "Four groups of four letters and numbers.",
               pattern=FOUR_GROUPS),
    ),
    exchange=Exchange(
        f"{BLUESKY_SERVICE}/com.atproto.server.createSession",
        {"identifier": "repo", "password": "app_password"},
        into="session", as_json=True, answer="accessJwt",
    ),
    probe="get_session", who=_bluesky_who, never_trusted=True,
    words=("bluesky", "bsky", "atproto", "social", "posts"),
    key_url="https://bsky.app/settings/app-passwords",
    steps="In Bluesky, open Settings, Privacy and security, App passwords, and add one. Don't "
    "use your account password.",
    note="Reading runs. Posting, replying and deleting need the name typed: Bluesky has no "
    "drafts, so a post waits on its approval card.",
    ops=(
        reads("get_session", "/com.atproto.server.getSession", "Which account this is"),
        reads("get_profile", "/app.bsky.actor.getProfile", "A profile, with its counts", "actor"),
        reads("list_posts", "/app.bsky.feed.getAuthorFeed", "An account's posts, with their "
              "likes, reposts and replies", "actor", "limit", "cursor", "filter"),
        reads("get_thread", "/app.bsky.feed.getPostThread", "A post and its replies", "uri",
              "depth"),
        reads("list_notifications", "/app.bsky.notification.listNotifications",
              "Replies, mentions and follows", "limit", "cursor"),
        reads("search_posts", "/app.bsky.feed.searchPosts", "Find posts", "q", "author", "limit",
              "cursor"),

        final("create_post", "POST", "/com.atproto.repo.createRecord", "Post, or reply",
              PUBLISHES, "text", "reply", "langs", "link_card", "images",
              only=("text", "reply", "langs", "link_card", "images"), shape=_bluesky_post,
              inject=("repo",), before_send=_upload_pictures,
              hint='images: up to 4, each {"url": "https://...", "alt": "what it shows"}, or '
              '{"file": "attachments/menu.jpg", ...} for a picture in the project\'s folder. An '
              "@handle in the text links to that account."),
        final("delete_post", "POST", "/com.atproto.repo.deleteRecord", "Delete a post", DELETES,
              "rkey", only=("rkey",), shape=_bluesky_delete, inject=("repo",)),
    ),
)  # fmt: skip


# --- Facebook Pages and Instagram: one token per Page ---


def _pages(fields: JSON) -> list[JSON]:
    return cast(list[JSON], fields.get("pages") or [])


def _page_token(fields: JSON, account: str | None) -> str:
    pages = _pages(fields)
    if not pages:
        raise ToolError("this sign-in reaches no Pages: sign in again and pick them")
    page = next((p for p in pages if p.get("id") == account), None) if account else pages[0]
    if page is None:
        raise ToolError(f"'{account}' isn't a Page this sign-in reaches")
    return str(page["token"])


def _instagram_token(fields: JSON, account: str | None) -> str:
    linked = [p for p in _pages(fields) if p.get("instagram")]
    if not linked:
        raise ToolError("no Page here has an Instagram professional account linked to it")
    if account is None:
        return str(linked[0]["token"])
    page = next((p for p in linked if cast(JSON, p["instagram"]).get("id") == account), None)
    if page is None:
        raise ToolError(f"'{account}' isn't an Instagram account this sign-in reaches")
    return str(page["token"])


def _list_pages(fields: JSON, account: str | None) -> JSON:
    """What the sign-in reaches, and never a token. A project held to one Page sees that one."""
    found = [{"id": p.get("id"), "name": p.get("name")} for p in _pages(fields)]
    return {"pages": [p for p in found if account is None or p["id"] == account]}


def _list_instagram(fields: JSON, account: str | None) -> JSON:
    found = [cast(JSON, p["instagram"]) for p in _pages(fields) if p.get("instagram")]
    kept = [{"id": a.get("id"), "username": a.get("username")} for a in found]
    return {"accounts": [a for a in kept if account is None or a["id"] == account]}


def _not_published(value: Any) -> bool:
    return value is False or str(value).lower() == "false"


def _page_post_why(args: JSON) -> str | None:
    """Only a post that plainly says it isn't published is held. Anything else publishes."""
    body = cast(JSON, args.get("body") or {})
    return None if _not_published(body.get("published")) else PUBLISHES


def _one_photo(body: JSON, _account: str | None) -> JSON:
    """A photo by its public address (url) or a file in the project's folder (file)."""
    if body.get("file"):
        return {**{k: v for k, v in body.items() if k != "url"}, "file": _file_name(body["file"])}
    if not str(body.get("url") or "").startswith("https://"):
        raise ToolError("give the photo's public https address (url) or its file in the project")
    return body


def _unseen_photo(body: JSON, account: str | None) -> JSON:
    """A photo for a post with several: uploaded, but not shown on the Page by itself."""
    return {**_one_photo(body, account), "published": False, "temporary": True}


MOST_FACEBOOK_PHOTO = 10_000_000  # Facebook's own limit on a photo


async def _facebook_file(client: Any, sent: JSON, context: JSON) -> JSON:
    """Once approved, a photo from the project's folder goes to Facebook as a file, with the rest
    of the call; the answer is Facebook's. A photo by its address is sent as usual."""
    if not sent.get("file"):
        return sent
    from ringkeeper.adapters import rest, vendor  # noqa: PLC0415

    name = str(sent["file"])
    data, kind = await anyio.to_thread.run_sync(
        _project_picture, cast(str | None, context.get("project")), name, MOST_FACEBOOK_PHOTO
    )
    form = {k: v if isinstance(v, str) else json.dumps(v) for k, v in sent.items() if k != "file"}
    form |= cast(dict[str, str], context.get("token") or {})
    async with httpx2.AsyncClient(
        base_url=client.base_url, timeout=rest.TIMEOUT, transport=vendor.transport
    ) as own:
        try:
            answer = await own.post(
                str(context["address"]), data=form,
                files={"source": (PurePosixPath(name).name, data, kind)},
            )  # fmt: skip
        except httpx2.HTTPError as error:
            raise ToolError(f"cannot reach Facebook: {type(error).__name__}") from None
    if answer.status_code >= 300:
        raise ToolError(f"Facebook didn't take the photo: {answer.text[:300]}")
    return {ANSWERED: answer.json()}


def _published(_body: JSON, _account: str | None) -> JSON:
    return {"is_published": True}


def _hidden(body: JSON, _account: str | None) -> JSON:
    return {"is_hidden": body.get("is_hidden") is not False}


def _ig_hidden(body: JSON, _account: str | None) -> JSON:
    return {"hide": body.get("hide") is not False}


def _named(found: JSON) -> str:
    return str(found.get("name") or found.get("username") or "the account")


PAGE_FIELDS = "id,name,about,category,fan_count,followers_count,link,verification_status"
POST_FIELDS = "id,message,created_time,permalink_url,status_type,shares,is_published"
SCHEDULED_FIELDS = "id,message,created_time,scheduled_publish_time,is_published"
COMMENT_FIELDS = "id,from,message,created_time,like_count,comment_count,is_hidden,permalink_url"
PAGE_ITEM = ("message", "link", "published", "scheduled_publish_time", "attached_media")
PHOTO_ITEM = ("url", "caption", "alt_text_custom", "published", "scheduled_publish_time")
PAGE_SCOPE = ScopeField("page", "Facebook Page", ("account",),
                        "The Page's ID. A sign-in can reach several.")  # fmt: skip
INSTAGRAM_SCOPE = ScopeField("instagram", "Instagram account", ("account",),
                             "The account's ID. A sign-in can reach several.")  # fmt: skip

FACEBOOK = Vendor(
    "facebook", "Facebook Pages", CATEGORY, "Posts, comments, insights", GRAPH,
    provider="meta", secrets=(), token_param=TOKEN_FIELD, token_of=_page_token,
    scope=(PAGE_SCOPE,), probe="get_me", who=_named, never_trusted=True,
    words=("facebook", "meta", "fb", "pages", "social", "posts", "comments"),
    key_url="https://developers.facebook.com/apps",
    steps="Add your Meta app in Settings, Developer apps, then sign in from this tile and pick "
    "the Pages it may reach.",
    note="Reading runs. A scheduled or unpublished post waits for approval. Publishing, editing "
    "a post, replying and deleting need the name typed. " + NEEDS_REVIEW,
    unverified=SIGN_IN_UNTRIED,
    ops=(
        reads("get_me", "/me?fields=id,name", "Which Page answers"),
        reads("list_pages", "/pages", "The Pages this sign-in reaches", answer=_list_pages),
        reads("get_page", f"/{{account}}?fields={PAGE_FIELDS}", "A Page's details"),
        reads("list_posts", f"/{{account}}/feed?fields={POST_FIELDS}", "A Page's posts", "limit",
              "after"),
        reads("list_scheduled", f"/{{account}}/scheduled_posts?fields={SCHEDULED_FIELDS}",
              "Posts waiting for their time", "limit", "after"),
        reads("list_comments", f"/{{post_id}}/comments?fields={COMMENT_FIELDS}",
              "Comments on a post, or replies to a comment", "limit", "after"),
        reads("page_insights", "/{account}/insights", "A Page's numbers", "metric", "period",
              "since", "until"),
        reads("post_insights", "/{post_id}/insights", "A post's numbers", "metric"),

        # Held: nobody sees these yet.
        final("create_post", "POST", "/{account}/feed", "Post to the Page", _page_post_why,
              *PAGE_ITEM, only=PAGE_ITEM,
              hint="With published false it's unpublished, and only then does it wait for a "
              "plain approval. scheduled_publish_time, 10 minutes to 30 days ahead, sets when it "
              'goes out by itself. Several photos: upload_photo each, then attached_media '
              '[{"media_fbid": "<id>"}, ...] here.'),
        final("create_photo_post", "POST", "/{account}/photos", "Post one photo to the Page",
              _page_post_why, *PHOTO_ITEM, "file", only=(*PHOTO_ITEM, "file"), shape=_one_photo,
              before_send=_facebook_file,
              hint="url: the photo's public address, or file: its path in the project's folder "
              "(attachments/menu.jpg). alt_text_custom: what it shows, for people who can't see "
              "it. published false or scheduled_publish_time as for create_post."),
        held("upload_photo", "POST", "/{account}/photos",
             "Upload a photo, unseen, for a post with several", "url", "file", "alt_text_custom",
             only=("url", "file", "alt_text_custom"), shape=_unseen_photo,
             before_send=_facebook_file,
             hint="Gives the photo's id for create_post's attached_media. Nobody sees it until "
             "that post goes out."),
        held("hide_comment", "POST", "/{comment_id}", "Hide a comment, or show it again",
             "is_hidden", only=("is_hidden",), shape=_hidden),

        # The name typed.
        final("publish_post", "POST", "/{post_id}", "Publish an unpublished post now", PUBLISHES,
              shape=_published),
        final("edit_post", "POST", "/{post_id}", "Change a post's text", EDITS, "message",
              only=("message",)),
        final("delete_post", "DELETE", "/{post_id}", "Delete a post", DELETES),
        final("reply_to_comment", "POST", "/{comment_id}/comments",
              "Comment on a post, or reply to a comment", REPLIES, "message",
              only=("message",)),
        final("delete_comment", "DELETE", "/{comment_id}", "Delete a comment", DELETES),
    ),
)  # fmt: skip

IG_FIELDS = "id,username,name,biography,followers_count,follows_count,media_count"
MEDIA_FIELDS = "id,caption,media_type,media_url,permalink,timestamp,like_count,comments_count"
IG_COMMENT_FIELDS = "id,text,username,timestamp,hidden,like_count"
IG_ITEM = (
    "caption", "image_url", "video_url", "media_type", "children", "is_carousel_item", "alt_text",
)  # fmt: skip

INSTAGRAM = Vendor(
    "instagram", "Instagram", CATEGORY, "Business accounts: posts, comments, insights", GRAPH,
    provider="meta", secrets=(), token_param=TOKEN_FIELD, token_of=_instagram_token,
    scope=(INSTAGRAM_SCOPE,), probe="get_me", who=_named, never_trusted=True,
    words=("instagram", "ig", "insta", "meta", "social", "posts", "reels", "comments"),
    key_url="https://developers.facebook.com/apps",
    steps="The account must be a professional one, linked to a Facebook Page. Add your Meta app "
    "in Settings, Developer apps, then sign in from this tile.",
    note="Reading runs. Preparing a post waits for approval, and it stays unseen. Publishing it, "
    "replying and deleting need the name typed. Pictures and video come from a public "
    "address, and pictures must be JPEG. Instagram can't schedule through this API. "
    + NEEDS_REVIEW,
    unverified=SIGN_IN_UNTRIED,
    ops=(
        reads("get_me", "/me?fields=id,name", "Which linked Page answers"),
        reads("list_accounts", "/accounts", "The Instagram accounts this sign-in reaches",
              answer=_list_instagram),
        reads("get_account", f"/{{account}}?fields={IG_FIELDS}", "An account's details"),
        reads("list_media", f"/{{account}}/media?fields={MEDIA_FIELDS}", "An account's posts",
              "limit", "after"),
        reads("get_media", f"/{{media_id}}?fields={MEDIA_FIELDS}", "One post"),
        reads("list_comments", f"/{{media_id}}/comments?fields={IG_COMMENT_FIELDS}",
              "Comments on a post", "limit", "after"),
        reads("list_replies", f"/{{comment_id}}/replies?fields={IG_COMMENT_FIELDS}",
              "Replies to a comment"),
        reads("account_insights", "/{account}/insights", "An account's numbers", "metric",
              "period", "metric_type", "since", "until"),
        reads("media_insights", "/{media_id}/insights", "A post's numbers", "metric"),
        reads("publishing_limit", "/{account}/content_publishing_limit?fields=quota_usage,config",
              "How many posts are left in this 24 hours"),
        reads("container_status", "/{container_id}?fields=id,status_code",
              "Whether a prepared post is ready to publish"),

        # Held: nobody sees a container, and it ends by itself after a day.
        held("prepare_post", "POST", "/{account}/media", "Prepare a post", *IG_ITEM,
             only=IG_ITEM, hint="Then publish_post, with the id this gives as creation_id. "
             "alt_text: what a picture shows, for people who can't see it. A carousel: prepare "
             "each picture with is_carousel_item true, then one with media_type CAROUSEL and "
             "children (their ids)."),
        held("hide_comment", "POST", "/{comment_id}", "Hide a comment, or show it again", "hide",
             only=("hide",), shape=_ig_hidden),

        # The name typed.
        final("publish_post", "POST", "/{account}/media_publish", "Publish a prepared post",
              PUBLISHES, "creation_id", only=("creation_id",)),
        final("reply_to_comment", "POST", "/{comment_id}/replies", "Reply to a comment", REPLIES,
              "message", only=("message",)),
        final("delete_post", "DELETE", "/{media_id}", "Delete a post", DELETES),
        final("delete_comment", "DELETE", "/{comment_id}", "Delete a comment", DELETES),
    ),
)  # fmt: skip


# --- Threads ---

THREAD_FIELDS = "id,text,media_type,permalink,timestamp,username,is_reply"
REPLY_FIELDS = "id,text,username,timestamp,permalink,hide_status,is_reply"
THREAD_ITEM = (
    "media_type", "text", "image_url", "video_url", "reply_to_id", "link_attachment", "alt_text",
    "is_carousel_item", "children",
)  # fmt: skip


def _threads_hidden(body: JSON, _account: str | None) -> JSON:
    return {"hide": body.get("hide") is not False}


THREADS_VENDOR = Vendor(
    "threads", "Threads", CATEGORY, "Posts, replies, insights", THREADS,
    provider="threads", secrets=(), token_param=TOKEN_FIELD,
    probe="get_me", who=_named, never_trusted=True,
    words=("threads", "meta", "social", "posts", "replies"),
    key_url="https://developers.facebook.com/apps",
    steps="Add the Threads use case to your Meta app, add it in Settings, Developer apps, then "
    "sign in from this tile.",
    note="Reading runs. Preparing a post or a reply waits for approval, and it stays unseen. "
    "Publishing it and deleting need the name typed. Threads can't schedule through this API, "
    "and a sign-in lasts 60 days unless it's used. " + NEEDS_REVIEW,
    unverified=SIGN_IN_UNTRIED,
    ops=(
        reads("get_me", "/me?fields=id,username,name", "Which account this is"),
        reads("list_posts", f"/{{account}}/threads?fields={THREAD_FIELDS}", "The account's posts",
              "limit", "after", "since", "until"),
        reads("get_post", f"/{{post_id}}?fields={THREAD_FIELDS}", "One post"),
        reads("list_replies", f"/{{post_id}}/replies?fields={REPLY_FIELDS}", "Replies to a post",
              "limit", "after"),
        reads("get_conversation", f"/{{post_id}}/conversation?fields={REPLY_FIELDS}",
              "A post's whole conversation", "limit", "after"),
        reads("post_insights", "/{post_id}/insights", "A post's numbers", "metric"),
        reads("account_insights", "/{account}/threads_insights", "The account's numbers",
              "metric", "since", "until"),
        reads("publishing_limit", "/{account}/threads_publishing_limit"
              "?fields=quota_usage,config,reply_quota_usage,reply_config",
              "How many posts and replies are left in this 24 hours"),

        # Held: nobody sees a container.
        held("prepare_post", "POST", "/{account}/threads", "Prepare a post or a reply",
             *THREAD_ITEM, only=THREAD_ITEM,
             hint="reply_to_id makes it a reply. Then publish_post, with the id this gives as "
             "creation_id, about 30 seconds later. alt_text: what a picture shows. A carousel: "
             "prepare each item with is_carousel_item true, then one with media_type CAROUSEL "
             "and children (their ids, comma-separated)."),
        held("hide_reply", "POST", "/{reply_id}/manage_reply", "Hide a reply, or show it again",
             "hide", only=("hide",), shape=_threads_hidden),

        # The name typed.
        final("publish_post", "POST", "/{account}/threads_publish", "Publish a prepared post",
              PUBLISHES, "creation_id", only=("creation_id",)),
        final("delete_post", "DELETE", "/{post_id}", "Delete a post", DELETES),
    ),
)  # fmt: skip

VENDORS = (BLUESKY, FACEBOOK, INSTAGRAM, THREADS_VENDOR)
