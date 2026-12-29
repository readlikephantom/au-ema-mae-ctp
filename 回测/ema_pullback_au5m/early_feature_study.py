"""Study observable post-entry failures, with paired and complete strategy replay."""
from dataclasses import dataclass
import operator

import numpy as np
import pandas as pd

from backtest import (
    OUT, TICK, MULTIPLIER, OPEN_FEE, CLOSE_TODAY_FEE, CLOSE_FEE,
    Order, Position, prepare, replay, metrics, intrabar_path,
)

DEST = OUT / "early_feature_study"
LANDMARKS = (1, 3, 6)
FEATURES = ["unreal_r", "mfe_r", "mae_r", "ema_distance_atr",
            "ema_reclaimed", "breakout_distance_r", "reverse_streak"]
FAMILIES = {
    "unreal_r": "floating_pnl", "mfe_r": "mfe", "mae_r": "mae",
    "ema_distance_atr": "ema20", "ema_reclaimed": "ema20",
    "breakout_distance_r": "failed_breakout", "reverse_streak": "reverse_candles",
}
OPS = {"<": operator.lt, "<=": operator.le, ">=": operator.ge, "==": operator.eq}
GRIDS = {
    "unreal_r": ("<", [0, -0.1, -0.25, -0.5]),
    "mfe_r": ("<", [0.1, 0.25, 0.5]),
    "mae_r": (">=", [0.25, 0.5, 0.75]),
    "ema_distance_atr": ("<", [0, -0.25, -0.5]),
    "ema_reclaimed": ("==", [0]),
    "breakout_distance_r": ("<=", [0, -0.1, -0.25]),
    "reverse_streak": (">=", [1, 2, 3]),
}


@dataclass(frozen=True)
class Rule:
    feature: str
    op: str
    threshold: float
    age: int

    @property
    def family(self):
        return FAMILIES[self.feature]

    @property
    def name(self):
        return f"K{self.age}:{self.feature}{self.op}{self.threshold:g}"

    def triggers(self, value):
        return bool(OPS[self.op](value, self.threshold))


def feature_bars(hour_ema_length=20):
    bars = prepare(hour_ema_length).reset_index(drop=True)
    tr = []
    for _, part in bars.groupby("segment", sort=False):
        previous = part.adj_close.shift()
        true_range = pd.concat(
            [part.adj_high - part.adj_low, (part.adj_high - previous).abs(),
             (part.adj_low - previous).abs()], axis=1
        ).max(axis=1)
        tr.append(true_range.rolling(14, min_periods=14).mean())
    bars["atr14"] = pd.concat(tr)
    return bars


def after_entry_prices(side, trigger, bar, reverse_path=False):
    """Reconstruct only the portion of the entry candle after order activation."""
    path = intrabar_path(bar.open, bar.high, bar.low, bar.close, reverse_path)
    if side * (bar.open - trigger) >= -1e-8:
        return path
    for i, price in enumerate(path[1:], start=1):
        if side * (price - trigger) >= -1e-8:
            return [trigger, *path[i:]]
    raise ValueError("Entry trigger not reached in recorded entry candle")


