"""Replay V3-A and calculate comparable strategy metrics for V2 and V3-A."""
import numpy as np
import pandas as pd

from run import DATA, HERE, OUT, NAMES, CAPITAL, prepare, replay, analyze, EarlyExitPolicy, Rule
from backtest import GROUPS

V2 = HERE / "reentry"
DEST = HERE / "v3a"


def v3a_entry(bar, trend, entries, group):
    return group != GROUPS[2]


def simulate(bars, cost, quotes, slip=1, mae=.5):
    fees = {key: float(cost[key]) for key in ("open", "close", "closetoday")}
    fees["byvolume"] = bool(cost["byvolume"])
    return replay(
        bars, require_144=False, slip_ticks=slip,
        early_exit=EarlyExitPolicy(Rule("mae_r", ">=", mae, 1)),
        tick=float(cost.tick), multiplier=float(cost.multiplier), fee_schedule=fees,
        recovered_quotes=quotes, repeat_ema20=True, second_band=True,
        entry_filter=v3a_entry,
    )[:2]


def trades_metrics(net):
    win = net[net > 0]
    loss = net[net < 0]
    ratio = -win.mean()/loss.mean() if len(win) and len(loss) else np.nan
    return dict(trades=len(net), net=net.sum(), win_rate=net.gt(0).mean(),
                expectancy=net.mean(), pf=win.sum()/abs(loss.sum()) if len(loss) else np.nan,
                payoff_ratio=ratio, break_even_win_rate=1/(1+ratio))


def evaluate(trades, curve, days, capital):
    result = analyze(curve, days.iloc[0], days.iloc[-1], capital)
    final_net = trades.net.sum()
    assert np.isclose(curve.iloc[-1], final_net, atol=.01)
    daily = curve.groupby(days).last().add(capital)
    returns = daily.div(daily.shift(fill_value=capital)).sub(1)
    downside = np.sqrt(returns.clip(upper=0).pow(2).mean())
    monthly = daily.groupby(daily.index//100).last()
    months = monthly.sub(monthly.shift(fill_value=capital))
    cost = trades.cost.sum()
    before_cost = final_net + cost
    return dict(
        **trades_metrics(trades.net), first_day=days.iloc[0], last_day=days.iloc[-1],
        valid_days=len(daily), cagr=result["cagr"], dd_rate=result["dd_rate"],
        max_dd=result["max_dd"], calmar=result["cagr"]/result["dd_rate"],
        recovery=final_net/result["max_dd"],
        sharpe=returns.mean()/returns.std()*np.sqrt(242),
        sortino=returns.mean()/downside*np.sqrt(242),
        daily_es95=-returns.nsmallest(int(np.ceil(.05*len(returns)))).mean(),
        positive_months=months.gt(0).sum(), months=len(months),
        monthly_win=months.gt(0).mean(), fee=trades.fee.sum(), cost=cost,
        erosion=cost/before_cost if before_cost>0 else np.nan,
        net_cost_150=final_net-.5*cost, net_cost_200=final_net-cost,
        net_cost_300=final_net-2*cost, big3=trades.r_multiple.ge(3).sum(),
        max_loss=trades.net.min(),
        delete_top_1pct=final_net-trades.net.nlargest(int(np.ceil(.01*len(trades)))).sum(),
        delete_top_month=final_net-months.max(),
    )


def main():
    DEST.mkdir(exist_ok=True)
    schedule = pd.read_csv(OUT/"contract_costs.csv").set_index("product")
    quotes = {(r.contract, r.resume): r for r in pd.read_csv(DATA/"recovered.csv").itertuples()}
    rows, annual, groups = [], [], []
    for version in ("V2", "V3-A"):
        paths, days, all_trades = {}, {}, []
        for code, cost in schedule.iterrows():
            if version == "V3-A":
                bars = prepare(data_path=DATA/"continuous"/f"{code}.parquet")
                bars["atr14"] = np.nan
                trades, equity = simulate(bars, cost, quotes)
                assert not trades.group.eq(GROUPS[2]).any()
                if code == "au":
                    gold = HERE.parents[1]/"wt_ema_pullback/paper/au/ctp_mae/au_v3a_trades.csv"
                    pd.testing.assert_frame_equal(trades, pd.read_csv(gold), check_dtype=False,
                                                  check_exact=False, rtol=1e-10, atol=1e-7)
                trades.to_csv(DEST/f"{code}_trades.csv", index=False)
                equity.to_parquet(DEST/f"{code}_equity.parquet", index=False)
            else:
                trades = pd.read_csv(V2/f"{code}_trades.csv")
                equity = pd.read_parquet(V2/f"{code}_equity.parquet")
            trades["cost"] = trades.fee+2*cost.tick*cost.multiplier
            equity = equity.set_index("time")
            paths[code], days[code] = equity.equity, equity.day
            all_trades.append(trades.assign(product=code))
            rows.append(dict(version=version, product=code, name=NAMES[code],
                         **evaluate(trades, equity.equity, equity.day, CAPITAL)))

        ledger = pd.concat(all_trades, ignore_index=True)
        combined = pd.concat(paths, axis=1).sort_index().ffill().fillna(0).sum(axis=1)
        joint_days = pd.concat(days.values()).groupby(level=0).max().astype(int)
        rows.append(dict(version=version, product="all", name="18 品种组合",
                         **evaluate(ledger, combined, joint_days, CAPITAL*len(paths))))
        for scope, trades in [("au", ledger[ledger["product"] == "au"]), ("all", ledger)]:
            for year, part in trades.groupby(trades.exit_day//10000):
                annual.append(dict(version=version, scope=scope, year=year, **trades_metrics(part.net)))
            for name, part in trades.groupby("group"):
                groups.append(dict(version=version, scope=scope, group=name,
                              **trades_metrics(part.net), big3=part.r_multiple.ge(3).sum()))

    comparison = pd.DataFrame(rows)
    assert comparison.groupby("version").size().eq(19).all()
    for frame, filename in [(comparison, "comparison.csv"), (pd.DataFrame(annual), "annual.csv"),
                            (pd.DataFrame(groups), "groups.csv")]:
        frame.to_csv(DEST/filename, index=False, encoding="utf-8-sig")

    stress = []
    bars = prepare(data_path=DATA/"continuous/au.parquet")
    bars["atr14"] = np.nan
    cost = schedule.loc["au"]
    for mae, slip in [(m,1) for m in (.35,.4,.45,.5,.55,.6,.65)]+[(.5,s) for s in (0,2,3,4)]:
        trades, equity = simulate(bars, cost, quotes, slip, mae)
        equity = equity.set_index("time")
        trades["cost"] = trades.fee+2*slip*cost.tick*cost.multiplier
        forecast_fee = ((trades.entry+trades.exit)*cost.multiplier*.0001).round(2)
        net_sim_fee = trades.gross-forecast_fee
        extra = .5*(forecast_fee+2*slip*cost.tick*cost.multiplier).sum()
        stress.append(dict(mae=mae, slip=slip, **evaluate(trades, equity.equity, equity.day, CAPITAL),
                           sim_fee_net=net_sim_fee.sum(), sim_fee_pf=trades_metrics(net_sim_fee)["pf"],
                           sim_fee_cost_150=net_sim_fee.sum()-extra))
    stress = pd.DataFrame(stress)
    stress.to_csv(DEST/"au_stress.csv", index=False, encoding="utf-8-sig")
    print(comparison[comparison["product"].isin(["au","all"])].round(4).to_string(index=False))
    print(stress[["mae","slip","net","cagr","dd_rate","pf","sim_fee_net","sim_fee_cost_150"]].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
