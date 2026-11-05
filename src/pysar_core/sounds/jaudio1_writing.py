from dataclasses import dataclass, field, replace
from typing import TypeVar

from pysar_core.errors import WriteError
from pysar_core.formats.jaudio import ibnk, ibnk0
from pysar_core.formats.support import Target
from pysar_core.sounds import jaudio_writing
from pysar_core.sounds.banks import Bank, BankFiles, ProgramKind
from pysar_core.sounds.waves import DSP_ADPCM


def write_bank(
    bank: Bank,
    target: Target,
    *,
    sample_format: int = DSP_ADPCM,
    closely: bool = False,
) -> BankFiles:
    files = jaudio_writing.write_bank(
        _by_number(bank), sample_format=sample_format, closely=closely
    )
    converted = to_version_0(ibnk.read(files.bank))
    warnings = [*files.warnings, *converted.warnings]
    return BankFiles(ibnk0.write(converted.bank), files.waves, warnings)


def _by_number(bank: Bank) -> Bank:
    kinds = [
        ProgramKind.DRUM_SET if number in ibnk0.DRUM_SET_PROGRAMS else bank.kind(number)
        for number in range(len(bank.programs))
    ]
    return replace(bank, kinds=kinds)


@dataclass(slots=True)
class Converted:
    bank: ibnk0.Ibnk0
    warnings: list[str] = field(default_factory=list)


def to_version_0(bank: ibnk.Ibnk) -> Converted:
    return _Converting(bank).converted()


@dataclass(slots=True)
class _Converting:
    old: ibnk.Ibnk
    new: ibnk0.Ibnk0 = field(default_factory=ibnk0.Ibnk0)
    warnings: list[str] = field(default_factory=list)
    _envelopes: dict[int, ibnk0.Envelope] = field(default_factory=dict)
    _oscillators: dict[int, ibnk0.Oscillator] = field(default_factory=dict)
    _rands: dict[int, ibnk0.Rand] = field(default_factory=dict)
    _senses: dict[int, ibnk0.Sense] = field(default_factory=dict)

    def converted(self) -> Converted:
        self.new.bank_id = self.old.bank_id
        programs: list[ibnk0.Program | None] = [None] * ibnk0.PROGRAM_COUNT
        for number, program in enumerate(self.old.programs):
            if program is None:
                continue

            if isinstance(program, ibnk.DrumSet):
                if number in ibnk0.DRUM_SET_PROGRAMS:
                    programs[number] = self.drum_set(program)
                else:
                    self.warn(
                        f"Drum set {number} is left out: JAudio1's are 0xE4 to 0xEF."
                    )
            elif number in ibnk0.INSTRUMENT_PROGRAMS:
                programs[number] = self.instrument(program)
            else:
                self.warn(f"Instrument {number} is left out: JAudio1's are 0 to 0x7F.")

        while programs and programs[-1] is None:
            programs.pop()

        self.new.programs = programs
        return Converted(self.new, self.warnings)

    def instrument(self, old: ibnk.Instrument) -> ibnk0.Instrument:
        oscillators = [self.oscillator(each) for each in old.oscillators]
        rands = [self.rand(each) for each in old.effects if isinstance(each, ibnk.Rand)]
        senses = [
            self.sense(each) for each in old.effects if isinstance(each, ibnk.Sense)
        ]
        if max(len(oscillators), len(rands), len(senses)) > ibnk0.SLOTS:
            self.warn(
                "Instruments of JAudio1 have two oscillators and effects of each kind."
            )

        return ibnk0.Instrument(
            volume=old.volume,
            pitch=old.pitch,
            oscillators=_slots(oscillators),
            rands=_slots(rands),
            senses=_slots(senses),
            key_regions=[
                ibnk0.KeyRegion(each.key, list(each.velocities))
                for each in old.key_regions
            ],
        )

    def drum_set(self, old: ibnk.DrumSet) -> ibnk0.DrumSet:
        keys: list[ibnk0.PercussionKey | None] = [None] * ibnk0.DRUM_KEYS
        pan_list = [ibnk.PercussionKey().pan] * ibnk0.DRUM_KEYS
        release_list = [ibnk.PercussionKey().release] * ibnk0.DRUM_KEYS
        for number, key in enumerate(old.keys[: ibnk0.DRUM_KEYS]):
            if key is None:
                continue

            rands = [
                self.rand(each) for each in key.effects if isinstance(each, ibnk.Rand)
            ]
            if len(rands) != len(key.effects) or len(rands) > ibnk0.SLOTS:
                self.warn("Drum keys of JAudio1 have two random effects and no others.")

            keys[number] = ibnk0.PercussionKey(
                volume=key.volume,
                pitch=key.pitch,
                rands=_slots(rands),
                velocities=list(key.velocities),
            )
            pan_list[number], release_list[number] = key.pan, key.release

        return ibnk0.DrumSet(keys, tuple(pan_list), tuple(release_list))

    def oscillator(self, old: ibnk.Oscillator) -> ibnk0.Oscillator:
        found = self._oscillators.get(id(old))
        if found is None:
            found = ibnk0.Oscillator(
                target=old.target,
                rate=old.rate,
                attack=self.envelope(old.attack_envelope),
                release=self.envelope(old.release_envelope),
                width=old.scale,
                vertex=old.vertex,
            )
            self._oscillators[id(old)] = found
            self.new.oscillators.append(found)

        return found

    def envelope(self, offset: int) -> ibnk0.Envelope:
        found = self._envelopes.get(offset)
        if found is None:
            try:
                points = self.old.envelope(offset)
            except ValueError as error:
                raise WriteError(
                    f"Cannot convert bank {self.old.bank_id}'s envelope "
                    f"at 0x{offset:X}: {error}"
                ) from None

            found = ibnk0.Envelope(list(points))
            self._envelopes[offset] = found
            self.new.envelopes.append(found)

        return found

    def rand(self, old: ibnk.Rand) -> ibnk0.Rand:
        found = self._rands.get(id(old))
        if found is None:
            found = ibnk0.Rand(target=old.target, base=old.base, range=old.range)
            self._rands[id(old)] = found
            self.new.rands.append(found)

        return found

    def sense(self, old: ibnk.Sense) -> ibnk0.Sense:
        found = self._senses.get(id(old))
        if found is None:
            found = ibnk0.Sense(
                target=old.target,
                sense_type=old.sense_type,
                max_point=old.max_point,
                start_level=old.start_level,
                end_level=old.end_level,
            )
            self._senses[id(old)] = found
            self.new.senses.append(found)

        return found

    def warn(self, warning: str) -> None:
        if warning not in self.warnings:
            self.warnings.append(warning)


T = TypeVar("T")


def _slots(records: list[T]) -> list[T | None]:
    kept: list[T | None] = list(records[: ibnk0.SLOTS])
    return kept + [None] * (ibnk0.SLOTS - len(kept))
