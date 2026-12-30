# Density Levels · DENSITY SR

**交流 QQ 群：922829084**

> **基于 K 线（蜡烛图）数据自动检测支撑位与阻力位，适用于任意品种：股票、期货、外汇、加密货币等——只要有 K 线就能用。**

---

`Detect_support_and_resistance_levels` 是一个技术分析交易员专用工具，提供 Web UI 和 Python API，用于从 OHLCV K 线中识别支撑/阻力位，并给出每个关键位的历史统计置信度（触及概率 × 守住概率）。

![界面截图 1](png/1.png)

![界面截图 2](png/2.png)

![界面截图 3](png/3.png)

![界面截图 4](png/4.png)

![界面截图 5](png/5.png)

![界面截图 6](png/6.png)

## 核心特性

- **通用市场支持**
  - A股、期货、外汇、加密货币等任意有 K 线的品种
  - 支持日线、周线、小时线、分钟线等多时间框架
- **V3 融合算法**
  - 成交量分布 + 极值结构 + ATR 归一化
  - 多时间框架（MTF）共振验证
  - 历史分位档与样本外统计校准
- **概率输出**
  - 触及概率（价格在未来 N 根 K 线内到达该位）
  - 守住概率（到达后在该位附近获得反应的概率）
  - 综合有效概率与历史分位档实测表现
- **本地优先**
  - 不依赖外部实时行情 API
  - 读取本地 parquet K 线文件，离线分析
- **Web 界面**
  - 选择本地数据文件夹
  - 单品种深度分析 + 全市场批量扫描
  - 交互式 K 线图与关键位可视化

## 支持的文件格式

将 K 线数据保存为 `.parquet` 文件，放入同一个文件夹即可。支持三种命名约定：

| 市场 | 文件名示例 | 周期 |
|------|-----------|------|
| 期货/主连 | `螺纹钢主连_D1.parquet` | `D1`, `W1`, `H1`... |
| MT5/通用 | `EURUSD_H1.parquet` | `D1`, `W1`, `H1`, `M5`... |
| A股 | `000001_daily.parquet` | `daily`, `60min`, `15min`, `5min` |

必需列：`time`（unix 秒或毫秒）、`open`、`high`、`low`、`close`、`tick_volume`。

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

依赖：Flask、Pandas、NumPy、SciPy、PyArrow。

### 2. 准备数据

将你本地 parquet 格式的 K 线文件放入一个文件夹，例如：

```
D:\MT5_K线数据\
  ├─ EURUSD_D1.parquet
  ├─ EURUSD_H1.parquet
  ├─ XAUUSD_D1.parquet
  └─ ...
```

### 3. 启动 Web 应用

```bash
python app.py
```

然后在浏览器打开：http://127.0.0.1:5000

点击【选择数据文件夹】加载 K 线数据，选择品种和周期后即可查看支撑/阻力位分析。

### 4. 一键批量扫描

设置好数据文件夹后，点击【全部扫描】可对所有品种进行分析。默认排序为**做多适宜度**（上涨趋势优先，其次有效概率、守住概率、贴近支撑、当日涨跌），适合 A 股这类只能做多的市场；表头下拉框可切换为有效概率、触及/守住概率、涨跌幅、趋势、距关键位、历史被测试次数、品种代码，并可切换升/降序。点击表格任意一行，右侧会即时以单品种详情模板显示该品种（列表位置与筛选保持不变）。

### 5. 页面布局

首页顶部是**概览卡片**：服务状态/运行时间（含重启、关闭按钮）、数据源与品种数、最近一次自动汇总结果、模块入口。下方为双栏工作区，左侧全品种矩阵、右侧单品种详情；详情区用 Tab 分为「概览 / 走势图 / 支撑阻力 / Martin 策略 / 口径说明」，点开查看详细内容。

### 6. 交易日自动更新与通知（macOS）

```bash
# 双击项目根目录的安装脚本，或命令行：
python scripts/setup_autostart.py install
```

安装后：
- 服务器开机自启（端口 5000）；
- 每周一至周五 16:00（本地时间）自动执行「下载最新数据 → 全品种汇总 → 写入历史 → 发送通知」。

通知渠道支持**飞书 / 钉钉 / 企业微信 / Server酱(微信) / SMTP 邮箱**。先复制 `notify_config.example.json` 为 `notify_config.json`，填入对应 webhook 或邮箱授权码，再设 `channel`。推荐飞书或钉钉群机器人：只需一个 webhook URL，无需公网服务器。可用 `python scripts/notify.py` 发送测试消息。

