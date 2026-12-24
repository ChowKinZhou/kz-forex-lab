# V4.2_HIGH_WIN_DAYS 24小时无人值守监控与自我进化操作手册

> **策略版本**：`V4.2_HIGH_WIN_DAYS`（纯样本外 3M / 1M / 2W / 1W 四窗口全满贯冠军）  
> **运行模式**：默认 `live_enabled: false` / `account_mode: "monitor_only"`（仅监控、计算信号状态与自我审计，**绝不触发 eToro 下单**，待用户明确批准后再开启 Demo 下单）  
> **隔离目录**：`/workspace/forex-bot-gh/v42_supervisor/`（严格与原 KZ Bot `/workspace/forex-bot/` 及 RYN Bot `/workspace/trading-bot/` 完全隔离）  
> **所有时间基准**：马来西亚时间（MYT, UTC+8）

---

## 一、24 小时双保险监控架构

1. **本地 0 用量常驻守护进程（`daemon_v42.py`）**
   - 每 **10 分钟**（对齐 `:00 / :10 / :20 / :30 / :40 / :50` MYT）调用 `market_supervisor.py` 刷新 10 个核心品种的 `D1 / H4 / H1 / M15` 实时行情解剖、V4.2 风控乘数、M10 移动止盈开关及大新闻避险状态。
   - 写入本地心跳 `state/heartbeat.json`、PID 文件 `state/daemon_v42.pid`、以及状态快照 `state/latest_market_state.json` 与 `state/MARKET_STATUS.md`。
   - 自动触发每日（06:05 MYT）、每周（周日 08:30 MYT）、双周（偶周周日 08:35 MYT）及月度（每月 1 日 08:40 MYT）自审引擎。

2. **GitHub 24 小时独立监督仓库（`ChowKinZhou/kz-forex-lab`）**
   - `.github/workflows/v42-24h-market-monitor.yml`：周一至周五每 30 分钟自动拉取行情运行 `market_supervisor.py` 并回写 `latest_market_state.json` 与 `MARKET_STATUS.md`，实现云端独立监督与本地断线兜底。
   - `.github/workflows/v42-weekly-self-audit.yml`：每周日 08:30 MYT 自动运行 `self_audit_engine.py --mode weekly` 并归档周审报告。

---

## 二、V4.2_HIGH_WIN_DAYS 冻结核心规则

- **10 个监控品种**：`EURUSD (1)`, `GBPUSD (2)`, `NZDUSD (3)`, `USDCAD (4)`, `USDCHF (6)`, `GOLD (18)`, `SPX500 (27)`, `NSDQ100 (28)`, `FRA40 (31)`, `GER40 (32)`。
- **14 个启用子策略**（已剔除死重 `H1_TREND_RSI2` 与 `ORB`）：
  - `BREAKOUT` (3)：`BB_SQZ`, `EXT11_FIB_PIVOT_BRK`, `EXT4_PWHL_BRK`
  - `MEAN_REV` (6)：`CONNORS_RSI`, `EXT12_PD_RANGE_FADE`, `M15_WIDE_MR_BB` (午夜专精), `PDH_FADE`, `PINBAR`, `RSI2`
  - `TREND_PB` (5)：`EXT14_VOL_EXP_PB`, `EXT2_RBREAKER`, `EXT_EMA_PB_ADX`, `HOLY_GRAIL`, `ORDER_BLOCK`
- **V4.2 实时行情拦截与缩放**：
  - **SurgMacro-Block**：当 `H4 ADX >= 28.0` 且 `H1 ATRp >= 65.0` 时，硬拦截逆日线（`d1_align == -1`）的 `BREAKOUT` 信号。
  - **SurgMacro-Scale**：`MEAN_REV` 在 H4/H1 错配时缩至 `0.45x`、在强单边高波顺日线时缩至 `0.50x`；`TREND_PB` 无多周期共振时缩至 `0.65x`。
  - **MidTrim**：00:00–08:00 MYT 午夜档逆 H4 方向直接拦截，其余缩至 `0.60x`。
  - **组合健康与回撤降速**：最近 20 笔均值 `< -0.10R` 自动缩仓至 `0.65x`；账户回撤 `12%` / `25%` 两档降速（`0.70x` / `0.45x`）；同组（IDX/USD/GOLD）最多同时持仓 3 单。
  - **仓位与风险**：动态净值 `2.8%` 风险、`20x` 杠杆、单笔最低保证金 `$50`、最高单笔保证金占比 `15%`（上限 `$600`）。
