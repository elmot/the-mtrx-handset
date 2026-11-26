"""Auto-accepting NoInputNoOutput BlueZ pairing/authorization agent."""

from __future__ import annotations

import dbus
import dbus.service

BLUEZ_AGENT_PATH = "/org/nokia/BtAgent"
BLUEZ_AGENT_CAPABILITY = "NoInputNoOutput"


def trust_device(bus: dbus.SystemBus | None, device_path: str) -> None:
    """Mark a BlueZ Device1 object as Trusted on the system D-Bus."""
    if bus is None or not device_path:
        return
    try:
        proxy = bus.get_object("org.bluez", device_path)
        props = dbus.Interface(proxy, "org.freedesktop.DBus.Properties")
        props.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
    except dbus.exceptions.DBusException:
        pass


class BluezAgent(dbus.service.Object):
    """Auto-accepting NoInputNoOutput BlueZ pairing/authorization agent."""

    def __init__(self, bus: dbus.SystemBus, path: str = BLUEZ_AGENT_PATH) -> None:
        super().__init__(bus, path)
        self._bus = bus
        self.path = path

    def register(self, capability: str = BLUEZ_AGENT_CAPABILITY) -> None:
        """Register this agent with org.bluez.AgentManager1 as the default agent."""
        try:
            obj = self._bus.get_object("org.bluez", "/org/bluez")
            mgr = dbus.Interface(obj, "org.bluez.AgentManager1")
            mgr.RegisterAgent(self.path, capability)
            mgr.RequestDefaultAgent(self.path)
        except dbus.exceptions.DBusException:
            pass

    def _trust_device(self, device_path: str) -> None:
        trust_device(self._bus, device_path)

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self) -> None:
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self) -> None:
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device: str, uuid: str) -> None:
        self._trust_device(str(device))

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device: str, passkey: int) -> None:
        self._trust_device(str(device))

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device: str) -> None:
        self._trust_device(str(device))
