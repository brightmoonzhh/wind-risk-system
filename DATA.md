# 数据说明

本仓库**只包含代码**，不包含任何业务数据。运行系统前需要自行准备下列数据，
并按目录结构放置。

## 1. 需要的数据

| 数据 | 建议路径 | 用途 | 缺失时的表现 |
|---|---|---|---|
| 建筑面数据（shp） | `data/LIWANbuilding/LIWANbuilding.shp`（含 .shx/.dbf/.prj/.cpg） | 计算域构建、3D 建筑体块、高度统计 | `/api/domain/prepare` 返回 409 且提示缺数据；地图无建筑 |
| 树木倒伏点位（shp，可选） | `data/LIWANtree/LIWANtree.shp` | 历史倒伏点位图层 | 该图层静默不显示（仅控制台告警） |
| 计算域引导产物（可选） | `work/config/domain.json`、`domain_buildings.fgb`、`domain_hull.fgb`、`buildings_3d.bld.json` | 省掉首次 1–2 分钟建域 | 缺失时首次准备会现场重建 |
| 建筑瓦片（可选，v3.0 WebGL 用） | `app/web/tiles/` | WebGL 后端的建筑网格 | `?renderer=webgl` 自动回退 Canvas 2D |

> 路径都可由环境变量覆盖：`LW_DATA_DIR`、`LW_BUILDINGS`、`LW_WORK_DIR`。

## 2. 数据来源与合规

建筑与树木数据属于**测绘/规划类业务数据**，请确认你拥有相应的使用与再分发权利后再使用。
本仓库不提供这些数据，也不对其准确性负责。

## 3. 没有数据时能做什么

- 前端页面、登录、管理员后台（v3.0）都可以正常打开与操作；
- 计算与出图功能需要建筑数据，缺少时会在"准备计算域"这一步给出明确提示；
- 想快速浏览界面，可用 v3.0 的 `/admin` 后台查看账号管理、历史记录管理界面。

## 4. 自己准备数据的最小流程

```bash
# 1) 放置数据
mkdir -p data/LIWANbuilding data/LIWANtree
cp /your/path/LIWANbuilding.* data/LIWANbuilding/
cp /your/path/LIWANtree.*     data/LIWANtree/   # 可选

# 2) 启动服务后准备计算域（首次 1–2 分钟）
curl -X POST -H 'Host: localhost' http://127.0.0.1:8080/api/domain/prepare

# 3) 打开页面，选风向/风速/分辨率开始计算
```

如果要把计算结果分享给别人，请自行确认数据与成果的合规性。
