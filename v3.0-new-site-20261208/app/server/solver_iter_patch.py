"""Lower the URock solver's iteration cap at runtime (**without changing plugin files**), for 'iteration-count sensitivity' experiments.

Why this is done
----------------
The solver's stopping criterion is ``eps < THRESHOLD_ITERATIONS`` (1e-4), but measured
after a full 500-iteration run eps is still **0.0025–0.0039** (never converged) → that is,
**every run always runs into the hard cap of 500 iterations**, and this block takes
13 minutes in measurement (787 s for the 120° tier).

The plugin's iteration cap is **passed all the way down as a parameter**:

    urock_processing_algorithm_dep.processAlgorithm   # reads MAX_ITERATIONS from this module
      → MainCalculation.mainCalculation(maxIterations=...)
        → WindSolver.solver(maxIterations=...)        # for N in range(maxIterations)

These modules read their own module-level globals **at call time**, so changing
``MAX_ITERATIONS`` alone takes effect; and plugin modules are imported lazily (the
provider imports them on demand), so a background polling thread repeatedly scans
``sys.modules`` here and rewrites a module the moment it appears.

Switch
------
Environment variable ``LW_SOLVER_ITERS``: empty or 0 = **take no control at all**
(behaviour the same as before); set to an integer such as 250 = lower the cap to that
value (the log prints ``Iteration N (max 250)`` to confirm it took effect).
"""

from __future__ import annotations

import os
import sys
import threading
import time

_lock = threading.Lock()
_state: dict = {"limit": 0, "patched": [], "thread": None}


def _sweep(limit: int) -> list[str]:
    """Set MAX_ITERATIONS (and the solver's default argument) of each URock module to limit."""
    hits: list[str] = []
    for name, mod in list(sys.modules.items()):
        if mod is None:
            continue
        path = getattr(mod, "__file__", None) or ""
        if "URock" not in path:                     # only the URock plugin's own modules
            continue
        cur = getattr(mod, "MAX_ITERATIONS", None)
        if cur is not None and cur != limit:
            try:
                mod.MAX_ITERATIONS = limit
                hits.append(f"{name}.MAX_ITERATIONS")
            except Exception:                       # noqa: BLE001
                pass
        fn = getattr(mod, "solver", None)
        # ① Replace the function object itself: the plugin does a `WindSolver.solver(...)`
        #    attribute lookup, so the replacement invariably takes effect (measured:
        #    changing only the MAX_ITERATIONS global **does not take effect** — the
        #    call chain binds 500 at definition time).
        if callable(fn) and getattr(fn, "_lw_iter_limit", None) != limit:
            def _make(orig, lim):
                def wrapper(*a, **kw):
                    kw["maxIterations"] = lim          # force-override the caller's value
                    return orig(*a, **kw)
                wrapper._lw_iter_limit = lim
                wrapper.__wrapped__ = orig
                return wrapper
            try:
                mod.solver = _make(fn, limit)
                hits.append(f"{name}.solver(forced)")
            except Exception:                       # noqa: BLE001
                pass
        # ② Also patch the solver's default arguments (fallback in case other call paths exist)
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
    """Take over the solver iteration cap on demand; returns a summary that can be printed directly."""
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
