"""Tests with tiny synthetic recordings. No real footage is needed."""
import contextlib
import io
import os
import random
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rsv_rescue as rr

GOP, SAMPLES = 24, 48048
U32 = struct.Struct(">I").pack


def nal(hevc, kind, size, rng, pps=0):
    code = "1" if pps == 0 else "010"  # Exp-Golomb
    if hevc:
        head, start = bytes([kind << 1, 1]), "10" if kind == 19 else "1"
    else:
        head, start = bytes([kind]), "11"
    lead = bytes([int((start + code).ljust(8, "1"), 2)])
    return (U32(size) + head + lead + bytes(rng.randrange(1, 256) for _ in range(size)))[:size + 4]


def config(hevc, ids=(0,)):
    """An hvcC or avcC box with one PPS for each id."""
    sets = b""
    for i in ids:
        data = (b"\x44\x01" if hevc else b"\x68") + (b"\xff" if i == 0 else b"\x5f") + bytes(6)
        sets += struct.pack(">H", len(data)) + data
    if hevc:
        return rr.box(b"hvcC", bytes(22), b"\x01\x22", struct.pack(">H", len(ids)), sets)
    return rr.box(b"avcC", bytes(5), b"\xe0", bytes([len(ids)]), sets)


def rtmd(size, second):
    date = bytes.fromhex("202612101050%02d" % second)
    data = bytes.fromhex("001c010012345678f0010010") + b"\xe3\x04\x00\x08\x41" + date
    return data.ljust(size, b"\0")


def media(hevc=True, blocks=3, rtmd_size=64, seed=1, quiet=False, pps=lambda frame: 0):
    """Return a list of blocks: (rtmd bytes, [frames], audio bytes)."""
    rng, out = random.Random(seed), []
    for b in range(blocks):
        frames = []
        for i in range(GOP):
            key = i == 0
            kinds = (35, 39, 19 if key else 1, 19 if key else 1) if hevc else (9, 6, 5 if key else 1)
            frames.append(b"".join(nal(hevc, k, 3 if k in (35, 9) else rng.randrange(20, 90), rng,
                                       pps(b * GOP + i))
                                   for k in kinds))
        # Quiet audio such as 00 00 00 02 02 01 looks like a NAL unit.
        audio = (b"\0\0\0\2\2\1" * SAMPLES)[:SAMPLES * 4] if quiet else rng.randbytes(SAMPLES * 4)
        out.append((rtmd(rtmd_size, b) + rtmd(rtmd_size, b) * (GOP - 1), frames, audio))
    return out


def raw(blocks):
    return b"".join(r + b"".join(f) + a for r, f, a in blocks)


