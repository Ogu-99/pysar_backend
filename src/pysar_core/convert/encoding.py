import enum
import os
from pathlib import Path

from pysar_core.binary import Buffer
from pysar_core.codec import afc
from pysar_core.codec import nitro as ds_audio
from pysar_core.codec import nw as nw_audio
from pysar_core.codec import nw4r as wii_audio
from pysar_core.codec.audio import Audio
from pysar_core.convert.wav import read_wav
from pysar_core.errors import UnsupportedError
from pysar_core.filesystem import StrPath, save_file
from pysar_core.formats import FileKind
from pysar_core.formats.jaudio import afc as afc_stream
from pysar_core.formats.jaudio import strm as ast
from pysar_core.formats.jaudio.common import VERSION as JAUDIO_VERSION
from pysar_core.formats.nitro import strm, swav
from pysar_core.formats.nw import stm, wav
from pysar_core.formats.nw4r import rstm, rwav
from pysar_core.formats.nw4r.rwav import FORMAT_ADPCM, FORMAT_PCM8, FORMAT_PCM16
from pysar_core.formats.support import Target, platform_named
from pysar_core.platform import Family, Platform
from pysar_core.quality import Quality
from pysar_core.versions import Version

# The kinds of files encode() write
KINDS = (FileKind.STREAM, FileKind.WAVE)

VERSIONS: dict[tuple[Family, Platform], dict[FileKind, Version]] = {
    (Family.NITRO, Platform.DS): {
        FileKind.STREAM: strm.VERSIONS.newest,
        FileKind.WAVE: swav.VERSIONS.newest,
    },
    (Family.NW4R, Platform.WII): {
        FileKind.STREAM: rstm.VERSIONS.newest,
        FileKind.WAVE: rwav.VERSIONS.newest,
    },
    (Family.CTR, Platform.THREE_DS): {
        FileKind.STREAM: stm.VERSIONS[Family.CTR].oldest,
        FileKind.WAVE: Version(2, 1),
    },
    (Family.CAFE, Platform.WII_U): {
        FileKind.STREAM: Version(0, 3),
        FileKind.WAVE: Version(0, 1, 1),
    },

    (Family.JAUDIO2, Platform.WII): {FileKind.STREAM: JAUDIO_VERSION},
    (Family.JAUDIO2, Platform.GAMECUBE): {FileKind.STREAM: JAUDIO_VERSION},
    (Family.JAUDIO1, Platform.GAMECUBE): {FileKind.STREAM: JAUDIO_VERSION},
}

PLATFORMS = {
    Family.NW4R: Platform.WII,
    Family.CTR: Platform.THREE_DS,
    Family.CAFE: Platform.WII_U,
    Family.NITRO: Platform.DS,
    Family.JAUDIO2: Platform.WII,
    Family.JAUDIO1: Platform.GAMECUBE,
}
EXTENSIONS = {
    kind.extension(family): (kind, family)
    for kind in KINDS
    for family in PLATFORMS
    if family.letter is not None
}

for _family in (Family.JAUDIO2, Family.JAUDIO1):
    EXTENSIONS[FileKind.STREAM.extension(_family)] = (FileKind.STREAM, _family)

# How a loop is picked:
#     True  => keeps the loop of the source
#     False => plays it once and picks a start and an end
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

# How messages name the sample formats.
_NAMES = {
    SampleFormat.DSP_ADPCM: "DSP-ADPCM",
    SampleFormat.IMA_ADPCM: "IMA-ADPCM",
    SampleFormat.PCM16: "PCM16",
    SampleFormat.PCM8: "PCM8",
    SampleFormat.AFC_ADPCM: "AFC ADPCM4",
}

# The sample formats of the files of each family
_NINTENDOWARE_FORMATS = (SampleFormat.DSP_ADPCM, SampleFormat.PCM16, SampleFormat.PCM8)
_FAMILY_FORMATS = {
    Family.NITRO: (SampleFormat.IMA_ADPCM, SampleFormat.PCM16, SampleFormat.PCM8),
    Family.NW4R: _NINTENDOWARE_FORMATS,
    Family.CTR: _NINTENDOWARE_FORMATS,
    Family.CAFE: _NINTENDOWARE_FORMATS,
    # Pysar writes JAudio2's streams in PCM16 by default
    # like Super Mario Galaxy 2's
    Family.JAUDIO2: (SampleFormat.PCM16, SampleFormat.AFC_ADPCM),
    # and JAudio1 in ADPCM4 like Luigi's Mansion
    Family.JAUDIO1: (SampleFormat.AFC_ADPCM,),
}


