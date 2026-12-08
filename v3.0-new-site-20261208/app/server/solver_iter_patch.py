"""运行时把 URock 求解器的迭代上限降下来（**不改插件文件**），用于"迭代轮数敏感性"实验。

为什么要做这件事
----------------
求解器的停止判据是 ``eps < THRESHOLD_ITERATIONS``（1e-4），但实测 500 轮跑完时
eps 仍有 **0.0025–0.0039**（从未收敛）→ 也就是说**每次都是跑满 500 轮的硬上限**，
这一块实测要 13 分钟（120° 档 787 s）。

插件的迭代上限是**参数一路传下来**的：

    urock_processing_algorithm_dep.processAlgorithm   # 读本模块的 MAX_ITERATIONS
      → MainCalculation.mainCalculation(maxIterations=...)
        → WindSolver.solver(maxIterations=...)        # for N in range(maxIterations)

这些模块在**调用时**读各自的模块级全局量，所以只要把 ``MAX_ITERATIONS`` 改掉就生效；
而插件模块是惰性导入的（provider 按需 import），因此这里用一个后台轮询线程反复扫
``sys.modules``，模块一出现就立刻改写。

开关
----
环境变量 ``LW_SOLVER_ITERS``：留空或 0 = **完全不接管**（行为与原来一致）；
设成 250 之类的整数 = 把上限降到该值（日志里会打印 ``Iteration N (max 250)`` 以验证生效）。
"""

from __future__ import annotations

import os
import sys
import threading
import time

_lock = threading.Lock()
_state: dict = {"limit": 0, "patched": [], "thread": None}


def _sweep(limit: int) -> list[str]:
    """把 URock 各模块的 MAX_ITERATIONS（以及 solver 的默认参数）改成 limit。"""
    hits: list[str] = []
    for name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        path = getattr(mod, "__file__", None) or ""
        if "URock" not in path:                     # 只看 URock 插件自己的模块
            continue
        cur = getattr(mod, "MAX_ITERATIONS", None)
        if cur is not None and cur != limit:
            try:
                mod.MAX_ITERATIONS = limit
                hits.append(f"{name}.MAX_ITERATIONS")
            except Exception:                       # noqa: BLE001
                pass
        fn = getattr(mod, "solver", None)
        # ① 替换函数对象本身：插件是 `WindSolver.solver(...)` 属性查找，
        #    替换后必然生效（实测：只改 MAX_ITERATIONS 全局量**不生效** ——
        #    调用链在定义时就绑定了 500）。
        if callable(fn) and getattr(fn, "_lw_iter_limit", None) != limit:
            def _make(orig, lim):
                def wrapper(*a, **kw):
                    kw["maxIterations"] = lim          # 强制覆盖调用方传的值
                    return orig(*a, **kw)
                wrapper._lw_iter_limit = lim
                wrapper.__wrapped__ = orig
                return wrapper
            try:
                mod.solver = _make(fn, limit)
                hits.append(f"{name}.solver(forced)")
            except Exception:                       # noqa: BLE001
                pass
        # ② 顺手把 solver 的默认参数也改掉（对有别的调用路径的情况兜底）
        defaults = getattr(getattr(mod, "solver", None), "__defaults__", None)
        if (defaults and len(defaults) >= 2 and defaults[0] != limit
                and getattr(mod.solver, "__wrapped__", None) is not None):
            try:
                mod.solver.__wrapped__.__defaults__ = (limit,) + tuple(defaults[1:])
            except Exception:                       # noqa: BLE001
                pass
    return hits


def install(limit: int | None = None, poll_seconds: float = 2.0,
            timeout_minutes: float = 90.0) -> dict:
    """按需接管求解器迭代上限；返回一份可直接打印的摘要。"""
    limit = int(limit or os.environ.get("LW_SOLVER_ITERS") or 0)
    if limit <= 0:
        return {"enabled": False}

    with _lock:
        _state["limit"] = limit
        hits = _sweep(limit)
        for h in hits:
            if h not in _state["patched"]:
                _state["patched"].append(h)
        already = _state["thread"] is not None

    if not already:
        def worker() -> None:
            t0 = time.time()
            while time.time() - t0 < timeout_minutes * 60:
                new = _sweep(limit)
                if new:
                    with _lock:
                        for h in new:
                            if h not in _state["patched"]:
                                _state["patched"].append(h)
                time.sleep(poll_seconds)

        th = threading.Thread(target=worker, name="lw-solver-iter", daemon=True)
        th.start()
        with _lock:
            _state["thread"] = th

    return {"enabled": True, "limit": limit, "patched_now": hits}


def summary() -> dict:
    with _lock:
        return {"limit": _state["limit"], "patched": list(_state["patched"])}
