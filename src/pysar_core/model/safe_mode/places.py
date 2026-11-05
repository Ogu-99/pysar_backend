"""Detect changes to original item positions and group membership.

Archive positions are game-facing IDs. These checks preserve original positions while permitting approved sound-kind
replacements. Original group files and load records also remain present.
"""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from pysar_core.model.edit_checks import contains
from pysar_core.model.items import Group, GroupItem, GroupLoad, describe

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


def moved(
    before: list[Any], after: list[Any], games: Callable[[object], bool], replaced: Mapping[int, object]
) -> str | None:
    """Describe the first change to an original item position or return None.

    Args:
        games: Identify original game items.
        replaced: Map replacement identities to their original items.
    """
    for index, item in enumerate(before):
        if not games(item):
            continue

        now = after[index] if index < len(after) else None
        if now is item or (now is not None and replaced.get(id(now)) is item):
            continue

        if not contains(after, item):
            return f"can't remove {describe(item)}"

        return _moving(before, after, item, games)

    return None


def _moving(before: list[Any], after: list[Any], item: object, games: Callable[[object], bool]) -> str:
    old, new = _positions(before), _positions(after)
    added = [each for each in after if id(each) not in old]
    removed = [each for each in before if id(each) not in new]
    movers = [each for each in after if id(each) in old and not games(each) and old[id(each)] != new[id(each)]]
    if added:
        action, cause = "add", added[0]
    elif removed:
        action, cause = "remove", removed[0]
    elif movers:
        action, cause = "move", movers[0]
    else:
        return f"can't move {describe(item)}"

    return f"can't {action} {describe(cause)}, since {describe(item)} would move"


def left_group(archive: "SoundArchive", group: Group, before: list[GroupItem], after: list[GroupItem]) -> str | None:
    """Report a removed original storage entry or return None."""
    for entry in before:
        if contains(after, entry):
            continue

        if not archive.provenance.added_group_item(group, entry.file):
            return f"can't take {describe(entry.file)} out of {describe(group)}"

    return None


def unloaded(archive: "SoundArchive", group: Group, before: list[GroupLoad], after: list[GroupLoad]) -> str | None:
    """Report a removed original load record or return None."""
    for load in before:
        if not contains(after, load) and not archive.provenance.added(load):
            return f"can't change what {describe(group)} loads"

    return None


def _positions(items: list[Any]) -> dict[int, int]:
    positions: dict[int, int] = {}
    for index, each in enumerate(items):
        positions.setdefault(id(each), index)

    return positions
