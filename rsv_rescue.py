#!/usr/bin/env python3
"""rsv-rescue: rebuild playable MP4 files from unfinalized Sony XAVC recordings.

The damaged file is only ever opened read-only. Nothing is re-encoded: the media
bytes are copied as they are and a new index (moov) is written in front of them.

Copyright (c) 2026 rsv-rescue contributors. MIT License.
"""
import argparse
import math
import mmap
import os
import re
import shutil
import struct
import sys
from collections import Counter, namedtuple
from datetime import datetime, timedelta

__version__ = "0.1.0"

# Every rtmd (Sony real-time metadata) packet: 00 1c 01 00 | 4 varying bytes | f0 01 00 10
RTMD = re.compile(rb"\x00\x1c\x01\x00.{4}\xf0\x01\x00\x10", re.S)
RTMD_DATE = re.compile(rb"\xe3\x04\x00\x08.([\x00-\x99]{7})", re.S)
MP4_EPOCH = datetime(1904, 1, 1)
CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts"}
MAX_NAL = 64 << 20
MB = 1 << 20


class RescueError(Exception):
    """A problem we can explain to the user."""


# ---------------------------------------------------------------- MP4 boxes

def boxes(buf, start, end):
    """Yield (type, box start, payload start, box end)."""
    while start + 8 <= end:
        size, kind = struct.unpack(">I4s", buf[start:start + 8])
        head = 8
        if size == 1:
            size, head = struct.unpack(">Q", buf[start + 8:start + 16])[0], 16
        elif size == 0:
            size = end - start
        if size < head or start + size > end:
            return
        yield kind, start, start + head, start + size
        start += size


def child(buf, start, end, *path):
    for kind, _, body, stop in boxes(buf, start, end):
        if kind == path[0]:
            return (body, stop) if len(path) == 1 else child(buf, body, stop, *path[1:])
    return None


def box(kind, *parts):
    data = b"".join(parts)
    return struct.pack(">I4s", len(data) + 8, kind) + data


def full_table(kind, rows, fmt, version=0):
    return box(kind, struct.pack(">II", version << 24, len(rows)),
               b"".join(struct.pack(fmt, *row) for row in rows))


def runs(values):
    """Run-length encode: [a, a, b] -> [(2, a), (1, b)]."""
    out = []
    for v in values:
        if out and out[-1][1] == v:
            out[-1][0] += 1
        else:
            out.append([1, v])
    return [tuple(r) for r in out]


# ---------------------------------------------------------- decoder settings

def read_ue(bits, at):
    """Read an Exp-Golomb number from a string of bits: (value, next position)."""
    zeros = 0
    while at + zeros < len(bits) and bits[at + zeros] == "0":
        zeros += 1
    stop = at + 2 * zeros + 1
    if stop > len(bits):
        return None, stop
    return int(bits[at + zeros:stop], 2) - 1, stop


def to_bits(data):
    return "".join(f"{b:08b}" for b in data)


def available_settings(stsd, hevc):
    """Ids of the picture parameter sets (PPS) in the sample description, or None."""
    at = stsd.find(b"hvcC" if hevc else b"avcC") + 4
    if at < 4:
        return None
    ids = set()

    def sets(at, count, wanted):
        for _ in range(count):
            size = int.from_bytes(stsd[at:at + 2], "big")
            if wanted:
                skip = 4 if hevc else 3
                ids.add(read_ue(to_bits(stsd[at + skip:at + skip + 6]), 0)[0])
            at += 2 + size
        return at

    if hevc:
        arrays, at = stsd[at + 22], at + 23
        for _ in range(arrays):
            at = sets(at + 3, int.from_bytes(stsd[at + 1:at + 3], "big"), stsd[at] & 63 == 34)
    else:
        at = sets(at + 6, stsd[at + 5] & 31, False)
        sets(at + 1, stsd[at], True)
    return ids


