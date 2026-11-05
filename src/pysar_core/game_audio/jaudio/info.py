"""Describe JAudio game behavior beyond the sound archive's own tables.

Display sections combine game-profile metadata with companion files and sequence inspection. Unknown games return empty
sections. Callers can pass an open model or any source accepted by the root opening API.
"""

from dataclasses import dataclass

from pysar_core.errors import PysarCoreError, UnsupportedError
from pysar_core.formats.jaudio import cit
from pysar_core.game_audio.jaudio.music import MultiParts, multi_parts, music_variations
from pysar_core.game_audio.jaudio.ports import port_variations, ports_read
from pysar_core.model import SoundArchive, sources
from pysar_core.model.families import played_value
from pysar_core.model.items import SequenceSound, Sound, StreamSound
from pysar_core.model.jaudio1 import report as jaudio1_report
from pysar_core.model.jaudio2 import report as jaudio_report
from pysar_core.model.jaudio_game import dol_tables, music
from pysar_core.model.jaudio_game.profiles import (
    FADE_IN,
    FADE_OUT,
    FULL_LAYER,
    KEEP_LAYER,
    KEEP_TRACK,
    MUTE,
    UNMUTE,
    MuteState,
    game_profile,
)
from pysar_core.model.sources import SoundSelector
from pysar_core.opening import Source, open
from pysar_core.platform import Family
from pysar_core.playback.options import Variation
from pysar_core.playback.sequences import played_sequence
from pysar_core.sequence.commands import FULL_VOLUME, Command
from pysar_core.sequence.jaiseq import Sequence as JaiSequence
from pysar_core.sequence.jaiseq.commands import Instruction, Opcode
from pysar_core.sequence.jaiseq.listing import reached
from pysar_core.sequence.jaiseq.rhythm import CHORD_PATH

MOST_CHORDS = 24
MOST_LISTED = 40
# MultiBgmSet loop offsets use a fixed 48 kHz sample clock.
MULTI_BGM_RATE = 48000
PERCENT = 100


@dataclass(frozen=True, slots=True)
class GameSection:
    title: str
    facts: tuple[tuple[str, str], ...] = ()
    lines: tuple[str, ...] = ()


def _open_archive(source: Source) -> SoundArchive:
    archive = open(source)
    if not isinstance(archive, SoundArchive):
        raise UnsupportedError(f"cannot read game information from file type {archive.magic!r}")

    return archive


def game_info(source: Source, name: SoundSelector) -> list[GameSection]:
    """Describe game-specific playback. Unknown games return no sections."""
    archive = _open_archive(source)
    sound = sources.find_sound(archive, name)
    if archive.family is Family.JAUDIO1:
        ports = _ports(archive, sound)
        return _jaudio1_info(archive, sound) + ([ports] if ports is not None else [])

    if archive.family is not Family.JAUDIO2 or game_profile(archive) is None:
        return []

    sections = [
        _volume(archive, sound),
        _multi_bgm(archive, sound),
        _states(archive, sound),
        _stages(archive, sound),
        _chords(archive, sound),
        _effect(archive, sound),
        _ports(archive, sound),
    ]
    return [section for section in sections if section is not None]


def game_name(source: Source, name: SoundSelector) -> str | None:
    """Combine known event names with the archive sound name.

    Returns:
        None when no game event name is known for this sound.
    """
    archive = _open_archive(source)
    sound = sources.find_sound(archive, name)
    names = game_names(archive, sound)
    if not names:
        return None

    return f"{', '.join(names)}: {sound.name}"


def game_names(archive: SoundArchive, sound: Sound) -> list[str]:
    """Return the game event names associated with this archive sound."""
    if archive.family is not Family.JAUDIO1:
        return []

    return dol_tables.event_names(archive, sound)


def game_variations(source: Source, name: SoundSelector) -> list[Variation]:
    """Collect profile-defined music states and applicable port presets."""
    archive = _open_archive(source)
    sound = sources.find_sound(archive, name)
    if game_profile(archive) is None:
        return []

    return music_variations(archive, sound) + port_variations(archive, sound)


def _volume(archive: SoundArchive, sound: Sound) -> GameSection | None:
    stated = music.bgm_volume(archive, sound)
    if stated is None:
        return None

    played = played_value(archive, sound, "volume")
    facts = (
        ("Game volume", f"{stated} of 255 (BgmParam), not the table's {sound.volume}"),
        ("Plays at", f"{played:.0f} of {FULL_VOLUME}, with the game's master volume"),
    )
    return GameSection("Volume", facts)