卸载：`python scripts/setup_autostart.py uninstall`（或双击「卸载开机启动.command」），数据与历史记录保留。

### 6.1 三层保障：launchd + 服务内置调度器 + 手动

定时任务与开机自启有三层保障，任何一层可用即可保证业务不中断：

| 层 | 机制 | 触发 | 状态查看 |
|---|---|---|---|
| ① launchd | `com.densitysr.server` / `com.densitysr.daily` | 登录时自启；工作日 16:00 | `python scripts/setup_autostart.py status` |
| ② 服务内置调度器 | `app.py` 内线程（`SR_DAILY_SCHED=1`） | 服务运行中，工作日 16:05 起自动触发 | `GET /api/daily_job/scheduler` |
| ③ 手动 | 网页总览「立即执行一次」/ 脚本 | 随时 | `python scripts/daily_job.py` |

- **② 幂等去重**：靠 `data/daily_job_status.json` 里的日期判定，① 与 ② 同日只会执行一次。
- **② 支持补跑**：若服务在 16:00 未运行、稍后才启动，当天任务会自动补上（启动后 90 秒内不触发，避免刚起来就干重活）。
- **服务保活**：`scripts/keepalive.py` 用 `setsid` + 双层 fork 让服务脱离终端会话长期存活；`启动.command` / `停止服务.command` / 网页「重启服务」按钮均已接入。
- **launchd 加载失败时**（受限/无人值守会话下 `launchctl bootstrap` 会返回 errno 5），在正常桌面登录后双击 **`修复开机启动.command`** 即可重新接管并验证。

## 主要 API

| 接口 | 方法 | 说明 |
|------|------|------|
| `/` | GET | Web 主界面 |
| `/api/data_dir` | POST | 设置本地数据文件夹路径 |
| `/api/instruments` | GET | 列出所有品种及可用周期 |
| `/api/analyze` | GET | 单品种分析 |
| `/api/analyze_all` | GET | 一键分析全部品种（支持 `sort`、`desc`） |
| `/api/sort_fields` | GET | 排序字段与依据 |
| `/api/strategy/martin` | GET | Martin 三买法策略信号 |
| `/api/history` | GET | 分析历史索引（最近 40 条） |
| `/api/history/latest` | GET | 最近一次完整结果 |
| `/api/update_data` | POST | 下载最新增量数据（异步） |
| `/api/daily_job/status` | GET | 最近一次自动汇总状态 |
| `/api/daily_job/scheduler` | GET | 服务内置调度器状态（是否启用、上次执行） |
| `/api/daily_job/run` | POST | 手动触发一次更新+汇总+通知 |
| `/api/server/status` | GET | 服务器状态、运行时间、开机自启状态 |
| `/api/server/restart` | POST | 重启服务 |
| `/api/server/stop` | POST | 关闭服务 |

示例：

```bash
# 设置数据目录
curl -X POST http://127.0.0.1:5000/api/data_dir \
  -H "Content-Type: application/json" \
  -d '{"path": "D:\\\\MT5_K线数据"}'

# 单品种分析
curl "http://127.0.0.1:5000/api/analyze?symbol=EURUSD&tf=D1&n_zones=3"
```

## 回测与验证

项目内置了完整的回测评测框架：

```bash
# 快速冒烟测试（20 只股票）
python scripts/run_eval.py --quick

# 完整评测（200 只股票）
python scripts/run_eval.py
```

输出包含：
- `levels.parquet`：逐关键位明细
- `geo.parquet`：逐决策点几何精度
- `report.txt`：汇总报告

关键算法改进均有实测数据支撑，详情见源码内 `OPTIMIZATION_PLAN.md` 及各模块 docstring。

## 指标工作台（`/workbench`）

从主页右上角「◆ 指标工作台」进入，或直接访问 `http://127.0.0.1:5000/workbench`。

- **在线同花顺公式编辑器**：支持 `:=` 隐藏赋值、`:` 输出线、中文变量名、EMA/SMA/MA/HHV/LLV/REF/CROSS/SUM/IF/COUNT/DRAWICON/DRAWTEXT/STICKLINE、COLOR 颜色修饰；实时语法校验并报出行号列号，校对通过即可试跑。
- **内置指标**（`data/indicators/*.tdx` + `_meta.json`）：
  - `martin`：Martin 窄止损高 R 策略（主图均线与买卖点标注，可视化参数与公式双向同步）
  - `doujiejie`：兜师姐 MACD(5,34,5)+KDJ(9,3,3) 副图（共振买卖、顶底背离、水上强势/水下弱势、参考线 0/20/50/80）
