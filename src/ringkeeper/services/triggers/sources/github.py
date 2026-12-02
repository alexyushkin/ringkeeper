"""GitHub: a check that failed on a repository (check.failed), or a new open issue
(issue.opened)."""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

from ringkeeper.adapters.base import JSON
from ringkeeper.errors import RuleViolationError
from ringkeeper.models import InstanceType, Project
from ringkeeper.services.triggers.base import Event, Polled, Read, only_new

NAME = "github"
KIND: InstanceType | None = InstanceType.GITHUB
WORDS = "a GitHub"
WATCHES = ("checks", "issues")
FAILED_CHECKS = {"failure", "timed_out", "action_required", "startup_failure"}


def scope(config: Mapping[str, Any]) -> str:
    return f"{config.get('repo')}#{config.get('watch')}#{config.get('branch') or ''}"


def check(project: Project, config: Mapping[str, Any]) -> None:
    if "/" not in str(config.get("repo") or ""):
        raise RuleViolationError("Say which repository to watch, as owner/name.")
    if config.get("watch") not in WATCHES:
        raise RuleViolationError("Watch the repository's checks or its new issues.")


async def poll(read: Read, config: Mapping[str, Any], cursor: Mapping[str, Any]) -> Polled:
    repo = str(config["repo"])
    if config.get("watch") == "issues":
        found = await read("list_issues", repo=repo, state="open", limit=30)
        issues = [
            {**i, "_id": f"issue:{i.get('number')}", "_repo": repo}
            for i in cast(list[JSON], found.get("issues") or [])
        ]
        return only_new(list(reversed(issues)), cursor, key="_id")
    args: dict[str, Any] = {"repo": repo, "limit": 30}
    if config.get("branch"):
        args["branch"] = str(config["branch"])
    found = await read("list_check_runs", **args)
    checks = [
        {**c, "_id": f"check:{c.get('id')}", "_repo": repo, "_branch": found.get("branch")}
        for c in cast(list[JSON], found.get("check_runs") or [])
        if c.get("conclusion") in FAILED_CHECKS
    ]
    return only_new(list(reversed(checks)), cursor, key="_id")


def normalize(raw: JSON) -> Event:
    ident, repo = str(raw["_id"]), raw.get("_repo")
    now = datetime.now(UTC)
    if ident.startswith("issue:"):
        fields = {
            "what": f"New issue in {repo}: #{raw.get('number')} {raw.get('title')}",
            "link": raw.get("url"), "number": raw.get("number"), "title": raw.get("title"),
            "author": raw.get("author"), "labels": raw.get("labels"),
            "subject": raw.get("title"), "text": raw.get("title"),
        }  # fmt: skip
        return Event("issue.opened", ident, now, fields)
    fields = {
        "what": f"The check \"{raw.get('name')}\" failed on {repo} "
        f"({raw.get('_branch')}, {raw.get('sha')}).",
        "link": raw.get("url"), "check": raw.get("name"), "conclusion": raw.get("conclusion"),
        "branch": raw.get("_branch"), "commit": raw.get("sha"), "text": raw.get("name"),
    }  # fmt: skip
    return Event("check.failed", ident, now, fields)
