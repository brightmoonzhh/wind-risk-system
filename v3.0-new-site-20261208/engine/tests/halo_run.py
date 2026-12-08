# -*- coding: utf-8 -*-
"""Generic sandbox runner (test bed for stage 7 "per-region block parallelism").

Relationship to the existing scaffolding
----------------------------------------
    reference_run.py : production plugin + QGIS (**reference group**, never touched)
    standalone_run.py: sandbox engine end-to-end (but it rmtree's the whole run
                       directory, so the input must live inside that directory —
                       unsuitable for "fixed input, repeatedly swapped output" tests)
    halo_run.py      : this file. **Input and output fully separated**; the same input
                       can be run repeatedly while only the output directory/resolution
                       change, and "time + peak memory + solver iterations" are written
                       to disk so L-calibration experiments can call it in batches.

Hard constraints (per R1~R8)
----------------------------
* Write only inside `LIWANwind/`. An out-of-bounds `--out` rejects execution.
* Never import qgis / processing / app.server (use the processing shim in engine/src/compat).
* The input `.fgb` may come from `app/work/` (**read-only**); never modify it.

Usage
-----
    halo_run.py --buildings <in.fgb> --out <dir> --res 15 --dz 3 --cap 150 \
                --dir 180 --speed 10 --zout 1.5 [--tag name]
"""
from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent          # engine/tests
SANDBOX = HERE.parent.parent                    # LIWANwind
ENGINE_SRC = SANDBOX / "engine" / "src"
RUNS = HERE / "runs"

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


# --------------------------------------------------------------- peak memory
class _PMC(ctypes.Structure):
    _fields_ = [("cb", ctypes.wintypes.DWORD),
                ("PageFaultCount", ctypes.wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t)]


def peak_mem_gb() -> float:
    """Peak working set of the current process (GB).

    ⚠️ argtypes/restype must be declared explicitly: otherwise the pseudo handle -1
    from GetCurrentProcess() is truncated to int32 by ctypes and GetProcessMemoryInfo
    fails silently, returning 0 (the pitfall from stage 0.2).
    """
    try:
        k32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        k32.GetCurrentProcess.restype = ctypes.wintypes.HANDLE
        k32.GetCurrentProcess.argtypes = []
        psapi.GetProcessMemoryInfo.restype = ctypes.wintypes.BOOL
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.wintypes.HANDLE,
                                               ctypes.POINTER(_PMC),
                                               ctypes.wintypes.DWORD]
        pmc = _PMC()
        pmc.cb = ctypes.sizeof(_PMC)
        if not psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(),
                                          ctypes.byref(pmc), pmc.cb):
            return float("nan")
        return pmc.PeakWorkingSetSize / 1024**3
    except Exception:                                        # noqa: BLE001
        return float("nan")


