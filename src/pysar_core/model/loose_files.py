"""Keep a standalone sound file with the format needed to save it.

Opening returns LooseFile when the data has no archive around it. Callers edit contents and use save() to write a file.
Loose files have no archive history or reference validation.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import FileKind
from pysar_core.formats.support import format_of
from pysar_core.platform import Family, Platform


@dataclass(slots=True)
class LooseFile:
    family: Family
    platform: Platform
    kind: FileKind
    contents: Any
    path: Path | None = None

    @property
    def magic(self) -> str:
        return self.kind.magic(self.family)

    def to_bytes(self) -> bytes:
        file_format = format_of(self.family, self.platform, self.kind)
        return file_format.write(self.contents)

    def save(self, path: StrPath) -> None:
        """Write the current contents and remember the destination after a successful save."""
        save_file(path, self.to_bytes())
        self.path = Path(path)
