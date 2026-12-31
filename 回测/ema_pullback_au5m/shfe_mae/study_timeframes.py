"""V3-A R13 signal-period comparison using the archived 5-minute execution feed."""
from concurrent.futures import ProcessPoolExecutor
from typing import NamedTuple

from evaluate_v3a import CAPITAL, DATA, DEST, OUT, np, pd, prepare, replay, v3a_entry
from early_feature_study import EarlyExitPolicy, Rule, after_entry_prices
from run import NAMES

OUTPUT = DEST / "timeframes"
FRAMES = ("5m", "15m", "1h", "4h", "1d")
MULTIDAY = ("3d", "1w", "8d")


class Child(NamedTuple):
    start: int
    end: int
    day: int
    contract: str
    open: float
    high: float
    low: float
    close: float


def aggregate(raw, frame, calendar=None):
    if frame == "5m":
        return raw, None
    day = raw.day.ne(raw.day.shift())
    if frame in ("15m", "1h"):
        session = (day | raw.start.ne(raw.end.shift())).cumsum()
        slot = raw.groupby(session, sort=False).cumcount() // (3 if frame == "15m" else 12)
        group = (session.ne(session.shift()) | slot.ne(slot.shift())).cumsum()
    elif frame == "4h":
        slot = raw.groupby("day", sort=False).cumcount() // 48
        group = (day | slot.ne(slot.shift())).cumsum()
    elif frame in MULTIDAY:
        if frame == "1w":
            weeks = pd.to_datetime(calendar.astype(str), format="%Y%m%d").dt.to_period("W-SUN")
            period_by_day = dict(zip(calendar, weeks))
        else:
            size = int(frame[:-1])
            period_by_day = {day: i // size for i, day in enumerate(calendar)}
        period = raw.day.map(period_by_day)
        assert period.notna().all()
        end_by_period = {label: stamp for stamp, label in period_by_day.items()}
        group = (period.ne(period.shift()) | raw.segment.ne(raw.segment.shift())
                 | raw.contract.ne(raw.contract.shift())).cumsum()
    else:
        group = day.cumsum()
    grouped = raw.groupby(group, sort=False)
    assert grouped[["contract", "segment", "factor"]].nunique().eq(1).all().all()
    bars = grouped.agg(
        day=("day", "last"), start=("start", "first"), end=("end", "last"),
        contract=("contract", "first"), segment=("segment", "first"), factor=("factor", "first"),
        open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"),
        volume=("volume", "sum"), oi=("oi", "last"),
    )
    if frame in MULTIDAY:
        # A data hole can cut a candle midway. Do not anticipate that hole by
        # evaluating close-based exits on the prematurely truncated candle.
        expected_end = bars.day.map(period_by_day).map(end_by_period)
        ends_before_gap = bars.segment.ne(bars.segment.shift(-1))
        bars["confirm_close"] = ~ends_before_gap | bars.day.eq(expected_end)
    # Preserve NaN on the first child. It means the old contract quote needs recovery.
    bars["old_open"] = raw.loc[~group.duplicated(), "old_open"].to_numpy()
    children = [Child(*r) for r in raw[list(Child._fields)].itertuples(index=False, name=None)]
    execution = {start: children[idx[0]:idx[-1]+1]
                 for start, idx in zip(bars.start, grouped.indices.values())}
    assert sum(map(len, execution.values())) == len(raw)
    return bars.reset_index(drop=True), execution


def replay_period(bars, execution, cost, quotes, reverse=False):
    def first_bar_mae(position, bar, filled, previous):
        if not filled:
            return False
        order = position.order
        risk = round(order.side * (position.entry - order.stop), 2)
        assert risk > 0
        window = iter(execution[bar.start])
        child = next(c for c in window if c.start == position.time)
        prices = after_entry_prices(order.side, order.trigger, child, reverse)
        adverse = max(order.side * round(position.entry - p, 2) for p in prices)
        for child in window:
            price = child.low if order.side == 1 else child.high
            adverse = max(adverse, order.side * round(position.entry - price, 2))
        return adverse / risk >= .5

    fees = {key: float(cost[key]) for key in ("open", "close", "closetoday")}
    fees["byvolume"] = bool(cost.byvolume)
    early = first_bar_mae if execution is not None else EarlyExitPolicy(Rule("mae_r", ">=", .5, 1), reverse)
    t, e, _ = replay(bars, False, 1, early_exit=early, reverse_path=reverse,
                     tick=float(cost.tick), multiplier=float(cost.multiplier), fee_schedule=fees,
                     recovered_quotes=quotes, repeat_ema20=True, second_band=True,
                     entry_filter=v3a_entry, invalidate=True, execution_bars=execution)
    t["cost"] = t.fee + 2 * cost.tick * cost.multiplier
    return t, e


def summarize(t, daily, capital):
    net = float(t.net.sum())
    assert np.isclose(daily.iloc[-1], net, atol=.01)
    start, end = daily.index[0], daily.index[-1]
    years = (pd.Timestamp(str(end)) - pd.Timestamp(str(start))).days / 365.2425
    value = daily.to_numpy() + capital
    peak = np.maximum.accumulate(np.maximum(value, capital))
    loss = -t.net[t.net.lt(0)].sum()
    return dict(first_day=start, last_day=end, sessions=len(daily), trades=len(t), capital=capital,
                net=net, cagr=(value[-1]/capital)**(1/years)-1 if value[-1] > 0 else np.nan,
                max_dd=(peak-value).max(), dd_rate=((peak-value)/peak).max(),
                pf=t.net[t.net.gt(0)].sum()/loss if loss else np.nan,
                win_rate=t.net.gt(0).mean(), expectancy=t.net.mean(), big3=t.r_multiple.ge(3).sum(),
                net_cost_200=net-t.cost.sum(), early_exits=t.reason.eq("early_exit").sum())



def mark_each_day(raw, trades, cost):
    closes = raw.groupby("day", sort=False).tail(1).set_index("day")
    if trades.empty:
        return pd.Series(0.0, index=closes.index, name="equity")
    end = closes.end.to_numpy()
    realized_count = np.searchsorted(trades.exit_time.to_numpy(), end, side="right")
    cumulative = np.r_[0., trades.net.to_numpy(dtype=float).cumsum()]
    equity = cumulative[realized_count]
    ix = realized_count.clip(max=len(trades)-1)
    trade = trades.iloc[ix].reset_index(drop=True)
    holding = ((realized_count < len(trades)) & (trade.entry_time.to_numpy() <= end)
               & (trade.entry_day.to_numpy() <= closes.index.to_numpy()))
    assert np.all(trade.contract.to_numpy()[holding] == closes.contract.to_numpy()[holding])
    side = trade.side.map({"Long": 1, "Short": -1}).to_numpy()
    entry = trade.entry.to_numpy()
    fee = (float(cost.open) if cost.byvolume else
           np.round(float(cost.open) * entry * cost.multiplier, 2))
    floating = side * (closes.close.to_numpy() - entry) * cost.multiplier - fee
    equity[holding] += floating[holding]
    return pd.Series(equity, index=closes.index, name="equity")


def comparison_daily(raw, trades, equity, cost, frame):
    if frame in MULTIDAY:
        return mark_each_day(raw, trades, cost)
    return equity.groupby("day").equity.last()

def study(task):
    code, cost, frames, output = task
    raw = pd.read_parquet(DATA / "continuous" / f"{code}.parquet")
    quotes = {(r.contract, r.resume): r for r in pd.read_csv(DATA/"recovered.csv").itertuples()}
    calendar = None
    if any(frame in MULTIDAY for frame in frames):
        calendar = pd.read_csv(DATA/"metadata"/f"{code}.csv", usecols=["day"]).day
        assert calendar.is_monotonic_increasing and calendar.is_unique
    rows, annual, ledgers = [], [], {}
    for frame in frames:
        coarse, execution = aggregate(raw, frame, calendar)
        bars = prepare(raw_bars=coarse).assign(atr14=np.nan)
        t, e = replay_period(bars, execution, cost, quotes)
        daily = comparison_daily(raw, t, e, cost, frame)
        if code == "au":
            if frame == "5m":
                ref = pd.read_csv(DEST/"chase/au_R13_trades.csv")
                pd.testing.assert_frame_equal(t.drop(columns="cost"), ref, check_dtype=False,
                                              check_exact=False, atol=1e-7)
            alt, alt_e = replay_period(bars, execution, cost, quotes, reverse=True)
            alt_stat = summarize(alt, comparison_daily(raw, alt, alt_e, cost, frame), CAPITAL)
            t.to_csv(output/f"au_{frame}_trades.csv", index=False)
            market_equity = daily.reset_index() if frame in MULTIDAY else e
            market_equity.to_csv(output/f"au_{frame}_equity.csv", index=False)
        else:
            alt_stat = {}
        rows.append(dict(product=code, name=NAMES[code], frame=frame, bars=len(bars),
                         warmup_eligible=int(bars.age.ge(169).sum()),
                         first_eligible_day=bars.loc[bars.age.ge(169), "day"].min(),
                         alternate_path_net=alt_stat.get("net"),
                         **summarize(t, daily, CAPITAL)))
        ledgers[frame] = (t, daily)
        for year, part in t.groupby(t.exit_day // 10000):
            annual.append(dict(product=code, frame=frame, year=year, trades=len(part), net=part.net.sum()))
    print(code, flush=True)
    return rows, annual, ledgers


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--multi-day", action="store_true")
    mode = parser.parse_args()
    frames = ("1d", *MULTIDAY) if mode.multi_day else FRAMES
    output = OUTPUT/"multi_day" if mode.multi_day else OUTPUT
    output.mkdir(parents=True, exist_ok=True)
    schedule = pd.read_csv(OUT / "contract_costs.csv").set_index("product")
    rows, annual, books = [], [], []
    with ProcessPoolExecutor(4) as pool:
        for r, y, ledger in pool.map(study, ((code, cost, frames, output) for code, cost in schedule.iterrows())):
            rows.extend(r)
            annual.extend(y)
            books.append(ledger)
    for frame in frames:
        tables = [book[frame][0] for book in books]
        nonempty = [table for table in tables if not table.empty]
        t = pd.concat(nonempty, ignore_index=True) if nonempty else tables[0]
        daily = pd.concat([book[frame][1] for book in books], axis=1).sort_index().ffill().fillna(0).sum(axis=1)
        rows.append(dict(product="all", name="18品种组合", frame=frame,
                         **summarize(t, daily, CAPITAL*len(books))))
        for year, part in t.groupby(t.exit_day // 10000):
            annual.append(dict(product="all", frame=frame, year=year, trades=len(part), net=part.net.sum()))
    pd.DataFrame(annual).to_csv(output/"annual.csv", index=False, encoding="utf-8-sig")
    summary = pd.DataFrame(rows)
    summary.to_csv(output/"comparison.csv", index=False, encoding="utf-8-sig")
    print(summary[summary["product"].isin(["au", "all"])].round(4).to_string(index=False))


if __name__ == "__main__":
    main()
