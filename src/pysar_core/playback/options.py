"""Describe playback overrides without editing archive data.

Variation carries sequence drafts and caller-selected settings. played_settings() merges those overrides with the
family's initial player settings while preserving the dispatch ports needed to start JAudio1 sound effects.
"""

from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from pysar_core.model import SoundArchive
from pysar_core.model.families import player_settings
from pysar_core.model.items import SequenceSound
from pysar_core.sequence.jaiseq.jaudio1.player import PortRequest
from pysar_core.sequence.languages import AnySequence, language_for


@dataclass(frozen=True, slots=True, eq=False)
class Variation:
    """Override one performance while retaining the sound's banks and archive settings.

    A sequence draft starts at start or its first label. An unconditional alloctrack command at that label replaces the
    sound's track allocation. variables supplies initial values. choices overrides draws by their zero-based occurrence.

    For JaiSeq, ports overrides game inputs. muted replaces default track mutes. layers sets stereo-pair gains.
    A gain of 1.0 means full volume. Reserved JAudio1 dispatch ports keep their request values.
    """

    start: str | None = None
    sequence: AnySequence | None = None
    variables: Mapping[int, int] = field(default_factory=dict)
    choices: Mapping[int, int] = field(default_factory=dict)
    description: str = ""
    ports: Mapping[int, int] = field(default_factory=dict)
    muted: tuple[int, ...] | None = None
    layers: tuple[float, ...] | None = None

    def key(self) -> Hashable:
        """Build a cache key from playback settings. The display description is excluded."""
        code = None
        if self.sequence is not None:
            data, labels = language_for(self.sequence).encode(self.sequence)
            code = self.sequence.dialect.name, data, tuple(labels.items())
        variables = tuple(sorted(self.variables.items()))
        choices = tuple(sorted(self.choices.items()))
        ports = tuple(sorted(self.ports.items()))
        game = (ports, self.muted, self.layers)
        return self.start, code, variables, choices, game


OWN_WAY = Variation()


def played_settings(archive: SoundArchive, sound: SequenceSound, variation: Variation = OWN_WAY) -> dict[str, Any]:
    """Merge playback overrides with family defaults and preserve required dispatch ports."""
    settings = player_settings(archive, sound)
    request = settings.get("request")
    if variation.ports and isinstance(request, PortRequest):
        # Engine dispatch values take precedence because they identify the requested sound effect.
        ports = {**variation.ports, **request.ports}
        settings["request"] = replace(request, ports=ports)
    elif variation.ports:
        settings["ports"] = {**settings.get("ports", {}), **variation.ports}

    if variation.muted is not None:
        settings["muted"] = list(variation.muted)

    return settings