def _multi_bgm(archive: SoundArchive, sound: Sound) -> GameSection | None:
    parts = multi_parts(archive, sound)
    if parts is None:
        users = [multi.name for multi in music.multi_bgms_with(archive, sound)]
        if not users:
            return None

        return GameSection("Multi BGM", (("Plays in", ", ".join(users)),))

    multi = parts.multi
    sequence = multi.sequence if parts.sequence is not None else f"{multi.sequence}?"
    facts = [("Stream", parts.stream.name or ""), ("Sequence", sequence)]
    if multi.beat_ratio is not None:
        beats = f"{multi.intro_beats} before a loop of {multi.loop_beats}"
        facts.append(("Beats", f"{beats}, at {multi.beat_ratio:g} times the tempo"))

    if multi.loop_start is not None and multi.loop_end is not None:
        start = multi.loop_start / MULTI_BGM_RATE
        end = multi.loop_end / MULTI_BGM_RATE
        facts.append(("Stream loop", f"{start:.2f} s to {end:.2f} s"))

    facts.append(("Layers", _layers_text(parts)))
    return GameSection("Multi BGM", tuple(facts))


def _layers_text(parts: MultiParts) -> str:
    layers = parts.layers()
    if layers is None:
        return "The stream plays at full as it starts"

    shown = ", ".join(f"{letter} at {gain * PERCENT:.0f} %" for letter, gain in zip("AB", layers, strict=False))
    return f"{shown} as it starts"


def _states(archive: SoundArchive, sound: Sound) -> GameSection | None:
    states = music.music_states(archive, sound)
    if states is None:
        return None

    lines = []
    seen = set()
    for number, state in enumerate(states.states):
        text = _state_text(state)
        if (text, state.trigger) in seen:
            continue

        seen.add((text, state.trigger))
        trigger = f" ({state.trigger})" if state.trigger else ""
        start = " (initial)" if number == 0 else ""
        lines.append(f"State {number}{trigger}{start}: {text}")

    facts = (("What they do", states.purpose),) if states.purpose else ()
    return GameSection("Music states", facts, tuple(lines))


_TRACK_STATES = {FADE_OUT: "silent", FADE_IN: "heard", MUTE: "muted", UNMUTE: "heard"}


def _state_text(state: MuteState) -> str:
    groups: dict[str, list[int]] = {}
    for track in range(len(state.tracks)):
        track_state = state.track_state(track)
        if track_state != KEEP_TRACK:
            groups.setdefault(_TRACK_STATES.get(track_state, "kept"), []).append(track)

    parts = [f"{_tracks_text(tracks)} {what}" for what, tracks in groups.items()]
    for letter, value in (("A", state.layer_a), ("B", state.layer_b)):
        if value != KEEP_LAYER:
            parts.append(f"layer {letter} at {value / FULL_LAYER * PERCENT:.0f} %")

    return ", ".join(parts) or "nothing changes"


def _tracks_text(tracks: list[int]) -> str:
    if len(tracks) == 1:
        return f"track {tracks[0]}"

    runs = []
    start = previous = tracks[0]
    for track in [*tracks[1:], None]:
        if track is not None and track == previous + 1:
            previous = track
            continue

        runs.append(f"{start}" if start == previous else f"{start} to {previous}")
        if track is not None:
            start = previous = track

    return "tracks " + ", ".join(runs)


def _stages(archive: SoundArchive, sound: Sound) -> GameSection | None:
    found = music.stages_of(archive, sound)
    if not found:
        return None

    lines = []
    for stage, via in found[:MOST_LISTED]:
        if stage.scenario is not None:
            when = "every scenario" if stage.scenario == 0 else f"scenario {stage.scenario}"
        else:
            state = "" if stage.state is None else f", state {stage.state}"
            when = f"music change {stage.change}{state}"

        through = f", as {via}" if via else ""
        lines.append(f"{stage.stage}: {when}{through}")

    more = len(found) - MOST_LISTED
    if more > 0:
        lines.append(f"and {more} more")

    return GameSection("Stages", (), tuple(lines))


def _chords(archive: SoundArchive, sound: Sound) -> GameSection | None:
    found = music.chord_table_of(archive, sound)
    if found is None:
        return None

    name, table = found
    counts = f"{len(table.chords)} chords and {len(table.scales)} pairs of scales"
    facts = [("Chord table", f"{name}: {counts}")]
    played = _chords_played(archive, sound, table)
    if played:
        facts.append(("Chords as it plays", ", ".join(played)))

    return GameSection("Chords", tuple(facts))


def _chords_played(archive: SoundArchive, sound: Sound, table: cit.Cit) -> list[str]:
    if not isinstance(sound, SequenceSound):
        return []

    try:
        played = played_sequence(archive, sound)
    except PysarCoreError:
        return []

    sequence = played.sequence
    if not isinstance(sequence, JaiSequence):
        return []

    start = _chord_track(sequence, played.start)
    if start is None:
        return []

    # Rhythm sequences use program operands as chord indices. File order avoids choosing a live music state.
    positions = sequence.positions()
    commands = sorted(reached(sequence, start), key=lambda item: positions.get(item, 0))
    picked: list[int] = []
    for command in commands:
        if not isinstance(command, Instruction) or command.opcode != Opcode.PRG:
            continue

        number = command.operands[0]
        if isinstance(number, int) and number not in picked:
            picked.append(number)

    names = [table.chords[number].name for number in picked[:MOST_CHORDS] if number < len(table.chords)]
    return names + (["…"] if len(picked) > MOST_CHORDS else [])


