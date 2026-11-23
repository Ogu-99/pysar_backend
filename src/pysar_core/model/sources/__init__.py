"""Resolve editable archive items into playable sound resources.

The public queries cover item selection and sequence code alongside instruments and streams. Resource files may live in
companion folders or external group containers. Cached parsed data and decoded code are shared read-only snapshots.
"""

from .files import file_data as file_data
from .files import stored_contents as stored_contents
from .files import stored_file_data as stored_file_data
from .instruments import bank_of as bank_of
from .instruments import copy_instruments_of as copy_instruments_of
from .instruments import instrument_wave_of as instrument_wave_of
from .instruments import instruments_of as instruments_of
from .instruments import numbered_banks as numbered_banks
from .instruments import numbered_instruments as numbered_instruments
from .instruments import stored_wave as stored_wave
from .instruments import wave_of as wave_of
from .instruments import wave_sound_data_of as wave_sound_data_of
from .instruments import wave_sound_file_data as wave_sound_file_data
from .selection import SoundSelector as SoundSelector
from .selection import find_bank as find_bank
from .selection import find_sound as find_sound
from .selection import find_sound_or_bank as find_sound_or_bank
from .sequences import code_of as code_of
from .sequences import own_code_of as own_code_of
from .sequences import placed_code_of as placed_code_of
from .sequences import placed_sequence_of as placed_sequence_of
from .sequences import sequence_of as sequence_of
from .streams import aac_encoder_delay as aac_encoder_delay
from .streams import stream_of as stream_of
from .streams import stream_timing as stream_timing
from .streams import stream_tracks as stream_tracks
