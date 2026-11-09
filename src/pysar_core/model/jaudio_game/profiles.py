"""Identify JAudio games and describe their playback settings.

Loaders call detect_game() with names found in an archive. Other model code uses game_profile() to retrieve the result.
Profiles supply mixer settings and game-specific sequence behavior. Galaxy music tables are parsed during import.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pysar_core.model.jaudio_game import galaxy, galaxy2
from pysar_core.platform import Family, Platform

if TYPE_CHECKING:
    from pysar_core.model.archive import SoundArchive


@dataclass(frozen=True, slots=True)
class Fingerprint:
    """Describe required file names and an allowed sound-table layout.

    Table sections must match in order. Their groups may be any subset of the listed names.
    A stream prefix must match a strict majority of stream files. All name comparisons ignore case.
    """

    table: tuple[tuple[str, frozenset[str]], ...] = ()
    stream_prefix: str | None = None
    sequences: frozenset[str] = frozenset()
    streams: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Clues:
    """Names observed during loading. File names exclude their parent folders."""

    table: Sequence[tuple[str, Sequence[str]]] = ()
    streams: Sequence[str] = ()
    sequences: Collection[str] = ()


@dataclass(frozen=True, slots=True)
class Volumes:
    effects: float = 1.0
    music: float = 1.0
    streams: float = 1.0
    # Category gains replace the effect-manager gain for matching group names.
    categories: tuple[tuple[str, float], ...] = ()

    def of_effects(self, category: str | None) -> float:
        return dict(self.categories).get(category or "", self.effects)


@dataclass(frozen=True, slots=True)
class MuteState:
    """Track operations and stream-layer volumes for one music state.

    Attributes:
        tracks: One hexadecimal operation per track. The high bit adds automatic muting while silent.
        layer_a: First stream-layer volume. FULL_LAYER is full volume and KEEP_LAYER preserves the previous value.
        layer_b: Second stream-layer volume with the same encoding as layer_a.
    """

    tracks: str
    layer_a: int
    layer_b: int
    trigger: str = ""

    def track_state(self, track: int) -> int:
        """Return the operation without its automatic-mute flag. Missing tracks use KEEP_TRACK."""
        if not 0 <= track < len(self.tracks):
            return KEEP_TRACK

        return int(self.tracks[track], 16) & ~AUTO_MUTE


FADE_OUT, FADE_IN, MUTE, UNMUTE, KEEP_TRACK = 0, 1, 2, 3, 7
AUTO_MUTE = 0x8
FULL_LAYER = 0xFE
KEEP_LAYER = 0xFF


@dataclass(frozen=True, slots=True)
class MusicStates:
    music: frozenset[str]
    states: tuple[MuteState, ...]
    purpose: str = ""


@dataclass(frozen=True, slots=True)
class StageMusic:
    stage: str
    music: str
    scenario: int | None = None
    change: int | None = None
    state: int | None = None


@dataclass(frozen=True, slots=True)
class PortPresets:
    """Named port values and bounded searches for sound-effect variations.

    Attributes:
        reads: Every listed port must be read by the sound.
        groups: Restrict presets to these sound-set names. An empty set permits every group.
        search: Try values from zero up to this exclusive bound.
        remix: Ports for key and instrument followed by note length and velocity. None disables remix-note presets.
    """

    name: str
    reads: frozenset[int]
    presets: tuple[tuple[str, tuple[tuple[int, int], ...]], ...] = ()
    groups: frozenset[str] = frozenset()
    search: int = 0
    remix: tuple[int, int, int, int] | None = None


@dataclass(frozen=True, slots=True)
class EventTables:
    """Executable addresses and entry counts for event sound tables.

    Attributes:
        game_ids: Disc IDs known to use these addresses.
        effects: Virtual address and number of 32-bit sound-effect IDs.
        music: Virtual address and number of 32-bit music IDs.
    """

    game_ids: frozenset[str]
    effects: tuple[int, int]
    music: tuple[int, int]


def parse_states(text: str) -> tuple[MusicStates, ...]:
    """Parse grouped track states and stream-layer volumes.

    Args:
        text: Groups start with ``@`` and sound names. ``:`` lines describe their purpose.
            State rows contain hexadecimal track operations followed by two layer bytes and an optional trigger.

    Raises:
        ValueError: If a row is malformed. The message identifies its line.
    """
    found: list[MusicStates] = []
    music: list[str] = []
    purpose: list[str] = []
    states: list[MuteState] = []
    for number, original in enumerate(text.splitlines(), 1):
        line = original.strip()
        if not line:
            continue

        marker, *content = line.split(maxsplit=1)
        rest = content[0] if content else ""
        if marker == "@":
            if states:
                found.append(MusicStates(frozenset(music), tuple(states), " ".join(purpose)))
                music, purpose, states = [], [], []

            if not rest:
                raise ValueError(f"missing music names on line {number}: {line!r}")

            music.extend(rest.split())
        elif marker == ":":
            if not music:
                raise ValueError(f"description precedes music names on line {number}: {line!r}")

            purpose.append(rest)
        else:
            if not music:
                raise ValueError(f"state precedes music names on line {number}: {line!r}")

            states.append(_parse_state(line, number))

    if music:
        found.append(MusicStates(frozenset(music), tuple(states), " ".join(purpose)))

    return tuple(found)


def _parse_state(line: str, number: int) -> MuteState:
    fields = line.split(maxsplit=3)
    if len(fields) < 3:
        raise ValueError(f"expected track operations and two layer bytes on line {number}: {line!r}")

    tracks, first, second, *trigger = fields
    if not 1 <= len(tracks) <= 16 or any(char not in "0123456789abcdefABCDEF" for char in tracks):
        raise ValueError(f"expected up to 16 hexadecimal track operations on line {number}: {tracks!r}")

    try:
        layer_a, layer_b = int(first, 16), int(second, 16)
    except ValueError as error:
        raise ValueError(f"invalid layer bytes on line {number}: {first!r} {second!r}") from error

    if not 0 <= layer_a <= 0xFF or not 0 <= layer_b <= 0xFF:
        raise ValueError(f"layer bytes are outside 0..255 on line {number}: {first!r} {second!r}")

    return MuteState(tracks, layer_a, layer_b, trigger[0] if trigger else "")


def parse_stages(text: str) -> tuple[StageMusic, ...]:
    """Parse stage scenario assignments and music changes.

    Args:
        text: Rows contain a stage name followed by ``scenario`` or ``change``. A number and music name follow.
            Change rows may end with ``state`` and a state number.

    Raises:
        ValueError: If a row is malformed. The message identifies its line.
    """
    found = []
    for line_number, original in enumerate(text.splitlines(), 1):
        line = original.strip()
        if not line:
            continue

        fields = line.split()
        if len(fields) not in (4, 6):
            raise ValueError(f"expected a stage music assignment on line {line_number}: {line!r}")

        stage, kind, number, music, *state = fields
        if kind not in ("scenario", "change") or (state and (kind != "change" or state[0] != "state")):
            raise ValueError(f"invalid stage music assignment on line {line_number}: {line!r}")

        try:
            index = int(number)
            changed = int(state[1]) if state else None
        except ValueError as error:
            raise ValueError(f"invalid stage music number on line {line_number}: {line!r}") from error

        if kind == "scenario":
            found.append(StageMusic(stage, music, scenario=index))
        else:
            found.append(StageMusic(stage, music, change=index, state=changed))

    return tuple(found)


@dataclass(frozen=True, slots=True)
class GameProfile:
    """Game behavior layered over a JAudio family's default playback settings."""

    name: str
    family: Family
    fingerprint: Fingerprint = field(default_factory=Fingerprint)
    volumes: Volumes = field(default_factory=Volumes)
    # sound_sw mask for music whose chord track starts muted.
    rhythm_bit: int | None = None
    # Recognize unmarked chord tracks using sequence/jaiseq/rhythm.py.
    rhythm_by_code: bool = False
    # Sound-table sequence index. se_engine_file instead names a sequence-archive member.
    se_engine: int = 0
    se_engine_file: str | None = None
    # None preserves the family mixer gain.
    input_gain: float | None = None
    output_gain: float | None = None
    # Relative to the archive directory. None disables Info-table discovery.
    info_folder: str | None = None
    # Prefixes for a multi BGM followed by its sequence and stream.
    multi_bgm_names: tuple[str, str, str] | None = None
    music_states: tuple[MusicStates, ...] = ()
    # Stage assignments compiled into the game instead of stored in an Info table.
    stage_music: tuple[StageMusic, ...] = ()
    # Values written when starting every sound effect.
    effect_ports: tuple[tuple[int, int], ...] = ()
    port_presets: tuple[PortPresets, ...] = ()
    event_tables: EventTables | None = None
    # Sequence load-buffer size in bytes. None means unknown.
    sequence_block: int | None = None
    # None uses the platform detected from the files.
    platform: Platform | None = None
    # Callback answers by sync_cpu argument. Unlisted arguments return zero.
    # None means no callback is installed and sync_cpu returns 0xFFFF.
    sync_answers: tuple[tuple[int, int], ...] | None = None
    # None uses the family dialect.
    sequence_dialect: str | None = None
    # Fallback direct-release code for oscillators without a release table. Zero stops immediately.
    stop_release: int = 0

    @property
    def known(self) -> bool:
        return self not in UNKNOWN.values()


