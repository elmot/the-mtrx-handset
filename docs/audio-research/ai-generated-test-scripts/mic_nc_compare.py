#!/usr/bin/env python3
"""Record and compare microphone noise-cancellation approaches on nokia-argon.

Run directly on the phone (Nokia 8110 4G / postmarketOS) with Python 3 stdlib:
    python3 mic_nc_compare.py --duration 8

Or re-process an existing raw stereo WAV (ch0=AMIC1, ch1=AMIC3):
    python3 mic_nc_compare.py --input /tmp/mic_nc_compare_.../00_raw_stereo_amic1_amic3.wav

Produces mono 16-bit WAV files in /tmp/mic_nc_compare_<timestamp>/ for each
approach so you can listen and compare them on the exact same audio take:
  01_raw_amic1_no_nc.wav           - Raw AMIC1 (bottom slider), no cancellation
  02_raw_amic3_no_nc.wav           - Raw AMIC3 (top/rear), no cancellation (stock KaiOS mic)
  03_current_nlms_speex.wav        - Current alsa_bridge.c (NLMS + Speex -18 dB)
  04_current_nlms_only.wav         - Current NLMS only (no Speex)
  05_speex_only_amic1_gentle.wav   - Single-mic AMIC1 + gentle Speex (-10 dB)
  06_speex_only_amic3_gentle.wav   - Single-mic AMIC3 + gentle Speex (-10 dB)
  07_highpass_soft_gate_amic1.wav  - 100 Hz HPF + soft downward expander on AMIC1
  08_dual_mic_coherence_gate.wav   - Dual-mic ratio soft gate (no subtraction)
  09_wiener_spectral_sub_amic1.wav - Gentle FFT Wiener / spectral subtraction on AMIC1
  10_tuned_nlms_speex.wav          - Tuned NLMS (low initial bg_ratio) + gentle Speex (-10 dB)
"""

from __future__ import annotations

import argparse
import array
import cmath
import ctypes
import ctypes.util
import math
import os
import shutil
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Callable, List, Optional, Sequence, Tuple

FRAME_SAMPLES_8K = 160  # 20 ms @ 8000 Hz (matches alsa_bridge.c)
NLMS_TAPS = 64

# SpeexDSP <speex/speex_preprocess.h> ctl constants
SPEEX_PREPROCESS_SET_DENOISE = 0
SPEEX_PREPROCESS_SET_AGC = 2
SPEEX_PREPROCESS_SET_NOISE_SUPPRESS = 18


def clamp_i16(val: float) -> int:
    if val >= 32767.0:
        return 32767
    if val <= -32768.0:
        return -32768
    return int(round(val))


def run_cmd(cmd: Sequence[str], check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=check,
    )


class PulseSuspendGuard:
    """Suspend PulseAudio/PipeWire sources and sinks during direct ALSA capture."""

    def __init__(self) -> None:
        self._active = False
        self._sources: List[str] = []
        self._sinks: List[str] = []
        self._env = os.environ.copy()
        if "XDG_RUNTIME_DIR" not in self._env:
            self._env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"

    def _pactl(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["pactl", *args],
            env=self._env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
            check=False,
        )

    def __enter__(self) -> "PulseSuspendGuard":
        if not shutil.which("pactl"):
            return self
        # Avoid autospawning PulseAudio if no audio daemon is currently running.
        has_daemon = False
        for proc in ("pulseaudio", "pipewire-pulse"):
            if run_cmd(["pgrep", "-x", proc]).returncode == 0:
                has_daemon = True
                break
        if not has_daemon:
            return self

        self._active = True
        res_src = self._pactl("list", "short", "sources")
        if res_src.returncode == 0:
            for line in res_src.stdout.splitlines():
                parts = line.split()
                if parts:
                    self._sources.append(parts[0])
                    self._pactl("suspend-source", parts[0], "1")

        res_sink = self._pactl("list", "short", "sinks")
        if res_sink.returncode == 0:
            for line in res_sink.stdout.splitlines():
                parts = line.split()
                if parts:
                    self._sinks.append(parts[0])
                    self._pactl("suspend-sink", parts[0], "1")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._active:
            return
        for src in self._sources:
            self._pactl("suspend-source", src, "0")
        for sink in self._sinks:
            self._pactl("suspend-sink", sink, "0")