def used_setting(buf, at, hevc):
    """Id of the PPS that the slice NAL unit at `at` needs."""
    if hevc:
        irap = 16 <= (buf[at + 4] >> 1 & 63) <= 23
        return read_ue(to_bits(buf[at + 6:at + 14]), 2 if irap else 1)[0]
    bits, pos = to_bits(buf[at + 5:at + 21]), 0
    for _ in range(3):  # first macroblock, slice type, PPS id
        value, pos = read_ue(bits, pos)
    return value


def missing_settings(used, available):
    """Return [first frame, last frame] ranges that cannot be decoded."""
    out = []
    for i, setting in enumerate(used if available is not None else ()):
        if setting not in available:
            if out and i - out[-1][1] <= 48:
                out[-1][1] = i
            else:
                out.append([i, i])
    return out


def describe_missing(used, available, seconds_per_frame):
    ranges = missing_settings(used, available)
    count = sum(s not in available for s in used) if ranges else 0
    if not count:
        return None
    where = ", ".join(f"{clock(a * seconds_per_frame)} to {clock((b + 1) * seconds_per_frame)}"
                      for a, b in ranges[:8]) + (", ..." if len(ranges) > 8 else "")
    return (f"{count:,} frames need decoder settings (PPS {sorted(set(used) - available)}) that the "
            f"reference does not have, and will not play: {where}")


# ---------------------------------------------------------- healthy reference

class Track:
    """What we need to know about one track of the reference file."""

    def __init__(self, buf, start, end):
        self.start, self.end = start, end
        mdia = child(buf, start, end, b"mdia")
        hdlr = child(buf, *mdia, b"hdlr")
        self.handler = bytes(buf[hdlr[0] + 8:hdlr[0] + 12])
        mdhd = child(buf, *mdia, b"mdhd")[0]
        self.timescale = struct.unpack(">I", buf[mdhd + (20 if buf[mdhd] else 12):][:4])[0]
        self.stbl = child(buf, *mdia, b"minf", b"stbl")
        stsd = child(buf, *self.stbl, b"stsd")
        self.stsd = bytes(buf[stsd[0] - 8:stsd[1]])
        self.codec = self.stsd[20:24]

        def rows(kind, fmt):
            found = child(buf, *self.stbl, kind)
            if not found:
                return None
            body = found[0]
            count = struct.unpack(">I", buf[body + 4:body + 8])[0]
            size = struct.calcsize(fmt)
            return list(struct.iter_unpack(fmt, buf[body + 8:body + 8 + count * size]))

        stts = rows(b"stts", ">II")
        if not stts or len({d for _, d in stts}) != 1:
            raise RescueError("the reference has a variable frame rate; use another clip")
        self.delta = stts[0][1]

        stsz = child(buf, *self.stbl, b"stsz")[0]
        self.fixed_size, count = struct.unpack(">II", buf[stsz + 4:stsz + 12])
        self.sizes = None if self.fixed_size else list(
            struct.unpack(">%dI" % count, buf[stsz + 12:stsz + 12 + 4 * count]))
        self.count = count

        self.offsets = [r[0] for r in rows(b"co64", ">Q") or rows(b"stco", ">I") or []]
        stsc = rows(b"stsc", ">III")
        self.per_chunk = []
        for i, (first, n, _) in enumerate(stsc):
            stop = stsc[i + 1][0] if i + 1 < len(stsc) else len(self.offsets) + 1
            self.per_chunk += [n] * (stop - first)

        found = child(buf, *self.stbl, b"ctts")
        self.ctts_version = buf[found[0]] if found else 0
        ctts = rows(b"ctts", ">II")
        self.ctts = [v for n, v in ctts for _ in range(n)] if ctts else None
        stss = rows(b"stss", ">I")
        self.sync = {r[0] - 1 for r in stss} if stss else None


