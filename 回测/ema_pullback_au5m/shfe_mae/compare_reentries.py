"""Compare both entry schedules on the same SHFE snapshot. Run with python3 compare_reentries.py."""
import numpy as np
import pandas as pd

from run import CAPITAL, DATA, OUT, HERE, FEES, FALLBACK, NAMES, analyze, metrics, prepare, simulate
from backtest import GROUPS, REPEAT_EMA20

DEST = HERE / "reentry"


def check_signals(trades, bars):
    """Verify stages, signal bodies, supports and next-bar timing independently of replay."""
    idx = pd.Index(bars.end).get_indexer(trades.signal_end)
    assert (idx > 0).all()
    now, prev = (bars.iloc[ix].reset_index(drop=True) for ix in (idx, idx-1))
    assert np.array_equal(bars.start.to_numpy()[idx+1], trades.entry_time)
    long = trades.side.eq("Long")
    sign = np.where(long, 1, -1)
    assert ((now.adj_close-now.adj_open)*sign > 0).all()
    assert ((now.ema20-now.ema60)*sign > 0).all()
    assert ((now.ema60-now.ema144)*sign > 0).all()
    assert ((now.ema144-now.ema169)*sign > 0).all()
    extreme = now.adj_low.where(long, now.adj_high)
    def touch(line):
        return ((prev.adj_close-prev[line])*sign >= 0) & ((extreme-now[line])*sign <= 0)
    fast = touch("ema20") & ((now.adj_close-now.ema20)*sign > 0)
    middle = touch("ema60") & ((now.adj_close-now.ema60)*sign > 0)
    slow = touch("ema144") & ((now.adj_close-now.ema169)*sign >= 0)
    first = trades.stage.eq(1)
    assert fast[first].all() and (trades.stage >= 1).all()
    assert (slow | middle | fast)[~first].all()
    expected = np.select([first, slow, middle & trades.stage.eq(2), middle],
                         [GROUPS[0], GROUPS[3], GROUPS[1], GROUPS[2]], default=REPEAT_EMA20)
    assert np.array_equal(expected, trades.group)
    assert not trades.entry_time.duplicated().any()
    assert (trades.entry_time.values[1:] >= trades.exit_time.values[:-1]).all()
    assert (trades.initial_risk > 0).all()
    np.testing.assert_allclose(trades.gross - trades.fee, trades.net, atol=1e-7)


def main():
    DEST.mkdir(exist_ok=True)
    quotes = {(q.contract, q.resume): q for q in pd.read_csv(DATA/"recovered.csv").itertuples()}
    inventory = pd.read_csv(DATA/"inventory.csv").dropna(subset=["first"])
    summary, annual, groups = [], [], []
    curves, all_trades = {}, []
    variants = {"original": {}, "ema20_only": {}, "second_band_only": {}, "both": {}}
    effects = []
    for row in inventory.itertuples():
        if row.last < row.first + 30000:
            continue
        code = row.product
        bars = prepare(data_path=DATA/"continuous"/f"{code}.parquet")
        bars["atr14"] = np.nan
        fees = FEES.get(f"SHFE.{code}", FALLBACK)
        args = (bars, row.tick, row.multiplier, fees, quotes)
        original, prior_path = simulate(*args)
        pd.testing.assert_frame_equal(original, pd.read_csv(OUT/f"{code}_trades.csv"),
                                      check_dtype=False, check_exact=False, rtol=1e-10, atol=1e-7)
        pd.testing.assert_frame_equal(prior_path, pd.read_parquet(OUT/f"{code}_equity.parquet"),
                                      check_dtype=False, check_exact=False, rtol=1e-10, atol=1e-7)
        trades, equity = simulate(*args, repeat_ema20=True, second_band=True)
        check_signals(trades, bars)
        for mode, (deals, path) in [
            ("original", (original, prior_path)),
            ("ema20_only", simulate(*args, repeat_ema20=True)),
            ("second_band_only", simulate(*args, second_band=True)),
            ("both", (trades, equity)),
        ]:
            curve = path.set_index("time").equity.round(2)
            variants[mode][code] = curve
            effects.append(dict(product=code, mode=mode, trades=len(deals), net=deals.net.sum(),
                                **analyze(curve, row.first, row.last, CAPITAL)))
        pnl = equity.set_index("time").equity.round(2)
        curves[code] = pnl
        all_trades.append(trades)
        zeros = bars.set_index("start").volume.loc[trades.entry_time].eq(0).sum()
        summary.append(dict(product=code, name=NAMES[code], first=int(row.first), last=int(row.last),
                            valid_days=int(row.valid_days), zero_entries=zeros, **metrics(trades),
                            **analyze(pnl, row.first, row.last, CAPITAL),
                            early_exits=trades.reason.eq("early_exit").sum(),
                            fee_source="estimated" if fees is FALLBACK else "local"))
        trades.to_csv(DEST/f"{code}_trades.csv", index=False)
        equity.to_parquet(DEST/f"{code}_equity.parquet", index=False)
        for year, subset in trades.groupby(trades.exit_day//10000):
            annual.append(dict(product=code, year=year, **metrics(subset)))
        print(code, len(original), len(trades), round(trades.net.sum(), 2), flush=True)

    for code, trades in [*zip(curves, all_trades), ("all", pd.concat(all_trades, ignore_index=True))]:
        for (group, second), subset in trades.groupby(["group", trades.stage.eq(2)]):
            for side, part in [("Both", subset), *subset.groupby("side")]:
                groups.append(dict(product=code, group=group, stage="2" if second else
                                   ("1" if group == GROUPS[0] else "3+"), side=side, **metrics(part)))
    frame = pd.DataFrame(summary).sort_values("cagr", ascending=False)
    old = pd.read_csv(OUT/"summary.csv")
    assert set(frame["product"]) == set(old["product"])
    comparison = frame.merge(old, on=["product","name"], suffixes=("", "_old"), validate="1:1")
    for field in ("net", "trades", "cagr", "dd_rate", "max_dd", "fees"):
        comparison[field+"_change"] = comparison[field] - comparison[field+"_old"]
    comparison.to_csv(DEST/"comparison.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(annual).to_csv(DEST/"annual.csv", index=False)
    pd.DataFrame(groups).to_csv(DEST/"groups.csv", index=False)
    portfolio = []
    for label, codes in [("all", list(curves)), ("ex_wr", [k for k in curves if k!="wr"])]:
        combined = pd.concat([curves[k] for k in codes], axis=1).sort_index().ffill().fillna(0).sum(axis=1)
        selected = frame[frame["product"].isin(codes)]
        assert np.isclose(combined.iloc[-1], selected.net.sum())
        portfolio.append(dict(portfolio=label, n=len(codes), trades=selected.trades.sum(),
                              net=combined.iloc[-1], **analyze(combined, selected["first"].min(),
                              selected["last"].max(), CAPITAL*len(codes))))
    pd.DataFrame(portfolio).to_csv(DEST/"portfolio.csv", index=False)
    for mode, paths in variants.items():
        subset = [r for r in effects if r["mode"] == mode]
        combined = pd.concat(paths, axis=1).sort_index().ffill().fillna(0).sum(axis=1)
        assert np.isclose(combined.iloc[-1], sum(r["net"] for r in subset))
        effects.append(dict(product="all", mode=mode, trades=sum(r["trades"] for r in subset),
                            net=combined.iloc[-1], **analyze(combined, frame["first"].min(),
                            frame["last"].max(), CAPITAL*len(paths))))
    pd.DataFrame(effects).to_csv(DEST/"variants.csv", index=False)


if __name__ == "__main__":
    main()
