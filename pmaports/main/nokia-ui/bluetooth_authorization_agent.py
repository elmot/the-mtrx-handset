"""Auto-accepting NoInputNoOutput BlueZ pairing/authorization agent."""

from __future__ import annotations

import logging

from dbus_fast import DBusError, Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import DBusObjectPath, DBusStr, DBusUInt32
from dbus_fast.service import ServiceInterface, dbus_method

_LOGGER = logging.getLogger(__name__)

BLUEZ_AGENT_PATH = "/org/nokia/BtAgent"
BLUEZ_AGENT_CAPABILITY = "NoInputNoOutput"
BLUEZ_BUS_NAME = "org.bluez"
BLUEZ_AGENT_IFACE = "org.bluez.Agent1"
BLUEZ_AGENT_MANAGER_IFACE = "org.bluez.AgentManager1"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"


async def trust_device(bus: MessageBus | None, device_path: str) -> None:
    """Mark a BlueZ Device1 object as Trusted on the system D-Bus."""
    if bus is None or not device_path:
        return
    try:
        await bus.call(
            Message(
                destination=BLUEZ_BUS_NAME,
                path=device_path,
                interface=DBUS_PROP_IFACE,
                member="Set",
                signature="ssv",
                body=["org.bluez.Device1", "Trusted", Variant("b", True)],
            )
        )
    except (DBusError, OSError):
        pass


class BluezAgent(ServiceInterface):
    """Auto-accepting NoInputNoOutput BlueZ pairing/authorization agent."""

    def __init__(self, bus: MessageBus, path: str = BLUEZ_AGENT_PATH) -> None:
        super().__init__(BLUEZ_AGENT_IFACE)
        self._bus = bus
        self.path = path
        self._exported = False
        self._bus.export(self.path, self)
        self._exported = True

    def unexport(self) -> None:
        if not self._exported:
            return
        self._exported = False
        try:
            self._bus.unexport(self.path, self)
        except Exception:
            pass

    async def register(self, capability: str = BLUEZ_AGENT_CAPABILITY) -> bool:
        """Register this agent with org.bluez.AgentManager1 as the default agent."""
        try:
            reg_reply = await self._bus.call(
                Message(
                    destination=BLUEZ_BUS_NAME,
                    path="/org/bluez",
                    interface=BLUEZ_AGENT_MANAGER_IFACE,
                    member="RegisterAgent",
                    signature="os",
                    body=[self.path, capability],
                )
            )
            if (
                reg_reply is not None
                and reg_reply.message_type == MessageType.ERROR
                and reg_reply.error_name != "org.bluez.Error.AlreadyExists"
            ):
                _LOGGER.warning("BlueZ RegisterAgent failed: %s", reg_reply.error_name)
                return False

            def_reply = await self._bus.call(
                Message(
                    destination=BLUEZ_BUS_NAME,
                    path="/org/bluez",
                    interface=BLUEZ_AGENT_MANAGER_IFACE,
                    member="RequestDefaultAgent",
                    signature="o",
                    body=[self.path],
                )
            )
            if def_reply is not None and def_reply.message_type == MessageType.ERROR:
                _LOGGER.warning(
                    "BlueZ RequestDefaultAgent failed: %s", def_reply.error_name
                )
                return False
            return True
        except (DBusError, OSError) as exc:
            _LOGGER.warning("BlueZ agent registration error: %s", exc)
            return False

    async def _trust_device(self, device_path: str) -> None:
        await trust_device(self._bus, device_path)

    @dbus_method()
    def Release(self):
        pass

    @dbus_method()
    def Cancel(self):
        pass

    @dbus_method()
    async def AuthorizeService(self, device: DBusObjectPath, uuid: DBusStr):
        await self._trust_device(str(device))

    @dbus_method()
    async def RequestConfirmation(self, device: DBusObjectPath, passkey: DBusUInt32):
        await self._trust_device(str(device))

    @dbus_method()
    async def RequestAuthorization(self, device: DBusObjectPath):
        await self._trust_device(str(device))

