"""Combine the instruments needed by a converted sequence into one bank.

merged_bank() assigns consecutive program numbers and deduplicates waves by source bank and wave index. for_sdk()
removes JAudio oscillator metadata and clamps instrument volume for NintendoWare and Nitro bank writers.
"""

from collections.abc import Callable, Sequence
from dataclasses import replace

from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError
from pysar_core.pasting.scores import InstrumentKey
from pysar_core.rendering.instruments import Banks
from pysar_core.sounds.banks import Bank, Instrument, Program, ProgramKind
from pysar_core.sounds.programs import with_instruments
from pysar_core.sounds.waves import DecodedWaves

MAX_SDK_VOLUME = 0xFF


def merged_bank(banks: Banks, keys: Sequence[InstrumentKey]) -> Bank:
    """Collect selected instruments into consecutive programs.

    Program i corresponds to keys[i]. Missing programs remain empty. Waves shared within one source bank stay shared.

    Raises:
        UnsupportedError: If a referenced source bank is unavailable.
    """
    programs: list[Program | None] = []
    kinds: list[ProgramKind | None] = []
    waves: list[Audio] = []
    numbers: dict[tuple[int, int], int] = {}
    for bank_number, program_number in keys:
        instruments = banks.bank(bank_number)
        if instruments is None:
            raise UnsupportedError(f"source bank {bank_number!r} is unavailable")

        bank = instruments.bank
        program = None
        if 0 <= program_number < len(bank.programs):
            program = bank.programs[program_number]

        if program is not None:
            program = with_instruments(program, _renumbering(bank, bank_number, numbers, waves))

        programs.append(program)
        kinds.append(bank.kind(program_number))

    return Bank(programs, DecodedWaves(waves), kinds)


def for_sdk(bank: Bank) -> Bank:
    """Copy a bank with JAudio oscillators removed and volume clamped for SDK bank writers."""
    programs = [None if program is None else with_instruments(program, _for_sdk) for program in bank.programs]
    return Bank(programs, bank.waves, list(bank.kinds))


def _renumbering(
    bank: Bank, bank_number: int, numbers: dict[tuple[int, int], int], waves: list[Audio]
) -> Callable[[Instrument], Instrument]:
    def renumbered(instrument: Instrument) -> Instrument:
        key = (bank_number, instrument.wave)
        number = numbers.get(key)
        if number is None:
            number = numbers[key] = len(waves)
            waves.append(bank.waves.audio(instrument.wave))

        return replace(instrument, wave=number)

    return renumbered


def _for_sdk(instrument: Instrument) -> Instrument:
    volume = min(instrument.volume, MAX_SDK_VOLUME)
    if instrument.oscillators is None and volume == instrument.volume:
        return instrument

    return replace(instrument, oscillators=None, volume=volume)
