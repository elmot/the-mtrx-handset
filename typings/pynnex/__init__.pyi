import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from enum import Enum
import threading
from typing import Any, Concatenate, Generic, ParamSpec, TypeVar, overload

_P = ParamSpec("_P")
_T = TypeVar("_T")
_F = TypeVar("_F", bound=Callable[..., Any])
_C = TypeVar("_C", bound=type[Any])

class NxConnectionType(Enum):
    AUTO_CONNECTION = ...
    DIRECT_CONNECTION = ...
    QUEUED_CONNECTION = ...

class WorkerState(Enum):
    CREATED = ...
    STARTING = ...
    STARTED = ...
    STOPPING = ...
    STOPPED = ...

class NxEmitterConstants:
    THREAD: str
    AFFINITY: str
    LOOP: str
    WEAK_DEFAULT: str

class NxWorkerConstants:
    STOPPED_DONE_FUT: str

class NxConnection:
    receiver_ref: Any
    listener_func: Callable[..., Any]
    conn_type: NxConnectionType
    is_weak: bool
    is_bound: bool
    is_coro_listener: bool
    is_one_shot: bool
    def get_receiver(self) -> Any: ...
    def is_valid(self) -> bool: ...
    def get_listener_to_call(self) -> Callable[..., Any] | None: ...

class NxEmitterObserver:
    call_attempts: int
    def __init__(self) -> None: ...
    def on_slot_call_attempt(self, listener: Any, *args: Any, **kwargs: Any) -> None: ...
    def on_slot_call_direct_done(
        self,
        listener: Any,
        result: Any = None,
        error: BaseException | None = None,
    ) -> None: ...
    def on_emit_finished(self, total_attempts: int) -> None: ...

class NxEmitter(Generic[_P]):
    connections: list[NxConnection]
    owner: Any
    connections_lock: threading.RLock
    def __init__(self) -> None: ...
    @overload
    def connect(
        self,
        receiver_or_listener: Callable[_P, Any],
        listener: None = None,
        conn_type: NxConnectionType = ...,
        weak: bool | None = None,
        one_shot: bool = False,
    ) -> Any: ...
    @overload
    def connect(
        self,
        receiver_or_listener: object,
        listener: Callable[_P, Any],
        conn_type: NxConnectionType = ...,
        weak: bool | None = None,
        one_shot: bool = False,
    ) -> Any: ...
    def disconnect(
        self,
        receiver: object | None = None,
        listener: Callable[..., Any] | None = None,
    ) -> int: ...
    def emit(self, *args: _P.args, **kwargs: _P.kwargs) -> None: ...
    def publish(self, *args: _P.args, **kwargs: _P.kwargs) -> None: ...

class _NxEmitterProperty(Generic[_P]):
    emitter_name: str
    @overload
    def __get__(
        self, obj: None, objtype: type[Any] | None = None
    ) -> _NxEmitterProperty[_P]: ...
    @overload
    def __get__(self, obj: Any, objtype: type[Any] | None = None) -> NxEmitter[_P]: ...

class NxWorker:
    """Type-checking mixin describing attributes injected by @with_worker."""

    state: WorkerState
    @property
    def started(self) -> NxEmitter[...]: ...
    @property
    def stopped(self) -> NxEmitter[[]]: ...
    def start(self, *args: Any, **kwargs: Any) -> None: ...
    def stop(self, wait: bool = True, timeout: float | None = None) -> bool: ...
    @overload
    def queue_task(self, maybe_coro: Coroutine[Any, Any, _T]) -> asyncio.Future[_T]: ...
    @overload
    def queue_task(
        self, maybe_coro: Callable[[], Coroutine[Any, Any, _T]]
    ) -> asyncio.Future[_T]: ...
    @overload
    def queue_task(self, maybe_coro: Callable[[], _T]) -> asyncio.Future[_T]: ...

def nx_emitter(func: Callable[Concatenate[Any, _P], Any]) -> _NxEmitterProperty[_P]: ...
def nx_listener(func: _F) -> _F: ...

@overload
def nx_with_emitters(
    cls: _C, *, loop: asyncio.AbstractEventLoop | None = None, weak_default: bool = True
) -> _C: ...
@overload
def nx_with_emitters(
    cls: None = None,
    *,
    loop: asyncio.AbstractEventLoop | None = None,
    weak_default: bool = True,
) -> Callable[[_C], _C]: ...

def nx_with_worker(cls: _C) -> _C: ...
def nx_property(func: Any) -> Any: ...
def nx_log_and_raise_error(
    logger: Any, exc_type: type[BaseException], message: str
) -> None: ...
async def nx_graceful_shutdown() -> None: ...

with_emitters = nx_with_emitters
emitter = nx_emitter
listener = nx_listener
with_worker = nx_with_worker

with_signals = nx_with_emitters
signal = nx_emitter
slot = nx_listener

with_publishers = nx_with_emitters
publisher = nx_emitter
subscriber = nx_listener

__all__ = [
    "nx_with_emitters",
    "nx_emitter",
    "nx_listener",
    "with_emitters",
    "emitter",
    "listener",
    "with_signals",
    "signal",
    "slot",
    "with_publishers",
    "publisher",
    "subscriber",
    "nx_with_worker",
    "NxWorker",
    "NxWorkerConstants",
    "WorkerState",
    "with_worker",
    "nx_property",
    "nx_log_and_raise_error",
    "nx_graceful_shutdown",
    "NxConnectionType",
    "NxConnection",
    "NxEmitterConstants",
    "NxEmitter",
    "NxEmitterObserver",
]
