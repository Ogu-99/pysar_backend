"""Choose JAudio port inputs from game profiles and trial playback.

Both generations read caller inputs through track ports. JAudio1 sound effects also use reserved dispatch ports that
must keep their engine-assigned values. Preset discovery omits those ports and bounds trial playback per sound.
"""

from collections.abc import Iterator, Mapping

from pysar_core.errors import PysarCoreError
from pysar_core.formats.jaudio.remix import Brs
from pysar_core.model import SoundArchive
from pysar_core.model.families import se_code
from pysar_core.model.items import SequenceSound, Sound
from pysar_core.model.jaudio1.layout import layout_of as jaudio1_layout
from pysar_core.model.jaudio_game.music import game_tables, group_of
from pysar_core.model.jaudio_game.profiles import PortPresets, game_profile
from pysar_core.platform import Family
from pysar_core.playback.options import Variation
from pysar_core.playback.sequences import played_sequence, sequence_player
from pysar_core.rendering.engine import file_values
from pysar_core.sequence.commands import Command
from pysar_core.sequence.events import NoteOn, TrackChange
from pysar_core.sequence.jaiseq.bytecode import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.commands import Instruction, Opcode, Register
from pysar_core.sequence.jaiseq.jaudio1.opcodes import Opcode1
from pysar_core.sequence.jaiseq.listing import reached
from pysar_core.sequence.jaiseq.registers import PORT_REGISTERS, SpecialRegister
from pysar_core.sequence.playing import perform

# Trial playback is capped in sequence ticks and across all rules for one sound.
PLAYED_TICKS = 480
MOST_TRIES = 48
# JAudio1 writes these request ports to dispatch each sound effect. They are not caller inputs.
JAUDIO1_DISPATCH = frozenset({0, 2, 3, 4, 6})

Outcome = tuple[tuple[object, ...], frozenset[tuple[object, ...]]]


def ports_read(archive: SoundArchive, sound: Sound) -> frozenset[int]:
    """Find caller input ports read by a sequence.

    JAudio1 dispatch ports are excluded. Unreadable code and unsupported sequence languages return an empty set.
    """
    if not isinstance(sound, SequenceSound):
        return frozenset()

    if archive.family is Family.JAUDIO1:
        try:
            found = se_code(archive, sound)
        except PysarCoreError:
            return frozenset()
        if found is None:
            return frozenset()

        engine, start = found
        return _reads(engine, start, Opcode1.READ_PORT) - JAUDIO1_DISPATCH

    if archive.family is not Family.JAUDIO2:
        return frozenset()

    try:
        played = played_sequence(archive, sound)
    except PysarCoreError:
        return frozenset()

    if not isinstance(played.sequence, JaiSequence):
        return frozenset()

    return _reads(played.sequence, played.start, Opcode.READ_PORT)


def _reads(sequence: JaiSequence, start: str | Command, read_port: int) -> frozenset[int]:
    ports: set[int] = set()
    for item in reached(sequence, start):
        if not isinstance(item, Instruction):
            continue

        port = item.operands[0] if item.operands else None
        if item.opcode == read_port and isinstance(port, int):
            ports.add(port)

        for operand in item.operands:
            if isinstance(operand, Register) and operand.number in PORT_REGISTERS:
                ports.add(operand.number - SpecialRegister.PORTS)

    return frozenset(ports)


def port_variations(archive: SoundArchive, sound: Sound) -> list[Variation]:
    """List applicable named presets and distinct outcomes from bounded trial playback."""
    profile = game_profile(archive)
    if profile is None or not isinstance(sound, SequenceSound):
        return []

    reads = ports_read(archive, sound)
    if not reads:
        return []

    group = _group(archive, sound)
    variations: list[Variation] = []
    covered: set[int] = set()
    tries = 0
    for rule in profile.port_presets:
        if not rule.reads <= reads or rule.reads <= covered:
            continue

        if rule.groups and group not in rule.groups:
            continue

        presets = [Variation(ports=dict(values), description=name) for name, values in rule.presets]
        if rule.remix is not None:
            presets.extend(_remix_presets(archive, sound, rule.remix))

        if rule.search and tries < MOST_TRIES:
            searched, attempted = _searched(archive, sound, rule, MOST_TRIES - tries)
            tries += attempted
            presets.extend(searched)

        variations.extend(presets)
        if presets or not rule.search:
            covered |= rule.reads

    return variations


