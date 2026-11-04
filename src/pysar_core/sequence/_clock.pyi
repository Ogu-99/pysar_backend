def advance(
    subframe: int, accumulator: float, step: float, ticks: int, /
) -> tuple[int, float, int]: ...
def count(
    subframe: int,
    accumulator: float,
    step: float,
    skip_next: bool,
    most: int,
    limit: int,
    /,
) -> int: ...
