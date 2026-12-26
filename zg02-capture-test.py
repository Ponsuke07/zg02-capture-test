#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Test the Yamaha ZG02 capture fixes ("ALSA: usb-audio: Skip packet header
in Yamaha ZG02 capture stream" and "ALSA: usb-audio: Treat UAC2 bmFormats of
0xffffffff as PCM for Yamaha") on a real device.

The ZG02 (USB ID 0499:1516, PC side port) puts an 8-byte header in front of
the audio frames in every capture packet. Without the fix, the driver reads
the header as audio: channels 1-2 (the streaming mix) are distorted at every
level. With the fix, channels 1-2 carry the microphone and channels 3-4 the
streaming mix, both clean.

The ZG02 also claims to support every sample format for capture, but sends
S32_LE only. Without the second fix, the driver offers them all.

What this script does:
  1. Checks the kernel, the ZG02 card and its USB ID (quirk_alias must not
     be used: the fix matches the real ID 0499:1516), and which capture
     formats the driver offers (must be S32_LE only).
  2. Loopback: plays a 1 kHz sine into the ZG02's Game channel, which the
     device mixes into its streaming mix, and records the 4 capture
     channels. It does this twice, starting capture first and starting
     playback first, after rebinding the driver each time (needs sudo).
  3. Measures THD+N of each capture channel and looks for the per-packet
     pattern that the header leaves in the samples.
  4. Optionally (--mic SECONDS) records the microphone while you speak.

Requirements: Python 3.8+, alsa-utils (aplay, arecord), sudo for rebinding
the driver. No sound server may hold the device (see --stop-pipewire).

