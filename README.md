# 荔湾区大风风险图 · 代码仓库（公开版）

本仓库收录「荔湾区大风风险识别系统」各版本的**源代码**（不含数据、二进制与内部文档）。

> ⚠️ 本仓库**只包含代码**。城市建筑模型（shp）、树木倒伏点位、预烘焙瓦片、计算域产物、
> 账号表等**均未包含**，详见 [DATA.md](DATA.md)。

## 版本目录

| 目录 | 说明 | 状态 |
|---|---|---|
| `v1.0-old-site/` | 旧站（PyQGIS + UMEP URock 版） | 归档 |
| `v2.0-new-site/` | 新站首版（自有引擎：run_prod.sh + H2GIS/JTS + numba） | 归档 |
| `v2.1-new-site-20261105/` | 出图工作台 / 建筑掩膜 / 风险区域图 | 归档 |
| `v2.2-new-site-20261111/` | 风速图与风险区域图拆分、4 套配色、DPI 自定义 | 归档 |
| `v2.3-new-site-20261125/` | 风速参考高度、风廓线三选一、倒伏树木点位出图 | 归档 |
| `v3.0-new-site-20261208/` | 管理员系统、存储保留策略、前端性能优化、可选 WebGL 后端 | 当前 |

每个版本目录内结构一致：

```
app/server/     后端（Python 标准库 HTTP 服务 + GDAL/URock 适配层）
app/web/        前端（原生 JS + Canvas2D，v3.0 起含可选 WebGL 后端）
engine/tests/   引擎调用与校验脚本（run_prod.sh / halo_run.py / 对比脚本）
engine/src/compat/  兼容层
deploy/         systemd / 环境变量模板
install.sh / check_env.sh / smoke_test.sh   部署与自检脚本
```

## 界面截图

### 登录（用户 / 管理员双入口）

![登录页](docs/screenshots/01-login.png)

### 3D 地图（风场 + 建筑体块 + 倒伏树木点位）

![地图](docs/screenshots/02-map.jpg)

> 地图底图 © 高德地图，此处仅作界面示意；程序运行时需自行配置 Key，未配置则降级为无底图模式。

### 管理后台（V3.0）

| 账号管理 | 历史记录管理 |
|---|---|
| ![账号管理](docs/screenshots/03-admin-accounts.png) | ![历史记录](docs/screenshots/04-admin-history.png) |

## 数据说明（重要）

本仓库**不含**任何业务数据。缺少数据时：

- `/api/domain/prepare` 会返回 409，并提示"本仓库是公开代码版，不含城市建筑/树木数据"；
- 前端树木点位图层会静默降级（仅告警，不影响其它图层）；
- WebGL 后端（`?renderer=webgl`）因缺少瓦片会自动回退到 Canvas 2D。

需要自行准备的数据与放置位置见 [DATA.md](DATA.md)。

## 第三方组件

以下组件**未包含**在本仓库中，需要自行获取：

| 组件 | 用途 | 许可 |
|---|---|---|
| **UMEP URock**（`engine/src/URock`） | 风场求解内核 | GPL-3.0（UMEP 项目） |
| **H2GIS / urock_pack.jar** | 引擎依赖的 Java 库 | 见其原始许可 |

本仓库中的 `engine/tests/*` 是**调用这些组件的胶水代码**；没有上述组件时无法实际计算。

## 配置与密钥

所有密钥、口令、服务器地址都用占位符表示：

| 占位符 | 含义 |
|---|---|
| `<REDACTED:LW_AMAP_KEY>` / `<REDACTED:LW_AMAP_SECURITY>` | 高德地图 JS Key 与安全密钥 |
| `<REDACTED:LW_SESSION_SECRET>` | 会话签名密钥 |
| `CHANGE_ME_LOGIN_PASSWORD` | 旧版单账号口令兜底（已被 users.json 取代） |
| `<SERVER_IP>` | 服务器地址 |

部署时通过 `install.sh` 参数或 `.env` 注入真实值，**不要把真实密钥提交回仓库**。

## 许可与致谢

### 本仓库代码

本仓库**自有代码**（`app/`、`deploy/`、`install.sh` 等部署脚本、`engine/tests/` 下的调用与校验脚本、
`tools/`、文档）采用 **MIT License**，见 [LICENSE](LICENSE)。

也就是说：任何人都可以自由使用、修改、再发布、商用，只需保留版权声明与许可声明。

### 第三方组件（不包含在本仓库）

本项目的风场计算依赖 **URock** —— UMEP（Urban Multi-scale Environmental Predictor）的
城市风场模型插件：

| 项 | 说明 |
|---|---|
| 作者 | Jérémy Bernard、Fredrik Lindberg、Sandro Oswald |
| 论文 | *URock 2023a: an open-source GIS-based wind model for complex urban settings*，GMD 16, 5703–5727, 2023，<https://doi.org/10.5194/gmd-16-5703-2023> |
| 源码 | <https://github.com/UMEP-dev/UMEP-processing>（UMEP 项目） |
| 数据与论文复现包 | <https://doi.org/10.5281/zenodo.7681245> |
| 许可 | **GNU GPL-3.0**（UMEP 与 UMEP for Processing 均使用 GPL-3） |

**URock 是开源可改的**，但因为是 GPL-3（强著佐权）：

- ✅ 可以自由使用、修改、分发，包括商用；
- ⚠️ 如果你**分发修改后的 URock / UMEP**，必须同样以 GPL-3 发布并附源码与许可声明；
- ⚠️ 本仓库的 MIT 只覆盖**我自己的代码**；你把 URock 与本仓库代码组合再分发时，
  整体要遵守 GPL-3。

本仓库**没有**包含 `engine/src/URock` 与 H2GIS 的 jar：一是合规，二是体积。
`engine/tests/*` 是调用它们的胶水代码，运行前需要自行安装 UMEP/URock。

## 安全

仓库内不含任何真实密钥、口令、内网地址或用户数据（已逐文件核查）。
如发现遗漏，请提 issue，我会尽快处理。
