"""Add a layer on top of URock's H2GIS cursor: slow-query timing + (optional) SQL rewriting.

Why interception instead of editing the plugin files
----------------------------------------------------
The H2GIS connection is created by the third-party plugin
`processing_umep/functions/URock/H2gisConnection.py` via `jaydebeapi.connect(...)`, and that
plugin code lives in the user's QGIS profile:
  · editing it is not portable and hard to roll back, and it gets overwritten on plugin upgrade;
  · and the bottlenecks we need to deal with all happen in `cursor.execute(sql)`.
So this wraps the object returned by `jaydebeapi.connect`: not a byte of the plugin files is
touched, while timing and rewriting live in our own repository (portable, switchable, reversible).

Two things
----------
1. **Slow-query timing** (on by default): every SQL is timed, and above the threshold it prints
   `[SLOWSQL] 12345 ms  CREATE TABLE ...` into the tail of the job log, so that "which SQL is
   eating the time" is observable instead of guessed.
2. **SQL rewriting** (off by default, enabled after validation): rewrites known pathological
   forms (per-row correlated subqueries) into equivalent window-function forms. A rewrite rule
   only takes effect when **its feature string matches**; a miss prints a warning —— avoiding
   "believed it changed, but it did not".

Environment variables
---------------------
LW_SQL_LOG_MS  slow-query print threshold (ms, default 3000; 0 prints everything)
LW_SQL_FIX     set to 1 to enable "covering index injection" (off by default; see (A) below)
LW_SQL_DET     set to 1 to enable **determinism fixes** (off by default; see (C) below)
LW_H2_CACHE_KB H2 page cache size (KB, default 262144 = 256 MB; 0 = leave alone)
LW_H2_LOG_OFF  set to 1 to add LOG=0 for temporary databases (unsupported on local H2 2.2.4, falls back automatically)
LW_H2_SORT_ROWS max rows for in-memory sorts/result sets (default 5000000; 0 = leave alone)

⚠️ Measured conclusions (read these first):
  · This pipeline is **not reproducible by itself** —— rerunning 150° with exactly the same
    parameters leaves only 65.2% of cells bit-identical, max difference 4.15 m/s;
  · and the difference in the "covering index" run (65.2%, max 3.78 m/s) is
    **indistinguishable** from that;
  · so by the "if it is not identical, do not use it" standard: **the covering index cannot
    be used** (bit-equality cannot be proven).
  To make it usable, the uncertainties below must first be eliminated, then the equivalence
  comparison redone.
"""
from __future__ import annotations

import os
import re
import threading
import time

_LOG_MS = float(os.environ.get("LW_SQL_LOG_MS", "3000"))
_FIX_ON = os.environ.get("LW_SQL_FIX", "").strip() in ("1", "true", "yes", "on")
_DET_ON = os.environ.get("LW_SQL_DET", "").strip() in ("1", "true", "yes", "on")
_CACHE_KB = int(os.environ.get("LW_H2_CACHE_KB", "262144") or 0)
_LOG_OFF = os.environ.get("LW_H2_LOG_OFF", "").strip() in ("1", "true", "yes", "on")
_SORT_ROWS = int(os.environ.get("LW_H2_SORT_ROWS", "5000000") or 0)

_lock = threading.Lock()
_slow: list[tuple[float, str]] = []
_applied: dict[str, int] = {}
_installed = False


def _flat(sql, n: int = 160) -> str:
    s = " ".join(str(sql).split())
    return s[:n]


# ---------------------------------------------------------------------------
# Two optional interventions
#
# (A) **Index injection** (recommended, safe): when the target SQL matches, first add a
#     **covering index** (ID_POINT, ID_POINT_Z, HEIGHT, Y_WALL) to the source table, then
#     **execute the original SQL as is**. An index does not change SQL semantics ⇒ results are
#     identical to unpatched, it just turns the "per-row correlated subquery" into one index
#     lookup + ordered first-row fetch.
#
# (B) **SQL rewriting** (off by default, and not usable in the current version):
#     naively replacing the correlated subquery with a window function **changes semantics** ——
#     the outer `DISTINCT(a.ID_POINT)` keeps only one row per ID_POINT, while the window
#     function returns multiple rows per (ID_POINT, ID_POINT_Z), so the downstream RIGHT JOIN
#     result changes accordingly. Any rewrite must first establish which row the outer dedup
#     keeps, otherwise it is "silently changing results". Hence not enabled; equivalence
#     comparison is mandatory before enabling.
# ---------------------------------------------------------------------------
_REWRITES: list[tuple[re.Pattern, str, str]] = []
_FUNC_REWRITES: list[tuple] = []
_PRE_STATEMENTS: list[tuple[re.Pattern, str]] = []
_disabled: set[str] = set()

