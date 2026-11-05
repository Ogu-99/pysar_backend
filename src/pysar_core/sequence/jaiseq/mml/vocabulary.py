"""Describe JaiSeq MML words and argument forms for editors.

vocabulary() builds completion data for a dialect. Label-argument information distinguishes references from numeric
operands. Command parsing remains in the commands module.
"""

from collections.abc import Mapping

from pysar_core.sequence.jaiseq.dialect import JaiDialect, Layout
from pysar_core.sequence.jaiseq.mml.items import words_of
from pysar_core.sequence.mml import Vocabulary, Word

ARGUMENTS_2: Mapping[str, tuple[str, ...]] = {
    "note_on": ("key", "voice", "velocity"),
    "note_off": ("voice",),
    "note": ("flags", "key", "velocity", "length"),
    "set_last_note": ("key",),
    "param_e": ("parameter", "value"),
    "param_i": ("parameter", "value"),
    "param_ei": ("parameter", "value", "ticks"),
    "param_ii": ("parameter", "value", "ticks"),
    "open_track": ("child", "label"),
    "close_track": ("child",),
    "call": ("label",),
    "call_f": ("condition", "label"),
    "ret_f": ("condition",),
    "jmp": ("label",),
    "jmp_f": ("condition", "label"),
    "jmp_table": ("index", "table"),
    "call_table": ("index", "table"),
    "loop_s": ("count",),
    "read_port": ("port", "register"),
    "write_port": ("port", "value"),
    "check_port_import": ("port",),
    "check_port_export": ("port",),
    "parent_write_port": ("port", "value"),
    "child_write_port": ("child_port", "value"),
    "parent_read_port": ("port", "register"),
    "child_read_port": ("child_port", "register"),
    "reg_load": ("register", "value"),
    "reg": ("operation", "register", "value"),
    "reg_i": ("operation", "register", "value"),
    "reg_uni": ("operation", "register"),
    "reg_tbl_load": ("operation", "register", "data", "index"),
    "tempo": ("bpm",),
    "bank_prg": ("bank_program",),
    "bank": ("bank",),
    "prg": ("program",),
    "env_scale_set": ("oscillator", "scale"),
    "env_set": ("oscillator", "data"),
    "simple_adsr": ("attack", "hold", "decay", "sustain", "release"),
    "bus_connect": ("line", "mix"),
    "iir_cut_off": ("cutoff",),
    "iir_set": ("a", "b", "c", "d"),
    "fir_set": ("data",),
    "wait_byte": ("ticks",),
    "set_int_table": ("data",),
    "set_interrupt": ("mask",),
    "dis_interrupt": ("mask",),
    "int_timer": ("count", "interval"),
    "sync_cpu": ("value",),
    "extended": ("opcode",),
}

ARGUMENTS_1: Mapping[str, tuple[str, ...]] = {
    "open_track": ("child", "label"),
    "open_track_bros": ("child", "label"),
    "call": ("label",),
    "call_f": ("condition", "label"),
    "ret_f": ("condition",),
    "jmp": ("label",),
    "jmp_f": ("condition", "label"),
    "loop_s": ("count",),
    "read_port": ("port", "register"),
    "write_port": ("port", "value"),
    "check_port_import": ("port",),
    "check_port_export": ("port",),
    "wait_reg": ("ticks",),
    "connect_name": ("a", "b"),
    "parent_write_port": ("port", "value"),
    "child_write_port": ("child_port", "value"),
    "nop_d3": ("a", "b"),
    "set_last_note": ("key",),
    "time_relate": ("mode",),
    "simple_osc": ("oscillator",),
    "simple_env": ("which", "data"),
    "simple_adsr": ("attack", "decay", "sustain", "release", "time"),
    "transpose": ("semitones",),
    "close_track": ("child",),
    "out_switch": ("switch",),
    "update_sync": ("value",),
    "bus_connect": ("line", "mix"),
    "pause_status": ("status",),
    "set_interrupt": ("interrupt", "label"),
    "dis_interrupt": ("interrupt",),
    "int_timer": ("count", "interval"),
    "sync_cpu": ("value",),
    "wait_3": ("ticks",),
    "pan_pow_set": ("a", "b", "c", "d", "e"),
    "iir_set": ("a", "b", "c", "d"),
    "fir_set": ("data",),
    "ext_set": ("data",),
    "pan_sw_set": ("a", "b", "c"),
    "osc_route": ("route",),
    "iir_cut_off": ("cutoff",),
    "osc_full": ("flags", "data", "data"),
    "reg_op": ("selector", "register", "value"),
    "reg_table": ("selector", "register", "base", "index"),
    "tempo": ("bpm",),
    "time_base": ("timebase",),
}

ALIASES = {"jump": "jmp", "fin": "finish", "loop_start": "loop_s", "loop_end": "loop_e", "opentrack": "open_track"}

FLOW_WORDS = (
    "call",
    "call_f",
    "call_table",
    "jmp",
    "jmp_f",
    "jmp_table",
    "ret",
    "ret_f",
    "ret_i",
    "loop_s",
    "loop_e",
    "open_track",
    "open_track_bros",
    "close_track",
    "finish",
)


def vocabulary(dialect: JaiDialect) -> Vocabulary:
    words = [
        Word(info.name, _arguments(dialect, info.name), ())
        for info in dialect.commands.values()
        if info.layout in (Layout.OPERANDS, Layout.CUSTOM, Layout.EXTENDED)
    ]

    words += [Word(name, (), ()) for name in dialect.extended.values()]
    first_generation = dialect.generation == 1
    words += [
        Word("voice_off", ("voice",), ()),
        Word("wait", ("ticks",), ()),
        Word("printf", ("text", "values"), ()),
        Word("data", ("bytes",), ()),
        Word("table", ("label", "label"), ()),
        Word("raw", ("bytes",), ()),
    ]
    names = {word.name for word in words}
    aliases = {alias: name for alias, name in ALIASES.items() if name in names}
    note = Word("note", ("velocity", "length"), ())
    constants = dict(words_of(dialect).constants)
    if first_generation:
        words = [word for word in words if word.name != "extended"]

    return Vocabulary(tuple(words), note, aliases, constants)


def flow_words(dialect: JaiDialect) -> tuple[str, ...]:
    names = {info.name for info in dialect.commands.values()}
    return tuple(name for name in FLOW_WORDS if name in names)


def label_arguments(dialect: JaiDialect) -> dict[str, tuple[int, ...]]:
    found: dict[str, tuple[int, ...]] = {}
    for info in dialect.commands.values():
        if info.addresses and info.points is not None:
            found[info.name] = info.addresses

    return found


def _arguments(dialect: JaiDialect, name: str) -> tuple[str, ...]:
    if dialect.generation == 1:
        return _arguments_1(name)

    return ARGUMENTS_2.get(name, ())


def _arguments_1(name: str) -> tuple[str, ...]:
    found = ARGUMENTS_1.get(name)
    if found is not None:
        return found

    if name.startswith("param_"):
        timed = len(name.removeprefix("param_")) > 1
        return ("parameter", "value", "ticks") if timed else ("parameter", "value")

    if name.startswith("reg_"):
        return ("register", "value")

    return ()