GALAXY_TABLE = (
    (
        "SE",
        frozenset(
            {
                "SYSTEM",
                "PLAYER_VOICE",
                "PLAYER_MOTION",
                "BOSS_VOICE",
                "BOSS_MOTION",
                "OBJECT",
                "ATMOSPHERE",
                "DEMO",
                "ENEMY_VOICE",
                "ENEMY_MOTION",
                "SUPPORTER_VOICE",
                "SUPPORTER_MOTION",
                "REMIX_SEQ",
                "HOME_BUTTON_MENU",
            }
        ),
    ),
    ("BGM", frozenset({"MAIN_BGM", "MULTI_BGM"})),
    ("STREAM", frozenset({"0"})),
)
# Master gains from AudParams and the rhythm-music flag from AudSoundInfo.
GALAXY_VOLUMES = Volumes(effects=1.2, music=1.2, streams=2.6)
GALAXY_RHYTHM = 0x0001

# DSP gain set by Galaxy's setDSPLevel.
GALAXY_OUTPUT_GAIN = 0.9
# AudParams::maxSeqDataSize in Galaxy. Galaxy 2 is assumed to share this bound.
# Its largest observed sequence is 0xA0E0 bytes.
GALAXY_SEQUENCE_BLOCK = 0xDAC0
GALAXY_INFO = "Info"
# Both games pair MBGM_X with BGM_X and STM_X in cMultiBgmSet or MultiBgmInfo.bcsv.
GALAXY_MULTI_BGM = ("MBGM_", "BGM_", "STM_")
# AudSoundObject::setCutoffToPort uses 0x7F when the scene applies no filter.
GALAXY_EFFECT_PORTS = ((10, 0x7F),)
# AudSoundObject::setMapCodeToPort encodes (sound code - 1) using division by 7 and a remainder scaled by 12.
# Ground names follow Luma's Workshop's Collision Values list.
GALAXY_2_GROUNDS = (
    "Soil",
    "Lawn",
    "Stone",
    "Marble",
    "WoodThick",
    "WoodThin",
    "Metal",
    "Snow",
    "Ice",
    "Shallow",
    "Sand",
    "Beach",
    "Carpet",
    "Mud",
    "Honey",
    "MetalHeavy",
    "Marble_Snow",
    "Marble_Soil",
    "Metal_Soil",
    "Cloud",
    "Marble_Beach",
    "Marble_Sand",
)
GROUND_ROW = 7
GROUND_STEP = 12


