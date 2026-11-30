# C Code Review: `nokia-bt-hfp`

**Files reviewed:** [nokia_bt_hfp.c](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c) (1121 lines), [alsa_bridge.c](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c) (1088 lines), [alsa_bridge.h](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.h), [Makefile](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/Makefile). I also looked at the D-Bus policy and initd files where they affect the C code.

**Overall:** The code is clean and consistent. It uses kernel style throughout, bounds strings with `snprintf`, and table-drives its mixer and command handling. The fd and watch lifecycles are careful. Most of the risk is at the **trust boundaries**: the remote Bluetooth peer, D-Bus callers and the local control socket. The rest is **real-time audio robustness**.

Severity: 🔴 High · 🟠 Medium · 🟡 Low / nit

---

## 1. *FIXED:* Security and trust boundaries

### 🔴 1.1 Any SCO connection is accepted and gets the microphone
[on_sco_accept / attach_sco_fd](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L520-L555)

The listener accepts eSCO from **any** bdaddr and calls `alsa_bridge_start()` right away. It doesn't check that:
- an RFCOMM/SLC is up (`rfcomm_fd >= 0 && slc_ready`), or
- the SCO peer matches `app->peer_addr`.

A nearby device with only an ACL link could open SCO and receive live mic audio. Raw SCO sockets don't enforce a security level the way RFCOMM does. Opening SCO also suspends the PipeWire card, which works as a DoS.

**Fix:** Compare `peer.sco_bdaddr` (reversed) against `peer_addr`, and require `slc_ready`. If either check fails, `close(cfd)` and return. Ideally also use `BT_DEFER_SETUP` so a rejected link is never fully set up.

### 🟠 1.2 Profile registered without authentication
[register_bluez_profile L680-L681](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L680-L681)

`RequireAuthentication=FALSE` and `RequireAuthorization=FALSE` lower the RFCOMM security level. An unpaired device can then open the HFP channel and drive the AT state machine. That includes triggering the hook script and, together with 1.1, opening audio. Set `RequireAuthentication=TRUE` (pairing is required anyway).

### 🟠 1.3 `NewConnection`: the fd index from D-Bus is never range-checked
[L629-L644](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L629-L644)

`g_unix_fd_list_get()` only does `g_return_val_if_fail(index_ < nfd)`:
- A **negative** `fd_idx` passes that check and reads `fds[-1]`, which is out of bounds.
- An index that is too large returns `-1` with `err == NULL`. `g_dbus_method_invocation_return_gerror(inv, NULL)` then fails its own check, so the invocation leaks and `g_error_free(NULL)` triggers another critical.

```c
if (fd_idx < 0 || fd_idx >= g_unix_fd_list_get_length(fd_list)) {
	g_dbus_method_invocation_return_error(invocation, G_DBUS_ERROR,
		G_DBUS_ERROR_INVALID_ARGS, "Bad fd index");
	return;
}
```

### 🟠 1.4 `Profile1` method calls don't check the sender
[handle_profile_method](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L598-L669)

The [D-Bus policy](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia-bt-hfp-dbus.conf) lets `root`, `wheel` and `audio` send `org.bluez.Profile1`. Any of them can call `Release` or `RequestDisconnection` to drop a call, or call `NewConnection` with an arbitrary fd. Store the unique name in `on_bluez_appeared` (the `owner` argument) and reject calls where `sender` doesn't match.

`RequestDisconnection` also ignores its `device` argument. It should only disconnect when that matches `device_path`.

### 🟠 1.5 Invalid UTF-8 from the remote crashes the D-Bus signal
[+CLIP parsing](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L346-L356) → [emit_hfp_state](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L149-L154)

`caller_id` is copied raw from the AG and passed to `g_variant_new("(bss)")`. When the string isn't valid UTF-8, `g_variant_new_string()` returns NULL with a critical, and building the tuple then dereferences NULL. With `G_DEBUG=fatal-criticals` the process aborts. A malicious or buggy AG can trigger this remotely.

**Fix:** Filter `caller_id` to `[0-9+*#]` when copying it, or run it through `g_utf8_make_valid()`.