def configure_dual_mic_mixers(card: int, tx_vol: int, adc_vol: int) -> None:
    """Configure ALSA mixers for simultaneous AMIC1 (ch0) + AMIC3 (ch1) capture."""
    controls = [
        ("MultiMedia2 Mixer TERT_MI2S_TX", "1"),
        ("CIC1 MUX", "AMIC"),
        ("DEC1 MUX", "ADC1"),
        ("ADC1 Volume", str(adc_vol)),
        ("TX1 HPF Switch", "1"),
        ("TX1 Digital Volume", str(tx_vol)),
        ("CIC2 MUX", "AMIC"),
        ("ADC2 MUX", "INP3"),
        ("DEC2 MUX", "ADC2"),
        ("ADC2 Volume", str(adc_vol)),
        ("TX2 HPF Switch", "1"),
        ("TX2 Digital Volume", str(tx_vol)),
    ]
    for name, val in controls:
        res = run_cmd(["amixer", "-c", str(card), "cset", f"name={name}", val])
        if res.returncode != 0:
            print(
                f"Warning: failed to set mixer '{name}'='{val}': {res.stderr.strip()}",
                file=sys.stderr,
            )


def reset_mic_mixers(card: int) -> None:
    for name, val in (
        ("MultiMedia2 Mixer TERT_MI2S_TX", "0"),
        ("DEC1 MUX", "ZERO"),
        ("DEC2 MUX", "ZERO"),
    ):
        run_cmd(["amixer", "-c", str(card), "cset", f"name={name}", val])


def record_stereo_wav(
    out_wav: Path,
    device: str,
    rate: int,
    duration: int,
    card: int,
    tx_vol: int,
    adc_vol: int,
) -> None:
    """Record stereo S16_LE (ch0=AMIC1, ch1=AMIC3) using arecord."""
    with PulseSuspendGuard():
        configure_dual_mic_mixers(card=card, tx_vol=tx_vol, adc_vol=adc_vol)
        try:
            print(f"Recording {duration}s stereo (AMIC1 + AMIC3) at {rate} Hz from {device}...")
            print("Speak normally, pause briefly, and make some background noise for comparison.")
            cmd = [
                "arecord",
                "-D",
                device,
                "-r",
                str(rate),
                "-c",
                "2",
                "-f",
                "S16_LE",
                "-d",
                str(duration),
                str(out_wav),
            ]
            res = subprocess.run(cmd, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"arecord failed with exit code {res.returncode}")
        finally:
            reset_mic_mixers(card=card)