class Reference:
    """A healthy clip recorded with the same camera and settings."""

    def __init__(self, path):
        self.path = path
        with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
            top = {k: (s, b, e) for k, s, b, e in boxes(m, 0, len(m))}
            if b"moov" not in top or b"ftyp" not in top:
                raise RescueError(f"{path} has no index, so it cannot be the reference")
            self.ftyp = bytes(m[top[b"ftyp"][0]:top[b"ftyp"][2]])
            self.moov = bytes(m[top[b"moov"][1]:top[b"moov"][2]])
            self.tracks = [Track(self.moov, b, e)
                           for k, _, b, e in boxes(self.moov, 0, len(self.moov)) if k == b"trak"]
            self._check_layout()
            self.rtmd_date = rtmd_date(m, self.rtmd.offsets[0], self.rtmd.fixed_size)
            self.aac = {t: AacModel(m, t) for t in self.audio if t.codec == b"mp4a"}
        mvhd = child(self.moov, 0, len(self.moov), b"mvhd")[0]
        v1 = self.moov[mvhd]
        self.created = struct.unpack(">Q" if v1 else ">I", self.moov[mvhd + 4:][:8 if v1 else 4])[0]
        self.timescale = struct.unpack(">I", self.moov[mvhd + (20 if v1 else 12):][:4])[0]

    def _check_layout(self):
        video = [t for t in self.tracks if t.handler == b"vide"]
        rtmd = [t for t in self.tracks if t.codec == b"rtmd"]
        if len(video) != 1 or len(rtmd) != 1:
            raise RescueError("the reference must have one video track and one rtmd track (Sony XAVC)")
        self.video, self.rtmd = video[0], rtmd[0]
        if self.video.codec not in (b"hvc1", b"hev1", b"avc1", b"avc3"):
            raise RescueError(f"unsupported video codec {self.video.codec!r}")
        self.hevc = self.video.codec in (b"hvc1", b"hev1")
        order = sorted(self.tracks, key=lambda t: t.offsets[0])
        if order[:2] != [self.rtmd, self.video] or any(t.handler != b"soun" for t in order[2:]):
            raise RescueError("unsupported chunk order; expected rtmd, video, audio")
        self.audio = order[2:]
        for t in self.audio:
            if t.codec != b"mp4a" and not t.fixed_size:
                raise RescueError(f"unsupported audio codec {t.codec!r}")
        self.gop = self.video.per_chunk[0]
        if any(n != self.gop for n in self.video.per_chunk[:-1]) or self.rtmd.per_chunk[0] != self.gop:
            raise RescueError("the reference does not use a constant number of frames per block")
        for t in self.audio:
            if t.fixed_size and any(n != t.per_chunk[0] for n in t.per_chunk[:-1]):
                raise RescueError("the reference does not use constant audio blocks")
        if not self.rtmd.fixed_size:
            raise RescueError("the reference has variable-size rtmd packets")
        self.settings = available_settings(self.video.stsd, self.hevc)
        g, v = self.gop, self.video
        if v.ctts and any(x != v.ctts[i % g] for i, x in enumerate(v.ctts[:v.count // g * g])):
            raise RescueError("the reference has an irregular frame order; use another clip")
        self.sync = None
        if v.sync is not None:
            self.sync = {i for i in v.sync if i < g}
            if any((i % g in self.sync) != (i in v.sync) for i in range(v.count)):
                raise RescueError("the reference has irregular keyframes; use another clip")


# ----------------------------------------------------------------- AAC frames

class AacModel:
    """Split raw AAC blocks (proxy files) into frames.

    MP4 stores AAC without sync words, so frame sizes were lost with the index.
    We know how many frames each block holds; dynamic programming picks the
    boundaries that look most like frames in the reference clip.
    """

    def __init__(self, buf, track):
        self.sizes = track.sizes
        self.mean = sum(self.sizes) / len(self.sizes)
        var = sum((s - self.mean) ** 2 for s in self.sizes) / len(self.sizes)
        self.dev = max(math.sqrt(var), self.mean * 0.05)
        self.first, self.third = Counter(), Counter()
        i = 0
        for offset, n in zip(track.offsets, track.per_chunk):
            for size in self.sizes[i:i + n]:
                head = buf[offset:offset + 3]
                self.first[head[0]] += 1
                self.third[head[2]] += 1
                offset += size
            i += n
        self.total = len(self.sizes)

    @staticmethod
    def _ends_frame(byte, before):
        # A frame ends with the 3-bit END marker (111) and zero padding.
        bits = before << 8 | byte
        for pad in range(8):
            if bits >> pad & 1:
                return bits >> pad & 7 == 7
        return False

    def split(self, data, count):
        """Return `count` frame sizes covering `data`, or None."""
        starts = [i for i in range(len(data) - 2) if data[i] in self.first
                  and (i == 0 or i > 1 and self._ends_frame(data[i - 1], data[i - 2]))]
        if not starts or starts[0] != 0:
            return None
        cost = [math.log((self.total + 256) / (self.third[data[i + 2]] + 1)) for i in starts]
        starts.append(len(data))
        cost.append(0.0)
        low, high = max(8, self.mean / 4), self.mean * 3
        best, back = {0: 0.0}, []
        for _ in range(count):
            step, came = {}, {}
            for a, score in best.items():
                for b in range(a + 1, len(starts)):
                    size = starts[b] - starts[a]
                    if size > high:
                        break
                    if size < low:
                        continue
                    s = score + cost[b] + ((size - self.mean) / self.dev) ** 2 / 2
                    if b not in step or s < step[b]:
                        step[b], came[b] = s, a
            best = step
            back.append(came)
        at = len(starts) - 1
        if at not in best:
            return None
        sizes = []
        for came in reversed(back):
            sizes.append(starts[at] - starts[came[at]])
            at = came[at]
        return sizes[::-1]


# --------------------------------------------------------------- damaged file

Scan = namedtuple("Scan", "start end rtmd_size frames groups partial audio reason lost_audio settings")


def rtmd_date(buf, at, size):
    """Camera clock (local time) stored in an rtmd packet, or None."""
    hit = RTMD_DATE.search(buf[at:at + size])
    try:
        return datetime.strptime(hit.group(1).hex(), "%Y%m%d%H%M%S") if hit else None
    except ValueError:
        return None


def find_start(buf):
    """Offset of the first rtmd packet and the distance between packets."""
    hits = []
    for hit in RTMD.finditer(buf, 0, min(len(buf), 64 * MB)):
        hits.append(hit.start())
        if len(hits) == 3:
            break
    if len(hits) < 3 or hits[1] - hits[0] != hits[2] - hits[1]:
        raise RescueError("no Sony rtmd packets found at the start; this is not a supported "
                          "recording, or its beginning was overwritten")
    return hits[0], hits[1] - hits[0]


def nal_kind(hevc, b0, b1):
    """Classify a NAL header: 'start', 'picture', 'other' or None if invalid."""
    if hevc:
        kind = b0 >> 1 & 63
        if b0 & 0x81 or b1 != 1 or 22 <= kind <= 31 or 41 <= kind <= 47:
            return None
        return "start" if kind == 35 else "picture" if kind < 32 else "other"
    kind = b0 & 31
    if b0 & 0x80 or not 1 <= kind <= 20:
        return None
    return "start" if kind == 9 else "picture" if kind <= 5 else "other"


def walk_video(buf, at, count, hevc):
    """Read up to `count` frames.

    Returns (frame starts, ends, settings): `ends` lists possible ends of the last
    frame as (offset, slices in it), because audio can look like a NAL unit.
    `settings` holds the PPS id that each frame needs.
    """
    starts, ends, settings, slices, limit = [], [], [], 0, len(buf)
    while at + 6 <= limit:
        size = int.from_bytes(buf[at:at + 4], "big")
        kind = nal_kind(hevc, buf[at + 4], buf[at + 5])
        if kind is None or not 2 <= size <= MAX_NAL or at + 4 + size > limit:
            break
        if kind == "start":
            if len(starts) == count:
                break
            starts.append(at)
            ends, slices = [], 0
        elif not starts:
            break
        elif kind == "picture" and len(settings) < len(starts):
            settings.append(used_setting(buf, at, hevc))
        at += 4 + size
        slices += kind == "picture"
        if slices:
            ends.append((at, slices))
    return starts, ends, settings


def scan(buf, ref, max_groups=None, progress=None):
    """Find every frame and audio block in the damaged file."""
    start, rtmd_size = find_start(buf)
    gop, at, limit = ref.gop, start, len(buf)
    groups, frames, used, audio = [], [], [], {t: [] for t in ref.audio}
    lost_audio, partial, slices_per_frame, reason = set(), 0, None, "end of file"
    pcm = all(t.fixed_size for t in ref.audio)
    pcm_bytes = sum(t.fixed_size * t.per_chunk[0] for t in ref.audio) if pcm else None

    while at < limit and (max_groups is None or len(groups) < max_groups):
        video = at + gop * rtmd_size
        if video > limit or not all(RTMD.match(buf, at + i * rtmd_size) for i in range(gop)):
            reason = "incomplete or missing metadata block"
            break
        starts, ends, settings = walk_video(buf, video, gop, ref.hevc)
        if slices_per_frame is None and len(starts) > 1:
            slices_per_frame = _slices(buf, starts[0], starts[1], ref.hevc)

        stop = after = None
        if len(starts) == gop:
            expected = [e for e, n in ends if n == slices_per_frame]
            if pcm:
                fits = [e for e, _ in ends if RTMD.match(buf, e + pcm_bytes)]
                stop = fits[0] if fits else next((e for e in expected if e + pcm_bytes <= limit), None)
                after = stop + pcm_bytes if stop else None
            elif expected:
                stop = expected[-1]
                hit = RTMD.search(buf, stop, min(limit, stop + 4 * MB))
                after = hit.start() if hit else None
        if after is None:
            # Keep complete frames: one is complete when the next has begun.
            partial = len(starts) - 1 if len(starts) < gop else gop if stop else gop - 1
            partial = max(partial, 0)
            reason = "last block is incomplete"
            if partial:
                bounds = starts + ([stop] if stop else [])
                groups.append((at, video))
                frames.append([b - a for a, b in zip(bounds, bounds[1:])][:partial])
                used += settings[:partial]
                at = bounds[partial]
            break

        bounds = starts + [stop]
        groups.append((at, video))
        frames.append([b - a for a, b in zip(bounds, bounds[1:])])
        used += settings
        cursor = stop
        for t in ref.audio:
            if t.fixed_size:
                audio[t].append((cursor, t.per_chunk[0]))
                cursor += t.fixed_size * t.per_chunk[0]
            elif len(ref.audio) == 1:
                # AAC frames do not line up with video blocks; the total rounds up.
                per = gop * ref.video.delta * t.timescale
                unit = ref.video.timescale * t.delta
                n = len(groups)
                want = -(-n * per // unit) - -(-(n - 1) * per // unit)
                sizes = ref.aac[t].split(buf[cursor:after], want)
                if sizes is None:
                    lost_audio.add(t)
                audio[t].append((cursor, sizes))
            else:
                lost_audio.add(t)
        at = after
        if progress:
            progress(at - start, limit - start)
    else:
        if max_groups is not None and at < limit:
            reason = "stopped at the requested duration"
    if not groups:
        raise RescueError("no complete video frames found; is the reference from the same "
                          "camera and recording mode?")
    return Scan(start, at, rtmd_size, frames, groups, partial, audio, reason, lost_audio, used)


def _slices(buf, at, end, hevc):
    n = 0
    while at < end:
        n += nal_kind(hevc, buf[at + 4], buf[at + 5]) == "picture"
        at += 4 + int.from_bytes(buf[at:at + 4], "big")
    return n


# ------------------------------------------------------------- new MP4 index

def patch_header(kind, data, duration, created):
    """Update duration and dates in an mvhd, tkhd or mdhd payload."""
    out = bytearray(data)
    v1 = out[0] == 1
    fmt, wide = (">Q", 8) if v1 else (">I", 4)
    if not v1 and duration >= 1 << 32:
        raise RescueError("recording too long for the reference header format")
    if created:
        struct.pack_into(fmt, out, 4, created)
        struct.pack_into(fmt, out, 4 + wide, created)
    struct.pack_into(fmt, out, 4 + 2 * wide + (8 if kind == b"tkhd" else 4), duration)
    return bytes(out)


def patch_elst(data, duration):
    out = bytearray(data)
    if struct.unpack(">I", out[4:8])[0] == 1:
        struct.pack_into(">Q" if out[0] == 1 else ">I", out, 8, duration)
    return bytes(out)


def build_header(ref, found, created=None):
    """Return ftyp + moov + mdat header for the scanned media."""
    layout = {}
    counts = [len(f) for f in found.frames]
    layout[ref.video] = ([v for _, v in found.groups], counts, [s for f in found.frames for s in f])
    layout[ref.rtmd] = ([r for r, _ in found.groups], counts, found.rtmd_size)
    for t in ref.audio:
        if t in found.lost_audio or not found.audio[t]:
            continue
        chunks = found.audio[t]
        if t.fixed_size:
            layout[t] = ([o for o, _ in chunks], [n for _, n in chunks], t.fixed_size)
        else:
            layout[t] = ([o for o, _ in chunks], [len(s) for _, s in chunks],
                         [x for _, s in chunks for x in s])
    payload = found.end - found.start
    mdat = struct.pack(">I4sQ", 1, b"mdat", payload + 16)

    def media_time(t):
        return sum(layout[t][1]) * t.delta

    def movie_time(t):
        return round(media_time(t) * ref.timescale / t.timescale)

    def tables(t, shift):
        offsets, per_chunk, sizes = layout[t]
        total = sum(per_chunk)
        parts = [t.stsd, full_table(b"stts", [(total, t.delta)], ">II")]
        if t is ref.video:
            if t.ctts:
                order = [t.ctts[i % ref.gop] for i in range(total)]
                parts.append(full_table(b"ctts", runs(order), ">II", t.ctts_version))
            if ref.sync is not None:
                keys = [(i + 1,) for i in range(total) if i % ref.gop in ref.sync]
                parts.append(full_table(b"stss", keys, ">I"))
        first, rows = 1, []
        for n, value in runs(per_chunk):
            rows.append((first, value, 1))
            first += n
        parts.append(full_table(b"stsc", rows, ">III"))
        if isinstance(sizes, int):
            parts.append(box(b"stsz", struct.pack(">III", 0, sizes, total)))
        else:
            parts.append(box(b"stsz", struct.pack(">III%dI" % total, 0, 0, total, *sizes)))
        parts.append(full_table(b"co64", [(o + shift,) for o in offsets], ">Q"))
        return b"".join(parts)

    def rebuild(start, end, track, shift):
        out = []
        for kind, a, b, e in boxes(ref.moov, start, end):
            data = ref.moov[b:e]
            if kind == b"trak":
                t = next(x for x in ref.tracks if x.start == b)
                if t in layout:
                    out.append(box(kind, rebuild(b, e, t, shift)))
            elif kind == b"stbl":
                out.append(box(kind, tables(track, shift)))
            elif kind in CONTAINERS:
                out.append(box(kind, rebuild(b, e, track, shift)))
            elif kind == b"mvhd":
                out.append(box(kind, patch_header(kind, data, max(map(movie_time, layout)), created)))
            elif kind == b"tkhd":
                out.append(box(kind, patch_header(kind, data, movie_time(track), created)))
            elif kind == b"mdhd":
                out.append(box(kind, patch_header(kind, data, media_time(track), created)))
            elif kind == b"elst":
                out.append(box(kind, patch_elst(data, movie_time(track))))
            else:
                out.append(ref.moov[a:e])
        return b"".join(out)

    size = len(box(b"moov", rebuild(0, len(ref.moov), None, 0)))
    shift = len(ref.ftyp) + size + len(mdat) - found.start
    return ref.ftyp + box(b"moov", rebuild(0, len(ref.moov), None, shift)) + mdat


def creation_time(ref, recorded):
    """Date of the recording in MP4 time, using the reference's UTC offset."""
    if not (ref.rtmd_date and recorded and ref.created):
        return None
    offset = ref.created - (ref.rtmd_date - MP4_EPOCH).total_seconds()
    if abs(offset) > 15 * 3600:
        return None
    offset = round(offset / 900) * 900
    value = int((recorded - MP4_EPOCH).total_seconds() + offset)
    return value if 0 < value < 1 << 32 else None


# ------------------------------------------------------------------ commands

def clock(seconds):
    return str(timedelta(seconds=int(seconds))) + ("%.2f" % (seconds % 1))[1:]


def open_media(path):
    if os.path.getsize(path) == 0:
        raise RescueError(f"{path} is empty")
    f = open(path, "rb")
    return f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)


def show_progress(done, total):
    if sys.stderr.isatty():
        print(f"\r  {done * 100 // total:3d}%", end="", file=sys.stderr, flush=True)


def end_progress():
    if sys.stderr.isatty():
        print("\r      \r", end="", file=sys.stderr)


def cmd_inspect(args):
    f, buf = open_media(args.file)
    with f, buf:
        top = [k for k, *_ in boxes(buf, 0, len(buf))]
        print(f"File:            {args.file}")
        print(f"Size:            {len(buf):,} bytes")
        if b"moov" in top:
            print("Index (moov):    present; this file probably does not need rsv-rescue")
        else:
            print("Index (moov):    missing")
        start, size = find_start(buf)
        n = 0
        while RTMD.match(buf, start + n * size):
            n += 1
        at = start + n * size
        codec = next((name for name, h in (("HEVC", True), ("H.264", False))
                      if nal_kind(h, buf[at + 4], buf[at + 5]) == "start"), "unknown")
        print(f"Media starts at: byte {start:,}")
        print(f"Metadata:        {n} packets of {size:,} bytes per block")
        print(f"Video codec:     {codec}")
        date = rtmd_date(buf, start, size)
        print(f"Camera clock:    {date or 'not found'}")
        zeros = len(buf) - 1
        while zeros > max(0, len(buf) - 64 * MB) and buf[zeros] == 0:
            zeros -= 1
        if len(buf) - zeros > MB:
            print(f"Zeros at end:    {len(buf) - zeros - 1:,} bytes or more")
    return 0


def cmd_repair(args):
    out = args.output or os.path.splitext(args.file)[0] + "_rescued.MP4"
    for path in (args.file, args.reference):
        if os.path.exists(out) and os.path.samefile(out, path):
            raise RescueError("the output cannot be one of the input files")
    if os.path.exists(out) and not args.force:
        raise RescueError(f"{out} already exists; use --force to replace it")
    ref = Reference(args.reference)
    f, buf = open_media(args.file)
    with f, buf:
        limit = None
        if args.seconds:
            block = ref.gop * ref.video.delta / ref.video.timescale
            limit = max(1, math.ceil(args.seconds / block))
        print("Scanning...")
        found = scan(buf, ref, limit, show_progress)
        end_progress()
        recorded = rtmd_date(buf, found.start, found.rtmd_size)
        header = build_header(ref, found, creation_time(ref, recorded))
        frames = sum(map(len, found.frames))
        print(f"  video:   {frames:,} frames, {clock(frames * ref.video.delta / ref.video.timescale)}")
        print(f"  audio:   {'LOST (could not split AAC)' if found.lost_audio else 'ok' if ref.audio else 'none'}")
        print(f"  stopped: {found.reason}; {len(buf) - found.end:,} bytes left out")
        if limit is None and len(buf) - found.end > 4 * (found.end - found.start) / len(found.groups):
            print("  WARNING: a lot of data was left out. Damage in the middle of the file, or a "
                  "reference that does not match?", file=sys.stderr)
        if found.rtmd_size != ref.rtmd.fixed_size:
            print(f"  note: metadata packets are {found.rtmd_size:,} bytes here and "
                  f"{ref.rtmd.fixed_size:,} in the reference; check the picture before trusting it")
        problem = describe_missing(found.settings, ref.settings, ref.video.delta / ref.video.timescale)
        if problem:
            advice = "Try another healthy clip from the same camera, ideally from the same session"
            if not (args.dry_run or args.allow_missing_settings):
                raise RescueError(f"{problem}.\n{advice}, or use --allow-missing-settings to rescue "
                                  "the rest anyway.")
            print(f"  WARNING: {problem}. {advice}.", file=sys.stderr)
        if args.dry_run:
            print("Dry run: nothing written.")
            return 0
        need = len(header) + found.end - found.start
        folder = os.path.dirname(os.path.abspath(out))
        free = shutil.disk_usage(folder).free
        if free < need:
            raise RescueError(f"not enough space in {folder}: need {need / 1e9:.1f} GB, "
                              f"{free / 1e9:.1f} GB free")
        print(f"Writing {out} ({need / 1e9:.2f} GB)...")
        temp = out + ".partial"
        try:
            with open(temp, "wb") as w:
                w.write(header)
                f.seek(found.start)
                left = total = found.end - found.start
                while left:
                    data = f.read(min(left, 8 * MB))
                    if not data:
                        raise RescueError("the source ended unexpectedly")
                    w.write(data)
                    left -= len(data)
                    show_progress(total - left, total)
                w.flush()
                os.fsync(w.fileno())
            os.replace(temp, out)
        finally:
            if os.path.exists(temp):
                os.remove(temp)
        end_progress()
    print("Done. Now run `verify`, then watch the result before deleting anything.")
    return 0


def cmd_verify(args):
    out = Reference(args.output)
    src, a = open_media(args.file)
    dst, b = open_media(args.output)
    with src, a, dst, b:
        body, end = child(b, 0, len(b), b"mdat")
        start, _ = find_start(a)
        print("Comparing media bytes with the original...")
        for pos in range(0, end - body, 8 * MB):
            n = min(8 * MB, end - body - pos)
            if a[start + pos:start + pos + n] != b[body + pos:body + pos + n]:
                raise RescueError(f"media differs near byte {pos:,}")
            show_progress(pos + n, end - body)
        end_progress()
        print("Checking every video frame against the index...")
        i, v, used = 0, out.video, []
        for offset, n in zip(v.offsets, v.per_chunk):
            for size in v.sizes[i:i + n]:
                at, stop = offset, offset + size
                if nal_kind(out.hevc, b[at + 4], b[at + 5]) != "start":
                    raise RescueError(f"frame {i + 1} does not start where the index says")
                while at < stop:
                    if len(used) == i and nal_kind(out.hevc, b[at + 4], b[at + 5]) == "picture":
                        used.append(used_setting(b, at, out.hevc))
                    at += 4 + int.from_bytes(b[at:at + 4], "big")
                if at != stop:
                    raise RescueError(f"frame {i + 1} has the wrong size")
                offset = stop
                i += 1
        problem = describe_missing(used, out.settings, v.delta / v.timescale)
        if problem:
            raise RescueError(problem)
        print(f"OK: {end - body:,} media bytes identical, {i:,} frames indexed correctly.")
        print("This does not prove that the picture decodes; see the README for the ffmpeg check.")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="rsv_rescue.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("inspect", help="show what is inside a damaged file")
    s.add_argument("file")
    s.set_defaults(run=cmd_inspect)
    s = sub.add_parser("repair", help="write a playable MP4 next to the damaged file")
    s.add_argument("file")
    s.add_argument("-r", "--reference", required=True, help="healthy clip, same camera and settings")
    s.add_argument("-o", "--output", help="default: <file>_rescued.MP4")
    s.add_argument("--seconds", type=float, help="only rescue the first N seconds, as a test")
    s.add_argument("--dry-run", action="store_true", help="scan and report without writing")
    s.add_argument("--allow-missing-settings", action="store_true",
                   help="write the file even if the reference cannot decode every frame")
    s.add_argument("--force", action="store_true", help="replace an existing output")
    s.set_defaults(run=cmd_repair)
    s = sub.add_parser("verify", help="compare a rescued MP4 with the damaged original")
    s.add_argument("file", help="damaged original")
    s.add_argument("output", help="rescued MP4")
    s.set_defaults(run=cmd_verify)
    args = p.parse_args(argv)
    try:
        return args.run(args)
    except (RescueError, OSError) as e:
        end_progress()
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
