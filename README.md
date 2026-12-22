# rsv-rescue

**Rebuild playable MP4 files from Sony `.RSV` files and MP4s that were never finalized.**

[![tests](https://github.com/marst0g0/rsv-rescue/actions/workflows/tests.yml/badge.svg)](https://github.com/marst0g0/rsv-rescue/actions/workflows/tests.yml)

[Leer en español](README.es.md)

Did the battery die, the card come out or the camera freeze while recording? You may be left with a
`.RSV` file, or an `.MP4` that no player opens (`moov atom not found`). The video is often still
there. What is missing is the index that tells players where each frame is.

rsv-rescue writes a new index using a healthy clip from the same camera as a model.

- **No quality loss.** Video and audio bytes are copied, never re-encoded.
- **Your original is safe.** The damaged file is only opened for reading.
- **Nothing to install** besides Python 3.9 or later. It is one file, and it works offline.

## Before you start

1. **Stop using the card.** Do not record on it or format it.
2. **Copy the damaged file** to a computer and work on the copy.
3. **Find a healthy reference clip** from the same camera, with the same codec, resolution, frame
   rate, bit depth and audio settings. If you have none, record a few seconds now with those settings,
   **on a different card**. A clip from the same session is best: see
   [Choosing the reference](#choosing-the-reference).
4. **Check your free space.** The rescued file is about as big as the damaged one.

## Use

Download [`rsv_rescue.py`](rsv_rescue.py) and open a terminal in its folder. On Windows, you may need
to type `py` instead of `python3`.

```sh
# 1. See what is in the damaged file
python3 rsv_rescue.py inspect broken.RSV

# 2. Rescue the first 10 seconds and watch them
python3 rsv_rescue.py repair broken.RSV --reference good.MP4 --seconds 10 -o test.MP4

# 3. If the test looks right, rescue everything
python3 rsv_rescue.py repair broken.RSV --reference good.MP4 -o rescued.MP4

# 4. Compare the result with the original
python3 rsv_rescue.py verify broken.RSV rescued.MP4
```

`verify` proves that the media bytes match and that the index points to real frames. To also check that
everything decodes, use [ffmpeg](https://ffmpeg.org). No output means no errors:

```sh
ffmpeg -v error -i rescued.MP4 -map 0:v -map '0:a?' -f null -
```

**Watch the result before you delete anything or format the card.**

## Choosing the reference

The camera can switch between several groups of decoder settings while it records, and a healthy clip may
list only some of them. If the reference lacks one, the frames that need it will not play, even though
their data is intact.

`repair` checks this before writing. If something is missing, it stops and tells you which part of the
video is affected. Try other healthy clips, starting with those recorded just before or after the damaged
one. Use `--dry-run` to compare clips without writing anything. If no clip works,
`--allow-missing-settings` rescues the rest.

## Did you lose the last few seconds?

The camera writes in blocks, so the end of the 4K file may never have reached the card. If you recorded
proxies, look in the `SUB` folder: the proxy may last longer. Rescue it with a healthy **proxy** as the
reference, then export only the part that the main file lacks:

```sh
python3 rsv_rescue.py repair SUB/brokenS03.RSV --reference SUB/goodS03.MP4 -o proxy.MP4

# 1097.096 is the length, in seconds, of the rescued main file
ffmpeg -ss 1097.096 -i proxy.MP4 -map 0:v -map '0:a?' -c:v libx265 -crf 14 -tag:v hvc1 -c:a aac ending.MP4
```

This short ending has proxy quality and is re-encoded. In one of our files it saved 12 seconds.

## What has been tested

| Material | Result |
| --- | --- |
| Sony A7S III, 4K 23.976p, HEVC 4:2:2 10-bit, 2-channel LPCM | Three real recordings rescued (38:35, 18:17 and 8:14) |
| Sony A7S III proxies, 1080p HEVC 10-bit, AAC audio | Two real recordings rescued; see the AAC note below |
| H.264 (XAVC S) | Synthetic tests only |
| Other cameras, frame rates and channel counts | Not tested |

Real files have only been rescued on macOS. The synthetic tests also pass on Windows and Linux.
Reports about other cameras are welcome.

## Limits

- **It cannot recover what was never written.** It does not undelete files, read formatted cards or
  repair overwritten data.
- **It stops at the first damaged block.** Anything after damage in the middle of a file is left out,
  and the program warns you when that is a lot.
- **Proxy audio may have a few clicks.** AAC frame sizes are lost with the index and must be estimated.
  Against a reference result, more than 99.9% of the frames matched. LPCM, the audio in the
  main files we tested, does not have this problem.
- **Only Sony XAVC recordings with `rtmd` metadata** are supported. MXF is not.
- **The clip's XML data is not rebuilt.** The per-frame `rtmd` metadata is kept.

## Common problems

| Message or symptom | What to try |
| --- | --- |
| `no Sony rtmd packets found` | The file is of another type, or its beginning is damaged |
| `no complete video frames found` | Use a reference recorded with exactly the same settings |
| `frames need decoder settings (PPS …)` | Use another healthy clip; see [Choosing the reference](#choosing-the-reference) |
| Green, grey or broken picture | The reference does not match; try another clip |
| `metadata packets are … bytes here and … in the reference` | This can be harmless. Do the 10-second test |
| `not enough space` | Use `-o` to write to another drive |
| A lot of data was left out | There may be damage in the middle, or the reference does not match |

## How it works

See [docs/format.md](docs/format.md) for the layout of these files and the method, step by step.

To run the tests: `python3 -m unittest discover -s tests`. They create their own tiny recordings.

## Other tools

If this one does not work for you, try [untrunc](https://github.com/anthwlock/untrunc), a general MP4
repair tool, or [repair-rsv](https://github.com/macmixing/repair-rsv), an app for macOS and Windows.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). To report a result, open an issue with your camera model, recording settings and the output of `inspect`. **Do not upload
private footage.** Remember that Sony clips can contain the camera's serial number and the recording date.

## License

[MIT](LICENSE). Provided without warranty: always keep your original files.

This is an independent project. It is not affiliated with or endorsed by Sony.