# Features of the target SQL (the plugin executes the real SQL after .format(), identifiers are concrete)
_TARGET_RX = re.compile(
    r"CREATE\s+TABLE\s+(?P<out>[\w.\"]+)\s+AS\s+SELECT\s+DISTINCT\s*\(\s*a\.(?P<idp>\w+)\s*\)"
    r".{0,600}?FROM\s+(?P<tbl>[\w.\"]+)\s+AS\s+a\s*;?",
    re.S | re.I)
# equality pairs in the correlated subquery's WHERE (a.X = b.X) and ORDER BY columns (b.Y)
_EQ_RX = re.compile(r"\ba\.(\w+)\s*=\s*b\.(\w+)", re.I)
_ORDER_RX = re.compile(r"ORDER\s+BY\s*\(([^)]*)\)", re.I)
_COL_RX = re.compile(r"\bb\.(\w+)", re.I)


def _index_columns(sql: str) -> list[str]:
    """Derive index columns from the target SQL itself: first the WHERE equality keys, then
    the ORDER BY sort columns.

    Column names are not hardcoded (they may be ID_Z / ID_POINT_Z, HEIGHT / HEIGHT_ROO across
    versions/tables) but read out of the SQL, so a plugin upgrade does not break the match.
    """
    cols: list[str] = []
    for m in _EQ_RX.finditer(sql):
        for c in (m.group(1), m.group(2)):
            if c not in cols:
                cols.append(c)
    om = _ORDER_RX.search(sql)
    if om:
        for c in _COL_RX.findall(om.group(1)):
            if c not in cols:
                cols.append(c)
    return cols


# ---------------------------------------------------------------------------
# (C) Determinism fixes
#
# Measured: rerunning 150° with the same parameters leaves only 65.2% of cells bit-identical,
# max difference 4.15 m/s.
# Three sources of nondeterminism (in the plugin's InitWindField.py):
#   ① `CAST((row_number() over()) as Integer) AS ID_3D_POINT`
#      —— the window function has no ORDER BY, so 3D point numbering depends on scan/execution order;
#   ② `ORDER BY (HEIGHT_ROO, Y_WALL) DESC LIMIT 1`
#      —— which row is taken on a tie is undefined (tied rows may carry different U/V/W);
#   ③ the solver's iteration stop criterion stops one round early/late as ① ② perturb the input.
# Fix ① ② and ③ disappears by itself. Both rewrites **only add sort keys and do not change the
# selection logic**, the aim being to make "which row is taken" uniquely determined by the data:
# once the sort keys cover every selected data column, tied rows have identical content, so
# taking either does not affect the result content.
# ---------------------------------------------------------------------------
_RN_BRANCH_RX = re.compile(
    r"CAST\(\(\s*row_number\(\)\s*over\s*\(\s*\)\s*\)\s+as\s+Integer\)\s+AS\s+(?P<id3d>\w+)\s*,\s*"
    r"(?P<cols>.*?)\s+FROM\s+(?P<tbl>[\w.\"]+)", re.S | re.I)
_SUB_ORDER_RX = re.compile(r"(ORDER\s+BY\s+.*?)(\s+LIMIT\s+1\b)", re.S | re.I)
_BARE_COL_RX = re.compile(r"^(?:\w+\.)?(\w+)(?:\s+AS\s+\w+)?$", re.I)