def _group(archive: SoundArchive, sound: Sound) -> str | None:
    if archive.family is Family.JAUDIO2:
        return group_of(archive, sound)

    layout = jaudio1_layout(archive)
    found = None if layout is None else layout.id_of(sound)
    return None if found is None else str(found.category)


def _remix_presets(
    archive: SoundArchive, sound: SequenceSound, ports: tuple[int, int, int, int]
) -> Iterator[Variation]:
    tables = game_tables(archive)
    remix = None if tables is None else tables.remix()
    track = _remix_track(archive, sound, ports)
    if remix is None or track is None:
        return

    yield from _melody_notes(remix, track, ports)


def _remix_track(archive: SoundArchive, sound: SequenceSound, ports: tuple[int, int, int, int]) -> int | None:
    # Remix melodies assign tracks by the order of sounds that read this port set.
    wanted = frozenset(ports)
    place = 0
    for each in _set_of(archive, sound):
        if each is sound:
            return place

        if isinstance(each, SequenceSound) and wanted <= ports_read(archive, each):
            place += 1

    return None


def _set_of(archive: SoundArchive, sound: Sound) -> list[Sound]:
    for sound_set in archive.sound_sets:
        if any(each is sound for each in sound_set.sounds):
            return list(sound_set.sounds)

    return []


def _melody_notes(remix: Brs, track: int, ports: tuple[int, int, int, int]) -> Iterator[Variation]:
    key_port, instrument_port, length_port, velocity_port = ports
    seen = set()
    for number, melody in enumerate(remix.melodies):
        if track >= len(melody.tracks):
            continue

        melody_track = melody.tracks[track]
        first = next((key for key in melody_track.keys if key.plays), None)
        if first is None:
            continue

        values = {
            key_port: first.key,
            instrument_port: melody_track.instrument & 0xFFFF,
            length_port: first.length & 0xFFFF,
            velocity_port: first.velocity,
        }
        key = tuple(sorted(values.items()))
        if key not in seen:
            seen.add(key)
            description = f"Remix melody {number}: key {first.key}, velocity {first.velocity}"
            yield Variation(ports=values, description=description)


def _searched(
    archive: SoundArchive, sound: SequenceSound, rule: PortPresets, max_tries: int
) -> tuple[list[Variation], int]:
    (port,) = rule.reads
    own = _outcome(archive, sound, {})
    if own is None:
        return [], 0

    seen = {own}
    variations = []
    tries = min(rule.search, max_tries)
    for value in range(tries):
        outcome = _outcome(archive, sound, {port: value})
        if outcome is not None and outcome not in seen:
            seen.add(outcome)
            variations.append(Variation(ports={port: value}, description=f"{rule.name} {value}"))

    return variations, tries


def _outcome(archive: SoundArchive, sound: SequenceSound, ports: Mapping[int, int]) -> Outcome | None:
    try:
        player = sequence_player(archive, sound, Variation(ports=dict(ports)))
        with file_values():
            events = perform(player, max_ticks=PLAYED_TICKS).events
    except PysarCoreError:
        return None

    notes = tuple(
        (event.track, event.key, event.program, event.velocity) for event in events if isinstance(event, NoteOn)
    )
    changes = frozenset(
        (event.track, event.parameter, event.value, event.lfo) for event in events if isinstance(event, TrackChange)
    )
    return notes, changes
