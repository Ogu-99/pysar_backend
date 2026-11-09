"""Keep the shared records of JAudio banks in step with their programs.

bank_edits stores JAudio programs like other banks' and calls this module around each store. add_envelope_tables() adds
the version 1 envelope tables a program needs before sounds/jaudio_programs.py builds it. settle() runs after a program
slot changes. It lists new records in the bank's record pools and drops the ones the replaced program alone used,
along with their envelope tables. Records the file held without using stay. Both record their changes in the history.

Version 1 oscillators name envelope tables by offset. Dropping a table moves the later ones, and settle() moves the
offsets that name them. Those oscillators then differ in bytes but play the same.
"""

from typing import Any

from pysar_core.errors import EditError
from pysar_core.formats.jaudio import ibnk, ibnk0
from pysar_core.model.history import History
from pysar_core.sounds import jaudio2
from pysar_core.sounds.banks import Program, ProgramKind
from pysar_core.sounds.jaudio2_banks import PROGRAMS
from pysar_core.sounds.jaudio_programs import POINT_SIZE, Stores, program_stores

POOLS_1 = ("instruments", "drum_sets", "percussion_keys", "oscillators", "rands", "senses")
POOLS_0 = ("envelopes", "oscillators", "rands", "senses")


def stores_of(file: Any, number: int, kind: ProgramKind | None) -> Stores | None:
    """Return what a JAudio bank file keeps of a program's regions, None for other banks.

    Args:
        file: The bank's SoundFile.
        kind: The program's kind, or the kind it is to hold while it plays nothing.
    """
    contents = file.peek_contents()
    if not isinstance(contents, ibnk.Ibnk | ibnk0.Ibnk0):
        return None

    return program_stores(contents, number, kind)


def add_envelope_tables(
    history: History, contents: object, program: Program | None, waves: Any, kind: ProgramKind | None, replaced: Any
) -> None:
    """Append the envelope tables a version 1 bank lacks for storing a program."""
    if not isinstance(contents, ibnk.Ibnk):
        return

    tables = jaudio2.new_envelope_tables(program, waves, contents, kind, replaced)
    points = [ibnk.EnvelopePoint(mode=mode, time=time, value=value) for table in tables for mode, time, value in table]
    if points:
        history.set(contents, "envelope_points", [*contents.envelope_points, *points])


def settle(history: History, contents: object, number: int, replaced: Any) -> None:
    """Update the record pools after program number of a bank changed from replaced.

    Raises:
        EditError: If the bank can't hold the program at that number.
    """
    if isinstance(contents, ibnk.Ibnk):
        _check_number_1(contents, number)
        dropped = _settle_pools(history, contents, POOLS_1, _reach_1(contents.programs), _reach_1([replaced]))
        _drop_tables(history, contents, [each for each in dropped if isinstance(each, ibnk.Oscillator)])
    elif isinstance(contents, ibnk0.Ibnk0):
        _check_number_0(contents, number)
        _settle_pools(history, contents, POOLS_0, _reach_0(contents.programs), _reach_0([replaced]))


def _check_number_1(bank: ibnk.Ibnk, number: int) -> None:
    if bank.programs[number] is not None and number >= PROGRAMS:
        raise EditError(f"JAudio banks play programs 0-{PROGRAMS - 1}, not {number!r}")


def _check_number_0(bank: ibnk0.Ibnk0, number: int) -> None:
    program = bank.programs[number] if number < len(bank.programs) else None
    if program is None:
        return

    if isinstance(program, ibnk0.Instrument) and number not in ibnk0.INSTRUMENT_PROGRAMS:
        first, last = ibnk0.INSTRUMENT_PROGRAMS[0], ibnk0.INSTRUMENT_PROGRAMS[-1]
        raise EditError(f"this bank keeps instruments in programs {first}-{last}, not {number!r}")

    if isinstance(program, ibnk0.DrumSet) and number not in ibnk0.DRUM_SET_PROGRAMS:
        first, last = ibnk0.DRUM_SET_PROGRAMS[0], ibnk0.DRUM_SET_PROGRAMS[-1]
        raise EditError(f"this bank keeps drum sets in programs {first}-{last}, not {number!r}")


