"""Validate stored files and their placement in archive groups.

FileChecks covers paths and file versions as well as wave references. Family-specific memory checks warn when edits
outgrow allocations inferred from the original archive.
"""

import re
from pathlib import PurePosixPath

from pysar_core.codec.nw4r import wave_size
from pysar_core.errors import EditError
from pysar_core.formats.nw import war
from pysar_core.formats.nw.common import INVALID_ID
from pysar_core.formats.nw4r.rbnk import Rbnk
from pysar_core.formats.nw4r.rwar import Rwar
from pysar_core.formats.nw4r.rwav import WaveInfo
from pysar_core.formats.nw4r.rwsd import Rwsd
from pysar_core.formats.support import platform_support
from pysar_core.model import wave_contents
from pysar_core.model.external_files import writable_parts
from pysar_core.model.families import ARCHIVE_FORMATS, archive_format
from pysar_core.model.files import RawWaveData, SoundFile, WaveArchive
from pysar_core.model.items import Group, GroupItem, describe
from pysar_core.model.jaudio1 import memory as jaudio1_memory
from pysar_core.model.jaudio2 import memory as jaudio_memory
from pysar_core.model.nitro.memory import memory_growth
from pysar_core.model.validation.checker import DATA_ERRORS, U32_MAX, Checker, is_number
from pysar_core.platform import Family
from pysar_core.sounds.nw import wave_archive_index, wave_ids_in

# Leave room for the archive directory in the console's 256-character path buffer.
LONG_PATH = 240

DRIVE = re.compile(r"[A-Za-z]:")


