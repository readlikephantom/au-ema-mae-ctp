# 沪金 EMA 回踩与首根 MAE 退出

**[沪金 V3-A R13 策略简报](docs/au-v3a-r13-brief.md)** · 一页了解策略逻辑、历史回测和 P0/P1 稳定性验证。

### 旧版 CTP 跨多交易日接管修复

允许自动模式在满足账户、成交和柜台复核条件时接管隔夜空仓一手。适用于旧版 ctp，用于按原仓规则恢复保护。[验证报告](回测/wt_ema_pullback/paper/au/旧版CTP跨日接管验证.md)

## V3-A R13 · CTP 执行更新 R08（日志 v1.2.0）

新增空仓与持仓模型快照、启动时按交易日历补齐五分钟行情，以及缺口未补齐时的开仓限制。20 项离线测试通过，SimNow 重启联调待完成。[恢复机制与验证报告](回测/wt_ema_pullback/paper/au/ctp_mae/R08恢复验证.md)

这个仓库保存沪金 5 分钟多空策略的 CTP SimNow 仿真代码、只读行情图、评价工作簿及上期所 18 品种回测。研究快照截至 2026-12-28。仿真与实盘成交尚未验证。

## 当前策略 V3-A R13

[交易策略版本日志 · R08–R16](交易策略版本日志.md) 包含风险状态、研究证据、验收条件及下一版记录模板。

[策略更新日志](CHANGELOG.md) · 2026-12-30 修订 SimNow 执行保护，加入同账户持仓核验恢复、心跳告警、跳空与成本预算、单边盘口处理和休市收盘确认。保留人工授权。下方历史收益仅代表原信号基准，新增限制后的交易表现待验证。


R13 增加盘中信号失效规则。多头成交前触及或跌破计划结构止损，空头成交前触及或升破该价，撤销原信号。已报单时申请撤单，发生竞态成交时记录真实成交并尝试保护退出。追价研究比较 0.1R、0.25R、0.5R，三个比例均仅用于研究。CTP 当前上限为 5 tick。

- [18 品种追价研究报告](回测/ema_pullback_au5m/shfe_mae/v3a/chase/研究报告.md) · [逐品种对照](回测/ema_pullback_au5m/shfe_mae/v3a/chase/comparison.csv) · [R13 沪金逐笔成交](回测/ema_pullback_au5m/shfe_mae/v3a/chase/au_R13_trades.csv)

5 分钟信号规则如下。首笔只允许 EMA20，第 2 笔允许 EMA20、EMA60 和 EMA144–169，第 3 笔起跳过归为 EMA60 的整根信号，即使同时满足 EMA20。慢线区仍有最高归类优先级。首根 MAE 达 0.5R 时收盘退出。EMA20 离场激活后，单次反向收破即退出。

- [TradingView V3-A 脚本](ema_pullback_strategy.pine) · [CTP 仿真与行情图](回测/wt_ema_pullback/paper/au/ctp_mae/README.md)
- [V3-A 策略评价](回测/ema_pullback_au5m/shfe_mae/reentry/新版策略评价.md) · [V3-A 与 V2 对比](回测/ema_pullback_au5m/shfe_mae/reentry/回测对比.md)
- [评价体系工作簿](机器学习与交易策略评价体系.xlsx) · [沪金 V3-A 逐笔交易](回测/ema_pullback_au5m/shfe_mae/v3a/au_trades.csv) · [分品种指标](回测/ema_pullback_au5m/shfe_mae/v3a/comparison.csv)

## 历史回测

R13 沪金信号回放共 1,750 笔，净收益 384,790 元，年化 10.02%，最大回撤 7.68%。沿用归档手续费和单边 1 tick 滑点，仿真新增开仓限制未纳入该基准。下表及策略评价保留此前 V2 与原始 V3-A 的历史对照。

| 范围 | 版本 | 净利润（元） | 年化 | 最大回撤率 | 夏普 | 卡玛 | PF |
|---|---|---:|---:|---:|---:|---:|---:|
| 沪金 | V2 | 345,360 | 9.18% | 10.41% | 1.04 | 0.88 | 1.45 |
| 沪金 | V3-A | 384,880 | 10.02% | 7.68% | 1.17 | 1.31 | 1.54 |
| 18 品种组合 | V2 | −953,697 | −1.86% | 11.03% | −1.54 | −0.17 | 0.82 |
| 18 品种组合 | V3-A | −779,711 | −1.50% | 9.85% | −1.29 | −0.15 | 0.84 |

