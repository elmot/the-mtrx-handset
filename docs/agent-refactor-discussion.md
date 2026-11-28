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

## Validation note

A later integration check reported that the focused syntax, backlight, and battery encoding checks passed, but the live D-Bus integration test did not observe BlueZ agent registration within its two-second wait. The D-Bus startup/registration timing remains to be investigated before treating that integration path as verified.