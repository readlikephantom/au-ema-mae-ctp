# 沪金 EMA 回踩与首根 MAE 退出

这个仓库保存沪金 5 分钟多空策略的 CTP SimNow 仿真代码、只读行情图、评价工作簿及上期所 18 品种回测。研究快照截至 2026-12-28。仿真与实盘成交尚未验证。

## 当前策略 V3-A

[策略更新日志](CHANGELOG.md) · 2026-12-30 修订 SimNow 执行保护，加入同账户持仓核验恢复、心跳告警、跳空与成本预算、单边盘口处理和休市收盘确认。保留人工授权。下方历史收益仅代表原信号基准，新增限制后的交易表现待验证。


TradingView 与 CTP SimNow 使用相同的 5 分钟入场和离场规则。首笔只允许 EMA20，第 2 笔允许 EMA20、EMA60 和 EMA144–169，第 3 笔起跳过归为 EMA60 的整根信号，即使同时满足 EMA20。慢线区仍有最高归类优先级。首根 MAE 达 0.5R 时收盘退出。EMA20 离场激活后，单次反向收破即退出。

- [TradingView V3-A 脚本](ema_pullback_strategy.pine) · [CTP 仿真与行情图](回测/wt_ema_pullback/paper/au/ctp_mae/README.md)
- [V3-A 策略评价](回测/ema_pullback_au5m/shfe_mae/reentry/新版策略评价.md) · [V3-A 与 V2 对比](回测/ema_pullback_au5m/shfe_mae/reentry/回测对比.md)
- [评价体系工作簿](机器学习与交易策略评价体系.xlsx) · [沪金 V3-A 逐笔交易](回测/ema_pullback_au5m/shfe_mae/v3a/au_trades.csv) · [分品种指标](回测/ema_pullback_au5m/shfe_mae/v3a/comparison.csv)

## 历史回测

| 范围 | 版本 | 净利润（元） | 年化 | 最大回撤率 | 夏普 | 卡玛 | PF |
|---|---|---:|---:|---:|---:|---:|---:|
| 沪金 | V2 | 345,360 | 9.18% | 10.41% | 1.04 | 0.88 | 1.45 |
| 沪金 | V3-A | 384,880 | 10.02% | 7.68% | 1.17 | 1.31 | 1.54 |
| 18 品种组合 | V2 | −953,697 | −1.86% | 11.03% | −1.54 | −0.17 | 0.82 |
| 18 品种组合 | V3-A | −779,711 | −1.50% | 9.85% | −1.29 | −0.15 | 0.84 |

沪金样本为 2021-01-05 至 2026-12-28，每品种本金 50 万元、固定 1 手、单边滑点 1 tick。V3-A 沪金在历史样本上达到风险收益门槛，组合成本后期望仍为负。样本外和仿真验证待完成。

TradingView 使用 Pine Script v6，建议加载标准 5 分钟 K 线。复核基准时保留两项入场开关开启、1 小时过滤和强制收复 EMA144 关闭、首根 MAE 为 0.5R。图表交易属性按品种设置本金、手数、手续费和滑点。仓库表格来自本地 Python 回放，平台数据和成交假设会影响结果。

## 环境与边界

保留原金仕达项目相对目录。源码快照不含账号、密码、柜台日志、第三方 SDK、原始行情、内网数据服务和虚拟环境。单独克隆后可以审阅报告、核对归档数据和运行离线单元测试。Python 3.10+ 与 Node.js 18+ 下运行以下命令。

```bash
python3 -m unittest discover -s 回测/wt_ema_pullback/paper/au/ctp_mae -p 'test_*.py'
node 回测/wt_ema_pullback/paper/au/ctp_mae/test_chart.js
```

仿真依赖原项目的 WonderTrader、Docker、OpenCTP、交易日历、行情数据库和本地私密配置。需要补齐行情时还需原项目的数据管线与 KS_MINIO_ENDPOINT 环境变量。日历只验证到 2026 年末。启动前核对仓位与挂单，程序退出后本地止损失效。禁止将账户配置提交到仓库。

[V3-A 复算入口](回测/ema_pullback_au5m/shfe_mae/evaluate_v3a.py) 使用本地连续行情、费用表和 V2 存档。v3a 目录保存最新逐笔交易与评价数据，reentry 的原始 CSV 与逐笔文件保留 V2，两个报告入口指向最新评价与比较。