# ---------------------------------------------------------------------------
# 【A · §5 SQL timing probe】`LIWANWIND_SQL_TRACE=1`
# ---------------------------------------------------------------------------
class _SQLTrace:
    """Add timing around `cursor.execute` / `executemany` (**monkey-patched only in
    the test script; not one line of engine source is changed**).

    Motivation: `[9.2计时]` can only say "some stage took 300 s", it cannot say
    "which SQL those 300 s went into" (`removeBuildZonePoints` 305 s /
    `affectsPointToBuildZone` 327 s are still a black box).

    Output:
      * statements slower than `LIWANWIND_SQL_TRACE_MIN` (default **0.5 s**) are
        **printed immediately as one line**, and they **interleave in order** with
        the `[9.2计时]` markers in the log ⇒ exact stage attribution;
      * on exit, a summary by "statement kind" (count / total seconds / share);
      * the 15 slowest (kind + first 160 chars of the SQL).
    """

    def __init__(self):
        self.t0 = time.perf_counter()
        self.by_kind: dict = {}
        self.slow: list = []
        self.n = 0
        self.tot = 0.0
        try:
            self.min_slow = float(
                os.environ.get("LIWANWIND_SQL_TRACE_MIN", "0.5"))
        except ValueError:
            self.min_slow = 0.5
        # 【2026-10-19 · P5-1 wrap-up】Split `a;;b;;c` style "several statements
        # packed into one execute" into per-statement execution with separate
        # timings — **only inside the probe** — to answer
        # "in that 292.5 s batch statement, is index creation or the CTAS the slow part".
        # Semantics: same connection, same order, same SQL text, just several execute
        # calls ⇒ same result (the batch is all DDL/CTAS); only parameterless
        # statements get split.
        self.split = os.environ.get(
            "LIWANWIND_SQL_TRACE_SPLIT", "0").strip() == "1"
        # 【W43】Statements slower than `LIWANWIND_SQL_DUMP_MIN` (default 5 s): write the
        #   **full SQL** to disk, and try `EXPLAIN` to save the plan alongside.
        #   Motivation: the W41 `[SQL]` lines truncated at 160 chars, which cut off
        #   exactly the `ZONE_LENGTH` join/ON clause and made W42 guess the wrong key.
        try:
            self.dump_min = float(
                os.environ.get("LIWANWIND_SQL_DUMP_MIN", "5.0"))
        except ValueError:
            self.dump_min = 5.0
        self.dump_dir = os.environ.get("LIWANWIND_SQL_DUMP_DIR",
                                       "runs/_sqldump")
        self._dump_n = 0
        self._orig_exec = None

    @staticmethod
    def _split_sql(sql):
        """Split statements on `;` (**quote-aware**: a `;` inside `'...'` / `"..."` does not split)."""
        out, buf, quote = [], [], None
        for ch in str(sql):
            if quote:
                buf.append(ch)
                if ch == quote:
                    quote = None
            elif ch in ("'", '"'):
                quote = ch
                buf.append(ch)
            elif ch == ";":
                s = "".join(buf).strip()
                if s:
                    out.append(s)
                buf = []
            else:
                buf.append(ch)
        s = "".join(buf).strip()
        if s:
            out.append(s)
        return out

    @staticmethod
    def _kind(sql) -> str:
        up = " ".join(str(sql).split()).upper()
        tag = up.split(" ", 1)[0] if up else "?"
        for key, short in (("CREATE TABLE", "CTAS"),
                           ("CREATE INDEX", "IDX"),
                           ("ST_MAKEVALID", "MAKEVALID"),
                           ("ST_MAKEGRIDPOINTS", "GRIDPTS"),
                           ("ST_EXPAND", "EXPAND"),
                           ("ST_EXTENT", "EXTENT"),
                           ("ST_UNION", "UNION"),
                           ("ST_BUFFER", "BUFFER"),
                           ("ST_SNAP", "SNAP"),
                           ("ST_SIMPLIFY", "SIMPLIFY"),
                           ("ST_ACCUM", "ACCUM"),
                           ("GROUP BY", "GROUPBY"),
                           (" JOIN ", "JOIN"),
                           (" ORDER BY", "ORDERBY"),
                           ("INSERT", "INSERT"),
                           ("SELECT", "SELECT")):
            if key in up:
                tag += "|" + short
                if tag.count("|") >= 3:
                    break
        return tag

    def _note(self, sql, dt: float, nrows: int) -> None:
        kind = self._kind(sql)
        self.n += 1
        self.tot += dt
        rec = self.by_kind.get(kind)
        if rec is None:
            self.by_kind[kind] = [1, dt]
        else:
            rec[0] += 1
            rec[1] += dt
        short = " ".join(str(sql).split())[:160]
        if dt >= self.min_slow:
            print("   [SQL %7.2fs  @%7.1fs] %-28s %s"
                  % (dt, time.perf_counter() - self.t0, kind, short),
                  flush=True)
        elif dt >= 0.10:
            self.slow.append((dt, kind, short))
        if dt >= self.dump_min:
            self._dump_sql(sql, dt, kind)

    def _dump_sql(self, sql, dt: float, kind: str) -> None:
        """Write the **full text** of a slow statement and its `EXPLAIN` plan to disk (W43)."""
        try:
            os.makedirs(self.dump_dir, exist_ok=True)
            self._dump_n += 1
            stem = os.path.join(self.dump_dir,
                                "%02d_%.1fs_%s" % (self._dump_n, dt,
                                                   kind.replace("|", "_")))
            text = str(sql)
            with open(stem + ".sql", "w", encoding="utf-8") as fh:
                fh.write(text)
            plan = ""
            if self._orig_exec is not None:
                try:
                    self._orig_exec("EXPLAIN " + text)
                    rows = self._cur.fetchall()
                    plan = "\n".join(" ".join(str(x) for x in r) for r in rows)
                except Exception as exc:                     # noqa: BLE001
                    plan = "EXPLAIN 失败：%r" % (exc,)
            with open(stem + "_explain.txt", "w", encoding="utf-8") as fh:
                fh.write(plan)
            print("   [SQL-DUMP] %s.sql（%.1f s，%d 字）+ explain %d 行"
                  % (stem, dt, len(text), plan.count("\n") + (1 if plan else 0)),
                  flush=True)
        except Exception as exc:                             # noqa: BLE001
            print("   [SQL-DUMP] 失败：%r" % (exc,), flush=True)

    def install(self, cursor):
        orig_exec = cursor.execute
        orig_many = cursor.executemany
        self._orig_exec = orig_exec      # 【W43】used to run EXPLAIN on dump (bypasses the timing wrapper)
        self._cur = cursor

        def _exec(sql, *a, **kw):
            if self.split and not a and not kw and ";" in str(sql):
                parts = self._split_sql(sql)
                if len(parts) > 1:
                    res = None
                    for p in parts:
                        t = time.perf_counter()
                        try:
                            res = orig_exec(p)
                        finally:
                            self._note(p, time.perf_counter() - t, 1)
                    return res
            t = time.perf_counter()
            try:
                return orig_exec(sql, *a, **kw)
            finally:
                _dt = time.perf_counter() - t
                self._last_sql = sql
                self._last_exec_t = t
                self._last_exec_dt = _dt
                self._pending = True
                self._note(sql, _dt, 1)

        def _many(sql, rows, *a, **kw):
            t = time.perf_counter()
            try:
                return orig_many(sql, rows, *a, **kw)
            finally:
                try:
                    n = len(rows)
                except TypeError:
                    n = -1
                self._note(sql, time.perf_counter() - t, n)

        cursor.execute = _exec
        cursor.executemany = _many
        # 【W45】`fetchall` is where a large SELECT really spends its time (`execute`
        #   only sends the statement). Attribute the "execute done → fetchall returned"
        #   time to that SQL, and dump it when over the threshold.
        _orig_fetchall = cursor.fetchall

        def _fetchall():
            _r = _orig_fetchall()
            try:
                # ⚠️ Attribute **once** per execute (otherwise every fetchall of the same
                #    SQL counts the same elapsed time again — that is how the first W45 run
                #    spewed 1000+ duplicate dumps)
                if getattr(self, "_pending", False):
                    self._pending = False
                    _dt = (time.perf_counter()
                           - getattr(self, "_last_exec_t", 0.0)
                           - getattr(self, "_last_exec_dt", 0.0))
                    _sql = getattr(self, "_last_sql", "")
                    if _dt >= self.dump_min and _sql:
                        _short = " ".join(str(_sql).split())[:120]
                        print("   [SQL-FETCH %7.2fs] %s" % (_dt, _short),
                              flush=True)
                        self._dump_sql(_sql, _dt, self._kind(_sql) + "|FETCH")
            except Exception:                                # noqa: BLE001
                pass
            return _r

        cursor.fetchall = _fetchall
        return cursor

    def dump(self) -> None:
        wall = time.perf_counter() - self.t0
        print("\n  [SQL 汇总] 语句 %d 条 · 合计 **%.1f s** · 进程墙钟 %.1f s"
              "（占比 %.1f%%）"
              % (self.n, self.tot, wall,
                 100.0 * self.tot / wall if wall else 0.0), flush=True)
        rows = sorted(self.by_kind.items(), key=lambda kv: -kv[1][1])
        for kind, (cnt, sec) in rows[:18]:
            print("    %-44s %6d 次  %8.2f s  %5.1f%%"
                  % (kind, cnt, sec,
                     100.0 * sec / self.tot if self.tot else 0.0), flush=True)
        if self.slow:
            print("  [SQL 次慢（0.1~%.1fs 之间）前 10 条]" % self.min_slow,
                  flush=True)
            for dt, kind, short in sorted(self.slow, key=lambda x: -x[0])[:10]:
                print("    %8.2f s  %-28s %s" % (dt, kind, short), flush=True)


