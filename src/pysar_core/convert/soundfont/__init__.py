"""Convert game instrument banks to and from SoundFont 2 files.

to_soundfont() exports presets and decoded waves for MIDI. from_soundfont() returns a bank with import warnings.
Programs use the MIDI bank number times 128 plus the preset number. The sf2 module owns the file format.

Envelope attacks use a linear approximation of the game's exponential curve. Decay and release times may be clamped.
Import keeps one zone per key and velocity. Linked stereo samples stay paired.
"""

from pysar_core.convert.soundfont.exporting import DEFAULT_BANK_NAME, soundfont_warnings, to_soundfont
from pysar_core.convert.soundfont.importing import ImportedBank, from_soundfont

__all__ = ["DEFAULT_BANK_NAME", "ImportedBank", "from_soundfont", "soundfont_warnings", "to_soundfont"]
