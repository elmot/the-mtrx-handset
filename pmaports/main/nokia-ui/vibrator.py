"""PM8909 Linux evdev force-feedback vibrator controller for nokia-ui."""

from __future__ import annotations

import asyncio
import ctypes
import fcntl
import glob
import os
import struct
import threading

VIBRATOR_BY_PATH = (
    "/dev/input/by-path/"
    "platform-200f000.spmi-platform-200f000.spmi:pmic@1:vibrator@c000-event"
)

_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, ioc_type: int, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ioc_type << 8) | nr


def _eviocgname(length: int) -> int:
    return _ioc(_IOC_READ, ord("E"), 0x06, length)


# struct input_event uses __kernel_ulong_t sec/usec -> 'L' matches both 32-bit armv7 and 64-bit
INPUT_EVENT_STRUCT = struct.Struct("LLHHi")
EV_FF = 0x15
FF_RUMBLE = 0x50


class _FFTrigger(ctypes.Structure):
    _fields_ = [("button", ctypes.c_uint16), ("interval", ctypes.c_uint16)]


class _FFReplay(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint16), ("delay", ctypes.c_uint16)]


class _FFEnvelope(ctypes.Structure):
    _fields_ = [
        ("attack_length", ctypes.c_uint16),
        ("attack_level", ctypes.c_uint16),
        ("fade_length", ctypes.c_uint16),
        ("fade_level", ctypes.c_uint16),
    ]


class _FFPeriodicEffect(ctypes.Structure):
    _fields_ = [
        ("waveform", ctypes.c_uint16),
        ("period", ctypes.c_uint16),
        ("magnitude", ctypes.c_int16),
        ("offset", ctypes.c_int16),
        ("phase", ctypes.c_uint16),
        ("envelope", _FFEnvelope),
        ("custom_len", ctypes.c_uint32),
        ("custom_data", ctypes.c_void_p),
    ]


class _FFRumbleEffect(ctypes.Structure):
    _fields_ = [
        ("strong_magnitude", ctypes.c_uint16),
        ("weak_magnitude", ctypes.c_uint16),
    ]


class _FFUnion(ctypes.Union):
    _fields_ = [
        ("periodic", _FFPeriodicEffect),
        ("rumble", _FFRumbleEffect),
    ]


class _FFEffect(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint16),
        ("id", ctypes.c_int16),
        ("direction", ctypes.c_uint16),
        ("trigger", _FFTrigger),
        ("replay", _FFReplay),
        ("u", _FFUnion),
    ]


EVIOCSFF = _ioc(_IOC_WRITE, ord("E"), 0x80, ctypes.sizeof(_FFEffect))
EVIOCRMFF = _ioc(_IOC_WRITE, ord("E"), 0x81, ctypes.sizeof(ctypes.c_int))

DEFAULT_RING_DURATION_MS = 600
DEFAULT_RING_MAGNITUDE = 0x5000


def magnitude_from_percent(power_percent: float) -> int:
    """Convert 0..100% power into Linux FF_RUMBLE uint16 magnitude (0..0xFFFF)."""
    clamped = max(0.0, min(100.0, float(power_percent)))
    return round(0xFFFF * clamped / 100.0)


def _read_evdev_name(fd: int) -> str:
    buf = bytearray(256)
    try:
        fcntl.ioctl(fd, _eviocgname(len(buf)), buf)
        return buf.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


