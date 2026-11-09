"""Share an archive's edits as a patch that applies to other archives, without game data.

compare() finds what an edited archive changed compared with the archive it was opened from. make_patch() turns those
changes into operations that name the items they change, so they also apply to other games and platforms where items
of those names exist. Added sounds travel in a small archive of their own. Changed original files travel as deltas,
which only apply to the same original data.

check() tells which operations apply to an archive. apply() applies them as one undoable edit.

    >>> patch, left_out = make_patch(original, edited, "Louder coins")
    >>> write_patch(patch, "louder_coins.pysarpatch")
    >>> outcomes = apply(read_patch("louder_coins.pysarpatch"), other)
"""

from pysar_core.patches.applying import Outcome, Skip, apply, check
from pysar_core.patches.changes import Changes, FileChange, ItemChange, compare
from pysar_core.patches.patch import (
    Action,
    LeftOut,
    Operation,
    Patch,
    Reason,
    make_patch,
    patch_bytes,
    patch_from_bytes,
    read_patch,
    write_patch,
)

__all__ = [
    "Action",
    "Changes",
    "FileChange",
    "ItemChange",
    "LeftOut",
    "Operation",
    "Outcome",
    "Patch",
    "Reason",
    "Skip",
    "apply",
    "check",
    "compare",
    "make_patch",
    "patch_bytes",
    "patch_from_bytes",
    "read_patch",
    "write_patch",
]