def _bench_io(cur):
    """Measure the gap between three channels for "reading a whole table back into Python" (`LIWANWIND_BENCH_IO=1`)."""
    import time as _t
    import numpy as _np
    import pandas as _pd

    nrow = 230000
    ncol = 13
    print("\n[BENCH-IO] 造表 %d 行 × (1 点 + %d DOUBLE + 1 INT)……" % (nrow, ncol),
          flush=True)
    cur.execute("DROP TABLE IF EXISTS BENCH_IO")
    cur.execute("CREATE TABLE BENCH_IO(THE_GEOM GEOMETRY, "
                + ", ".join(["C%d DOUBLE" % i for i in range(ncol)])
                + ", I1 INTEGER)")
    rng = _np.random.default_rng(7)
    xs = (38422660.0 + rng.random(nrow) * 5000.0)
    ys = (2554708.0 + rng.random(nrow) * 5000.0)
    _t0 = _t.perf_counter()
    # Use multi-value INSERT (the same trick as executemany_fast in the pipeline) so table
    # creation itself is not the bottleneck
    payload = []
    for i in range(nrow):
        payload.append([xs[i], ys[i]] + [float(rng.random()) for _ in range(ncol)]
                       + [int(i % 97)])
    print("[BENCH-IO] 造表数据准备 %.1f s" % (_t.perf_counter() - _t0), flush=True)
    # Build it with SQL instead, avoiding jpype writing 3.22M values (which is exactly
    # what we want to measure)
    cur.execute("DROP TABLE IF EXISTS BENCH_IO")
    cur.execute("CREATE TABLE BENCH_IO(THE_GEOM GEOMETRY, "
                + ", ".join(["C%d DOUBLE" % i for i in range(ncol)])
                + ", I1 INTEGER)")
    cur.execute("INSERT INTO BENCH_IO SELECT "
                "ST_SETSRID(ST_MAKEPOINT(38422660 + RAND()*5000, "
                "2554708 + RAND()*5000), 4526), "
                + ", ".join(["RAND() AS C%d" % i for i in range(ncol)])
                + ", CAST(RAND()*97 AS INT) AS I1 "
                "FROM SYSTEM_RANGE(1, %d)" % nrow)
    cur.execute("SELECT COUNT(*) FROM BENCH_IO")
    print("[BENCH-IO] 表就绪：%d 行" % cur.fetchall()[0][0], flush=True)

    # ① Status quo: SELECT * + fetchall
    _t0 = _t.perf_counter()
    cur.execute("SELECT * FROM BENCH_IO")
    _r1 = cur.fetchall()
    t1 = _t.perf_counter() - _t0
    print("[BENCH-IO] ① SELECT * + fetchall        %7.2f s（%d 行）"
          % (t1, len(_r1)), flush=True)

    # ② Scalar columns only (no geometry)
    _t0 = _t.perf_counter()
    cur.execute("SELECT " + ", ".join(["C%d" % i for i in range(ncol)] + ["I1"])
                + " FROM BENCH_IO")
    _r2 = cur.fetchall()
    t2 = _t.perf_counter() - _t0
    print("[BENCH-IO] ② 标量列 + fetchall          %7.2f s（%d 行）"
          % (t2, len(_r2)), flush=True)

    # ③ CSVWRITE + pandas
    import tempfile as _tf
    _csv = os.path.join(_tf.gettempdir(), "bench_io.csv")
    _t0 = _t.perf_counter()
    cur.execute("CALL CSVWRITE('%s', 'SELECT * FROM BENCH_IO', "
                "'charset=UTF-8 fieldSeparator=,')" % _csv.replace("\\", "/"))
    _t_csv = _t.perf_counter() - _t0
    _t0 = _t.perf_counter()
    _df = _pd.read_csv(_csv)
    _t_rd = _t.perf_counter() - _t0
    t3 = _t_csv + _t_rd
    print("[BENCH-IO] ③ CSVWRITE %.2f s + read_csv %.2f s = %7.2f s（%d 行 × %d 列）"
          % (_t_csv, _t_rd, t3, _df.shape[0], _df.shape[1]), flush=True)

    print("[BENCH-IO] ⇒ ①/③ = %.2fx · ①/② = %.2fx"
          % (t1 / t3 if t3 else 0, t1 / t2 if t2 else 0), flush=True)

    # ④ Precision check: are the fetchall values and the CSV-read-back values **bit-identical**
    _np_ok = True
    _worst = 0.0
    _nbad = 0
    for _c in range(ncol):
        _a = _np.array([r[1 + _c] for r in _r1], dtype=_np.float64)
        _b = _df["C%d" % _c].to_numpy(dtype=_np.float64)
        _d = _np.abs(_a - _b)
        _worst = max(_worst, float(_d.max()))
        _nbad += int((_d != 0).sum())
    print("[BENCH-IO] ④ CSV 精度：%d 列 × %d 行，最大差 %.3e，非零差 %d 个"
          % (ncol, nrow, _worst, _nbad), flush=True)
    print("[BENCH-IO]    ⇒ %s" % ("**逐位相同**" if _nbad == 0 else "**有差异！不可直接用**"),
          flush=True)

    # ⑤ Variant: **CAST the numeric columns to VARCHAR** in the CSV (H2's DOUBLE→VARCHAR
    #    uses `Double.toString`, the "shortest round-trippable" form) ⇒ see whether it can
    #    be both fast and bit-exact
    _csv2 = os.path.join(_tf.gettempdir(), "bench_io2.csv")
    _sel2 = ", ".join(["CAST(C%d AS VARCHAR) AS C%d" % (i, i) for i in range(ncol)]
                      + ["CAST(I1 AS VARCHAR) AS I1"])
    _t0 = _t.perf_counter()
    cur.execute("CALL CSVWRITE('%s', 'SELECT %s FROM BENCH_IO', "
                "'charset=UTF-8 fieldSeparator=,')"
                % (_csv2.replace("\\", "/"), _sel2.replace("'", "''")))
    _t_c2 = _t.perf_counter() - _t0
    _t0 = _t.perf_counter()
    _df2 = _pd.read_csv(_csv2)
    _t_r2 = _t.perf_counter() - _t0
    _worst2 = 0.0
    _nbad2 = 0
    for _c in range(ncol):
        _a = _np.array([r[1 + _c] for r in _r1], dtype=_np.float64)
        _b = _df2["C%d" % _c].to_numpy(dtype=_np.float64)
        _d = _np.abs(_a - _b)
        _worst2 = max(_worst2, float(_d.max()))
        _nbad2 += int((_d != 0).sum())
    print("[BENCH-IO] ⑤ CAST(VARCHAR) CSV %.2f s + read_csv %.2f s = %7.2f s；"
          "最大差 %.3e，非零差 %d ⇒ %s"
          % (_t_c2, _t_r2, _t_c2 + _t_r2, _worst2, _nbad2,
             "**逐位相同**" if _nbad2 == 0 else "有差异"), flush=True)
    try:
        os.remove(_csv2)
    except OSError:
        pass

    # ⑥ Variant: turn DOUBLE into BIGINT with **Java's `Double.doubleToLongBits`** and write
    #    it to CSV (integer text is exact) ⇒ restore on the Python side with `view(float64)`.
    #    Tests "fast and bit-exact at the same time".
    try:
        cur.execute('CREATE ALIAS IF NOT EXISTS D2L FOR '
                    '"java.lang.Double.doubleToLongBits"')
        _csv3 = os.path.join(_tf.gettempdir(), "bench_io3.csv")
        _sel3 = ", ".join(["D2L(C%d) AS C%d" % (i, i) for i in range(ncol)]
                          + ["I1"])
        _t0 = _t.perf_counter()
        cur.execute("CALL CSVWRITE('%s', 'SELECT %s FROM BENCH_IO', "
                    "'charset=UTF-8 fieldSeparator=,')"
                    % (_csv3.replace("\\", "/"), _sel3.replace("'", "''")))
        _t_c3 = _t.perf_counter() - _t0
        _t0 = _t.perf_counter()
        _df3 = _pd.read_csv(_csv3)
        _t_r3 = _t.perf_counter() - _t0
        _worst3 = 0.0
        _nbad3 = 0
        for _c in range(ncol):
            _a = _np.array([r[1 + _c] for r in _r1], dtype=_np.float64)
            _bits = _df3["C%d" % _c].to_numpy(dtype=_np.int64)
            _b = _bits.view(_np.float64)
            _d = _np.abs(_a - _b)
            _worst3 = max(_worst3, float(_d.max()))
            _nbad3 += int((_d != 0).sum())
        print("[BENCH-IO] ⑥ D2L(BIGINT) CSV %.2f s + read_csv %.2f s = %7.2f s；"
              "最大差 %.3e，非零差 %d ⇒ %s"
              % (_t_c3, _t_r3, _t_c3 + _t_r3, _worst3, _nbad3,
                 "**逐位相同**" if _nbad3 == 0 else "有差异"), flush=True)
        try:
            os.remove(_csv3)
        except OSError:
            pass
    except Exception as _e6:                                  # noqa: BLE001
        print("[BENCH-IO] ⑥ 失败：%r" % (_e6,), flush=True)
    try:
        os.remove(_csv)
    except OSError:
        pass
    cur.execute("DROP TABLE IF EXISTS BENCH_IO")
    print("[BENCH-IO] 完成\n", flush=True)


