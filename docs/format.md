# How unfinalized Sony recordings are laid out

These notes come from comparing healthy and damaged files from a Sony A7S III (4K 23.976p, HEVC 4:2:2
10-bit). Sony does not document this, and other modes may differ.

## A healthy file

```text
ftyp   file type (XAVC)
uuid   Sony profile data
free   padding
mdat   video, audio and per-frame metadata
moov   the index: codec settings, and the size, time and position of every frame
meta   clip information as XML
```

`moov` is written when recording stops. If that never happens, players cannot tell where frames begin.
The damaged files we examined, both `.RSV` and `.MP4`, start directly with the contents of `mdat`: they
have no `ftyp` and no `mdat` header either.

## Inside the media data

The data is a series of blocks. At 23.976p each block holds 24 frames, about one second:

```text
| 24 rtmd packets | 24 video frames | audio for those frames | 24 rtmd packets | ...
```

**rtmd** is Sony's real-time metadata, one packet per frame. All packets in a file have the same size,
but the size varies between recordings: we saw 29,696 and 19,456 bytes in 4K files and 20,992 in proxies.
A packet starts with:

```text
00 1c 01 00  xx xx xx xx  f0 01 00 10
```

The bytes `e3 04 00 08`, one more byte and seven BCD bytes (`YYYY MM DD hh mm ss`) hold the camera clock
in local time.

**Video** is a series of NAL units, each preceded by its size in 4 bytes. Every frame starts with an
*access unit delimiter*: type 35 in HEVC (`46 01`), type 9 in H.264.

**Audio** in the main file is 16-bit stereo LPCM: 48,048 samples, or 192,192 bytes, per block. In proxies
it is AAC, with 46 or 47 frames per block.

## What the reference provides

The HEVC decoder settings (VPS, SPS and PPS) are stored in `moov`, and we did not find them in the video
data. Without them the video cannot be decoded, so a healthy clip is required. From it we take:

- the codec settings of each track;
- the number of frames and audio samples per block;
- the display order (`ctts`) and keyframe (`stss`) patterns;
- frame durations and track headers.

Frame sizes and positions, and the size of the rtmd packets, always come from the damaged file.

### Not every healthy clip will do

Each video slice names the picture parameter set (PPS) it needs. In the 4K files we examined the camera used
up to four, numbered 0 to 3, with different contents. It can switch between them in the
middle of a recording. Some healthy clips listed all four in `hvcC`; others listed only 2 and 3.

In one 38-minute recording, 1,199 frames, nearly all of them in one 50-second stretch, used PPS 0 or 1. With a
reference that lacked them, the rescued file opened normally and its media bytes were identical to the
original, but that stretch did not decode. A clip recorded just after it had all four and fixed the problem.

For this reason the program reads the PPS id of every frame and compares it with the reference before
writing. A 10-second test or a few sample frames would not have revealed the problem.

## The method

1. Find the first three rtmd packets. The distance between them is the packet size.
2. Skip one block of packets and read NAL units until 24 frames have been found.
3. Find the end of the last frame. Audio bytes can look like a NAL unit, so with LPCM the end is only
   accepted if another rtmd packet follows the audio. At the end of the file, the number of slices per
   frame is used instead.
4. Record the positions, sizes and PPS ids, then repeat until a block is incomplete. Complete frames in a final,
   incomplete block are kept, without audio.
5. Stop if the reference lacks a PPS that some frame needs.
6. Copy the reference's `moov`, replace its tables, durations and dates, and write
   `ftyp` + `moov` + `mdat`. The media bytes are copied unchanged.

The creation date comes from the rtmd clock. The time zone is the difference between the reference's
rtmd clock and its creation date in UTC.

## AAC in proxies

AAC frames inside an MP4 have no sync marker. Finding their exact size requires decoding them, which would
need a full AAC parser. Instead, the program:

1. works out how many frames the block must contain;
2. lists the positions where a frame could begin: the first byte appears in the reference, and the
   previous byte can close a frame (binary `111` followed by zeros);
3. uses dynamic programming to choose the boundaries whose sizes and headers best match the reference.

On two real proxies, 74,785 of 74,795 frame sizes matched an earlier, independent repair. A wrong boundary
affects neighbouring frames only, and may be heard as a click.