> Privacy: `CallState` (with the caller number) is broadcast, and the policy's `context="default"` allows **every** local user to receive it. Consider restricting `receive_interface` to `audio`/`wheel`.

### 🟠 1.6 The control socket is world-writable
[get_ctl_sock_path](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L131-L137), [setup_ctl_socket L869-L877](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L869-L877)

- The code sets `umask(0007)` and then immediately calls `chmod(…, 0666)`, which contradicts the umask.
- When `XDG_RUNTIME_DIR` is unset, the socket falls back to `/tmp/nokia-bt-hfp.sock`, mode 0666. Any local user can then `dial`, `answer` or change the routing.
- There is no `SO_PEERCRED` check.

**Fix:** Use mode `0660` (owner + `audio` group) and drop the `/tmp` fallback (fail instead). Optionally check `SO_PEERCRED` uid/gid.

### 🟡 1.7 A client can stall the main loop through the control socket
[on_ctl_accept](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L827-L855)

Each connection can block the GLib loop for up to 200 ms (`SO_RCVTIMEO`). A client that keeps connecting without sending anything starves RFCOMM handling and AT timeouts. Accept with `SOCK_NONBLOCK` and add a per-client watch, or at least lower the timeout.

---

## 2. HFP / AT protocol logic

__TO BE DECIDED!__
### 🟠 2.1 A late `OK` desynchronises the AT queue
[on_at_timeout](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L191-L202), [final-result handling](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L367-L401)

After a 3 s timeout, the next command is sent. If the old `OK` then arrives, it is credited to the new command, and every later response is off by one. For example, `AT+CMER`'s `OK` could be swallowed and `slc_ready` would never get set. Options: after a timeout during SLC setup, drop the link. Or ignore a final result that arrives within a short window after the timeout.

Also, if `AT+BRSF` gets `ERROR`, nothing retries or disconnects, so the link stays half-open forever.

### 🟠 2.2 Call state for outgoing calls is incomplete
[apply_indicator](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L280-L305)

- `callsetup` 2 or 3 (outgoing/alerting) going to 0 without the call being answered fires no `"ended"` hook and emits no signal.
- `emit_hfp_state()` only maps `call==1` and `callsetup==1`. An outgoing call shows as `"idle"`.
- `callheld` is stored but never surfaced.
- [`close_rfcomm`](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L429-L451) clears an active call without running the `"ended"` hook.

