from pathlib import Path

from pysar_core.binary import Buffer
from pysar_core.codec.audio import Audio
from pysar_core.errors import PysarCoreError, UnsupportedError, WriteError
from pysar_core.filesystem import FileSource, read_file
from pysar_core.formats import FileKind, sarc
from pysar_core.formats.detection import detect
from pysar_core.formats.support import Target
from pysar_core.handles.assembling import PLAYED_AT_ONCE, PLAYER_NAME
from pysar_core.handles.file_archives import FileArchive
from pysar_core.model import sources, wave_contents
from pysar_core.model.archive import SoundArchive
from pysar_core.model.items import Player, WaveSound
from pysar_core.model.new_files import new_wave_archive, new_wave_sound_data
from pysar_core.model.wave_sound_edits import single_note_entry

WAVE_SUFFIX = ".bfwav"


class WavePack(FileArchive):
    def __init__(self, model: SoundArchive, container: sarc.Sarc, waves: list[tuple[int, WaveSound, bytes]]) -> None:
        super().__init__(model, FileKind.WAVE_ARCHIVE)
        self.container = container
        # Each wave's SARC file index, its sound and the wave as Pysar writes it unchanged
        self._waves = waves

    def __repr__(self) -> str:
        where = "in memory" if self.path is None else self.path.name
        return f"<WavePack {where}, {len(self._waves)} waves>"

    @property
    def extension(self) -> str:
        return self.path.suffix if self.path is not None else ".bars"

    def to_bytes(self) -> bytes:
        model = self.model
        known = {id(sound) for _, sound, _ in self._waves}
        if any(id(sound) not in known for sound in model.sounds):
            raise WriteError("a Mario Kart 8 sound pack can only hold the waves it opened with")

        files = list(self.container.files)
        for index, sound, baseline in self._waves:
            if not any(each is sound for each in model.sounds):
                continue
            wave_archive, position = sources.wave_of(model, sound)
            current = wave_contents.wave(model, wave_archive, position)
            if current != baseline:
                original = files[index]
                files[index] = sarc.SarcFile(original.name, current, original.alignment, original.name_hash)
        container = self.container
        return sarc.write(sarc.Sarc(files, container.byte_order, container.hash_key, container.data_alignment))

    def audio(self) -> Audio:
        raise UnsupportedError("a sound pack holds several waves. Export them one at a time")

    def converted(self, extension: str, **options: object) -> bytes:
        raise UnsupportedError("a sound pack holds several waves. Export them one at a time")


def is_wave_pack(data: Buffer) -> bool:
    if not sarc.is_sarc(data):
        return False
    kinds = {_kind(file.data) for file in sarc.read(data).files}
    return FileKind.WAVE in kinds and FileKind.SOUND_ARCHIVE not in kinds


def wave_pack(source: FileSource, *, data: Buffer | None = None) -> WavePack:
    path = Path(source) if isinstance(source, str | Path) else None
    if data is None:
        data, path = read_file(source)
    container = sarc.read(data)
    found = [(index, file) for index, file in enumerate(container.files) if _kind(file.data) is FileKind.WAVE]
    if not found:
        raise UnsupportedError("the SARC holds no NintendoWare waves")
    first = detect(found[0][1].data)
    if any(
        (each.family, each.platform) != (first.family, first.platform) for each in (detect(f.data) for _, f in found)
    ):
        raise UnsupportedError("the SARC's waves belong to different consoles")

    target = Target.newest(first.platform, first.family)
    if first.version is not None:
        target = target.with_version(FileKind.WAVE, first.version)
    model = SoundArchive(target)
    model.path = path
    model.players.append(Player(PLAYER_NAME, PLAYED_AT_ONCE))
    waves = []
    for index, file in found:
        sound = _add_wave(model, _name(file.name, index), bytes(file.data))
        wave_archive, position = sources.wave_of(model, sound)
        waves.append((index, sound, wave_contents.wave(model, wave_archive, position)))
    model.history.clear()
    model.history.mark_saved()
    return WavePack(model, container, waves)


def _add_wave(model: SoundArchive, name: str, data: bytes) -> WaveSound:
    sound = WaveSound(name=name, file=None, player=model.players[0])
    file = new_wave_sound_data(model)
    sound.file = file
    wave_archive = file.wave_archive if file.wave_archive is not None else new_wave_archive(model, name)
    wave = wave_contents.add_wave(model, wave_archive, data)
    sound.index = wave_contents.add_wave_sound_entry(model, file, single_note_entry(model, file, wave_archive, wave))
    model.sounds.append(sound)
    return sound


def _name(file_name: str | None, index: int) -> str:
    stem = (file_name or "").rsplit("/", 1)[-1].split(".")[0]
    return stem or f"WAVE_{index}"


def _kind(data: Buffer) -> FileKind | None:
    try:
        return detect(data, header_only=True).kind
    except PysarCoreError:
        # Other files of the pack, like _param.bin, aren't sound files
        return None
