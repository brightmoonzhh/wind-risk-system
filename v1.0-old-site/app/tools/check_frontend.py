"""前端结构校验（状态机版）：括号闭合 + 关键函数/常量存在性。

用于在没有浏览器的环境里做最基本的完整性检查。
注意：这只是语法级检查，真正的渲染效果必须在浏览器里验证。
"""
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"

EXPECT = {
    "gcj.js": {
        "funcs": ["outOfChina", "transformLat", "transformLon", "delta",
                  "wgs84ToGcj02", "gcj02ToWgs84", "boundsWgs84ToGcj02",
                  "offsetMeters"],
        "consts": [],
        "apis": ["GCJ"],
    },
    "map3d.js": {
        "funcs": ["lonToWorldX", "latToWorldY", "worldXToLon", "worldYToLat",
                  "createViewport", "loadGrid", "loadBuildings",
                  "colorForGust", "setLegend", "useGcj", "ensureCanvas",
                  "draw", "drawCells", "drawBuildings", "loadScript",
                  "tryLoadAmap", "bindManualInteraction", "init",
                  "fitToDomainFromMeta", "render", "redraw", "fitToDomain",
                  "setHoverCallback", "toggleBuildings", "toggleWind",
                  "pickAt", "info"],
        "consts": ["TILE", "MAX_LAT"],
        "apis": ["Map3D"],
    },
    "history.js": {
        "funcs": ["fmtTime", "fmtDur", "dirLabel", "load", "render",
                  "clearAll", "init"],
        "consts": [],
        "apis": ["HistoryPanel"],
    },
    "app.js": {
        "funcs": ["api", "beaufort", "dirName", "fmt", "fmtTime", "setNote",
                  "setLoading", "bindNav", "bindControls", "renderBasemaps",
                  "reinitMap", "ensureBuildings", "loadResultInto3D",
                  "renderLegend", "renderStats", "prepareDomain", "submitJob",
                  "startPolling", "pollJob", "onJobFinished", "setStatus",
                  "renderLog", "loadDomain", "bindHover", "colorForGust",
                  "levelName", "boot"],
        "consts": ["BEAUFORT", "DIR_NAMES", "S"],
        "apis": [],
    },
}

PAIRS = {")": "(", "]": "[", "}": "{"}


def scan_balance(src: str, name: str) -> list:
    """状态机扫描：识别字符串/模板串/注释，检查括号闭合。"""
    stack, errors = [], []
    line, i, n = 1, 0, len(src)
    state = "code"
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "\n":
            line += 1
        if state == "code":
            if ch == "/" and nxt == "/":
                state = "line_comment"; i += 2; continue
            if ch == "/" and nxt == "*":
                state = "block_comment"; i += 2; continue
            if ch == "'":
                state = "sq"; i += 1; continue
            if ch == '"':
                state = "dq"; i += 1; continue
            if ch == "`":
                state = "tpl"; i += 1; continue
            if ch in "([{":
                stack.append((ch, line))
            elif ch in ")]}":
                if not stack:
                    errors.append(f"{name}:{line} 多余的 {ch}")
                else:
                    op, ol = stack.pop()
                    if op != PAIRS[ch]:
                        errors.append(
                            f"{name}:{line} {ch} 与第 {ol} 行的 {op} 不匹配")
        elif state == "line_comment":
            if ch == "\n":
                state = "code"
        elif state == "block_comment":
            if ch == "*" and nxt == "/":
                state = "code"; i += 2; continue
        elif state in ("sq", "dq"):
            if ch == "\\":
                i += 2; continue
            if (state == "sq" and ch == "'") or (state == "dq" and ch == '"'):
                state = "code"
        elif state == "tpl":
            if ch == "\\":
                i += 2; continue
            if ch == "`":
                state = "code"
        i += 1
    if state != "code":
        errors.append(f"{name}: 文件结束时仍处于 {state}（字符串/注释未闭合）")
    for op, ol in stack:
        errors.append(f"{name}: 第 {ol} 行的 {op} 未闭合")
    return errors


def main() -> int:
    print("=" * 68)
    print("前端文件结构校验")
    print("=" * 68)
    all_errors, missing = [], []

    for fname, spec in EXPECT.items():
        p = WEB / fname
        if not p.exists():
            all_errors.append(f"{fname} 不存在")
            continue
        src = p.read_text(encoding="utf-8")
        errs = scan_balance(src, fname)
        all_errors += errs
        mark = "✅" if not errs else "❌"
        print(f"  {mark} {fname:14s} {src.count(chr(10)) + 1:>5} 行  "
              f"{len(src):>6,} 字符")
        for fn in spec["funcs"]:
            if not re.search(r"(?:^|\s|,)" + re.escape(fn) + r"\s*[:(=]", src,
                             re.M):
                missing.append(f"{fname}: 函数 {fn}")
        for c in spec["consts"]:
            if f"const {c}" not in src:
                missing.append(f"{fname}: 常量 {c}")
        for a in spec["apis"]:
            if a not in src:
                missing.append(f"{fname}: 对外对象 {a}")

    # HTML 引用的脚本是否都存在（忽略 ?v= 这类查询串）
    html = (WEB / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r'src="/static/([^"]+)"', html)
    print()
    print("  index.html 引用的脚本：")
    for r in refs:
        plain = r.split("?", 1)[0]
        ok = (WEB / plain).exists()
        print(f"    {'✅' if ok else '❌'} {r}")
        if not ok:
            missing.append(f"index.html 引用了不存在的 {plain}")
    # 必要元素
    missing_elems = []
    for eid in ("navbar", "map-host", "history-list", "basemap-list",
                "legend", "hover-info", "speed", "direction", "run",
                "show-buildings", "show-wind", "view-note", "loading",
                "render-badge", "rb-text", "rb-dot"):
        if f'id="{eid}"' not in html:
            missing_elems.append(eid)
    if missing_elems:
        print(f"    ❌ 缺少元素：{missing_elems}")
        for e in missing_elems:
            missing.append(f"index.html 缺少元素 #{e}")
    else:
        print("    ✅ 关键 DOM 元素齐全")

    print()
    print("=" * 68)
    if all_errors:
        print("括号/字符串问题：")
        for e in all_errors:
            print(f"  ❌ {e}")
    if missing:
        print("缺失的符号/元素：")
        for m in missing:
            print(f"  ❌ {m}")
    if not all_errors and not missing:
        print("✅ 全部前端文件结构正确")
        print("=" * 68)
        return 0
    print("=" * 68)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
