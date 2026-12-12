# KZ-GH 24/7 低用量监控套件（零 Grok Bot 用量）

独立于原 KZ Bot。全部代码纯 Python（numpy + pandas），100% 因果（无未来函数），与 /workspace/forex-bot-gh/EXPERIMENT_REPORT.md 的回测引擎同一份代码。

## 组成
| 文件 | 作用 |
|---|---|
| scanner.py | 单次扫描：拉最新 M5 K 线 → 只在刚收盘的 K 线上跑已部署的策略格 → 纸面账本 + 出场 → 高信心信号才告警（Telegram / Webhook / GitHub Issue） |
| daemon.py | 24/7 常驻进程：每根 M5 收盘后 +75 秒跑一次 scanner（比 GitHub cron 快且准时），可每 N 分钟把 state 推回仓库 |
| review.py | 每日 3M / 1M / 2W / 1W 滚动样本外复盘 + 漂移告警；周一 --reselect 重新选策略格（只用过去 42 天数据） |
| .github/workflows/market_scan.yml | GitHub cron 每 10 分钟（周一到周五）扫描兜底；脚本内置 MYT 00:00–08:00 / 周五 23:00 后 / 周末 守卫，<1 秒退出 |
| .github/workflows/daily_review.yml | 每天 08:00 MYT 复盘，周一重选，漂移时自动开 Issue |
| config/selection.json | Optuna 在 2026-09-01 至 10-31 数据上冻结的选格规则 |
| config/cells.json | 当前一周的策略格（策略 × 品种 × 周期 × 时段 × RR） |
| config/feed.json | Yahoo 期货 → eToro 现货的价差基准（GOLD -24.97、NSDQ100 -36.5，2026-12 校准） |
| data/candles/ | 起始 3 个月 M5 数据（之后每次扫描自动追加，保留 120 天） |

## 实时性说明（如实）
- GitHub Actions 免费 cron 最短 5 分钟，实际常有 5–15 分钟排队延迟，**做不到每分钟/每秒**。所以 market_scan.yml 只作兜底和存档。
- **推荐架构**：daemon.py 在本机或一台最小 VPS 上 24/7 运行（K 线收盘后 75 秒内出信号，零 AI 用量）+ GitHub 仓库存版本化的状态/报告 + Actions 每日/每周自动复盘。
- 免费 Yahoo 数据是 5 分钟 K 线、约 1–2 分钟延迟。要做到秒级，需要接券商 websocket 实时报价（在 kzlab/feeds.py 增加 fetch 函数即可）；策略本身基于 M5/M10/M15 收盘，秒级报价主要改善止盈止损监控，不会改变信号。
- 私有仓库免费额度 2,000 分钟/月：每 10 分钟扫描在交易时段约用 1,500–2,100 分钟/月，可能超额 → 用公开仓库（Actions 免费不限量）或把 cron 改成 */15，或主要靠 daemon.py。

## 上线步骤
1. 在 GitHub 新建一个空仓库（例如 kz-forex-lab），把链接发给 Bot。
2. Bot 把本目录推上去（git init → add → commit → push）。
3. （可选）在仓库 Settings → Secrets 加 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID 或 ALERT_WEBHOOK_URL；想用 Issue 告警就在 Variables 加 ALERT_VIA_ISSUE=1。
4. （可选）在本机跑 daemon：nohup python daemon.py > daemon.log 2>&1 &

## 风控（继承 KZ）
20x 杠杆、每单保证金 $50（复利模拟中按权益/4 在 $50–70 之间）、单笔最大亏损 $7（含点差与滑点）、TP ≥ 1.5R、同一 setup 冷却 30 分钟、MYT 00:00–08:00 不入场、周五 23:00 后不开新仓、周六 03:00 前强平。只做纸面/信号，**不会对任何 eToro 账户下单**。

## 本地自测
    python -m py_compile scanner.py review.py daemon.py kzlab/*.py
    python review.py                         # 用 data/candles 复现回测
    python scanner.py --no-fetch --dry-run --force
