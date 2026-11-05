"""Encode and decode Nintendo DS audio.

Wave and stream helpers support PCM and IMA-ADPCM. Encoding adjusts sample rates and loop alignment to DS hardware
limits. PSG helpers generate square waves and noise.
"""

import math
import os
from array import array
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial

from pysar_core.binary import Buffer, align_up
from pysar_core.codec import _kernels, pcm
from pysar_core.codec.audio import Audio, SampleArray, check_writable, loop_to_end
from pysar_core.codec.channels import PCM8_SAMPLE_SIZE, PCM16_SAMPLE_SIZE, PcmDecoder
from pysar_core.errors import FormatError, UnsupportedError
from pysar_core.formats.nitro import strm, swav
from pysar_core.platform import ByteOrder

PCM8 = 0
PCM16 = 1
IMA_ADPCM = 2

WORD_SIZE = 4
SAMPLES_PER_WORD = {PCM8: 4, PCM16: 2, IMA_ADPCM: 8}
IMA_ADPCM_HEADER_SIZE = 4
IMA_ADPCM_HEADER_WORDS = IMA_ADPCM_HEADER_SIZE // WORD_SIZE

PSG_HIGH = 0x7FFF
PSG_LOW = -0x7FFF

_SQUARE_WAVES = ("_______-", "______--", "_____---", "____----", "___-----", "__------", "_-------", "________")
_HIGH_STEP = "-"

NOISE_PERIOD = 32767
PSG_DUTIES = len(_SQUARE_WAVES)

TIMER_CLOCK = 33_513_982 // 2
STREAM_TIMER_STEP = 32
MAX_TIMER = 0xFFFF

PSG_TIMER = 8006
PSG_RATE = round(TIMER_CLOCK / PSG_TIMER)

MAX_RATE = 0xFFFF
MIN_STREAM_TIMER = math.ceil(TIMER_CLOCK / STREAM_TIMER_STEP / MAX_RATE)

MIN_RATE = TIMER_CLOCK // (MAX_TIMER + 1) + 1


STREAM_BLOCK_SIZE = 0x200
STREAM_BLOCK_SAMPLES = (STREAM_BLOCK_SIZE - IMA_ADPCM_HEADER_SIZE) * 2
MAX_STREAM_CHANNELS = 2


MIN_WAVE_WORDS = 4
MAX_LOOP_START_WORDS = 0xFFFF

LOWEST_FITTING_RATE = 8000
FITTING_STEPS = 200

UNROLLED_LOOP = 4096

RESAMPLING_REACH = 64


@dataclass(frozen=True, slots=True)
class ImaAdpcmState:
    sample: int
    index: int


@dataclass(frozen=True, slots=True)
class StreamLayout:
    channel_count: int
    block_count: int
    block_size: int
    block_samples: int
    last_block_size: int
    last_block_samples: int

    @property
    def sample_count(self) -> int:
        if not self.block_count:
            return 0

        full_blocks = self.block_count - 1
        return full_blocks * self.block_samples + self.last_block_samples


def sample_at_word(encoding: int, word: int) -> int:
    per_word = SAMPLES_PER_WORD.get(encoding)
    if per_word is None:
        raise UnsupportedError(f"unsupported DS sample encoding {encoding!r}")

    if encoding == IMA_ADPCM:
        if word < IMA_ADPCM_HEADER_WORDS:
            raise FormatError(f"word {word!r} of IMA-ADPCM data is inside its {IMA_ADPCM_HEADER_WORDS}-word header")

        word -= IMA_ADPCM_HEADER_WORDS

    return word * per_word


def wave_sample_count(encoding: int, loop_start: int, loop_length: int) -> int:
    return sample_at_word(encoding, loop_start + loop_length)


def wave_loop(encoding: int, loop_flag: bool, loop_start: int, loop_length: int) -> tuple[int, int] | None:
    if not loop_flag:
        return None

    count = wave_sample_count(encoding, loop_start, loop_length)
    return loop_to_end(sample_at_word(encoding, loop_start), count)