def load_stereo_wav(path: Path) -> Tuple[int, List[int], List[int]]:
    """Return (sample_rate, ch0_amic1, ch1_amic3)."""
    with wave.open(str(path), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        rate = wf.getframerate()
        nframes = wf.getnframes()
        if channels != 2 or sampwidth != 2:
            raise ValueError(
                f"Expected 2-channel 16-bit PCM WAV, got {channels}ch {sampwidth * 8}-bit"
            )
        raw = wf.readframes(nframes)
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    ch0 = list(samples[0::2])
    ch1 = list(samples[1::2])
    return rate, ch0, ch1


def save_mono_wav(path: Path, rate: int, samples: Sequence[int]) -> None:
    arr = array.array("h", (clamp_i16(s) for s in samples))
    if sys.byteorder != "little":
        arr.byteswap()
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(arr.tobytes())


def analyze_signal(samples: Sequence[int]) -> Tuple[float, float, int]:
    """Return (peak_dbfs, rms_dbfs, clipped_samples)."""
    if not samples:
        return -120.0, -120.0, 0
    peak = 0
    sum_sq = 0.0
    clips = 0
    for s in samples:
        a = abs(s)
        if a > peak:
            peak = a
        if s >= 32767 or s <= -32768:
            clips += 1
        sum_sq += float(s) * float(s)
    rms = math.sqrt(sum_sq / len(samples))
    peak_db = 20.0 * math.log10(peak / 32768.0) if peak > 0 else -120.0
    rms_db = 20.0 * math.log10(rms / 32768.0) if rms > 0 else -120.0
    return peak_db, rms_db, clips


class SpeexPreprocessor:
    """Thin ctypes wrapper around libspeexdsp's SpeexPreprocessState."""

    def __init__(self, frame_size: int, sample_rate: int, noise_suppress_db: int) -> None:
        lib_path = self._find_library()
        if not lib_path:
            raise RuntimeError("libspeexdsp.so.1 not found")
        self._lib = ctypes.CDLL(lib_path)

        self._lib.speex_preprocess_state_init.argtypes = [ctypes.c_int, ctypes.c_int]
        self._lib.speex_preprocess_state_init.restype = ctypes.c_void_p

        self._lib.speex_preprocess_state_destroy.argtypes = [ctypes.c_void_p]
        self._lib.speex_preprocess_state_destroy.restype = None

        self._lib.speex_preprocess_ctl.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        self._lib.speex_preprocess_ctl.restype = ctypes.c_int

        self._lib.speex_preprocess_run.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int16),
        ]
        self._lib.speex_preprocess_run.restype = ctypes.c_int

        self.frame_size = frame_size
        self._state = self._lib.speex_preprocess_state_init(frame_size, sample_rate)
        if not self._state:
            raise RuntimeError("speex_preprocess_state_init failed")

        val_on = ctypes.c_int32(1)
        val_off = ctypes.c_int32(0)
        ns_db = ctypes.c_int32(noise_suppress_db)
        self._lib.speex_preprocess_ctl(
            self._state, SPEEX_PREPROCESS_SET_DENOISE, ctypes.byref(val_on)
        )
        self._lib.speex_preprocess_ctl(
            self._state, SPEEX_PREPROCESS_SET_NOISE_SUPPRESS, ctypes.byref(ns_db)
        )
        self._lib.speex_preprocess_ctl(
            self._state, SPEEX_PREPROCESS_SET_AGC, ctypes.byref(val_off)
        )

    @staticmethod
    def _find_library() -> Optional[str]:
        found = ctypes.util.find_library("speexdsp")
        if found:
            return found
        for candidate in (
            "/usr/lib/libspeexdsp.so.1",
            "/usr/lib/libspeexdsp.so",
            "/lib/libspeexdsp.so.1",
        ):
            if os.path.exists(candidate):
                return candidate
        return None

    def process(self, samples: Sequence[int]) -> List[int]:
        out: List[int] = []
        buf = (ctypes.c_int16 * self.frame_size)()
        n = len(samples)
        for off in range(0, n, self.frame_size):
            chunk = samples[off : off + self.frame_size]
            chunk_len = len(chunk)
            for i in range(chunk_len):
                buf[i] = chunk[i]
            for i in range(chunk_len, self.frame_size):
                buf[i] = 0
            self._lib.speex_preprocess_run(self._state, buf)
            for i in range(chunk_len):
                out.append(int(buf[i]))
        return out

    def close(self) -> None:
        if getattr(self, "_state", None):
            self._lib.speex_preprocess_state_destroy(self._state)
            self._state = None

    def __enter__(self) -> "SpeexPreprocessor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def run_nlms(
    pri: Sequence[int],
    ref: Sequence[int],
    frame_samples: int,
    init_bg_ratio_sq: float = 49.0,
    adapt_mult: float = 1.8225,
    step_gain: float = 0.08,
    reg: float = 500000.0,
) -> List[int]:
    """Port of dual_mic_nc_process() from pmaports/main/nokia-bt-hfp/alsa_bridge.c."""
    nlms_w = [0.0] * NLMS_TAPS
    nlms_hist = [0.0] * (NLMS_TAPS * 2)
    nlms_pos = 0
    nlms_norm = 0.0
    bg_ratio_sq = init_bg_ratio_sq
    mask = NLMS_TAPS - 1
    out: List[int] = [0] * len(pri)

    for off in range(0, len(pri), frame_samples):
        end = min(off + frame_samples, len(pri))
        flen = end - off
        sum_pri = 0.0
        sum_ref = 0.0
        for i in range(off, end):
            p = float(pri[i])
            r = float(ref[i])
            sum_pri += p * p
            sum_ref += r * r

        adapt = False
        if sum_ref >= 4.0 * flen:
            ratio_sq = sum_pri / sum_ref
            if ratio_sq < bg_ratio_sq * 1.96:
                bg_ratio_sq = 0.98 * bg_ratio_sq + 0.02 * ratio_sq
            adapt = ratio_sq <= bg_ratio_sq * adapt_mult

        for i in range(off, end):
            nlms_pos = (nlms_pos - 1) & mask
            x = float(ref[i])
            oldest = nlms_hist[nlms_pos]
            nlms_hist[nlms_pos] = x
            nlms_hist[nlms_pos + NLMS_TAPS] = x
            nlms_norm += x * x - oldest * oldest
            if nlms_norm < 0.0:
                nlms_norm = 0.0

            est = 0.0
            for k in range(NLMS_TAPS):
                est += nlms_w[k] * nlms_hist[nlms_pos + k]
            err = float(pri[i]) - est

            if adapt:
                step = step_gain * err / (reg + nlms_norm)
                for k in range(NLMS_TAPS):
                    w = nlms_w[k] + step * nlms_hist[nlms_pos + k]
                    if w > 12.0:
                        w = 12.0
                    elif w < -12.0:
                        w = -12.0
                    nlms_w[k] = w

            out[i] = clamp_i16(err)

        nlms_norm = sum(
            nlms_hist[nlms_pos + k] * nlms_hist[nlms_pos + k] for k in range(NLMS_TAPS)
        )

    return out


