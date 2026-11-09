"""Read the structure around a game's Alto recordings: sound events, resource packs, groups, buses and attenuation.

An Alto game keeps its sound data in a Sound folder next to SLink2. find_sound_folder() locates it from any path inside
the dump. Structure.open() reads the small tables at once. index() reads every SLink user and links events, music and
recordings, which takes about a second for a large game, so callers run it when a view first needs it.

Everything is discovered from the files themselves. Users are stored by name hash only, so names come from the
resource lists, the BGM catalog and resource file names. Users whose name none of them gives keep a hash label.
Folders with Pilot and Product variants use the Product files.

    >>> structure = Structure.open(find_sound_folder(path))
    >>> index = structure.index(recording_names)
    >>> index.events[0].key
    'Jump'
"""

import time
import zlib
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from pysar_core.errors import FormatError, PysarCoreError
from pysar_core.formats import agst, byml, sarc, slink, zstd
from pysar_core.game_audio.alto.sound_events import Recordings, recordings, roots

# Folders up from the opened path that are searched for the Sound folder
SEARCH_DEPTH = 12
# A dump's root folder. The search stops there.
DUMP_ROOTS = ("romfs", "RomFS", "exefs", "ExeFS")
# Users kept parsed. index() reads all of them once without keeping them, since a large game's users hold over a
# million objects and keeping them makes every full garbage collection slow.
CACHED_USERS = 64
ATTENUATION_KINDS = {b"AATN": "attenuation", b"AROC": "curve", b"AACL": "culling"}


@dataclass(frozen=True, slots=True)
class SoundUser:
    """An SLink user. name is empty when no file in the game gives it."""

    name: str
    name_hash: int

    @property
    def label(self) -> str:
        return self.name or f"{self.name_hash:08X}"


@dataclass(frozen=True, slots=True)
class SoundEvent:
    """A root call that the game starts by key or through a trigger.

    recordings are the known recordings it can play. missing are stored names that match none of them. group is the
    GroupName of its first asset with one, or the user's.
    """

    index: int
    user: int
    call: int
    key: str
    recordings: tuple[str, ...]
    missing: tuple[str, ...]
    group: str | None
    distance: str | None
    triggers: tuple[slink.Trigger, ...]


@dataclass(frozen=True, slots=True)
class ResourcePack:
    """The resource files the game loads together for an SLink user. Names keep their .bars suffix."""

    user: str
    resources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BusSend:
    destination: str
    volume: float


@dataclass(frozen=True, slots=True)
class Bus:
    """A mix bus. channels and volume are None when the bus table doesn't give them, like for FinalMix."""

    name: str
    channels: int | None
    volume: float | None
    effects: tuple[str, ...]
    sends: tuple[BusSend, ...]


@dataclass(frozen=True, slots=True)
class Attenuation:
    """A named distance setting. kind is attenuation, curve, culling or None for unread entries."""

    name: str
    kind: str | None
    archive: str


@dataclass(frozen=True, slots=True)
class Music:
    """A BGM catalog event with the SLink keys its graph plays."""

    name: str
    user: str
    keys: tuple[str, ...]
    recordings: tuple[str, ...] = ()


@dataclass(slots=True)
class Index:
    """Events and music linked to recordings. uses maps a recording to event indices and music names."""

    events: list[SoundEvent]
    music: list[Music]
    event_uses: dict[str, list[int]] = field(default_factory=dict)
    music_uses: dict[str, list[str]] = field(default_factory=dict)
    known: Recordings = field(default_factory=lambda: Recordings(()))


def find_sound_folder(path: Path) -> Path | None:
    """Find the Sound folder an opened Alto path belongs to, or None outside a game dump.

    The folder must have an SLink2 folder beside it. An opened folder may also hold it as Sound or romfs/Sound.
    Folders above only count when they are the Sound folder. The search stops at the home folder and at a dump root.
    """
    start = path if path.is_dir() else path.parent
    for depth, directory in enumerate((start, *start.parents)[:SEARCH_DEPTH]):
        if directory == Path.home() or directory.parent == directory:
            return None
        candidates = (directory, directory / "Sound", directory / "romfs" / "Sound") if depth == 0 else (directory,)
        for folder in candidates:
            if folder.name == "Sound" and (folder.parent / "SLink2").is_dir() and folder.is_dir():
                return folder
        if directory.name in DUMP_ROOTS or any((directory / name).is_dir() for name in DUMP_ROOTS):
            return None
    return None