def decode_samples(encoding: int, data: Buffer, count: int) -> SampleArray:
    if encoding == IMA_ADPCM:
        samples, _ = decode_ima_adpcm(data, count)
        return samples

    if encoding == PCM8:
        decoder = PcmDecoder(PCM8_SAMPLE_SIZE, ByteOrder.LITTLE)
    elif encoding == PCM16:
        decoder = PcmDecoder(PCM16_SAMPLE_SIZE, ByteOrder.LITTLE)
    else:
        raise UnsupportedError(f"unsupported DS sample encoding {encoding!r}")

    return decoder.decode(data, count)


def decode_ima_adpcm(
    data: Buffer, count: int, *, start_sample: int = 0, state: ImaAdpcmState | None = None
) -> tuple[SampleArray, ImaAdpcmState]:
    if state is None and start_sample:
        raise ValueError(f"decoding from sample {start_sample!r} requires its preceding IMA-ADPCM state")

    try:
        if state is None:
            decoded, sample, index = _kernels.decode_ima_adpcm(data, count)
        else:
            with memoryview(data).cast("B") as stored, stored[IMA_ADPCM_HEADER_SIZE:] as codes:
                decoded, sample, index = _kernels.decode_ima_adpcm_codes(
                    codes, count, state.sample, state.index, start_sample
                )
    except ValueError as error:
        raise FormatError(f"cannot decode {count!r} IMA-ADPCM samples at sample {start_sample!r}") from error

    samples = pcm.decode_pcm16(decoded, pcm.NATIVE_ORDER)
    return samples, ImaAdpcmState(sample, index)


def ima_adpcm_state_at(data: Buffer, sample: int) -> ImaAdpcmState:
    _, state = decode_ima_adpcm(data, sample)
    return state


def decode_wave(
    encoding: int, data: Buffer, *, loop_flag: bool, loop_start: int, loop_length: int, sample_rate: int
) -> Audio:
    count = wave_sample_count(encoding, loop_start, loop_length)
    samples = decode_samples(encoding, data, count)
    loop = wave_loop(encoding, loop_flag, loop_start, loop_length)
    return Audio([samples], sample_rate, loop)


def decode_stream(
    encoding: int, data: Buffer, layout: StreamLayout, *, sample_rate: int, loop_start: int | None = None
) -> Audio:
    channels = [array("h") for _ in range(layout.channel_count)]
    for block in stream_blocks(encoding, data, layout):
        for channel, samples in zip(channels, block, strict=True):
            channel.extend(samples)

    loop = None
    if loop_start is not None:
        loop = loop_to_end(loop_start, layout.sample_count)

    return Audio(channels, sample_rate, loop)


def stream_blocks(
    encoding: int, data: Buffer, layout: StreamLayout, first_block: int = 0
) -> Iterator[list[SampleArray]]:
    if not 0 <= first_block <= layout.block_count:
        raise ValueError(f"first_block must be between 0 and {layout.block_count}, got {first_block!r}")

    return _decode_blocks(encoding, data, layout, first_block)


def _decode_blocks(encoding: int, data: Buffer, layout: StreamLayout, first_block: int) -> Iterator[list[SampleArray]]:
    with memoryview(data).cast("B") as samples:
        stride = layout.block_size * layout.channel_count
        for block in range(first_block, layout.block_count):
            start = block * stride
            is_last = block == layout.block_count - 1
            size = layout.last_block_size if is_last else layout.block_size
            count = layout.last_block_samples if is_last else layout.block_samples

            channels = []
            for channel in range(layout.channel_count):
                begin = start + channel * size
                with samples[begin : begin + size] as block_data:
                    channels.append(decode_samples(encoding, block_data, count))

            yield channels


def psg_square(duty: int) -> SampleArray:
    if not 0 <= duty < len(_SQUARE_WAVES):
        raise ValueError(f"duty for PSG must be from 0 through 7, got {duty!r}")

    steps = _SQUARE_WAVES[duty]
    return array("h", (PSG_HIGH if step == _HIGH_STEP else PSG_LOW for step in steps))