class Tracker:
    def __init__(self, position, signal_bar, reverse_path=False):
        self.position = position
        self.side = position.order.side
        self.risk = round(self.side * (position.entry - position.order.stop), 2)
        assert self.risk > 0
        self.edge = signal_bar.high if self.side == 1 else signal_bar.low
        self.age = self.streak = 0
        self.mfe = self.mae = 0.0
        self.reclaimed = False
        self.reverse_path = reverse_path

    def update(self, bar):
        self.age += 1
        if self.age == 1:
            prices = after_entry_prices(self.side, self.position.order.trigger, bar,
                                        self.reverse_path)
            body_start = self.position.entry
        else:
            prices = [bar.open, bar.high, bar.low, bar.close]
            body_start = bar.open
        signed = self.side * np.round(np.asarray(prices) - self.position.entry, 2) / self.risk
        self.mfe = max(self.mfe, float(signed.max()))
        self.mae = max(self.mae, float(-signed.min()))
        distance = self.side * (bar.adj_close - bar.ema20)
        self.reclaimed = self.reclaimed or distance > 0
        self.streak = self.streak + 1 if self.side * (bar.close - body_start) < -1e-8 else 0
        return {
            "unreal_r": self.side * round(bar.close - self.position.entry, 2) / self.risk,
            "mfe_r": self.mfe,
            "mae_r": self.mae,
            "ema_distance_atr": distance / bar.atr14 if bar.atr14 > 0 else np.nan,
            "ema_reclaimed": int(self.reclaimed),
            "breakout_distance_r": self.side * round(bar.close - self.edge, 2) / self.risk,
            "reverse_streak": self.streak,
        }


class EarlyExitPolicy:
    def __init__(self, rule, reverse_path=False):
        self.rule = rule
        self.reverse_path = reverse_path
        self.tracker = None

    def __call__(self, position, bar, filled, previous):
        if filled:
            self.tracker = Tracker(position, previous, self.reverse_path)
        assert self.tracker is not None and self.tracker.position is position
        if self.tracker.age >= self.rule.age:
            return False
        values = self.tracker.update(bar)
        return self.tracker.age == self.rule.age and self.rule.triggers(values[self.rule.feature])


def observations(bars, trades):
    by_start = pd.Series(bars.index, index=bars.start)
    by_end = bars.set_index("end", drop=False)
    top10 = set(trades.nlargest(10, "net").index)
    rows = []
    for trade_id, trade in enumerate(trades.itertuples()):
        start = int(by_start.loc[trade.entry_time])
        signal_bar = by_end.loc[trade.signal_end]
        side = 1 if trade.side == "Long" else -1
        trigger = round(signal_bar.high + TICK if side == 1 else signal_bar.low - TICK, 2)
        order = Order(side, trade.group, trade.stage, trade.signal_end, trigger, trade.stop)
        pos = Position(order, trade.entry, trade.entry_time, trade.entry_day, trade.contract)
        tracker = Tracker(pos, signal_bar)
        for offset in range(max(LANDMARKS)):
            idx = start + offset
            if idx >= len(bars):
                break
            bar = bars.iloc[idx]
            # At the observation the original trade must still be open.
            if bar.end >= trade.exit_time or bar.contract != trade.contract:
                break
            features = tracker.update(bar)
            age = offset + 1
            if age not in LANDMARKS:
                continue
            early_price = round(bar.close - side * TICK, 2)
            fees = OPEN_FEE + (CLOSE_TODAY_FEE if bar.day == trade.entry_day else CLOSE_FEE)
            early_net = round(side * (early_price - trade.entry) * MULTIPLIER - fees, 2)
            rows.append(dict(
                trade_id=trade_id, entry_time=trade.entry_time, entry_day=trade.entry_day,
                decision_time=bar.end, decision_day=bar.day, exit_time=trade.exit_time,
                period="2021-23" if trade.entry_day < 20240000 else "2024-26",
                side=trade.side, group=trade.group, age=age,
                original_net=trade.net, original_r=trade.r_multiple,
                eventual_loss=trade.net < 0, eventual_stop=trade.reason == "stop",
                top10=trade_id in top10, early_net=early_net,
                delta=early_net-trade.net, delta_r=(early_net-trade.net)/trade.initial_risk,
                **features,
            ))
    return pd.DataFrame(rows)