def _install_stage_trace(mc, obstacles, savedata) -> None:
    """【Function-level timing probe】`LIWANWIND_STAGE_TRACE=1`

    Section 12 (rotation + saving + writing to disk) measured ≈402 s, of which **SQL is
    only 62 s ⇒ ≈340 s is pure Python, never audited in the past**; sections 2~4 are the
    same (320 s, SQL only 50 s). Here we monkey-patch the functions that actually do the
    work in those sections (**no engine source changes**) and print the time of every call
    (≥ `LIWANWIND_STAGE_TRACE_MIN`, default 0.3 s).
    """
    t_s = [time.perf_counter()]
    try:
        min_s = float(os.environ.get("LIWANWIND_STAGE_TRACE_MIN", "0.3"))
    except ValueError:
        min_s = 0.3

    def _wrap(mod, name, tagf=None):
        orig = getattr(mod, name, None)
        if orig is None or getattr(orig, "_st_wrapped", False):
            return
        modname = getattr(mod, "__name__", "?").split(".")[-1]

        def _w(*a, **kw):
            s = time.perf_counter()
            try:
                return orig(*a, **kw)
            finally:
                dt = time.perf_counter() - s
                if dt >= min_s:
                    extra = ""
                    if tagf is not None:
                        try:
                            extra = tagf(a, kw)
                        except Exception:                    # noqa: BLE001
                            extra = ""
                    print("   [FN %7.2fs  @%7.1fs] %s.%s %s"
                          % (dt, time.perf_counter() - t_s[0], modname,
                             name, extra), flush=True)

        _w._st_wrapped = True
        setattr(mod, name, _w)

    _wrap(mc, "rotateData")
    _wrap(obstacles, "windRotation",
          lambda a, k: "tables=%s" % (len(k.get("dicOfInputTables") or
                                         (a[1] if len(a) > 1 else {}) or {})))
    _wrap(savedata, "saveBasicOutputs")
    _wrap(savedata, "saveRockleZones")
    # 【wrap-up breakdown】`saveData` itself does `from .Obstacles import windRotation` (a
    #   separate reference) ⇒ it must be **wrapped separately**, otherwise the per-layer
    #   rotation inside the save stays invisible in the log.
    _wrap(savedata, "windRotation")
    _wrap(savedata, "saveTable",
          lambda a, k: "table=%s" % (k.get("tableName") or
                                     (a[1] if len(a) > 1 else "?")))
    # 【sections 2~4】15 m measured at 320 s total (SQL only 50 s) ⇒ per-function timing to locate the Python bulk
    for _n in ("createsBlocks", "identifyBlockAndCavityBase",
               "initUpwindFacades", "updateUpwindFacadeBase",
               "initDownwindFacades"):
        _wrap(obstacles, _n)
    try:
        import URock.CalculatesIndicators as _CI
        for _n in ("obstacleProperties", "zoneProperties",
                   "studyAreaProperties"):
            _wrap(_CI, _n)
    except Exception:                                        # noqa: BLE001
        pass
    try:
        import URock.Zones as _ZN
        for _n in ("displacementZones2", "cavityAndWakeZones",
                   "streetCanyonZonesPython", "rooftopZones",
                   "vegetationZones", "identifyImpactingStackedBlocks"):
            _wrap(_ZN, _n)
    except Exception:                                        # noqa: BLE001
        pass
    print("[halo_run] 函数级计时探针已装（§2~4 + §12，≥%.2f s 打印）" % min_s,
          flush=True)


def _assert_sandbox(p: Path) -> Path:
    """Confine the output directory to the allowed roots (prevents stray writes to system dirs).

    Default root = `LIWANwind/`; `LIWANWIND_SANDBOX=/abs/path` can **add** another allowed
    root. That is how the new site (`/opt/liwan`) is used: site artifacts go into their own
    tree and are not mixed into the engine directory. Out of bounds still raises directly.
    """
    rp = p.resolve()
    roots = [SANDBOX.resolve()]
    extra = os.environ.get("LIWANWIND_SANDBOX", "").strip()
    if extra:
        roots.append(Path(extra).resolve())
    for root in roots:
        if str(rp).lower().startswith(str(root).lower()):
            return rp
    raise RuntimeError(
        "输出目录越界（必须在 %s 内，或设置 LIWANWIND_SANDBOX），拒绝执行：%s"
        % (" 或 ".join(str(r) for r in roots), rp))


def patch_urban_profile() -> None:
    """Fix the upstream bug in the plugin's urban profile (2026-11-18).

    Original implementation (urban branch of `InitWindField.getVerticalProfile`):

        pd.concat([within, above], ignore_index=True).reindex(pointHeightIndex)

    `ignore_index=True` first replaces the index with 0..n-1, then reindexes by **height**
    ⇒ everything NaN, the INSERT finally writes `(1,nan)…` and H2 reports
    `Column "NAN" not found` (measured: the whole task fails).

    Here we recompute with the same formulas (keeping the height index) without touching
    the plugin files:
      A = 9.6·λf
      V(H) = V_ref·ln((H−d)/z0) / ln(z_ref/z0)
      z <  H: V = V(H)·exp[A·(z/H − 1)]
      z ≥ H: V = V_ref·ln((z−d)/z0) / ln(z_ref/z0) (only points above the canopy max are kept)
    Other profiles (power / user) are delegated entirely to the original function.
    """
    try:
        import URock.InitWindField as _IW
        import URock.GlobalVariables as _GV
        if getattr(_IW.getVerticalProfile, "_lw_urban_patched", False):
            return
        _orig = _IW.getVerticalProfile

        def _urban(point_height_list, z0, V_ref, z_ref, d, H, lambda_f):
            import math
            import numpy as _np
            import pandas as _pd
            idx = _pd.Index(list(point_height_list))
            lam = float(lambda_f if lambda_f is not None else 0.0)
            A = 9.6 * lam
            d = float(d or 0.0)
            H = float(H or 0.0)
            zref = float(z_ref or 10.0)
            vH = float(V_ref) * math.log(max((H - d), 1e-6) / z0) / math.log(zref / z0)
            below = idx[idx < H]
            above = idx[idx >= H]
            s_below = _pd.Series(
                [vH * math.exp(A * (z / H - 1.0)) for z in below], index=below)
            s_above = _pd.Series(
                [_np.float64(V_ref) * math.log((z - d) / z0) / math.log(zref / z0)
                 for z in above], index=above)
            if len(s_below):
                s_above = s_above[s_above > s_below.max()]
            s = _pd.concat([s_below, s_above]).sort_index()
            s = s[~s.index.duplicated(keep="first")]
            s = s.reindex(idx.union(s.index)).interpolate(method="index").reindex(idx)
            return _pd.DataFrame({_GV.HORIZ_WIND_SPEED: s.values, _GV.Z: s.index},
                                 index=range(1, s.size + 1))

        def _patched(cursor=None, pointHeightList=None, z0=None,
                     profileType=None, V_ref=None, z_ref=None, prefix=None, **kw):
            if (profileType or "") == "urban":
                return _urban(pointHeightList, float(z0), V_ref, z_ref,
                              kw.get("d"), kw.get("H"), kw.get("lambda_f"))
            return _orig(cursor=cursor, pointHeightList=pointHeightList, z0=z0,
                         profileType=profileType, V_ref=V_ref, z_ref=z_ref,
                         prefix=prefix, **kw)

        _patched._lw_urban_patched = True
        _IW.getVerticalProfile = _patched
        print("[halo_run] urban 廓线：已用修正版（原实现 concat(ignore_index) 后全 NaN）")
    except Exception as exc:                                  # noqa: BLE001
        print(f"[halo_run] ⚠️ urban 廓线补丁未生效：{exc}")


