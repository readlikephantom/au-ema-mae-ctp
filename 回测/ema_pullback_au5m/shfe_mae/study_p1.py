"""P1 historical validation using AU replays and published cross-market training summaries."""
import argparse
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from itertools import combinations
from math import ceil

import numpy as np
import pandas as pd

from study_p0 import BASE, CAPITAL, DEST, GRID, bars_for, init_worker, run_window, window_stats

OUTPUT = DEST/"p1_au"
RESAMPLES = 10_000
SEED = 20261231
START, TRAIN_END, END = 20210101, 20241231, 20261228


@dataclass(frozen=True)
class Candidate:
    name: str
    family: str
    ema: tuple = BASE
    mae: float | None = .5
    chase_mode: str = "standard"
    cap: float | None = None

    def allow_fill(self, order, bar, price):
        if self.cap is None:
            return True
        if self.chase_mode == "gap_only" and round(order.side*(bar.open-order.trigger)/.02) <= 0:
            return True
        chase = round(order.side*(price-order.trigger)/.02)
        risk = round(abs(order.trigger-order.stop)/.02)
        return chase <= self.cap*risk + 1e-8


REFERENCE = Candidate("R13", "baseline")
CHASE = [Candidate(f"{mode}_{cap:g}R", "chase", chase_mode=mode, cap=cap)
         for mode in ("gap_only","standard") for cap in (.5,.25,.1)]
CANDIDATES = [
    REFERENCE,
    *(Candidate("EMA_" + "_".join(map(str, ema)), "ema", ema=ema) for ema in GRID if ema != BASE),
    *(Candidate(f"MAE_{mae:g}R" if mae is not None else "MAE_off", "mae", mae=mae)
      for mae in (.35,.40,.45,.55,.60,.65,None)),
    *CHASE,
]


def replay_candidate(config, start=START):
    bars = bars_for(config.ema)
    return run_window(list(bars.itertuples(index=False)), bars.day.to_numpy(), start, END,
                      mae=config.mae, fill_filter=config.allow_fill if config.cap is not None else None)


def daily_equity(equity):
    return equity.groupby("day", sort=True).equity.last()


def daily_change(equity):
    return equity.diff().fillna(equity.iloc[0]).round(2)


def replay_full(config):
    trades, equity = replay_candidate(config)
    daily = daily_equity(equity)
    metrics = window_stats(trades, equity)
    metrics["net_2025_26"] = trades.loc[trades.exit_day.ge(20250101), "net"].sum()
    print(config.name, metrics["net"], flush=True)
    return daily_change(daily).rename(config.name), metrics


def losing_runs(losses):
    """Prefix, suffix, max streak and all-loss flag, with empty windows transparent."""
    stops = np.flatnonzero(~losses)
    n = len(losses)
    if not stops.size:
        return n, n, n, True
    lengths = np.diff(np.r_[-1, stops, n])-1
    return lengths[0], lengths[-1], lengths.max(), False


def block_streaks(losses, borders, width):
    return np.array([losing_runs(losses[l:r]) for l,r in zip(borders[:-width], borders[width:])],
                    dtype=np.int32)


def bootstrap(daily, trades, days_per_block, rng):
    """Resample synchronized daily mark-to-market changes and closed-trade order."""
    assert daily.index.is_monotonic_increasing and trades.exit_day.is_monotonic_increasing
    assert trades.exit_day.isin(daily.index).all()
    offsets = np.searchsorted(trades.exit_day.to_numpy(), daily.index, side="left")
    borders = np.r_[offsets, len(trades)]
    changes = daily.to_numpy()
    n_days = len(changes)
    n_blocks = ceil(n_days/days_per_block)
    last_width = n_days-(n_blocks-1)*days_per_block
    losses = trades.net.lt(0).to_numpy()
    full = block_streaks(losses, borders, days_per_block)
    short = block_streaks(losses, borders, last_width)

    results = []
    for first in range(0, RESAMPLES, 400):
        size = min(400, RESAMPLES-first)
        starts = rng.integers(0, n_days-days_per_block+1, size=(size,n_blocks))
        sequence = (starts[:,:,None] + np.arange(days_per_block)).reshape(size,-1)[:,:n_days]
        capital = np.cumsum(changes[sequence], axis=1) + CAPITAL
        peak = np.maximum.accumulate(capital, axis=1).clip(min=CAPITAL)
        drawdown = peak-capital

        trailing = np.zeros(size,dtype=np.int32)
        longest = np.zeros(size,dtype=np.int32)
        for i in range(n_blocks):
            table = short if i == n_blocks-1 else full
            lead, tail, inside, all_losses = table[starts[:,i]].T
            longest = np.maximum.reduce([longest, inside, trailing+lead])
            trailing = np.where(all_losses, trailing+tail, tail)
        results.append(pd.DataFrame(dict(net=capital[:,-1]-CAPITAL, max_dd=drawdown.max(axis=1),
                                         dd_rate=(drawdown/peak).max(axis=1), longest_loss=longest)))
    return pd.concat(results, ignore_index=True)


