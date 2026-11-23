"""Select the relative bases used by Wii sound references.

Format readers and writers share these base names when evaluating typed offsets. A reference is resolved only within
the corresponding active binary context.
"""

from pysar_core.binary.structs import Padding, Struct, u8, u32
from pysar_core.errors import FormatError

REF_ADDRESS = 0
REF_OFFSET = 1
REF_FORMAT = "BB2xI"


class DataRef(Struct, size=0x08):
    ref_type: u8 = REF_ADDRESS
    data_type: u8 = 0
    padding = Padding(2)
    value: u32 = 0

    @property
    def is_null(self) -> bool:
        return self.ref_type == REF_ADDRESS and self.value == 0

    def resolve(self, base: int, *, source_offset: int | None = None) -> int | None:
        if self.is_null:
            return None

        if self.ref_type != REF_OFFSET:
            raise FormatError(
                f"unexpected runtime address 0x{self.value:X} in file data", offset=source_offset, code="bad-offset"
            )

        return base + self.value