def monthly_interval(flagged):
    """Resample entire decision-month groups for an exploratory mean delta-R interval."""
    if len(flagged) == 0:
        return np.nan, np.nan
    monthly = flagged.assign(month=flagged.decision_day // 100).groupby("month").delta_r.agg(["sum", "size"])
    if len(monthly) < 3:
        return np.nan, np.nan
    rng = np.random.default_rng(1729)
    ids = rng.integers(0, len(monthly), size=(2000, len(monthly)))
    means = monthly["sum"].to_numpy()[ids].sum(axis=1) / monthly["size"].to_numpy()[ids].sum(axis=1)
    return tuple(np.quantile(means, [.025, .975]))


def evaluate(obs, rule):
    cohort = obs[obs.age.eq(rule.age)]
    flagged = cohort[OPS[rule.op](cohort[rule.feature], rule.threshold)]
    n = len(flagged)
    lo, hi = monthly_interval(flagged)
    return dict(
        cohort=len(cohort), count=n, coverage=n/len(cohort) if len(cohort) else np.nan,
        base_loss_rate=cohort.eventual_loss.mean(), loss_rate=flagged.eventual_loss.mean(),
        stop_rate=flagged.eventual_stop.mean(), orig_net=flagged.original_net.sum(),
        early_net=flagged.early_net.sum(), delta=flagged.delta.sum(),
        avg_delta=flagged.delta.mean(), sum_delta_r=flagged.delta_r.sum(),
        avg_delta_r=flagged.delta_r.mean(), ci_r_low=lo, ci_r_high=hi,
        profitable_trades=int((flagged.original_net>0).sum()),
        profitable_trades_delta=flagged.loc[flagged.original_net>0,"delta"].sum(),
        top10_trades=int(flagged.top10.sum()),
        top10_delta=flagged.loc[flagged.top10,"delta"].sum(),
    )


def rule_catalog():
    return [Rule(feature, op, threshold, age)
            for feature,(op,thresholds) in GRIDS.items()
            for threshold in thresholds for age in LANDMARKS
            if not (feature=="reverse_streak" and threshold>age)]


def distribution(obs):
    records=[]
    for (age,period),cohort in obs.groupby(["age","period"]):
        for feature in FEATURES:
            for outcome,group in cohort.groupby("eventual_loss"):
                values=group[feature].dropna()
                records.append(dict(age=age,period=period,feature=feature,
                                    outcome="loss" if outcome else "win",count=len(values),
                                    median=values.median(),q25=values.quantile(.25),
                                    q75=values.quantile(.75),mean=values.mean()))
    return pd.DataFrame(records)


def full_replays(bars, rules):
    original, baseline_equity, _ = replay(bars, False, 1)
    old = pd.read_csv(OUT / "baseline_trades.csv")
    pd.testing.assert_frame_equal(old, original.drop(columns="signal_hour_slope"),
                                  check_exact=False, rtol=1e-10, atol=1e-8)
    comparisons=[]
    annual=[]
    for rule in [None,*rules]:
        if rule is None:
            trades,equity=original,baseline_equity
            name="baseline"
        else:
            trades,equity,_=replay(bars,False,1,early_exit=EarlyExitPolicy(rule))
            name=rule.name
            filename=("floating_pnl_k3_reference_trades.csv"
                      if rule == Rule("unreal_r","<",-0.25,3)
                      else rule.family+"_trades.csv")
            trades.to_csv(DEST/filename,index=False)
        for period,lo,hi in [("2021-23",20210000,20240000),("2024-26",20240000,20270000),
                              ("all",20210000,20270000)]:
            subset=trades[(trades.exit_day>=lo)&(trades.exit_day<hi)]
            curve=equity[(equity.day>=lo)&(equity.day<hi)].equity
            prior=equity.loc[equity.day<lo,"equity"]
            seed=prior.iloc[-1] if len(prior) else 0
            dd=(np.maximum(curve.cummax(),seed)-curve).max()
            comparisons.append(dict(rule=name,family=rule.family if rule else "baseline",
                period=period,**metrics(subset),max_drawdown=dd,
                early_exits=int(subset.reason.eq("early_exit").sum())))
        for year,subset in trades.groupby(trades.exit_day//10000):
            annual.append(dict(rule=name,year=year,**metrics(subset)))
        print("Replay",name,len(trades),trades.net.sum(),flush=True)
    return pd.DataFrame(comparisons),pd.DataFrame(annual)


def sensitivity(bars, rule):
    records = []
    for scenario, slip, alternate in [("2_ticks", 2, False), ("opposite_ohlc_path", 1, True)]:
        for active in (False, True):
            trades, equity, _ = replay(
                bars, False, slip,
                early_exit=EarlyExitPolicy(rule, alternate) if active else None,
                reverse_path=alternate,
            )
            for period, lo, hi in [("2021-23",20210000,20240000),("2024-26",20240000,20270000),
                                   ("all",20210000,20270000)]:
                subset = trades[(trades.exit_day>=lo)&(trades.exit_day<hi)]
                curve = equity[(equity.day>=lo)&(equity.day<hi)].equity
                prior = equity.loc[equity.day<lo,"equity"]
                seed = prior.iloc[-1] if len(prior) else 0
                records.append(dict(scenario=scenario,rule=rule.name if active else "baseline",
                                    period=period,**metrics(subset),
                                    max_drawdown=(np.maximum(curve.cummax(),seed)-curve).max(),
                                    early_exits=int(subset.reason.eq("early_exit").sum())))
    return pd.DataFrame(records)


def main():
    DEST.mkdir(exist_ok=True)
    bars=feature_bars()
    trades=pd.read_csv(OUT/"baseline_trades.csv")
    obs=observations(bars,trades)
    assert not obs.duplicated(["trade_id","age"]).any()
    assert (obs.decision_time<obs.exit_time).all()
    assert (obs.mfe_r>=obs.unreal_r-1e-9).all() and (obs.mae_r>=-obs.unreal_r-1e-9).all()
    obs.to_csv(DEST/"observations.csv",index=False)
    distribution(obs).to_csv(DEST/"distributions.csv",index=False)
    rules=rule_catalog()
    records=[]
    for rule in rules:
        for period in ["2021-23","2024-26","all"]:
            subset=obs if period=="all" else obs[obs.period.eq(period)]
            records.append(dict(rule=rule.name,family=rule.family,feature=rule.feature,
                                op=rule.op,threshold=rule.threshold,age=rule.age,period=period,
                                **evaluate(subset,rule)))
    table=pd.DataFrame(records)
    table.to_csv(DEST/"rule_grid.csv",index=False)
    # One rule per family, selected entirely on the early period. The score is
    # cumulative normalized improvement, with minimum support and positive CNY.
    train=table.query("period=='2021-23' and count>=30 and sum_delta_r>0 and delta>0")
    winners=train.sort_values(["sum_delta_r","count"],ascending=False).drop_duplicates("family")
    selected=[next(r for r in rules if r.name==name) for name in winners.rule]
    selected_table=table[table.rule.isin(winners.rule)].copy()
    selected_table.to_csv(DEST/"selected_rules.csv",index=False)
    print("Landmarks",obs.groupby("age").size().to_dict(),flush=True)
    print(selected_table[["family","rule","period","count","loss_rate","delta","sum_delta_r","ci_r_low","ci_r_high","profitable_trades","top10_trades"]].to_string(index=False),flush=True)
    reference=Rule("unreal_r","<",-0.25,3)
    comparison_rules=selected if reference in selected else [*selected,reference]
    comparisons,annual=full_replays(bars,comparison_rules)
    comparisons.to_csv(DEST/"full_replay.csv",index=False)
    annual.to_csv(DEST/"annual.csv",index=False)
    print(comparisons[["rule","period","trades","net","max_drawdown","profit_factor","early_exits"]].to_string(index=False),flush=True)
    mae_rule=next((r for r in selected if r.family=="mae"),None)
    if mae_rule:
        stress=sensitivity(bars,mae_rule)
        stress.to_csv(DEST/"sensitivity.csv",index=False)
        print(stress[["scenario","rule","period","trades","net","max_drawdown"]].to_string(index=False),flush=True)


if __name__=="__main__":
    main()
