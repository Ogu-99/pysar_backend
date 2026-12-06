"""Copy sounds between archives and convert playback formats when needed.

paste_sound() copies compatible files or rebuilds a sound for its target platform. It can also change playback kind.
The paste includes required resources and target player selection in one undoable edit. The result reports playback
changes that the target cannot reproduce exactly.

Semantic fidelity preserves commands and waves where possible. Output fidelity compares rendered audio and renders a
replacement when native playback differs. Sequence tracks can become separate stereo tracks in a stream.
"""

import enum
from collections import Counter
from collections.abc import Sequence

from pysar_core.convert.encoding import SampleFormat, sample_format_code, sample_format_name, sample_formats
from pysar_core.errors import ArgumentError, EditError, RenderError, UnsupportedError
from pysar_core.filesystem import StrPath
from pysar_core.formats import FileKind
from pysar_core.formats.nw4r import rstm
from pysar_core.formats.support import platform_named, platform_support
from pysar_core.kind_changes import KINDS
from pysar_core.kind_changes.new_sounds import Encoding
from pysar_core.model import SoundArchive, sources
from pysar_core.model.capabilities import capabilities_of
from pysar_core.model.external_files import ExternalFiles
from pysar_core.model.group_loads import group_files
from pysar_core.model.items import Group, Player, Sound, StreamSound, WaveSound, describe
from pysar_core.model.transfer import copy_items
from pysar_core.pasting import players
from pysar_core.pasting.jaudio_targets import fitting_players, is_jaudio
from pysar_core.pasting.output import pasted_alike
from pysar_core.pasting.pastings import Pasted, Pasting
from pysar_core.pasting.players import new_player_name, suggested_player, suggested_players
from pysar_core.pasting.remaking import remade
from pysar_core.pasting.track_info import SequenceTracks, TrackInfo, sequence_tracks
from pysar_core.pasting.track_mapping import most_stream_tracks, picked_stream_tracks
from pysar_core.platform import Family


class Fidelity(enum.Enum):
    """Choose command preservation or rendered-output matching for converted sounds."""

    SEMANTIC = "semantic"
    OUTPUT = "output"


def paste_sound(
    source: SoundArchive,
    sound: Sound | str | int,
    target: SoundArchive,
    *,
    player: Player | None = None,
    groups: Sequence[Group] = (),
    index: int | None = None,
    directory: ExternalFiles | StrPath | None = None,
    sample_format: SampleFormat | int | None = None,
    fidelity: Fidelity = Fidelity.SEMANTIC,
    kind: type[Sound] | None = None,
    stream_tracks: Sequence[Sequence[int]] | None = None,
) -> Pasted[Sound]:
    """Copy or rebuild a sound in the target archive as one undoable edit.

    Args:
        player: Target player. None chooses a compatible player or creates one when the format permits it.
        groups: Target groups that receive the sound's resources.
        directory: Source external-file directory. None uses the source archive's paths.
        kind: Replacement playback kind. None keeps the source kind.
        stream_tracks: Sequence-track groups for a stream conversion. None combines all tracks into one stereo pair.
        sample_format: Encoding for new audio. Unsupported choices use the target default and produce a note.

    Raises:
        ArgumentError: If track groups or target selections are invalid.
        UnsupportedError: If the sound cannot be played or the target cannot accept it.
    """
    try:
        return _pasted(
            source,
            sound,
            target,
            groups=groups,
            index=index,
            player=player,
            directory=directory,
            sample_format=sample_format,
            fidelity=fidelity,
            kind=kind,
            stream_tracks=stream_tracks,
        )
    except RenderError as err:
        raise UnsupportedError(
            f"cannot render sound {sound.name if isinstance(sound, Sound) else sound!r} for pasting"
        ) from err


def _pasted(
    source: SoundArchive,
    sound: Sound | str | int,
    target: SoundArchive,
    *,
    groups: Sequence[Group],
    index: int | None,
    player: Player | None,
    directory: ExternalFiles | StrPath | None,
    sample_format: SampleFormat | int | None,
    fidelity: Fidelity,
    kind: type[Sound] | None,
    stream_tracks: Sequence[Sequence[int]] | None,
) -> Pasted[Sound]:
    if not isinstance(fidelity, Fidelity):
        raise ArgumentError(f"expected Fidelity for fidelity, got {fidelity!r}")

    old = sources.find_sound(source, sound)
    new_kind = type(old) if kind is None else kind
    if new_kind not in KINDS.values():
        raise EditError(f"unsupported paste kind {new_kind!r}")

    if capabilities_of(target).read_only:
        named = platform_named(target.family, target.platform)
        raise UnsupportedError(f"cannot paste into read-only {named} archives")

    if new_kind is WaveSound and not _has_wave_sounds(target):
        named = platform_named(target.family, target.platform)
        raise UnsupportedError(f"cannot paste wave sound {old.name!r}: {named} archives have no wave sounds")

    tracks, missing = picked_stream_tracks(source, old, target, new_kind, stream_tracks)

    with target.history.edit(f"Paste {describe(old)}"):
        chosen = players.player_for(target, old, new_kind, player)
        if same_files(source, target) and new_kind is type(old):
            copied = _copied(source, old, target, chosen, groups, index, directory)
            pasted = Pasted(copied)
        else:
            notes: list[str] = []
            pasting = Pasting(
                source=source,
                old=old,
                target=target,
                player=chosen,
                groups=groups,
                index=index,
                directory=directory,
                encoding=_encoding(target, old, new_kind, sample_format, notes),
                kind=new_kind,
                stream_tracks=tracks,
            )
            pasted = _made_anew(pasting, fidelity)
            pasted.notes += notes + missing
            _fit_priority(source, target, pasted.sound)

        pasted.notes += players.fitted(target, pasted.sound)
        return pasted