def sample_formats(family: Family, kind: FileKind | None = None) -> tuple[SampleFormat, ...]:
    formats = _FAMILY_FORMATS.get(family)
    if formats is None:
        raise UnsupportedError(f"Audio can't be written as {family.display_name} files yet")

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
        names = [_NAMES[each] for each in formats]
        known = ", ".join(names)
        raise UnsupportedError(
            f"{target.platform.value} files have no {_NAMES[sample_format]}, only "
            f"{known}."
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
    path = Path(to)
    audio = audio_of(source, loop, quality)
    data = encode_audio(
        audio, path.suffix, sample_format, version, quality, target=target
    )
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
        raise UnsupportedError(
            f"{target.platform.value} files aren't {extension} files"
        )

    return encode_file(
        audio,
        kind,
        target,
        sample_format=sample_format,
        version=version,
        quality=quality,
    )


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
        raise UnsupportedError(f"Audio can't be written as {platform_named(target.family, platform)} files yet")

    if kind not in versions:
        if kind not in KINDS:
            raise UnsupportedError(f"Cannot encode audio as {kind.name.lower()} files.")

        raise UnsupportedError(f"{platform_named(target.family, platform)} has no {kind.name.lower()} files.")

    version = version or versions[kind]

    closely = quality is Quality.BEST
    if target.family is Family.NITRO:
        return _nitro_file(audio, kind, code, version, closely)

    if target.family is Family.JAUDIO2:
        return _jaudio_file(audio, code, closely)

    if target.family is Family.JAUDIO1:
        return _jaudio1_file(audio, code, closely)

    if target.family is not Family.NW4R:
        return _nw_file(audio, kind, platform, code, version, closely)

    if kind is FileKind.WAVE:
        wave = wii_audio.encode_wave(audio, sample_format=code, closely=closely)
        wave.version = version
        return rwav.write(wave)

    if code != FORMAT_ADPCM:
        raise UnsupportedError("Wii streams are written in DSP-ADPCM only")

    stream = wii_audio.encode_stream(audio, version, closely=closely)
    return rstm.write(stream)


def audio_of(
    source: AudioSource,
    loop: Loop = True,
    quality: Quality = Quality.CONSOLE,
) -> Audio:
    dither = quality is Quality.BEST
    if isinstance(source, Audio):
        audio = source
    elif isinstance(source, str | os.PathLike):
        audio = read_wav(Path(source).read_bytes(), dither=dither)
    else:
        audio = read_wav(source, dither=dither)

    if loop is True:
        return audio

    return Audio(audio.channels, audio.sample_rate, loop or None)


def _nw_file(
    audio: Audio,
    kind: FileKind,
    platform: Platform,
    sample_format: int,
    version: Version,
    closely: bool,
) -> bytes:
    if kind is FileKind.STREAM:
        stream = nw_audio.encode_stream(
            audio,
            encoding=sample_format,
            platform=platform,
            version=version,
            closely=closely,
        )
        return stm.write(stream)

    wave = nw_audio.encode_wave(
        audio,
        encoding=sample_format,
        platform=platform,
        version=version,
        closely=closely,
    )
    return wav.write(wave)


def _nitro_file(audio: Audio, kind: FileKind, sample_format: int, version: Version, closely: bool) -> bytes:
    if kind is FileKind.STREAM:
        stream = ds_audio.encode_stream(audio, encoding=sample_format, closely=closely)
        stream.version = version
        return strm.write(stream)

    mono = Audio([ds_audio.mixed_down(audio)], audio.sample_rate, audio.loop)
    wave = ds_audio.encode_wave(mono, encoding=sample_format, closely=closely)
    return swav.write(swav.Swav(wave, version))


def _jaudio_file(audio: Audio, code: int, closely: bool) -> bytes:
    stream_format = _AST_FORMATS.get(code)
    if stream_format is None:
        raise UnsupportedError("JAudio2 streams are written in PCM16 or AFC ADPCM4")

    return ast.write(afc.encode_stream(audio, stream_format, closely=closely))


_AST_FORMATS = {
    SampleFormat.PCM16.code: ast.FORMAT_PCM16,
    SampleFormat.AFC_ADPCM.code: ast.FORMAT_ADPCM4,
}


def _jaudio1_file(audio: Audio, sample_format: int, closely: bool) -> bytes:
    if sample_format != SampleFormat.AFC_ADPCM.code:
        raise UnsupportedError("JAudio1 streams are written in AFC ADPCM4 only.")

    # AFC streams are always stereo including recordings of a mono source.
    if audio.channel_count == 1:
        audio = Audio([audio.channels[0]] * 2, audio.sample_rate, audio.loop)

    return afc_stream.write(afc.encode_afc_stream(audio, closely=closely))


def _kind_of(extension: str) -> tuple[FileKind, Family]:
    found = EXTENSIONS.get(extension.lower())
    if found is None:
        known = ", ".join(EXTENSIONS)
        raise UnsupportedError(
            f"Audio can't be written with extension {extension!r}, only as {known}."
        )

    return found
