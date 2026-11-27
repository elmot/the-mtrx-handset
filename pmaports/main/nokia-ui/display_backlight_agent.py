"""Display and keypad backlight control agent reacting to UI and call events."""

from __future__ import annotations

import os
import queue
import threading

BACKLIGHT_BRIGHTNESS_PATH = "/sys/class/backlight/backlight/brightness"
BACKLIGHT_MAX_PATH = "/sys/class/backlight/backlight/max_brightness"
KBD_LED_PATH = "/sys/class/leds/white:kbd_backlight/brightness"
DEFAULT_BACKLIGHT_LEVEL = 14
INACTIVITY_TIMEOUT_SEC = 20.0


class DisplayBacklightAgent:
    """Manages LCD panel brightness, keypad LED, and inactivity sleep/wake."""

    def __init__(
        self,
        out_queue: queue.SimpleQueue[tuple[str, object]] | None = None,
        *,
        brightness_path: str = BACKLIGHT_BRIGHTNESS_PATH,
        max_brightness_path: str = BACKLIGHT_MAX_PATH,
        kbd_led_path: str = KBD_LED_PATH,
        default_level: int = DEFAULT_BACKLIGHT_LEVEL,
        inactivity_timeout_sec: float = INACTIVITY_TIMEOUT_SEC,
    ) -> None:
        self.out_queue = out_queue
        self._brightness_path = brightness_path
        self._max_brightness_path = max_brightness_path
        self._kbd_led_path = kbd_led_path
        self._inactivity_timeout_sec = inactivity_timeout_sec

        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._timer_token: int = 0

        self.available = os.path.exists(self._brightness_path)
        self.active_level = default_level
        self.is_on = True
        self.kbd_is_on = False
        self.slider_open = True
        self.call_state = "idle"
        self.pairing_active = False

        if self.available:
            max_val = self._read_int(self._max_brightness_path)
            cur_val = self._read_int(self._brightness_path)
            if cur_val and cur_val > 0:
                self.active_level = cur_val
            if max_val and self.active_level > max_val:
                self.active_level = max_val

    @staticmethod
    def _read_int(path: str) -> int | None:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def _write_lcd_locked(self, on: bool) -> None:
        self.is_on = on
        if not self.available:
            return
        level = self.active_level if on else 0
        try:
            with open(self._brightness_path, "w", encoding="utf-8") as f:
                f.write(f"{level}\n")
        except OSError:
            pass

    def _write_kbd_locked(self, on: bool) -> None:
        self.kbd_is_on = on
        try:
            with open(self._kbd_led_path, "w", encoding="utf-8") as f:
                f.write("1\n" if on else "0\n")
        except OSError:
            pass

    def _cancel_timer_locked(self) -> None:
        self._timer_token += 1
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _can_auto_sleep_locked(self) -> bool:
        return (
            not self.slider_open
            and self.call_state == "idle"
            and not self.pairing_active
        )

    def _schedule_inactivity_locked(self) -> None:
        self._cancel_timer_locked()
        if not self._can_auto_sleep_locked() or not self.is_on:
            return
        token = self._timer_token
        timer = threading.Timer(
            self._inactivity_timeout_sec, self._on_timer_fired, args=(token,)
        )
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _on_timer_fired(self, token: int) -> None:
        with self._lock:
            if token != self._timer_token or not self._can_auto_sleep_locked():
                return
            self._timer = None
            if self.out_queue is None:
                self._write_lcd_locked(False)
                return
        self.out_queue.put(("BacklightTimeout", token))

    def set_on(self, on: bool) -> None:
        with self._lock:
            self._cancel_timer_locked()
            self._write_lcd_locked(on)
            if on:
                self._schedule_inactivity_locked()

    def set_kbd_backlight(self, on: bool) -> None:
        with self._lock:
            self._write_kbd_locked(on)

    def wake(self) -> None:
        """Turn LCD backlight on and re-arm inactivity timer if applicable."""
        with self._lock:
            self._write_lcd_locked(True)
            self._schedule_inactivity_locked()

    def sleep(self) -> None:
        """Cancel pending inactivity timer and turn LCD backlight off."""
        with self._lock:
            self._cancel_timer_locked()
            self._write_lcd_locked(False)

    def on_ui_activity(self, *, screen_asleep: bool = False) -> bool:
        """Handle user input; wakes LCD if sleeping and returns True if wake consumed input."""
        with self._lock:
            was_sleeping = (not self.is_on) or screen_asleep
            self._write_lcd_locked(True)
            self._schedule_inactivity_locked()
            return was_sleeping

    def on_slider_changed(self, is_open: bool) -> None:
        """Update keypad LED and LCD sleep/wake state when hardware slider moves."""
        with self._lock:
            self.slider_open = is_open
            self._write_kbd_locked(is_open)
            if is_open:
                self._cancel_timer_locked()
                self._write_lcd_locked(True)
            else:
                self._schedule_inactivity_locked()

    def on_call_state(self, state: str) -> None:
        """Wake display on incoming/active calls and suppress inactivity timeout."""
        with self._lock:
            self.call_state = state
            if state in ("incoming", "active"):
                self._cancel_timer_locked()
                self._write_lcd_locked(True)
            else:
                self._schedule_inactivity_locked()

    def on_call_ended_start(self) -> None:
        """Keep display awake for the brief post-call hold banner."""
        with self._lock:
            self.call_state = "ending"
            self._cancel_timer_locked()
            self._write_lcd_locked(True)

    def on_call_ended_finish(self) -> bool:
        """Finish post-call hold; sleeps immediately if slider is closed (returns True)."""
        with self._lock:
            self.call_state = "idle"
            if self.slider_open:
                self._cancel_timer_locked()
                self._write_lcd_locked(True)
                return False
            self._cancel_timer_locked()
            self._write_lcd_locked(False)
            return True

    def on_pairing_state(self, active: bool) -> None:
        """Keep display awake while Bluetooth pairing discovery is active."""
        with self._lock:
            self.pairing_active = active
            if active:
                self._cancel_timer_locked()
                self._write_lcd_locked(True)
            else:
                self._schedule_inactivity_locked()

    def handle_timeout(self, token: int) -> bool:
        """Finalize an inactivity timeout on the UI thread; returns True if display slept."""
        with self._lock:
            if token != self._timer_token or not self._can_auto_sleep_locked():
                return False
            self._write_lcd_locked(False)
            return True

    def stop(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