def _chord_track(sequence: JaiSequence, start: str | Command) -> Command | None:
    # The rhythm parser uses the nested child-zero path rather than the ordinary instrument track.
    first = sequence.labels.get(start) if isinstance(start, str) else start
    for _ in CHORD_PATH:
        if first is None:
            return None

        first = _opened_child(sequence, first)

    return first


def _opened_child(sequence: JaiSequence, start: Command) -> Command | None:
    index = sequence.positions().get(start)
    commands = sequence.commands
    while index is not None and index < len(commands):
        command = commands[index]
        if isinstance(command, Instruction):
            if command.opcode == Opcode.FINISH:
                return None

            target = command.operands[-1] if command.operands else None
            opens = command.opcode == Opcode.OPEN_TRACK and command.operands[0] == 0
            if opens and isinstance(target, Command):
                return target

        index += 1

    return None


def _effect(archive: SoundArchive, sound: Sound) -> GameSection | None:
    instruments = music.instruments_of(archive, sound)
    actions = music.actions_of(archive, sound)
    if not instruments and not actions:
        return None

    facts = []
    if instruments:
        loaded = ", ".join(
            f"{each.name} (bank {each.bank}, program {each.program})" for each in instruments[:MOST_LISTED]
        )
        facts.append(("Instruments the game loads", loaded))

    lines = []
    for row in actions[:MOST_LISTED]:
        joint = f" at {row['JointName']}" if row.get("JointName") else ""
        lines.append(f"{row.get('ObjName')}: {row.get('TriggerName')}{joint}")

    if len(actions) > MOST_LISTED:
        lines.append(f"and {len(actions) - MOST_LISTED} more")

    return GameSection("Played by", tuple(facts), tuple(lines))


def _ports(archive: SoundArchive, sound: Sound) -> GameSection | None:
    reads = ports_read(archive, sound)
    if not reads:
        return None

    facts = [("Ports it reads", ", ".join(map(str, sorted(reads))))]
    if archive.family is Family.JAUDIO1:
        facts.append(("Besides", "those the SE engine is started through"))

    profile = game_profile(archive)
    for port, value in profile.effect_ports if profile is not None else ():
        if port in reads:
            facts.append((f"Port {port}", f"0x{value:02X}, as the game starts it"))

    return GameSection("Game inputs", tuple(facts))


def _jaudio1_info(archive: SoundArchive, sound: Sound) -> list[GameSection]:
    profile = game_profile(archive)
    if profile is None or profile.event_tables is None:
        return []

    found = dol_tables.event_sounds(archive)
    if found is None:
        hint = "Put the disc's main.dol (sys/main.dol) or its image next to AudioRes"
        return [GameSection("Events", (("Event numbers", hint),))]

    names = dol_tables.event_names(archive, sound)
    if not names:
        return []

    facts = (("Event numbers", ", ".join(names)), ("Read from", found.source))
    return [GameSection("Events", facts)]


def archive_info(source: Source) -> list[GameSection]:
    """Describe available game tables. Unknown profiles return no sections."""
    archive = _open_archive(source)
    profile = game_profile(archive)
    if profile is None:
        return []

    if archive.family is Family.JAUDIO1:
        found = dol_tables.event_sounds(archive)
        if profile.event_tables is None:
            return []

        if found is None:
            return [GameSection("Game", (("Events", "No main.dol found near AudioRes"),))]

        counted = (
            ("Sound effects of events", str(len(found.effects))),
            ("Music of events", str(len(found.music))),
            ("Read from", found.source),
        )
        return [GameSection("Game", counted)]

    lines = [f"{name}: {rows} rows ({', '.join(fields)})" for name, rows, fields in music.table_summary(archive)]
    facts = [
        ("Multi BGMs", str(len(music.multi_bgms(archive)))),
        ("Music of stages", str(len(music.stage_music(archive)))),
        ("Music with states", str(len(profile.music_states))),
    ]
    tables = music.game_tables(archive)
    if tables is not None:
        facts.append(("Chord tables", str(len(tables.chord_files()))))
        melodies = tables.melodies().table
        if melodies is not None:
            facts.append(("Melodies (ME)", str(len(melodies.names))))

        remix = tables.remix()
        if remix is not None:
            facts.append(("Remix melodies", str(len(remix.melodies))))

    return [GameSection("Game", tuple(facts), tuple(lines))]


def loaded_info(source: Source) -> list[GameSection]:
    """Describe the detected game and its BAA or AAF storage layout."""
    archive = _open_archive(source)
    if archive.family is Family.JAUDIO1:
        loaded = jaudio1_report.loaded_facts(archive)
    else:
        loaded = jaudio_report.loaded_facts(archive)

    return [GameSection("Archive", tuple(loaded))] if loaded else []


def stream_of_multi(archive: SoundArchive, sound: Sound) -> StreamSound | None:
    """Find a multi BGM's stream. Return None when the pairing is absent or unresolved."""
    parts = multi_parts(archive, sound)
    return None if parts is None else parts.stream