def _det_row_number(sql: str):
    """① Add ORDER BY to row_number() over() (sort keys = all data columns selected in that branch)."""
    hits = {"n": 0}

    def repl(m):
        cols: list[str] = []
        for part in m.group("cols").split(","):
            p = part.strip()
            if not p or p.upper() == "NULL":
                continue
            bm = _BARE_COL_RX.match(p)
            if bm:
                name = bm.group(1)
                if name.upper() != "NULL" and name not in cols:
                    cols.append(name)
        if not cols:
            return m.group(0)
        hits["n"] += 1
        return (f"CAST((row_number() over (ORDER BY {', '.join(cols)})) as Integer) "
                f"AS {m.group('id3d')}, {m.group('cols')} FROM {m.group('tbl')}")

    return _RN_BRANCH_RX.sub(repl, sql), hits["n"]


def _det_sub_order(sql: str):
    """② Add tie-break keys (U/V/W) to the "nearest upstream point" correlated subquery."""
    if not _TARGET_RX.search(sql):
        return sql, 0
    return _SUB_ORDER_RX.subn(lambda m: f"{m.group(1)}, b.U, b.V, b.W{m.group(2)}", sql)


def add_rewrite(pattern: str, replacement: str, label: str) -> None:
    """Register an SQL rewrite (not enabled by default; equivalence comparison is mandatory before enabling)."""
    try:
        _REWRITES.append((re.compile(pattern, re.S | re.I), replacement, label))
    except re.error as exc:
        print(f"[sqlguard] 改写规则 '{label}' 编译失败，已跳过：{exc}", flush=True)


def add_func_rewrite(fn, label: str) -> None:
    """Register a functional rewrite: fn(sql) -> (new_sql, hits)."""
    _FUNC_REWRITES.append((fn, label))


def _disable(labels: list[str]) -> None:
    """Disable the given rewrites (used on execution failure, so the whole calculation does not die)."""
    global _REWRITES, _FUNC_REWRITES
    _REWRITES = [r for r in _REWRITES if r[2] not in labels]
    _FUNC_REWRITES = [r for r in _FUNC_REWRITES if r[1] not in labels]
    for lb in labels:
        _disabled.add(lb)
        print(f"[sqlguard] 已停用改写规则：{lb}", flush=True)


def _pre_for(sql: str) -> list[str]:
    """Return the statements that must run before this SQL (covering index)."""
    if not _FIX_ON:
        return []
    for rx, label in _PRE_STATEMENTS:
        m = rx.search(sql)
        if not m:
            continue
        tbl = m.group("tbl")
        cols = _index_columns(sql)
        if len(cols) < 3:
            print(f"[sqlguard] ⚠️ 无法从 SQL 推导索引列（只得到 {cols}），跳过注入",
                  flush=True)
            return []
        safe = re.sub(r"[^0-9A-Za-z]", "", tbl)[-20:]
        idx = f"DSH_IDX_{safe}_{len(cols)}"
        _applied[label] = _applied.get(label, 0) + 1
        return [f"CREATE INDEX IF NOT EXISTS {idx} ON {tbl} ({', '.join(cols)})"]
    return []


def _install_rewrites() -> None:
    if _PRE_STATEMENTS:
        return
    _PRE_STATEMENTS.append((_TARGET_RX, "identifyUpstreamer 覆盖索引"))
    if _DET_ON:
        add_func_rewrite(_det_row_number, "确定性①row_number 补 ORDER BY")
        add_func_rewrite(_det_sub_order, "确定性②子查询补并列次序键")


def _apply(sql: str):
    """Return (rewritten SQL, list of matched rule names).

    The two mechanisms are independent: determinism fixes are governed by LW_SQL_DET, index
    injection by LW_SQL_FIX.
    The caller uses the matched rule names to protect "on execution failure, fall back to the
    original text".
    """
    out = sql
    fired: list[str] = []
    if _DET_ON:
        for fn, label in list(_FUNC_REWRITES):
            try:
                new, n = fn(out)
            except Exception as exc:                              # noqa: BLE001
                print(f"[sqlguard] 改写 '{label}' 抛异常，已停用：{exc}", flush=True)
                _disable([label])
                continue
            if n:
                out = new
                fired.append(label)
                _applied[label] = _applied.get(label, 0) + n
    if _FIX_ON:
        for rx, repl, label in list(_REWRITES):
            new, n = rx.subn(repl, out)
            if n:
                out = new
                fired.append(label)
                _applied[label] = _applied.get(label, 0) + n
    return out, fired