### 🟠 2.3 Volume values are never range-checked
[+VGS/+VGM](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L357-L362), [ctl vgs/vgm](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L803-L816), [alsa_bridge_set_vgs](file:///d:/projects/the-mtrx-handset/pmaports/main/alsa_bridge.c#L1042-L1060)

`atoi()` values (including negative or huge ones) are stored as they are. The mixer mapping clamps them, but `status` and `AudioState` report the raw value. Worse, the control-socket path sends `AT+VGS=-5` or `AT+VGS=999` to the AG, which breaks the HFP spec. Clamp to 0..15 in the setters, and reject bad input in `handle_ctl_cmd` with `ERR`.

### 🟡 2.4 Smaller protocol issues
- **`parse_cind_map` only works by coincidence** ([L260-L275](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L260-L275)). Each *inner* `(0,1)` ends up grabbing the *next* indicator's name. That holds for the standard format but is fragile. Scanning for quoted names (`"…"`) in order, without looking for `(`, would be simpler and correct.
- **`RING` sets `val_callsetup = 1` directly** ([L363-L366](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L363-L366)). This bypasses `apply_indicator`. If the AG never sends `+CIEV callsetup`, the flag can stay stuck at 1.
- **HUP is checked before IN** in [on_rfcomm_io](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L458-L462). Data that arrives together with the HUP (often the final `+CIEV`) is dropped. Drain `G_IO_IN` first.
- **RFCOMM `write()` on a non-blocking fd** ([L217-L221](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L217-L221)). `EAGAIN` or a short write silently loses the command; recovery only comes from the 3 s timeout.
- **`cind` map and `ag_features` survive `close_rfcomm`.** They become stale if a different AG connects.
- **`SLC established` is declared after `CMER`**, before `AT+CHLD=?` finishes. HFP defines SLC as complete after CHLD when 3-way calling is supported.
- **`mic <bogus>` silently falls back to `dual`** and replies `OK` ([L792-L797](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L792-L797)). It should reply `ERR`. The same applies to the `--mic` CLI flag.
- **Feature bits don't match.** `AT+BRSF=183` advertises codec negotiation, but the SDP `Features=0x0017` doesn't advertise wideband. That's consistent with CVSD-only, but worth a comment.

---

## 3. Real-time audio bridge (`alsa_bridge.c`)

### 🔴 3.1 The uplink has no clock-drift compensation
[uplink_worker](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L762-L831)

The downlink fixes MI2S↔SCO drift with `drift_adjust()`. The uplink (TERT_MI2S capture → INT_BT_SCO playback) crosses the same two unlocked clock domains with no correction. Over a long call, `play_sco` either:
- underruns regularly, giving a silence burst plus a 3-period re-prefill, or
- slowly fills its 1280-frame buffer, adding up to about 160 ms of latency. Once the buffer is full, mic capture overruns.

**Fix:** Apply the same fill tracking and `drift_adjust()` to `play_sco`.

### 🟠 3.2 Only the downlink thread is real-time
[set_thread_rt L646](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L646)

`uplink_worker` never calls `set_thread_rt()`, even though it does the heavier work (NLMS + Speex AEC + preprocess). Under CPU load, the uplink will xrun first. Also, `SCHED_FIFO` fails for uid 10000 unless `RLIMIT_RTPRIO` is raised. Consider `rtkit` or `rc_ulimit="-r 20"` in the initd.

### 🟠 3.3 The AEC reference isn't aligned with the mic
[ref_ring_push/pop](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L586-L614), [L676](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L676), [L804-L807](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L804-L807)

- The 4-slot ring is pushed at the downlink rate and popped at the uplink rate. Because of drift it periodically overflows (the oldest frame is dropped, so the delay jumps by 20 ms) or empties (an all-zero reference). Either way the echo canceller has to reconverge.
- The reference is pushed when it is *written*, about 60 ms plus DSP latency before it is actually *played*. The 100 ms tail probably covers this, but it wastes filter length.
- **Fix:** Use `speex_echo_playback()` in the downlink and `speex_echo_capture()` in the uplink. Speex's internal buffering is designed for exactly this two-thread case. The calls must be serialised, which you can do with the existing `aec_lock`.

### 🟠 3.4 Dual-mic NLMS runs *before* the AEC
[L788-L807](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L788-L807)

The NLMS output is a time-varying filter, so the echo path the AEC sees keeps changing whenever NLMS adapts, and the AEC keeps re-converging. A more robust order is AEC on the primary mic first, then noise reduction. Alternatively, freeze NLMS adaptation whenever the far end is active (the downlink peak is above a threshold).

### 🟠 3.5 A worker that dies is never noticed
[pcm_xfer](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L515-L552), [workers](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L652-L693)

On an unrecoverable error (`-ENODEV`, `-EBADFD`, or a failed `snd_pcm_prepare`), the worker leaves its loop and returns. `br->running` stays `true`, so `status` reports `bridge=1` while audio is dead until SCO is torn down. Set an atomic `failed` flag and notify the main loop (for example with an `eventfd` or `g_idle_add`) so it can restart the bridge or log loudly.

### 🟠 3.6 The GLib main loop blocks on `pactl` and ALSA
[run_pactl](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L253-L291), [alsa_bridge_start](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L873-L942)

These all run synchronously on the main loop:
- `waitpid()` with **no timeout**. If `pipewire-pulse` hangs, the HFP daemon freezes too (RFCOMM, AT timeouts, control socket).
- Up to 4 × 15 × 25 ms of `open_pcm` EBUSY retries, plus three `pactl` invocations on every jack or output change.

Use `g_subprocess` asynchronously, or at least add a kill timeout (`alarm` in the child, or poll `waitpid(WNOHANG)` up to about 2 s). A `fork()` in a multi-threaded process (GDBus has a worker thread) is fine here only because the child only calls `open`/`dup2`/`exec`. `posix_spawnp()` would be cleaner.

### 🟡 3.7 Other bridge issues
- **`cfg_lock` is held during mixer ioctls** ([refresh_active_mixers](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L1001-L1060)). The uplink takes `cfg_lock` every 20 ms, and each enum control lookup does several ioctls. Copy `cfg` under the lock and write the mixers outside it.
- **`find_msm8916_devs` uses `strstr(…, "MultiMedia1")`** ([L221-L223](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L221-L223)). This also matches `MultiMedia10..16`, which exist on some q6 topologies. The last match wins, so it can silently pick the wrong FE. Compare the exact token instead.
- **The `ESTRPIPE` loop** ([L486-L487](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L486-L487)) never checks `stop_req`, so it spins forever if the device stays suspended.
- **`snd_pcm_drop()` runs from the main thread while the workers use the same handles** ([L955-L962](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/alsa_bridge.c#L955-L962)). It works with the `hw` plugin, because the kernel serialises the ioctls. It isn't safe for alsa-lib plugin PCMs in general. A comment would help, so nobody switches to `plughw:` later.
- **The downlink reads `verbose` once; the uplink reads it every frame.** This is inconsistent; toggling verbose at runtime only affects the uplink.
- **`set_mixer_ctrl` writes a single value to every channel** (`count`). That's fine for these controls, but document it, because stereo volume controls can't be balanced.
- **`alsa_bridge_create` may sleep up to 20 s** and logs the "missing PCMs" line on every attempt.

---

## 4. Resource handling and smaller issues

| Sev | Location | Issue |
|---|---|---|
| 🟡 | [L542](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L542) | `accept()` → use `accept4(…, SOCK_CLOEXEC \| SOCK_NONBLOCK)`. The SCO fd currently leaks into the `pactl` children forked right after it. |
| 🟡 | [L563-L572](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L563-L572), [L870-L874](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L870-L874) | `return -errno` after `LOG()`/`close()`/`umask()`, which can overwrite `errno`. Save it first. |
| 🟡 | [L185](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L185) | `G_SPAWN_SEARCH_PATH` on an absolute path isn't needed; the `g_spawn_async` error is ignored and should be logged. |
| 🟡 | [L1094-L1119](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L1094-L1119) | On shutdown the profile is never unregistered (`UnregisterProfile`). BlueZ copes, but a clean exit is nicer. The `g_unix_signal_add` sources are also never removed. |
| 🟡 | [L917-L928](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L917-L928) | evdev `SYN_DROPPED` is ignored. After an overflow, re-read the state with `EVIOCGSW`. |
| 🟡 | [L954-L986](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L954-L986) | CLI: a command line longer than 255 bytes is silently truncated; the `write()` result and timeouts are ignored. |
| 🟡 | [L748-L758](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/nokia_bt_hfp.c#L748-L758) | The `status` output is `key=value` separated by spaces. A `caller` value containing a space would break parsers. |
| 🟡 | [Makefile L21-L24](file:///d:/projects/the-mtrx-handset/pmaports/main/nokia-bt-hfp/Makefile#L21-L24) | `-pthread` is only passed when linking; also add it when compiling. Consider `-Wformat=2 -Wconversion` (for the many `int16_t`/`size_t` casts) and `-Werror=implicit-function-declaration`. |

---

## 5. Suggested fix order
1. **1.1 + 1.2**: SCO peer/SLC gating and profile authentication (privacy).
2. **1.3, 1.5**: input validation on fd index and caller-ID UTF-8 (remote/IPC-triggered crashes).
3. **1.6**: control socket permissions.
4. **3.1, 3.2, 3.3**: uplink drift compensation, RT priority for the uplink, and the playback/capture AEC API (call quality).
5. **2.1, 2.3, 3.5, 3.6**: robustness of the AT queue and the main loop.
6. Everything else.
