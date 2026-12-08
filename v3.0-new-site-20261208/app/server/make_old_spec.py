"""Build the spec for one run through the old site (UMEP/QGIS path) and print the run command.

Usage (under D:\\RuanJian\\deepseekharness):
    python app\\server\\make_old_spec.py --dir 0 --speed 20 --tag old_n20
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from server import config  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", type=float, default=0.0)
    ap.add_argument("--speed", type=float, default=20.0)
    ap.add_argument("--tag", default="old_n20")
    a = ap.parse_args()

    run_dir = config.RUNS_DIR / a.tag
    run_dir.mkdir(parents=True, exist_ok=True)
    spec = {
        "buildings": str(config.CONFIG_DIR / "domain_buildings.fgb"),
        "height_field": "height",
        "out_dir": str(run_dir),
        "wind_speed": a.speed,
        "wind_direction": a.dir,
        "ref_wind_height": config.REF_WIND_HEIGHT,
        "horizontal_res": config.HORIZONTAL_RES,
        "vertical_res": config.VERTICAL_RES,
        "output_heights": f"{config.OUTPUT_HEIGHT:g}",
        "output_filename": "urock_output",
        "profile_type": config.PROFILE_TYPE,
        "save_vector": True,
        "qgis_prefix": str(config.QGIS_PREFIX or r"D:\RuanJian\QGIS\apps\qgis"),
        "plugin_dirs": [],
        "domain_dir": str(config.CONFIG_DIR),
        "height_cap": float(config.HEIGHT_CAP),
    }
    p = run_dir / "spec.json"
    p.write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"[spec] {p}")
    print(f"[run]  cd {HERE}")
    print(f'[run]  "D:\\RuanJian\\QGIS\\bin\\python-qgis.bat" -X utf8 urock_runner.py '
          f'--spec "{p}"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