def _tune_url(url):
    """Add tuning parameters to H2's JDBC URL (no semantics change, only cache/log/sort memory).

    Motivation (measured): the whole region at 210° hung on
    `CREATE INDEX ... ON TEMPO_3D_ALL_TEMPO_PRIORITIES` for over 3 minutes without returning
    (comparable indexes on other tables take only 12–32 s), and that table is the UNION ALL of
    all wake-zone 3D point tables, so its row count grows with the building count. H2's default
    page cache and "max rows sorted in memory" are both small, so building an index on a huge
    table keeps hitting disk.
    """
    if not isinstance(url, str) or not url.lower().startswith("jdbc:h2:"):
        return url, []
    add = []
    up = url.upper()
    if _CACHE_KB and "CACHE_SIZE=" not in up:
        add.append(f"CACHE_SIZE={_CACHE_KB}")
    if _LOG_OFF and "LOG=" not in up:
        add.append("LOG=0")
    if not add:
        return url, []
    out = url.rstrip(";") + ";" + ";".join(add) + ";"
    return out, add


def _post_connect_sets() -> list[str]:
    """Tuning statements executed after connect (missing ones are skipped with an error, never affecting the calculation)."""
    out = []
    if _SORT_ROWS:
        out.append(f"SET MAX_MEMORY_ROWS {_SORT_ROWS}")
        out.append(f"SET MAX_MEMORY_ROWS_DISTINCT {_SORT_ROWS}")
    return out


def _record(sql: str, ms: float) -> None:
    with _lock:
        _slow.append((ms, _flat(sql)))
        if len(_slow) > 400:
            del _slow[:-400]
    if ms >= _LOG_MS:
        print(f"[SLOWSQL] {ms:9.0f} ms  {_flat(sql, 200)}", flush=True)


class _CursorProxy:
    """Wrap only execute/executemany; everything else is delegated as is."""

    __slots__ = ("_c",)

    def __init__(self, cur):
        self._c = cur

    def __getattr__(self, name):
        return getattr(self._c, name)

    def execute(self, sql, *a, **k):
        s, fired = _apply(sql)
        if fired:
            print(f"[sqlguard] ✎ 改写命中 {fired}：{_flat(s, 160)}", flush=True)
        # ★ print "start" before executing a big statement: otherwise an SQL stuck for tens of
        #   minutes only shows up in the log after it finishes, and the probe loses its point.
        big = _TARGET_RX.search(s) is not None or (
            len(s) > 300 and "CREATE TABLE" in s.upper())
        if big:
            print(f"[sqlguard] ▶ 开始执行大型语句：{_flat(s, 200)}", flush=True)
        # add the covering index first when needed (happens only once, on a target SQL match)
        for pre in _pre_for(s):
            try:
                t0 = time.perf_counter()
                self._c.execute(pre)
                dt = (time.perf_counter() - t0) * 1000.0
                print(f"[sqlguard] 已注入索引（{dt/1000:.1f} s）：{_flat(pre, 150)}",
                      flush=True)
            except Exception as exc:                              # noqa: BLE001
                print(f"[sqlguard] 索引注入失败（继续原样执行）：{exc}", flush=True)
        t0 = time.perf_counter()
        try:
            r = self._c.execute(s, *a, **k)
        except Exception:
            # ★ a rewrite caused the failure → fall back to the original text and disable the rule. Never let a rewrite kill the calculation.
            if not fired:
                raise
            print(f"[sqlguard] ⚠️ 改写后执行失败，回退原文并停用：{fired}", flush=True)
            _disable(fired)
            t0 = time.perf_counter()
            r = self._c.execute(sql, *a, **k)
        dt = (time.perf_counter() - t0) * 1000.0
        if big:
            print(f"[sqlguard] ■ 结束（{dt/1000:.1f} s）：{_flat(s, 120)}",
                  flush=True)
        _record(s, dt)
        return r

    def executemany(self, sql, *a, **k):
        s = _apply(sql)
        t0 = time.perf_counter()
        try:
            return self._c.executemany(s, *a, **k)
        finally:
            _record(s, (time.perf_counter() - t0) * 1000.0)


