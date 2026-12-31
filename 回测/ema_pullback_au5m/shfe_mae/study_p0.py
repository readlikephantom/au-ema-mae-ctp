"""Run the V3-A R13 P0 historical validation for AU 5-minute bars."""
import argparse
from bisect import bisect_right
from concurrent.futures import ProcessPoolExecutor
from itertools import product

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from evaluate_v3a import CAPITAL, DATA, DEST, OUT, np, pd, prepare, replay, v3a_entry
from early_feature_study import EarlyExitPolicy, Rule

OUTPUT = DEST / "p0_au"
BASE = (20, 60, 144, 169)
FAST = list(product((16, 18, 20, 22, 24), (48, 54, 60, 66, 72)))
SLOW = [(a, b) for a, b in product((130, 137, 144, 151, 158), (152, 160, 169, 177, 186))
        if a < b]
GRID = sorted({(*pair, *BASE[2:]) for pair in FAST} | {(*BASE[:2], *pair) for pair in SLOW})
FOLDS = [(year-2, year-1, year) for year in range(2023, 2027)]


class BarRows:
    def __init__(self, rows):
        self.rows = rows

    def itertuples(self, index=False):
        return iter(self.rows)


def bars_for(lengths):
    bars = BASE_BARS.copy()
    close = bars.groupby("segment", sort=False).adj_close
    for name, length in zip(BASE, lengths):
        if length != name:
            bars[f"ema{name}"] = close.transform(lambda segment: segment.ewm(span=length, adjust=False).mean())
    return bars


def run_window(rows, days, first, last, *, mae=.5, fill_filter=None):
    # Feed causal history to the price-based trend state. Orders remain disabled
    # until the window opens, so the new configuration starts with zero fills.
    prefix_end = bisect_right(days, last)
    trades, equity, _ = replay(
        BarRows(rows[:prefix_end]), False, 1,
        early_exit=EarlyExitPolicy(Rule("mae_r", ">=", mae, 1)) if mae is not None else None,
        tick=.02, multiplier=1000, fee_schedule=FEES, recovered_quotes=QUOTES,
        repeat_ema20=True, second_band=True, invalidate=True, fill_filter=fill_filter,
        entry_filter=lambda bar, trend, entries, group: bar.day >= first and v3a_entry(bar, trend, entries, group),
    )
    equity = equity.loc[equity.day.between(first, last)].copy()
    assert not equity.empty
    assert trades.entry_day.between(first, last).all() and trades.exit_day.between(first, last).all()
    assert np.isclose(trades.net.sum(), equity.equity.iloc[-1], atol=.01)
    return trades, equity


def trade_stats(trades):
    gains = trades.net.clip(lower=0).sum()
    losses = -trades.net.clip(upper=0).sum()
    return dict(trades=len(trades), net=trades.net.sum(), expectancy=trades.net.mean(),
                mean_r=trades.r_multiple.mean(), pf=gains/losses if losses else np.nan,
                win_rate=trades.net.gt(0).mean(), big3=int(trades.r_multiple.ge(3).sum()))


def window_stats(trades, equity):
    pnl = equity.equity
    capital = pnl + CAPITAL
    peak = capital.cummax().clip(lower=CAPITAL)
    drawdown = peak-capital
    net = pnl.iloc[-1]
    return dict(**trade_stats(trades), first_day=int(equity.day.iloc[0]), last_day=int(equity.day.iloc[-1]),
                max_dd=drawdown.max(), dd_rate=(drawdown/peak).max(),
                score=net/drawdown.max() if drawdown.max() > 0 else -np.inf,
                end_closes=int(trades.reason.eq("end").sum()))


