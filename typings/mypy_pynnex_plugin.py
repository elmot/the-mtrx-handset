"""Mypy plugin injecting PynneX @with_worker members from typings/pynnex/__init__.pyi."""

from __future__ import annotations

from collections.abc import Callable

from mypy.nodes import TypeInfo
from mypy.plugin import ClassDefContext, Plugin
from mypy.types import Instance

_WORKER_DECORATORS = frozenset({"pynnex.with_worker", "pynnex.nx_with_worker"})


def _apply_worker_mixin(ctx: ClassDefContext) -> bool:
    sym = ctx.api.lookup_fully_qualified_or_none("pynnex.NxWorker")
    if sym is None or not isinstance(sym.node, TypeInfo):
        return False

    worker_info = sym.node
    cls_info = ctx.cls.info
    if worker_info in cls_info.mro:
        return True

    worker_inst = Instance(worker_info, [])
    if len(cls_info.bases) == 1 and cls_info.bases[0].type.fullname == "builtins.object":
        cls_info.bases = [worker_inst]
    else:
        cls_info.bases.append(worker_inst)

    # Place NxWorker right before builtins.object in MRO so cls inherits all
    # @with_worker members (start/stop/queue_task/started/stopped/state).
    insert_at = len(cls_info.mro)
    for idx, base in enumerate(cls_info.mro):
        if base.fullname == "builtins.object":
            insert_at = idx
            break
    cls_info.mro.insert(insert_at, worker_info)
    return True


class PynnexPlugin(Plugin):
    def get_class_decorator_hook_2(
        self, fullname: str
    ) -> Callable[[ClassDefContext], bool] | None:
        if fullname in _WORKER_DECORATORS:
            return _apply_worker_mixin
        return None


def plugin(version: str) -> type[Plugin]:
    return PynnexPlugin