def _settle_pools(
    history: History, bank: object, names: tuple[str, ...], reached: dict[str, list[Any]], before: dict[str, list[Any]]
) -> list[Any]:
    """Pool the records reached from the programs. Return the dropped ones.

    New records take the places of dropped records of their pool first, then follow the others.
    """
    dropped = []
    for name in names:
        pool: list[Any] = getattr(bank, name)
        known = {id(each) for each in pool}
        reachable = {id(each) for each in reached[name]}
        orphans = {id(each) for each in before[name] if id(each) not in reachable and id(each) in known}
        added = [each for each in reached[name] if id(each) not in known]
        if not orphans and not added:
            continue

        kept = []
        for record in pool:
            if id(record) not in orphans:
                kept.append(record)
            elif added:
                kept.append(added.pop(0))

            if id(record) in orphans:
                dropped.append(record)

        history.set(bank, name, kept + added)

    return dropped


def _reach_1(programs: list[Any]) -> dict[str, list[Any]]:
    reached: dict[str, dict[int, Any]] = {name: {} for name in POOLS_1}

    def reach(name: str, record: Any) -> None:
        reached[name].setdefault(id(record), record)

    for program in programs:
        if isinstance(program, ibnk.Instrument):
            reach("instruments", program)
            for oscillator in program.oscillators:
                reach("oscillators", oscillator)

            for effect in program.effects:
                reach("rands" if isinstance(effect, ibnk.Rand) else "senses", effect)
        elif isinstance(program, ibnk.DrumSet):
            reach("drum_sets", program)
            for key in program.keys:
                if key is not None:
                    reach("percussion_keys", key)
                    for effect in key.effects:
                        reach("rands" if isinstance(effect, ibnk.Rand) else "senses", effect)

    return {name: list(records.values()) for name, records in reached.items()}


def _reach_0(programs: list[Any]) -> dict[str, list[Any]]:
    reached: dict[str, dict[int, Any]] = {name: {} for name in POOLS_0}

    def reach(name: str, record: Any) -> None:
        if record is not None:
            reached[name].setdefault(id(record), record)

    for program in programs:
        if isinstance(program, ibnk0.Instrument):
            for oscillator in program.oscillators:
                reach("oscillators", oscillator)
                if oscillator is not None:
                    reach("envelopes", oscillator.attack)
                    reach("envelopes", oscillator.release)

            for rand in program.rands:
                reach("rands", rand)

            for sense in program.senses:
                reach("senses", sense)
        elif isinstance(program, ibnk0.DrumSet):
            for key in program.keys:
                for rand in [] if key is None else key.rands:
                    reach("rands", rand)

    return {name: list(records.values()) for name, records in reached.items()}


def _drop_tables(history: History, bank: ibnk.Ibnk, oscillators: list[ibnk.Oscillator]) -> None:
    """Drop the envelope tables that only the dropped oscillators named, and rename the offsets after them."""
    used = {offset for each in bank.oscillators for offset in (each.attack_envelope, each.release_envelope)}
    unused = {offset for each in oscillators for offset in (each.attack_envelope, each.release_envelope)} - used
    points = bank.envelope_points
    spans = []
    for offset in sorted(unused):
        start = offset // POINT_SIZE
        end = start + len(bank.envelope(offset))
        if not any(start * POINT_SIZE <= each < end * POINT_SIZE for each in used):
            spans.append(range(start, end))

    if not spans:
        return

    gone = {index for span in spans for index in span}
    moved = {}
    for offset in used:
        index = offset // POINT_SIZE
        moved[offset] = (index - sum(each < index for each in gone)) * POINT_SIZE

    for oscillator in bank.oscillators:
        history.set(oscillator, "attack_envelope", moved[oscillator.attack_envelope])
        history.set(oscillator, "release_envelope", moved[oscillator.release_envelope])

    history.set(bank, "envelope_points", [point for index, point in enumerate(points) if index not in gone])
