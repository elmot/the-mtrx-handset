"""Sysfs battery monitor and BlueZ GATT Battery Service (0x180F) agent."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
import queue
import socket
import threading
import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

from bluetooth_manager import ensure_glib_mainloop

POWER_SUPPLY_DIR = "/sys/class/power_supply"
DEFAULT_POLL_INTERVAL_SEC = 10
NETLINK_KOBJECT_UEVENT = 15

GATT_APP_PATH = "/org/nokia/BtGatt"
GATT_SVC_PATH = "/org/nokia/BtGatt/service0"
GATT_CHAR_LEVEL_PATH = "/org/nokia/BtGatt/service0/char0"
GATT_CHAR_POWER_PATH = "/org/nokia/BtGatt/service0/char1"
GATT_CHAR_STATUS_PATH = "/org/nokia/BtGatt/service0/char2"

GATT_BAS_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
GATT_CHAR_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
GATT_CHAR_POWER_UUID = "00002a1a-0000-1000-8000-00805f9b34fb"
GATT_CHAR_STATUS_UUID = "00002bed-0000-1000-8000-00805f9b34fb"

GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHRC_IFACE = "org.bluez.GattCharacteristic1"
GATT_MANAGER_IFACE = "org.bluez.GattManager1"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"


@dataclass(frozen=True)
class BatteryState:
    percent: int
    present: bool = True
    charging: bool = False
    discharging: bool = True
    full: bool = False
    ext_power: bool = False


def _read_sysfs_str(path: str) -> str | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            val = f.read().strip()
        return val if val else None
    except OSError:
        return None


def read_power_supply(power_supply_dir: str = POWER_SUPPLY_DIR) -> BatteryState | None:
    """Read battery percentage and charging/power state from Linux power_supply sysfs."""
    try:
        entries = sorted(os.listdir(power_supply_dir))
    except OSError:
        return None

    pct: int | None = None
    present = False
    charging = False
    discharging = False
    full = False
    ext_power = False

    for name in entries:
        if name.startswith("."):
            continue
        base = os.path.join(power_supply_dir, name)
        ps_type = _read_sysfs_str(os.path.join(base, "type"))

        if ps_type and ps_type != "Battery":
            online = _read_sysfs_str(os.path.join(base, "online"))
            if online is not None:
                try:
                    if int(online) == 1:
                        ext_power = True
                except ValueError:
                    pass
            continue

        if pct is not None:
            continue

        cap_str = _read_sysfs_str(os.path.join(base, "capacity"))
        if cap_str is None:
            continue
        try:
            raw_pct = int(cap_str)
        except ValueError:
            continue

        pct = max(0, min(100, raw_pct))
        present_str = _read_sysfs_str(os.path.join(base, "present"))
        present = present_str != "0" if present_str is not None else True

        status = _read_sysfs_str(os.path.join(base, "status"))
        if status == "Charging":
            charging = True
            ext_power = True
        elif status == "Full":
            full = True
            ext_power = True
        elif status == "Discharging":
            discharging = True

    if pct is None:
        return None

    return BatteryState(
        percent=pct,
        present=present,
        charging=charging,
        discharging=discharging,
        full=full,
        ext_power=ext_power,
    )


def encode_gatt_battery_level(state: BatteryState) -> bytes:
    """0x2A19 Battery Level: uint8 percentage 0..100."""
    return bytes([max(0, min(100, state.percent))])


def encode_gatt_power_state(state: BatteryState) -> bytes:
    """0x2A1A Battery Power State: 2-bit fields (present, discharging, charging, level)."""
    pct = max(0, min(100, state.percent))
    present = 3 if state.present else 2
    disch = 3 if state.discharging else 2
    chg = 3 if state.charging else 2
    lvl = 3 if (state.present and pct <= 15) else 2
    return bytes([present | (disch << 2) | (chg << 4) | (lvl << 6)])


def encode_gatt_level_status(state: BatteryState) -> bytes:
    """0x2BED Battery Level Status: Flags(1) + PowerState(2 LE) + BatteryLevel(1)."""
    pct = max(0, min(100, state.percent))
    ps = 0
    if state.present:
        ps |= 1 << 0
    if state.ext_power:
        ps |= 1 << 1
    chg_state = 1 if state.charging else (2 if state.discharging else 3)
    ps |= chg_state << 5
    chg_lvl = 3 if pct <= 10 else (2 if pct <= 20 else 1)
    ps |= chg_lvl << 7
    return bytes([0x02, ps & 0xFF, (ps >> 8) & 0xFF, pct])


def _dbus_byte_array(raw: bytes, *, variant_level: int = 0) -> dbus.Array:
    return dbus.Array(
        [dbus.Byte(b) for b in raw], signature="y", variant_level=variant_level
    )


class _GattBatteryService(dbus.service.Object):
    """BlueZ org.bluez.GattService1 for Battery Service (0x180F)."""

    def __init__(self, bus: dbus.Bus, path: str = GATT_SVC_PATH) -> None:
        super().__init__(bus, path)
        self.path = path

    def get_properties(self) -> dbus.Dictionary:
        return dbus.Dictionary(
            {
                "UUID": dbus.String(GATT_BAS_UUID, variant_level=1),
                "Primary": dbus.Boolean(True, variant_level=1),
            },
            signature="sv",
        )

    @dbus.service.method(DBUS_PROP_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name: str, property_name: str) -> object:
        props = self.GetAll(interface_name)
        if property_name not in props:
            raise dbus.exceptions.DBusException(
                f"Unknown property {property_name}",
                name="org.freedesktop.DBus.Error.InvalidArgs",
            )
        return props[property_name]

    @dbus.service.method(DBUS_PROP_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name: str) -> dbus.Dictionary:
        if interface_name != GATT_SERVICE_IFACE:
            raise dbus.exceptions.DBusException(
                f"Unknown interface {interface_name}",
                name="org.freedesktop.DBus.Error.InvalidArgs",
            )
        return self.get_properties()


class _GattBatteryCharacteristic(dbus.service.Object):
    """BlueZ org.bluez.GattCharacteristic1 supporting read and notify."""

    def __init__(
        self,
        bus: dbus.Bus,
        path: str,
        uuid: str,
        service_path: str,
        value_getter: Callable[[bool], bytes],
    ) -> None:
        super().__init__(bus, path)
        self.path = path
        self.uuid = uuid
        self.service_path = service_path
        self._value_getter = value_getter
        self.notifying = False

    def get_properties(self, *, refresh: bool = False) -> dbus.Dictionary:
        return dbus.Dictionary(
            {
                "UUID": dbus.String(self.uuid, variant_level=1),
                "Service": dbus.ObjectPath(self.service_path, variant_level=1),
                "Flags": dbus.Array(
                    [dbus.String("read"), dbus.String("notify")],
                    signature="s",
                    variant_level=1,
                ),
                "Value": _dbus_byte_array(
                    self._value_getter(refresh), variant_level=1
                ),
            },
            signature="sv",
        )

    @dbus.service.method(DBUS_PROP_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name: str, property_name: str) -> object:
        props = self.GetAll(interface_name)
        if property_name not in props:
            raise dbus.exceptions.DBusException(
                f"Unknown property {property_name}",
                name="org.freedesktop.DBus.Error.InvalidArgs",
            )
        return props[property_name]

    @dbus.service.method(DBUS_PROP_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name: str) -> dbus.Dictionary:
        if interface_name != GATT_CHRC_IFACE:
            raise dbus.exceptions.DBusException(
                f"Unknown interface {interface_name}",
                name="org.freedesktop.DBus.Error.InvalidArgs",
            )
        return self.get_properties(refresh=True)

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="a{sv}", out_signature="ay")
    def ReadValue(self, _options: dict) -> dbus.Array:
        return _dbus_byte_array(self._value_getter(True))

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="", out_signature="")
    def StartNotify(self) -> None:
        self.notifying = True

    @dbus.service.method(GATT_CHRC_IFACE, in_signature="", out_signature="")
    def StopNotify(self) -> None:
        self.notifying = False

    @dbus.service.signal(DBUS_PROP_IFACE, signature="sa{sv}as")
    def PropertiesChanged(
        self,
        interface_name: str,
        changed_properties: dict,
        invalidated_properties: list,
    ) -> None:
        pass

    def notify_value_changed(self) -> None:
        if not self.notifying:
            return
        self.PropertiesChanged(
            GATT_CHRC_IFACE,
            dbus.Dictionary(
                {"Value": _dbus_byte_array(self._value_getter(False), variant_level=1)},
                signature="sv",
            ),
            dbus.Array([], signature="s"),
        )


class _GattBatteryApplication(dbus.service.Object):
    """D-Bus ObjectManager root exporting Battery Service and its characteristics."""

    def __init__(
        self,
        bus: dbus.Bus,
        service: _GattBatteryService,
        characteristics: list[_GattBatteryCharacteristic],
        refresh_cb: Callable[[], None],
        path: str = GATT_APP_PATH,
    ) -> None:
        super().__init__(bus, path)
        self.path = path
        self.service = service
        self.characteristics = characteristics
        self._refresh_cb = refresh_cb

    @dbus.service.method(DBUS_OM_IFACE, in_signature="", out_signature="a{oa{sa{sv}}}")
    def GetManagedObjects(self) -> dbus.Dictionary:
        self._refresh_cb()
        managed: dict[dbus.ObjectPath, dbus.Dictionary] = {
            dbus.ObjectPath(self.service.path): dbus.Dictionary(
                {GATT_SERVICE_IFACE: self.service.get_properties()},
                signature="sa{sv}",
            )
        }
        for chrc in self.characteristics:
            managed[dbus.ObjectPath(chrc.path)] = dbus.Dictionary(
                {GATT_CHRC_IFACE: chrc.get_properties(refresh=False)},
                signature="sa{sv}",
            )
        return dbus.Dictionary(managed, signature="oa{sa{sv}}")


class BatteryMonitorAgent:
    """Monitors Linux power_supply state for nokia-ui and BlueZ GATT (0x180F)."""

    def __init__(
        self,
        out_queue: queue.SimpleQueue[tuple[str, object]],
        *,
        power_supply_dir: str = POWER_SUPPLY_DIR,
        poll_interval_sec: int = DEFAULT_POLL_INTERVAL_SEC,
        enable_gatt: bool = True,
        bus_factory: Callable[[], dbus.Bus] = dbus.SystemBus,
    ) -> None:
        self.out_queue = out_queue
        self._power_supply_dir = power_supply_dir
        self._poll_interval_sec = poll_interval_sec
        self._enable_gatt = enable_gatt
        self._bus_factory = bus_factory

        self._lock = threading.Lock()
        self.state: BatteryState | None = None

        self.bus: dbus.Bus | None = None
        self._gatt_app: _GattBatteryApplication | None = None
        self._gatt_service: _GattBatteryService | None = None
        self._gatt_chars: list[_GattBatteryCharacteristic] = []
        self._gatt_registered = False
        self._gatt_registering = False
        self._uevent_sock: socket.socket | None = None

    def _state_for_gatt(self, refresh: bool = False) -> BatteryState:
        if refresh:
            fresh = self.poll_once()
            if fresh is not None:
                return fresh
        with self._lock:
            if self.state is not None:
                return self.state
        fresh = self.poll_once()
        if fresh is not None:
            return fresh
        return BatteryState(percent=0, present=False, discharging=False)

    def poll_once(self, *, force_emit: bool = False) -> BatteryState | None:
        """Read sysfs power_supply and emit BatteryState + GATT notifications on change."""
        new_state = read_power_supply(self._power_supply_dir)
        if new_state is None:
            return None

        with self._lock:
            changed = new_state != self.state
            self.state = new_state

        if changed or force_emit:
            self.out_queue.put(("BatteryState", new_state))
            if changed and self._gatt_chars:
                GLib.idle_add(self._emit_gatt_notifications)

        return new_state

    def start(self) -> None:
        self.poll_once(force_emit=True)
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        dbus.mainloop.glib.threads_init()
        GLib.idle_add(self._setup)
        ensure_glib_mainloop()

    def _setup(self) -> bool:
        if self._poll_interval_sec > 0:
            GLib.timeout_add_seconds(self._poll_interval_sec, self._on_poll_tick)
        self._setup_uevent_watch()
        if self._enable_gatt:
            self._setup_gatt()
        return False

    def _on_poll_tick(self) -> bool:
        self.poll_once()
        return True

    def _setup_uevent_watch(self) -> None:
        try:
            sock = socket.socket(
                socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT
            )
            sock.setblocking(False)
            sock.bind((0, 1))
        except OSError:
            return
        self._uevent_sock = sock
        GLib.io_add_watch(
            sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, self._on_uevent_readable
        )

    def _on_uevent_readable(self, _fd: int, _cond: int) -> bool:
        if self._uevent_sock is None:
            return False
        relevant = False
        while True:
            try:
                pkt = self._uevent_sock.recv(4096)
            except OSError:
                break
            if not pkt:
                break
            if b"SUBSYSTEM=power_supply" in pkt:
                relevant = True
        if relevant:
            self.poll_once()
        return True

    def _setup_gatt(self) -> None:
        try:
            self.bus = self._bus_factory()
        except dbus.exceptions.DBusException:
            return

        self._gatt_service = _GattBatteryService(self.bus, GATT_SVC_PATH)
        self._gatt_chars = [
            _GattBatteryCharacteristic(
                self.bus,
                GATT_CHAR_LEVEL_PATH,
                GATT_CHAR_LEVEL_UUID,
                GATT_SVC_PATH,
                lambda r: encode_gatt_battery_level(self._state_for_gatt(r)),
            ),
            _GattBatteryCharacteristic(
                self.bus,
                GATT_CHAR_POWER_PATH,
                GATT_CHAR_POWER_UUID,
                GATT_SVC_PATH,
                lambda r: encode_gatt_power_state(self._state_for_gatt(r)),
            ),
            _GattBatteryCharacteristic(
                self.bus,
                GATT_CHAR_STATUS_PATH,
                GATT_CHAR_STATUS_UUID,
                GATT_SVC_PATH,
                lambda r: encode_gatt_level_status(self._state_for_gatt(r)),
            ),
        ]
        self._gatt_app = _GattBatteryApplication(
            self.bus,
            self._gatt_service,
            self._gatt_chars,
            lambda: self.poll_once(),
            GATT_APP_PATH,
        )

        self.bus.add_signal_receiver(
            self._on_name_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus",
            arg0="org.bluez",
        )
        self.bus.add_signal_receiver(
            self._on_interfaces_added,
            signal_name="InterfacesAdded",
            dbus_interface=DBUS_OM_IFACE,
            bus_name="org.bluez",
        )
        self.bus.add_signal_receiver(
            self._on_interfaces_removed,
            signal_name="InterfacesRemoved",
            dbus_interface=DBUS_OM_IFACE,
            bus_name="org.bluez",
        )

        self._register_gatt_application()

    def _emit_gatt_notifications(self) -> bool:
        for chrc in self._gatt_chars:
            try:
                chrc.notify_value_changed()
            except dbus.exceptions.DBusException:
                pass
        return False

    def _register_gatt_application(self, adapter_path: str = "/org/bluez/hci0") -> None:
        if self.bus is None or self._gatt_registered or self._gatt_registering:
            return
        try:
            obj = self.bus.get_object("org.bluez", adapter_path)
            mgr = dbus.Interface(obj, GATT_MANAGER_IFACE)
            self._gatt_registering = True
            mgr.RegisterApplication(
                dbus.ObjectPath(GATT_APP_PATH),
                dbus.Dictionary({}, signature="sv"),
                reply_handler=self._on_gatt_registered,
                error_handler=self._on_gatt_register_error,
            )
        except dbus.exceptions.DBusException:
            self._gatt_registering = False

    def _on_gatt_registered(self) -> None:
        self._gatt_registering = False
        self._gatt_registered = True

    def _on_gatt_register_error(self, err: dbus.exceptions.DBusException) -> None:
        self._gatt_registering = False
        if err.get_dbus_name() == "org.bluez.Error.AlreadyExists":
            self._gatt_registered = True

    def _on_name_owner_changed(self, _name: str, _old: str, new_owner: str) -> None:
        if new_owner:
            self._gatt_registered = False
            self._gatt_registering = False
            self._register_gatt_application()
        else:
            self._gatt_registered = False
            self._gatt_registering = False

    def _on_interfaces_added(self, obj_path: str, ifaces: dict) -> None:
        if GATT_MANAGER_IFACE in ifaces and not self._gatt_registered:
            self._register_gatt_application(str(obj_path))

    def _on_interfaces_removed(self, obj_path: str, ifaces: list) -> None:
        if str(obj_path) == "/org/bluez/hci0" and GATT_MANAGER_IFACE in ifaces:
            self._gatt_registered = False
            self._gatt_registering = False
