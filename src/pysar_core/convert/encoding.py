"""Encode audio as standalone Nintendo streams and waves.

Use encode() to write decoded Audio or a WAV, FLAC, Ogg Vorbis or MP3 source to a path. encode_file() returns bytes
for an explicit target. Extensions select the format family. The target selects platform-specific versions and sample
formats.
"""

import enum
import os
from pathlib import Path

from pysar_core.binary import Buffer
from pysar_core.codec import afc, audio_files
from pysar_core.codec import nitro as ds_audio
from pysar_core.codec import nw as nw_audio
from pysar_core.codec import nw4r as wii_audio
from pysar_core.codec.audio import Audio
from pysar_core.errors import UnsupportedError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import FileKind, bwav
from pysar_core.formats.jaudio import afc as afc_stream
from pysar_core.formats.jaudio import strm as ast
from pysar_core.formats.jaudio.common import VERSION as JAUDIO_VERSION
from pysar_core.formats.nitro import strm, swav
from pysar_core.formats.nw import stm, wav
from pysar_core.formats.nw4r import rstm, rwav
from pysar_core.formats.nw4r.rwav import FORMAT_ADPCM, FORMAT_PCM8, FORMAT_PCM16
from pysar_core.formats.support import Target, platform_named
from pysar_core.formats.wav import read_wav
from pysar_core.platform import Family, Platform
from pysar_core.quality import Quality
from pysar_core.sounds import alto
from pysar_core.versions import Version

KINDS = (FileKind.STREAM, FileKind.WAVE)

VERSIONS: dict[tuple[Family, Platform], dict[FileKind, Version]] = {
    (Family.NITRO, Platform.DS): {FileKind.STREAM: strm.VERSIONS.newest, FileKind.WAVE: swav.VERSIONS.newest},
    (Family.NW4R, Platform.WII): {FileKind.STREAM: rstm.VERSIONS.newest, FileKind.WAVE: rwav.VERSIONS.newest},
    (Family.CTR, Platform.THREE_DS): {FileKind.STREAM: stm.VERSIONS[Family.CTR].oldest, FileKind.WAVE: Version(2, 1)},
    (Family.CAFE, Platform.WII_U): {FileKind.STREAM: Version(0, 3), FileKind.WAVE: Version(0, 1, 1)},
    # Every Switch game reads these. Streams have the original loop, which the Switch's tools always write.
    (Family.CAFE, Platform.SWITCH): {FileKind.STREAM: Version(0, 4), FileKind.WAVE: Version(0, 1, 1)},
    (Family.JAUDIO2, Platform.WII): {FileKind.STREAM: JAUDIO_VERSION},
    (Family.JAUDIO2, Platform.GAMECUBE): {FileKind.STREAM: JAUDIO_VERSION},
    (Family.JAUDIO1, Platform.GAMECUBE): {FileKind.STREAM: JAUDIO_VERSION},
    (Family.ALTO, Platform.SWITCH): {FileKind.STREAM: Version(1, 0)},
}

PLATFORMS = {
    Family.NW4R: Platform.WII,
    Family.CTR: Platform.THREE_DS,
    Family.CAFE: Platform.WII_U,
    Family.NITRO: Platform.DS,
    Family.JAUDIO2: Platform.WII,
    Family.JAUDIO1: Platform.GAMECUBE,
    Family.ALTO: Platform.SWITCH,
}
EXTENSIONS = {
    kind.extension(family): (kind, family) for kind in KINDS for family in PLATFORMS if family.letter is not None
}

for _family in (Family.JAUDIO2, Family.JAUDIO1, Family.ALTO):
    EXTENSIONS[FileKind.STREAM.extension(_family)] = (FileKind.STREAM, _family)

Loop = tuple[int, int] | bool

AudioSource = Audio | StrPath | Buffer


class SampleFormat(enum.Enum):
    DSP_ADPCM = "dsp_adpcm"
    IMA_ADPCM = "ima_adpcm"
    PCM16 = "pcm16"
    PCM8 = "pcm8"
    AFC_ADPCM = "afc_adpcm"

    @property
    def code(self) -> int:
        return _SAMPLE_FORMAT_CODES[self]


_SAMPLE_FORMAT_CODES = {
    SampleFormat.DSP_ADPCM: FORMAT_ADPCM,
    SampleFormat.IMA_ADPCM: swav.FORMAT_ADPCM,
    SampleFormat.PCM16: FORMAT_PCM16,
    SampleFormat.PCM8: FORMAT_PCM8,
    SampleFormat.AFC_ADPCM: afc_stream.FORMAT_ADPCM,
}