def _ground(code: int, name: str) -> tuple[str, tuple[tuple[int, int], ...]]:
    row, column = divmod(code - 1, GROUND_ROW)
    return f"Ground {code}: {name}", ((12, row), (11, column * GROUND_STEP))


def _galaxy_ports(grounds: Sequence[str]) -> tuple[PortPresets, ...]:
    return (
        PortPresets("Remix note", frozenset({11, 12, 14, 15}), remix=(11, 12, 14, 15)),
        # The remix sequencer's other sounds, like SE_RS_REMIX_NOTE_GET, read only the key and instrument.
        # Only the remix sequencer plays this group, and it writes these ports from the remix table.
        PortPresets("Remix note", frozenset({11, 12}), groups=frozenset({"REMIX_SEQ"}), remix=(11, 12, 14, 15)),
        PortPresets(
            "Ground",
            frozenset({11, 12}),
            tuple(_ground(code, name) for code, name in enumerate(grounds, 1)),
            groups=frozenset({"PLAYER_MOTION"}),
        ),
        PortPresets("Luigi", frozenset({12}), (("Luigi's voice", ((12, 20),)),), groups=frozenset({"PLAYER_VOICE"})),
        # These ports carry levelA/levelB values such as collected star chips or rainbow-note timers.
        PortPresets("Level", frozenset({11}), search=16),
        PortPresets("Level", frozenset({13}), search=16),
    )


