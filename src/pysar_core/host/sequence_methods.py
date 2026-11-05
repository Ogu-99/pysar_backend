"""Expose sequence editing and inspection through JSON-RPC.

Sequence edits use MML and can require a matching archive revision. variation_of() reads temporary playback overrides.
Note inspection reports timing without playing audio. Bank notes play until the client stops their playback handle.
"""

from typing import Any

from pysar_core.errors import ArgumentError
from pysar_core.handles import Archive, Bank, SequenceSound
from pysar_core.host.context import Context
from pysar_core.host.values import JSON
from pysar_core.playback.options import Variation
from pysar_core.sequence.events import NoteOn
from pysar_core.sequence.tracks import MAX_VELOCITY

VARIATION_KEYS = frozenset({"start", "mml", "variables", "choices"})


def sequence(ctx: Context, sound: int) -> JSON:
    found = ctx.item(sound, SequenceSound)
    return {"mml": found.mml, "start": found.start, "revision": found.archive.history.revision}


def set_sequence(ctx: Context, sound: int, mml: str, label: str | None = None, revision: int | None = None) -> JSON:
    """Replace the sequence only if the requested archive revision still matches."""
    found = ctx.item(sound, SequenceSound)
    ctx.check_revision(found.archive, revision)
    ctx.editable(found.archive)
    found.set_mml(mml, start=label)
    return sequence(ctx, sound)


def set_sequence_start(ctx: Context, sound: int, label: str, revision: int | None = None) -> JSON:
    found = ctx.item(sound, SequenceSound)
    ctx.check_revision(found.archive, revision)
    ctx.editable(found.archive)
    found.set_start(label)
    return sequence(ctx, sound)


def set_sequence_file(
    ctx: Context, sound: int, path: str, label: str | None = None, revision: int | None = None
) -> JSON:
    """Assign a sequence file to this sound. Other sounds keep their current file."""
    found = ctx.item(sound, SequenceSound)
    ctx.check_revision(found.archive, revision)
    ctx.editable(found.archive)
    found.use_file(path, start=label)
    return sequence(ctx, sound)


def mml_mistakes(ctx: Context, archive: int, mml: str) -> JSON:
    mistakes = ctx.archive(archive).mml_mistakes(mml)
    return [{"line": line, "message": message} for line, message in mistakes]


def mml_flow(ctx: Context, archive: int, mml: str, label: str) -> JSON:
    """Return one-based MML line numbers and the control-flow edges between them."""
    flow = ctx.archive(archive).mml_flow(mml, label)
    runs = [{"line": line, "tracks": sorted(tracks)} for line, tracks in sorted(flow.tracks.items())]
    edges = [
        {
            "from": edge.source,
            "to": edge.target,
            "branch": edge.branch.value,
            "conditional": edge.conditional,
            "track": edge.track,
        }
        for edge in sorted(flow.edges, key=lambda edge: (edge.source, edge.target))
    ]
    return {"runs": runs, "edges": edges}


def mml_vocabulary(ctx: Context, archive: int) -> JSON:
    words = ctx.archive(archive).mml_vocabulary
    commands = [{"name": word.name, "arguments": word.arguments, "suffixes": word.suffixes} for word in words.commands]
    note = {"arguments": words.note.arguments, "suffixes": words.note.suffixes}
    return {"commands": commands, "note": note, "aliases": dict(words.aliases), "constants": dict(words.constants)}


def variation_of(archive: Archive, value: JSON) -> Variation | None:
    """Read optional entry-point and sequence overrides from a JSON object."""
    if value is None:
        return None

    if not isinstance(value, dict):
        raise ArgumentError(f"expected a variation object, got {value!r}")
    unknown = value.keys() - VARIATION_KEYS
    if unknown:
        raise ArgumentError(
            f"unknown variation keys {sorted(unknown)!r}. Expected {' or '.join(sorted(VARIATION_KEYS))}"
        )

    start = value.get("start")
    mml = value.get("mml")
    if not isinstance(start, str | None):
        raise ArgumentError(f"expected text or null for variation start, got {start!r}")
    if not isinstance(mml, str | None):
        raise ArgumentError(f"expected text or null for variation mml, got {mml!r}")

    code = None if mml is None else archive.read_mml(mml)
    variables = _numbered_values(value.get("variables"), "variables")
    choices = _numbered_values(value.get("choices"), "choices")
    return Variation(start, code, variables, choices)


def variations(ctx: Context, sound: int) -> JSON:
    found = ctx.item(sound, SequenceSound)
    return [
        {"choices": dict(variation.choices), "description": variation.description} for variation in found.variations()
    ]


def notes(ctx: Context, sound: int, variation: JSON = None) -> JSON:
    """Return the performed notes and loop times without rendering audio.

    Times use seconds. Note length uses sequence ticks and is None until an explicit release.
    """
    found = ctx.item(sound, SequenceSound)
    selected = variation_of(found.archive, variation)
    played = found.performance(variation=Variation() if selected is None else selected)
    notes = [
        {
            "track": event.track,
            "tick": event.tick,
            "time": event.time,
            "key": event.key,
            "velocity": event.velocity,
            "length": event.length,
            "program": event.program,
            "bank": event.bank,
        }
        for event in played.events
        if isinstance(event, NoteOn) and not event.continues
    ]
    loop = played.loop
    times = None if loop is None else [loop.start_time, loop.end_time]
    return {"notes": notes, "loop": times}


def play_note(ctx: Context, bank: int, program: int, key: int, velocity: int = MAX_VELOCITY) -> JSON:
    """Play a bank note until playback.stop releases it."""
    found = ctx.item(bank, Bank)
    note = found.prepare_note(program, key, velocity=velocity)
    return ctx.play(note, found.archive, 0.0)


def _numbered_values(value: Any, name: str) -> dict[int, int]:
    if value is None:
        return {}

    if not isinstance(value, dict):
        raise ArgumentError(f"variation {name} requires an object keyed by integer strings, got {value!r}")

    numbered: dict[int, int] = {}
    for key, number in value.items():
        if not isinstance(key, str) or type(number) is not int:
            raise ArgumentError(f"variation {name} requires an integer at key {key!r}, got {number!r}")

        try:
            index = int(key)
        except ValueError as error:
            raise ArgumentError(f"variation {name} key {key!r} must be an integer string") from error

        if index in numbered:
            raise ArgumentError(f"variation {name} key {key!r} repeats index {index}")

        numbered[index] = number

    return numbered
