"""Read and write the markers music tools keep with audio: WAV cue points and Audacity label files.

A WAV file marks a place with a cue point in its b'cue ' chunk. Its b'LIST' b'adtl' chunk can name it with b'labl' and
make it a region with b'ltxt', whose sample length says where the region ends. Reaper and Sound Forge write regions so.
An Audacity label file has a line per label: start and end in seconds and the label, separated by tabs. A point label
starts where it ends.

read_markers() reads either kind of file. ranges_of() turns markers into stream regions: marked regions where there
are any, else the parts between the points. wav_marker_chunks() and label_text() write regions back out.
"""

import struct
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import BinaryIO

from pysar_core.binary import BinaryWriter, Buffer
from pysar_core.errors import FormatError
from pysar_core.filesystem import StrPath
from pysar_core.formats import riff
from pysar_core.formats.wav import wav_chunks
from pysar_core.platform import ByteOrder

LABEL_EXTENSION = ".txt"

_CUE_POINT = struct.Struct("<II4sIII")
_LTXT = struct.Struct("<II4sHHHH")
_REGION_PURPOSE = b"rgn "
_DATA_CHUNK = b"data"
_FMT_SAMPLE_RATE = struct.Struct("<HHI")
_SECONDS_DECIMALS = 6


@dataclass(frozen=True, slots=True)
class Marker:
    """A marked place or region in seconds. end is None for a point."""

    start: float
    end: float | None = None
    label: str = ""


def read_markers(source: StrPath) -> list[Marker]:
    """Read the markers of a WAV file or an Audacity label file, told apart by content.

    A WAV file without markers reads the label file of the same name next to it, if there is one.

    Raises:
        FormatError: If the file is neither, or a label line has no start time.
    """
    path = Path(source)
    data = path.read_bytes()
    if riff.form_type(data) != b"WAVE":
        return read_labels(_text(data, path))

    found = read_wav_markers(data)
    labels = path.with_suffix(LABEL_EXTENSION)
    if not found and labels.is_file():
        return read_labels(_text(labels.read_bytes(), labels))

    return found


def source_name(source: StrPath) -> str:
    return repr(Path(source).name)


def read_wav_markers(data: Buffer) -> list[Marker]:
    """Read a WAV file's cue points with their labels and region lengths, in the order of their places."""
    chunks = riff.by_id(wav_chunks(data))
    cues = chunks.get(b"cue ")
    fmt = chunks.get(b"fmt ")
    if cues is None or fmt is None or len(fmt) < _FMT_SAMPLE_RATE.size:
        return []

    rate = _FMT_SAMPLE_RATE.unpack_from(fmt)[2]
    if not rate:
        raise FormatError("the WAV file's sample rate is 0", code="bad-value", where="the b'fmt ' chunk")

    places = _cue_places(cues)
    labels, lengths = _adtl(data)
    found = []
    for name, place in sorted(places.items(), key=lambda item: item[1]):
        length = lengths.get(name)
        end = (place + length) / rate if length else None
        found.append(Marker(place / rate, end, labels.get(name, "")))

    return found


def read_labels(text: str) -> list[Marker]:
    """Read an Audacity label file. Lines of a label's frequency range, starting with a backslash, are skipped."""
    found = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("\\"):
            continue

        parts = line.split("\t", 2)
        try:
            start = float(parts[0])
            end = float(parts[1]) if len(parts) > 1 and parts[1].strip() else start
        except ValueError as err:
            raise FormatError(f"label line {number} doesn't start with times in seconds: {line!r}") from err

        label = parts[2] if len(parts) > 2 else ""
        found.append(Marker(start, end if end > start else None, label))

    return found


def ranges_of(markers: Sequence[Marker], sample_rate: int, sample_count: int) -> list[tuple[int, int]]:
    """Turn markers into (start, end) sample ranges of a stream, in order.

    Marked regions win over points. Points split the whole stream into the parts between them. Ranges are clipped to
    the stream and empty ones are left out.
    """
    return [(start, end) for start, end, _ in labeled_ranges_of(markers, sample_rate, sample_count)]