class _ConnProxy:
    __slots__ = ("_c",)

    def __init__(self, conn):
        self._c = conn

    def __getattr__(self, name):
        return getattr(self._c, name)

    def cursor(self, *a, **k):
        return _CursorProxy(self._c.cursor(*a, **k))


def install() -> bool:
    """Wrap jaydebeapi inside the runner process; safe to call repeatedly."""
    global _installed
    if _installed:
        return True
    try:
        import jaydebeapi
    except Exception as exc:                                   # noqa: BLE001
        print(f"[sqlguard] jaydebeapi 不可用，跳过计时/改写：{exc}", flush=True)
        return False
    if getattr(jaydebeapi, "_dsh_sqlguard", False):
        _installed = True
        return True

    _install_rewrites()
    orig_connect = jaydebeapi.connect

    def connect(*a, **k):
        args = list(a)
        orig_url = None
        added: list[str] = []
        # the 2nd positional argument is the JDBC URL (jaydebeapi.connect(driver, url, ...))
        if len(args) >= 2:
            orig_url = args[1]
            url, added = _tune_url(args[1])
            if added:
                args[1] = url
                print(f"[sqlguard] H2 URL 调优：+{added}", flush=True)
        elif "url" in k:
            orig_url = k["url"]
            url, added = _tune_url(k["url"])
            if added:
                k["url"] = url
                print(f"[sqlguard] H2 URL 调优：+{added}", flush=True)
        try:
            conn = orig_connect(*args, **k)
        except Exception as exc:                                  # noqa: BLE001
            # ★ if H2 rejects the tuning parameters, it must fall back to the plain connection, otherwise the whole calculation dies
            if not added or orig_url is None:
                raise
            print(f"[sqlguard] ⚠️ 带调优参数连接失败（{str(exc)[:120]}），"
                  f"回退原始 URL 重试", flush=True)
            if len(args) >= 2:
                args[1] = orig_url
            else:
                k["url"] = orig_url
            conn = orig_connect(*args, **k)
        for stmt in _post_connect_sets():
            try:
                c = conn.cursor()
                c.execute(stmt)
                try:
                    c.close()
                except Exception:                                 # noqa: BLE001
                    pass
                print(f"[sqlguard] 调优语句生效：{stmt}", flush=True)
            except Exception as exc:                              # noqa: BLE001
                print(f"[sqlguard] 调优语句被拒（跳过）：{stmt} → "
                      f"{str(exc)[:120]}", flush=True)
        return _ConnProxy(conn)

    jaydebeapi.connect = connect                     # type: ignore[assignment]
    jaydebeapi._dsh_sqlguard = True                  # type: ignore[attr-defined]
    _installed = True
    print(f"[sqlguard] 已启用：慢查询阈值 {_LOG_MS:.0f} ms；"
          f"SQL 改写={'开' if _FIX_ON else '关'}（LW_SQL_FIX）；"
          f"H2 缓存={_CACHE_KB} KB；LOG={'关' if _LOG_OFF else '默认'}；"
          f"排序行上限={_SORT_ROWS}", flush=True)
    return True


def summary(top: int = 15) -> None:
    """Print the slowest few SQL statements at the end of the job, for later archiving."""
    with _lock:
        rows = sorted(_slow, reverse=True)[:top]
    if not rows:
        return
    print(f"[sqlguard] 最慢的 {len(rows)} 条 SQL：", flush=True)
    for ms, s in rows:
        print(f"[SLOWSQL] {ms:9.0f} ms  {s}", flush=True)
    if _applied:
        print(f"[sqlguard] 改写命中：{_applied}", flush=True)
    elif _FIX_ON:
        print("[sqlguard] ⚠️ 已启用改写但一条都没命中 —— 特征串可能与插件版本不符，"
              "请检查插件 SQL 是否变化", flush=True)


if __name__ == "__main__":
    install()
    print("mounted:", _installed, file=sys.stderr)