Lower the headphone volume of the ZG02 before running: the test plays a
1 kHz sine up to -6 dBFS.
"""
import argparse
import array
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave

RATE = 48000
PLAY_CHANNELS = 10
CAPTURE_CHANNELS = 4
# Playback channels 3 and 4 are Game front left / right; the ZG02 mixes them
# into its streaming mix
TONE_CHANNELS = (2, 3)
LEVELS = (-36, -24, -12, -6)
TONE_HZ = 1000
RECORD_SECONDS = 4
# A recording with the tone on channels 3-4, no header pattern but poor THD+N
# has an isolated glitch, not the header: typically a gap of a few ms in the
# played tone (a playback underrun or a lost USB packet). Record it again
DROPOUT_RETRIES = 2
PACKET_FRAMES = 6      # 48 kHz, high speed, 125 us packets
PIPEWIRE_UNITS = ["pipewire.socket", "pipewire-pulse.socket", "pipewire.service",
                  "pipewire-pulse.service", "wireplumber.service"]

# Verdict thresholds
CLEAN_THDN_DB = -60.0      # a clean loopback measures far below this
PATTERN_RATIO = 5.0        # header pattern: 70-140x; clean signals: about 1x
TONE_PRESENT_DBFS = -60.0  # a channel carries the tone if its RMS is above this


def log(msg=""):
    print(msg, flush=True)
    if REPORT is not None:
        REPORT.write(msg + "\n")
        REPORT.flush()


REPORT = None


# ---------------------------------------------------------------------------
# Device discovery
# ---------------------------------------------------------------------------

def find_card():
    """Return (card number, card id, usb id) of the ZG02, or None."""
    for d in sorted(os.listdir("/proc/asound")):
        if not re.fullmatch(r"card\d+", d):
            continue
        usbid_path = f"/proc/asound/{d}/usbid"
        id_path = f"/proc/asound/{d}/id"
        if not os.path.exists(usbid_path):
            continue
        usbid = open(usbid_path).read().strip()
        cid = open(id_path).read().strip()
        if usbid.startswith("0499:") and (usbid == "0499:1516" or "ZG02" in cid):
            return int(d[4:]), cid, usbid
    return None


def find_usb_device():
    """Return the sysfs path of the ZG02 USB device, or None."""
    base = "/sys/bus/usb/devices"
    for d in os.listdir(base):
        p = os.path.join(base, d)
        try:
            if (open(os.path.join(p, "idVendor")).read().strip() == "0499" and
                    open(os.path.join(p, "idProduct")).read().strip() == "1516"):
                return p
        except OSError:
            continue
    return None


def quirk_alias_settings():
    """Entries of the snd-usb-audio quirk_alias parameter that are set (it is
    an array; unset entries read as "(null)")."""
    try:
        v = open("/sys/module/snd_usb_audio/parameters/quirk_alias").read().strip()
    except OSError:
        return []
    return [e for e in v.split(",") if e and e != "(null)"]


def capture_formats(card_number):
    """Return the capture formats that the driver offers ([] if unknown)."""
    try:
        with open(f"/proc/asound/card{card_number}/stream0") as f:
            text = f.read()
    except OSError:
        return []
    formats = []
    in_capture = False
    for line in text.splitlines():
        if line in ("Playback:", "Capture:"):
            in_capture = line == "Capture:"
        elif in_capture and line.strip().startswith("Format:"):
            formats += [x for x in line.split(":", 1)[1].split() if x not in formats]
    return formats


def formats_verdict(formats):
    if not formats:
        return "UNKNOWN", ["Could not read the capture formats from /proc/asound."]
    if formats == ["S32_LE"]:
        return "PASS", ["The driver offers S32_LE only."]
    return "FAIL: WRONG FORMATS", [
        "The driver offers formats other than S32_LE, which the device does not send "
        "(behaviour without the fix)."]


def module_info():
    info = {}
    try:
        info["srcversion"] = open("/sys/module/snd_usb_audio/srcversion").read().strip()
    except OSError:
        info["srcversion"] = "unknown"
    try:
        info["file"] = subprocess.run(["modinfo", "-n", "snd-usb-audio"], capture_output=True,
                                      text=True).stdout.strip() or "built in or unknown"
    except OSError:
        info["file"] = "unknown (modinfo not found)"
    return info


def rebind(usb_path):
    """Unbind and rebind the ZG02 interfaces from snd-usb-audio, so that no
    earlier stream has set up the capture endpoint."""
    name = os.path.basename(usb_path)
    ifaces = [os.path.basename(p) for p in sorted(os.listdir(usb_path))
              if p.startswith(name + ":")]
    bound = []
    for i in ifaces:
        drv = os.path.join(usb_path, i, "driver")
        if os.path.islink(drv) and os.path.basename(os.readlink(drv)) == "snd-usb-audio":
            bound.append(i)
    if not bound:
        raise RuntimeError("no ZG02 interface is bound to snd-usb-audio")
    for i in bound:
        subprocess.run(["sudo", "tee", "/sys/bus/usb/drivers/snd-usb-audio/unbind"],
                       input=i, text=True, stdout=subprocess.DEVNULL, check=True)
    # Binding one interface lets snd-usb-audio claim the others of the device too, so
    # bind only those still without a driver and ignore "busy"
    for i in bound:
        if not os.path.islink(os.path.join(usb_path, i, "driver")):
            subprocess.run(["sudo", "tee", "/sys/bus/usb/drivers/snd-usb-audio/bind"],
                           input=i, text=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    for _ in range(50):
        if find_card():
            break
        time.sleep(0.2)
    time.sleep(1)
    card = find_card()
    if not card:
        raise RuntimeError("the ZG02 card did not come back after rebinding")
    return card


# ---------------------------------------------------------------------------
# WAV helpers
# ---------------------------------------------------------------------------

def write_tone(path, level_db, seconds):
    amp = 10 ** (level_db / 20) * (2 ** 31 - 1)
    n = RATE * seconds
    data = array.array("i", bytes(4 * n * PLAY_CHANNELS))
    for i in range(n):
        v = int(amp * math.sin(2 * math.pi * TONE_HZ * i / RATE))
        for c in TONE_CHANNELS:
            data[i * PLAY_CHANNELS + c] = v
    if sys.byteorder != "little":
        data.byteswap()
    with wave.open(path, "wb") as w:
        w.setnchannels(PLAY_CHANNELS)
        w.setsampwidth(4)
        w.setframerate(RATE)
        w.writeframes(data.tobytes())


def read_channels(path):
    """Return a list of per-channel float lists (full scale = 1.0)."""
    with wave.open(path) as w:
        nch, width, n = w.getnchannels(), w.getsampwidth(), w.getnframes()
        raw = w.readframes(n)
    if width != 4:
        raise RuntimeError(f"{path}: expected 32-bit samples, got {8 * width}-bit")
    a = array.array("i")
    a.frombytes(raw)
    if sys.byteorder != "little":
        a.byteswap()
    return [[v / 2 ** 31 for v in a[c::nch]] for c in range(nch)]


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def db(v):
    return 20 * math.log10(v) if v > 0 else -200.0


def rms(x):
    return math.sqrt(sum(v * v for v in x) / len(x)) if x else 0.0


def thdn_db(x):
    """THD+N of a 1 kHz sine: fit the sine in 0.1 s blocks and compare the
    residual with the total. Skips the first 0.5 s and the last 0.2 s."""
    blk = RATE // 10
    sn = [math.sin(2 * math.pi * TONE_HZ * i / RATE) for i in range(blk)]
    cs = [math.cos(2 * math.pi * TONE_HZ * i / RATE) for i in range(blk)]
    res = tot = 0.0
    for b in range(blk * 5, len(x) - 2 * blk, blk):
        s = x[b:b + blk]
        a = 2 / blk * sum(p * q for p, q in zip(s, sn))
        k = 2 / blk * sum(p * q for p, q in zip(s, cs))
        dc = sum(s) / blk
        res += sum((s[i] - a * sn[i] - k * cs[i] - dc) ** 2 for i in range(blk))
        tot += sum(v * v for v in s)
    if tot == 0:
        return None
    return 10 * math.log10(res / tot) if res > 0 else -200.0


def packet_pattern(x):
    """Ratio between the largest and the smallest mean |second difference|
    over the frame positions within a packet (frame index mod 6). The header
    leaves large discontinuities at fixed positions (70-140x); clean audio
    gives about 1. Returns None for (near) digital silence."""
    sums = [0.0] * PACKET_FRAMES
    counts = [0] * PACKET_FRAMES
    for n in range(2, len(x)):
        sums[n % PACKET_FRAMES] += abs(x[n] - 2 * x[n - 1] + x[n - 2])
        counts[n % PACKET_FRAMES] += 1
    means = [s / c for s, c in zip(sums, counts) if c]
    if not means or min(means) < 1e-9:
        return None
    return max(means) / min(means)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def run_loopback(card, usb_path, outdir):
    dev = f"hw:{card[1]}"
    for lv in LEVELS:
        write_tone(os.path.join(outdir, f"play{lv}.wav"), lv, RECORD_SECONDS + 2)
    results = {}
    retries = 0
    for order in ("capture-first", "playback-first"):
        log(f"  -- {order}")
        card = rebind(usb_path)
        dev = f"hw:{card[1]}"
        log(f"     driver rebound; device {dev}")
        for lv in LEVELS:
            for attempt in range(DROPOUT_RETRIES + 1):
                res = record_tone(dev, order, lv, outdir)
                if not looks_like_dropout(res) or attempt == DROPOUT_RETRIES:
                    break
                retries += 1
                src = os.path.join(outdir, f"rec-{order}{lv}.wav")
                os.replace(src, src[:-4] + f"-glitch{attempt + 1}.wav")
                log(f"     {lv} dBFS: isolated glitch (THD+N "
                    f"{max(c['thdn'] for c in res if c['thdn'] is not None):.1f} dB, no header "
                    "pattern, e.g. a short gap in playback), recording again")
            results[(order, lv)] = res
    return results, retries


def looks_like_dropout(chans):
    carrying = [c for c in chans[2:] if c["thdn"] is not None]
    pattern = any(c["pattern"] is not None and c["pattern"] > PATTERN_RATIO for c in chans)
    return (len(carrying) == 2 and all(c["thdn"] is None for c in chans[:2]) and not pattern
            and max(c["thdn"] for c in carrying) >= CLEAN_THDN_DB)


def record_tone(dev, order, lv, outdir):
    play = os.path.join(outdir, f"play{lv}.wav")
    rec = os.path.join(outdir, f"rec-{order}{lv}.wav")
    rec_cmd = ["arecord", "-q", "-D", dev, "-c", str(CAPTURE_CHANNELS), "-f", "S32_LE",
               "-r", str(RATE), "-d", str(RECORD_SECONDS), rec]
    play_cmd = ["aplay", "-q", "-D", dev, play]
    if order == "capture-first":
        r = subprocess.Popen(rec_cmd, stderr=subprocess.PIPE, text=True)
        time.sleep(0.3)
        p = subprocess.Popen(play_cmd, stderr=subprocess.PIPE, text=True)
    else:
        p = subprocess.Popen(play_cmd, stderr=subprocess.PIPE, text=True)
        time.sleep(0.5)
        r = subprocess.Popen(rec_cmd, stderr=subprocess.PIPE, text=True)
    _, rerr = r.communicate()
    p.terminate()
    _, perr = p.communicate()
    if r.returncode != 0 or not os.path.exists(rec):
        raise RuntimeError(f"arecord failed: {rerr.strip()} {perr.strip()}".strip())
    return analyze_tone(rec)


def analyze_tone(path):
    chans = read_channels(path)
    out = []
    for x in chans:
        level = db(rms(x))
        t = thdn_db(x) if level > TONE_PRESENT_DBFS else None
        out.append({"rms": level, "thdn": t, "pattern": packet_pattern(x)})
    return out


def loopback_verdict(results):
    lines = []
    tone_pairs = set()
    worst_thdn = -200.0
    pattern = False
    for (order, lv), chans in results.items():
        for ch, r in enumerate(chans, 1):
            if r["pattern"] is not None and r["pattern"] > PATTERN_RATIO:
                pattern = True
        carrying = [ch for ch, r in enumerate(chans, 1) if r["thdn"] is not None]
        if carrying:
            tone_pairs.add("1-2" if max(carrying) <= 2 else "3-4" if min(carrying) >= 3 else "mixed")
            for ch in carrying:
                worst_thdn = max(worst_thdn, chans[ch - 1]["thdn"])
    if not tone_pairs:
        return "NO SIGNAL", ["The tone did not reach any capture channel. Check that the Game "
                             "channel is mixed into the streaming mix on the device."]
    if tone_pairs == {"3-4"} and worst_thdn < CLEAN_THDN_DB and not pattern:
        return "PASS", [f"The tone is on channels 3-4 (streaming mix), clean in both orders "
                        f"(worst THD+N {worst_thdn:.1f} dB), and no channel shows the header "
                        "pattern: the header is skipped."]
    if "1-2" in tone_pairs and (pattern or worst_thdn > -20):
        return "FAIL: HEADER NOT SKIPPED", [
            "The tone is on channels 1-2 and distorted, or the header pattern is present: "
            "the driver reads the packet header as audio (behaviour without the fix)."]
    lines.append(f"Tone on channels {', '.join(sorted(tone_pairs))}, worst THD+N "
                 f"{worst_thdn:.1f} dB, header pattern {'present' if pattern else 'absent'}.")
    lines.append("This matches neither the fixed nor the unfixed behaviour. Run the test "
                 "again; if the result repeats, report it with --keep-wav recordings.")
    return "UNEXPECTED", lines


def run_mic(card, seconds, outdir):
    dev = f"hw:{card[1]}"
    rec = os.path.join(outdir, "mic.wav")
    log(f"  Speak into the microphone after the countdown for about half of the {seconds} s,")
    log("  then stay silent until the recording ends.")
    for i in (3, 2, 1):
        print(f"  {i}...", flush=True)
        time.sleep(1)
    log("  Recording now.")
    r = subprocess.run(["arecord", "-q", "-D", dev, "-c", str(CAPTURE_CHANNELS), "-f", "S32_LE",
                        "-r", str(RATE), "-d", str(seconds), rec], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"arecord failed: {r.stderr.strip()}")
    chans = read_channels(rec)
    loudest = []
    for ch, x in enumerate(chans, 1):
        secs = [x[i:i + RATE] for i in range(0, len(x) - RATE + 1, RATE)]
        levels = sorted(db(rms(s)) for s in secs)
        peak = db(max(abs(v) for v in x))
        pat = packet_pattern(x)
        loudest.append((ch, levels[-1], peak, levels[0], pat))
        log(f"  ch{ch}: loudest second {levels[-1]:6.1f} dBFS RMS, peak {peak:6.1f} dBFS, "
            f"quietest second {levels[0]:6.1f} dBFS, header pattern "
            f"{'n/a (silent)' if pat is None else f'{pat:.1f}x'}")
    mic = loudest[:2]
    speech = all(l - q > 15 for _, l, _, q, _ in mic)
    pattern = any(p is not None and p > PATTERN_RATIO for *_, p in mic)
    clipped = any(pk > -0.1 for _, _, pk, _, _ in mic)
    if pattern:
        return "FAIL: HEADER PATTERN", ["Channels 1-2 show the per-packet header pattern."]
    if not speech:
        return "NO SPEECH", ["Channels 1-2 show no clear difference between speech and silence. "
                             "Check the microphone connection, mute and gain on the device."]
    notes = ["Speech is on channels 1-2 (the microphone) and no header pattern was found."]
    if clipped:
        notes.append("The microphone clipped: lower the gain on the device.")
    return "PASS", notes


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def stop_pipewire():
    """Stop the PipeWire units of the user that are active; return them."""
    active = [u for u in PIPEWIRE_UNITS
              if subprocess.run(["systemctl", "--user", "is-active", "--quiet", u]).returncode == 0]
    if not active:
        return []
    r = subprocess.run(["systemctl", "--user", "stop"] + active, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"could not stop PipeWire: {r.stderr.strip()}")
    time.sleep(1)
    return active


def start_pipewire(units):
    subprocess.run(["systemctl", "--user", "start"] + units, capture_output=True)


def main():
    global REPORT
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="See README.md for details.")
    ap.add_argument("--mic", type=int, metavar="SECONDS", default=0,
                    help="also record the microphone for SECONDS (e.g. 20) while you speak")
    ap.add_argument("--stop-pipewire", action="store_true",
                    help="stop the user's PipeWire services during the test and start them "
                         "again afterwards")
    ap.add_argument("--yes", action="store_true",
                    help="do not ask to lower the headphone volume")
    ap.add_argument("--keep-wav", action="store_true", help="keep the WAV files")
    ap.add_argument("--outdir", default="zg02-test-results",
                    help="directory for the results (default: %(default)s)")
    args = ap.parse_args()

    for tool in ("aplay", "arecord", "sudo"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found (install alsa-utils / sudo)")
    if os.geteuid() == 0:
        sys.exit("Run as a normal user; the script uses sudo only to rebind the driver.")

    outdir = os.path.join(args.outdir, time.strftime("%Y%m%d_%H%M%S"))
    os.makedirs(outdir)
    REPORT = open(os.path.join(outdir, "report.txt"), "w")

    log("== 1. Kernel and device")
    log(f"  kernel: {os.uname().release}")
    card = find_card()
    usb_path = find_usb_device()
    if not card or not usb_path:
        log("  ZG02 not found (is the PC side USB port connected? lsusb | grep 0499)")
        return 1
    log(f"  card {card[0]}: {card[1]}, USB ID {card[2]}")
    mi = module_info()
    log(f"  snd-usb-audio: {mi['file']}, srcversion {mi['srcversion']}")
    aliases = quirk_alias_settings()
    if card[2] != "0499:1516" or aliases:
        log(f"  quirk_alias is in use ({', '.join(aliases) or 'card USB ID ' + card[2]}). The fix matches the "
            "real USB ID 0499:1516; remove quirk_alias and reconnect the device.")
        return 1
    log("  quirk_alias: not used")
    formats = capture_formats(card[0])
    log(f"  capture formats: {' '.join(formats) or 'unknown'}")
    nodes = [os.path.join("/dev/snd", n) for n in os.listdir("/dev/snd")
             if re.fullmatch(rf"pcmC{card[0]}D\d+[cp]", n)]
    denied = [n for n in nodes if not os.access(n, os.R_OK | os.W_OK)]
    if denied:
        log(f"  No access to {', '.join(sorted(denied))}. Run the script from a desktop "
            "session, or add yourself to the audio group (sudo usermod -aG audio $USER) and "
            "log in again.")
        return 1

    if not args.yes:
        a = input("  The test plays a 1 kHz sine up to -6 dBFS. Lowered the headphone volume? "
                  "[y/N] ")
        if a.strip().lower() != "y":
            return 1

    stopped = []
    try:
        if args.stop_pipewire:
            stopped = stop_pipewire()
            log(f"  PipeWire stopped for the test: {' '.join(stopped)}" if stopped
                else "  PipeWire is not running for this user")
        log()
        log("== 2. Loopback through the streaming mix (1 kHz sine on Game front L/R)")
        results, retries = run_loopback(card, usb_path, outdir)
        log()
        log("== 3. Results (THD+N in dB, or '-' when the channel has no tone; "
            "header pattern ratio in brackets)")
        for order in ("capture-first", "playback-first"):
            log(f"  [{order}]")
            log("  level   " + "".join(f"| ch{c:<17}" for c in range(1, CAPTURE_CHANNELS + 1)))
            for lv in LEVELS:
                cells = []
                for r in results[(order, lv)]:
                    t = "-" if r["thdn"] is None else f"{r['thdn']:.1f}"
                    p = "  -" if r["pattern"] is None else f"{r['pattern']:.1f}x"
                    cells.append(f"| {t:>7} ({p:>6})   ")
                log(f"  {lv:>4}dB " + "".join(cells))
        fmt_verdict, fnotes = formats_verdict(formats)
        verdict, notes = loopback_verdict(results)
        log()
        log(f"  Capture formats: {fmt_verdict}")
        for n in fnotes:
            log(f"    {n}")
        if retries:
            log(f"  Recordings taken again after an isolated glitch: {retries}")
        log(f"  Loopback: {verdict}")
        for n in notes:
            log(f"    {n}")
        mic_verdict = None
        if args.mic:
            log()
            log("== 4. Microphone")
            card = find_card()
            mic_verdict, mnotes = run_mic(card, args.mic, outdir)
            log(f"  Microphone: {mic_verdict}")
            for n in mnotes:
                log(f"    {n}")
    except (RuntimeError, subprocess.CalledProcessError) as e:
        log(f"  ERROR: {e}")
        if "busy" in str(e).lower():
            log("  The device is in use by a sound server. Run with --stop-pipewire, or stop "
                "your sound server yourself.")
        return 1
    finally:
        if stopped:
            start_pipewire(stopped)
            log("  PipeWire started again")
        if not args.keep_wav:
            for f in os.listdir(outdir):
                if f.endswith(".wav"):
                    os.remove(os.path.join(outdir, f))

    log()
    log(f"Report: {os.path.join(outdir, 'report.txt')}")
    ok = fmt_verdict == "PASS" and verdict == "PASS" and mic_verdict in (None, "PASS")
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
