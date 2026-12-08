"""给 URock 的 H2GIS 游标加一层：慢查询计时 + （可选）SQL 改写。

为什么用拦截，而不是改插件文件
------------------------------
H2GIS 的连接由第三方插件 `processing_umep/functions/URock/H2gisConnection.py`
通过 `jaydebeapi.connect(...)` 创建，插件代码在用户的 QGIS profile 里：
  · 改它不可移植、不好回滚，也会在插件升级时被覆盖；
  · 而我们要处理的瓶颈恰好都发生在 `cursor.execute(sql)` 上。
所以这里包装 `jaydebeapi.connect` 返回的对象：插件文件一个字节都不动，
而计时与改写都在我们自己的仓库里（可移植、可开关、可回滚）。

两件事
------
1. **慢查询计时**（默认开）：每条 SQL 计时，超过阈值就打印
   `[SLOWSQL] 12345 ms  CREATE TABLE ...`，写进任务的日志尾部，
   于是"到底哪条 SQL 在吃时间"是可观测的，而不是靠猜。
2. **SQL 改写**（默认关，验证后再开）：把已知的病态写法（逐行相关子查询）
   改写成等价的窗口函数写法。改写规则只在**命中特征串**时才生效，
   没命中会打印告警 —— 避免"以为改了、其实没改"。

环境变量
--------
LW_SQL_LOG_MS  慢查询打印阈值（毫秒，默认 3000；设 0 打印全部）
LW_SQL_FIX     置 1 时启用"覆盖索引注入"（默认关；见下方 (A)）
LW_SQL_DET     置 1 时启用**确定性修复**（默认关；见下方 (C)）
LW_H2_CACHE_KB H2 页缓存大小（KB，默认 262144 = 256 MB；0 = 不动）
LW_H2_LOG_OFF  置 1 时给临时库加 LOG=0（本机 H2 2.2.4 不支持，会自动回退）
LW_H2_SORT_ROWS 内存中排序/结果集的最大行数（默认 5000000；0 = 不动）

⚠️ 实测结论（务必先读）：
  · 这条管线**本身不可复现** —— 用完全相同的参数重跑 150°，只有 65.2% 的格子
    逐位相同，最大差 4.15 m/s；
  · 而"加覆盖索引"那次的差异（65.2%、最大 3.78 m/s）与之**无法区分**；
  · 所以按"有一点不一样就不用"的标准：**覆盖索引不能用**（无法证明逐位等价）。
  要让它可用，必须先消除下面的不确定性，再重新做等价比对。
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
# 两条可选干预手段
#
# (A) **索引注入**（推荐，安全）：命中目标 SQL 时，先给源表补一条**覆盖索引**
#     (ID_POINT, ID_POINT_Z, HEIGHT, Y_WALL)，然后**原样执行原 SQL**。
#     索引不改变 SQL 语义 ⇒ 结果与未打补丁完全一致，只是把"逐行相关子查询"
#     变成一次索引定位 + 有序取首行。
#
# (B) **SQL 改写**（默认关闭，且当前版本不可用）：
#     朴素地把相关子查询换成窗口函数会**改变语义** —— 外层 `DISTINCT(a.ID_POINT)`
#     只保留每个 ID_POINT 一行，而窗口函数按 (ID_POINT, ID_POINT_Z) 返回多行，
#     后续 RIGHT JOIN 的结果随之改变。要改写必须先搞清外层去重保留哪一行，
#     否则就是"悄悄改结果"。因此不启用；启用前必须先做等价比对。
# ---------------------------------------------------------------------------
_REWRITES: list[tuple[re.Pattern, str, str]] = []
_FUNC_REWRITES: list[tuple] = []
_PRE_STATEMENTS: list[tuple[re.Pattern, str]] = []
_disabled: set[str] = set()

# 目标 SQL 的特征（插件此处执行的是 .format() 之后的真实 SQL，标识符是具体的）
_TARGET_RX = re.compile(
    r"CREATE\s+TABLE\s+(?P<out>[\w.\"]+)\s+AS\s+SELECT\s+DISTINCT\s*\(\s*a\.(?P<idp>\w+)\s*\)"
    r".{0,600}?FROM\s+(?P<tbl>[\w.\"]+)\s+AS\s+a\s*;?",
    re.S | re.I)
# 相关子查询的 WHERE 等值对（a.X = b.X）与 ORDER BY 列（b.Y）
_EQ_RX = re.compile(r"\ba\.(\w+)\s*=\s*b\.(\w+)", re.I)
_ORDER_RX = re.compile(r"ORDER\s+BY\s*\(([^)]*)\)", re.I)
_COL_RX = re.compile(r"\bb\.(\w+)", re.I)


def _index_columns(sql: str) -> list[str]:
    """从目标 SQL 自身推导索引列：先 WHERE 的等值键，再 ORDER BY 的排序列。

    不写死列名（不同版本/不同表里可能是 ID_Z / ID_POINT_Z、HEIGHT / HEIGHT_ROO），
    而是从 SQL 里读出来，这样插件升级也不会失配。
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
# (C) 确定性修复
#
# 实测：同参数重跑 150°，只有 65.2% 的格子逐位相同、最大差 4.15 m/s。
# 三处不确定性（插件 InitWindField.py）：
#   ① `CAST((row_number() over()) as Integer) AS ID_3D_POINT`
#      —— 窗口函数没有 ORDER BY，3D 点编号取决于扫描/执行顺序；
#   ② `ORDER BY (HEIGHT_ROO, Y_WALL) DESC LIMIT 1`
#      —— 并列时取哪一行未定义（并列行可能带不同 U/V/W）；
#   ③ 求解器迭代停止判据随① ②引起的输入微变而早停/晚停一轮。
# 修好 ① ② ③ 自然消失。两条改写都**只增加排序键、不改变选取逻辑**，
# 目的是让"取哪一行"由数据唯一决定：排序键覆盖所有被选出的数据列后，
# 并列行内容完全相同，取谁都不影响结果内容。
# ---------------------------------------------------------------------------
_RN_BRANCH_RX = re.compile(
    r"CAST\(\(\s*row_number\(\)\s*over\s*\(\s*\)\s*\)\s+as\s+Integer\)\s+AS\s+(?P<id3d>\w+)\s*,\s*"
    r"(?P<cols>.*?)\s+FROM\s+(?P<tbl>[\w.\"]+)", re.S | re.I)