SUPER_MARIO_GALAXY_2 = GameProfile(
    "Super Mario Galaxy 2",
    Family.JAUDIO2,
    Fingerprint(GALAXY_TABLE, stream_prefix="smg2_"),
    GALAXY_VOLUMES,
    GALAXY_RHYTHM,
    rhythm_by_code=True,
    output_gain=GALAXY_OUTPUT_GAIN,
    sequence_block=GALAXY_SEQUENCE_BLOCK,
    info_folder=GALAXY_INFO,
    multi_bgm_names=GALAXY_MULTI_BGM,
    music_states=parse_states(galaxy2.MUTE_STATES),
    effect_ports=GALAXY_EFFECT_PORTS,
    port_presets=_galaxy_ports(GALAXY_2_GROUNDS),
)
SUPER_MARIO_GALAXY = GameProfile(
    "Super Mario Galaxy",
    Family.JAUDIO2,
    Fingerprint(GALAXY_TABLE),
    GALAXY_VOLUMES,
    GALAXY_RHYTHM,
    rhythm_by_code=True,
    output_gain=GALAXY_OUTPUT_GAIN,
    sequence_block=GALAXY_SEQUENCE_BLOCK,
    info_folder=GALAXY_INFO,
    multi_bgm_names=GALAXY_MULTI_BGM,
    music_states=parse_states(galaxy.MUTE_STATES),
    stage_music=parse_stages(galaxy.STAGE_MUSIC),
    effect_ports=GALAXY_EFFECT_PORTS,
    # Galaxy 1 lacks community names for these numbered ground sound codes.
    port_presets=_galaxy_ports([f"code {code}" for code in range(1, 18)]),
)
# GCKart.baa uses MAIN_BGM for both its music group and its stream group.
DOUBLE_DASH_TABLE = (
    ("TYPE_SE", frozenset({"SE_ENGINE", "SE_KART", "SE_SYSTEM", "SE_VOICE", "SE_ENV"})),
    ("TYPE_BGM", frozenset({"MAIN_BGM"})),
    ("TYPE_STREAM", frozenset({"MAIN_BGM"})),
)
# US GameAudio::Main::updateBgmVolume at 0x8011684C applies separate sequence and stream multipliers.
# Category gains are from setRaceSeVolume in one-player mode via GameAudioParam::setPlayerMode.
# Multiplayer reduces most category gains. The sound-effect manager stays at 1.0.
DOUBLE_DASH_VOLUMES = Volumes(
    effects=1.0,
    music=1.3 * 1.5,
    streams=1.3 * 1.2,
    categories=(("SE_ENGINE", 1.2), ("SE_KART", 1.75), ("SE_SYSTEM", 1.8), ("SE_VOICE", 1.6), ("SE_ENV", 1.4)),
)
# Default DSP master volume passed to setDSPLevel.
DOUBLE_DASH_OUTPUT_GAIN = 1.4
# GameAudio::Main::processSeqCallback answers sync_cpu 10 with 1 after loading. Other arguments return zero.
DOUBLE_DASH_SYNC = ((10, 1),)
# JASOscillator::release uses a 16-tick fade when no release table or direct release is present.
# Galaxy stops such oscillators immediately.
DOUBLE_DASH_STOP_RELEASE = 0x10
MARIO_KART_DOUBLE_DASH = GameProfile(
    "Mario Kart: Double Dash!!",
    Family.JAUDIO2,
    Fingerprint(DOUBLE_DASH_TABLE),
    DOUBLE_DASH_VOLUMES,
    output_gain=DOUBLE_DASH_OUTPUT_GAIN,
    platform=Platform.GAMECUBE,
    sync_answers=DOUBLE_DASH_SYNC,
    stop_release=DOUBLE_DASH_STOP_RELEASE,
)
# JAIGlobalParameter supplies inputGainDown and outputGainUp to Jac_SetMixerLevel.
# The US executable stores 227 event SE IDs at 0x8038E728 followed by 54 BGM IDs at 0x8038EAB4.
# The first BGM is Demo_FirstMon at sequence ID 0x8000001B. Other releases are searched by table size.
LUIGIS_MANSION = GameProfile(
    "Luigi's Mansion",
    Family.JAUDIO1,
    Fingerprint(sequences=frozenset({"LuigiSe.bms"})),
    # sync_cpu 4 supplies an effect-bus choice through category port 15. It changes no notes and needs no preset.
    input_gain=0.5,
    output_gain=1.2,
    event_tables=EventTables(frozenset({"GLME01"}), effects=(0x8038E728, 227), music=(0x8038EAB4, 54)),
)

