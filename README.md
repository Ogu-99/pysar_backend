<h1 align="center">Pysar Core</h1>

<p align="center">
  The audio engine behind Pysar 2.
</p>

<p align="center">
  <strong>Beta 1 | pysar-core 0.1.0b1</strong> |
  <a href="#supported-consoles-and-formats">Supported formats</a> |
  <a href="#installation">Installation</a> |
  <a href="#getting-started">Getting started</a> |
  <a href="https://github.com/Developers-Collective/Pysar">Pysar desktop app</a>
</p>

Pysar Core is the Python library that powers Pysar 2. Read, edit, play and write Nintendo game audio from your
own scripts and tools. Python provides the archive and editing API, with native C extensions for audio codecs,
sequence playback and rendering.

**This is a beta release.** Expect bugs and API changes. Keep copies of your original files and check your edits
in the game. GameCube and Switch / Switch 2 support are **preview features** still under heavy development.

Looking for the editor? The [Pysar 2 repository](https://github.com/Developers-Collective/Pysar) has the desktop
downloads, screenshots and user guide.

## What it can do

- **Read and write archives:** Work with sounds, banks, wave archives, wave sound data, groups and players through typed Python handles.
- **Edit with undo:** Group changes into one edit, undo and redo them, or copy resources between compatible archives.
- **Play and render:** Preview streams, wave sounds and sequences. Render instrument notes or selected sequence tracks to audio.
- **Replace and convert audio:** Import common audio formats, set loop points and encode native wave and stream files.
- **Work with sequences and banks:** Import and export MIDI, edit sequences as MML, and exchange instrument banks through SF2 and DLS.
- **Inspect and repair:** Diagnose archive problems and apply supported repairs. Browse files inside supported game containers.
- **Use it from another language:** Run the JSON-RPC host over standard input and output.

Available operations depend on the format and the supplied resources. A sequence needs its bank and samples for
instrument playback. Cross-platform copying also depends on what the destination format can represent.

## Supported consoles and formats

"Supported" means the format is available in this beta. It does not mean every game or format variation has
been verified.

| Console / audio system    | Archive or game input                          | Status      |
|---------------------------|------------------------------------------------|-------------|
| Nintendo DS               | SDAT archives or NDS ROMs                      | Supported   |
| Wii / NintendoWare        | BRSAR archives                                 | Supported   |
| Nintendo 3DS              | BCSAR archives                                 | Supported   |
| Wii U                     | BFSAR archives                                 | Supported   |
| GameCube and Wii / JAudio | AAF, BAA and game audio folders                | **Preview** |
| Switch / NintendoWare     | BFSAR archives                                 | **Preview** |
| Switch / Switch 2         | Extracted game folders, BARS, BARS.ZS and BWAV | **Preview** |

These resource formats are handled inside DS and NintendoWare archives:

| Resource             | DS             | Wii             | 3DS   | Wii U / Switch |
|----------------------|----------------|-----------------|-------|----------------|
| Streams              | STRM           | BRSTM           | BCSTM | BFSTM          |
| Sequences            | SSEQ, SSAR     | BRSEQ           | BCSEQ | BFSEQ          |
| Instrument banks     | SBNK           | BRBNK           | BCBNK | BFBNK          |
| Wave archives        | SWAR           | BRWAR           | BCWAR | BFWAR          |
| Individual waves     | SWAV           | BRWAV           | BCWAV | BFWAV          |
| Wave sound data      | Not used       | BRWSD           | BCWSD | BFWSD          |
| Groups               | Stored in SDAT | Stored in BRSAR | BCGRP | BFGRP          |
| Stream prefetch data | Not used       | Not used        | BCSTP | BFSTP          |

JAudio support includes BMS sequences, IBNK banks, WSYS / AW samples and AFC / AST streams. Keep their companion
files together when opening a game audio folder. Creating new JAudio archives is not available yet.

Switch support covers recordings and supported event and mix data in existing game audio collections. It does not
provide the same archive creation and editing operations as NintendoWare.

### Audio and music formats

| Workflow                          | Formats                                                     |
|-----------------------------------|-------------------------------------------------------------|
| Import or replace audio           | WAV, FLAC, OGG Vorbis, MP3 and supported native audio files |
| Export audio                      | WAV and supported native wave / stream files                |
| Import or export sequences        | MIDI and MML                                                |
| Import or export instrument banks | SF2 and DLS                                                 |
| Encode DS audio                   | PCM8, PCM16 and IMA-ADPCM                                   |
| Encode NintendoWare audio         | PCM8, PCM16 and DSP-ADPCM                                   |
| Encode JAudio audio               | AFC-ADPCM, plus PCM16 for supported JAudio2 files           |

Encoding choices depend on the destination file. BWAV encoding supports PCM16 and DSP-ADPCM.
Nintendo AAC and Opus audio can also be decoded where supported by the file reader.

Container support includes SARC, BARS, DARC, GARC, RARC and NDS ROMs, with support for LZ, Yaz0 and Zstandard
compression. Opening a container and opening an editable sound archive are separate operations.

## Installation

Pysar Core requires **CPython 3.11 or later**. Building from source also needs a C11 compiler:

| System | Build tools |
|---|---|
| Windows | Visual Studio Build Tools with the C++ build tools and Windows SDK |
| macOS | Xcode Command Line Tools |
| Linux | GCC or Clang and the Python development headers |

Clone the repository and create a virtual environment:

```bash
git clone https://github.com/Ogu-99/pysar_backend.git
cd pysar_backend
python -m venv .venv
```

Activate it with `.venv\Scripts\Activate.ps1` in Windows PowerShell or `source .venv/bin/activate` on Linux and macOS.
Then install the package:

```bash
python -m pip install --upgrade pip
python -m pip install .
```

Audio output uses `sounddevice` and PortAudio. On Windows and macOS, pip normally supplies PortAudio with
`sounddevice`. Linux may need a system package such as `libportaudio2`.
See the [sounddevice installation guide](https://python-sounddevice.readthedocs.io/en/latest/installation.html).

The [wheel workflow](.github/workflows/wheels.yml) targets Windows, Linux and macOS on x64 and ARM64.

## Getting started

Import the library as `pysar_core`. The examples below use placeholder filenames in the current folder.

### Open, edit and export

```python
import pysar_core

archive = pysar_core.open_archive("sound.brsar")
for index, sound in enumerate(archive.sounds):
    print(index, sound.name)

sound = archive.sounds[0]
sound.export("preview.wav")

with archive.edit("Adjust sound volume"):
    sound.volume = 90

archive.save("edited.brsar")
```

Collections accept a list index or a stored name, such as `archive.sounds["SE_JUMP"]`.
`archive.undo()` and `archive.redo()` operate on the edit history in memory. Save again to write those changes
to disk. Keep external streams and sample files beside the archive in the layout expected by the game.

### Create a Wii archive

```python
import pysar_core
from pysar_core import Platform, SampleFormat, SoundArchive

archive = pysar_core.open(SoundArchive(Platform.WII))
player = archive.players.add("PLAYER_SE")
archive.sounds.add_wave(
    "SE_JUMP",
    "jump.wav",
    player=player,
    sample_format=SampleFormat.DSP_ADPCM,
)
archive.save("new.brsar")
```

This creates a wave sound and the files it needs. Integrating a new archive into a game still requires the
game's expected IDs, players and resource loading setup.

### Encode a stream

```python
from pysar_core import SampleFormat, encode

encode(
    "music.wav",
    to="music.brstm",
    sample_format=SampleFormat.DSP_ADPCM,
)
```

The output extension selects the file format. BFSTM and BFWAV default to Wii U; pass
`target=Target(Platform.SWITCH)` for Switch, importing `Target` and `Platform` from `pysar_core`.
Pass `loop=False` to remove looping or `loop=(start_sample, end_sample)` to set it. The end sample is exclusive.

### Choose the right opener

| Function | Use it for |
|---|---|
| `open(source)` | Detect an input and return an `Archive`, `File` or `Container` handle |
| `open_archive(source)` | Open an editable archive and reject other input kinds |
| `file_archive(source)` | Wrap a supported standalone native file for editing through the archive API |
| `open_container(source)` | Browse a supported container and open its members |
| `open_audio_collection(path)` | Open an Alto game audio collection, including recordings and their references |

Keep the complete extracted audio folder for JAudio and Alto inputs so references can resolve.
For files shared by Switch and Switch 2, `open_audio_collection` also accepts an explicit `platform`.

## JSON-RPC host

Installing the package adds the `pysar-core-host` command. It accepts one JSON-RPC 2.0 request per line on
standard input and writes responses and notifications to standard output. Parameters are named JSON objects.
It does not start an HTTP server.

```bash
pysar-core-host
```

For example, send this line to list the open archives:

```json
{"jsonrpc":"2.0","id":1,"method":"workspace.archives","params":{}}
```

A new host responds with:

```json
{"jsonrpc":"2.0","id":1,"result":[]}
```

The host exposes workspace, archive, item, bank, playback and conversion operations.
The [method registry](src/pysar_core/host/__init__.py) lists the available calls.

## Reporting a problem

For a problem encountered in the **Pysar desktop app**, choose **Help > Report a problem** and save the report
ZIP. Send it in a Discord DM to **@ogu_99** or **@nin0_** with the steps that caused the problem.
The app does not send the report automatically.

For a problem in your own script or integration, contact us through the same DMs and include:

- A small example that reproduces the problem.
- The error and full traceback.
- Your operating system, Python version and `pysar_core.__version__`.
- The file format and console, what you expected and what happened.

Check attached screenshots and logs for personal information before sending them.

## Credits

Pysar Core (c) 2026 made by
[Ogu99](https://github.com/Ogu-99).

## License

Pysar Core is licensed under the [GNU General Public License v3.0](LICENSE), GPL-3.0-only.
Bundled third-party code retains its own license terms:

- [Opus](native/third_party/opus/COPYING): BSD 3-Clause.
- [FAAD2](native/third_party/faad2/COPYING): GPL-2.0-or-later.
- [dr_libs](native/third_party/dr_libs/dr_flac.h): Unlicense or MIT-0.
- [stb_vorbis](native/third_party/stb_vorbis/stb_vorbis.c): MIT or Unlicense.

This is an independent project and is not affiliated with or endorsed by Nintendo.