def monte_carlo(daily, trades):
    summaries, histories = [], []
    rng = np.random.default_rng(SEED)
    for label, lower, upper, width in [
        ("full", START, END, 5), ("full", START, END, 20), ("full", START, END, 60),
        ("2021-24", START, TRAIN_END, 20), ("2025-26", 20250101, END, 20),
    ]:
        t = trades.loc[trades.exit_day.between(lower,upper)]
        changes = daily.loc[lower:upper]
        draws = bootstrap(changes, t, width, rng)
        observed = CAPITAL + changes.cumsum()
        peak = observed.cummax().clip(lower=CAPITAL)
        summaries.append(dict(
            period=label, block_days=width, days=len(changes), paths=len(draws),
            observed_net=changes.sum(), observed_dd=(peak-observed).max(),
            observed_dd_rate=(1-observed/peak).max(), observed_longest_loss=losing_runs(t.net.lt(0).to_numpy())[2],
            loss_path_rate=draws.net.lt(0).mean(),
            **{f"{metric}_p{int(q*100):02d}":draws[metric].quantile(q)
               for metric, quantiles in [("net",(.05,.50,.95)),("max_dd",(.50,.90,.95,.99)),
                                           ("dd_rate",(.50,.90,.95,.99)),("longest_loss",(.50,.90,.95,.99))]
               for q in quantiles},
        ))
        histories.append(draws.assign(period=label, block_days=width,
                                       path=np.arange(1, len(draws)+1)))
    pd.DataFrame(summaries).to_csv(OUTPUT/"monte_carlo_summary.csv",index=False)
    pd.concat(histories,ignore_index=True).to_csv(OUTPUT/"monte_carlo_paths.csv.gz",index=False,
                                                compression={"method":"gzip","mtime":0})


def leave_au_out(archive, full_metrics):
    keys = [(c.chase_mode, f"{c.cap:g}R" if c.cap is not None else "R13") for c in [REFERENCE,*CHASE]]
    codes = {(mode,rule):c.name for (mode,rule),c in zip(keys,[REFERENCE,*CHASE])}
    source = archive.copy()
    source["candidate"] = [codes.get(key) for key in zip(source["mode"],source.rule)]
    source = source.loc[source.candidate.notna()].copy()
    source["net_through_2024"] = (source.net-source.late).round(2)
    donor = source.loc[source.code.ne("au")]
    pivot = donor.pivot(index="code",columns="candidate",values="net_through_2024")
    assert pivot.shape == (17,7) and pivot.notna().all().all()
    relative_rank = pivot.rank(axis=1, method="average", ascending=False)
    training = pd.DataFrame(dict(mean_rank=relative_rank.mean(), median_net=pivot.median(),
                                 sum_net=pivot.sum(), profitable_products=pivot.gt(0).sum(),
                                 products=len(pivot)))
    tie_order = [c.name for c in [REFERENCE,*CHASE]]
    training["tie_order"] = training.index.map(tie_order.index)
    training = training.sort_values(["mean_rank","tie_order"])
    selection = training.index[0]
    training["selected"] = training.index == selection
    training.drop(columns="tie_order").to_csv(OUTPUT/"leave_au_out_training.csv",index_label="candidate")

    # All AU archive paths must match the current full-history implementation.
    au = source.loc[source.code.eq("au")].set_index("candidate")
    for config in [REFERENCE,*CHASE]:
        result = full_metrics[config.name]
        assert int(au.loc[config.name,"trades"]) == result["trades"]
        assert np.isclose(au.loc[config.name,"net"], result["net"], atol=.01)
        assert np.isclose(au.loc[config.name,"late"], result["net_2025_26"], atol=.01)
    by_name = {config.name:config for config in [REFERENCE,*CHASE]}
    rows = []
    for mode,name in [("selected",selection),("fixed",REFERENCE.name)]:
        t,e = replay_candidate(by_name[name], start=20250101)
        rows.append(dict(mode=mode,candidate=name,**window_stats(t,e)))
    pd.DataFrame(rows).to_csv(OUTPUT/"leave_au_out_test.csv",index=False)


