"""Load and save NintendoWare sound archives as editable model objects.

The family adapter resolves numeric IDs to model references and rebuilds
them when saving. Game-specific layout records preserve archives that split
their data across the archive and external group files. Unsupported metadata
is rejected when it cannot survive a load/save cycle.
"""

from pysar_core.model.loaders import (
    attach_companions,
    player_settings,
    root_in,
    stream_pans,
)
from pysar_core.model.nw.attached_groups import (
    attach_group_file,
    files_cut_off,
    files_in_group_file,
    group_file_data,
    group_of_group_file,
    unattached_groups,
)
from pysar_core.model.nw.file_block import files_after_cut
from pysar_core.model.nw.loading import load
from pysar_core.model.nw.saving import save_parts
from pysar_core.model.nw.versions import (
    dropped_settings,
    file_versions,
    ignored_settings,
    played_value,
    plays,
    retarget,
    stores,
    supports,
    unstored_settings,
)
from pysar_core.model.nw.wave_files import replace_with_waves

__all__ = [
    "attach_companions",
    "attach_group_file",
    "dropped_settings",
    "file_versions",
    "files_after_cut",
    "files_cut_off",
    "files_in_group_file",
    "group_file_data",
    "group_of_group_file",
    "ignored_settings",
    "load",
    "played_value",
    "player_settings",
    "plays",
    "replace_with_waves",
    "retarget",
    "root_in",
    "save_parts",
    "stores",
    "stream_pans",
    "supports",
    "unattached_groups",
    "unstored_settings",
]