_SUB_ORDER_RX = re.compile(r"(ORDER\s+BY\s+.*?)(\s+LIMIT\s+1\b)", re.S | re.I)
_BARE_COL_RX = re.compile(r"^(?:\w+\.)?(\w+)(?:\s+AS\s+\w+)?$", re.I)


def _det_row_number(sql: str):
    """① 给 row_number() over() 补 ORDER BY（排序键=该分支选出的全部数据列）。"""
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
    """② 给"取最近上游点"的相关子查询补并列次序键（U/V/W）。"""
    if not _TARGET_RX.search(sql):
        return sql, 0
    return _SUB_ORDER_RX.subn(lambda m: f"{m.group(1)}, b.U, b.V, b.W{m.group(2)}", sql)


def add_rewrite(pattern: str, replacement: str, label: str) -> None:
    """注册 SQL 改写（默认不启用；启用前必须做等价比对）。"""
    try:
        _REWRITES.append((re.compile(pattern, re.S | re.I), replacement, label))
    except re.error as exc:
        print(f"[sqlguard] 改写规则 '{label}' 编译失败，已跳过：{exc}", flush=True)


def add_func_rewrite(fn, label: str) -> None:
    """注册函数式改写：fn(sql) -> (new_sql, hits)。"""
    _FUNC_REWRITES.append((fn, label))


def _disable(labels: list[str]) -> None:
    """停用指定改写（执行失败时用，避免整条计算挂掉）。"""
    global _REWRITES, _FUNC_REWRITES
    _REWRITES = [r for r in _REWRITES if r[2] not in labels]
    _FUNC_REWRITES = [r for r in _FUNC_REWRITES if r[1] not in labels]
    for lb in labels:
        _disabled.add(lb)
        print(f"[sqlguard] 已停用改写规则：{lb}", flush=True)


def _pre_for(sql: str) -> list[str]:
    """返回在执行该 SQL 之前需要先跑的语句（覆盖索引）。"""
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
    """返回 (改写后的 SQL, 命中的规则名列表)。

    两套机制互相独立：确定性修复看 LW_SQL_DET，索引注入看 LW_SQL_FIX。
    命中的规则名会被调用方用来做"执行失败就回退原文"的保护。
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
    """给 H2 的 JDBC URL 加调优参数（不改任何语义，只影响缓存/日志/排序内存）。

    动机（实测）：全区 210° 卡在 `CREATE INDEX ... ON TEMPO_3D_ALL_TEMPO_PRIORITIES`
    上超过 3 分钟不返回（同类索引在其它表上只要 12–32 秒），而这张表是所有尾流区
    3D 点表的 UNION ALL，行数随建筑数增长。H2 的默认页缓存与"内存中排序行数上限"
    都很小，超大表建索引会频繁落盘。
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
    """连接后执行的调优语句（不存在就报错跳过，绝不影响计算）。"""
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
    """只包 execute/executemany，其余原样委托。"""

    __slots__ = ("_c",)

    def __init__(self, cur):
        self._c = cur

    def __getattr__(self, name):
        return getattr(self._c, name)

    def execute(self, sql, *a, **k):
        s, fired = _apply(sql)
        if fired:
            print(f"[sqlguard] ✎ 改写命中 {fired}：{_flat(s, 160)}", flush=True)
        # ★ 大语句先打印"开始"，再执行：否则一条卡住几十分钟的 SQL
        #   要等它结束才出现在日志里，探针就失去了意义。
        big = _TARGET_RX.search(s) is not None or (
            len(s) > 300 and "CREATE TABLE" in s.upper())
        if big:
            print(f"[sqlguard] ▶ 开始执行大型语句：{_flat(s, 200)}", flush=True)
        # 需要时先补覆盖索引（只在命中目标 SQL 时发生一次）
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
            # ★ 改写导致执行失败 → 回退原文并停用规则。绝不因为改写让计算挂掉。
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
    """在 runner 进程里包一层 jaydebeapi；重复调用安全。"""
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
        # 第 2 个位置参数是 JDBC URL（jaydebeapi.connect(driver, url, ...)）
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
            # ★ 调优参数若被 H2 拒绝，必须能退回原样连接，否则整个计算会挂掉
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
    """在任务结束时打印最慢的若干条 SQL，便于事后归档。"""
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