class FileChecks(Checker):
    def check_files(self) -> None:
        for file in self.archive.files:
            wave_archive = file.wave_archive
            if wave_archive is not None and id(wave_archive) not in self.wave_archives:
                message = "file references a wave archive outside this archive"
                self.error(message, file)

            if file.is_external:
                self.check_external_file(file)
                continue

            if file.is_empty:
                if id(file) in self.used_files:
                    message = "is used, but has no data and no external path"
                    self.check_no_data(file, file, message)

                continue

            file_size = self.size(file)

            # Early Wii tools can use four-byte padding on files without block directories.
            sizes = [file_size] if self.has_block_directory(file) else []
            if wave_archive is not None:
                sizes.append(self.size(wave_archive))

            alignment = self.capabilities.read_alignment
            if alignment is None:
                continue

            if any(size is not None and size % alignment for size in sizes):
                self.warning(f"file size is not a multiple of the game read alignment 0x{alignment:X}", file)

    def check_external_file(self, file: SoundFile) -> None:
        path = file.external_path
        if file.wave_archive is not None:
            self.error(f"external file {path!r} can't have a wave archive", file)

        if id(file) not in self.used_files:
            return

        if not isinstance(path, str) or not path:
            self.error(f"external file has invalid path {path!r}, expected a nonempty string", file)
        elif not path.isascii() or not path.isprintable():
            self.error(f"external path {path!r} has to be printable ASCII", file)
        elif "\\" in path or DRIVE.match(path):
            message = "has to use / and can't name a drive"
            self.error(f"external path {path!r} {message}", file)
        elif len(path) > LONG_PATH:
            message = "is very long, the game can't open paths of 256 or more"
            self.warning(f"external path {path!r} {message}", file)

        size = file.external_size
        stored = self.stores(SoundFile, "external_size")
        if stored and not is_number(size, 1, U32_MAX):
            self.error(f"external file {path!r} has size {size!r}, expected an integer from 1 to {U32_MAX} bytes", file)

    def check_group_file(self, group: Group, path: str) -> None:
        if not self.capabilities.group_files:
            platform = self.archive.platform.value
            message = f"uses an external group file unsupported on {platform!r}"
            self.error_about(group, message)

        try:
            writable_parts(path)
        except EditError as error:
            self.error_about(group, f"has the group file {path!r}: {error}")

    def check_groups(self) -> None:
        shipped = None
        for group in self.archive.groups:
            self.check_group(group)
            if not group.stored:
                continue

            if group.external_path is not None or id(group) in self.waiting:
                shipped = shipped or group
            elif shipped is not None:
                self.error_about(group, f"must precede external {describe(shipped)} or use an external file too")

        if shipped is not None:
            self.check_files_after_cut(shipped)

    def check_files_after_cut(self, shipped: Group) -> None:
        """Report files whose positions would fall beyond the archive truncation point."""
        module = ARCHIVE_FORMATS.get(self.archive.family)
        for file in [] if module is None else module.files_after_cut(self.archive):
            self.error_about(file, f"has no group before the archive is cut off at {describe(shipped)}")

    def check_group(self, group: Group) -> None:
        if group.external_path is not None:
            self.check_group_file(group, group.external_path)

        kinds: type | tuple[type, ...] = SoundFile
        if self.capabilities.wave_archive_items:
            kinds = (SoundFile, WaveArchive)

        for entry in group.items:
            if not isinstance(entry, GroupItem) or not isinstance(entry.file, kinds):
                self.error_about(group, "has an item that isn't a file")
                continue

            known = self.wave_archives if isinstance(entry.file, WaveArchive) else self.files
            if id(entry.file) not in known:
                self.error_about(group, "stores a file that isn't part of the archive")
            elif entry.file.is_external:
                self.error_about(group, "stores an external file")

            if entry.copy is not None and not self.check_group_copy(group, entry):
                continue

            stored = entry.copy_or_file
            wave_archive = stored.wave_archive if isinstance(stored, SoundFile) else None
            if wave_archive is not None and id(wave_archive) not in self.wave_archives:
                message = "stores a wave archive that isn't part of the archive"
                self.error_about(group, message)

    def check_group_copy(self, group: Group, entry: GroupItem) -> bool:
        """Validate an embedded override and return whether later file checks can inspect it."""
        copy = entry.copy
        if type(copy) is not type(entry.file):
            self.error_about(group, "has a group copy that isn't a file like its own")
            return False

        if copy.is_empty:
            return True

        if not entry.file.is_empty and copy.magic != entry.file.magic:
            message = "stores a group copy of another kind than its file"
            self.error_about(group, message)

        self.size(copy)
        return True

    def check_memory(self) -> None:
        """Report growth beyond inferred game allocations for supported families."""
        if self.archive.family is Family.JAUDIO2:
            self.check_jaudio2_memory()
            return

        if self.archive.family is Family.JAUDIO1:
            for item, message in jaudio1_memory.memory_warnings(self.archive):
                self.warning(message, item)

            return

        if self.archive.family is not Family.NITRO:
            return

        try:
            growth = memory_growth(self.archive)
        except DATA_ERRORS:
            return

        room = "the game may lack space for this growth"
        for file in growth.files:
            item = file.items[0]
            grew = f"grew from 0x{file.loaded_size:X} to 0x{file.size:X} bytes"
            self.warning(f"file of {describe(item)} {grew}. {room}", item)

        for group in growth.groups:
            loads = f"loads 0x{group.size:X} bytes into memory"
            more = f"more than the 0x{group.loaded_size:X} it loaded at first"
            self.warning_about(group.group, f"{loads}, {more}. {room}")

        if growth.tables is not None:
            loaded, size = growth.tables
            more = f"more than the 0x{loaded:X} they took at first"
            self.warning(f"archive INFO and FAT take 0x{size:X} bytes, {more}. {room}")

    def check_jaudio2_memory(self) -> None:
        """Check inferred JAudio2 allocations and fixed music-sequence block sizes."""
        try:
            growth = jaudio_memory.memory_growth(self.archive)
            oversized = jaudio_memory.oversized_sequences(self.archive)
        except DATA_ERRORS:
            return

        room = "the game may lack space for this growth"
        for file in growth.files:
            item = file.items[0]
            grew = f"grew from 0x{file.loaded_size:X} to 0x{file.size:X} bytes"
            self.warning(f"file of {describe(item)} {grew}. {room}", item)

        if growth.tables is not None:
            loaded, size = growth.tables
            more = f"more than the 0x{loaded:X} it took at first"
            self.warning(f"archive BAA takes 0x{size:X} bytes, {more}. {room}")

        for sequence, size, block in oversized:
            takes = f"takes 0x{size:X} bytes, more than the game's blocks"
            self.error(f"sequence {takes} of 0x{block:X} for music hold", sequence)

        for bank, wave_archive in jaudio_memory.scene_bound_banks(self.archive):
            name = PurePosixPath(wave_archive.external_path or "").name
            self.warning_about(bank, f"depends on wave archive {name!r} loaded only in selected game scenes")

    def check_wave_indices(self) -> None:
        """Check wave references and embedded sample boundaries."""
        files = [*self.archive.files, *self.group_copies()]
        if self.capabilities.wave_archive_items:
            for file in files:
                self.check_wave_ids(file)

            return

        described: dict[int, list[WaveInfo]] = {}
        for file in files:
            wave_archive = file.wave_archive
            if file.is_external or wave_archive is None:
                continue

            if file.kind not in wave_contents.WAVE_USERS:
                continue

            contents = self.contents(file)
            if not isinstance(contents, Rbnk | Rwsd):
                continue

            if contents.waves is not None:
                count = self.check_own_waves(file, contents.waves, described)
            elif isinstance(wave_archive, RawWaveData):
                message = "plays from raw wave data, but doesn't describe its waves"
                self.error(f"file {message}", file)
                continue
            else:
                count = self.wave_count(wave_archive)

            if count is None:
                continue

            references = wave_contents.wave_references_in(self.archive, contents)
            indices = [reference.wave_index for reference in references]
            highest = max(indices, default=-1)
            if highest >= count:
                where = "its wave archive" if contents.waves is None else "the file"
                message = f"plays wave {highest}, but {where} has {count}"
                self.error(f"file {message}", file)

    def check_wave_ids(self, file: SoundFile) -> None:
        wave_archives = self.archive.wave_archives
        for wave_id in wave_ids_in(self.contents(file)):
            number = wave_archive_index(wave_id)
            if number is None or wave_id.wave_index == INVALID_ID:
                continue

            if number >= len(wave_archives):
                available = len(wave_archives)
                message = f"plays from wave archive {number}, but there are {available}"
                self.error(f"file {message}", file)
                return

            count = self.wave_count(wave_archives[number])
            if count is not None and wave_id.wave_index >= count:
                index = wave_id.wave_index
                message = f"plays wave {index} of wave archive {number}"
                self.error(f"file {message}, expected an index below {count!r}", file)
                return

    def wave_count(self, wave_archive: WaveArchive) -> int | None:
        """Count supported wave-archive formats or return None."""
        if id(wave_archive) not in self.wave_counts:
            waves = self.contents(wave_archive)
            stores_waves = isinstance(waves, Rwar | war.WaveArchive)
            count = len(waves.waves) if stores_waves else None
            self.wave_counts[id(wave_archive)] = count

        return self.wave_counts[id(wave_archive)]

    def check_own_waves(
        self, file: SoundFile, waves: list[WaveInfo], described: dict[int, list[WaveInfo]]
    ) -> int | None:
        """Validate embedded wave descriptions and return their count or None."""
        wave_data = file.wave_archive
        if not isinstance(wave_data, RawWaveData):
            message = "describes its waves itself, but plays from a wave archive"
            self.error(f"file {message}", file)
            return None

        others = described.setdefault(id(wave_data), waves)
        if others is not waves and others != waves:
            message = "files sharing raw wave data describe"
            self.error(f"{message} different waves", file)

        size = self.size(wave_data)
        for index, info in enumerate(waves):
            try:
                end = info.data_location + wave_size(info)
            except DATA_ERRORS as error:
                message = f"cannot play wave {index!r} described by file: {error}"
                self.error(message, file)
                continue

            if size is not None and end > size:
                message = f"file wave {index!r} exceeds the samples"
                self.error(f"{message} stored next to it", file)

        return len(waves)

    def check_file_versions(self) -> None:
        """Check stored and newly generated file versions against the archive reader."""
        archive = self.archive
        if not platform_support(archive.family, archive.platform).archives:
            return

        version = archive.version
        module = archive_format(archive.family, archive.platform)
        readable = module.file_versions(version)
        family = archive.family

        stored = [*archive.files, *archive.wave_archives, *self.group_copies()]
        for file in stored:
            detected = self.detected(file)
            if detected is None or detected.kind not in readable:
                continue

            versions = readable[detected.kind]
            magic = detected.kind.magic(family)
            if versions is None:
                message = f"archive version {str(version)!r} cannot hold {magic!r} files"
                self.error(f"{message}, the game has no reader for them", file)
            elif detected.version not in versions:
                found = f"file {magic!r} of version {str(detected.version)!r}"
                message = f"archive version {str(version)!r} reads versions {str(versions)!r}"
                self.error(f"{found} can't be loaded, {message}", file)

        for kind, file_version in archive.target.versions.items():
            versions = readable.get(kind)
            if versions is not None and file_version not in versions:
                magic = kind.magic(family)
                found = f"new {magic!r} files would use version {str(file_version)!r}"
                message = f"archive version {str(version)!r} reads versions {str(versions)!r}"
                self.error(f"{found}, but {message}", archive)