沪金样本为 2021-01-05 至 2026-12-28，每品种本金 50 万元、固定 1 手、单边滑点 1 tick。V3-A 沪金在历史样本上达到风险收益门槛，组合成本后期望仍为负。样本外和仿真验证待完成。

TradingView 使用 Pine Script v6，建议加载标准 5 分钟 K 线。R13 撤单判断依赖盘中计算。历史盘中复核需开启 **On history bar tick**，可用性取决于套餐。本地回放使用 OHLC 路径推断，TradingView 在线编译和 SimNow 委托仍待验证。复核基准时保留两项入场开关开启、1 小时过滤和强制收复 EMA144 关闭、首根 MAE 为 0.5R。图表交易属性按品种设置本金、手数、手续费和滑点。仓库表格来自本地 Python 回放，平台数据和成交假设会影响结果。

### V3-A R13 多周期回测

使用同一份本地行情比较 5 分钟、15 分钟、1 小时、4 小时和日线。沪金 5 分钟年化 10.02%，1 小时年化 7.79%。18 品种组合的 1 小时年化 0.59%，在五个被测周期中最高。最大回撤统一按日末权益计算。

[研究报告](回测/ema_pullback_au5m/shfe_mae/v3a/timeframes/多周期回测报告.md) · [逐品种结果](回测/ema_pullback_au5m/shfe_mae/v3a/timeframes/comparison.csv) · [分年度结果](回测/ema_pullback_au5m/shfe_mae/v3a/timeframes/annual.csv)

### V3-A R13 的 3 日线、周线和 8 日线回测

沪金 3 日线成交 6 笔，净亏 19,620 元，周线与 8 日线均无成交。18 品种组合分别成交 78、30 和 3 笔，三个新增周期均净亏损。[研究报告](回测/ema_pullback_au5m/shfe_mae/v3a/timeframes/multi_day/多日周期回测报告.md) · [各品种指标](回测/ema_pullback_au5m/shfe_mae/v3a/timeframes/multi_day/comparison.csv) · [年度结果](回测/ema_pullback_au5m/shfe_mae/v3a/timeframes/multi_day/annual.csv)

### 沪金 V3-A R13 P0 验证

完成沪金 5 分钟的市场状态分组、Walk-Forward 和 48 组 EMA 参数敏感性测试。高波动组贡献 77.8% 的全期净利润。四个测试窗中滚动选参比固定配置多赚 5,340 元，最大回撤率由 7.14% 升至 7.89%。[研究报告](回测/ema_pullback_au5m/shfe_mae/v3a/p0_au/沪金P0验证报告.md) · [EMA 热力图](回测/ema_pullback_au5m/shfe_mae/v3a/p0_au/ema_heatmap.png)

### 沪金 V3-A R13 P1 验证

20 日区块重抽样的全样本日末回撤 P95 为 10.68%，早期子样本为 13.00%。只将沪金留作跨品种测试，归档训练选出的 0.1R 追价限制比固定 R13 少赚 13,230 元。扩展候选池在 12 块 CSCV 下估得 PBO 为 55.09%。[研究报告](回测/ema_pullback_au5m/shfe_mae/v3a/p1_au/沪金P1验证报告.md) · [分布图](回测/ema_pullback_au5m/shfe_mae/v3a/p1_au/p1_diagnostics.png)

## 环境与边界

保留原金仕达项目相对目录。源码快照不含账号、密码、柜台日志、第三方 SDK、原始行情、内网数据服务和虚拟环境。单独克隆后可以审阅报告、核对归档数据和运行离线单元测试。Python 3.10+ 与 Node.js 18+ 下运行以下命令。

```bash
python3 -m unittest discover -s 回测/wt_ema_pullback/paper/au/ctp_mae -p 'test_*.py'
node 回测/wt_ema_pullback/paper/au/ctp_mae/test_chart.js
```

仿真依赖原项目的 WonderTrader、Docker、OpenCTP、交易日历、行情数据库和本地私密配置。需要补齐行情时还需原项目的数据管线与 KS_MINIO_ENDPOINT 环境变量。日历只验证到 2026 年末。启动前核对仓位与挂单，程序退出后本地止损失效。禁止将账户配置提交到仓库。

[V3-A 复算入口](回测/ema_pullback_au5m/shfe_mae/evaluate_v3a.py) 使用本地连续行情、费用表和 V2 存档。v3a 目录保存最新逐笔交易与评价数据，reentry 的原始 CSV 与逐笔文件保留 V2，两个报告入口指向最新评价与比较。

## 策略发布

每次策略更新都同步研究报告到 GitHub，并更新 README 和策略版本日志。详见[维护约定](AGENTS.md)。