_NAMES = {
    SampleFormat.DSP_ADPCM: "DSP-ADPCM",
    SampleFormat.IMA_ADPCM: "IMA-ADPCM",
    SampleFormat.PCM16: "PCM16",
    SampleFormat.PCM8: "PCM8",
    SampleFormat.AFC_ADPCM: "AFC ADPCM4",
}

_NINTENDOWARE_FORMATS = (SampleFormat.DSP_ADPCM, SampleFormat.PCM16, SampleFormat.PCM8)
_FAMILY_FORMATS = {
    Family.NITRO: (SampleFormat.IMA_ADPCM, SampleFormat.PCM16, SampleFormat.PCM8),
    Family.NW4R: _NINTENDOWARE_FORMATS,
    Family.CTR: _NINTENDOWARE_FORMATS,
    Family.CAFE: _NINTENDOWARE_FORMATS,
    # Match the PCM16 default used by Super Mario Galaxy 2.
    Family.JAUDIO2: (SampleFormat.PCM16, SampleFormat.AFC_ADPCM),
    Family.JAUDIO1: (SampleFormat.AFC_ADPCM,),
    # BWAV also stores Opus, which only Alto collections that use it encode (game_audio.alto.editing).
    Family.ALTO: (SampleFormat.DSP_ADPCM, SampleFormat.PCM16),
}


def sample_formats(family: Family, kind: FileKind | None = None) -> tuple[SampleFormat, ...]:
    formats = _FAMILY_FORMATS.get(family)
    if formats is None:
        raise UnsupportedError(f"cannot encode audio for family {family.display_name!r}")

    if family is Family.NW4R and kind is FileKind.STREAM:
        return (SampleFormat.DSP_ADPCM,)

    return formats


def sample_format_name(sample_format: SampleFormat) -> str:
    return _NAMES[sample_format]


def sample_format_code(sample_format: SampleFormat | int | None, target: Target | None = None) -> int:
    if sample_format is None:
        if target is None:
            return FORMAT_ADPCM

        return sample_formats(target.family)[0].code

    if not isinstance(sample_format, SampleFormat):
        return sample_format

    if target is None:
        return sample_format.code

    formats = sample_formats(target.family)
    if sample_format not in formats:
        raise UnsupportedError(
            f"sample format {_NAMES[sample_format]!r} is unavailable for {target.platform.value!r}. "
            f"Expected {' or '.join(_NAMES[each] for each in formats)}"
        )

    return sample_format.code


def encode(
    source: AudioSource,
    *,
    to: StrPath,
    loop: Loop = True,
    sample_format: SampleFormat | int | None = None,
    version: Version | None = None,
    quality: Quality = Quality.CONSOLE,
    target: Target | None = None,
) -> Path:
    """Encode audio and replace the destination file.

    Args:
        loop: True preserves the source loop. False disables it. A pair supplies exclusive sample endpoints.
    """
    path = Path(to)
    audio = audio_of(source, loop, quality)
    data = encode_audio(audio, path.suffix, sample_format, version, quality, target=target)
    save_file(path, data)
    return path


def encode_audio(
    audio: Audio,
    extension: str,
    sample_format: SampleFormat | int | None = None,
    version: Version | None = None,
    quality: Quality = Quality.CONSOLE,
    *,
    target: Target | None = None,
) -> bytes:
    kind, family = _kind_of(extension)
    if target is None:
        target = Target(PLATFORMS[family], family=family)
    elif target.family is family:
        version = version or target.versions.get(kind)
    else:
        raise UnsupportedError(f"extension {extension!r} does not match target platform {target.platform.value!r}")

    return encode_file(audio, kind, target, sample_format=sample_format, version=version, quality=quality)


def encode_file(
    audio: Audio,
    kind: FileKind,
    target: Target,
    *,
    sample_format: SampleFormat | int | None = None,
    version: Version | None = None,
    quality: Quality = Quality.CONSOLE,
) -> bytes:
    code = sample_format_code(sample_format, target)
    audio.check()
    if audio.loop is not None:
        end = audio.loop[1]
        channels = [samples[:end] for samples in audio.channels]
        audio = Audio(channels, audio.sample_rate, audio.loop)

    platform = target.platform
    versions = VERSIONS.get((target.family, platform))
    if versions is None:
        raise UnsupportedError(f"cannot encode audio for platform {platform_named(target.family, platform)!r}")

    if kind not in versions:
        if kind not in KINDS:
            raise UnsupportedError(f"cannot encode audio as file kind {kind.name.lower()!r}")

        raise UnsupportedError(
            f"file kind {kind.name.lower()!r} is unavailable for {platform_named(target.family, platform)!r}"
        )

    version = version or versions[kind]

    closely = quality is Quality.BEST
    if target.family is Family.ALTO:
        return _alto_file(audio, code, closely)

    if target.family is Family.NITRO:
        return _nitro_file(audio, kind, code, version, closely)

    if target.family is Family.JAUDIO2:
        return _jaudio2_file(audio, code, closely)

    if target.family is Family.JAUDIO1:
        return _jaudio1_file(audio, code, closely)

    if target.family is not Family.NW4R:
        return _nw_file(audio, kind, platform, code, version, closely)

    if kind is FileKind.WAVE:
        wave = wii_audio.encode_wave(audio, sample_format=code, closely=closely)
        wave.version = version
        return rwav.write(wave)

    if code != FORMAT_ADPCM:
        raise UnsupportedError(f"wii streams require DSP-ADPCM, got sample format code {code!r}")

    stream = wii_audio.encode_stream(audio, version, closely=closely)
    return rstm.write(stream)