# PSGame::PikSceneMgr and PSSystem::SeSeq select se.bms by name within Seqs/Seq.arc.
# Scenes also select music by archive member name instead of through the sound table.
PIKMIN_2_STREAMS = frozenset({"title.w.32.c4.ast", "ff_treasureget.w.32.c4.ast", "dayend_n.w.32.c4.ast"})
PIKMIN_2 = GameProfile(
    "Pikmin 2",
    Family.JAUDIO1,
    Fingerprint(streams=PIKMIN_2_STREAMS),
    se_engine_file="se.bms",
    sequence_dialect="JASystem",
)

# Try the specific Galaxy 2 fingerprint before the shared Galaxy table layout.
GAMES: tuple[GameProfile, ...] = (
    SUPER_MARIO_GALAXY_2,
    SUPER_MARIO_GALAXY,
    MARIO_KART_DOUBLE_DASH,
    LUIGIS_MANSION,
    PIKMIN_2,
)
UNKNOWN: dict[Family, GameProfile] = {
    Family.JAUDIO1: GameProfile("A JAudio1 game", Family.JAUDIO1),
    Family.JAUDIO2: GameProfile("A JAudio2 game", Family.JAUDIO2),
}


def detect_game(family: Family, clues: Clues, games: Sequence[GameProfile] = GAMES) -> GameProfile:
    """Return the first matching profile or the family's generic profile."""
    for game in games:
        if game.family is family and fits(game.fingerprint, clues):
            return game

    return UNKNOWN[family]


def fits(fingerprint: Fingerprint, clues: Clues) -> bool:
    """Match required names without case sensitivity. Empty requirements impose no restriction."""
    if fingerprint.table and not _table_fits(fingerprint.table, clues.table):
        return False

    prefix = fingerprint.stream_prefix
    if prefix is not None:
        named = [name for name in clues.streams if _folded(name).startswith(_folded(prefix))]
        if not clues.streams or len(named) * 2 <= len(clues.streams):
            return False

    sequences = {_folded(name) for name in clues.sequences}
    if not all(_folded(name) in sequences for name in fingerprint.sequences):
        return False

    streams = {_folded(name) for name in clues.streams}
    return all(_folded(name) in streams for name in fingerprint.streams)


def _table_fits(wanted: tuple[tuple[str, frozenset[str]], ...], table: Sequence[tuple[str, Sequence[str]]]) -> bool:
    if len(table) != len(wanted):
        return False

    for (name, groups), (wanted_name, wanted_groups) in zip(table, wanted, strict=True):
        allowed = {_folded(group) for group in wanted_groups}
        if _folded(name) != _folded(wanted_name):
            return False

        if any(_folded(group) not in allowed for group in groups):
            return False

    return True


def _folded(name: str) -> str:
    return name.casefold()


def game_profile(archive: "SoundArchive") -> GameProfile | None:
    """Return the profile chosen during loading. Other archive families have no profile."""
    # Adapter package initialization imports profiles through its layouts.
    from pysar_core.model.jaudio1.layout import layout_of as jaudio1_layout
    from pysar_core.model.jaudio2.layout import layout_of as jaudio2_layout

    if archive.family is Family.JAUDIO2:
        found = jaudio2_layout(archive)
        return None if found is None else found.game

    if archive.family is Family.JAUDIO1:
        layout = jaudio1_layout(archive)
        return None if layout is None else layout.game

    return None
