"""BlueZ D-Bus adapter and device pairing manager for nokia-ui."""

from __future__ import annotations

from collections.abc import Callable
import queue
import threading
import dbus
import dbus.mainloop.glib
from gi.repository import GLib

from bluetooth_authorization_agent import BluezAgent, trust_device

DEFAULT_BT_NAME = "THE MTRX HANDSET"


def ensure_glib_mainloop() -> None:
    """Ensure a daemon thread is running the default GLib MainContext loop."""

    def _run() -> None:
        ctx = GLib.MainContext.default()
        if ctx.acquire():
            try:
                GLib.MainLoop(ctx).run()
            finally:
                ctx.release()

    threading.Thread(target=_run, daemon=True).start()


class BluezManager:
    """Hosts org.bluez.Agent1 and manages Adapter1/Device1 pairing on system D-Bus."""

    def __init__(
        self,
        out_queue: queue.SimpleQueue[tuple[str, object]],
        *,
        bus_factory: Callable[[], dbus.Bus] = dbus.SystemBus,
    ) -> None:
        self.out_queue = out_queue
        self._bus_factory = bus_factory
        self.bus: dbus.Bus | None = None
        self.agent: BluezAgent | None = None
        self.local_name: str = DEFAULT_BT_NAME
        self.bonded: bool = False
        self.bonded_path: str = ""
        self.bonded_name: str = ""
        self.bonded_addr: str = ""
        self.pairing_active: bool = False

    def start(self) -> None:
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        dbus.mainloop.glib.threads_init()
        GLib.idle_add(self._setup)
        ensure_glib_mainloop()

    def _setup(self) -> bool:
        try:
            self.bus = self._bus_factory()
        except dbus.exceptions.DBusException:
            return False

        self.agent = BluezAgent(self.bus)

        self.bus.add_signal_receiver(
            self._on_properties_changed,
            signal_name="PropertiesChanged",
            dbus_interface="org.freedesktop.DBus.Properties",
            bus_name="org.bluez",
            path_keyword="path",
        )
        self.bus.add_signal_receiver(
            self._on_interfaces_removed,
            signal_name="InterfacesRemoved",
            dbus_interface="org.freedesktop.DBus.ObjectManager",
            bus_name="org.bluez",
        )
        self.bus.add_signal_receiver(
            self._on_name_owner_changed,
            signal_name="NameOwnerChanged",
            dbus_interface="org.freedesktop.DBus",
            arg0="org.bluez",
        )

        self._register_agent()
        self._scan_devices()
        return False

    def _emit_bond_state(self) -> None:
        self.out_queue.put(
            (
                "BluezBondState",
                (
                    self.bonded,
                    self.bonded_name,
                    self.bonded_addr,
                    self.pairing_active,
                    self.local_name,
                ),
            )
        )

    def _register_agent(self) -> None:
        if self.agent is not None:
            self.agent.register()

    def _set_adapter_prop(self, prop: str, val: object) -> bool:
        if self.bus is None:
            return False
        try:
            obj = self.bus.get_object("org.bluez", "/org/bluez/hci0")
            props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
            props.Set("org.bluez.Adapter1", prop, val)
            return True
        except dbus.exceptions.DBusException:
            return False

    def _trust_device(self, dev_path: str) -> None:
        trust_device(self.bus, dev_path)

    @staticmethod
    def _mac_from_path(dev_path: str) -> str:
        idx = dev_path.find("dev_")
        if idx < 0:
            return ""
        return dev_path[idx + 4 :].replace("_", ":")

    def _fetch_device_info(self, dev_path: str) -> tuple[str, str]:
        addr = self._mac_from_path(dev_path)
        name = ""
        if self.bus is not None:
            try:
                obj = self.bus.get_object("org.bluez", dev_path)
                props = dbus.Interface(obj, "org.freedesktop.DBus.Properties")
                d = props.GetAll("org.bluez.Device1")
                if "Address" in d and str(d["Address"]):
                    addr = str(d["Address"])
                if "Alias" in d and str(d["Alias"]):
                    name = str(d["Alias"])
                elif "Name" in d and str(d["Name"]):
                    name = str(d["Name"])
            except dbus.exceptions.DBusException:
                pass
        return (name or addr, addr)

    def _scan_devices(self) -> None:
        if self.bus is None:
            return
        try:
            obj = self.bus.get_object("org.bluez", "/")
            om = dbus.Interface(obj, "org.freedesktop.DBus.ObjectManager")
            managed = om.GetManagedObjects()
        except dbus.exceptions.DBusException:
            return

        found_bonded = False
        found_path = ""
        found_name = ""
        found_addr = ""

        for path, ifaces in managed.items():
            p = str(path)
            if p == "/org/bluez/hci0":
                aprops = ifaces.get("org.bluez.Adapter1")
                if aprops:
                    if "Alias" in aprops and str(aprops["Alias"]):
                        self.local_name = str(aprops["Alias"])
                    if "Discoverable" in aprops:
                        self.pairing_active = bool(aprops["Discoverable"])
            elif "/org/bluez/hci0/dev_" in p:
                dprops = ifaces.get("org.bluez.Device1")
                if dprops and bool(dprops.get("Paired", False)):
                    if not bool(dprops.get("Trusted", False)):
                        self._trust_device(p)
                    if not found_bonded:
                        found_bonded = True
                        found_path = p
                        found_addr = str(dprops.get("Address", "")) or self._mac_from_path(p)
                        found_name = (
                            str(dprops.get("Alias", ""))
                            or str(dprops.get("Name", ""))
                            or found_addr
                        )

        self.bonded = found_bonded
        self.bonded_path = found_path
        self.bonded_name = found_name
        self.bonded_addr = found_addr
        self._emit_bond_state()

    def _on_name_owner_changed(self, _name: str, _old: str, new_owner: str) -> None:
        if new_owner:
            self._register_agent()
            self._scan_devices()
        else:
            self.pairing_active = False
            self._emit_bond_state()

    def _on_properties_changed(
        self, iface: str, changed: dict, _invalidated: list, path: str = ""
    ) -> None:
        if iface == "org.bluez.Adapter1" and path == "/org/bluez/hci0":
            notify = False
            if "Discoverable" in changed:
                disc = bool(changed["Discoverable"])
                self.pairing_active = disc
                if not disc:
                    self._set_adapter_prop("Pairable", dbus.Boolean(False))
                notify = True
            if "Alias" in changed and str(changed["Alias"]):
                self.local_name = str(changed["Alias"])
                notify = True
            if notify:
                self._emit_bond_state()
        elif iface == "org.bluez.Device1" and "/org/bluez/hci0/dev_" in path:
            if "Paired" in changed:
                if bool(changed["Paired"]):
                    self._trust_device(path)
                    dev_name, dev_addr = self._fetch_device_info(path)
                    self.bonded = True
                    self.bonded_path = path
                    self.bonded_name = dev_name
                    self.bonded_addr = dev_addr
                    self._do_stop_pairing()
                    self.out_queue.put(("BluezPairingSuccess", (dev_name, dev_addr)))
                    self._emit_bond_state()
                else:
                    self._scan_devices()
            elif self.bonded and path == self.bonded_path:
                if "Alias" in changed and str(changed["Alias"]):
                    self.bonded_name = str(changed["Alias"])
                    self._emit_bond_state()
                elif "Name" in changed and str(changed["Name"]):
                    self.bonded_name = str(changed["Name"])
                    self._emit_bond_state()

    def _on_interfaces_removed(self, obj_path: str, _ifaces: list) -> None:
        if "/org/bluez/hci0/dev_" in str(obj_path):
            self._scan_devices()

    def _do_start_pairing(self) -> bool:
        ok = (
            self._set_adapter_prop("Pairable", dbus.Boolean(True))
            and self._set_adapter_prop("Discoverable", dbus.Boolean(True))
        )
        if ok:
            self.pairing_active = True
            self._emit_bond_state()
        else:
            self.pairing_active = False
            self.out_queue.put(("BluezPairFailed", None))
        return False

    def _do_stop_pairing(self) -> bool:
        self._set_adapter_prop("Discoverable", dbus.Boolean(False))
        self._set_adapter_prop("Pairable", dbus.Boolean(False))
        self.pairing_active = False
        self._emit_bond_state()
        return False

    def _do_unpair_all(self) -> bool:
        if self.bus is None:
            return False
        try:
            obj = self.bus.get_object("org.bluez", "/")
            om = dbus.Interface(obj, "org.freedesktop.DBus.ObjectManager")
            managed = om.GetManagedObjects()
            adapter = dbus.Interface(
                self.bus.get_object("org.bluez", "/org/bluez/hci0"),
                "org.bluez.Adapter1",
            )
            for path in list(managed.keys()):
                if "/org/bluez/hci0/dev_" in str(path):
                    try:
                        adapter.RemoveDevice(path)
                    except dbus.exceptions.DBusException:
                        pass
        except dbus.exceptions.DBusException:
            pass
        self.bonded = False
        self.bonded_path = ""
        self.bonded_name = ""
        self.bonded_addr = ""
        self._emit_bond_state()
        return False

    def start_pairing(self) -> None:
        GLib.idle_add(self._do_start_pairing)

    def stop_pairing(self) -> None:
        GLib.idle_add(self._do_stop_pairing)

    def unpair_all(self) -> None:
        GLib.idle_add(self._do_unpair_all)