def _fit_priority(source: SoundArchive, target: SoundArchive, sound: Sound) -> None:
    """Scale a pasted sound's player priority to the range of its new archive.

    JAudio2 counts priorities up to 255 and the other families up to 127. A
    priority keeps its place in the range, so 128 of 255 becomes 64 of 127.
    """
    highest = capabilities_of(source).max_priority
    new_highest = capabilities_of(target).max_priority
    if highest != new_highest:
        target.history.set(sound, "player_priority", round(sound.player_priority * new_highest / highest))


def same_files(source: SoundArchive, target: SoundArchive) -> bool:
    """Check whether source files can be copied directly into the target.

    Cross-archive JAudio copies need rebuilding because bank IDs and effect collections belong to their source archive.
    """
    same = source.family is target.family and source.platform is target.platform
    return same and (source is target or not is_jaudio(target))


def pasted_sample_formats(target: SoundArchive, kind: type[Sound]) -> tuple[SampleFormat, ...]:
    """List encodings for new samples in default preference order.

    Stream sounds use stream encodings. Other kinds use wave encodings. A Wii
    archive whose streams are older than RSTM version 1.0 only takes DSP-ADPCM
    streams.
    """
    file_kind = FileKind.STREAM if issubclass(kind, StreamSound) else FileKind.WAVE
    formats = sample_formats(target.family, file_kind)
    if file_kind is FileKind.STREAM and target.family is Family.NW4R:
        version = target.target.version(FileKind.STREAM)
        if not rstm.ADPC_BLOCK.available_in(version):
            return (SampleFormat.DSP_ADPCM,)

    return formats


def pasteable_kinds(target: SoundArchive, sound: Sound) -> list[type[Sound]]:
    """List target playback kinds with the source kind first when supported."""
    own = type(sound)
    kinds = [own, *(kind for kind in KINDS.values() if kind is not own)]
    has_waves = _has_wave_sounds(target)
    kinds = [kind for kind in kinds if kind is not WaveSound or has_waves]
    if is_jaudio(target):
        kinds = [kind for kind in kinds if fitting_players(target, kind)]

    return kinds


def suggested_groups(target: SoundArchive, player: Player) -> list[Group]:
    """Rank groups by how many sounds they load for the given player."""

    loading: dict[int, list[Group]] = {}
    for group in target.groups:
        for file in group_files(target, group):
            loading.setdefault(id(file), []).append(group)

    counts: Counter[Group] = Counter()
    for sound in target.sounds:
        if sound.player is player and sound.file is not None:
            counts.update(loading.get(id(sound.file), []))

    return [group for group, _ in counts.most_common()]


def _copied(
    source: SoundArchive,
    old: Sound,
    target: SoundArchive,
    player: Player,
    groups: Sequence[Group],
    index: int | None,
    directory: ExternalFiles | StrPath | None,
) -> Sound:
    mapped = {old.player: player} if old.player is not None else None
    (copied,) = copy_items(source, [old], target, groups=groups, players=mapped, directory=directory)
    if index is not None:
        target.move(copied, index)

    return copied


def _made_anew(pasting: Pasting, fidelity: Fidelity) -> Pasted[Sound]:
    if fidelity is Fidelity.OUTPUT and pasting.stream_tracks is None:
        return pasted_alike(pasting)

    return remade(pasting)


def _encoding(
    target: SoundArchive, old: Sound, kind: type[Sound], sample_format: SampleFormat | int | None, notes: list[str]
) -> Encoding:
    code = sample_format_code(sample_format, target.target)
    formats = pasted_sample_formats(target, kind)
    if code in {each.code for each in formats}:
        return Encoding(code)

    default = sample_format_name(formats[0])
    asked = next(sample_format_name(each) for each in sample_formats(target.family) if each.code == code)
    files = "streams" if issubclass(kind, StreamSound) else "waves"
    notes.append(f"encoded {describe(old)} as {default}: {target.platform.value} {files} do not support {asked}")
    return Encoding(formats[0].code)


def _has_wave_sounds(archive: SoundArchive) -> bool:
    support = platform_support(archive.family, archive.platform)
    return FileKind.WAVE_SOUND in support.versions


__all__ = [
    "Fidelity",
    "Pasted",
    "SequenceTracks",
    "TrackInfo",
    "most_stream_tracks",
    "new_player_name",
    "paste_sound",
    "pasteable_kinds",
    "pasted_sample_formats",
    "sequence_tracks",
    "suggested_groups",
    "suggested_player",
    "suggested_players",
]
