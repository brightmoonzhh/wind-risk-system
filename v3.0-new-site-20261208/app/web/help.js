/* =========================================================================
 * Site usage guide (2026-11-11) — overlay, lazy-loaded
 *
 * Why a separate file: the body contains formulas and tables, about 28 KB, and is
 * only needed when "Usage guide" is opened;
 * app.js loadHelpAssets() fetches it via ASSET_V, version follows ?v= of index.html.
 * Top bar structure matches the map workbench (centered title, close button far right and red).
 *
 * Wording constraints (user requested twice on 2026-11-11):
 *   · Keep the **language** of a paper: objective, coherent, causal; not colloquial, no parallelism, no slogans;
 *   · Avoid the **format** of a paper: no title block / abstract / keywords / references — this site is not novel work;
 *   · Opening must state: the site is built on the URock plugin, only code and engineering were optimized, the underlying computation logic was not changed.
 * Source: site usage guide (calculation logic and input parameters), 2026-11-11
 *   · Technical content, numbers and table data match that document; "front-end implementation suggestions" excluded (written for developers).
 * ========================================================================= */
(function () {
  'use strict';

  const SUB = '计算方法与输入参数 · 2026-11-11';

  /* ------------------------------------------------------------ Body */
  const DOC = `
<p class="hlp-lead">本站点基于 URock 城市风场模拟插件搭建。站点对该插件的底层代码做了运行速度方面的优化，
另承担服务封装、结果缓存与派生、坐标系对齐、三维渲染与出图等工程实现与呈现层的工作。
整体计算逻辑与计算结果保持不变：插件的模型、公式与经验系数均按原样使用，优化只作用在运行效率上。</p>
<p class="hlp-lead">插件求解的是中性层结下的稳态平均风速场，分两步：先用 Röckle 系列经验分区给出初场，
再以不可压连续性方程为约束做质量守恒修正，属 QUIC-URB 类快速城市风场模型。它与计算流体力学（CFD）不同，
不求解湍流闭合方程，因此单次计算可在十余分钟内完成（15 m 网格约 12 分钟），
代价是无法刻画湍流脉动、热力效应与地形起伏。以下按计算逻辑、输入参数、结果可信度三部分说明这些内容，
供使用时判断结果的适用范围。</p>

<h2 id="sec-flow" data-toc="1 计算逻辑">1　计算逻辑</h2>

<h3 id="s11" data-toc="1.1 建筑模型预处理">1.1　建筑模型预处理</h3>
<p>建筑底面多边形与高度字段是插件的第一项输入，本区共 18,833 栋。原始建筑单体先按 0.3 m 缓冲做并集与规整，
合并为连续的街区块。这样处理的原因是：若不并块，相邻建筑之间小于 0.3 m 的缝隙会被误判为通风通道，
计算结果中会出现虚假的穿堂风。街区块内前后高差较大的部分（裙楼与塔楼）再按高度切成若干叠层，
各层独立参与后续计算。对每个叠层，按当前风向计算垂直于风向的有效宽度 W、沿风向的有效长度 L 与高度 H，
并区分上风立面与下风立面，作为分区几何的起点。</p>
<p>这一简化把建筑化简为街区块与叠层，阳台、架空层与屋顶设备等细部不进入模型，其影响不计入结果。</p>

<h3 id="s12" data-toc="1.2 经验分区">1.2　经验分区与分区几何</h3>
<p>Röckle 方法把建筑周围的流场划分为若干特征区，每个区用一个经验系数折减参考风速。
插件使用五类、九张分区表，见表 1。</p>
<p class="hlp-cap">表 1　五类九张分区表</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>大类</th><th>分区表</th><th>物理含义</th></tr></thead>
  <tbody>
    <tr><td>位移</td><td><code>DISPLACEMENT</code>、<code>DISPLACEMENT_VORTEX</code></td><td>迎风面导致的气流抬升与绕行</td></tr>
    <tr><td>空腔</td><td><code>CAVITY</code>、<code>CAVITY_BACKWARD</code></td><td>背风面紧邻的回流区</td></tr>
    <tr><td>尾流</td><td><code>WAKE</code>、<code>WAKE_BACKWARD</code></td><td>回流区下游的扰动区</td></tr>
    <tr><td>街谷</td><td><code>STREET_CANYON</code></td><td>两栋建筑之间的通道</td></tr>
    <tr><td>屋顶</td><td><code>ROOFTOP_PERPENDICULAR</code>、<code>ROOFTOP_CORNER</code></td><td>屋面上方的再附着与角部绕流</td></tr>
  </tbody>
</table></div>
<p>分区几何由立面出发构造。位移区与空腔区分别自上风立面、下风立面沿相应方向生成半椭圆；
尾流区自空腔区末端向下游延伸；街谷区由相邻建筑的上、下风立面相交后切分；
屋顶区则在屋面上方按屋面高度与风向角生成。各区的特征长度由表 2 的经验式给出。</p>
<p class="hlp-cap">表 2　分区特征长度</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>量</th><th>公式</th><th>位置</th></tr></thead>
  <tbody>
    <tr><td>位移区长度 <code>Lf</code></td><td><code>1.5·W / (1 + 0.8·W/H)</code></td><td>上风侧</td></tr>
    <tr><td>位移涡长度 <code>Lfv</code></td><td><code>0.6·W / (1 + 0.8·W/H)</code></td><td>上风侧近立面</td></tr>
    <tr><td>空腔区长度 <code>Lr</code></td><td><code>1.8·W / ((L/H)^0.3 · (1 + 0.24·W/H))</code></td><td>下风侧</td></tr>
    <tr><td>尾流区长度 <code>Lw</code></td><td><code>3 · Lr</code></td><td>下风侧</td></tr>
    <tr><td>屋顶回流高度 <code>Hcm</code></td><td><code>0.22 · (0.67·min(H,W) + 0.33·max(H,W))</code></td><td>屋顶垂直区</td></tr>
    <tr><td>屋顶回流长度 <code>Lc</code></td><td><code>0.9 · (0.67·min(H,W) + 0.33·max(H,W))</code></td><td>屋顶垂直区</td></tr>
    <tr><td>屋顶角部系数 <code>C1</code></td><td><code>1 + 0.05·W/H</code></td><td>屋顶角部区</td></tr>
  </tbody>
</table></div>
<p>各分区的风速折减系数列于表 3。系数均为无量纲量，作用于该区所取的参考风速（见 1.4 表 5）。
表中系数均不大于 1，负值表示该区内风向与来流相反。位移区的系数上限为 0.40，即该区内风速最多保留
来流的四成；空腔区贴近立面时系数为 −1，表示气流完全反向。尾流区不替换已选中的分区值，
而是以权重的形式乘到该值上，因此表 3 中尾流一行给出的是权重而非系数。</p>
<p class="hlp-cap">表 3　分区风速折减系数（z 为离地高度）</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>分区</th><th>公式</th><th>取值范围</th><th>参考风速</th></tr></thead>
  <tbody>
    <tr><td>位移</td><td><code>0.4 · (z/H)^0.16</code></td><td>0 ~ 0.40</td><td>楼高处</td></tr>
    <tr><td>位移涡</td><td><code>−(0.6·cos(πz/0.5H) + 0.05) · 0.6·sin(π·DY)</code></td><td>约 ±0.4</td><td>10 m 处</td></tr>
    <tr><td>空腔</td><td><code>−(1 − DY/√(1−(z/H)²))²</code></td><td>0 ~ −1</td><td>楼高处</td></tr>
    <tr><td>空腔（背风）</td><td><code>+(1 − DY/√(1−(z/H)²))²</code></td><td>0 ~ +1</td><td>楼高处</td></tr>
    <tr><td>尾流</td><td>权重 <code>t = 1 − D0C_DY_15·(1−(z/H)²)^0.75</code></td><td>0 ~ 1</td><td>该点高度</td></tr>
    <tr><td>尾流（背风）</td><td><code>−1 + (D0C_DY_15·√(1−(z/H)²))^1.5</code></td><td>0 ~ −1</td><td>楼高处</td></tr>
    <tr><td>街谷</td><td>几何式，含 <code>(Hc/Lc)²/(1+(Hc/Lc)²)</code> 与 <code>0.6·ΔH</code> 项</td><td>0 ~ 1</td><td>楼高处</td></tr>
    <tr><td>屋顶垂直</td><td><code>−((H+Hr−z)/10)^0.16 · |H+Hr−z|/Hr</code></td><td>0 ~ −1</td><td>10 m 处</td></tr>
    <tr><td>屋顶角部</td><td><code>−C1·sin(2θ) · 高度衰减项</code>、<code>−C1·sin²θ · 高度衰减项</code></td><td>≤ 约 1.1</td><td>10 m 处</td></tr>
  </tbody>
</table></div>
<p class="hlp-remark">注：结果中出现的、大于来流的风速，来自 1.5 节的质量守恒修正与屋顶角部的 C1 系数，
并非上述分区系数所致。</p>

<h3 id="s13" data-toc="1.3 网格与分区归属">1.3　网格与分区归属</h3>
<p>在计算域上铺设 nx × ny 个地面格点，间距即水平分辨率，默认 15 m；15 m 档为 659 × 875 = 576,625 个点，
按行优先编号（编号 = 行号 × 列数 + 列号）。垂直方向自 dz/2 起、以 dz 为步长向上分层，
dz = 3 m 时层高依次为 1.5、4.5、7.5 m 等。</p>
<p>每个地面格点需判断落在哪些分区的多边形内，判定用空间索引加点面测试。实测一个格点平均覆盖一到两个分区：
约 41% 属于一个、36% 属于两个、12% 属于三个，最多可达七个。当多个分区同时覆盖同一（格点, 层）时，
按表 4 的优先级只保留一个；同一优先级内取最上游者，其次取更高者。</p>
<p class="hlp-cap">表 4　分区归属优先级</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>优先级</th><th>分区</th><th>同级裁决</th></tr></thead>
  <tbody>
    <tr><td>1</td><td>街谷</td><td>最上游 → 更高</td></tr>
    <tr><td>2</td><td>空腔</td><td>同上</td></tr>
    <tr><td>3</td><td>屋顶垂直 / 屋顶角部 / 位移涡</td><td>同上</td></tr>
    <tr><td>4</td><td>位移</td><td>同上</td></tr>
    <tr><td>5</td><td>尾流</td><td>同上（尾流为权重）</td></tr>
  </tbody>
</table></div>
<p>分区归属给出的是平面结果。对每个（格点, 层），还要按该分区的垂直公式计算该层系数，
并按其有效高度范围筛选（例如屋顶区只在楼顶以上有效）。因此各层系数是独立计算的，
不由相邻层插值得到。</p>

<h3 id="s14" data-toc="1.4 初始风场">1.4　初始风场</h3>
<p>初始风场由垂直风廓线与分区系数共同确定，生产配置采用幂律廓线，见式 (1)。</p>
<div class="hlp-eq"><span>V(z) = V_ref · (z / z_ref)^p　，　p = 0.12·z0 + 0.18</span><span class="no">(1)</span></div>
<p>式中 V_ref 为界面输入的风速，z_ref 为风速参考高度（界面可设，默认 10 m，见 2.2 节）。地表粗糙度 z0 由建筑迎风面积密度 λf
与平均建筑高度 Hr 按 Hanna 与 Britter（2002）的经验关系确定：λf ≤ 0.15 时取 z0 = λf·Hr，
否则取 z0 = 0.15·Hr。本区 λf ≈ 0.146、Hr ≈ 18.0 m，相应 z0 ≈ 2.39–2.64 m（随风向略有变化），
幂指数 p ≈ 0.47–0.50。因此当 10 m 处风速为 10 m/s 时，1.5 m 处约为 3.9 m/s，相当于前者的 39%。</p>
<p>不同分区以不同高度的风速作为参考，见表 5。</p>
<p class="hlp-cap">表 5　各分区的参考风速</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>参考类型</th><th>用于</th><th>取值</th></tr></thead>
  <tbody>
    <tr><td>楼高处风速</td><td>位移、空腔、街谷、背风区</td><td><code>V(H)</code></td></tr>
    <tr><td>10 m 处风速</td><td>屋顶区、位移涡</td><td><code>V_ref</code></td></tr>
    <tr><td>该点高度风速</td><td>尾流</td><td><code>V(z)</code></td></tr>
  </tbody>
</table></div>
<p>分区模型会使某一层的平均风速整体偏离廓线值。初场构造完成后，按层把平均水平风速缩放回该层廓线值，
使分区只重新分配动量而不改变总量；建筑内部格点的风速置零。</p>

<h3 id="s15" data-toc="1.5 质量守恒修正">1.5　质量守恒修正</h3>
<p>经验初场一般不满足连续性条件，插件以不可压、无源的质量守恒（式 2）为约束，对全场做一次投影修正。</p>
<div class="hlp-eq"><span>∂u/∂x + ∂v/∂y + ∂w/∂z = 0</span><span class="no">(2)</span></div>
<p>修正量只允许取梯度型分量，以避免引入虚假旋转，见式 (3)。</p>
<div class="hlp-eq"><span>u = u0 + (1/2α²)·∇λ</span><span class="no">(3)</span></div>
<p>代入式 (2)，得到关于拉格朗日乘子 λ 的泊松方程，其作用相当于压力修正，见式 (4)。</p>
<div class="hlp-eq"><span>∇²λ = −2α²·∇·u0</span><span class="no">(4)</span></div>
<p>离散后对每个活跃格点求解，边界取 λ = 0，建筑内部不参与。求解采用 Gauss–Seidel 就地扫描加超松弛，
见式 (5)。</p>
<div class="hlp-eq long"><span>λ[i,j,k] ← ω·[(S + e·λ[i+1] + f·λ[i−1] + A(g·λ[j+1] + h·λ[j−1]) + B(m·λ[k+1] + n·λ[k−1])) / (2(o + A·p + B·q))] + (1−ω)·λ_old</span><span class="no">(5)</span></div>
<p>式中 A = dx²/dy²（15 m 网格为 1），B = dx²/dz²（dx = 15、dz = 3 时为 25）；S 为预计算的散度源项；
e…q 为近壁修正系数，默认取 1，贴墙或贴顶时取 0 或 0.5；松弛因子 ω 由网格谱半径估计，越界时取 1.78。
收敛判据为 Σ|λ_new − λ_old| / Σ|λ_new| 小于 1e-4，上限 2000 轮；15 m 档实测约 900 轮收敛。</p>
<p>求得 λ 后按式 (6) 回代，得到修正后的风场；修正后各活跃格点的离散散度接近零。</p>
<div class="hlp-eq"><span>u[i+1] = u0[i+1] + 0.5·(1/α²)·(λ[i+1] − λ[i])/dx</span><span class="no">(6)</span></div>
<p>最后把结果整体旋转回真北，旋转角为 −windDirection；取 1.5 m 层作为输出，若输出高度不是标准层，
则在相邻两层之间线性插值。</p>

<h3 id="s16" data-toc="1.6 输出量">1.6　输出量</h3>
<p>每个格点输出四个量，定义见表 6。其中 HWD 表示风吹向的方位，与输入的来向相反。</p>
<p class="hlp-cap">表 6　输出指标的定义</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>指标</th><th>含义</th><th>定义</th></tr></thead>
  <tbody>
    <tr><td><code>HWS</code></td><td>水平风速</td><td><code>√(u² + v²)</code></td></tr>
    <tr><td><code>WS</code></td><td>三维风速</td><td><code>√(u² + v² + w²)</code></td></tr>
    <tr><td><code>HWD</code></td><td>风向（吹向）</td><td>由 <code>atan2(v,u)</code> 换算</td></tr>
    <tr><td><code>VWS</code></td><td>垂直风速</td><td><code>w</code></td></tr>
  </tbody>
</table></div>
<p>每次计算同时写出四个产物：主交付文件 urock_output.fgb、九类分区的点云 GeoJSON、
三维场 solver_fields.npz 以及网格元数据 grid_meta.json。</p>

<h3 id="s17" data-toc="1.7 计算规模与耗时">1.7　计算规模与耗时</h3>
<p>在 15 m 网格、垂直分辨率 3 m、封顶 270 m、北风 10 m/s 的配置下，单次计算约 749 s，
同配置最好成绩 646 s，各阶段耗时见表 7。网格加密到 10 m 或 6 m 时，地面格点数分别增至约 130 万与 360 万，
耗时与内存随之上升，具体量级见 2.4 节表 9。</p>
<p class="hlp-cap">表 7　各阶段耗时（15 m / dz 3 / 封顶 270 / 北风 / 10 m/s）</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>阶段</th><th>耗时</th></tr></thead>
  <tbody>
    <tr><td>建筑预处理（并块、属性、立面）</td><td>约 15 s</td></tr>
    <tr><td>九类分区生成</td><td>约 132 s</td></tr>
    <tr><td>网格与分区归属</td><td>262.7 s（其中格点归属 127.1 s）</td></tr>
    <tr><td>质量守恒求解</td><td>171.5 s（快峰约 110 s）</td></tr>
    <tr><td>旋转与产物写出</td><td>124.1 s</td></tr>
    <tr><td>进程开销</td><td>38.1 s</td></tr>
    <tr><td>合计</td><td>约 749 s（同配置最好 646 s）</td></tr>
  </tbody>
</table></div>

<h3 id="s18" data-toc="1.8 适用范围与局限">1.8　适用范围与局限</h3>
<p>模型考虑的因素包括：建筑遮挡、绕流、回流与尾流，街谷通道效应，质量守恒，风速随高度的变化，
以及建筑周边的经验加速与减速。未考虑的因素包括：温度与浮力、逆温与热岛环流，湍流脉动与阵风，
地形起伏（按平地处理），时间变化（求解稳态），以及阳台、架空层与屋顶设备等细部。</p>
<p>因此本站结果适合比较不同朝向、不同密度街区之间的相对风环境差异，以及识别风险偏高的区域。
不宜直接用作结构抗风设计、通风量核算或瞬时风速预报的依据。</p>
<p class="hlp-remark">注：本节公式与系数的出处为 URock 所依据的公开文献——Röckle（1990）、Kaplan 与 Dinar（1996）、
Bagal 等（2004）、Pol 等（2006）、Pardyjak 与 Brown（2003，QUIC-URB）。本站未改动这些公式。</p>

<h2 id="sec-input" data-toc="2 输入参数">2　输入参数</h2>

<h3 id="s21" data-toc="2.1 参数汇总">2.1　参数汇总</h3>
<p>界面上可编辑与只读的参数汇总于表 8。</p>
<p class="hlp-cap">表 8　输入参数汇总</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>参数</th><th>单位</th><th class="num">默认</th><th>建议范围</th><th>状态</th><th>含义</th></tr></thead>
  <tbody>
    <tr><td>风速</td><td>m/s</td><td class="num">10</td><td>1 ~ 30</td><td><span class="hlp-badge ok">可编辑</span></td><td>参考高度处的风速</td></tr>
    <tr><td>参考高度</td><td>m</td><td class="num">10</td><td>1 ~ 500</td><td><span class="hlp-badge ok">可编辑</span></td><td>风速对应的离地高度</td></tr>
    <tr><td>风廓线</td><td>—</td><td class="num">幂律</td><td>固定</td><td><span class="hlp-badge ro">只读</span></td><td>风速随高度变化</td></tr>
    <tr><td>自定义廓线</td><td>—</td><td class="num">无</td><td>—</td><td><span class="hlp-badge no">未接入</span></td><td>上传高度–风速表</td></tr>
    <tr><td>垂直分辨率</td><td>m</td><td class="num">3</td><td>3 / 5 / 10</td><td><span class="hlp-badge ok">可编辑</span></td><td>垂直层间距</td></tr>
    <tr><td>水平分辨率</td><td>m</td><td class="num">15</td><td>5 / 6 / 10 / 15 / 20</td><td><span class="hlp-badge ok">可编辑</span></td><td>网格间距</td></tr>
    <tr><td>封顶高度</td><td>m</td><td class="num">270</td><td>90 ~ 270</td><td><span class="hlp-badge ok">可编辑</span></td><td>建筑高度上限</td></tr>
    <tr><td>风向</td><td>°</td><td class="num">—</td><td>0 ~ 360</td><td><span class="hlp-badge ok">可编辑</span></td><td>来向，0° 为北</td></tr>
  </tbody>
</table></div>

<h3 id="s22" data-toc="2.2 风速与参考高度">2.2　风速与参考高度</h3>
<p>风速指参考高度处的来流风速，默认 10 m/s，建议取 1–30 m/s。中性层结下速度场与来流风速成正比，
故非 10 m/s 的计算以 10 m/s 的结果为基准按线性比例缩放。这一缩放有物理依据，但风险等级按绝对风速划分，
缩放后应按等级区间重新判读，不能直接沿用原结果的面积占比。</p>
<p>参考高度是风速所对应的离地高度，界面上可设，默认 10 m（气象观测标准高度），允许 1–500 m。
它在模型里就是幂律廓线的 z_ref：同一 V_ref 下，参考高度越高，廓线整体上移，1.5 m 处的风速越低。
本区幂指数实测 p = 0.496（北风、15 m 档，六档高度拟合，R² = 1.0000），即风速与参考高度成
V ∝ h^(-0.496)，参考高度每翻一倍，同一输入的 1.5 m 风速降 29%。
实测：10 m/s 的来流，参考高度取 5 / 10 / 20 / 30 / 50 / 100 m 时，
行人高度最大风速分别为 36.76 / 26.06 / 18.48 / 15.11 / 11.73 / 8.32 m/s，
相当于 10 m 档的 141% / 100% / 71% / 58% / 45% / 32%。
因此改这个值必须与风速的观测高度一致，否则会把结果整体放大或缩小；
输入框标题会随该值变化（"风速（N m 高度处）"），用来避免误填。</p>

<h3 id="s23" data-toc="2.3 风廓线">2.3　风廓线</h3>
<p>当前使用幂律廓线（式 1），幂指数由建筑密度自动计算，本区约 0.47–0.50。</p>
<p>自定义廓线功能尚未接入。其规划格式为无表头两列 CSV：第一列为离地高度（m），第二列为风速（m/s），
两列均需单调递增，覆盖 0 m 至最高建筑高度，只做线性插值、不外推。示例：</p>
<div class="hlp-f">0,0
1.5,1.8
3,2.4
10,3.6
18,4.8
30,6.2
50,8.1
100,11.0</div>
<p>接入后插件会把 0 m 处风速强制为 0，其余高度线性插值；曲线表示绝对风速，界面输入的风速不再生效。</p>
<p class="hlp-remark">注：使用时需确认观测高度是离地高度还是离屋面高度；观测最低层以下需自行补值；
非单调剖面（如低空急流）会被重新排序，暂不支持。</p>

<h3 id="s24" data-toc="2.4 分辨率">2.4　水平与垂直分辨率</h3>
<p>水平分辨率决定网格间距，见表 9。分辨率改变会改变网格与全部缓存签名，已有结果不能复用。</p>
<p class="hlp-cap">表 9　水平分辨率与计算量（单次计算参考值）</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>分辨率</th><th>地面格点数</th><th>耗时</th><th>备注</th></tr></thead>
  <tbody>
    <tr><td>5 m</td><td>约 520 万</td><td>数小时</td><td>不建议在线使用</td></tr>
    <tr><td>6 m</td><td>约 360 万</td><td>约 60 min，峰值内存约 34 GB</td><td>需单独安排</td></tr>
    <tr><td>10 m</td><td>约 130 万</td><td>23~48 min</td><td>高精度档</td></tr>
    <tr><td>15 m</td><td>57.7 万</td><td>11~13 min</td><td>默认</td></tr>
    <tr><td>20 m</td><td>约 32 万</td><td>约 8 min</td><td>快速档</td></tr>
  </tbody>
</table></div>
<p>垂直分辨率 dz 默认 3 m。层数约为最高高度除以 dz，dz 越小则层数越多、计算量越大；
输出高度 1.5 m 在 dz = 3 m 时正好落在第一层。</p>

<h3 id="s25" data-toc="2.5 封顶高度">2.5　封顶高度</h3>
<p>封顶高度是参与计算的建筑高度上限，不是层数；层数由封顶高度与 dz 共同决定。默认 270 m，
即本区最高建筑，不做截断。调低封顶可以减少层数与耗时，但会漏报高层建筑的影响：
在封顶 90 m 与 270 m 的对照实验中，最大风速差 23.37 m/s，4.16% 的格点差值超过 1 m/s，
"极高风险"格点由 93 个降至 5 个。因此降低封顶只适合快速预览，不宜用于正式评估。</p>

<h3 id="s26" data-toc="2.6 风向">2.6　风向</h3>
<p>风向以度为单位，取 0–360，语义为来向，即风从哪个方向吹来。0° 为北，顺时针增加：
45° 为东北风，90° 为东风，180° 为南风，270° 为西风。输出字段 HWD 表示风吹向的方位，与输入相反，
界面与报告中需注意区分。</p>
<p>系统已预计算 0、45、90、135、180、225、270、315 八个风向，15 m 与 10 m 网格各一套；
其余风向实时计算。</p>

<h3 id="s27" data-toc="2.7 输出高度">2.7　输出高度</h3>
<p>输出高度固定为 1.5 m，对应行人高度，界面不提供输入。</p>

<h2 id="sec-verify" data-toc="3 结果的可信度">3　结果的可信度与适用边界</h2>
<p>结果可复现：同一输入两次运行，14 个结果产物逐字节相同。与旧系统逐格对比，576,625 个格点的
平均差为 0.0116 m/s，99% 的格点差小于 0.065 m/s，差值超过 1 m/s 的仅 11 个格点，占 0.002%。
求解器的相对变化收敛到 1e-4 以下，约 900 轮完成。封顶高度的敏感性见 2.5 节。</p>
<p class="hlp-cap">表 10　验证项目与结果</p>
<div class="hlp-tw"><table class="hlp-t">
  <thead><tr><th>项目</th><th>结果</th></tr></thead>
  <tbody>
    <tr><td>结果可复现</td><td>同一输入两次运行，14 个结果产物逐字节相同</td></tr>
    <tr><td>与旧系统逐格对比</td><td>576,625 个格点，平均差 0.0116 m/s；99% 的格点差小于 0.065 m/s；差大于 1 m/s 的 11 个格点（0.002%）</td></tr>
    <tr><td>求解器收敛</td><td>相对变化小于 1e-4，约 900 轮</td></tr>
    <tr><td>封顶对照实验</td><td>见 2.5 节</td></tr>
  </tbody>
</table></div>
<p>需要强调的是，上述对比说明的是优化后的实现与原有结果一致，并不构成对模型本身精度的验证。
模型的假设与边界见 1.8 节：它给出的是稳态平均风场，不含湍流与热力效应，按平地处理。</p>

<p class="hlp-foot">本页与站点同版本维护（2026-11-11）。参数口径以插件的输入定义为准；
界面上的默认值若与本页不一致，以界面实际提交的参数为准。</p>
`;

  let el = null;          // overlay root node
  let isOpen = false;

  /* ------------------------------------------------------------ Table of contents */
  function buildToc() {
    const nav = el.querySelector('#hlp-toc-nav');
    nav.textContent = '';
    el.querySelectorAll('#hlp-doc h2, #hlp-doc h3').forEach((h) => {
      if (!h.id) return;
      const a = document.createElement('a');
      a.href = '#' + h.id;
      // TOC item = number + title: the number gets its own column so 1 / 1.1 / 2.10 left-align
      const label = (h.dataset.toc || h.textContent).replace(/\u3000/g, ' ').trim();
      const m = label.match(/^(\d+(?:\.\d+)?)\s+(.*)$/);
      const num = document.createElement('span');
      num.className = 'tnum';
      num.textContent = m ? m[1] : '';
      a.appendChild(num);
      a.appendChild(document.createTextNode(m ? m[2] : label));
      if (h.tagName === 'H3') a.classList.add('lv3');
      a.addEventListener('click', (ev) => {
        ev.preventDefault();
        h.scrollIntoView({ behavior: 'smooth', block: 'start' });
        a.classList.add('on');
      });
      nav.appendChild(a);
    });
  }

  /* Highlight the current section while scrolling (the content area scrolls, not the page) */
  function bindSpy() {
    const main = el.querySelector('#hlp-main');
    const toc = el.querySelector('.hlp-toc');
    const heads = Array.from(el.querySelectorAll('#hlp-doc h2, #hlp-doc h3'));
    const links = Array.from(el.querySelectorAll('#hlp-toc-nav a'));
    let raf = 0;

    function sync() {
      raf = 0;
      const line = main.getBoundingClientRect().top + 96;
      let cur = 0;
      heads.forEach((h, i) => { if (h.getBoundingClientRect().top <= line) cur = i; });
      // Force-select the last section at the bottom: the final heading never reaches the top, otherwise the previous section stays selected
      if (main.scrollTop + main.clientHeight >= main.scrollHeight - 4) cur = links.length - 1;
      links.forEach((a, i) => a.classList.toggle('on', i === cur));
      const a = links[cur];
      if (!a) return;
      // Keep the TOC itself in view (.hlp-toc is position:relative, offsetTop is relative to it)
      if (a.offsetTop < toc.scrollTop
          || a.offsetTop + a.offsetHeight > toc.scrollTop + toc.clientHeight) {
        toc.scrollTop = Math.max(0, a.offsetTop - toc.clientHeight / 2);
      }
    }

    main.addEventListener('scroll', () => { if (!raf) raf = requestAnimationFrame(sync); });
    sync();
  }

  /* ------------------------------------------------------------ Skeleton */
  function buildUI() {
    if (el) return;
    const root = document.createElement('div');
    root.id = 'help-screen';
    root.innerHTML = `
      <div class="hlp-top">
        <span class="hlp-sub">${SUB}</span>
        <h1>使用说明</h1>
        <button id="hlp-close" title="关闭使用说明">关闭</button>
      </div>
      <div class="hlp-body">
        <aside class="hlp-toc">
          <div class="hlp-toc-title">目录</div>
          <nav id="hlp-toc-nav"></nav>
        </aside>
        <main class="hlp-main" id="hlp-main">
          <article class="hlp-doc" id="hlp-doc"></article>
        </main>
      </div>`;
    document.body.appendChild(root);
    root.querySelector('#hlp-doc').innerHTML = DOC;
    el = root;
    el.querySelector('#hlp-close').addEventListener('click', close);
    document.addEventListener('keydown', (ev) => {
      if (isOpen && ev.key === 'Escape') { ev.preventDefault(); close(); }
    });
    buildToc();
    bindSpy();
  }

  /* ------------------------------------------------------------ Open / close */
  function open() {
    buildUI();
    isOpen = true;
    el.classList.add('open');
    const main = el.querySelector('#hlp-main');
    main.scrollTop = 0;
    el.querySelectorAll('#hlp-toc-nav a').forEach((a, i) => a.classList.toggle('on', i === 0));
  }

  function close() {
    if (!el) return;
    isOpen = false;
    el.classList.remove('open');
  }

  window.LWHelp = { open, close };
})();