def finalized(blocks, hevc=True, rtmd_size=64, ids=(0,)):
    """A minimal healthy Sony-like MP4 holding `blocks`."""
    ftyp = rr.box(b"ftyp", b"XAVC", U32(0), b"XAVC")
    at, offsets = len(ftyp) + 8, ([], [], [])
    for r, f, a in blocks:
        v = at + len(r)
        s = v + sum(map(len, f))
        for lst, o in zip(offsets, (v, s, at)):
            lst.append(o)
        at = s + len(a)
    n = len(blocks)
    sizes = [len(x) for _, f, _ in blocks for x in f]

    def trak(handler, codec, scale, delta, per, stsz, offs, extra=b""):
        total = per * n
        stsd = rr.box(b"stsd", U32(0), U32(1), rr.box(codec, bytes(8), config(hevc, ids) if handler == b"vide" else b""))
        stbl = rr.box(b"stbl", stsd, rr.full_table(b"stts", [(total, delta)], ">II"), extra,
                      rr.full_table(b"stsc", [(1, per, 1)], ">III"), stsz,
                      rr.full_table(b"stco", [(o,) for o in offs], ">I"))
        mdia = rr.box(b"mdia", rr.box(b"mdhd", bytes(12), U32(scale), U32(total * delta), bytes(4)),
                      rr.box(b"hdlr", bytes(8), handler, bytes(13)), rr.box(b"minf", stbl))
        return rr.box(b"trak", rr.box(b"tkhd", bytes(84)), mdia)

    ctts = rr.full_table(b"ctts", [(1, 3003), (2, 0)] * (GOP * n // 3), ">II")
    stss = rr.full_table(b"stss", [(i * GOP + 1,) for i in range(n)], ">I")
    total = GOP * n
    moov = rr.box(
        b"moov", rr.box(b"mvhd", bytes(12), U32(48000), U32(SAMPLES * n), bytes(80)),
        trak(b"vide", b"hvc1" if hevc else b"avc1", 24000, 1001, GOP,
             rr.box(b"stsz", struct.pack(">III%dI" % total, 0, 0, total, *sizes)), offsets[0], ctts + stss),
        trak(b"soun", b"twos", 48000, 1, SAMPLES,
             rr.box(b"stsz", struct.pack(">III", 0, 4, SAMPLES * n)), offsets[1]),
        trak(b"meta", b"rtmd", 24000, 1001, GOP,
             rr.box(b"stsz", struct.pack(">III", 0, rtmd_size, total)), offsets[2]))
    return ftyp + rr.box(b"mdat", raw(blocks)) + moov


class RescueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def write(self, name, data):
        path = os.path.join(self.dir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def run_cli(self, *args):
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.out):
            return rr.main(list(args))

    def rescue(self, broken, hevc=True, *extra):
        ref = self.write("ref.MP4", finalized(media(hevc, seed=9), hevc))
        src = self.write("broken.RSV", broken)
        dst = os.path.join(self.dir, "out.MP4")
        code = self.run_cli("repair", src, "-r", ref, "-o", dst, *extra)
        self.assertEqual(code, 0, self.out.getvalue())
        with open(src, "rb") as f:
            self.assertEqual(f.read(), broken, "the source must never change")
        self.assertEqual(self.run_cli("verify", src, dst), 0, self.out.getvalue())
        return rr.Reference(dst), dst

    def check(self, result, blocks):
        want = [len(f) for _, frames, _ in blocks for f in frames]
        self.assertEqual(result.video.sizes, want)
        self.assertEqual(result.audio[0].count, SAMPLES * len(blocks))
        self.assertEqual(result.video.ctts, [3003, 0, 0] * (len(want) // 3))
        self.assertEqual(sorted(result.video.sync), [i * GOP for i in range(len(blocks))])

    def test_hevc(self):
        blocks = media(blocks=4)
        self.check(self.rescue(raw(blocks))[0], blocks)

    def test_h264(self):
        blocks = media(False, 4)
        self.check(self.rescue(raw(blocks), False)[0], blocks)

    def test_different_metadata_size(self):
        blocks = media(rtmd_size=48)
        self.check(self.rescue(raw(blocks))[0], blocks)

    def test_audio_that_looks_like_video(self):
        blocks = media(quiet=True)
        self.check(self.rescue(raw(blocks))[0], blocks)

    def test_media_after_a_container_header(self):
        blocks = media()
        self.check(self.rescue(rr.box(b"ftyp", b"XAVC") + bytes(500) + raw(blocks))[0], blocks)

    def test_garbage_and_zeros_at_the_end(self):
        blocks = media()
        for tail in (bytes(5000), b"\xff" * 5000):
            self.check(self.rescue(raw(blocks) + tail, True, "--force")[0], blocks)

    def test_partial_last_block_keeps_complete_frames(self):
        blocks = media(blocks=3)
        r, frames, _ = blocks[2]
        cut = r + b"".join(frames[:10]) + frames[10][:30]
        result, _ = self.rescue(raw(blocks[:2]) + cut)
        self.assertEqual(result.video.count, 2 * GOP + 10)
        self.assertEqual(result.audio[0].count, 2 * SAMPLES)

    def test_missing_decoder_settings_are_reported(self):
        for hevc in (True, False):
            blocks = media(hevc, 4, pps=lambda frame: int(30 <= frame < 60))
            src = self.write("b.RSV", raw(blocks))
            poor = self.write("poor.MP4", finalized(media(hevc), hevc))
            good = self.write("good.MP4", finalized(media(hevc), hevc, ids=(0, 1)))
            dst = os.path.join(self.dir, f"{hevc}.MP4")
            self.assertEqual(self.run_cli("repair", src, "-r", poor, "-o", dst), 1)
            self.assertIn("30 frames need decoder settings (PPS [1])", self.out.getvalue())
            self.assertIn("0:00:01.25 to 0:00:02.50", self.out.getvalue())
            self.assertFalse(os.path.exists(dst))
            self.assertEqual(self.run_cli("repair", src, "-r", poor, "-o", dst,
                                          "--allow-missing-settings"), 0)
            self.assertEqual(self.run_cli("verify", src, dst), 1)
            self.assertEqual(self.run_cli("repair", src, "-r", good, "-o", dst, "--force"), 0)
            self.assertEqual(self.run_cli("verify", src, dst), 0, self.out.getvalue())

    def test_seconds_limits_output(self):
        self.assertEqual(self.rescue(raw(media(blocks=4)), True, "--seconds", "1.5")[0].video.count, 2 * GOP)

    def test_date_comes_from_the_recording(self):
        blocks = media()
        _, path = self.rescue(raw(blocks))
        self.assertIsNotNone(rr.Reference(path).rtmd_date)

    def test_verify_detects_changed_media(self):
        _, dst = self.rescue(raw(media()))
        with open(dst, "r+b") as f:
            f.seek(-10, 2)
            f.write(b"changed")
        self.assertEqual(self.run_cli("verify", os.path.join(self.dir, "broken.RSV"), dst), 1)

    def test_refuses_to_overwrite(self):
        ref = self.write("ref.MP4", finalized(media()))
        src = self.write("a.RSV", raw(media()))
        self.assertEqual(self.run_cli("repair", src, "-r", ref, "-o", src, "--force"), 1)
        self.assertEqual(self.run_cli("repair", src, "-r", ref, "-o", ref, "--force"), 1)
        other = self.write("other.MP4", b"keep me")
        self.assertEqual(self.run_cli("repair", src, "-r", ref, "-o", other), 1)
        with open(other, "rb") as f:
            self.assertEqual(f.read(), b"keep me")

    def test_rejects_unrelated_files(self):
        ref = self.write("ref.MP4", finalized(media()))
        for data in (b"", b"hello" * 1000):
            src = self.write("x.RSV", data)
            self.assertEqual(self.run_cli("inspect", src), 1)
            self.assertEqual(self.run_cli("repair", src, "-r", ref), 1)
        self.assertEqual(self.run_cli("repair", ref, "-r", self.write("y.RSV", raw(media()))), 1)

    def test_inspect(self):
        self.assertEqual(self.run_cli("inspect", self.write("a.RSV", raw(media()))), 0)
        self.assertIn("2026-12-10 10:50:00", self.out.getvalue())
        self.assertIn("HEVC", self.out.getvalue())


class AacTest(unittest.TestCase):
    def test_split(self):
        rng = random.Random(3)

        def frame():
            body = bytes(rng.randrange(256) for _ in range(rng.randrange(300, 380)))
            return b"\x20" + bytes([rng.randrange(120, 150)]) + b"\x0c" + body + b"\x5c"

        train = [frame() for _ in range(94)]
        track = type("T", (), dict(sizes=[len(f) for f in train], offsets=[0], per_chunk=[94]))
        model = rr.AacModel(b"".join(train), track)
        frames = [frame() for _ in range(47)]
        self.assertEqual(model.split(b"".join(frames), 47), [len(f) for f in frames])
        self.assertIsNone(model.split(b"\xff" * 16000, 47))


if __name__ == "__main__":
    unittest.main()