def biquad_highpass(samples: Sequence[int], rate: int, cutoff_hz: float = 100.0) -> List[float]:
    """2nd-order Butterworth high-pass filter."""
    w0 = 2.0 * math.pi * cutoff_hz / rate
    cos_w0 = math.cos(w0)
    alpha = math.sin(w0) / math.sqrt(2.0)

    b0 = (1.0 + cos_w0) / 2.0
    b1 = -(1.0 + cos_w0)
    b2 = (1.0 + cos_w0) / 2.0
    a0 = 1.0 + alpha
    a1 = -2.0 * cos_w0
    a2 = 1.0 - alpha

    b0 /= a0
    b1 /= a0
    b2 /= a0
    a1 /= a0
    a2 /= a0

    x1 = x2 = y1 = y2 = 0.0
    out: List[float] = [0.0] * len(samples)
    for i, s in enumerate(samples):
        x0 = float(s)
        y0 = b0 * x0 + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1 = x1, x0
        y2, y1 = y1, y0
        out[i] = y0
    return out


def approach_hpf_soft_gate(samples: Sequence[int], rate: int) -> List[int]:
    """100 Hz HPF + adaptive soft downward expander (no aggressive gating)."""
    hp = biquad_highpass(samples, rate, cutoff_hz=100.0)
    frame_len = max(1, int(rate * 0.02))  # 20 ms
    # Estimate noise floor from quietest 15% of frames
    frame_rms: List[float] = []
    for off in range(0, len(hp), frame_len):
        seg = hp[off : off + frame_len]
        rms = math.sqrt(sum(v * v for v in seg) / len(seg))
        frame_rms.append(rms)
    sorted_rms = sorted(frame_rms)
    noise_floor = sorted_rms[max(0, int(0.15 * len(sorted_rms)))]
    thresh = max(noise_floor * 2.0, 40.0)

    gain = 1.0
    out: List[int] = [0] * len(hp)
    for idx, off in enumerate(range(0, len(hp), frame_len)):
        rms = frame_rms[idx]
        if rms >= thresh:
            target = 1.0
        else:
            # Soft knee down to -10 dB (0.316) so normal quiet sounds stay audible
            ratio = rms / thresh
            target = 0.316 + 0.684 * (ratio * ratio)
        # Fast attack, smooth release
        alpha = 0.5 if target > gain else 0.15
        gain = (1.0 - alpha) * gain + alpha * target
        for i in range(off, min(off + frame_len, len(hp))):
            out[i] = clamp_i16(hp[i] * gain)
    return out


