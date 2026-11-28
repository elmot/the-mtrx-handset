"""BlueZ D-Bus adapter and device pairing manager for nokia-ui."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import queue
import threading
from typing import Any

from dbus_fast import BusType, DBusError, Message, MessageType, Variant
from dbus_fast.aio import MessageBus
from pynnex import NxConnectionType, signal, slot, with_worker

from bluetooth_authorization_agent import BluezAgent, trust_device

_LOGGER = logging.getLogger(__name__)

DEFAULT_BT_NAME = "THE MTRX HANDSET"

BLUEZ_BUS_NAME = "org.bluez"
BLUEZ_ADAPTER_PATH = "/org/bluez/hci0"
BLUEZ_ADAPTER_IFACE = "org.bluez.Adapter1"
BLUEZ_DEVICE_IFACE = "org.bluez.Device1"
DBUS_IFACE = "org.freedesktop.DBus"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"


def _unwrap(value: Any) -> Any:
    return value.value if isinstance(value, Variant) else value


async def _default_system_bus() -> MessageBus:
    return await MessageBus(bus_type=BusType.SYSTEM).connect()


@with_worker
class BluezManager:
    """Hosts org.bluez.Agent1 and manages Adapter1/Device1 pairing on system D-Bus."""

    def __init__(
        self,
        out_queue: queue.SimpleQueue[tuple[str, object]] | None = None,
        *,
        bus_factory: Callable[[], Awaitable[MessageBus]] | None = None,
    ) -> None:
        self.out_queue = out_queue
        self._bus_factory = bus_factory or _default_system_bus
        self.bus: MessageBus | None = None
        self.agent: BluezAgent | None = None
        self.local_name: str = DEFAULT_BT_NAME
        self.bonded: bool = False
        self.bonded_path: str = ""
        self.bonded_name: str = ""
        self.bonded_addr: str = ""
        self.pairing_active: bool = False

        self._cmd_lock = threading.Lock()
        self._worker_ready = False
        self._pending_commands: list[str] = []
        self._tasks: set[asyncio.Task[Any]] = set()

        self.started.connect(self, self._on_started)
        self.stopped.connect(self, self._on_stopped)
        self._command.connect(
            self, self._on_command, conn_type=NxConnectionType.QUEUED_CONNECTION
        )

        if self.out_queue is not None:
            q = self.out_queue
            self.bond_state_changed.connect(
                lambda bonded, name, addr, pairing, local: q.put(
                    ("BluezBondState", (bonded, name, addr, pairing, local))
                )
            )
            self.pairing_succeeded.connect(
                lambda name, addr: q.put(("BluezPairingSuccess", (name, addr)))
            )
            self.pairing_failed.connect(lambda: q.put(("BluezPairFailed", None)))

    @signal
    def bond_state_changed(
        self,
        bonded: bool,
        bonded_name: str,
        bonded_addr: str,
        pairing_active: bool,
        local_name: str,
        /,
    ):
        """Emitted when Bluetooth bonding, adapter alias, or pairing state changes."""

    @signal
    def pairing_succeeded(self, dev_name: str, dev_addr: str, /):
        """Emitted when a new peer finishes pairing."""

    @signal
    def pairing_failed(self):
        """Emitted when enabling pairing/discoverability fails."""

    @signal
    def _command(self, action: str, /):
        """Internal command signal queued onto the worker's asyncio loop."""

    def _spawn_task(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                _LOGGER.warning("BluezManager background task failed: %s", exc)

        task.add_done_callback(_done)

    @slot
    async def _on_started(self) -> None:
        await self._setup()
        with self._cmd_lock:
            self._worker_ready = True
            pending = list(self._pending_commands)
            self._pending_commands.clear()
        for action in pending:
            await self._handle_command(action)

    @slot
    async def _on_stopped(self) -> None:
        with self._cmd_lock:
            self._worker_ready = False
            self._pending_commands.clear()

        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        if self.agent is not None:
            self.agent.unexport()
            self.agent = None

        if self.bus is not None:
            try:
                self.bus.remove_message_handler(self._on_dbus_message)
            except Exception:
                pass
            try:
                self.bus.disconnect()
            except Exception:
                pass
            self.bus = None

    @slot
    async def _on_command(self, action: str) -> None:
        await self._handle_command(action)

    async def _handle_command(self, action: str) -> None:
        if action == "start_pairing":
            await self._do_start_pairing()
        elif action == "stop_pairing":
            await self._do_stop_pairing()
        elif action == "unpair_all":
            await self._do_unpair_all()

    def _dispatch_command(self, action: str) -> None:
        with self._cmd_lock:
            if not self._worker_ready:
                self._pending_commands.append(action)
                return
        self._command.emit(action)

    async def _add_match(self, rule: str) -> None:
        if self.bus is None:
            return
        try:
            await self.bus.call(
                Message(
                    destination=DBUS_IFACE,
                    path="/org/freedesktop/DBus",
                    interface=DBUS_IFACE,
                    member="AddMatch",
                    signature="s",
                    body=[rule],
                )
            )
        except (DBusError, OSError) as exc:
            _LOGGER.warning("Failed to add D-Bus match rule %s: %s", rule, exc)

    async def _setup(self) -> None:
        try:
            self.bus = await self._bus_factory()
        except (DBusError, OSError) as exc:
            _LOGGER.warning("Failed to connect to system D-Bus: %s", exc)
            return

        self.agent = BluezAgent(self.bus)
        self.bus.add_message_handler(self._on_dbus_message)

        await self._add_match(
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.Properties',member='PropertiesChanged'"
        )
        await self._add_match(
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'"
        )
        await self._add_match(
            "type='signal',sender='org.freedesktop.DBus',"
            "interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluez'"
        )

        await self._register_agent()
        await self._scan_devices()

    def _on_dbus_message(self, msg: Message) -> bool:
        if msg.message_type != MessageType.SIGNAL:
            return False

        iface = msg.interface
        member = msg.member
        body = msg.body or []

        if (
            iface == DBUS_IFACE
            and member == "NameOwnerChanged"
            and len(body) >= 3
            and str(body[0]) == BLUEZ_BUS_NAME
        ):
            self._spawn_task(
                self._on_name_owner_changed(str(body[0]), str(body[1]), str(body[2]))
            )
        elif (
            iface == DBUS_PROP_IFACE
            and member == "PropertiesChanged"
            and len(body) >= 3
        ):
            self._spawn_task(
                self._on_properties_changed(
                    str(body[0]), body[1], body[2], path=msg.path or ""
                )
            )
        elif (
            iface == DBUS_OM_IFACE
            and member == "InterfacesRemoved"
            and len(body) >= 2
        ):
            self._spawn_task(self._on_interfaces_removed(str(body[0]), body[1]))

        return False

    def _emit_bond_state(self) -> None:
        self.bond_state_changed.emit(
            self.bonded,
            self.bonded_name,
            self.bonded_addr,
            self.pairing_active,
            self.local_name,
        )

    async def _register_agent(self) -> None:
        if self.agent is not None:
            await self.agent.register()

    async def _set_adapter_prop(self, prop: str, val: Variant) -> bool:
        if self.bus is None:
            return False
        try:
            reply = await self.bus.call(
                Message(
                    destination=BLUEZ_BUS_NAME,
                    path=BLUEZ_ADAPTER_PATH,
                    interface=DBUS_PROP_IFACE,
                    member="Set",
                    signature="ssv",
                    body=[BLUEZ_ADAPTER_IFACE, prop, val],
                )
            )
            return reply is not None and reply.message_type == MessageType.METHOD_RETURN
        except (DBusError, OSError):
            return False

    async def _trust_device(self, dev_path: str) -> None:
        await trust_device(self.bus, dev_path)

    @staticmethod
    def _mac_from_path(dev_path: str) -> str:
        idx = dev_path.find("dev_")
        if idx < 0:
            return ""
        return dev_path[idx + 4 :].replace("_", ":")

    async def _fetch_device_info(self, dev_path: str) -> tuple[str, str]:
        addr = self._mac_from_path(dev_path)
        name = ""
        if self.bus is not None:
            try:
                reply = await self.bus.call(
                    Message(
                        destination=BLUEZ_BUS_NAME,
                        path=dev_path,
                        interface=DBUS_PROP_IFACE,
                        member="GetAll",
                        signature="s",
                        body=[BLUEZ_DEVICE_IFACE],
                    )
                )
                if (
                    reply is not None
                    and reply.message_type == MessageType.METHOD_RETURN
                    and reply.body
                ):
                    d = reply.body[0]
                    if "Address" in d and str(_unwrap(d["Address"])):
                        addr = str(_unwrap(d["Address"]))
                    if "Alias" in d and str(_unwrap(d["Alias"])):
                        name = str(_unwrap(d["Alias"]))
                    elif "Name" in d and str(_unwrap(d["Name"])):
                        name = str(_unwrap(d["Name"]))
            except (DBusError, OSError):
                pass
        return (name or addr, addr)

    async def _get_managed_objects(self) -> dict[str, dict[str, dict[str, Any]]] | None:
        if self.bus is None:
            return None
        try:
            reply = await self.bus.call(
                Message(
                    destination=BLUEZ_BUS_NAME,
                    path="/",
                    interface=DBUS_OM_IFACE,
                    member="GetManagedObjects",
                )
            )
            if (
                reply is not None
                and reply.message_type == MessageType.METHOD_RETURN
                and reply.body
            ):
                return reply.body[0]
        except (DBusError, OSError):
            pass
        return None

    async def _scan_devices(self) -> None:
        managed = await self._get_managed_objects()
        if managed is None:
            return

        found_bonded = False
        found_path = ""
        found_name = ""
        found_addr = ""

        for path, ifaces in managed.items():
            p = str(path)
            if p == BLUEZ_ADAPTER_PATH:
                aprops = ifaces.get(BLUEZ_ADAPTER_IFACE)
                if aprops:
                    if "Alias" in aprops and str(_unwrap(aprops["Alias"])):
                        self.local_name = str(_unwrap(aprops["Alias"]))
                    if "Discoverable" in aprops:
                        self.pairing_active = bool(_unwrap(aprops["Discoverable"]))
            elif "/org/bluez/hci0/dev_" in p:
                dprops = ifaces.get(BLUEZ_DEVICE_IFACE)
                if dprops and bool(_unwrap(dprops.get("Paired", False))):
                    if not bool(_unwrap(dprops.get("Trusted", False))):
                        await self._trust_device(p)
                    if not found_bonded:
                        found_bonded = True
                        found_path = p
                        found_addr = str(_unwrap(dprops.get("Address", ""))) or self._mac_from_path(p)
                        found_name = (
                            str(_unwrap(dprops.get("Alias", "")))
                            or str(_unwrap(dprops.get("Name", "")))
                            or found_addr
                        )

        self.bonded = found_bonded
        self.bonded_path = found_path
        self.bonded_name = found_name
        self.bonded_addr = found_addr
        self._emit_bond_state()

    async def _on_name_owner_changed(
        self, _name: str, _old: str, new_owner: str
    ) -> None:
        if new_owner:
            await self._register_agent()
            await self._scan_devices()
        else:
            self.pairing_active = False
            self._emit_bond_state()

    async def _on_properties_changed(
        self, iface: str, changed: dict[str, Any], _invalidated: list[Any], path: str = ""
    ) -> None:
        if iface == BLUEZ_ADAPTER_IFACE and path == BLUEZ_ADAPTER_PATH:
            notify = False
            if "Discoverable" in changed:
                disc = bool(_unwrap(changed["Discoverable"]))
                self.pairing_active = disc
                if not disc:
                    await self._set_adapter_prop("Pairable", Variant("b", False))
                notify = True
            if "Alias" in changed and str(_unwrap(changed["Alias"])):
                self.local_name = str(_unwrap(changed["Alias"]))
                notify = True
            if notify:
                self._emit_bond_state()
        elif iface == BLUEZ_DEVICE_IFACE and "/org/bluez/hci0/dev_" in path:
            if "Paired" in changed:
                if bool(_unwrap(changed["Paired"])):
                    await self._trust_device(path)
                    dev_name, dev_addr = await self._fetch_device_info(path)
                    self.bonded = True
                    self.bonded_path = path
                    self.bonded_name = dev_name
                    self.bonded_addr = dev_addr
                    await self._do_stop_pairing()
                    self.pairing_succeeded.emit(dev_name, dev_addr)
                    self._emit_bond_state()
                else:
                    await self._scan_devices()
            elif self.bonded and path == self.bonded_path:
                if "Alias" in changed and str(_unwrap(changed["Alias"])):
                    self.bonded_name = str(_unwrap(changed["Alias"]))
                    self._emit_bond_state()
                elif "Name" in changed and str(_unwrap(changed["Name"])):
                    self.bonded_name = str(_unwrap(changed["Name"]))
                    self._emit_bond_state()

    async def _on_interfaces_removed(self, obj_path: str, _ifaces: list[Any]) -> None:
        if "/org/bluez/hci0/dev_" in str(obj_path):
            await self._scan_devices()

    async def _do_start_pairing(self) -> None:
        ok = await self._set_adapter_prop(
            "Pairable", Variant("b", True)
        ) and await self._set_adapter_prop("Discoverable", Variant("b", True))
        if ok:
            self.pairing_active = True
            self._emit_bond_state()
        else:
            self.pairing_active = False
            self.pairing_failed.emit()

    async def _do_stop_pairing(self) -> None:
        await self._set_adapter_prop("Discoverable", Variant("b", False))
        await self._set_adapter_prop("Pairable", Variant("b", False))
        self.pairing_active = False
        self._emit_bond_state()

    async def _do_unpair_all(self) -> None:
        if self.bus is None:
            return
        managed = await self._get_managed_objects()
        if managed is not None:
            for path in list(managed.keys()):
                if "/org/bluez/hci0/dev_" in str(path):
                    try:
                        await self.bus.call(
                            Message(
                                destination=BLUEZ_BUS_NAME,
                                path=BLUEZ_ADAPTER_PATH,
                                interface=BLUEZ_ADAPTER_IFACE,
                                member="RemoveDevice",
                                signature="o",
                                body=[str(path)],
                            )
                        )
                    except (DBusError, OSError):
                        pass
        self.bonded = False
        self.bonded_path = ""
        self.bonded_name = ""
        self.bonded_addr = ""
        self._emit_bond_state()

    def start_pairing(self) -> None:
        self._dispatch_command("start_pairing")

    def stop_pairing(self) -> None:
        self._dispatch_command("stop_pairing")

    def unpair_all(self) -> None:
        self._dispatch_command("unpair_all")

