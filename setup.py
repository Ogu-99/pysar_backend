from pathlib import Path

from setuptools import Extension, setup
from setuptools.command.build_ext import build_ext

COMPILER_FLAGS = {
    "msvc": ["/std:c11", "/O2", "/fp:precise", "/W4"],
    "other": ["-std=c11", "-O3", "-ffp-contract=off", "-Wall", "-Wextra", "-Wpedantic"],
}
# Modules of vendored libraries, whose symbols stay inside them.
VENDORED = {"pysar_core.codec._opus", "pysar_core.codec._audio_files", "pysar_core.codec._aac"}


class BuildExtension(build_ext):
    def build_extensions(self) -> None:
        is_msvc = self.compiler.compiler_type == "msvc"
        for extension in self.extensions:
            extension.extra_compile_args = list(COMPILER_FLAGS["msvc" if is_msvc else "other"])
            if not is_msvc:
                extension.libraries = ["m"]
                if extension.name in VENDORED:
                    extension.extra_compile_args.append("-fvisibility=hidden")

        super().build_extensions()


def native(*paths: str) -> list[str]:
    return [f"native/{path}" for path in paths]


def extension(name: str, sources: list[str], depends: list[str]) -> Extension:
    return Extension(
        name, sources=native(*sources), depends=native(*depends), include_dirs=["native"], py_limited_api=True
    )


def opus_extension() -> Extension:
    vendor = Path("native/third_party/opus")
    sources = (vendor / "sources.txt").read_text().splitlines()
    return Extension(
        "pysar_core.codec._opus",
        sources=["native/modules/codec_opus.c", *[str(vendor / name) for name in sources]],
        depends=["native/codec/opus_config/config.h", *sorted(str(path) for path in vendor.rglob("*.h"))],
        include_dirs=[
            "native/codec/opus_config",
            *[str(vendor / name) for name in ("include", "src", "celt", "silk", "silk/float")],
        ],
        define_macros=[("HAVE_CONFIG_H", "1")],
        py_limited_api=True,
    )


def audio_files_extension() -> Extension:
    return Extension(
        "pysar_core.codec._audio_files",
        sources=native("modules/codec_audio_files.c", "codec/dr_libs.c", "third_party/stb_vorbis/stb_vorbis.c"),
        depends=native("third_party/dr_libs/dr_flac.h", "third_party/dr_libs/dr_mp3.h"),
        include_dirs=["native"],
        define_macros=[
            ("DR_FLAC_NO_STDIO", "1"),
            ("DR_MP3_NO_STDIO", "1"),
            ("STB_VORBIS_NO_STDIO", "1"),
            ("STB_VORBIS_NO_PUSHDATA_API", "1"),
        ],
        py_limited_api=True,
    )


def aac_extension() -> Extension:
    vendor = Path("native/third_party/faad2")
    return Extension(
        "pysar_core.codec._aac",
        sources=["native/modules/codec_aac.c", *sorted(str(path) for path in (vendor / "libfaad").glob("*.c"))],
        depends=sorted(str(path) for path in vendor.rglob("*.h")),
        include_dirs=[str(vendor / "include"), str(vendor / "libfaad")],
        define_macros=[
            ("PACKAGE_VERSION", '"2.11.4"'),
            ("HAVE_STDINT_H", "1"),
            ("HAVE_STRING_H", "1"),
            ("HAVE_MEMCPY", "1"),
            ("HAVE_LRINTF", "1"),
        ],
        py_limited_api=True,
    )


