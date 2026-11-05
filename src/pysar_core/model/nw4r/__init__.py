"""Connect Wii archive adapters to the model family registry.

Loading resolves RSAR table indices into item references. Saving reverses that mapping and can retain unchanged
FILE blocks. The exported version hooks also support validation and target conversion.
"""

from pysar_core.model.loaders import attach_companions, player_settings, root_in, stream_pans
from pysar_core.model.nw4r.attached_groups import (
    attach_group_file,
    files_after_cut,
    files_cut_off,
    files_in_group_file,
    group_file_data,
    group_of_group_file,
    unattached_groups,
)
from pysar_core.model.nw4r.loading import load
from pysar_core.model.nw4r.saving import save_parts
from pysar_core.model.nw4r.versions import (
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
from pysar_core.model.nw4r.wave_files import replace_with_waves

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