def approach_dual_mic_coherence_gate(
    pri: Sequence[int], ref: Sequence[int], rate: int
) -> List[int]:
    """Dual-mic soft gate using AMIC1/AMIC3 energy ratio without subtracting speech.

    Unlike NLMS subtraction, this never cancels normal sounds that reach both mics.
    Instead, it gently attenuates (up to -10 dB) only during quiet ambient frames
    where AMIC1 is not dominant over AMIC3.
    """
    hp_pri = biquad_highpass(pri, rate, cutoff_hz=80.0)
    hp_ref = biquad_highpass(ref, rate, cutoff_hz=80.0)
    frame_len = max(1, int(rate * 0.02))

    # Estimate baseline noise floor on primary mic
    pri_rms_list: List[float] = []
    ref_rms_list: List[float] = []
    for off in range(0, len(hp_pri), frame_len):
        sp = hp_pri[off : off + frame_len]
        sr = hp_ref[off : off + frame_len]
        pri_rms_list.append(math.sqrt(sum(v * v for v in sp) / len(sp)))
        ref_rms_list.append(math.sqrt(sum(v * v for v in sr) / len(sr)))

    noise_floor = sorted(pri_rms_list)[max(0, int(0.15 * len(pri_rms_list)))]
    loud_thresh = max(noise_floor * 3.5, 120.0)

    gain = 1.0
    out: List[int] = [0] * len(hp_pri)
    for idx, off in enumerate(range(0, len(hp_pri), frame_len)):
        p_rms = pri_rms_list[idx]
        r_rms = ref_rms_list[idx] + 1e-6
        ratio = p_rms / r_rms
        # Pass cleanly if primary is clearly louder than ref OR signal is above noise floor
        if p_rms > loud_thresh or ratio > 1.35:
            target = 1.0
        else:
            # Gentle attenuation (-9 dB max) for low-level ambient noise
            target = 0.35 + 0.65 * min(1.0, p_rms / loud_thresh)
        alpha = 0.55 if target > gain else 0.15
        gain = (1.0 - alpha) * gain + alpha * target
        for i in range(off, min(off + frame_len, len(hp_pri))):
            out[i] = clamp_i16(hp_pri[i] * gain)
    return out


def _fft(buf: List[complex]) -> List[complex]:
    """Iterative radix-2 Cooley-Tukey FFT (len(buf) must be power of 2)."""
    n = len(buf)
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            buf[i], buf[j] = buf[j], buf[i]
    length = 2
    while length <= n:
        ang = -2.0 * math.pi / length
        wlen = complex(math.cos(ang), math.sin(ang))
        half = length >> 1
        for i in range(0, n, length):
            w = 1.0 + 0j
            for k in range(half):
                u = buf[i + k]
                v = buf[i + k + half] * w
                buf[i + k] = u + v
                buf[i + k + half] = u - v
                w *= wlen
        length <<= 1
    return buf


def _ifft(buf: List[complex]) -> List[complex]:
    conj = [x.conjugate() for x in buf]
    res = _fft(conj)
    inv_n = 1.0 / len(buf)
    return [x.conjugate() * inv_n for x in res]


