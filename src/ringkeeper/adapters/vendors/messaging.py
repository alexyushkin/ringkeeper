"""Messaging: a client's own Slack workspace, read through a small internal app made there.

The app is the client's: made from MANIFEST in their workspace (one link fills it in), and
installed there, so it keeps Slack's normal rate limits (Slack cut conversations.history for
apps shared through its Marketplace, not for a workspace's own). It can only read: channels
it's invited to and members' names. It has no permission to post, so it can't set off a
routine by itself. Each channel to watch needs the app invited (/invite @Ringkeeper).

This is not Ringkeeper's own Slack channel for approvals (channels.slack), which is yours.
"""

import json
from typing import Any, cast
from urllib.parse import quote

from ringkeeper.adapters.base import ToolError
from ringkeeper.adapters.vendor_spec import JSON, Auth, Secret, Vendor, reads

CATEGORY = "Other"
SCOPES = ["channels:read", "groups:read", "channels:history", "groups:history", "users:read",
          "users:read.email"]  # fmt: skip
MANIFEST: dict[str, Any] = {
    "display_information": {
        "name": "Ringkeeper",
        "description": "Reads the channels it's invited to, so Ringkeeper's routines can start "
        "when something is posted. It can't post or change anything.",
    },
    "features": {"bot_user": {"display_name": "Ringkeeper", "always_online": False}},
    "oauth_config": {"scopes": {"bot": SCOPES}},
    "settings": {
        "org_deploy_enabled": False, "socket_mode_enabled": False,
        "token_rotation_enabled": False,
    },
}  # fmt: skip
# Slack's own link that opens Create New App with the manifest filled in.
CREATE_APP = "https://api.slack.com/apps?new_app=1&manifest_json=" + quote(
    json.dumps(MANIFEST, separators=(",", ":"))
)
XOXB = r"xoxb-[0-9A-Za-z-]{20,}"
SAID = {
    "invalid_auth": "Slack didn't accept the bot token: copy it again from OAuth & Permissions.",
    "not_authed": "Slack didn't get a token: paste the bot token again.",
    "token_revoked": "That Slack token was revoked: reinstall the app and paste the new one.",
    "account_inactive": "That Slack app was removed from the workspace: install it again.",
    "missing_scope": "The Slack app is missing a permission: make it again from the link, "
    "or add the permission and reinstall it.",
    "not_in_channel": "The app isn't in that channel yet: in Slack, open the channel and type "
    "/invite @Ringkeeper.",
    "channel_not_found": "Slack can't find that channel, or the app isn't in it: invite it "
    "with /invite @Ringkeeper.",
    "ratelimited": "Slack asked to slow down: the next look tries again.",
}


def ok(answer: JSON, _local: JSON) -> JSON:
    """Slack answers 200 with {"ok": false, "error": ...} when a call fails: say it plainly."""
    if answer.get("ok") is False:
        error = str(answer.get("error") or "unknown")
        raise ToolError(SAID.get(error, f"Slack said {error}."))
    return answer


def _who(found: JSON) -> str:
    return f"the {found.get('team') or 'Slack'} workspace, as {found.get('user') or 'its app'}"


SLACK = Vendor(
    "slack", "Slack", CATEGORY, "A client's workspace: new messages in a channel",
    "https://slack.com/api",
    auth=Auth("bearer"),
    secrets=(Secret("api_key", "Bot token", "Starts xoxb-, from OAuth & Permissions",
                    pattern=XOXB),),
    probe="auth_test", who=_who,
    words=("slack", "channel", "messages", "chat", "workspace"),
    key_url=CREATE_APP,
    steps="Open the link: it fills in a small Slack app that can only read. Pick the client's "
    "workspace and choose Create, then Install to Workspace, and copy the Bot User OAuth "
    "Token (it starts xoxb-). Then, in Slack, invite the app to each channel a routine "
    "should watch: open the channel and type /invite @Ringkeeper.",
    note="For routines that start when someone posts in a channel. The app is the client's "
    "own, made in their workspace, and reads only channels it's invited to. It can't post, "
    "so nothing it does sets off a routine. Ringkeeper's own Slack for approvals is set up "
    "under Settings, Notifications.",
    ops=(
        reads("auth_test", "/auth.test", "Which workspace and app this is", after=ok),
        reads("list_channels", "/conversations.list", "Channels the app can see (is_member: "
              "it's in one)", "types", "exclude_archived", "limit", "cursor", after=ok),
        reads("channel_history", "/conversations.history", "Messages in a channel the app is "
              "in, newest first", "channel", "oldest", "latest", "limit", "cursor", "inclusive",
              after=ok),
        reads("user_info", "/users.info", "A member's name and email", "user", after=ok),
    ),
)  # fmt: skip

VENDORS = (SLACK,)


def channel_of(answer: JSON, name: str) -> JSON | None:
    """The channel called `name` (with or without #) in a conversations.list answer."""
    wanted = name.lstrip("#").strip().lower()
    for channel in cast(list[JSON], answer.get("channels") or []):
        if str(channel.get("name") or "").lower() == wanted or channel.get("id") == name:
            return channel
    return None