- **新增指标**：点「+ 新建指标」输入同花顺公式并保存；也可把 `.tdx` 放进 `data/indicators/` 自动发现。指标分 `overlay`（主图标注）与 `subchart`（副图）两类。
- **默认指标**：打开工作台默认显示「兜师姐 MACD+KDJ 副图」；平时输入单个标的代码或中文名、或切换指标标签，即通过 `/api/workbench/preview` 直接显示当前指标的主/副图，无需点试跑，并记住上次查看的标的。
- **试跑按钮**：仅用于「修改/新增指标、批量执行指标」（手动多标的、收藏夹全部、申万行业板块）。行业树与股票映射见 `data/industries.json`，由 `python scripts/build_industries.py` 从新浪财经申万板块重建（31 个一级、131 个二级、约 5584 只股票）。
- **图表性能**：一次加载 3 年（730 根）日线，默认显示近 1 年；主图+副图高度 940 px；缩放仅做 `Plotly.relayout`，主图与副图共享 x 轴自动同步。
- **实时数据与周期**（`src/live_kline.py`）：同花顺官方 API 对外仅提供日线历史与快照（分钟高频未开放、10 日增量 dump 有 T+1 延迟，导致本地 A 股停在 12-21、ETF 停在 12-22）。现以新浪财经公开行情补齐：日线 = 本地前复权历史 + 新浪当日最新 bar；周线由实时日线重采样；分钟线取新浪 1/5/15/30/60 分钟 K 线（含当日盘中最新），缓存交易时段 8 秒、非交易时段 120 秒。图表在交易时段每 15 秒自动刷新并重算当前指标，也可点「⟳ 实时刷新」；周期默认日线，支持 60/30/15/5/1 分钟与周线，主副图同步切换。

相关文件：`src/tdx_formula.py`（公式解析与求值）、`src/workbench.py`（指标注册表/收藏/行业/试跑）、`templates/workbench.html`、`design_gallery/index.html`（20 种界面风格对比方案）。

### 全局交互约定（新增页面必须遵守）

- **标的输入自动补全**：凡是输入标的代码的地方，都必须调用 `static/kline_tools.js` 的 `KlineTools.attachSuggest(input, {multi?, theme?, onPick?})`，支持「代码前缀 + 中文名」匹配与下拉候选选择（当前已覆盖主页 `#symbolInput`、工作台 `#manualInput` / `#addFavInput`，数据源 `/api/instruments`）。
- **K 线图统一交互**：凡是渲染 K 线图的地方，都必须调用同一组件的 `KlineTools.hoverLayout(theme)`、`KlineTools.applySpikes(layout, theme, axes)` 与 `KlineTools.bindHoverPanel(containerId, getter, {theme, extra})`，提供贯穿主副图的十字光标与跟随鼠标的左侧浮动数据面板（日期/开/高/低/收/涨跌/成交量/成交额/换手率，副图指标可附加 K/D/J）。**关键坑**：① K 线 trace 绝不能设 `hoverinfo:'skip'`，否则 Plotly 不触发 `plotly_hover`，spikes 与浮动面板都不会出现；② candlestick 的深灰原生 hoverlabel 无视 `hoverlabel.bgcolor`，需用 `.js-plotly-plot .hoverlayer .hovertext{opacity:0!important}` 隐藏（不能用 `visibility:hidden`，会破坏 hover 事件）；③ Plotly 移动鼠标时会交替发 hover/unhover，面板仅在真正 `mouseleave` 时隐藏，并加 `mousemove` 兜底推算 bar 索引。
- **数据加载与缩放**：后端一次提供 3 年（730 根）日线，前端初始视窗只显示近 1 年；x 为 ISO 日期字符串时 Plotly 自动识别为 `date` 轴，`xaxis.range` 必须使用**日期字符串**而非索引，否则图表会空白。
- **同花顺公式信号渲染**：必须按信号 `type` 分别渲染 `drawicon`（副图黄色笑脸 ☺ / 主图买卖三角）、`drawtext`（按公式 COLOR 上色）、`stickline`（以 `p1` 为 base、`p2-p1` 为高度），不能靠中文标签正则绕过，否则「底背离」等信号会漏画。

## 技术栈

- **后端**：Python + Flask
- **核心算法**：Pandas / NumPy / SciPy
- **前端**：原生 HTML + Plotly
- **数据格式**：Parquet

## 开源许可

本项目采用 [GNU General Public License v3.0](LICENSE)。

## 免责声明

本工具输出的支撑/阻力位及概率统计仅用于技术研究和辅助决策，不构成任何投资建议。市场有风险，交易需谨慎。