class Structure:
    """The tables of one Sound folder. Read-only. Not thread safe: callers serialize index()."""

    def __init__(self, roots: Sequence[Path]) -> None:
        if not roots:
            raise ValueError("a structure needs at least one romfs folder")
        self.roots = list(roots)
        self.sound = self.roots[0] / "Sound"
        database = _product_file(self._files("SLink2"), ".bslnk")
        if database is None:
            raise FormatError(f"no SLink database in the SLink2 folders of {[str(root) for root in self.roots]!r}")
        self.links = slink.read(_read(database))
        self.defaults = {definition.name: definition.default for definition in self.links.asset_definitions}
        self.packs = _resource_packs(self._files("Sound/ResourceListPack"))
        self.group_settings = _group_settings(self._files("Sound/Group"))
        self.buses = _buses(self._files("Sound/Bus"))
        if self.group_settings is not None:
            # Some games keep their bus table elsewhere. Their groups still name the buses they send to.
            named = {bus.name for bus in self.buses}
            for group in self.group_settings.groups:
                for send in group.sends:
                    if send.bus not in named:
                        named.add(send.bus)
                        self.buses.append(Bus(send.bus, None, None, (), ()))
        self.attenuation = _attenuation(self._files("Sound/Attenuation"))
        self.music = _music(self._files("Sound/Bgm"))
        self.users = self._users()
        self._user_cache: OrderedDict[int, slink.User] = OrderedDict()
        self._index: Index | None = None
        # (user label, error) of users index() couldn't read
        self.skipped_users: list[tuple[str, str]] = []

    @classmethod
    def open(cls, roots: Sequence[Path] | Path) -> "Structure":
        """Read the tables of a game's romfs layers, newest first, or of one Sound folder.

        A newer layer's file replaces an older one of the same name, like the console's layered file system does.
        """
        return cls([roots.parent] if isinstance(roots, Path) else roots)

    def _files(self, relative: str) -> list[Path]:
        """List a folder's files across the layers. The newest copy of each name wins."""
        found: dict[str, Path] = {}
        for root in self.roots:
            folder = root / relative
            if folder.is_dir():
                for path in folder.iterdir():
                    if path.is_file() and not path.name.startswith("."):
                        found.setdefault(path.name, path)
        return sorted(found.values(), key=lambda path: path.name)

    def _users(self) -> list[SoundUser]:
        names = {pack.user for pack in self.packs}
        names.update(music.user for music in self.music)
        names.update(name.split(".", 1)[0] for pack in self.packs for name in pack.resources)
        by_hash = {zlib.crc32(name.encode("utf-8")): name for name in names}
        return [SoundUser(by_hash.get(key, ""), key) for key in self.links.user_hashes]

    def user(self, index: int) -> slink.User:
        """Read a user. The last CACHED_USERS stay cached."""
        user = self._user_cache.get(index)
        if user is None:
            user = self._read_user(index)
            self._user_cache[index] = user
            while len(self._user_cache) > CACHED_USERS:
                self._user_cache.popitem(last=False)
        self._user_cache.move_to_end(index)
        return user

    def _read_user(self, index: int) -> slink.User:
        found = self.users[index]
        user = self.links.user_by_hash(found.name_hash, found.name)
        if user is None:
            raise FormatError(f"slink user {found.label!r} is missing from its own table")
        return user

    def user_index(self, name: str) -> int | None:
        key = zlib.crc32(name.encode("utf-8"))
        return next((index for index, user in enumerate(self.users) if user.name_hash == key), None)

    @property
    def indexed(self) -> Index | None:
        return self._index

    def index(self, recording_names: Iterable[str]) -> Index:
        """Read every user and link events and music to recordings. Cached after the first call.

        Users that fail to read are skipped and listed in skipped_users.
        """
        if self._index is not None:
            return self._index
        known = Recordings(recording_names)
        events: list[SoundEvent] = []
        event_uses: dict[str, list[int]] = {}
        for user_index, found in enumerate(self.users):
            # Hand the GIL over between users. Other threads, like the audio feeder, would wait up to the
            # interpreter's 5 ms switch interval otherwise.
            time.sleep(0)
            try:
                user = self._read_user(user_index)
            except PysarCoreError as error:
                self.skipped_users.append((found.label, str(error)))
                continue
            user_group = _text(user.parameters.get("GroupName"))
            user_distance = _text(user.parameters.get("DistanceParamSetName"))
            triggers: dict[int, list[slink.Trigger]] = {}
            for trigger in user.triggers:
                triggers.setdefault(trigger.call, []).append(trigger)
            for call in roots(user):
                playable, missing = recordings(user, call, known)
                group, distance = _asset_settings(user, call)
                event = SoundEvent(
                    len(events),
                    user_index,
                    call,
                    user.calls[call].key,
                    tuple(sorted(playable)),
                    tuple(sorted(missing)),
                    group or user_group,
                    distance or user_distance,
                    tuple(triggers.get(call, ())),
                )
                events.append(event)
                for name in playable:
                    event_uses.setdefault(name, []).append(event.index)

        music = []
        music_uses: dict[str, list[str]] = {}
        for item in self.music:
            music_user = self.user_index(item.user)
            played: set[str] = set()
            if music_user is not None:
                user = self.user(music_user)
                for key in item.keys:
                    root = next((i for i in roots(user) if user.calls[i].key == key), None)
                    if root is not None:
                        played |= recordings(user, root, known)[0]
            music.append(Music(item.name, item.user, item.keys, tuple(sorted(played))))
            for name in played:
                music_uses.setdefault(name, []).append(item.name)
        self._index = Index(events, music, event_uses, music_uses, known)
        return self._index

    def release(self, pause: Callable[[], None], *, slice_size: int = 2000) -> None:
        """Free the index and caches slice_size items at a time, calling pause() between slices.

        Freeing a large game's index at once holds the GIL for tens of milliseconds. The structure can index again
        afterwards.
        """
        index, self._index = self._index, None
        self._user_cache.clear()
        if index is not None:
            for items in (index.events, index.music):
                while items:
                    del items[-slice_size:]
                    pause()
            for uses in (index.event_uses, index.music_uses):
                while uses:
                    for _ in range(min(slice_size, len(uses))):
                        uses.popitem()
                    pause()
        self.links.clear_cache(pause, slice_size=slice_size)

    def events_in_group(self, name: str) -> list[int]:
        index = self._index
        return [] if index is None else [event.index for event in index.events if event.group == name]

    def bus(self, name: str) -> Bus | None:
        return next((bus for bus in self.buses if bus.name == name), None)