class Vibrator:
    """Thread-safe controller for the PM8909 haptic vibrator."""

    def __init__(self, device_path: str | None = None) -> None:
        self._lock = threading.Lock()
        self._fd: int = -1
        self._effect_id: int = -1
        self._last_effect: tuple[int, int] | None = None
        self._generation: int = 0
        self._open_device(device_path)

    @property
    def available(self) -> bool:
        return self._fd >= 0

    def _open_device(self, device_path: str | None = None) -> None:
        candidates: list[str] = []
        if device_path:
            candidates.append(device_path)
        elif os.path.exists(VIBRATOR_BY_PATH):
            candidates.append(VIBRATOR_BY_PATH)
        else:
            for path in sorted(glob.glob("/dev/input/event*")):
                try:
                    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    name = _read_evdev_name(fd).lower()
                    os.close(fd)
                    if "vib" in name:
                        candidates.append(path)
                except OSError:
                    continue

        for path in candidates:
            try:
                fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
            except OSError:
                continue
            self._fd = fd
            if self._upload_effect_locked(
                DEFAULT_RING_DURATION_MS, DEFAULT_RING_MAGNITUDE
            ) >= 0:
                return
            os.close(fd)
            self._fd = -1
            self._effect_id = -1
            self._last_effect = None

    def _upload_effect_locked(self, duration_ms: int, magnitude: int) -> int:
        if self._fd < 0:
            return -1
        duration = max(1, min(0xFFFF, int(duration_ms)))
        mag = max(0, min(0xFFFF, int(magnitude)))
        if self._effect_id >= 0 and self._last_effect == (duration, mag):
            return self._effect_id

        eff = _FFEffect()
        eff.type = FF_RUMBLE
        eff.id = self._effect_id
        eff.replay.length = duration
        eff.replay.delay = 0
        eff.u.rumble.strong_magnitude = mag
        eff.u.rumble.weak_magnitude = mag
        try:
            fcntl.ioctl(self._fd, EVIOCSFF, eff)
        except OSError:
            return -1
        self._effect_id = eff.id
        self._last_effect = (duration, mag)
        return self._effect_id

    def _write_play_locked(self, value: int) -> None:
        if self._fd < 0 or self._effect_id < 0:
            return
        try:
            os.write(
                self._fd,
                INPUT_EVENT_STRUCT.pack(0, 0, EV_FF, self._effect_id, int(value)),
            )
        except OSError:
            pass

    def _start_pulse_locked(self, duration_ms: int, magnitude: int) -> bool:
        if self._upload_effect_locked(duration_ms, magnitude) < 0:
            return False
        self._write_play_locked(1)
        return True

    def pulse(
        self,
        duration_ms: int = DEFAULT_RING_DURATION_MS,
        power_percent: float | None = None,
        *,
        magnitude: int | None = None,
    ) -> None:
        """Play a single rumble pulse, preempting any active vibration pattern."""
        if power_percent is not None:
            mag = magnitude_from_percent(power_percent)
        elif magnitude is not None:
            mag = magnitude
        else:
            mag = DEFAULT_RING_MAGNITUDE

        with self._lock:
            self._generation += 1
            self._start_pulse_locked(duration_ms, mag)

    def stop(self) -> None:
        """Immediately stop vibration and preempt any active vibration pattern."""
        with self._lock:
            self._generation += 1
            self._write_play_locked(0)

    async def play_pattern(
        self,
        power_percent: float,
        on_ms: int,
        off_ms: int,
        loops: int,
    ) -> None:
        """Run a cancellable on/off vibration pattern on the caller's asyncio loop."""
        if loops <= 0 or on_ms <= 0:
            return
        mag = magnitude_from_percent(power_percent)
        with self._lock:
            self._generation += 1
            gen = self._generation

        try:
            for idx in range(loops):
                with self._lock:
                    if self._generation != gen:
                        return
                    self._start_pulse_locked(on_ms, mag)

                await asyncio.sleep(on_ms / 1000.0)

                with self._lock:
                    if self._generation != gen:
                        return
                    self._write_play_locked(0)

                if idx < loops - 1 and off_ms > 0:
                    await asyncio.sleep(off_ms / 1000.0)
        finally:
            with self._lock:
                if self._generation == gen:
                    self._write_play_locked(0)

    def close(self) -> None:
        with self._lock:
            self._generation += 1
            self._write_play_locked(0)
            if self._fd >= 0:
                if self._effect_id >= 0:
                    try:
                        fcntl.ioctl(
                            self._fd, EVIOCRMFF, ctypes.c_int(self._effect_id)
                        )
                    except OSError:
                        pass
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = -1
                self._effect_id = -1
                self._last_effect = None
