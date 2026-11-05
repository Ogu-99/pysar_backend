"""Convert game instrument banks to and from Downloadable Sounds files.

to_dls() writes Level 2 collections for use with exported MIDI. from_dls() reads Level 1 and Level 2 into game banks.
Programs use the (MIDI bank number x 128 + the program number). Drum kits use bank 128.

Stereo waves become paired regions. Import warnings describe features the game cannot reproduce.
"""

from pysar_core.convert.downloadable_sounds.exporting import dls_warnings, to_dls
from pysar_core.convert.downloadable_sounds.importing import from_dls

__all__ = ["dls_warnings", "from_dls", "to_dls"]