def _read(path: Path) -> bytes:
    data = path.read_bytes()
    return zstd.decompress(data) if zstd.is_zstd(data) else data


def _product_file(files: list[Path], suffix: str) -> Path | None:
    """Pick a folder's Product file of a kind. Pilot files are only used when there is no Product one."""
    found = [path for path in files if suffix in path.name]
    product = [path for path in found if ".Product." in path.name]
    chosen = product or [path for path in found if ".Pilot." not in path.name] or found
    return chosen[0] if chosen else None


def _resource_packs(files: list[Path]) -> list[ResourcePack]:
    path = _product_file(files, ".byml")
    if path is None:
        return []
    root = byml.read(_read(path)).root
    table = root.get("BarslistTable", root) if isinstance(root, dict) else None
    if not isinstance(table, dict):
        raise FormatError(f"resource list in {str(path)!r} must be a dictionary")
    packs = []
    for user, value in table.items():
        names = value.get("Bars") if isinstance(value, dict) else value
        if isinstance(names, list):
            packs.append(ResourcePack(user, tuple(name for name in names if isinstance(name, str))))
    return packs


def _group_settings(files: list[Path]) -> agst.GroupSettings | None:
    path = _product_file(files, ".bagst")
    return agst.read(_read(path)) if path is not None else None


