"""Sysfs battery monitor and BlueZ GATT Battery Service (0x180F) agent."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
import os
import socket
import threading
from typing import Annotated, Any, Protocol

from dbus_fast import BusType, DBusError, Message, MessageType, PropertyAccess, Variant
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import (
    DBusBool,
    DBusBytes,
    DBusDict,
    DBusObjectPath,
    DBusSignature,
    DBusStr,
)
from dbus_fast.service import ServiceInterface, dbus_method, dbus_property
from pynnex import NxConnectionType, signal, slot, with_worker

_LOGGER = logging.getLogger(__name__)

POWER_SUPPLY_DIR = "/sys/class/power_supply"
DEFAULT_POLL_INTERVAL_SEC = 10
NETLINK_KOBJECT_UEVENT = 15

LOW_BATTERY_THRESHOLD_PERCENT = 15
LOW_BATTERY_VIBRATE_POWER_PERCENT = 30
LOW_BATTERY_VIBRATE_ON_MS = 300
LOW_BATTERY_VIBRATE_OFF_MS = 300
LOW_BATTERY_VIBRATE_LOOPS = 5

GATT_APP_PATH = "/org/nokia/BtGatt"
GATT_SVC_PATH = "/org/nokia/BtGatt/service0"
GATT_CHAR_LEVEL_PATH = "/org/nokia/BtGatt/service0/char0"
GATT_CHAR_POWER_PATH = "/org/nokia/BtGatt/service0/char1"
GATT_CHAR_STATUS_PATH = "/org/nokia/BtGatt/service0/char2"

GATT_BAS_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
GATT_CHAR_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
GATT_CHAR_POWER_UUID = "00002a1a-0000-1000-8000-00805f9b34fb"
GATT_CHAR_STATUS_UUID = "00002bed-0000-1000-8000-00805f9b34fb"

BLUEZ_BUS_NAME = "org.bluez"
BLUEZ_ADAPTER_PATH = "/org/bluez/hci0"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHRC_IFACE = "org.bluez.GattCharacteristic1"
GATT_MANAGER_IFACE = "org.bluez.GattManager1"
DBUS_IFACE = "org.freedesktop.DBus"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"

DBusStrList = Annotated[list[str], DBusSignature("as")]
DBusManagedObjects = Annotated[
    dict[str, dict[str, dict[str, Variant]]], DBusSignature("a{oa{sa{sv}}}")
]


class PatternVibrator(Protocol):
    async def play_pattern(
        self,
        power_percent: float,
        on_ms: int,
        off_ms: int,
        loops: int,
    ) -> None: ...


@dataclass(frozen=True)
class BatteryState:
    percent: int
    present: bool = True
    charging: bool = False
    discharging: bool = True
    full: bool = False
    ext_power: bool = False

    @property
    def charger_connected(self) -> bool:
        return self.ext_power or self.charging or self.full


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


async def _default_system_bus() -> MessageBus:
    return await MessageBus(bus_type=BusType.SYSTEM).connect()


class _GattBatteryService(ServiceInterface):
    """BlueZ org.bluez.GattService1 for Battery Service (0x180F)."""

    def __init__(self, path: str = GATT_SVC_PATH) -> None:
        super().__init__(GATT_SERVICE_IFACE)
        self.path = path

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> DBusStr:
        return GATT_BAS_UUID

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> DBusBool:
        return True

    def get_properties(self) -> dict[str, Variant]:
        return {
            "UUID": Variant("s", GATT_BAS_UUID),
            "Primary": Variant("b", True),
        }


class _GattBatteryCharacteristic(ServiceInterface):
    """BlueZ org.bluez.GattCharacteristic1 supporting read and notify."""

    def __init__(
        self,
        path: str,
        uuid: str,
        service_path: str,
        value_getter: Callable[[bool], bytes],
    ) -> None:
        super().__init__(GATT_CHRC_IFACE)
        self.path = path
        self.uuid = uuid
        self.service_path = service_path
        self._value_getter = value_getter
        self.notifying = False

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> DBusStr:
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> DBusObjectPath:
        return self.service_path

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> DBusStrList:
        return ["read", "notify"]

    @dbus_property(access=PropertyAccess.READ)
    def Value(self) -> DBusBytes:
        return self._value_getter(True)

    def get_properties(self, *, refresh: bool = False) -> dict[str, Variant]:
        return {
            "UUID": Variant("s", self.uuid),
            "Service": Variant("o", self.service_path),
            "Flags": Variant("as", ["read", "notify"]),
            "Value": Variant("ay", self._value_getter(refresh)),
        }

    @dbus_method()
    def ReadValue(self, _options: DBusDict) -> DBusBytes:
        return self._value_getter(True)

    @dbus_method()
    def StartNotify(self):
        self.notifying = True

    @dbus_method()
    def StopNotify(self):
        self.notifying = False

    def notify_value_changed(self) -> None:
        if not self.notifying:
            return
        self.emit_properties_changed({"Value": self._value_getter(False)})


class _GattBatteryApplication(ServiceInterface):
    """D-Bus ObjectManager root exporting Battery Service and its characteristics."""

    def __init__(
        self,
        service: _GattBatteryService,
        characteristics: list[_GattBatteryCharacteristic],
        refresh_cb: Callable[[], Any],
        path: str = GATT_APP_PATH,
    ) -> None:
        super().__init__(DBUS_OM_IFACE)
        self.path = path
        self.service = service
        self.characteristics = characteristics
        self._refresh_cb = refresh_cb

    @dbus_method()
    def GetManagedObjects(self) -> DBusManagedObjects:
        self._refresh_cb()
        managed: dict[str, dict[str, dict[str, Variant]]] = {
            self.service.path: {GATT_SERVICE_IFACE: self.service.get_properties()}
        }
        for chrc in self.characteristics:
            managed[chrc.path] = {GATT_CHRC_IFACE: chrc.get_properties(refresh=False)}
        return managed


@with_worker
class BatteryMonitorAgent:
    """In-process PynneX daemon monitoring battery/charger, GATT (0x180F), and low-battery alert."""

    def __init__(
        self,
        *,
        vibrator: PatternVibrator | None = None,
        power_supply_dir: str = POWER_SUPPLY_DIR,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        enable_gatt: bool = True,
        bus_factory: Callable[[], Awaitable[MessageBus]] | None = None,
        low_battery_threshold: int = LOW_BATTERY_THRESHOLD_PERCENT,
        vibrate_power_percent: float = LOW_BATTERY_VIBRATE_POWER_PERCENT,
        vibrate_on_ms: int = LOW_BATTERY_VIBRATE_ON_MS,
        vibrate_off_ms: int = LOW_BATTERY_VIBRATE_OFF_MS,
        vibrate_loops: int = LOW_BATTERY_VIBRATE_LOOPS,
    ) -> None:
        self._vibrator = vibrator
        self._power_supply_dir = power_supply_dir
        self._poll_interval_sec = poll_interval_sec
        self._enable_gatt = enable_gatt
        self._bus_factory = bus_factory or _default_system_bus
        self._low_battery_threshold = low_battery_threshold
        self._vibrate_power_percent = vibrate_power_percent
        self._vibrate_on_ms = vibrate_on_ms
        self._vibrate_off_ms = vibrate_off_ms
        self._vibrate_loops = vibrate_loops

        self._lock = threading.Lock()
        self.battery_state: BatteryState | None = None

        self.bus: MessageBus | None = None
        self._gatt_app: _GattBatteryApplication | None = None
        self._gatt_service: _GattBatteryService | None = None
        self._gatt_chars: list[_GattBatteryCharacteristic] = []
        self._gatt_registered = False
        self._gatt_registering = False
        self._uevent_sock: socket.socket | None = None
        self._poll_task: asyncio.Task[Any] | None = None
        self._alert_task: asyncio.Task[Any] | None = None
        self._low_battery_alerted = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._worker_ready = False

        self.started.connect(self, self._on_started)
        self.stopped.connect(self, self._on_stopped)
        self._notify_gatt.connect(
            self, self._on_notify_gatt, conn_type=NxConnectionType.QUEUED_CONNECTION
        )
        self._state_updated.connect(
            self, self._on_state_updated, conn_type=NxConnectionType.QUEUED_CONNECTION
        )

    @signal
    def battery_state_changed(self, state: BatteryState, /):
        """Emitted when battery percentage or charger status changes."""

    @signal
    def low_battery_alert(self, percent: int, /):
        """Emitted once when charge drops below threshold while charger is disconnected."""

    @signal
    def _notify_gatt(self):
        """Internal signal queued onto the worker loop to emit GATT notifications."""

    @signal
    def _state_updated(self, state: BatteryState, /):
        """Internal signal queued onto the worker loop to evaluate low-battery alert."""

    def _spawn_task(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                _LOGGER.warning("BatteryMonitorAgent background task failed: %s", exc)

        task.add_done_callback(_done)

    def _state_for_gatt(self, refresh: bool = False) -> BatteryState:
        if refresh:
            fresh = self.poll_once()
            if fresh is not None:
                return fresh
        with self._lock:
            if self.battery_state is not None:
                return self.battery_state
        fresh = self.poll_once()
        if fresh is not None:
            return fresh
        return BatteryState(percent=0, present=False, discharging=False)

    def poll_once(self, *, force_emit: bool = False) -> BatteryState | None:
        """Read sysfs power_supply and emit state/GATT/low-battery updates on change."""
        new_state = read_power_supply(self._power_supply_dir)
        if new_state is None:
            return None

        with self._lock:
            changed = new_state != self.battery_state
            self.battery_state = new_state

        if changed or force_emit:
            self.battery_state_changed.emit(new_state)
            if changed and self._gatt_chars and self._worker_ready:
                self._notify_gatt.emit()
            if self._worker_ready:
                self._state_updated.emit(new_state)

        return new_state

    def _cancel_alert_task(self) -> None:
        task = self._alert_task
        self._alert_task = None
        if task is not None and not task.done():
            task.cancel()

    async def _run_low_battery_vibration(self) -> None:
        if self._vibrator is None:
            return
        try:
            await self._vibrator.play_pattern(
                power_percent=self._vibrate_power_percent,
                on_ms=self._vibrate_on_ms,
                off_ms=self._vibrate_off_ms,
                loops=self._vibrate_loops,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.warning("Low-battery vibration alert failed: %s", exc)
        finally:
            if self._alert_task is asyncio.current_task():
                self._alert_task = None

    @slot
    def _on_state_updated(self, state: BatteryState) -> None:
        if state.charger_connected:
            self._low_battery_alerted = False
            self._cancel_alert_task()
            return

        if (
            state.present
            and state.percent < self._low_battery_threshold
            and not self._low_battery_alerted
        ):
            self._low_battery_alerted = True
            self.low_battery_alert.emit(state.percent)
            if self._vibrator is not None:
                self._cancel_alert_task()
                self._alert_task = asyncio.create_task(
                    self._run_low_battery_vibration()
                )

    @slot
    async def _on_started(self) -> None:
        self._worker_ready = True
        self.poll_once(force_emit=True)
        if self._poll_interval_sec > 0:
            self._poll_task = asyncio.create_task(self._poll_loop())
        self._setup_uevent_watch()
        if self._enable_gatt:
            await self._setup_gatt()

    @slot
    async def _on_stopped(self) -> None:
        self._worker_ready = False

        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None

        if self._alert_task is not None:
            self._alert_task.cancel()
            try:
                await self._alert_task
            except asyncio.CancelledError:
                pass
            self._alert_task = None

        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        if self._uevent_sock is not None:
            loop = asyncio.get_running_loop()
            try:
                loop.remove_reader(self._uevent_sock.fileno())
            except Exception:
                pass
            try:
                self._uevent_sock.close()
            except OSError:
                pass
            self._uevent_sock = None

        if self.bus is not None:
            try:
                self.bus.remove_message_handler(self._on_dbus_message)
            except Exception:
                pass
            for obj in (self._gatt_app, self._gatt_service, *self._gatt_chars):
                if obj is not None:
                    try:
                        self.bus.unexport(obj.path, obj)
                    except Exception:
                        pass
            try:
                self.bus.disconnect()
            except Exception:
                pass
            self.bus = None

        self._gatt_app = None
        self._gatt_service = None
        self._gatt_chars = []
        self._gatt_registered = False
        self._gatt_registering = False

    @slot
    def _on_notify_gatt(self) -> None:
        self._emit_gatt_notifications()

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval_sec)
            self.poll_once()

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
        loop = asyncio.get_running_loop()
        loop.add_reader(sock.fileno(), self._on_uevent_readable)

    def _on_uevent_readable(self) -> None:
        if self._uevent_sock is None:
            return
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

    async def _setup_gatt(self) -> None:
        try:
            self.bus = await self._bus_factory()
        except (DBusError, OSError) as exc:
            _LOGGER.warning("Failed to connect to system D-Bus for GATT: %s", exc)
            return

        self._gatt_service = _GattBatteryService(GATT_SVC_PATH)
        self._gatt_chars = [
            _GattBatteryCharacteristic(
                GATT_CHAR_LEVEL_PATH,
                GATT_CHAR_LEVEL_UUID,
                GATT_SVC_PATH,
                lambda r: encode_gatt_battery_level(self._state_for_gatt(r)),
            ),
            _GattBatteryCharacteristic(
                GATT_CHAR_POWER_PATH,
                GATT_CHAR_POWER_UUID,
                GATT_SVC_PATH,
                lambda r: encode_gatt_power_state(self._state_for_gatt(r)),
            ),
            _GattBatteryCharacteristic(
                GATT_CHAR_STATUS_PATH,
                GATT_CHAR_STATUS_UUID,
                GATT_SVC_PATH,
                lambda r: encode_gatt_level_status(self._state_for_gatt(r)),
            ),
        ]
        self._gatt_app = _GattBatteryApplication(
            self._gatt_service,
            self._gatt_chars,
            lambda: self.poll_once(),
            GATT_APP_PATH,
        )

        self.bus.export(self._gatt_service.path, self._gatt_service)
        for chrc in self._gatt_chars:
            self.bus.export(chrc.path, chrc)
        self.bus.export(self._gatt_app.path, self._gatt_app)

        self.bus.add_message_handler(self._on_dbus_message)

        await self._add_match(
            "type='signal',sender='org.freedesktop.DBus',"
            "interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='org.bluez'"
        )
        await self._add_match(
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.ObjectManager',member='InterfacesAdded'"
        )
        await self._add_match(
            "type='signal',sender='org.bluez',"
            "interface='org.freedesktop.DBus.ObjectManager',member='InterfacesRemoved'"
        )

        await self._register_gatt_application()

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
            iface == DBUS_OM_IFACE
            and member == "InterfacesAdded"
            and len(body) >= 2
        ):
            self._spawn_task(self._on_interfaces_added(str(body[0]), body[1]))
        elif (
            iface == DBUS_OM_IFACE
            and member == "InterfacesRemoved"
            and len(body) >= 2
        ):
            self._spawn_task(self._on_interfaces_removed(str(body[0]), body[1]))

        return False

    def _emit_gatt_notifications(self) -> None:
        for chrc in self._gatt_chars:
            try:
                chrc.notify_value_changed()
            except (DBusError, OSError):
                pass

    async def _register_gatt_application(
        self, adapter_path: str = BLUEZ_ADAPTER_PATH
    ) -> None:
        if self.bus is None or self._gatt_registered or self._gatt_registering:
            return
        self._gatt_registering = True
        try:
            reply = await self.bus.call(
                Message(
                    destination=BLUEZ_BUS_NAME,
                    path=adapter_path,
                    interface=GATT_MANAGER_IFACE,
                    member="RegisterApplication",
                    signature="oa{sv}",
                    body=[GATT_APP_PATH, {}],
                )
            )
            if reply is not None and reply.message_type == MessageType.METHOD_RETURN:
                self._gatt_registered = True
            elif (
                reply is not None
                and reply.message_type == MessageType.ERROR
                and reply.error_name == "org.bluez.Error.AlreadyExists"
            ):
                self._gatt_registered = True
        except (DBusError, OSError) as exc:
            _LOGGER.warning("GATT RegisterApplication error: %s", exc)
        finally:
            self._gatt_registering = False

    async def _on_name_owner_changed(
        self, _name: str, _old: str, new_owner: str
    ) -> None:
        self._gatt_registered = False
        self._gatt_registering = False
        if new_owner:
            await self._register_gatt_application()

    async def _on_interfaces_added(self, obj_path: str, ifaces: dict[str, Any]) -> None:
        if GATT_MANAGER_IFACE in ifaces and not self._gatt_registered:
            await self._register_gatt_application(str(obj_path))

    async def _on_interfaces_removed(self, obj_path: str, ifaces: list[Any]) -> None:
        if str(obj_path) == BLUEZ_ADAPTER_PATH and GATT_MANAGER_IFACE in ifaces:
            self._gatt_registered = False
            self._gatt_registering = False

