"""Record the welcome-zone explainer video from its canvas storyboard.

The storyboard (storyboard.html and storyboard.js, next to this file) draws every frame of a
1280x720 animation as a function of time. This script serves web/ from a separate local
process, opens the storyboard in headless Chrome, records the canvas in real time with
MediaRecorder and writes:

    web/onboarding/media/welcome.webm         VP9 (VP8 if VP9 is missing), always
    web/onboarding/media/welcome.mp4          H.264, when this Chrome can record it
    web/onboarding/media/welcome-poster.jpg   the opening title card, 1280x720

Chrome records WebM live, without a duration or a seek index, and MP4 as fragments behind a
header that claims the first fragment's length. Both are rewritten here (standard library
only, no ffmpeg): the WebM gets its duration and cues, the MP4 becomes a plain MP4 with the
index first. Only local files are loaded: no third-party requests.

    python web/onboarding/media-src/record_video.py
    python web/onboarding/media-src/record_video.py --stills <folder>   (PNG stills, no video)

Needs Python 3.12, Playwright for Python, Google Chrome and Pillow.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

from PIL import Image
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

HERE = Path(__file__).resolve().parent
WEB = HERE.parents[1]
MEDIA = WEB / "onboarding" / "media"
PAGE = "onboarding/media-src/storyboard.html"

# Mostly still frames: a low target keeps both files together under 4 MB; text stays sharp.
BITRATE = 650_000
KEYFRAME_MS = 4000
WEBM_TYPES = ("video/webm;codecs=vp9", "video/webm;codecs=vp8")
# 1280x720 needs H.264 level 3.1; Chrome encodes Constrained Baseline.
MP4_TYPES = (
    "video/mp4;codecs=avc1.42E01F",
    "video/mp4;codecs=avc1.4D401F",
    "video/mp4;codecs=avc1.42E01E",
    "video/mp4;codecs=avc1.640028",
    "video/mp4;codecs=avc1",
)
STILL_TIMES = (0.0, 3.0, 9.5, 18.5, 28.0, 32.5, 36.9)
CHUNK = 512 * 1024


# ---------------------------------------------------------------------------- serving
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def serve(folder: Path) -> Iterator[str]:
    """Serve a folder from a separate http.server process on 127.0.0.1."""
    port = _free_port()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "http.server",
            str(port),
            "--bind",
            "127.0.0.1",
            "--directory",
            str(folder),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                if time.monotonic() > deadline or proc.poll() is not None:
                    raise RuntimeError("the local web server did not start") from None
                time.sleep(0.2)
        yield f"http://127.0.0.1:{port}/"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


# ------------------------------------------------------------------------- the page
def open_storyboard(page: Page, base: str, attempts: int = 4) -> None:
    """Load the storyboard and wait for its fonts and images.

    The standard-library server on Windows now and then resets a connection, so a failed
    load is retried with a fresh page load.
    """
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.on(
        "requestfailed",
        lambda req: print(
            f"  request failed: {req.url} ({req.failure})", file=sys.stderr
        ),
    )
    for attempt in range(1, attempts + 1):
        errors.clear()
        try:
            page.goto(base + PAGE)
            page.evaluate("() => window.storyboard.ready")
            if errors:
                raise RuntimeError("storyboard error: " + "; ".join(errors))
            return
        except (PlaywrightError, RuntimeError) as exc:
            if attempt == attempts:
                raise
            print(f"  loading the storyboard failed ({exc}); retrying", file=sys.stderr)
            time.sleep(1)


def save_still(page: Page, t: float, path: Path, quality: int | None = None) -> None:
    data_url = page.evaluate("(t) => window.storyboard.still(t)", t)
    png = base64.b64decode(data_url.split(",", 1)[1])
    image = Image.open(io.BytesIO(png)).convert("RGB")
    if quality is None:
        image.save(path, "PNG", optimize=True)
    else:
        image.save(path, "JPEG", quality=quality, optimize=True, progressive=True)


def first_supported(page: Page, types: tuple[str, ...]) -> str | None:
    return page.evaluate(
        "(types) => types.find((t) => MediaRecorder.isTypeSupported(t)) || null",
        list(types),
    )


def record(page: Page, mime_type: str) -> bytes:
    info = page.evaluate(
        "(o) => window.storyboard.record(o)",
        {
            "mimeType": mime_type,
            "videoBitsPerSecond": BITRATE,
            "keyframeMs": KEYFRAME_MS,
            "holdSeconds": 0.5,
        },
    )
    size = int(info["size"])
    parts = []
    for offset in range(0, size, CHUNK):
        parts.append(
            base64.b64decode(
                page.evaluate(
                    "([o, n]) => window.storyboard.readChunk(o, n)", [offset, CHUNK]
                )
            )
        )
    data = b"".join(parts)
    if len(data) != size:
        raise RuntimeError(f"collected {len(data)} of {size} bytes")
    print(
        f"  recorded {mime_type}: {size:,} bytes in {info['seconds']:.1f} s ({info['mimeType']})"
    )
    return data


# --------------------------------------------------------------------- WebM (Matroska)
EBML = 0x1A45DFA3
SEGMENT = 0x18538067
SEEK_HEAD = 0x114D9B74
SEEK = 0x4DBB
SEEK_ID = 0x53AB
SEEK_POSITION = 0x53AC
INFO = 0x1549A966
TIMECODE_SCALE = 0x2AD7B1
DURATION = 0x4489
TRACKS = 0x1654AE6B
TRACK_ENTRY = 0xAE
TRACK_NUMBER = 0xD7
TRACK_TYPE = 0x83
CLUSTER = 0x1F43B675
CLUSTER_TIMECODE = 0xE7
SIMPLE_BLOCK = 0xA3
BLOCK_GROUP = 0xA0
BLOCK = 0xA1
REFERENCE_BLOCK = 0xFB
CUES = 0x1C53BB6B
CUE_POINT = 0xBB
CUE_TIME = 0xB3
CUE_TRACK_POSITIONS = 0xB7
CUE_TRACK = 0xF7
CUE_CLUSTER_POSITION = 0xF1
VOID = 0xEC
CLUSTER_CHILDREN = {
    CLUSTER_TIMECODE,
    SIMPLE_BLOCK,
    BLOCK_GROUP,
    0xA7,
    0xAB,
    0x5854,
    VOID,
}


def _vint(buf: bytes, pos: int, max_len: int) -> tuple[int, int, int]:
    """(value without the length marker, length, raw value) of the variable-size integer at pos."""
    first = buf[pos]
    length = 1
    mask = 0x80
    while length <= max_len and not first & mask:
        mask >>= 1
        length += 1
    if length > max_len:
        raise ValueError(f"bad variable-size integer at byte {pos}")
    raw = int.from_bytes(buf[pos : pos + length], "big")
    return raw & ((1 << (7 * length)) - 1), length, raw


def _read_id(buf: bytes, pos: int) -> tuple[int, int]:
    _, length, raw = _vint(buf, pos, 4)
    return raw, pos + length


def _read_size(buf: bytes, pos: int) -> tuple[int | None, int]:
    value, length, _ = _vint(buf, pos, 8)
    if value == (1 << (7 * length)) - 1:
        return None, pos + length  # unknown size: a live recording
    return value, pos + length


def _children(buf: bytes, start: int, end: int) -> Iterator[tuple[int, int, int, int]]:
    """(id, element start, data start, data end) of each element in [start, end)."""
    pos = start
    while pos < end:
        eid, p = _read_id(buf, pos)
        size, data = _read_size(buf, p)
        if size is None:
            raise ValueError(f"unexpected unknown size at byte {pos}")
        yield eid, pos, data, data + size
        pos = data + size


def _segment_children(
    buf: bytes, start: int, end: int
) -> Iterator[tuple[int, int, int, int]]:
    """Like _children, but a Cluster of unknown size ends where a non-cluster element starts."""
    pos = start
    while pos < end:
        eid, p = _read_id(buf, pos)
        size, data = _read_size(buf, p)
        if size is None:
            if eid != CLUSTER:
                raise ValueError(f"element {eid:#x} of unknown size at byte {pos}")
            q = data
            while q < end:
                cid, cp = _read_id(buf, q)
                if cid not in CLUSTER_CHILDREN:
                    break
                csize, cdata = _read_size(buf, cp)
                if csize is None:
                    raise ValueError(f"unknown size inside a cluster at byte {q}")
                q = cdata + csize
            stop = q
        else:
            stop = data + size
        stop = min(stop, end)
        yield eid, pos, data, stop
        pos = stop


def _uint(buf: bytes, start: int, end: int) -> int:
    return int.from_bytes(buf[start:end], "big")


def _block_header(buf: bytes, data: int) -> tuple[int, int, int]:
    """(track, timecode relative to the cluster, flags) of a (Simple)Block."""
    track, length, _ = _vint(buf, data, 8)
    p = data + length
    rel = int.from_bytes(buf[p : p + 2], "big", signed=True)
    return track, rel, buf[p + 2]


def _id_bytes(eid: int) -> bytes:
    return eid.to_bytes((eid.bit_length() + 7) // 8, "big")


def _size_bytes(n: int, length: int | None = None) -> bytes:
    if length is None:
        length = 1
        while n >= (1 << (7 * length)) - 1:
            length += 1
    return ((1 << (7 * length)) | n).to_bytes(length, "big")


def _el(eid: int, payload: bytes, size_len: int | None = None) -> bytes:
    return _id_bytes(eid) + _size_bytes(len(payload), size_len) + payload


def _uint_el(eid: int, value: int, length: int | None = None) -> bytes:
    length = length or max(1, (value.bit_length() + 7) // 8)
    return _el(eid, value.to_bytes(length, "big"))


def fix_webm(data: bytes) -> tuple[bytes, float, int]:
    """Rewrite a live WebM with a known size, a Duration and Cues (one per keyframe cluster).

    Returns the new file, its duration in seconds and the number of cue points.
    """
    eid, p = _read_id(data, 0)
    if eid != EBML:
        raise ValueError("not an EBML file")
    size, d = _read_size(data, p)
    assert size is not None
    header = data[: d + size]
    eid, p = _read_id(data, d + size)
    if eid != SEGMENT:
        raise ValueError("no Segment after the EBML header")
    seg_size, seg_data = _read_size(data, p)
    seg_end = len(data) if seg_size is None else min(len(data), seg_data + seg_size)

    info = tracks = None
    clusters: list[tuple[int, int]] = []
    others: list[bytes] = []
    for eid, start, dstart, dend in _segment_children(data, seg_data, seg_end):
        if eid == INFO:
            info = (dstart, dend)
        elif eid == TRACKS:
            tracks = data[start:dend]
            tracks_data = (dstart, dend)
        elif eid == CLUSTER:
            clusters.append((dstart, dend))
        elif eid not in (SEEK_HEAD, CUES, VOID):
            others.append(data[start:dend])
    if info is None or tracks is None or not clusters:
        raise ValueError("WebM without Info, Tracks or Clusters")

    scale = 1_000_000
    info_payload = b""
    for cid, cstart, cdata, cend in _children(data, *info):
        if cid == TIMECODE_SCALE:
            scale = _uint(data, cdata, cend)
        if cid not in (DURATION, VOID):
            info_payload += data[cstart:cend]

    video_track = None
    for cid, _, cdata, cend in _children(data, *tracks_data):
        if cid != TRACK_ENTRY:
            continue
        number = kind = None
        for gid, _, gdata, gend in _children(data, cdata, cend):
            if gid == TRACK_NUMBER:
                number = _uint(data, gdata, gend)
            elif gid == TRACK_TYPE:
                kind = _uint(data, gdata, gend)
        if kind == 1 and video_track is None:
            video_track = number
    if video_track is None:
        raise ValueError("no video track")

    payloads: list[bytes] = []
    cue_points: list[tuple[int, int]] = []  # (time, index of the cluster)
    stamps: list[int] = []
    for dstart, dend in clusters:
        timecode = None
        first_video: tuple[int, bool] | None = None
        payload = bytearray()
        for cid, cstart, cdata, cend in _children(data, dstart, dend):
            if cid == VOID:
                continue
            payload += data[cstart:cend]
            if cid == CLUSTER_TIMECODE:
                timecode = _uint(data, cdata, cend)
            elif cid in (SIMPLE_BLOCK, BLOCK_GROUP):
                if timecode is None:
                    raise ValueError("a block before its cluster's timecode")
                if cid == SIMPLE_BLOCK:
                    track, rel, flags = _block_header(data, cdata)
                    key = bool(flags & 0x80)
                else:
                    track, rel, key = -1, 0, True
                    for gid, _, gdata, _gend in _children(data, cdata, cend):
                        if gid == BLOCK:
                            track, rel, _ = _block_header(data, gdata)
                        elif gid == REFERENCE_BLOCK:
                            key = False
                if track == video_track:
                    stamps.append(timecode + rel)
                    if first_video is None:
                        first_video = (timecode + rel, key)
        payloads.append(bytes(payload))
        if first_video and first_video[1]:
            cue_points.append((first_video[0], len(payloads) - 1))
    if not stamps:
        raise ValueError("no video frames")

    stamps.sort()
    deltas = sorted(b - a for a, b in pairwise(stamps) if b > a)
    frame = deltas[len(deltas) // 2] if deltas else round(1e9 / 30 / scale)
    duration = stamps[-1] + frame  # in TimecodeScale units
    info_el = _el(
        INFO, info_payload + _el(DURATION, struct.pack(">d", float(duration)))
    )

    def seek_head(info_pos: int, tracks_pos: int, cues_pos: int) -> bytes:
        seeks = b"".join(
            _el(SEEK, _el(SEEK_ID, _id_bytes(eid)) + _uint_el(SEEK_POSITION, pos, 8))
            for eid, pos in ((INFO, info_pos), (TRACKS, tracks_pos), (CUES, cues_pos))
        )
        return _el(SEEK_HEAD, seeks)

    def cues(positions: list[int]) -> bytes:
        points = b"".join(
            _el(
                CUE_POINT,
                _uint_el(CUE_TIME, when, 8)
                + _el(
                    CUE_TRACK_POSITIONS,
                    _uint_el(CUE_TRACK, video_track, 1)
                    + _uint_el(CUE_CLUSTER_POSITION, pos, 8),
                ),
            )
            for (when, _), pos in zip(cue_points, positions)
        )
        return _el(CUES, points)

    cluster_els = [_el(CLUSTER, payload) for payload in payloads]
    rest = b"".join(others)
    info_pos = len(seek_head(0, 0, 0))
    tracks_pos = info_pos + len(info_el)
    cues_pos = tracks_pos + len(tracks) + len(rest)
    offset = cues_pos + len(cues([0] * len(cue_points)))
    starts = []
    for el in cluster_els:
        starts.append(offset)
        offset += len(el)
    body = (
        seek_head(info_pos, tracks_pos, cues_pos)
        + info_el
        + tracks
        + rest
        + cues([starts[i] for _, i in cue_points])
        + b"".join(cluster_els)
    )
    out = header + _id_bytes(SEGMENT) + _size_bytes(len(body), 8) + body
    return out, duration * scale / 1e9, len(cue_points)


# --------------------------------------------------------------------------------- MP4
MP4_CONTAINERS = {
    "moov",
    "trak",
    "mdia",
    "minf",
    "stbl",
    "moof",
    "traf",
    "edts",
    "dinf",
}


def _boxes(data: bytes, start: int, end: int) -> Iterator[tuple[str, int, int]]:
    """(type, box start, box end) of each box in [start, end)."""
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8].decode("latin-1")
        header = 8
        if size == 1:
            size = int.from_bytes(data[pos + 8 : pos + 16], "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header:
            raise ValueError(f"bad box size at byte {pos}")
        yield kind, pos, pos + size
        pos += size


def _box(kind: str, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind.encode("latin-1") + payload


def _full_box(kind: str, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return _box(kind, bytes([version]) + flags.to_bytes(3, "big") + payload)


def _set_duration(
    data: bytes, start: int, end: int, at_v0: int, at_v1: int, value: int
) -> bytes:
    """A copy of an mvhd, tkhd or mdhd box with its duration field set."""
    box = bytearray(data[start:end])
    if box[8] == 1:
        box[at_v1 : at_v1 + 8] = value.to_bytes(8, "big")
    else:
        box[at_v0 : at_v0 + 4] = min(value, 0xFFFFFFFF).to_bytes(4, "big")
    return bytes(box)


def defragment_mp4(data: bytes) -> tuple[bytes, float, int]:
    """Rewrite Chrome's fragmented MP4 (one video track) as a plain MP4 with the index first.

    Chrome writes the moov before the fragments, with a duration of zero or of the first
    fragment only. The result has full sample tables, correct durations and the moov ahead
    of the media data, which every browser plays and seeks without reading the whole file.
    Returns the new file, its duration in seconds and the number of key frames.
    """
    top = list(_boxes(data, 0, len(data)))
    moov = next(((s, e) for k, s, e in top if k == "moov"), None)
    if moov is None:
        raise ValueError("no moov box")
    traks = [(s, e) for k, s, e in _boxes(data, moov[0] + 8, moov[1]) if k == "trak"]
    if len(traks) != 1:
        raise ValueError(f"expected one track, found {len(traks)}")

    sizes: list[int] = []
    durations: list[int] = []
    sync: list[int] = []  # 1-based sample numbers of key frames
    media = bytearray()
    end_time = 0
    for kind, moof_start, moof_end in top:
        if kind != "moof":
            continue
        for tk, traf_start, traf_end in _boxes(data, moof_start + 8, moof_end):
            if tk != "traf":
                continue
            default_duration = default_size = default_flags = 0
            base = moof_start  # default-base-is-moof
            decode_time = None
            for bk, bs, be in _boxes(data, traf_start + 8, traf_end):
                flags = int.from_bytes(data[bs + 9 : bs + 12], "big")
                if bk == "tfhd":
                    p = bs + 16
                    if flags & 0x1:
                        base = int.from_bytes(data[p : p + 8], "big")
                        p += 8
                    if flags & 0x2:
                        p += 4
                    if flags & 0x8:
                        default_duration = int.from_bytes(data[p : p + 4], "big")
                        p += 4
                    if flags & 0x10:
                        default_size = int.from_bytes(data[p : p + 4], "big")
                        p += 4
                    if flags & 0x20:
                        default_flags = int.from_bytes(data[p : p + 4], "big")
                elif bk == "tfdt":
                    width = 8 if data[bs + 8] == 1 else 4
                    decode_time = int.from_bytes(data[bs + 12 : bs + 12 + width], "big")
                elif bk == "trun":
                    if flags & 0x800:
                        raise ValueError("composition offsets are not supported")
                    count = int.from_bytes(data[bs + 12 : bs + 16], "big")
                    p = bs + 16
                    offset = 0
                    if flags & 0x1:
                        offset = int.from_bytes(data[p : p + 4], "big", signed=True)
                        p += 4
                    first_flags = None
                    if flags & 0x4:
                        first_flags = int.from_bytes(data[p : p + 4], "big")
                        p += 4
                    cursor = base + offset
                    t = decode_time if decode_time is not None else end_time
                    for n in range(count):
                        duration, size, sample_flags = (
                            default_duration,
                            default_size,
                            default_flags,
                        )
                        if flags & 0x100:
                            duration = int.from_bytes(data[p : p + 4], "big")
                            p += 4
                        if flags & 0x200:
                            size = int.from_bytes(data[p : p + 4], "big")
                            p += 4
                        if flags & 0x400:
                            sample_flags = int.from_bytes(data[p : p + 4], "big")
                            p += 4
                        if n == 0 and first_flags is not None:
                            sample_flags = first_flags
                        media += data[cursor : cursor + size]
                        cursor += size
                        sizes.append(size)
                        durations.append(duration)
                        if (
                            not sample_flags & 0x00010000
                        ):  # sample_is_non_sync_sample unset
                            sync.append(len(sizes))
                        t += duration
                    end_time = t
    if not sizes:
        raise ValueError("no samples in the fragments")

    def timescale(start: int) -> int:  # of an mvhd or mdhd box
        at = start + (28 if data[start + 8] == 1 else 20)
        return int.from_bytes(data[at : at + 4], "big")

    mvhd = next(s for k, s, _ in _boxes(data, moov[0] + 8, moov[1]) if k == "mvhd")
    mdia = next(
        (s, e) for k, s, e in _boxes(data, traks[0][0] + 8, traks[0][1]) if k == "mdia"
    )
    mdhd = next(s for k, s, _ in _boxes(data, mdia[0] + 8, mdia[1]) if k == "mdhd")
    media_scale = timescale(mdhd)
    media_duration = end_time
    movie_duration = round(media_duration * timescale(mvhd) / media_scale)

    stts_runs: list[list[int]] = []
    for duration in durations:
        if stts_runs and stts_runs[-1][1] == duration:
            stts_runs[-1][0] += 1
        else:
            stts_runs.append([1, duration])

    def stbl(stsd: bytes, chunk_offset: int) -> bytes:
        return _box(
            "stbl",
            stsd
            + _full_box(
                "stts",
                struct.pack(">I", len(stts_runs))
                + b"".join(struct.pack(">II", *r) for r in stts_runs),
            )
            + _full_box(
                "stss",
                struct.pack(">I", len(sync))
                + b"".join(struct.pack(">I", n) for n in sync),
            )
            + _full_box("stsc", struct.pack(">IIII", 1, 1, len(sizes), 1))
            + _full_box(
                "stsz",
                struct.pack(">II", 0, len(sizes))
                + b"".join(struct.pack(">I", n) for n in sizes),
            )
            + _full_box("stco", struct.pack(">II", 1, chunk_offset)),
        )

    def rebuild(start: int, end: int, chunk_offset: int) -> bytes:
        out = b""
        for k, s, e in _boxes(data, start, end):
            if k == "mvex":
                continue
            if k == "mvhd":
                out += _set_duration(data, s, e, 24, 32, movie_duration)
            elif k == "tkhd":
                out += _set_duration(data, s, e, 28, 36, movie_duration)
            elif k == "mdhd":
                out += _set_duration(data, s, e, 24, 32, media_duration)
            elif k == "stbl":
                stsd = next(
                    data[s2:e2] for k2, s2, e2 in _boxes(data, s + 8, e) if k2 == "stsd"
                )
                out += stbl(stsd, chunk_offset)
            elif k in MP4_CONTAINERS:
                out += _box(k, rebuild(s + 8, e, chunk_offset))
            else:
                out += data[s:e]
        return out

    ftyp = _box("ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2avc1mp41")
    moov_len = len(
        _box("moov", rebuild(moov[0] + 8, moov[1], 0))
    )  # the offset does not change the length
    chunk_offset = len(ftyp) + moov_len + 8
    new_moov = _box("moov", rebuild(moov[0] + 8, moov[1], chunk_offset))
    out = ftyp + new_moov + struct.pack(">I", 8 + len(media)) + b"mdat" + bytes(media)
    return out, media_duration / media_scale, len(sync)


def mp4_summary(data: bytes) -> str:
    """Top-level boxes and the H.264 profile and level, for the log."""
    runs: list[list] = []  # [kind, count] for each run of equal top-level boxes
    pos = 0
    while pos + 8 <= len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        kind = data[pos + 4 : pos + 8].decode("latin-1")
        if size == 1:
            size = int.from_bytes(data[pos + 8 : pos + 16], "big")
        elif size == 0:
            size = len(data) - pos
        if size < 8:
            break
        if runs and runs[-1][0] == kind:
            runs[-1][1] += 1
        else:
            runs.append([kind, 1])
        pos += size
    boxes = [kind if count == 1 else f"{kind} x{count}" for kind, count in runs]
    codec = "?"
    at = data.find(b"avcC")
    if at > 0:
        profile, level = data[at + 5], data[at + 7]
        codec = f"avc1 profile {profile} level {level / 10:g}"
    return f"boxes: {' '.join(boxes)}; {codec}"


# --------------------------------------------------------------------------------- main
def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--stills",
        type=Path,
        help="write PNG stills to this folder instead of recording",
    )
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    args = parser.parse_args()

    MEDIA.mkdir(parents=True, exist_ok=True)
    with serve(WEB) as base, sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=not args.headed)
        page = browser.new_page(
            viewport={"width": 1320, "height": 900}, device_scale_factor=1
        )
        open_storyboard(page, base)

        if args.stills:
            args.stills.mkdir(parents=True, exist_ok=True)
            for t in STILL_TIMES:
                path = args.stills / f"still-{t:05.1f}s.png"
                save_still(page, t, path)
                print(f"  {path}")
            browser.close()
            return 0

        poster = MEDIA / "welcome-poster.jpg"
        save_still(page, 0.0, poster, quality=86)
        print(f"poster: {poster} ({poster.stat().st_size:,} bytes)")

        webm_type = first_supported(page, WEBM_TYPES)
        if webm_type is None:
            raise SystemExit("this Chrome cannot record WebM")
        raw = record(page, webm_type)
        fixed, seconds, cue_count = fix_webm(raw)
        webm = MEDIA / "welcome.webm"
        webm.write_bytes(fixed)
        print(
            f"webm: {webm} ({len(fixed):,} bytes, {seconds:.2f} s, {cue_count} cue points)"
        )

        mp4_type = first_supported(page, MP4_TYPES)
        mp4 = MEDIA / "welcome.mp4"
        if mp4_type is None:
            print("mp4: this Chrome cannot record H.264 in MP4; skipped")
        else:
            data, seconds, key_count = defragment_mp4(record(page, mp4_type))
            mp4.write_bytes(data)
            print(
                f"mp4: {mp4} ({len(data):,} bytes, {seconds:.2f} s, {key_count} key frames; {mp4_summary(data)})"
            )
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