def setup_env(tempo: Path) -> None:
    os.environ.setdefault(
        "JAVA_TOOL_OPTIONS",
        "-Xmx6g -Xms512m -XX:+UseSerialGC -XX:MaxMetaspaceSize=256m "
        "-XX:ReservedCodeCacheSize=64m -XX:MaxDirectMemorySize=128m")
    tempo.mkdir(parents=True, exist_ok=True)
    for k in ("TMPDIR", "TEMP", "TMP"):
        os.environ[k] = str(tempo)


def patch_user_profile_interp() -> None:
    """Make URock's user profile independent of SciPy (2026-11-18).

    Background: the user branch of `InitWindField.getVerticalProfile()` is
    `Series.interpolate(method="polynomial", order=1)`. pandas' polynomial branch
    **force-imports scipy**, and the production venv has no SciPy ⇒ every custom
    profile hits ImportError (measured: EXIT=5 after 338 s of the task).

    Approach: polynomial interpolation with order=1 **is linear interpolation**, so only
    this one combination is translated into pandas' built-in `method="linear"` (adds no
    new dependency and does not change the plugin files). Other methods pass through.
    """
    try:
        import pandas as _pd
        if getattr(_pd.Series.interpolate, "_lw_patched", False):
            return
        _orig = _pd.Series.interpolate

        def _interp(self, method="linear", *args, **kwargs):
            if method == "polynomial" and int(kwargs.get("order", 1)) == 1:
                kwargs.pop("order", None)
                method = "linear"
            return _orig(self, method=method, *args, **kwargs)

        _interp._lw_patched = True
        _pd.Series.interpolate = _interp
        print("[halo_run] user 廓线：polynomial(order=1) → linear（免 SciPy）")
    except Exception as exc:                                  # noqa: BLE001
        print(f"[halo_run] ⚠️ 廓线插值兼容补丁未生效：{exc}")


def _apply_cap(buildings: Path, out_dir: Path, cap: float) -> Path:
    """Clamp building heights to `cap` (runtime capping); return the file actually fed to the engine.

    Why this is needed
    ------------------
    URock's vertical domain height = tallest building height + verticalExtend, and the
    **cap** used to be applied only once, truncating `height` while "preparing the domain".
    So one domain can only correspond to one cap value: to let users pick a cap per request,
    the heights must be changed at runtime first.

    Behaviour
    ---------
    * `cap <= 0` → no capping, returned as is (zero overhead)
    * input max height ≤ cap → returned as is (**no copy**, so results remain bit-comparable
      with the old behaviour)
    * otherwise read with pyogrio, `height = min(height, cap)`, write `out_dir/_capped_buildings.fgb`
    """
    if not cap or cap <= 0:
        return buildings
    try:
        import pyogrio
        meta = pyogrio.read_dataframe(str(buildings), columns=["height"],
                                      read_geometry=True)
        col = meta["height"].to_numpy()
        cur_max = float(np.nanmax(col)) if col.size else 0.0
        if cur_max <= cap + 1e-9:
            print(f"[halo_run] cap={cap:g} ≥ 输入最高 {cur_max:g} ⇒ 不封顶，直接用原文件")
            return buildings
        n_cut = int((col > cap).sum())
        meta["height"] = np.minimum(col, cap).astype(col.dtype)
        dst = out_dir / "_capped_buildings.fgb"
        try:
            pyogrio.write_dataframe(meta, str(dst), driver="FlatGeobuf")
        except Exception:                                     # noqa: BLE001
            pyogrio.write_dataframe(meta, str(dst))
        print(f"[halo_run] 运行时封顶 cap={cap:g} m：{n_cut:,} 栋被截断 "
              f"（{cur_max:g} → {cap:g}），输入改用 {dst.name}")
        return dst
    except Exception as exc:                                  # noqa: BLE001
        print(f"[halo_run] ⚠️ 运行时封顶失败（{type(exc).__name__}: {exc}），"
              f"退回原始高度；结果将按 {cap:g} m 记录但实际未封顶",
              flush=True)
        return buildings