def approach_wiener_spectral_sub(samples: Sequence[int], rate: int) -> List[int]:
    """Gentle overlap-add Wiener / spectral subtraction with -12 dB spectral floor."""
    hp = biquad_highpass(samples, rate, cutoff_hz=80.0)
    n_fft = 256 if rate <= 16000 else 512
    hop = n_fft // 2
    win = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / n_fft)) for i in range(n_fft)]

    # Pad input
    padded = [0.0] * hop + hp + [0.0] * n_fft
    frames: List[List[complex]] = []
    mags_sq: List[List[float]] = []

    for off in range(0, len(padded) - n_fft + 1, hop):
        buf = [complex(padded[off + i] * win[i], 0.0) for i in range(n_fft)]
        spec = _fft(buf)
        frames.append(spec)
        mags_sq.append([c.real * c.real + c.imag * c.imag for c in spec])

    if not frames:
        return list(samples)

    # Estimate per-bin noise power from the 15th percentile across frames
    noise_psd = [0.0] * n_fft
    pct_idx = max(0, int(0.15 * len(mags_sq)))
    for b in range(n_fft):
        col = sorted(m[b] for m in mags_sq)
        noise_psd[b] = col[pct_idx]

    gain_floor = 0.25  # -12 dB max attenuation per bin preserves natural sound
    prev_gain = [1.0] * n_fft
    out_buf = [0.0] * (len(padded) + n_fft)

    for f_idx, spec in enumerate(frames):
        p_sq = mags_sq[f_idx]
        filtered = [0j] * n_fft
        for b in range(n_fft):
            # Over-subtraction factor 1.2 (gentle)
            snr_post = p_sq[b] / (noise_psd[b] * 1.2 + 1e-9)
            g = max(gain_floor, 1.0 - (1.0 / max(snr_post, 1.0)))
            # Smooth gain across frames to avoid musical noise
            g_smooth = 0.6 * prev_gain[b] + 0.4 * g
            prev_gain[b] = g_smooth
            filtered[b] = spec[b] * g_smooth

        time_frame = _ifft(filtered)
        off = f_idx * hop
        for i in range(n_fft):
            # Synthesis window with Hann OLA normalization (sum of win^2 at 50% = 0.75)
            out_buf[off + i] += time_frame[i].real * win[i] / 0.75

    start = hop
    return [clamp_i16(out_buf[start + i]) for i in range(len(samples))]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Record & compare mic noise-cancellation approaches on nokia-argon."
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=8,
        help="Recording duration in seconds (default: 8)",
    )
    parser.add_argument(
        "--rate",
        type=int,
        default=8000,
        help="Sample rate in Hz (default: 8000, matching HFP/alsa_bridge.c)",
    )
    parser.add_argument(
        "--device",
        default="plughw:0,1",
        help="ALSA capture device (default: plughw:0,1)",
    )
    parser.add_argument("--card", type=int, default=0, help="ALSA card index (default: 0)")
    parser.add_argument(
        "--tx-vol",
        type=int,
        default=84,
        help="TX1/TX2 Digital Volume (default: 84)",
    )
    parser.add_argument(
        "--adc-vol",
        type=int,
        default=6,
        help="ADC1/ADC2 Volume (default: 6)",
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=None,
        help="Skip recording and re-process an existing stereo WAV (ch0=AMIC1, ch1=AMIC3)",
    )
    parser.add_argument(
        "--outdir",
        type=Path,
        default=None,
        help="Output directory (default: /tmp/mic_nc_compare_<timestamp>)",
    )
    args = parser.parse_args()

    ts = time.strftime("%Y%m%d_%H%M%S")
    outdir = args.outdir or Path(f"/tmp/mic_nc_compare_{ts}")
    outdir.mkdir(parents=True, exist_ok=True)

    raw_stereo = outdir / "00_raw_stereo_amic1_amic3.wav"
    if args.input is not None:
        if not args.input.exists():
            print(f"Error: input file not found: {args.input}", file=sys.stderr)
            return 1
        if args.input.resolve() != raw_stereo.resolve():
            shutil.copy2(args.input, raw_stereo)
        print(f"Using existing stereo recording: {args.input}")
    else:
        record_stereo_wav(
            out_wav=raw_stereo,
            device=args.device,
            rate=args.rate,
            duration=args.duration,
            card=args.card,
            tx_vol=args.tx_vol,
            adc_vol=args.adc_vol,
        )

    rate, amic1, amic3 = load_stereo_wav(raw_stereo)
    frame_samples = max(1, int(rate * 0.02))  # 20 ms

    approaches: List[Tuple[str, str, Callable[[], List[int]]]] = [
        ("01_raw_amic1_no_nc.wav", "No NC: Raw AMIC1 (bottom slider)", lambda: amic1),
        ("02_raw_amic3_no_nc.wav", "No NC: Raw AMIC3 (top/rear, KaiOS)", lambda: amic3),
        (
            "04_current_nlms_only.wav",
            "Current NLMS only (no Speex)",
            lambda: run_nlms(amic1, amic3, frame_samples),
        ),
        (
            "07_highpass_soft_gate_amic1.wav",
            "100Hz HPF + soft gate (AMIC1)",
            lambda: approach_hpf_soft_gate(amic1, rate),
        ),
        (
            "08_dual_mic_coherence_gate.wav",
            "Dual-mic ratio soft gate (no sub)",
            lambda: approach_dual_mic_coherence_gate(amic1, amic3, rate),
        ),
        (
            "09_wiener_spectral_sub_amic1.wav",
            "Gentle Wiener spectral sub (AMIC1)",
            lambda: approach_wiener_spectral_sub(amic1, rate),
        ),
    ]

    # Add libspeexdsp-based approaches if libspeexdsp.so.1 is available on the phone
    speex_available = SpeexPreprocessor._find_library() is not None
    if speex_available:
        def _current_nlms_speex() -> List[int]:
            nlms_out = run_nlms(amic1, amic3, frame_samples)
            with SpeexPreprocessor(frame_samples, rate, -18) as sp:
                return sp.process(nlms_out)

        def _speex_amic1() -> List[int]:
            with SpeexPreprocessor(frame_samples, rate, -10) as sp:
                return sp.process(amic1)

        def _speex_amic3() -> List[int]:
            with SpeexPreprocessor(frame_samples, rate, -10) as sp:
                return sp.process(amic3)

        def _tuned_nlms_speex() -> List[int]:
            nlms_out = run_nlms(
                amic1,
                amic3,
                frame_samples,
                init_bg_ratio_sq=1.5,
                adapt_mult=1.35,
                step_gain=0.04,
            )
            with SpeexPreprocessor(frame_samples, rate, -10) as sp:
                return sp.process(nlms_out)

        approaches.extend(
            [
                (
                    "03_current_nlms_speex.wav",
                    "Current alsa_bridge (NLMS+Speex -18dB)",
                    _current_nlms_speex,
                ),
                (
                    "05_speex_only_amic1_gentle.wav",
                    "Single-mic AMIC1 + Speex (-10dB)",
                    _speex_amic1,
                ),
                (
                    "06_speex_only_amic3_gentle.wav",
                    "Single-mic AMIC3 + Speex (-10dB)",
                    _speex_amic3,
                ),
                (
                    "10_tuned_nlms_speex.wav",
                    "Tuned NLMS + gentle Speex (-10dB)",
                    _tuned_nlms_speex,
                ),
            ]
        )
    else:
        print(
            "Note: libspeexdsp.so.1 not found; skipping Speex-based approaches (03, 05, 06, 10).",
            file=sys.stderr,
        )

    approaches.sort(key=lambda item: item[0])

    print(f"\nProcessing {len(amic1)} samples ({len(amic1) / rate:.2f}s @ {rate} Hz) -> {outdir}\n")
    print(f"{'File':<34} {'Peak':>8} {'RMS':>8} {'Clips':>6} {'Time':>7}  Description")
    print("-" * 105)

    for fname, desc, fn in approaches:
        t0 = time.monotonic()
        processed = fn()
        dt = time.monotonic() - t0
        out_path = outdir / fname
        save_mono_wav(out_path, rate, processed)
        peak_db, rms_db, clips = analyze_signal(processed)
        print(
            f"{fname:<34} {peak_db:>6.1f}dB {rms_db:>6.1f}dB {clips:>6d} {dt:>6.2f}s  {desc}"
        )

    print(f"\nDone! Files saved in: {outdir}")
    print("Tip: copy them off the phone with scp or play them with aplay -D plughw:0,0 <file.wav>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