def unique_paths(matrix):
    keep = []
    alias = {}
    for name in matrix:
        values = matrix[name].to_numpy()
        match = next((prior for prior in keep if np.array_equal(values,matrix[prior].to_numpy())),None)
        alias[name] = match or name
        if match is None:
            keep.append(name)
    return matrix[keep], alias


def annual_sharpe(count, total, squares):
    mean = total/count
    var = (squares-total*mean)/(count-1)
    assert np.isfinite(var).all() and (var > 0).all()
    return mean/np.sqrt(var)*np.sqrt(242)


def cscv(matrix, parts):
    values = matrix.to_numpy()/CAPITAL
    blocks = np.array_split(values, parts)
    n = np.array([len(block) for block in blocks])
    net = np.stack([block.sum(axis=0) for block in blocks])
    squares = np.stack([np.square(block).sum(axis=0) for block in blocks])
    groups = list(combinations(range(parts), parts//2))
    active = np.zeros((len(groups),parts))
    active[np.arange(len(groups))[:,None],np.array(groups)] = 1
    count = (active@n)[:,None]
    train_net = active@net
    train_sq = active@squares
    test_net = net.sum(axis=0)-train_net
    train_sharpe = annual_sharpe(count, train_net, train_sq)
    test_sharpe = annual_sharpe(len(values)-count, test_net, squares.sum(axis=0)-train_sq)
    winning = train_sharpe.round(12).argmax(axis=1)
    split = np.arange(len(groups))
    best = test_sharpe[split,winning]
    test_scores = test_sharpe.round(12)
    lower = (test_scores < best.round(12)[:,None]).sum(axis=1)
    tied = (test_scores == best.round(12)[:,None]).sum(axis=1)
    percentile = (lower+(tied+1)/2)/(matrix.shape[1]+1)
    return pd.DataFrame(dict(
        is_blocks=["/".join(str(i+1) for i in group) for group in groups],
        candidate=matrix.columns.to_numpy()[winning],
        is_sharpe=train_sharpe[split,winning], oos_sharpe=best,
        baseline_oos_sharpe=test_sharpe[:,0], oos_net=test_net[split,winning]*CAPITAL,
        oos_percentile=percentile, logit=np.log(percentile/(1-percentile)),
    ))


def pbo_analysis(matrix):
    rows, aliases = [], []
    ema_names = [config.name for config in CANDIDATES if config.family in {"baseline","ema"}]
    for pool,data in [("ema_only",matrix[ema_names]),("expanded",matrix)]:
        for period,scope in [("full",data),("2021-24",data.loc[:TRAIN_END])]:
            unique, alias = unique_paths(scope)
            for name,canonical in alias.items():
                aliases.append(dict(pool=pool,period=period,candidate=name,canonical=canonical))
            for parts in ((8,12,16) if period=="full" else (8,12)):
                d = cscv(unique,parts)
                rows.append(dict(
                    pool=pool, period=period, parts=parts, days=len(unique), unique_paths=len(unique.columns),
                    splits=len(d), below_median=int(d.logit.lt(0).sum()),
                    at_median=int(d.logit.eq(0).sum()), pbo=d.logit.le(0).mean(),
                    oos_loss_rate=d.oos_net.lt(0).mean(), selected_oos_sharpe_median=d.oos_sharpe.median(),
                    baseline_oos_sharpe_median=d.baseline_oos_sharpe.median(),
                ))
                if period=="full" and parts==12:
                    d.to_csv(OUTPUT/f"pbo_{pool}_splits.csv",index=False)
    pd.DataFrame(rows).to_csv(OUTPUT/"pbo_summary.csv",index=False)
    pd.DataFrame(aliases).to_csv(OUTPUT/"pbo_duplicate_paths.csv",index=False)


def plot_diagnostics():
    from matplotlib import pyplot as plt

    paths = pd.read_csv(OUTPUT/"monte_carlo_paths.csv.gz")
    ranks = pd.read_csv(OUTPUT/"pbo_expanded_splits.csv")
    fig, (left,right) = plt.subplots(1,2,figsize=(12,4.6),layout="constrained")
    for period, label, color in [
        ("full","2021–2026","#106b9c"),("2021-24","2021–2024","#bb611b"),
        ("2025-26","2025–2026","#20856c"),
    ]:
        values = np.sort(100*paths.loc[paths.period.eq(period)&paths.block_days.eq(20),"dd_rate"])
        percentiles = 100*np.arange(1,len(values)+1)/len(values)
        left.plot(values,percentiles,label=label,color=color,lw=1.8)
        left.plot(np.quantile(values,.95),95,"o",color=color)
    left.axhline(95,color="#667085",lw=1,ls="--")
    left.set(title="20-day block bootstrap",xlabel="Maximum drawdown at daily close (%)",
             ylabel="Cumulative share of paths (%)",ylim=(0,102))
    left.legend(loc="lower right",frameon=False)
    right.axvspan(0,50,color="#f3dbcc")
    right.hist(100*ranks.oos_percentile,bins=np.arange(0,101,5),color="#106b9c",edgecolor="white")
    right.axvline(50,color="#bb611b",lw=1.5,ls="--")
    right.set(title="CSCV · expanded pool · 12 blocks",xlabel="Test percentile rank of training winner",
              ylabel="Number of splits",xlim=(0,100))
    fig.suptitle("AU 5-minute V3-A R13 | P1 historical diagnostics",fontsize=14)
    fig.savefig(OUTPUT/"p1_diagnostics.png",dpi=165,bbox_inches="tight",facecolor="white")
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers",type=int,default=4)
    args = parser.parse_args()
    OUTPUT.mkdir(exist_ok=True)
    init_worker()
    baseline, reference_equity = replay_candidate(REFERENCE)
    archived = pd.read_csv(DEST/"chase/au_R13_trades.csv")
    pd.testing.assert_frame_equal(baseline,archived,check_dtype=False,check_exact=False,atol=1e-7)
    daily = daily_change(daily_equity(reference_equity))
    old_equity = pd.read_csv(DEST/"timeframes/au_5m_equity.csv")
    pd.testing.assert_series_equal(daily, daily_change(daily_equity(old_equity)), check_exact=False, atol=1e-7)
    monte_carlo(daily,baseline)

    curves, metrics = [], {}
    with ProcessPoolExecutor(args.workers, initializer=init_worker) as pool:
        for config,(curve,stats) in zip(CANDIDATES,pool.map(replay_full,CANDIDATES)):
            pd.testing.assert_index_equal(curve.index,daily.index)
            curves.append(curve)
            metrics[config.name] = stats
    matrix = pd.concat(curves,axis=1)
    assert not matrix.isna().any().any() and matrix.shape == (1412,61)
    matrix.to_csv(OUTPUT/"candidate_daily_pnl.csv.gz", compression={"method":"gzip","mtime":0})
    pd.DataFrame(metrics).T.to_csv(OUTPUT/"candidate_full_metrics.csv",index_label="candidate")
    archive = pd.read_csv(DEST/"chase/comparison.csv")
    leave_au_out(archive,metrics)
    pbo_analysis(matrix)
    plot_diagnostics()


if __name__ == "__main__":
    main()