def audio_of(source: AudioSource, loop: Loop = True, quality: Quality = Quality.CONSOLE) -> Audio:
    """Return audio as given or decoded from a WAV, FLAC, Ogg Vorbis or MP3 file with its loop.

    Args:
        loop: True keeps the audio's loop. False drops it. A pair replaces it.
    """
    if isinstance(source, Audio):
        audio = source
    else:
        data = Path(source).read_bytes() if isinstance(source, str | os.PathLike) else source
        audio = _decoded(data, quality)

    if loop is True:
        return audio

    return Audio(audio.channels, audio.sample_rate, loop or None)


def _decoded(data: Buffer, quality: Quality) -> Audio:
    if audio_files.format_of(data) is None:
        return read_wav(data, dither=quality is Quality.BEST)

    return audio_files.decode(data).audio


def _nw_file(
    audio: Audio, kind: FileKind, platform: Platform, sample_format: int, version: Version, closely: bool
) -> bytes:
    if kind is FileKind.STREAM:
        stream = nw_audio.encode_stream(
            audio, encoding=sample_format, platform=platform, version=version, closely=closely
        )
        return stm.write(stream)

    wave = nw_audio.encode_wave(audio, encoding=sample_format, platform=platform, version=version, closely=closely)
    return wav.write(wave)


def _nitro_file(audio: Audio, kind: FileKind, sample_format: int, version: Version, closely: bool) -> bytes:
    if kind is FileKind.STREAM:
        stream = ds_audio.encode_stream(audio, encoding=sample_format, closely=closely)
        stream.version = version
        return strm.write(stream)

    mono = Audio([ds_audio.mixed_down(audio)], audio.sample_rate, audio.loop)
    wave = ds_audio.encode_wave(mono, encoding=sample_format, closely=closely)
    return swav.write(swav.Swav(wave, version))


def _jaudio2_file(audio: Audio, code: int, closely: bool) -> bytes:
    stream_format = _AST_FORMATS.get(code)
    if stream_format is None:
        raise UnsupportedError(f"jaudio2 streams require PCM16 or AFC ADPCM4, got sample format code {code!r}")

    return ast.write(afc.encode_stream(audio, stream_format, closely=closely))


_AST_FORMATS = {SampleFormat.PCM16.code: ast.FORMAT_PCM16, SampleFormat.AFC_ADPCM.code: ast.FORMAT_ADPCM4}


def _alto_file(audio: Audio, sample_format: int, closely: bool) -> bytes:
    codec = _BWAV_CODECS.get(sample_format)
    if codec is None:
        raise UnsupportedError(f"BWAV recordings require DSP-ADPCM or PCM16, got sample format code {sample_format!r}")

    return alto.encode_bwav(audio, codec, closely=closely)


_BWAV_CODECS = {SampleFormat.DSP_ADPCM.code: bwav.FORMAT_ADPCM, SampleFormat.PCM16.code: bwav.FORMAT_PCM16}


def _jaudio1_file(audio: Audio, sample_format: int, closely: bool) -> bytes:
    if sample_format != SampleFormat.AFC_ADPCM.code:
        raise UnsupportedError(f"jaudio1 streams require AFC ADPCM4, got sample format code {sample_format!r}")

    # AFC stores two channels even for a mono recording.
    if audio.channel_count == 1:
        audio = Audio([audio.channels[0]] * 2, audio.sample_rate, audio.loop)

    return afc_stream.write(afc.encode_afc_stream(audio, closely=closely))


def _kind_of(extension: str) -> tuple[FileKind, Family]:
    found = EXTENSIONS.get(extension.lower())
    if found is None:
        raise UnsupportedError(f"unsupported audio extension {extension!r}. Expected {' or '.join(EXTENSIONS)}")

    return found
