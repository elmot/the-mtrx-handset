# Agent Refactor Discussion Summary

## Background

The initial request was to move the Bluetooth authorization agent out of `pmaports/main/nokia-ui/main.py`. The follow-up expanded the work to include extracting the Bluetooth manager and adding display-backlight and battery-monitor agents.

## Agreed decisions

- Keep the agents as Python modules imported and run by the existing `nokia-ui` process; do not create separate OpenRC daemons.
- Keep the authorization agent limited to BlueZ `Agent1` authorization and trust behavior, separate from the manager.
- Use the descriptive module name `bluetooth_authorization_agent.py` for that authorization agent.
- Extract the Bluetooth manager into its own module as a follow-up.
- The display-backlight agent should manage both LCD brightness and the keypad backlight, including inactivity sleep/wake behavior and reactions to UI activity and incoming calls.
- The battery-monitor agent should read battery state from power-supply sysfs, update the local UI, and expose handset battery state to the paired phone through the BlueZ GATT Battery Service (`0x180F`).

## Existing implementation context

At the time these requirements were discussed, `main.py` contained the Bluetooth manager, LCD/keypad backlight handling with a 20-second inactivity timeout, and battery polling. The GATT Battery Service had previously been removed from `nokia-bt-hfp`; the agreed direction was to provide it from the Python battery-monitor agent instead.

The authorization-agent extraction was completed first: `BluezAgent` and its device-trust helper were moved to `bluetooth_authorization_agent.py`, packaged alongside `main.py`, and imported by the UI. The manager and the two additional agents were the subsequent requested scope.

## Message bus and UI-thread discussion

For mostly independent handset features, the preferred direction is small feature modules communicating through typed messages rather than one application-wide state machine. Each feature owns its state; transient events and commands use a bus, while state that consumers need to query is better represented by an observable value with one owner. A sticky bus can provide cheap last-value lookup, but that snapshot may be newer than the event currently being handled, so event payloads should be used when causal ordering matters.

Messages shared across threads should be immutable, and subscribers should dispatch through an executor for the thread that owns their work. In particular, Slint properties must only be changed on the UI thread; hardware and service threads should hand updates to a UI-thread executor. Keep cross-feature coordination explicit through single ownership of shared facts, input routing for mode-dependent keys, and arbitration where multiple features request the same system output.

On the handset, Slint 1.19's Python `run_event_loop` and `asyncio` integration were tested: a worker thread could use `loop.call_soon_threadsafe` to run a callback on the UI thread with about 0.5 ms observed latency. However, quitting the loop triggered a `RuntimeError` about re-entering the Linux KMS event loop during asyncio cleanup. The current `main.py` still uses its 50 ms Slint timer to drain the event queue; switching it to the asyncio approach remains a separate implementation task and needs a deliberate shutdown solution.

## Python messaging and observable options

Python's standard library has no dedicated observable or publish/subscribe bus; it provides building blocks such as `queue`, `threading`, and `asyncio`. GObject can provide properties with `notify` signals and custom signals, but handlers run on the emitting thread, so cross-thread dispatch still needs something like `GLib.idle_add` and the design becomes tied to GLib. Lightweight third-party options discussed were `blinker` (small in-process signals, synchronous handlers), `psygnal` (typed signals with queued/thread-aware dispatch options), and `reactivex`/RxPY (observables, subjects, and schedulers, with more complexity). The preferred fit remains a small typed bus plus observable state and explicit per-thread executors; `psygnal` is a reasonable library alternative if a dependency is preferred, while `blinker` alone does not solve thread dispatch.

## Validation note

A later integration check reported that the focused syntax, backlight, and battery encoding checks passed, but the live D-Bus integration test did not observe BlueZ agent registration within its two-second wait. The D-Bus startup/registration timing remains to be investigated before treating that integration path as verified.