def regime_analysis(bars, trades):
    # Efficiency ratio uses the same 20 changes in its numerator and denominator.
    close = bars.groupby("segment", sort=False).adj_close
    change = close.diff()
    path = change.abs().groupby(bars.segment, sort=False).transform(lambda s: s.rolling(20).sum())
    er20 = close.diff(20).abs()/path.replace(0, np.nan)
    er20 = er20.mask(path.eq(0), 0)
    previous = close.shift()
    true_range = pd.concat([bars.adj_high-bars.adj_low, (bars.adj_high-previous).abs(),
                            (bars.adj_low-previous).abs()], axis=1).max(axis=1)
    atr14 = true_range.groupby(bars.segment, sort=False).transform(lambda s: s.rolling(14).mean())
    states = pd.DataFrame(dict(signal_end=bars.end, signal_day=bars.day, er20=er20,
                               atr_pct=100*atr14/bars.adj_close))
    ref = states.loc[bars.age.ge(169) & bars.day.lt(20230101)]
    limits = ref[["er20", "atr_pct"]].quantile([1/3, 2/3])
    limits.to_csv(OUTPUT/"regime_thresholds.csv", index_label="quantile")
    assert np.all(np.isfinite(limits))
    for col, label in [("er20","trend"), ("atr_pct","volatility")]:
        states[label] = pd.cut(states[col], [-np.inf, *limits[col], np.inf], labels=["low", "mid", "high"])
    tagged = trades.merge(states, on="signal_end", validate="one_to_one")
    assert len(tagged)==len(trades) and tagged[["trend", "volatility"]].notna().all().all()
    tagged.to_csv(OUTPUT/"regime_trades.csv", index=False)
    rows = []
    for label, first, last in [("all", 20210101, 20261231), ("2021-22", 20210101, 20221231),
                               ("2023-24", 20230101, 20241231), ("2025-26", 20250101, 20261231)]:
        part = tagged[tagged.signal_day.between(first, last)]
        for trend, vol in product(("low","mid","high"), repeat=2):
            group = part[part.trend.eq(trend) & part.volatility.eq(vol)]
            rows.append(dict(period=label, trend=trend, volatility=vol, **trade_stats(group)))
        assert sum(row["trades"] for row in rows[-9:])==len(part)
        assert np.isclose(sum(row["net"] for row in rows[-9:]), part.net.sum())
    return pd.DataFrame(rows)


def candidate(lengths):
    bars = bars_for(lengths)
    rows = list(bars.itertuples(index=False))
    days = bars.day.to_numpy()
    assert bars.day.is_monotonic_increasing
    settings = {f"ema{n}": length for n, length in zip(BASE, lengths)}
    trades, equity = run_window(rows, days, 20210101, 20261231)
    full = dict(**settings, **window_stats(trades, equity),
                net_early=trades.loc[trades.exit_day.lt(20250101), "net"].sum(),
                net_late=trades.loc[trades.exit_day.ge(20250101), "net"].sum())
    if lengths == BASE:
        archived = pd.read_csv(DEST/"chase/au_R13_trades.csv")
        pd.testing.assert_frame_equal(trades, archived, check_dtype=False, check_exact=False, atol=1e-7)
        regime_analysis(bars, trades).to_csv(OUTPUT/"regime_summary.csv", index=False)
    training = []
    for train_start, train_end, year in FOLDS:
        trades, equity = run_window(rows, days, train_start*10000+101, train_end*10000+1231)
        training.append(dict(**settings, fold=year, train_start=train_start, train_end=train_end,
                             **window_stats(trades, equity)))
    return full, training


def plot_grid(grid):
    fig, axes = plt.subplots(2, 2, figsize=(12, 9), layout="constrained")
    for row, (x, y, held) in enumerate([
        ("ema60", "ema20", {144:144, 169:169}),
        ("ema169", "ema144", {20:20, 60:60}),
    ]):
        cells = grid
        for name, value in held.items():
            cells = cells[cells[f"ema{name}"].eq(value)]
        for col, (metric, title, cmap, scale, fmt) in enumerate([
            ("net", "Net profit (CNY thousands)", "YlGn", .001, ".0f"),
            ("dd_rate", "Maximum drawdown (%)", "YlOrRd", 100, ".1f"),
        ]):
            ax = axes[row,col]
            matrix = cells.pivot(index=y, columns=x, values=metric)*scale
            low = grid[metric].min()*scale
            high = grid[metric].max()*scale
            image = ax.imshow(matrix, cmap=cmap, vmin=low, vmax=high)
            for (i,j), value in np.ndenumerate(matrix.to_numpy()):
                if np.isnan(value):
                    ax.text(j, i, "—", ha="center", va="center", color="#64748b")
                    continue
                bg = image.cmap(image.norm(value))
                lum = sum(channel*weight for channel, weight in zip(bg, (.2126,.7152,.0722)))
                ax.text(j,i,format(value, fmt),ha="center",va="center",color="white" if lum < .48 else "#142033")
            base_x, base_y = int(x.removeprefix("ema")), int(y.removeprefix("ema"))
            j = matrix.columns.get_loc(base_x)
            i = matrix.index.get_loc(base_y)
            ax.add_patch(plt.Rectangle((j-.47,i-.47),.94,.94,fill=False,edgecolor="#148aff",linewidth=2.8))
            ax.set(xticks=range(len(matrix.columns)), xticklabels=matrix.columns,
                   yticks=range(len(matrix.index)), yticklabels=matrix.index,
                   xlabel=x.upper(), ylabel=y.upper(),
                   title=f"{title} | fixed " + "/".join(str(p) for p in held.values()))
            fig.colorbar(image, ax=ax, shrink=.75, pad=.04)
    fig.suptitle("AU 5-minute V3-A R13 | EMA sensitivity\n2021–2026 historical replay · blue outline = R13", fontsize=15)
    fig.savefig(OUTPUT/"ema_heatmap.png",dpi=175,bbox_inches="tight",facecolor="white")
    plt.close(fig)


