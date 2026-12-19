"""Never run these: a connection's tools that never run, whatever a link allows, whatever is
approved, whatever a task or chat asks. Only the owner changes the list, in the app.

The same rules as Ringkeeper Connect's (packages/gateway/src/never.ts), so a list that comes
over with Send to Ringkeeper means here what it meant there: an entry is a tool's own name, or a
pattern with one `*` ("delete_*", "*_drop"); matching ignores capitals (blocking too much is the
safe side). For a connection that passes another server's tools through (call_tool,
call_google_tool), the tool asked for behind it is matched too.
"""

from collections.abc import Iterable, Sequence

from ringkeeper.errors import RuleViolationError

NEVER_MAX = 1000
ENTRY_MAX = 200
PREFIX_SEPARATOR = "__"  # Connect's "<connection id>__<tool>"


def _matches(entry: str, name: str) -> bool:
    before, star, after = entry.partition("*")
    if not star:
        return entry == name
    fits = len(name) >= len(before) + len(after)
    return fits and name.startswith(before) and name.endswith(after)


def blocked(entries: Sequence[str] | None, *names: str) -> str | None:
    """The first of these names that's on the list, or None."""
    if not entries:
        return None
    listed = [e.lower() for e in entries]
    for name in names:
        if name and any(_matches(e, name.lower()) for e in listed):
            return name
    return None


def problem(entry: str) -> str | None:
    """What's wrong with one entry, in plain words, or None."""
    if not entry:
        return "An entry is empty. Remove it."
    if len(entry) > ENTRY_MAX:
        return f'"{entry[:40]}…" is too long for a tool name.'
    if any(c.isspace() for c in entry):
        return f"\"{entry}\" has a space in it. Tool names don't, so check how it's written."
    if entry.count("*") > 1:
        return f'"{entry}" has more than one *. Use one, for example delete_* or *_drop.'
    if entry == "*":
        return (
            'A "*" on its own would block every action. To stop all of them, turn the '
            "connection off instead."
        )
    return None


def clean(entries: Iterable[object], prefix: str | None = None) -> list[str]:
    """The list as saved: trimmed, Connect's "<id>__" prefix taken off, each entry once
    (ignoring capitals), in the order given. Raises RuleViolationError in plain words."""
    out: list[str] = []
    seen: set[str] = set()
    lead = f"{prefix}{PREFIX_SEPARATOR}".lower() if prefix else ""
    for raw in entries:
        if not isinstance(raw, str):
            raise RuleViolationError("That never list doesn't look right. Try again.")
        entry = raw.strip()
        if not entry:
            continue
        if lead and entry.lower().startswith(lead) and len(entry) > len(lead):
            entry = entry[len(lead) :]
        if said := problem(entry):
            raise RuleViolationError(said)
        if entry.lower() in seen:
            continue
        seen.add(entry.lower())
        out.append(entry)
    if len(out) > NEVER_MAX:
        raise RuleViolationError(
            f"That's more than {NEVER_MAX} entries. Use a pattern with * for a group of names."
        )
    return out


def lenient(entries: Iterable[object], prefix: str | None = None) -> list[str]:
    """What came from elsewhere (Ringkeeper Connect's copy), kept as far as it can be: an
    entry that can't be used is left out rather than the whole list lost."""
    kept: dict[str, str] = {}
    for raw in entries:
        try:
            for entry in clean([raw], prefix):
                kept.setdefault(entry.lower(), entry)
        except RuleViolationError:
            continue
    return list(kept.values())[:NEVER_MAX]


def loosened(before: Sequence[str], after: Sequence[str]) -> bool:
    """Whether the new list lets something run that the old one stopped."""
    return not {e.lower() for e in before} <= {e.lower() for e in after}


def message(tool: str, connection: str) -> str:
    """What the task or chat is told: an answer, not an error to retry."""
    return (
        f"Blocked: {tool} is on the never list for {connection}. Nothing ran. Only the owner "
        "can change that list, in Ringkeeper. Don't look for another way to do it: tell them."
    )