- **M10 分行情移动止盈（V4.2 核心升级）**：
  - **仅在震荡/锯齿/午夜档**（`treg == 0` 或 `H1 Chop >= 60.0` 或 `00:00–07:59 MYT`）每 10 分钟巡检：浮盈达到 `+0.75R` 推保本（`+0.05R`），达到 `+0.85R` 启动 `0.60R` 移动止盈。
  - **趋势行情（`treg >= 1` 且 `H1 Chop < 60`）完全放手**，让原定 SL/TP 跑完，避免卖飞趋势大单。
- **休市与大新闻避险**：
  - `GOLD` / `NSDQ100` 每日 `06:00–07:00 MYT` 券商休市禁入；周五 `23:00 MYT` 后不开新仓；周六 `03:00 MYT` 前强平。
  - USD / EUR / GBP 重大宏观数据（CPI / NFP / FOMC / ECB / BOE）发布前后 **±30 分钟** 禁开新仓（由 `news_calendar.json` 驱动，缺失时优雅降级不崩溃）。

---

## 三、全自动自我审核、改进与换策略铁律

| 周期 | 触发时间 (MYT) | 自动执行内容 | 输出与动作 |
|---|---|---|---|
| **盘中实时** | 每 10 分钟 | 市场结构解剖、风险乘数计算、大新闻与休市拦截、`PortH20` 与 `DD12/25` 检查 | 更新 `latest_market_state.json` 与 `MARKET_STATUS.md`，静默不刷屏 |
| **每日收盘** | 每日 06:05 | 核对当日已平仓单、点差/滑点偏差、M10 提前止盈「锁对 vs 卖飞」净 R 账本 | 写入 `reports/daily/latest.md` |
| **每周周审** | 周日 08:30 | 复盘本周亏损日根因；检查各子策略近 2 周滚动样本：若 **样本 ≥ 20 笔且均值 < 0R**，自动标记移入观察池停用 | 写入 `reports/weekly/latest.md`；**仅当 `strategy_changed == true` 时触发周日通知** |
| **双周体检** | 偶周周日 08:35 | 滚动纳入最新 2 周行情做样本外体检，检测市场是否出现结构性 regime 切换 | 写入 `reports/biweekly/latest.md` |
| **月度大审** | 每月 1 日 08:40 | 刷新宏观新闻日历；评估资金换挡条件（净值 `$1,000+` 连续站稳 4 周评估切换 `V4_SUPERVISOR_CORE`）；审核新候选策略 | 写入 `reports/monthly/latest.md` |

### 实跑 1 年历史 + 四窗口 OOS 上线铁门槛（5-Window Iron Gate） & 一键回滚
- **严禁凭感觉或未回测直接改参/换策略**：任何参数修改、退场微调、子策略增删或新候选策略，必须通过 `self_audit_engine.py --verify-1y` 在本地真实 M5 历史库（`enriched_unified.pkl`）上**实际跑完零未来函数逐 K 线回测**，并在以下 **5 个强制窗口全部击败当前基准 `V4.2_HIGH_WIN_DAYS`** 才允许上线：
  1. **全年 12 个月（`FULL_12M`：`2025-12-15..2026-12-23`，`$200` 起步）**：期末净值必须高于基准，且最大回撤 `<= 基准回撤 + 1.0%`，且全年盈利月数 `>= 12/13` 个月。
  2. **近 3 个月纯样本外（`OOS_3M`，新 `$200` 起步 + 因果预热）**：净盈亏高于基准，且样本笔数 `>= 20` 笔。
  3. **近 1 个月纯样本外（`OOS_1M`，新 `$200` 起步）**：净盈亏高于基准，且样本笔数 `>= 20` 笔。
  4. **近 2 周纯样本外（`OOS_2W`，新 `$200` 起步）**：净盈亏高于基准，且样本笔数 `>= 20` 笔。
  5. **近 1 周纯样本外（`OOS_1W`，新 `$200` 起步）**：净盈亏高于基准。
- **一票否决与自动拒批**：上述 5 个窗口只要有任意 1 个不达标，引擎自动判定 `approved: false`、记录具体失败窗口，**绝不修改 `config_v42.json`**。
- **GitHub Actions 云端硬锁**：云端 runner 无本地完整 1 年 M5 `.pkl` 数据库，引擎自动输出 `promotion_blocked: true`（`reason: "local_1y_backtest_required"`），彻底杜绝云端在未跑 1 年回测的情况下自动上线任何改动。
- **一键回滚**：每次配置变更前，`self_audit_engine.py` 自动按 SHA-256 归档快照至 `config_history/`，随时支持一键回滚到上一稳定版本。
