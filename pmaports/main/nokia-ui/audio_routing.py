from __future__ import annotations

import subprocess
from typing import Callable, Optional

PW_CARD = "alsa_card.platform-7702000.sound"
PW_DEFAULT_PROFILE = "HiFi (Mic1, Speaker)"
PW_HPH_PROFILE = "HiFi (Headphones, Mic1, Mic2)"
PW_DEFAULT_SINK = "alsa_output.platform-7702000.sound.HiFi__Speaker__sink"
PW_HPH_SINK = "alsa_output.platform-7702000.sound.HiFi__Headphones__sink"
PW_DEFAULT_SOURCE = "alsa_input.platform-7702000.sound.HiFi__Mic1__source"


class AudioRouter:
    """Routes audio output via nokia-bt-hfp and PipeWire/PulseAudio fallback."""

    def __init__(self, hfp_cmd: Optional[Callable[[str], str]] = None) -> None:
        self._hfp_cmd = hfp_cmd
        self._ring_routed = False
        self._saved_output: Optional[str] = None

    def _run_pactl(self, *args: str, timeout: float = 2.0) -> bool:
        try:
            res = subprocess.run(
                ["pactl", *args],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
            return res.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def set_card_profile(self, profile: str) -> bool:
        return self._run_pactl("set-card-profile", PW_CARD, profile)

    def set_default_sink(self, sink: str) -> bool:
        return self._run_pactl("set-default-sink", sink)

    def set_default_source(self, source: str) -> bool:
        return self._run_pactl("set-default-source", source)

    def route_output(self, mode: str) -> bool:
        mode_lower = mode.lower()
        if mode_lower not in ("earpiece", "speaker", "headphones"):
            mode_lower = "earpiece"
        if self._hfp_cmd is not None:
            reply = self._hfp_cmd(mode_lower)
            if reply.startswith("OK"):
                # nokia-bt-hfp updates ALSA mixers immediately if SCO is active
                # and sets PipeWire defaults only when SCO is idle.
                return True
        if mode_lower == "headphones":
            ok_prof = self.set_card_profile(PW_HPH_PROFILE)
            ok_sink = self.set_default_sink(PW_HPH_SINK)
        else:
            ok_prof = self.set_card_profile(PW_DEFAULT_PROFILE)
            ok_sink = self.set_default_sink(PW_DEFAULT_SINK)
        ok_src = self.set_default_source(PW_DEFAULT_SOURCE)
        return ok_prof and ok_sink and ok_src

    def on_incoming_call(self, current_output: str) -> None:
        out = current_output.lower()
        if out == "headphones" or self._ring_routed:
            return
        self._saved_output = out or "earpiece"
        self._ring_routed = True
        self.route_output("speaker")

    def restore_after_ring(self, current_output: str = "") -> None:
        if not self._ring_routed:
            return
        self._ring_routed = False
        saved = self._saved_output
        self._saved_output = None
        if current_output.lower() == "headphones":
            return
        if saved:
            self.route_output(saved)
