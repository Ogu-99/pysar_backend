"""Map JaiSeq MML operands to readable constant names.

Words provides the constants accepted by the expression reader and preferred by the writer. The selected dialect
controls which register names and operand categories are available.
"""

import enum
from collections.abc import Mapping

from pysar_core.sequence.jaiseq.commands import Condition
from pysar_core.sequence.jaiseq.dialect import JaiDialect
from pysar_core.sequence.jaiseq.jaudio1.tracks import Register1, Timed1
from pysar_core.sequence.jaiseq.registers import Operation, SpecialRegister
from pysar_core.sequence.jaiseq.tracks import PORTS, Timed
from pysar_core.sequence.mml.names import key_of


class Shown(enum.Enum):
    DECIMAL = enum.auto()
    HEX = enum.auto()
    SIGNED = enum.auto()
    KEY = enum.auto()
    CONDITION = enum.auto()
    OPERATION = enum.auto()
    PARAMETER = enum.auto()
    REGISTER = enum.auto()
    BRANCH = enum.auto()


_D = Shown.DECIMAL
_H = Shown.HEX
_S = Shown.SIGNED
_K = Shown.KEY
_C = Shown.CONDITION
_O = Shown.OPERATION
_P = Shown.PARAMETER
_R = Shown.REGISTER

SHOWN_2: Mapping[str, tuple[Shown, ...]] = {
    "note_on": (_K, _D, _D),
    "note": (_H, _K, _D, _D),
    "set_last_note": (_K,),
    "param_e": (_P, _D),
    "param_i": (_P, _S),
    "param_ei": (_P, _D, _D),
    "param_ii": (_P, _S, _D),
    "call_f": (_C,),
    "jmp_f": (_C,),
    "ret_f": (_C,),
    "read_port": (_D, _R),
    "parent_read_port": (_D, _R),
    "child_read_port": (_H, _R),
    "child_write_port": (_H,),
    "reg_load": (_R, _D),
    "reg": (_O, _R),
    "reg_i": (_O, _R, _D),
    "reg_uni": (_O, _R),
    "reg_tbl_load": (_O, _R),
    "bank_prg": (_H,),
    "bus_connect": (_D, _H),
    "iir_set": (_S, _S, _S, _S),
    "set_interrupt": (_H,),
    "dis_interrupt": (_H,),
}

SHOWN_1: Mapping[str, tuple[Shown, ...]] = {
    "call_f": (Shown.BRANCH,),
    "jmp_f": (Shown.BRANCH,),
    "ret_f": (_C,),
    "read_port": (_D, _R),
    "child_write_port": (_H,),
    "set_last_note": (_K,),
    "connect_name": (_H, _H),
    "iir_set": (_S, _S, _S, _S),
    "reg_op": (_H, _R),
    "reg_table": (_H, _R),
}

PORT_REGISTERS = {f"PORT_{port}": SpecialRegister.PORTS + port for port in range(PORTS)}


def shown_1(name: str) -> tuple[Shown, ...]:
    shown = SHOWN_1.get(name)
    if shown is not None:
        return shown

    if name.startswith("param_"):
        source = name.removeprefix("param_")[:1]
        return (_P, _S if source == "w" else _D)

    if name.startswith("reg_"):
        return (_R,)

    return ()


def shown_of(dialect: JaiDialect, name: str) -> tuple[Shown, ...]:
    if dialect.generation == 1:
        return shown_1(name)

    return SHOWN_2.get(name, ())


def _names(*enums: type[enum.IntEnum]) -> dict[str, int]:
    return {member.name: member.value for kind in enums for member in kind}


def _readable(constants: dict[str, int]) -> dict[str, int]:
    return {name: value for name, value in constants.items() if key_of(name) is None}


class Words:
    def __init__(self, dialect: JaiDialect) -> None:
        self.conditions = _readable(_names(Condition))
        if dialect.generation == 1:
            self.operations: dict[str, int] = {}
            self.parameters = _readable(_names(Timed1))
            registers = _names(Register1)
        else:
            self.operations = _readable(_names(Operation))
            self.parameters = _readable(_names(Timed))
            registers = {
                name: value for name, value in _names(SpecialRegister).items() if value > SpecialRegister.PORTS
            }

        self.registers = _readable({**registers, **PORT_REGISTERS})
        self.constants = {**self.conditions, **self.operations, **self.parameters, **self.registers}
        self._by_value = {
            Shown.CONDITION: _by_value(self.conditions),
            Shown.OPERATION: _by_value(self.operations),
            Shown.PARAMETER: _by_value(self.parameters),
            Shown.REGISTER: _by_value(self.registers),
        }

    def name_of(self, shown: Shown, value: int) -> str | None:
        names = self._by_value.get(shown)
        return None if names is None else names.get(value)


def _by_value(constants: Mapping[str, int]) -> dict[int, str]:
    found: dict[int, str] = {}
    for name, value in constants.items():
        found.setdefault(value, name)

    return found
