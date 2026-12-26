# zg02-capture-test

A test script for owners of a **Yamaha ZG02** game streaming mixer who want to check the
Linux kernel fixes for its capture stream.

It tells you whether the driver you are running reads the ZG02's capture stream
correctly, and records the result in a short report that you can attach to a reply on the
mailing list.

## Kernel fixes

| Fix | Patch | Status |
|---|---|---|
| Capture formats | ALSA: usb-audio: Treat UAC2 bmFormats of 0xffffffff as PCM for Yamaha | **Under review** on `linux-sound@vger.kernel.org` ([thread](https://lore.kernel.org/all/20261226133603.428122-2-yamane07ynct@gmail.com/)) |
| Packet header (1/2) | ALSA: usb-audio: Don't read past the packet with pkt_offset_adj | Merged ([`23e5653be5fc`](https://git.kernel.org/pub/scm/linux/kernel/git/tiwai/sound.git/commit/?id=23e5653be5fc5e84f5d02a5027c3569a6a9eb633)), expected in Linux 7.5 |
| Packet header (2/2) | ALSA: usb-audio: Skip packet header in Yamaha ZG02 capture stream | Merged ([`2249b0383467`](https://git.kernel.org/pub/scm/linux/kernel/git/tiwai/sound.git/commit/?id=2249b0383467be5917771b628dd75d3b9ee08722)), expected in Linux 7.5 |

The patch under review applies to the `for-next` branch of the sound tree
(`git://git.kernel.org/pub/scm/linux/kernel/git/tiwai/sound.git`), which already has the
other two.

## The problems in short

### Capture formats

The ZG02 claims to support every sample format for capture, but sends `S32_LE` only. A
driver without the fix offers them all. A program that picks another one, as PipeWire
can do with `FLOAT_LE`, records garbage, and playback does not start.

### Packet header

The ZG02 (USB ID `0499:1516`, the PC side USB port) puts an 8-byte header (a sequence
number and the payload length) in front of the audio frames in every capture packet. A
driver without the header fix reads the header as audio. On capture channels 1-2 this is
heard as constant distortion at every level (THD+N of about -8 dB for a pure sine).

With the header fix, the header is skipped, and the capture channels are:

| Capture channels | Content |
|---|---|
| 1-2 | Microphone (mono, the same on both channels) |
| 3-4 | Streaming mix (what the device mixes for streaming: game, chat and microphone) |

## Requirements

- A Yamaha ZG02 connected through its **PC side** USB port
- A kernel with the ZG02 quirk entry (commit `e7c66b3e249e`, "ALSA: usb-audio: Add quirk
  for Yamaha ZG02"); test the patch with a kernel or `snd-usb-audio` module that also
  has the header fix. You can also run the script without them: it then reports the
  problems.
- **No `quirk_alias`** for the ZG02 (e.g. in `/etc/modprobe.d/`). The fixes match the real
  USB ID; with an alias they do not apply. The script checks this.
- Python 3.8 or later (standard library only), `alsa-utils` (`aplay`, `arecord`)
- `sudo`, used only to rebind `snd-usb-audio` to the ZG02 before each test order
- No sound server holding the device during the test (see `--stop-pipewire`)

## Running it

**Lower the headphone volume on the ZG02, or take the headphones off.** The test plays a
1 kHz sine up to -6 dBFS into the Game channel.

```sh
python3 zg02-capture-test.py --stop-pipewire
```

- `--stop-pipewire` stops your user's PipeWire services (`pipewire`, `pipewire-pulse`,
  `wireplumber`) during the test and starts them again afterwards. Without it, stop your
  sound server yourself, or the script fails with "Device or resource busy".
- `--mic 20` also records the microphone for 20 seconds. After the countdown, speak for
  about 10 seconds and then stay silent.
- `--keep-wav` keeps the recordings next to the report.
- `--yes` skips the question about the headphone volume.

The test takes about a minute. The report is written to
`zg02-test-results/<date_time>/report.txt`.

## What it does

1. Prints the kernel release, the `snd-usb-audio` module and its `srcversion`, and the
   card's USB ID, and stops if `quirk_alias` is in use. Also reads the capture formats
   that the driver offers.
2. Plays a 1 kHz sine at -36, -24, -12 and -6 dBFS on playback channels 3-4 (Game front
   left/right), which the device mixes into its streaming mix, and records the 4 capture
   channels. It does this in two orders, each after rebinding the driver:
   - **capture-first**: capture is started, then playback
   - **playback-first**: playback is started, then capture. The ZG02 uses implicit
     feedback, so the playback stream has already set up the capture endpoint. This order
     checks that the header is skipped in that case too.
3. Measures, for every capture channel:
   - **THD+N** of the sine (on channels that carry the tone)
   - the **header pattern**: the mean size of the second difference of the samples at each
     of the 6 frame positions of a USB packet, largest divided by smallest. The header
     leaves large jumps at fixed positions (about 100x); clean audio gives about 1x.
4. With `--mic`, records the microphone and reports the levels of speech and silence and
   the header pattern on channels 1-2.

A recording with the tone on channels 3-4, no header pattern but a poor THD+N has an
isolated glitch, not the header: typically a gap of a few milliseconds in the played tone
(a playback underrun or a lost USB packet), which the capture records faithfully. The
script records it again (up to 2 times) and mentions it in the report; with `--keep-wav`
the first recording is kept as `...-glitchN.wav`.

## Results

| Result | Meaning |
|---|---|
| `Capture formats: PASS` | The driver offers `S32_LE` only. The capture formats fix works. |
| `Capture formats: FAIL: WRONG FORMATS` | The driver offers other formats too: the behaviour without the fix. The loopback test uses `S32_LE` and can still pass. |
| `Capture formats: UNKNOWN` | The formats could not be read from `/proc/asound`. |
| `Loopback: PASS` | The tone is on channels 3-4, clean (THD+N below -60 dB) in both orders, and no channel shows the header pattern. The header fix works. |
| `Loopback: FAIL: HEADER NOT SKIPPED` | The tone is on channels 1-2 and distorted, or the header pattern is present: the behaviour without the fix. |
| `Loopback: NO SIGNAL` | The tone reached no capture channel. Check that the Game channel is mixed into the streaming mix on the device. |
| `Loopback: UNEXPECTED` | Neither of the above. Run the test again and report the output. |
| `Microphone: PASS` | Speech is on channels 1-2 and there is no header pattern. |
| `Microphone: NO SPEECH` | No clear difference between speech and silence on channels 1-2. Check the microphone connection, mute and gain on the device. |

Typical loopback values with the fix: THD+N on channels 3-4 well below -60 dB, header
pattern about 1x everywhere. How far below depends on the device's mix: with the
microphone mixed into the streaming mix, its noise limits THD+N to about -75 dB at -36 dBFS and -105 dB at
-6 dBFS; without it, about -109 dB and -139 dB were measured. Without the fix: about -8 dB
at every level on channels 1-2, header pattern about 100x on channels 1-2.

The exit status is 0 when every test passed, 2 when a test did not pass, and 1 on an error.

## Reporting

When replying to the patch on the mailing list
([thread](https://lore.kernel.org/all/20261226133603.428122-2-yamane07ynct@gmail.com/)),
include the report (`report.txt`) and how
you got the patched driver (kernel version, distribution kernel or self-built module). The
report contains the kernel release, the module `srcversion` and the measurements; it does
not contain the host name or other personal data.

If the test passes, you can add a `Tested-by: Your Name <you@example.com>` line to your
reply; the maintainers may then add it to the commit.

## License

MIT, see [LICENSE](LICENSE).