def walk_forward(training):
    chosen = []
    for year, group in training.groupby("fold", sort=True):
        best = group.sort_values(["score","distance","ema20","ema60","ema144","ema169"],
                                 ascending=[False,True,True,True,True,True]).iloc[0]
        chosen.append(best)
    rows, curves, trades_by_mode = [], {}, {}
    for best in chosen:
        year = int(best.fold)
        for mode, lengths in [("selected", tuple(int(best[f"ema{n}"]) for n in BASE)), ("fixed", BASE)]:
            bars = bars_for(lengths)
            trades, equity = run_window(list(bars.itertuples(index=False)), bars.day.to_numpy(),
                                        year*10000+101, year*10000+1231)
            settings = {f"ema{n}": p for n, p in zip(BASE, lengths)}
            train = training[training.fold.eq(year)]
            for key, value in settings.items():
                train = train[train[key].eq(value)]
            assert len(train)==1 and train.last_day.item() < equity.day.iloc[0]
            rows.append(dict(mode=mode, fold=year, **settings, train_net=train.net.item(),
                             train_score=train.score.item(), **window_stats(trades, equity)))
            curves.setdefault(mode, []).append(equity)
            trades_by_mode.setdefault(mode, []).append(trades)
    totals = []
    for mode, windows in curves.items():
        carried = 0.0
        combined = []
        for window in windows:
            combined.append(window.assign(equity=window.equity + carried))
            carried += window.equity.iloc[-1]
        trades = pd.concat(trades_by_mode[mode], ignore_index=True)
        equity = pd.concat(combined, ignore_index=True)
        assert equity.time.is_monotonic_increasing and np.isclose(trades.net.sum(), carried)
        totals.append(dict(mode=mode, **window_stats(trades,equity)))
        equity.groupby("day", as_index=False).last()[["day","equity"]].to_csv(
            OUTPUT/f"walk_forward_{mode}_equity.csv",index=False)
    pd.DataFrame(rows).to_csv(OUTPUT/"walk_forward_windows.csv",index=False)
    pd.DataFrame(totals).to_csv(OUTPUT/"walk_forward_total.csv",index=False)


def init_worker():
    global BASE_BARS, FEES, QUOTES
    BASE_BARS = prepare(data_path=DATA/"continuous/au.parquet").assign(atr14=np.nan)
    cost = pd.read_csv(OUT/"contract_costs.csv").set_index("product").loc["au"]
    assert cost.tick == .02 and cost.multiplier == 1000
    FEES = dict(byvolume=bool(cost.byvolume), **{k:float(cost[k]) for k in ("open","close","closetoday")})
    QUOTES = {(row.contract,row.resume):row for row in pd.read_csv(DATA/"recovered.csv").itertuples()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers",type=int, default=4)
    args = parser.parse_args()
    OUTPUT.mkdir(exist_ok=True)
    full, training = [], []
    init_worker()
    with ProcessPoolExecutor(args.workers, initializer=init_worker) as pool:
        for overall, folds in pool.map(candidate, GRID):
            full.append(overall)
            training.extend(folds)
            print(*(overall[f"ema{n}"] for n in BASE), round(overall["net"],2),flush=True)
    grid = pd.DataFrame(full)
    train = pd.DataFrame(training)
    assert len(grid)==48 and len(train)==48*4
    train["distance"] = sum((train[f"ema{n}"]/n-1).abs() for n in BASE)
    grid.to_csv(OUTPUT/"ema_grid.csv",index=False)
    train.to_csv(OUTPUT/"walk_forward_training.csv",index=False)
    plot_grid(grid)
    walk_forward(train)


if __name__ == "__main__":
    main()
