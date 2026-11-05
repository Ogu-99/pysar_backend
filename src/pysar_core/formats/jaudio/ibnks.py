"""Dispatch JAudio instrument-bank layouts.

read() selects version 0 or version 1 IBNK parsing from the file header. write() serializes the matching bank records.
The sound adapters use these common operations when the layout version is not known in advance.
"""

from collections.abc import Callable

from pysar_core.binary import Buffer
from pysar_core.errors import WriteError
from pysar_core.formats.jaudio import ibnk, ibnk0

Bank = ibnk.Ibnk | ibnk0.Ibnk0
PAN_MIDDLE = 64


def read(data: Buffer) -> Bank:
    if ibnk0.version_of(data) == ibnk0.VERSION:
        return ibnk0.read(data)

    return ibnk.read(data)


def write(bank: Bank) -> bytes:
    if isinstance(bank, ibnk0.Ibnk0):
        return ibnk0.write(bank)

    return ibnk.write(bank)


def as_version_0(bank: ibnk.Ibnk) -> ibnk0.Ibnk0:
    made = ibnk0.Ibnk0(bank_id=bank.bank_id)
    envelopes: dict[int, ibnk0.Envelope] = {}
    oscillators: dict[int, ibnk0.Oscillator] = {}

    def envelope(offset: int) -> ibnk0.Envelope:
        found = envelopes.get(offset)
        if found is None:
            found = envelopes[offset] = ibnk0.Envelope(list(bank.envelope(offset)))
            made.envelopes.append(found)

        return found

    def oscillator(each: ibnk.Oscillator) -> ibnk0.Oscillator:
        found = oscillators.get(id(each))
        if found is None:
            attack = envelope(each.attack_envelope)
            release = envelope(each.release_envelope)
            found = ibnk0.Oscillator(each.target, each.rate, attack, release, each.scale, each.vertex)
            oscillators[id(each)] = found
            made.oscillators.append(found)

        return found

    made.programs = [None] * min(len(bank.programs), ibnk0.PROGRAM_COUNT)
    for number, program in enumerate(bank.programs):
        if program is None:
            continue

        if isinstance(program, ibnk.Instrument):
            if number not in ibnk0.INSTRUMENT_PROGRAMS:
                raise WriteError(f"banks of version 0 have no instrument {number}")

            made.programs[number] = _instrument_0(program, oscillator, made)
        else:
            if number not in ibnk0.DRUM_SET_PROGRAMS:
                raise WriteError(f"banks of version 0 have no drum set {number}")

            made.programs[number] = _drum_set_0(program, made)

    return made


def _instrument_0(
    instrument: ibnk.Instrument, oscillator: Callable[[ibnk.Oscillator], ibnk0.Oscillator], made: ibnk0.Ibnk0
) -> ibnk0.Instrument:
    rands = [each for each in instrument.effects if isinstance(each, ibnk.Rand)]
    senses = [each for each in instrument.effects if isinstance(each, ibnk.Sense)]
    for records, name in (
        (instrument.oscillators, "oscillators"),
        (rands, "random effects"),
        (senses, "sensitivity effects"),
    ):
        if len(records) > ibnk0.SLOTS:
            raise WriteError(f"version 0 permits only two {name} per instrument")

    stored = ibnk0.Instrument(volume=instrument.volume, pitch=instrument.pitch)
    for slot, each in enumerate(instrument.oscillators):
        stored.oscillators[slot] = oscillator(each)

    for slot, rand in enumerate(rands):
        stored.rands[slot] = _rand_0(rand, made)

    for slot, sense in enumerate(senses):
        stored_sense = ibnk0.Sense(
            target=sense.target,
            sense_type=sense.sense_type,
            max_point=sense.max_point,
            start_level=sense.start_level,
            end_level=sense.end_level,
        )
        stored.senses[slot] = stored_sense
        made.senses.append(stored_sense)

    stored.key_regions = [ibnk0.KeyRegion(region.key, list(region.velocities)) for region in instrument.key_regions]
    return stored


def _drum_set_0(drum_set: ibnk.DrumSet, made: ibnk0.Ibnk0) -> ibnk0.DrumSet:
    if len(drum_set.keys) > ibnk0.DRUM_KEYS:
        raise WriteError("version 0 drum sets cannot store more than 128 keys")

    stored = ibnk0.DrumSet()
    pans = [PAN_MIDDLE] * ibnk0.DRUM_KEYS
    releases = [0] * ibnk0.DRUM_KEYS
    for key, sound in enumerate(drum_set.keys):
        if sound is None:
            continue

        rands = [each for each in sound.effects if isinstance(each, ibnk.Rand)]
        if len(rands) != len(sound.effects):
            raise WriteError("version 0 drum keys cannot store sensitivity effects")
        if len(rands) > ibnk0.SLOTS:
            raise WriteError("version 0 drum keys permit only two random effects")

        stored_key = ibnk0.PercussionKey(sound.volume, sound.pitch)
        for slot, rand in enumerate(rands):
            stored_key.rands[slot] = _rand_0(rand, made)

        stored_key.velocities = list(sound.velocities)
        stored.keys[key] = stored_key
        pans[key] = sound.pan
        releases[key] = sound.release

    stored.pans = tuple(pans)
    stored.releases = tuple(releases)
    return stored


def _rand_0(rand: ibnk.Rand, made: ibnk0.Ibnk0) -> ibnk0.Rand:
    stored = ibnk0.Rand(target=rand.target, base=rand.base, range=rand.range)
    made.rands.append(stored)
    return stored