def run(buildings: Path, out_dir: Path, res: float, dz: int, cap: float,
        direction: float, speed: float, zout: float,
        max_iter: int, threshold: float, cleanup: bool,
        only_init: bool = False, roughness: dict | None = None,
        grid_align: dict | None = None,
        env_shift: tuple | None = None,
        env_box: tuple | None = None,
        rot_center: tuple | None = None,
        subregion: tuple | None = None,
        small_grid: tuple | None = None,
        ref_height: float = 10.0,
        profile_type: str = "power",
        profile_file: str | None = None) -> dict:
    # 【7.1-a】wind profile injection: the block reuses the full-region roughness so the block and the full region solve **the same mathematical problem**.
    _roughness_override = dict(roughness) if roughness else None
    out_dir = _assert_sandbox(out_dir)
    # ⚠️ Guard: the input must never live inside the output directory — the output
    #    directory is rmtree'd below. An early version thus deleted the freshly cut block
    #    input, and H2 reported "The following file does not exists" (hit once in practice).
    _b = buildings.resolve()
    _o = out_dir.resolve()
    if str(_b).lower().startswith(str(_o).lower()):
        raise RuntimeError(
            f"块输入落在输出目录内，会被清理删除，拒绝执行：{_b}\n"
            f"  请把输入放到输出目录之外（如 runs/_blocks/<name>/）。")
    tempo = out_dir.parent / (out_dir.name + "__tmp")
    if cleanup and out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
        shutil.rmtree(tempo, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    setup_env(tempo)

    print(f"[halo_run] 输入建筑（只读）: {buildings}")
    print(f"[halo_run] 输出目录        : {out_dir}")
    print(f"[halo_run] 参数 res={res} dz={dz} cap={cap} "
          f"dir={direction} speed={speed} zout={zout} zref={ref_height} "
          f"profile={profile_type} "
          f"maxIter={max_iter} thr={threshold}")
    if profile_type == "user":
        if not profile_file or not Path(profile_file).is_file():
            raise RuntimeError(f"自定义廓线文件不存在：{profile_file}")
        print(f"[halo_run] 自定义廓线：{profile_file}")

    # 【2026-10-28】`--cap` used to be written into the metadata only and **took no part in
    #   the computation** (the real capping truncated `height` while building the domain).
    #   Changed to "runtime capping": clamp building heights to cap first, then feed the
    #   engine, so one domain can choose its cap per request (which also decides the
    #   vertical layer count).
    #   · cap<=0, or the input does not exceed it ⇒ use the original file (no copy, no
    #     behaviour change)
    #   · otherwise write `_capped_buildings.fgb` into the output directory and use it
    buildings = _apply_cap(buildings, out_dir, cap)

    sys.path.insert(0, str(ENGINE_SRC))
    sys.path.insert(0, str(ENGINE_SRC / "compat"))
    import processing as _shim
    print(f"[halo_run] processing 替身 : {getattr(_shim, '__file__', '?')}")

    import URock.GlobalVariables as GV
    GV.TEMPO_DIRECTORY = str(tempo)
    import URock.MainCalculation as MC
    import URock.WindSolver as WS
    # 【2026-11-18】profile patches must come after URock is importable:
    #   user branch without SciPy (polynomial→linear)
    #   urban branch fixes the upstream bug (all NaN after concat(ignore_index))
    patch_user_profile_interp()
    patch_urban_profile()

    # ---- 【A · §5 SQL timing probe】`LIWANWIND_SQL_TRACE=1` (off by default) ----
    # Only wraps `cursor.execute` with a timing layer after connecting, **no engine source changes**.
    _sqltr = None
    if os.environ.get("LIWANWIND_SQL_TRACE", "0").strip() == "1":
        _sqltr = _SQLTrace()
        _h2c = MC.H2gisConnection
        _orig_start = _h2c.startH2gisInstance

        def _start_traced(*a, **kw):
            _cur, _conn, _d = _orig_start(*a, **kw)
            _sqltr.install(_cur)
            print("[halo_run] SQL 计时探针已装（慢于 %.2f s 的语句即时打印）"
                  % _sqltr.min_slow, flush=True)
            return _cur, _conn, _d

        _h2c.startH2gisInstance = _start_traced

    # ---- 【I/O channel benchmark】`LIWANWIND_BENCH_IO=1` (off by default; measurement only, no computation) ----
    #   Problem: "read a whole table back into Python" in the pipeline goes through
    #   jaydebeapi fetching row by row (measured ≈ **10 µs/value**, **150~200 µs/row with
    #   geometry**). Here we measure the gap between three reads of the same table:
    #     ① `SELECT *` + fetchall (status quo)
    #     ② scalar columns only + fetchall (geometry dropped)
    #     ③ `CALL CSVWRITE(...)` to CSV + `pd.read_csv` (**batch channel**)
    #   Dose: 230,000 rows × (1 point geometry + 13 DOUBLE + 1 INTEGER), the same order of
    #   magnitude as `point_Buildzone_WAKE` (229,530 rows × 14 columns).
    if os.environ.get("LIWANWIND_BENCH_IO", "0").strip() == "1":
        _bi_h2c = MC.H2gisConnection
        _bi_start = _bi_h2c.startH2gisInstance

        def _start_bench(*a, **kw):
            _bcur, _bconn, _bd = _bi_start(*a, **kw)
            try:
                _bench_io(_bcur)
            except Exception as _be:                          # noqa: BLE001
                print(f"[BENCH-IO] 失败：{_be!r}")
            return _bcur, _bconn, _bd

        _bi_h2c.startH2gisInstance = _start_bench

    # ---- 【§12 timing probe】`LIWANWIND_STAGE_TRACE=1` (off by default) ----
    if os.environ.get("LIWANWIND_STAGE_TRACE", "0").strip() == "1":
        import URock.Obstacles as _OBS
        import URock.saveData as _SD
        _install_stage_trace(MC, _OBS, _SD)

    # 【B1】install the grid-origin alignment hook (done after the engine import, before main)
    import URock.InitWindField as _IWF
    import URock.MainCalculation as _MC
    # 【4.1-23】layer lock: setting LIWANWIND_MAXHEIGHT forces every block to the same maxHeight
    _mho = os.environ.get("LIWANWIND_MAXHEIGHT")
    if _mho:
        _IWF.MAXHEIGHT_OVERRIDE = float(_mho)
        print(f"[halo_run] 层数锁定 maxHeight={_mho}")
    if small_grid:
        # 【4.1-19】small grid: the block builds only a subregion grid (saves memory)
        _IWF.SUBREGION_GRID_BOX = tuple(float(v) for v in small_grid[0])
        _MC.SUBREGION_GRID_BOX = tuple(float(v) for v in small_grid[0])
        if small_grid[1] is not None:
            _MC.SUBREGION_GRID_RC_FROM = tuple(float(v) for v in small_grid[1])
        print(f"[halo_run] 4.1-19 小网格盒 = {_IWF.SUBREGION_GRID_BOX}  "
              f"RC_FROM = {getattr(_MC,'SUBREGION_GRID_RC_FROM',None)}")
    else:
        _IWF.SUBREGION_GRID_BOX = None
        _MC.SUBREGION_GRID_BOX = None
        _MC.SUBREGION_GRID_RC_FROM = None
    if subregion:
        # 【4.1-13】subregion solve restriction (controlled switch; omitted ⇒ behaviour unchanged)
        _MC.SUBREGION_SOLVE_BOX = tuple(int(v) for v in subregion)
        print(f"[halo_run] 4.1-13 子区域求解窗 = {_MC.SUBREGION_SOLVE_BOX}")
    else:
        _MC.SUBREGION_SOLVE_BOX = None
    if env_box:
        # 【B1' · option A】specify the envelope box directly → cell-identical to the full region
        _IWF.GRID_ENVELOPE_BOX = tuple(float(v) for v in env_box)
        print(f"[halo_run] B1' 包络盒 = {_IWF.GRID_ENVELOPE_BOX}")
    if env_shift:
        _IWF.GRID_ENVELOPE_SHIFT = (float(env_shift[0]), float(env_shift[1]))
        print(f"[halo_run] B1 包络平移 = {_IWF.GRID_ENVELOPE_SHIFT}")

    if grid_align:
        import URock.InitWindField as _IWF
        _wox, _woy = float(grid_align["ox"]), float(grid_align["oy"])   # full-region origin
        _mesh = float(grid_align["mesh"])
        _wsx, _wsy = float(grid_align["sx"]), float(grid_align["sy"])   # full-region OB_SNAP
        _ox, _oy = float(grid_align["bx"]), float(grid_align["by"])     # current origin of this block

        def _snapfn(relx, rely, tgt=None):
            """Translate this domain's envelope min to `tgt` (world coordinates, float64).

            The `createGrid` hook calls this function once it has "this domain's envelope
            min" and returns (target origin, translation to apply). Because
                Origin = EnvelopeMin - OBSnap
            translating EnvelopeMin by d also translates Origin by d.
            So "to get target origin T" is equivalent to "set EnvelopeMin to T"
            (just keep the difference between the two unchanged inside the function).
            Here T is returned directly as the **expected snap result** of the new
            envelope min; the caller computes the actual translation.
            """
            return ((relx, rely), (0.0, 0.0))

        _IWF.GRID_ORIGIN_OVERRIDE_FN = _snapfn
        print(f"[halo_run] B1 网格对齐: 全区原点=({_wox},{_woy}) mesh={_mesh} "
              f"OB_SNAP=({_wsx},{_wsy})")

    print(f"[halo_run] 引擎内核        : {WS.__file__}")

    probe = {"solver_iterations": 0, "final_eps": None, "eps8": None}

    def _install_counter(name):
        """Install a counting wrapper on `WS.<name>` (needed for both the original core and the 【P1-4】 flat core)."""
        _orig = getattr(WS, name, None)
        if _orig is None:
            return
        def _counted(*a, **kw):
            _r = _orig(*a, **kw)
            try:
                probe["solver_iterations"] = int(_r[1])
                _eh = np.asarray(_r[0], dtype=np.float64)
                probe["eps8"] = [float(v) for v in _eh]
                # The core keeps only the first 8 eps values; the last-round eps cannot be
                # obtained here, but iterations_done alone distinguishes "stopped on
                # convergence" from "hit the cap".
            except Exception:                                # noqa: BLE001
                pass
            return _r
        setattr(WS, name, _counted)

    # 【9-L1 · P1-4】the flat-index core is **another function**, it must be counted as well
    #   (otherwise `LIWANWIND_FLAT_SOLVER=1` reports "solver iterations 0").
    # 【W7-lite】same for `_solver_iterations_nocopy`.
    # 【W26】same for the red-black SOR core `_solver_iterations_redblack` — missing it
    #   leaves `solver_iterations` in `halo_run.json` at 0 (hit at both 4 m and 15 m).
    for _fn in ("_solver_iterations", "_solver_iterations_flat",
                "_solver_iterations_nocopy", "_solver_iterations_redblack"):
        _install_counter(_fn)

    # ---- 【stage 7】capture the solver's final velocity field (bypasses the FGB float32 coordinate precision) ----
    # Motivation: artifact FGB coordinates have float32-level precision (eps=4 m @4m grid),
    # unusable for sub-metre grid alignment. Taking (u,v,w) directly in memory allows
    # **cell-by-cell** comparison.
    captured = {}
    orig_solver = WS.solver

    def capture_solver(*a, **kw):
        u, v, w = orig_solver(*a, **kw)
        try:
            captured["u"] = np.array(u, copy=True)
            captured["v"] = np.array(v, copy=True)
            captured["w"] = np.array(w, copy=True)
        except Exception as e:                               # noqa: BLE001
            print(f"[halo_run] 抓速度场失败：{e}")
        return u, v, w

    WS.solver = capture_solver

    t0 = time.perf_counter()
    MC.main(javaEnvironmentPath="",
            pluginDirectory=str(ENGINE_SRC / "mirror" / "URock"),
            outputFilePath=str(out_dir),
            buildingFilePath=str(buildings),
            srid=4526, outputFilename="urock_output",
            z_ref=float(ref_height), v_ref=float(speed), windDirection=float(direction),
            prefix="", meshSize=float(res), dz=int(dz),
            alongWindZoneExtend=60, crossWindZoneExtend=40,
            verticalExtend=20, tempoDirectory=str(tempo),
            onlyInitialization=bool(only_init), maxIterations=int(max_iter),
            thresholdIterations=float(threshold), idFieldBuild=None,
            buildingHeightField="height", vegetationBaseHeight=None,
            vegetationTopHeight=None, idVegetation=None,
            vegetationAttenuationFactor=None, saveRockleZones=False,
            z_out=[float(zout)], outputRaster=None, feedback=None,
            saveRaster=False, saveVector=True, saveNetcdf=False, debug=False,
            profileType=profile_type, verticalProfileFile=profile_file,
            roughnessOverride=_roughness_override,
            rotationCenterOverride=(tuple(float(v) for v in rot_center)
                                    if rot_center else None))
    elapsed = time.perf_counter() - t0
    if _sqltr is not None:
        _sqltr.dump()
    # 【W33】D2L channel summary (printed only when STAGE_TRACE=1; read-only stats, does not affect artifacts)
    try:
        import URock.io_plane as _iop
        if os.environ.get("LIWANWIND_STAGE_TRACE", "0").strip() == "1":
            _d = _iop.d2l_report()
            if _d.get("calls"):
                print("    [D2L 汇总] 调用 %d 次 · %d 行 · %.1f MB · "
                      "导出 %.2f / 读文件 %.2f / 数值 %.2f / 组装 %.2f s"
                      % (_d["calls"], _d["rows"],
                         _d.get("bytes", 0) / 1024.0 ** 2,
                         _d["write_s"], _d.get("file_s", 0.0),
                         _d.get("num_s", 0.0), _d.get("rows_s", 0.0)),
                      flush=True)
    except Exception as _e33:                                 # noqa: BLE001
        print("[halo_run] D2L 汇总失败:", type(_e33).__name__, _e33)
    mem = peak_mem_gb()
    print("[halo_run] 分段计时(总): %.1f s" % elapsed)
    try:
        import resource as _rs
    except Exception:
        pass

    # ---- save the captured exact grid info and velocity field (for stage 7 per-cell comparison) ----
    # Names recorded on the engine side (the engine has been restored to "no such records", so usually an empty dict)
    grid_meta = {}
    for k in ("GRID_ORIGIN_CORNER", "GRID_ORIGIN_00", "GRID_SHAPE", "GRID_MESH",
              "GRID_WIND_DIRECTION", "GRID_ROT_CENTER",
              "STUDY_ROUGHNESS", "STUDY_MAX_ZONE"):
        if hasattr(GV, k):
            grid_meta[k] = getattr(GV, k)
    # 【B1】engine-side createGrid now records exact grid meta info (float64) into
    #   GlobalVariables / InitWindField.GRID_META_CAPTURED; it is taken out and written to
    #   disk here so blocks can align cell-by-cell with the full region (no longer relying
    #   on the FGB float32 coordinates).
    try:
        import URock.InitWindField as _IWF
        gm = getattr(_IWF, "GRID_META_CAPTURED", None) or \
             getattr(GV, "GRID_META_CAPTURED", None)
        if gm:
            grid_meta["GRID_META"] = gm
            # B1': make sure env_box is persisted (blocks reuse it to share the full region's origin and grid)
            if "env_box" not in gm:
                print("[halo_run] ⚠️ 元信息缺 env_box（引擎版本旧？）")
            (out_dir / "grid_meta.json").write_text(
                json.dumps(gm, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"[halo_run] B1 网格元信息已存: origin={gm.get('origin_xy')} "
                  f"shape={gm.get('nx')}x{gm.get('ny')}")
    except Exception as _e:                                  # noqa: BLE001
        print("[halo_run] 读 GRID_META 失败:", type(_e).__name__, _e)
    if grid_meta:
        print(f"[halo_run] 网格精确信息: origin_corner="
              f"{grid_meta.get('GRID_ORIGIN_CORNER')} shape="
              f"{grid_meta.get('GRID_SHAPE')} mesh={grid_meta.get('GRID_MESH')}")
    else:
        print("[halo_run] 注：引擎未提供网格原点记录（已恢复默认状态，属正常）")
    if captured:
        npz = out_dir / "solver_fields.npz"
        np.savez_compressed(
            npz,
            u=captured["u"].astype(np.float32),
            v=captured["v"].astype(np.float32),
            w=captured["w"].astype(np.float32),
            **{f"meta_{k}": np.array(v) for k, v in grid_meta.items()},
        )
        print(f"[halo_run] 速度场已存: {npz}  "
              f"u.shape={captured['u'].shape}  "
              f"({npz.stat().st_size/1024**2:.1f} MB)")
    else:
        print("[halo_run] ⚠️ 未抓到速度场（WS.solver 未被调用？）")

    arts = sorted(str(p.relative_to(out_dir))
                  for p in out_dir.rglob("*") if p.is_file())
    return {"elapsed_s": round(elapsed, 2),
            "peak_mem_gb": round(mem, 2) if mem == mem else None,
            "solver_iterations": probe["solver_iterations"],
            "grid": {k: (list(v) if isinstance(v, tuple) else v)
                     for k, v in grid_meta.items()},
            "captured_fields": bool(captured),
            "res": res, "dz": dz, "height_cap": cap,
            "wind_direction": direction, "wind_speed": speed,
            "z_ref": float(ref_height),
            "profile_type": profile_type,
            "profile_file": (str(profile_file) if profile_file else None),
            "zout": zout, "buildings": str(buildings),
            "n_files": len(arts), "files": arts[:40]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--buildings", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--res", type=float, required=True)
    ap.add_argument("--dz", type=int, default=3)
    ap.add_argument("--cap", type=float, default=60.0)
    ap.add_argument("--dir", type=float, default=330.0)
    ap.add_argument("--speed", type=float, default=10.0)
    ap.add_argument("--ref-height", type=float, default=10.0,
                    help="风速参考高度（离地 m，默认 10）；幂律廓线取 V(z)=V_ref·(z/z_ref)^p")
    ap.add_argument("--zout", type=float, default=1.5)
    # ---- wind profile (enabled 2026-11-18) ----
    #   power: power law (default, V(z)=V_ref·(z/z_ref)^p)
    #   urban: urban canopy exponential profile (Cionco/MacDonald; exponential below mean
    #          building height, logarithmic above it)
    #   user : user supplied (headerless two-column CSV: height,wind speed; **absolute wind
    #          speed, V_ref has no effect**)
    ap.add_argument("--profile-type", default="power",
                    choices=("power", "urban", "user"))
    ap.add_argument("--profile-file", default=None,
                    help="user 廓线的 CSV 路径（两列：高度 m, 风速 m/s，无表头）")
    ap.add_argument("--max-iter", type=int, default=500)
    ap.add_argument("--threshold", type=float, default=1e-4)
    ap.add_argument("--tag", default="")
    ap.add_argument("--keep", action="store_true",
                    help="不清理既有输出目录（断点续跑/对照用）")
    ap.add_argument("--only-init", action="store_true",
                    help="只做初始化、跳过求解器（用于隔离'数据管线是否确定'）")
    ap.add_argument("--small-grid", default=None,
                    help='【4.1-19】"minx,miny,maxx,maxy[,oldmaxx,oldmaxy]" 小网格盒与旧最大角')
    ap.add_argument("--subregion", default=None,
                    help='【4.1-13】子区域求解窗 "i0,i1,j0,j1"（网格索引，含端点）')
    ap.add_argument("--rot-center", default=None,
                    help='【V-D】轮换中心覆写 "x,y"（与全区同参考系）')
    ap.add_argument("--env-box", default=None,
                    help='【B1\'】包络盒 "minx,miny,maxx,maxy"（与全区同源同格）')
    ap.add_argument("--env-shift", default=None,
                    help='【B1】包络平移 "dx,dy"（世界坐标 m），用于网格对齐')
    ap.add_argument("--grid-align", default=None,
                    help='【B1】"ox,oy,sx,sy" 目标网格原点与 OB_SNAP')
    ap.add_argument("--roughness", default=None,
                    help='【7.1-a】风廓线注入，格式 "z0,d,Hr,lambda_f"')
    a = ap.parse_args()

    bld = Path(a.buildings)
    if not bld.exists():
        print(f"[halo_run] 找不到建筑图层：{bld}")
        return 2

    # The building layer must be inside **this workspace** (the engine writes into the output directory, so the input must be readable and isolated)
    bld_sandbox = str(bld.resolve()).lower().startswith(
        str(SANDBOX.resolve()).lower())
    if not bld_sandbox:
        # Reading app/work (read-only) is allowed, but copy it into the sandbox first so there is no write-back risk
        staged = RUNS / "_staged_buildings" / bld.name
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(bld, staged)
        print(f"[halo_run] 输入来自沙箱外（只读），已复制进沙箱：{staged}")
        bld = staged

    out_dir = Path(a.out)
    try:
        _ro = None
        if a.roughness:
            _v = [float(x) for x in a.roughness.split(",")]
            _ro = {"z0": _v[0], "d": _v[1], "Hr": _v[2], "lambda_f": _v[3]}
            print(f"[halo_run] 风廓线注入: {_ro}")
        _ga = None
        if a.grid_align:
            _v = [float(x) for x in a.grid_align.split(",")]
            _ga = {"ox": _v[0], "oy": _v[1], "sx": _v[2], "sy": _v[3],
                   "mesh": _v[4], "dir": _v[5], "bx": _v[6], "by": _v[7]}
            print(f"[halo_run] B1 网格对齐参数: {_ga}")
        _es = None
        if a.env_shift:
            _v2 = [float(x) for x in a.env_shift.split(",")]
            _es = (_v2[0], _v2[1])
            print(f"[halo_run] B1 包络平移: {_es}")
        _eb = None
        if a.env_box:
            _v3 = [float(x) for x in a.env_box.split(",")]
            _eb = (_v3[0], _v3[1], _v3[2], _v3[3])
            print(f"[halo_run] B1' 包络盒: {_eb}")
        _rc = None
        if a.rot_center:
            _v4 = [float(x) for x in a.rot_center.split(",")]
            _rc = (_v4[0], _v4[1])
            print(f"[halo_run] V-D 轮换中心覆写: {_rc}")
        _sr = None
        if a.subregion:
            _v5 = [int(x) for x in a.subregion.split(",")]
            _sr = (_v5[0], _v5[1], _v5[2], _v5[3])
            print(f"[halo_run] 4.1-13 子区域求解窗: {_sr}")
        _sg = None
        if a.small_grid:
            _v6 = [float(x) for x in a.small_grid.split(",")]
            _sg = ((_v6[0], _v6[1], _v6[2], _v6[3]),
                   ((_v6[4], _v6[5]) if len(_v6) >= 6 else None))
            print(f"[halo_run] 4.1-19 小网格: box={_sg[0]} oldmax={_sg[1]}")
        rec = run(bld, out_dir, a.res, a.dz, a.cap, a.dir, a.speed, a.zout,
                  a.max_iter, a.threshold, cleanup=not a.keep,
                  only_init=a.only_init, roughness=_ro, grid_align=_ga,
                  env_shift=_es, env_box=_eb, rot_center=_rc, subregion=_sr,
                  small_grid=_sg, ref_height=a.ref_height,
                  profile_type=a.profile_type, profile_file=a.profile_file)
    except Exception:                                        # noqa: BLE001
        traceback.print_exc()
        print("[halo_run] 运行失败")
        return 5

    print("\n" + "=" * 88)
    print(f"  用时        {rec['elapsed_s']:9.2f} s")
    print(f"  峰值内存    {rec['peak_mem_gb']} GB")
    print(f"  求解器轮数  {rec['solver_iterations']}")
    print(f"  产物文件    {rec['n_files']} 个")
    print("=" * 88)

    res_path = out_dir / "halo_run.json"
    res_path.write_text(json.dumps(rec, indent=2, ensure_ascii=False),
                        encoding="utf-8")
    if a.tag:
        (RUNS / f"halo_{a.tag}.json").write_text(
            json.dumps(rec, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[halo_run] 记录已写：{res_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
    raise SystemExit(main())