def psg_noise() -> SampleArray:
    return pcm.decode_pcm16(_kernels.psg_noise(NOISE_PERIOD), pcm.NATIVE_ORDER)


def mixed_down(audio: Audio) -> SampleArray:
    if audio.channel_count == 1:
        return audio.channels[0]

    return pcm.mix_down(audio.channels)


def scaled(samples: SampleArray, numerator: int, denominator: int) -> SampleArray:
    data = _kernels.scale_pcm16(samples, numerator, denominator)
    return pcm.decode_pcm16(data, pcm.NATIVE_ORDER)


def encode_samples(encoding: int, samples: SampleArray, *, block_samples: int = 0, closely: bool = False) -> bytes:
    if encoding == IMA_ADPCM:
        return _kernels.encode_ima_adpcm(samples, block_samples, closely)

    if encoding == PCM16:
        return pcm.encode_pcm16(samples, ByteOrder.LITTLE)

    if encoding == PCM8:
        return _kernels.pcm16_to_pcm8(samples)

    raise UnsupportedError(f"unsupported DS sample encoding {encoding!r}")


def wave_timer(sample_rate: int) -> int:
    timer = TIMER_CLOCK // sample_rate if sample_rate > 0 else 0
    if not 0 < timer <= MAX_TIMER:
        raise UnsupportedError(f"wave sample rate for DS {sample_rate!r} Hz exceeds hardware timer limits")

    return timer