setup(
    ext_modules=[
        opus_extension(),
        audio_files_extension(),
        aac_extension(),
        extension(
            "pysar_core.codec._kernels",
            sources=[
                "codec/dsp_adpcm.c",
                "codec/dsp_adpcm_coefficients.c",
                "codec/ima_adpcm.c",
                "codec/pcm.c",
                "codec/psg.c",
                "codec/resample.c",
                "common/filter_math.c",
                "modules/codec_kernels.c",
            ],
            depends=[
                "codec/dsp_adpcm.h",
                "codec/ima_adpcm.h",
                "codec/pcm.h",
                "codec/psg.h",
                "codec/resample.h",
                "common/integers.h",
                "common/filter_math.h",
                "modules/buffer.h",
            ],
        ),
        extension(
            "pysar_core.formats._lz",
            sources=["compression/lz.c", "modules/formats_lz.c"],
            depends=["compression/lz.h", "modules/buffer.h"],
        ),
        extension(
            "pysar_core.codec._loudness",
            sources=["codec/loudness.c", "modules/codec_loudness.c"],
            depends=["codec/loudness.h", "modules/buffer.h"],
        ),
        extension(
            "pysar_core.codec._afc",
            sources=["codec/afc.c", "modules/codec_afc.c"],
            depends=["codec/afc.h", "common/integers.h", "modules/buffer.h"],
        ),
        extension(
            "pysar_core.formats._yaz0",
            sources=["compression/yaz0.c", "modules/formats_yaz0.c"],
            depends=["compression/yaz0.h", "modules/buffer.h"],
        ),
        extension(
            "pysar_core.formats._delta",
            sources=["compression/delta.c", "modules/formats_delta.c"],
            depends=["compression/delta.h", "modules/buffer.h"],
        ),
        extension(
            "pysar_core.sequence._clock",
            sources=["sequence/jai_clock.c", "modules/sequence_clock.c"],
            depends=["sequence/jai_clock.h"],
        ),
        extension(
            "pysar_core.sequence.jaiseq._core",
            sources=[
                "jaiseq/buffers.c",
                "jaiseq/core.c",
                "jaiseq/decode.c",
                "jaiseq/finder.c",
                "jaiseq/interp1.c",
                "jaiseq/interp2.c",
                "jaiseq/notes1.c",
                "jaiseq/notes2.c",
                "jaiseq/player1.c",
                "jaiseq/player2.c",
                "jaiseq/registers1.c",
                "jaiseq/registers2.c",
                "jaiseq/reports1.c",
                "jaiseq/settings1.c",
                "jaiseq/state.c",
                "jaiseq/state1.c",
                "jaiseq/tracks.c",
                "jaiseq/voices.c",
                "modules/sequence_jaiseq_core.c",
                "modules/sequence_jaiseq_core_events.c",
                "modules/sequence_jaiseq_core_settings.c",
                "modules/sequence_jaiseq_core_tracks.c",
                "sequence/jai_clock.c",
            ],
            depends=[
                "common/integers.h",
                "jaiseq/buffers.h",
                "jaiseq/core.h",
                "jaiseq/internal.h",
                "jaiseq/jaudio1.h",
                "jaiseq/jaudio2.h",
                "jaiseq/state.h",
                "modules/sequence_jaiseq_core.h",
                "sequence/jai_clock.h",
            ],
        ),
        extension(
            "pysar_core.rendering._engine",
            sources=[
                "common/filter_math.c",
                "jaudio/jaudio1_oscillator.c",
                "jaudio/jaudio1_tables.c",
                "jaudio/jaudio1_voice.c",
                "jaudio/jaudio2_tables.c",
                "jaudio/jaudio2_voice.c",
                "jaudio/jaudio_shared.c",
                "jaudio/jaudio2_oscillator.c",
                "modules/rendering_engine.c",
                "modules/rendering_engine_jaudio.c",
                "render/biquad.c",
                "render/envelope.c",
                "render/lfo.c",
                "render/low_pass.c",
                "render/ratios.c",
                "render/render.c",
                "render/render_jaudio1.c",
                "render/render_tracks.c",
                "render/voice_input.c",
            ],
            depends=[
                "common/integers.h",
                "common/filter_math.h",
                "jaudio/jaudio1_oscillator.h",
                "jaudio/jaudio1_tables.h",
                "jaudio/jaudio1_voice.h",
                "jaudio/jaudio2_tables.h",
                "jaudio/jaudio2_voice.h",
                "jaudio/jaudio_shared.h",
                "jaudio/oscillator_data.h",
                "jaudio/jaudio2_oscillator.h",
                "modules/rendering_engine.h",
                "render/biquad.h",
                "render/biquad_tables.h",
                "render/envelope.h",
                "render/lfo.h",
                "render/low_pass.h",
                "render/ratios.h",
                "render/render.h",
                "render/render_internal.h",
                "render/src_tables.h",
                "render/voice_input.h",
            ],
        ),
    ],
    cmdclass={"build_ext": BuildExtension},
    options={"bdist_wheel": {"py_limited_api": "cp311"}},
)
