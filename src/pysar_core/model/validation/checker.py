"""Share cached file reads and problem reporting across archive checks.

Checker snapshots archive membership and serializes each file at most once per validation run. Invalid file data
becomes a Problem so the remaining checks can continue.
"""

import enum
import math
import struct
from dataclasses import dataclass
from typing import Any

from pysar_core.errors import FormatError, PysarCoreError
from pysar_core.formats import Detected
from pysar_core.formats.detection import detect
from pysar_core.formats.nw4r.file_layout import HAS_SECTION_TABLE
from pysar_core.formats.support import platform_support
from pysar_core.model.archive import SoundArchive
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.families import ARCHIVE_FORMATS, stores
from pysar_core.model.files import Serialized, SoundFile, StoredFile, WaveArchive
from pysar_core.model.items import GroupItem, Sound, describe
from pysar_core.platform import Family

U8_MAX = 0xFF
U16_MAX = 0xFFFF
U32_MAX = 0xFFFFFFFF
S32_MAX = 0x7FFFFFFF

# Invalid parsed fields can also fail in Python packing and indexing operations.
DATA_ERRORS = (PysarCoreError, ValueError, TypeError, IndexError, struct.error)


class Severity(enum.Enum):
    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True, slots=True)
class Problem:
    severity: Severity
    message: str
    item: object | None = None


class Checker:
    """Hold one validation run's membership sets and file caches."""

    def __init__(self, archive: SoundArchive) -> None:
        self.archive = archive
        self.capabilities = capabilities_of(archive)
        self.support = platform_support(archive.family, archive.platform)
        self.problems: list[Problem] = []

        self.players = {id(player) for player in archive.players}
        self.banks = {id(bank) for bank in archive.banks}
        self.files = {id(file) for file in archive.files}
        self.wave_archives = {id(item) for item in archive.wave_archives}
        self.used_files = {id(sound.file) for sound in archive.sounds}
        self.used_files |= {id(bank.file) for bank in archive.banks}
        module = ARCHIVE_FORMATS.get(archive.family)
        cut_off = module.files_cut_off(archive) if module is not None else []
        self.cut_off = {id(file) for file in cut_off}
        waiting = module.unattached_groups(archive) if module is not None else []
        self.waiting = {id(group) for group in waiting}

        self.serialized = Serialized()
        self.parsed: dict[int, Any] = {}
        self.sizes: dict[int, int | None] = {}
        self.wave_counts: dict[int, int | None] = {}

    def error(self, message: str, item: object | None = None) -> None:
        self.problems.append(Problem(Severity.ERROR, message, item))

    def warning(self, message: str, item: object | None = None) -> None:
        self.problems.append(Problem(Severity.WARNING, message, item))

    def error_about(self, item: object, message: str) -> None:
        self.error(f"invalid {describe(item)}: {message}", item)

    def warning_about(self, item: object, message: str) -> None:
        self.warning(f"check {describe(item)}: {message}", item)

    def check_no_data(self, file: SoundFile, user: object, message: str) -> None:
        """Report missing file data unless an external group may supply it."""
        if id(file) in self.cut_off:
            return

        if not self.capabilities.group_files:
            self.error_about(user, message)
            return

        where = "the game needs an external group file to load it"
        self.warning_about(user, f"{message}. {where}")

    def check_range(self, target: object, attribute: str, low: int, high: int, item: object | None = None) -> bool:
        """Report values outside the inclusive integer range. Return whether the value is valid."""
        value = getattr(target, attribute)
        if is_number(value, low, high):
            return True

        owner = item if item is not None else target
        label = attribute.replace("_", " ")
        message = f"{label} is {value!r}, expected an integer from {low!r} to {high!r}"
        self.error(f"invalid {describe(owner)}: {message}", owner)
        return False

    def check_decay_ratio(self, ratio: float, sound: Sound) -> None:
        """Check whether the target can represent the supplied 3D decay ratio."""
        steps = self.capabilities.decay_ratio_steps
        stored = isinstance(ratio, float | int) and math.isfinite(ratio)
        if stored and steps is not None:
            scaled = ratio * steps
            stored = math.isfinite(scaled) and scaled == int(scaled) and 0 <= scaled < steps

        if not stored:
            platform = self.archive.platform.value
            message = f"has unsupported 3D decay ratio {ratio!r} for {platform!r}"
            self.error_about(sound, message)

    def check_reference(self, owner: object, reference: object, kind: type, members: set[int], what: str) -> None:
        if reference is None:
            self.error_about(owner, f"has no {what}")
        elif not isinstance(reference, kind):
            self.error_about(owner, f"uses {describe(reference)} as its {what}")
        elif id(reference) not in members:
            verb = "plays" if what == "file" else "uses"
            self.error_about(owner, f"{verb} a {what} that isn't part of the archive")

    def group_copies(self) -> list[SoundFile]:
        return [
            entry.copy
            for entry in self.archive.group_items()
            if isinstance(entry, GroupItem) and isinstance(entry.copy, SoundFile)
        ]

    def has_block_directory(self, file: SoundFile) -> bool:
        """Treat unknown files and non-Wii formats as having block directories."""
        detected = self.detected(file)
        if detected is None or detected.family is not Family.NW4R:
            return True

        return HAS_SECTION_TABLE.available_in(detected.version)

    def stores(self, kind: type, name: str) -> bool:
        if not platform_support(self.archive.family, self.archive.platform).archives:
            return True

        return stores(self.archive, kind, name)

    def contents(self, stored: StoredFile | None) -> Any:
        """Parse internal data once without retaining it on the file. Report failures and return None."""
        if not isinstance(stored, StoredFile) or stored.is_external or stored.is_empty:
            return None

        if id(stored) not in self.parsed:
            try:
                self.parsed[id(stored)] = stored.peek_contents()
            except DATA_ERRORS as error:
                self.error(f"cannot read {describe(stored)}: {error}", stored)
                self.parsed[id(stored)] = None

        return self.parsed[id(stored)]

    def detected(self, stored: StoredFile) -> Detected | None:
        """Inspect the serialized file kind or return None when unavailable."""
        if stored.is_external or stored.is_empty:
            return None

        if not stored.is_loaded:
            return stored.detected

        if self.size(stored) is None:
            return None

        try:
            return detect(self.serialized.data(stored))
        except FormatError:
            return None

    def size(self, stored: StoredFile) -> int | None:
        """Return serialized byte size. Report serialization failures and return None."""
        if id(stored) not in self.sizes:
            try:
                self.sizes[id(stored)] = self.serialized.size(stored)
            except DATA_ERRORS as error:
                what = "wave archive" if isinstance(stored, WaveArchive) else "file"
                self.error(f"cannot save {what}: {error}", stored)
                self.sizes[id(stored)] = None

        return self.sizes[id(stored)]


def is_number(value: object, low: int, high: int) -> bool:
    if not isinstance(value, int) or isinstance(value, bool):
        return False

    return low <= value <= high