def _buses(files: list[Path]) -> list[Bus]:
    path = _product_file(files, ".byml")
    if path is None:
        return []
    root = byml.read(_read(path)).root
    if not isinstance(root, dict):
        raise FormatError(f"bus settings in {str(path)!r} must be a dictionary")
    presets = root.get("BusGraphPreset")
    if isinstance(presets, dict) and presets:
        # Games with several bus graphs keep them as presets. Default is the one in use outside special scenes.
        preset = presets.get("Default", next(iter(presets.values())))
        root = preset if isinstance(preset, dict) else {}
    sends: dict[str, list[BusSend]] = {}
    graph = root.get("BusGraph")
    for edge in graph if isinstance(graph, list) else []:
        if not isinstance(edge, dict):
            continue
        source, destination, volume = edge.get("Source"), edge.get("Destination"), edge.get("SendVolume")
        if isinstance(source, str) and isinstance(destination, str):
            sends.setdefault(source, []).append(
                BusSend(destination, float(volume) if isinstance(volume, (int, float)) else 1.0)
            )

    table = root.get("Bus")
    buses = [_bus(name, value, sends) for name, value in (table.items() if isinstance(table, dict) else ())]
    destinations = {send.destination for bus_sends in sends.values() for send in bus_sends}
    final = root.get("FinalMix")
    buses.extend(
        _bus(name, final if name == "FinalMix" else None, sends)
        for name in sorted(destinations - {bus.name for bus in buses})
    )
    return buses


def _bus(name: str, value: byml.Value, sends: dict[str, list[BusSend]]) -> Bus:
    settings = value if isinstance(value, dict) else {}
    effects = settings.get("Effects")
    channels = settings.get("Channel")
    volume = settings.get("Volume")
    # Effects are a list of names, or a dictionary keyed by name in newer games
    names = list(effects) if isinstance(effects, (list, dict)) else []
    return Bus(
        name,
        channels if isinstance(channels, int) and not isinstance(channels, bool) else None,
        float(volume) if isinstance(volume, (int, float)) and not isinstance(volume, bool) else None,
        tuple(effect for effect in names if isinstance(effect, str)),
        tuple(sends.get(name, ())),
    )


def _attenuation(files: list[Path]) -> list[Attenuation]:
    paths = [path for path in files if ".baatarc" in path.name]
    product = [path for path in paths if ".Pilot." not in path.name]
    found = []
    for path in product or paths:
        data = _read(path)
        if not sarc.is_sarc(data):
            # Newer games store a hashed table (ATRA) that isn't read yet
            found.append(Attenuation(path.name.split(".", 1)[0], None, path.name))
            continue
        for file in sarc.read(data).files:
            if file.name is None:
                continue
            kind = ATTENUATION_KINDS.get(bytes(file.data[:4]))
            found.append(Attenuation(Path(file.name).stem, kind, path.name))
    return found


def _music(files: list[Path]) -> list[Music]:
    """Read the BGM catalog's events leniently. Unknown property types don't matter here."""
    path = _product_file(files, ".byml")
    if path is None:
        return []
    root = byml.read(_read(path)).root
    events = root.get("BGM") if isinstance(root, dict) else None
    found = []
    for name, value in events.items() if isinstance(events, dict) else ():
        user = value.get("SLinkUserName") if isinstance(value, dict) else None
        if not isinstance(value, dict) or not isinstance(user, str):
            continue
        nodes = value.get("Node")
        keys = [
            key
            for node in (nodes if isinstance(nodes, list) else [])
            if isinstance(node, dict) and node.get("Type") == "Asset" and isinstance(key := node.get("Key"), str)
        ]
        found.append(Music(name, user, tuple(dict.fromkeys(keys))))
    return found


def _text(parameter: slink.Parameter | None) -> str | None:
    if parameter is None or not isinstance(parameter.value, str) or not parameter.value:
        return None
    return parameter.value


def _asset_settings(user: slink.User, index: int) -> tuple[str | None, str | None]:
    """Find the most common GroupName and DistanceParamSetName among a call's assets."""
    groups: Counter[str] = Counter()
    distances: Counter[str] = Counter()
    pending = [index]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        call = user.calls[current]
        if call.container is not None:
            if call.container.name != "jump":
                pending.extend(call.container.children)
            continue
        group = _text(call.parameters.get("GroupName"))
        distance = _text(call.parameters.get("DistanceParamSetName"))
        if group:
            groups[group] += 1
        if distance:
            distances[distance] += 1
    return (groups.most_common(1)[0][0] if groups else None, distances.most_common(1)[0][0] if distances else None)