def stream_rate(sample_rate: int) -> tuple[int, int]:
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate!r}")

    step = STREAM_TIMER_STEP
    timer = max(TIMER_CLOCK // (step * sample_rate), MIN_STREAM_TIMER)
    if timer > MAX_TIMER:
        raise UnsupportedError(f"stream sample rate for DS {sample_rate!r} Hz exceeds hardware timer limits")

    return TIMER_CLOCK // (step * timer), timer


def encode_wave(audio: Audio, *, encoding: int = IMA_ADPCM, closely: bool = False) -> swav.SNDWaveData:
    check_writable(audio, "wave")
    if audio.channel_count != 1:
        raise UnsupportedError(f"waves for DS require 1 channel, got {audio.channel_count}")

    per_word = _samples_per_word(encoding)
    while 0 < audio.sample_rate < MIN_RATE:
        doubled = 2 * audio.sample_rate
        audio = _resampled(audio, doubled, doubled)

    while True:
        if audio.sample_rate <= MAX_RATE:
            samples, sample_rate, loop_start = _wave_samples(audio, encoding)
            if sample_rate <= MAX_RATE:
                break

        half = audio.sample_rate / 2
        audio = _resampled(audio, half, round(half))

    header_words = IMA_ADPCM_HEADER_WORDS if encoding == IMA_ADPCM else 0
    words_before = header_words + (loop_start or 0) // per_word
    if words_before > MAX_LOOP_START_WORDS:
        raise UnsupportedError(f"loop start word for DS {words_before!r} exceeds {MAX_LOOP_START_WORDS}")

    data = encode_samples(encoding, samples, closely=closely)
    param = swav.SNDWaveParam(
        format=encoding,
        loopflag=loop_start is not None,
        rate=sample_rate,
        timer=wave_timer(sample_rate),
        loopstart=words_before,
        looplen=len(data) // WORD_SIZE - words_before,
    )
    return swav.SNDWaveData(param, data)


def fitted(audio: Audio, encoding: int = IMA_ADPCM) -> Audio:
    loop, rate = audio.loop, audio.sample_rate
    if loop is None:
        return audio

    words = _loop_start_word(loop, rate, encoding)
    if words <= MAX_LOOP_START_WORDS:
        return audio

    fitting = math.floor(rate * MAX_LOOP_START_WORDS / words)
    while fitting >= LOWEST_FITTING_RATE:
        moved = _resampled_loop(loop, fitting / rate)
        if _loop_start_word(moved, fitting, encoding) <= MAX_LOOP_START_WORDS:
            return _resampled(audio, fitting, fitting)

        fitting -= max(fitting // FITTING_STEPS, 1)

    raise UnsupportedError(f"loop start {loop[0]!r} for DS cannot fit above {LOWEST_FITTING_RATE} Hz")


def _loop_start_word(loop: tuple[int, int], sample_rate: int, encoding: int) -> int:
    per_word = _samples_per_word(encoding)
    rate = sample_rate
    while 0 < rate < MIN_RATE:
        loop = _resampled_loop(loop, 2 * rate / rate)
        rate *= 2

    while True:
        if rate <= MAX_RATE:
            start, stored_rate = _laid_out_loop(loop, rate, per_word)
            if stored_rate <= MAX_RATE:
                break

        half = rate / 2
        loop = _resampled_loop(loop, half / rate)
        rate = round(half)

    header_words = IMA_ADPCM_HEADER_WORDS if encoding == IMA_ADPCM else 0
    return header_words + start // per_word


def _laid_out_loop(loop: tuple[int, int], sample_rate: int, per_word: int) -> tuple[int, int]:
    length = _whole_words(loop, per_word)
    if length is not None:
        start, end = loop
        rate = sample_rate * length / (end - start)
        loop = _resampled_loop(loop, rate / sample_rate, length)
        sample_rate = round(rate)

    start = loop[0]
    return start + -start % per_word, sample_rate


def _whole_words(loop: tuple[int, int], per_word: int) -> int | None:
    start, end = loop
    repeats = per_word // math.gcd(end - start, per_word)
    if repeats > 1 and repeats * (end - start) > UNROLLED_LOOP:
        return align_up(end - start, per_word)

    return None


def _wave_samples(audio: Audio, encoding: int) -> tuple[SampleArray, int, int | None]:
    per_word = _samples_per_word(encoding)
    header_words = IMA_ADPCM_HEADER_WORDS if encoding == IMA_ADPCM else 0
    least = (MIN_WAVE_WORDS - header_words) * per_word
    samples = audio.channels[0]
    if audio.loop is None:
        count = max(align_up(len(samples), per_word), least)
        return samples + _silence(count - len(samples)), audio.sample_rate, None

    start, end = audio.loop
    length = _whole_words(audio.loop, per_word)
    if length is not None:
        rate = audio.sample_rate * length / (end - start)
        audio = _resampled(audio, rate, round(rate), length)
        assert audio.loop is not None
        samples = audio.channels[0]
        start, end = audio.loop

    repeats = per_word // math.gcd(end - start, per_word)
    moved = -start % per_word
    unit = repeats * (end - start)
    loop_length = unit
    while start + moved + loop_length < least:
        loop_length += unit

    after = moved + loop_length - (end - start)
    stored = samples[:end] + _loop_part(samples, (start, end), after)
    return stored, audio.sample_rate, start + moved


def encode_stream(audio: Audio, *, encoding: int = IMA_ADPCM, closely: bool = False) -> strm.Strm:
    check_writable(audio, "stream")
    if audio.channel_count > MAX_STREAM_CHANNELS:
        raise UnsupportedError(f"streams for DS support at most 2 channels, got {audio.channel_count}")

    sample_rate, timer = stream_rate(audio.sample_rate)
    if sample_rate != audio.sample_rate:
        played = TIMER_CLOCK / (STREAM_TIMER_STEP * timer)
        audio = _resampled(audio, played, sample_rate)

    channels, loop_start = _stream_samples(audio, encoding)
    count = len(channels[0])
    block_samples = STREAM_BLOCK_SAMPLES if encoding == IMA_ADPCM else count
    encoded = _encoded_channels(encoding, channels, block_samples, closely)

    block_count = -(-count // block_samples)
    last_samples = count - (block_count - 1) * block_samples
    block_size = _block_size(encoding, block_samples)
    last_size = _block_size(encoding, last_samples)
    blocks = [_blocks(data, block_size, block_count) for data in encoded]
    info = strm.SNDStrmHeader(
        format=encoding,
        loop_flag=loop_start is not None,
        num_channels=len(channels),
        sample_rate=sample_rate,
        timer=timer,
        loop_start=loop_start or 0,
        loop_end=count,
        num_blocks=block_count,
        block_size=block_size,
        block_samples=block_samples,
        last_block_size=last_size,
        last_block_samples=last_samples,
    )
    return strm.Strm(info, strm.interleave_blocks(blocks))


def _stream_samples(audio: Audio, encoding: int) -> tuple[list[SampleArray], int | None]:
    if audio.loop is None:
        return list(audio.channels), None

    start, end = audio.loop
    if encoding != IMA_ADPCM:
        return list(audio.channels), start

    moved = -start % STREAM_BLOCK_SAMPLES
    channels = [samples[:end] + _loop_part(samples, (start, end), moved) for samples in audio.channels]
    return channels, start + moved


def _encoded_channels(encoding: int, channels: Sequence[SampleArray], block_samples: int, closely: bool) -> list[bytes]:
    encode = partial(encode_samples, encoding, block_samples=block_samples, closely=closely)
    workers = max(1, min(len(channels), os.cpu_count() or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(encode, channels))


def _block_size(encoding: int, sample_count: int) -> int:
    if encoding == IMA_ADPCM:
        return IMA_ADPCM_HEADER_SIZE + (sample_count + 1) // 2

    sample_size = PCM16_SAMPLE_SIZE if encoding == PCM16 else PCM8_SAMPLE_SIZE
    return sample_count * sample_size


def _blocks(data: bytes, block_size: int, block_count: int) -> list[bytes]:
    last = (block_count - 1) * block_size
    full = [data[start : start + block_size] for start in range(0, last, block_size)]
    return [*full, data[last:]]


def _samples_per_word(encoding: int) -> int:
    per_word = SAMPLES_PER_WORD.get(encoding)
    if per_word is None:
        raise UnsupportedError(f"unsupported DS sample encoding {encoding!r}")

    return per_word


def _silence(count: int) -> SampleArray:
    return array("h", bytes(2 * count))


def _loop_part(samples: SampleArray, loop: tuple[int, int], count: int) -> SampleArray:
    start, end = loop
    whole = samples[start:end]
    repeats, rest = divmod(count, len(whole))
    return whole * repeats + whole[:rest]


def _resampled(audio: Audio, rate: float, stored_rate: int, loop_length: int | None = None) -> Audio:
    if audio.loop is None:
        channels = [_resample(samples, audio.sample_rate, rate) for samples in audio.channels]
        return Audio(channels, stored_rate)

    start, end = audio.loop
    new_start, new_end = _resampled_loop(audio.loop, rate / audio.sample_rate, loop_length)
    ratio = (new_end - new_start) / (end - start)
    exact_rate = audio.sample_rate * ratio
    reach = math.ceil(RESAMPLING_REACH / min(ratio, 1.0))
    needed = math.ceil(new_end / ratio) + reach
    channels = []
    for samples in audio.channels:
        more = _loop_part(samples, (start, end), max(needed - end, 0))
        extended = samples[:end] + more
        resampled = _resample(extended, audio.sample_rate, exact_rate, (start, end))
        channels.append(resampled[:new_end])

    return Audio(channels, stored_rate, (new_start, new_end))


def _resampled_loop(loop: tuple[int, int], ratio: float, loop_length: int | None = None) -> tuple[int, int]:
    start, end = loop
    if loop_length is None:
        loop_length = max(round((end - start) * ratio), 1)

    ratio = loop_length / (end - start)
    reach = math.ceil(RESAMPLING_REACH / min(ratio, 1.0))
    new_start = math.ceil((start + reach) * ratio)
    return new_start, new_start + loop_length


def _resample(samples: SampleArray, from_rate: float, to_rate: float, loop: tuple[int, int] = (0, 0)) -> SampleArray:
    data = _kernels.resample(samples, from_rate, to_rate, *loop)
    return pcm.decode_pcm16(data, pcm.NATIVE_ORDER)
