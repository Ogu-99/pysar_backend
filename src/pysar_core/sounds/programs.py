"""Build and validate instrument regions.

program_of() combines zones into non-overlapping key and velocity ranges. Bank validation checks those ranges and their
wave references before serialization.
"""

from collections.abc import Callable, Iterable
from dataclasses import replace
from itertools import combinations, pairwise
from typing import TypeVar

from pysar_core.errors import EditError, WriteError
from pysar_core.sounds.banks import (
    ALL_VALUES,
    Area,
    Bank,
    Instrument,
    KeyRegion,
    Program,
    VelocityRegion,
    Zone,
    overlap,
)

Stored = TypeVar("Stored")


def single_zone(instrument: Instrument) -> Program:
    return (KeyRegion(ALL_VALUES, (VelocityRegion(ALL_VALUES, instrument),)),)


def with_instruments(program: Program, change: Callable[[Instrument], Instrument]) -> Program:
    return tuple(
        KeyRegion(
            key_region.keys,
            tuple(replace(region, instrument=change(region.instrument)) for region in key_region.velocities),
        )
        for key_region in program
    )


def program_of(zones: Iterable[Zone]) -> Program | None:
    zones = list(zones)
    for zone in zones:
        _check_values(zone.keys, "keys")
        _check_values(zone.velocities, "velocities")

    for first, second in combinations(zones, 2):
        if overlap(first.keys, second.keys) and overlap(first.velocities, second.velocities):
            raise EditError(f"zones {_notes(first)} and {_notes(second)} overlap")

    borders = {zone.keys.start for zone in zones} | {zone.keys.stop for zone in zones}
    key_regions = []
    for start, stop in pairwise(sorted(borders)):
        playing = sorted((zone for zone in zones if start in zone.keys), key=lambda zone: zone.velocities.start)
        if playing:
            velocities = tuple(VelocityRegion(zone.velocities, zone.instrument) for zone in playing)
            key_regions.append(KeyRegion(range(start, stop), velocities))

    return tuple(key_regions) or None


def check_program(program: Program) -> None:
    _check_regions([key_region.keys for key_region in program], "key regions")
    for key_region in program:
        velocities = [region.velocities for region in key_region.velocities]
        if not velocities:
            raise EditError(f"key range {_values(key_region.keys)} has no velocity regions")

        _check_regions(velocities, "velocity regions")


def check_bank_programs(bank: Bank) -> None:
    for number, program in enumerate(bank.programs):
        if program is None:
            continue

        try:
            check_program(program)
        except EditError as error:
            raise WriteError(f"cannot write program {number!r}") from error

        for key_region in program:
            for region in key_region.velocities:
                wave = region.instrument.wave
                if not 0 <= wave < len(bank.waves):
                    raise WriteError(f"program {number!r} names missing wave {wave!r}")


def stored_at(stored: Iterable[tuple[Area, Stored]], keys: range, velocities: range) -> Stored | None:
    """Return the stored region that plays the lowest key and velocity of a zone."""
    for (stored_keys, stored_velocities), region in stored:
        if keys.start in stored_keys and velocities.start in stored_velocities:
            return region

    return None


def plays_all(program: Program | None, keys: range, velocities: range) -> bool:
    key_regions = [key_region for key_region in program or () if overlap(key_region.keys, keys)]
    if not covers([key_region.keys for key_region in key_regions], keys):
        return False

    return all(
        covers([region.velocities for region in key_region.velocities], velocities) for key_region in key_regions
    )


def covers(ranges: list[range], values: range) -> bool:
    needed = values.start
    for covered in ranges:
        if covered.start > needed:
            break

        needed = max(needed, covered.stop)

    return needed >= values.stop


def _check_regions(ranges: list[range], what: str) -> None:
    for values in ranges:
        _check_values(values, what)

    for before, after in pairwise(ranges):
        if before.stop > after.start:
            first, second = _values(before), _values(after)
            raise EditError(f"{what} {first!r} and {second!r} overlap or are out of order")


def _check_values(values: range, what: str) -> None:
    inside = ALL_VALUES.start <= values.start < values.stop <= ALL_VALUES.stop
    if values.step != 1 or not inside:
        raise EditError(f"{what} must use consecutive values from {_values(ALL_VALUES)}, got {values!r}")


def _notes(zone: Zone) -> str:
    keys, velocities = _values(zone.keys), _values(zone.velocities)
    return f"keys {keys} at velocities {velocities}"


def _values(values: range) -> str:
    return f"{values.start}-{values.stop - 1}"