def labeled_ranges_of(markers: Sequence[Marker], sample_rate: int, sample_count: int) -> list[tuple[int, int, str]]:
    """Like ranges_of() with each range's label.

    A part between points has the label of the point it starts at. A part before the first point has none.
    """
    marked = [marker for marker in markers if marker.end is not None]
    if marked:
        spans = sorted(
            (_sample(each.start, sample_rate), _sample(each.end or 0, sample_rate), each.label) for each in marked
        )
    else:
        labels: dict[int, str] = {}
        for marker in markers:
            labels.setdefault(_sample(marker.start, sample_rate), marker.label)

        edges = sorted({0, sample_count} | {point for point in labels if 0 < point < sample_count})
        spans = [(start, end, labels.get(start, "")) for start, end in pairwise(edges)] if labels else []

    clipped = [(max(start, 0), min(end, sample_count), label) for start, end, label in spans]
    return [(start, end, label) for start, end, label in clipped if start < end]


def label_text(regions: Sequence[tuple[float, float]], labels: Sequence[str] | None = None) -> str:
    """Write an Audacity label file of regions given in seconds. Labels default to "Region 0", "Region 1" and on."""
    lines = []
    for index, (start, end) in enumerate(regions):
        label = labels[index] if labels is not None else f"Region {index}"
        lines.append(f"{start:.{_SECONDS_DECIMALS}f}\t{end:.{_SECONDS_DECIMALS}f}\t{label}\n")

    return "".join(lines)


def wav_marker_chunks(regions: Sequence[tuple[int, int]], labels: Sequence[str] | None = None) -> bytes:
    """Write regions in samples as a b'cue ' chunk and a b'LIST' b'adtl' chunk with names and lengths."""
    cues = BinaryWriter(ByteOrder.LITTLE)
    cues.u32(len(regions))
    for index, (start, _) in enumerate(regions):
        cues.write(_CUE_POINT.pack(index + 1, start, _DATA_CHUNK, 0, 0, start))

    writer = BinaryWriter(ByteOrder.LITTLE)
    riff.write_chunk(writer, b"cue ", cues.getvalue())
    with riff.write_list(writer, b"LIST", b"adtl"):
        for index, (start, end) in enumerate(regions):
            label = labels[index] if labels is not None else f"Region {index}"
            riff.write_chunk(writer, b"labl", struct.pack("<I", index + 1) + riff.zstr(label))
            riff.write_chunk(writer, b"ltxt", _LTXT.pack(index + 1, end - start, _REGION_PURPOSE, 0, 0, 0, 0))

    return writer.getvalue()


def append_wav_chunks(file: BinaryIO, chunks: bytes, *, start: int = 0) -> None:
    """Add chunks to the end of a WAV file written from start and count them in its RIFF size.

    The file must be seekable and end with the WAV file.
    """
    file.seek(0, 2)
    file.write(chunks)
    end = file.tell()
    file.seek(start + riff.CHUNK_ID_SIZE)
    file.write(struct.pack("<I", end - start - riff.CHUNK_HEADER_SIZE))
    file.seek(end)


def _cue_places(cues: memoryview) -> dict[int, int]:
    if len(cues) < 4:
        raise FormatError("the b'cue ' chunk is too short to count its points", code="truncated")

    count = struct.unpack_from("<I", cues)[0]
    if 4 + count * _CUE_POINT.size > len(cues):
        raise FormatError(f"the b'cue ' chunk counts {count} points but holds fewer", code="truncated")

    places = {}
    for index in range(count):
        name, _, _, _, _, offset = _CUE_POINT.unpack_from(cues, 4 + index * _CUE_POINT.size)
        places[name] = offset

    return places


def _adtl(data: Buffer) -> tuple[dict[int, str], dict[int, int]]:
    labels: dict[int, str] = {}
    lengths: dict[int, int] = {}
    for chunk_id, contents in wav_chunks(data):
        if chunk_id != b"LIST" or bytes(contents[: riff.FORM_TYPE_SIZE]) != b"adtl":
            continue

        for item_id, item in riff.list_items(contents)[1]:
            if item_id == b"labl" and len(item) >= 4:
                labels[struct.unpack_from("<I", item)[0]] = _label(item[4:])
            elif item_id == b"ltxt" and len(item) >= _LTXT.size:
                name, length, *_ = _LTXT.unpack_from(item)
                lengths[name] = length

    return labels, lengths


def _label(stored: memoryview) -> str:
    raw = bytes(stored).split(b"\0")[0]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def _text(data: bytes, path: Path) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as err:
        raise FormatError(f"{path.name!r} is neither a WAV file nor an Audacity label file") from err


def _sample(seconds: float, sample_rate: int) -> int:
    return round(seconds * sample_rate)
