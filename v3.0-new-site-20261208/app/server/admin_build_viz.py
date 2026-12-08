#!/usr/bin/env python3
"""Offline rebuild of site visualization artifacts (no Web service needed).

Purpose
-------
* After changing machines / data, first prepare `config/domain_buildings.fgb`, then run:
      python admin_build_viz.py --config-dir /opt/liwan/work/config
* Rebuild only the 3D buildings: `--only buildings`; rebuild one job's grid: `--grid <job_id>`

Artifacts
---------
    config/buildings_3d.bld.json     frontend 3D view (WGS84 blocks)
    runs/<job>/viz/grid.grd(.json)   frontend cell grid (optional, --grid)

Why it exists: the 3D model and the grid are 'lazily generated' derived data;
after a server move / cache wipe, either wait for the first user to open them,
or fill them all in at once with this script.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE.parent) not in sys.path:
    sys.path.insert(0, str(_HERE.parent))


def _load_dotenv() -> None:
    """If `LW_WORK_DIR` is unset, try reading the site root `.env` (the one systemd uses).

    Pitfall: `config.py` derives its paths by going back up from `app/server`, so
    running the script directly lands on `app/work/config` (not the site's real
    `work/config`) — unless `.env` is loaded.
    """
    import os
    if os.environ.get("LW_WORK_DIR"):
        return
    for cand in (_HERE.parent.parent / ".env", Path("/opt/liwan/.env")):
        if cand.exists():
            try:
                for line in cand.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())
                print(f"[viz] 已加载 {cand}", flush=True)
            except Exception as exc:                          # noqa: BLE001
                print(f"[viz] 读 {cand} 失败：{exc}", flush=True)
            return


_load_dotenv()

from server import config                      # noqa: E402
from server import gdal_ops                    # noqa: E402


def build_buildings(cfg_dir: Path, force: bool) -> int:
    src = cfg_dir / "domain_buildings.fgb"
    out = (cfg_dir / "buildings_3d").with_suffix(".bld.json")
    if not src.exists():
        print(f"[b3d] 缺少域建筑文件：{src}", flush=True)
        return 2
    if out.exists() and not force:
        print(f"[b3d] 已存在（{out.stat().st_size/1e6:.1f} MB），跳过：{out}",
              flush=True)
        return 0
    t0 = time.time()
    info = gdal_ops.export_buildings_3d(src, cfg_dir / "buildings_3d",
                                        simplify_tol_m=1.5)
    dt = time.time() - t0
    print(f"[b3d] 生成完成 {out.stat().st_size/1e6:.1f} MB · {dt:.1f} s · "
          f"{json.dumps(info, ensure_ascii=False)[:200]}", flush=True)
    return 0


def build_grid(job_id: str, cfg_dir: Path, force: bool) -> int:
    run = config.RUNS_DIR / job_id
    hws = run / "z1_5" / "urock_outputHWS.tif"
    if not hws.exists():
        cands = sorted((run / "z1_5").glob("*HWS.tif")) if (run / "z1_5").exists() else []
        if not cands:
            print(f"[grid] 找不到 HWS 栅格：{hws}", flush=True)
            return 2
        hws = cands[0]
    bld = cfg_dir / "domain_buildings.fgb"
    base = run / "viz" / "grid"
    base.parent.mkdir(parents=True, exist_ok=True)
    if base.with_suffix(".grd").exists() and not force:
        print(f"[grid] 已存在，跳过（加 --force 重建）：{base}", flush=True)
        return 0
    t0 = time.time()
    meta = gdal_ops.export_cell_grid(hws, bld, base,
                                     gust_factor=config.GUST_FACTOR)
    dt = time.time() - t0
    print(f"[grid] 完成 {base.with_suffix('.grd')} · {dt:.1f} s · "
          f"{json.dumps(meta.get('stats', {}), ensure_ascii=False)[:200]}",
          flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="重建站点可视化产物")
    ap.add_argument("--config-dir", default=str(config.CONFIG_DIR),
                    help="站点 config 目录（默认 %(default)s）")
    ap.add_argument("--only", choices=["buildings", "grid"], default=None)
    ap.add_argument("--grid", metavar="JOB_ID", default=None,
                    help="重建某任务的格子图")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    cfg = Path(a.config_dir)
    rc = 0
    if a.only != "grid":
        rc |= build_buildings(cfg, a.force)
    if a.only != "buildings" and a.grid:
        rc |= build_grid(a.grid, cfg, a.force)
    return rc


if __name__ == "__main__":
    sys.exit(main())
