# 沪金 EMA 回踩与首根 MAE 退出

这个仓库保存沪金 5 分钟多空策略的 CTP SimNow 仿真代码、只读行情图、评价工作簿及上期所 18 品种回测。研究快照截至 2026-12-28。仿真与实盘成交尚未验证。

## 当前 CTP 仿真版本 V3-A

同一轮均线排列内，首次只接受 EMA20，第 2 次允许 EMA20、EMA60 和慢线区，第 3 次起跳过归为 EMA60 的整根信号。首根 MAE 达 0.5R 时收盘退出。EMA20 离场激活后，单次反向收破即退出。

沪金 2021-01-05 至 2026-12-28 的 [V3-A 历史基准](回测/wt_ema_pullback/paper/au/ctp_mae/au_v3a_trades.csv) 共 1,751 笔。固定 1 手、本金 50 万元、单边滑点 1 tick，净利润 384,880 元，年化 10.02%，最大回撤率 7.68%，盈利因子 1.54。历史基准使用回测费用和 OHLC 成交模型。下方 TradingView 脚本、评价报告和 18 品种比较对应 V2。

## 从这里开始

- [CTP 仿真与行情图使用说明](回测/wt_ema_pullback/paper/au/ctp_mae/README.md) · [策略信号](回测/wt_ema_pullback/paper/au/ctp_mae/mae.py) · [委托与回报](回测/wt_ema_pullback/paper/au/ctp_mae/strategy_ctp.py) · [风控参数](回测/wt_ema_pullback/paper/au/ctp_mae/risk_limits.json)
- [TradingView 策略](ema_pullback_strategy.pine) · [新版规则与四种对照](回测/ema_pullback_au5m/shfe_mae/reentry/回测对比.md)
- [机器学习与交易策略评价体系](机器学习与交易策略评价体系.xlsx) · [新版策略评价](回测/ema_pullback_au5m/shfe_mae/reentry/新版策略评价.md)
- [沪金逐笔交易](回测/ema_pullback_au5m/shfe_mae/reentry/au_trades.csv) · [品种比较](回测/ema_pullback_au5m/shfe_mae/reentry/comparison.csv) · [年度结果](回测/ema_pullback_au5m/shfe_mae/reentry/annual.csv) · [入场分组](回测/ema_pullback_au5m/shfe_mae/reentry/groups.csv)

## V2 历史评价

| 范围 | 净利润（元） | 年化 | 最大回撤率 | 夏普 | 卡玛 | 盈利因子 |
|---|---:|---:|---:|---:|---:|---:|
| 沪金 | 345,360 | 9.18% | 10.41% | 1.044 | 0.88 | 1.45 |
| 18 品种组合 | −953,697 | −1.86% | 11.03% | −1.536 | −0.17 | 0.82 |

每品种本金 50 万元、固定 1 手，单边滑点 1 tick。沪金卡玛未达到准入要求，且盈利集中在最后两年。组合成本后期望为负。仿真风控的估算费率与历史费用不同，当前结果不能视作仿真收益。

## 环境与边界

保留原金仕达项目相对目录。源码快照不含账号、密码、柜台日志、第三方 SDK、原始行情、内网数据服务和虚拟环境。单独克隆后可以审阅报告、核对归档数据和运行离线单元测试。Python 3.10+ 与 Node.js 18+ 下运行以下命令。

```bash
python3 -m unittest discover -s 回测/wt_ema_pullback/paper/au/ctp_mae -p 'test_*.py'
node 回测/wt_ema_pullback/paper/au/ctp_mae/test_chart.js
```

仿真依赖原项目的 WonderTrader、Docker、OpenCTP、交易日历、行情数据库和本地私密配置。需要补齐行情时还需原项目的数据管线与 KS_MINIO_ENDPOINT 环境变量。日历只验证到 2026 年末。启动前核对空仓与挂单，程序退出后本地止损失效。禁止将账户配置提交到仓库。

[回测入口](回测/ema_pullback_au5m/shfe_mae/compare_reentries.py) 需要原始连续行情快照和费用表。reentry 目录保存新版结果，results 保存旧版对照，基准规则文档仅用于历史复核。
