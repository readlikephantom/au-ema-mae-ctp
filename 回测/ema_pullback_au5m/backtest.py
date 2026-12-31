"""Replay ema_pullback_strategy.pine on the local SHFE AU 5-minute main series."""
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
DATA = ROOT / "回测/shfe_ema_exit_ml/data/continuous/au.parquet"
TICK, MULTIPLIER = 0.02, 1000
OPEN_FEE, CLOSE_FEE, CLOSE_TODAY_FEE = 10, 10, 0
GROUPS = ["EMA20 first", "EMA60 second", "EMA60 later", "EMA144/169"]
REPEAT_EMA20 = "EMA20 later"


@dataclass
class Order:
    side: int
    group: str
    stage: int
    signal_end: int
    trigger: float
    stop: float
    hour_slope: float = np.nan


@dataclass
class Position:
    order: Order
    entry: float
    time: int
    day: int
    contract: str
    armed: bool = False


def confirmed_hour_slope(block, length):
    """One-hour bars anchored to each continuous trading session.

    Expose the new slope only at the closing 5-minute bar of each hour
    (including the shorter bars at session boundaries).
    """
    start = pd.to_datetime(block.start.astype(str), format="%Y%m%d%H%M")
    end = pd.to_datetime(block.end.astype(str), format="%Y%m%d%H%M")
    session_start = start.where(start.ne(end.shift())).ffill()
    bucket = session_start + (start - session_start).dt.floor("h")
    hourly_close = block.groupby(bucket, sort=False).tail(1).adj_close
    hourly_slope = hourly_close.ewm(span=length, adjust=False).mean().diff()
    return hourly_slope.reindex(block.index).ffill()


def prepare(hour_ema_length=20, data_path=DATA, *, raw_bars=None):
    bars = pd.read_parquet(data_path) if raw_bars is None else raw_bars.copy()
    assert bars.start.is_monotonic_increasing and bars.start.is_unique
    assert (bars.factor > 0).all()
    assert (bars.high >= bars[["open", "close", "low"]].max(axis=1)).all()
    assert (bars.low <= bars[["open", "close", "high"]].min(axis=1)).all()
    for col in ["open", "high", "low", "close"]:
        bars["adj_" + col] = bars[col] * bars.factor
    segments = []
    for _, block in bars.groupby("segment", sort=False):
        block = block.copy()
        for length in [20, 60, 144, 169]:
            block[f"ema{length}"] = block.adj_close.ewm(span=length, adjust=False).mean()
        block["hour_slope"] = confirmed_hour_slope(block, hour_ema_length)
        # Pine pivots are only known three bars after the pivot. Resolve ties
        # toward the latest occurrence within the seven-bar window.
        for col, name, compare_left, compare_right in [
            ("adj_low", "last_low", np.less_equal, np.less),
            ("adj_high", "last_high", np.greater_equal, np.greater),
        ]:
            series = block[col]
            valid = pd.Series(True, index=block.index)
            for offset in range(1, 4):
                valid &= compare_left(series, series.shift(offset))
                valid &= compare_right(series, series.shift(-offset))
            block[name] = series.where(valid).shift(3).ffill()
        block["age"] = np.arange(len(block)) + 1
        segments.append(block)
    return pd.concat(segments)


def stop_fill(side, stop, o, h, l):
    if side * (o - stop) <= 1e-8:
        return o
    if (side == 1 and l <= stop + 1e-8) or (side == -1 and h >= stop - 1e-8):
        return stop
    return None


def intrabar_path(o, h, l, c, reverse_path=False):
    high_first = h - o < o - l
    if reverse_path:
        high_first = not high_first
    return [o, h, l, c] if high_first else [o, l, h, c]


def entry_and_stop(order, o, h, l, c, reverse_path=False, invalidate=False):
    """Default TradingView-style OHLC path; return raw entry and subsequent stop."""
    if order.side * (o - order.trigger) >= -1e-8:
        return o, stop_fill(order.side, order.stop, o, h, l)
    path = intrabar_path(o, h, l, c, reverse_path)
    entry = None
    for end in path:
        if invalidate and entry is None and order.side*(end-order.stop) <= 1e-8:
            return None, None
        if entry is None and order.side * (end - order.trigger) >= -1e-8:
            entry = order.trigger
        elif entry is not None and order.side * (end - order.stop) <= 1e-8:
            return entry, order.stop
    return entry, None


def replay(bars, require_144, slip_ticks, hour_filter=False, early_exit=None,
           reverse_path=False, *, tick=TICK, multiplier=MULTIPLIER, fee_schedule=None,
           recovered_quotes=None, repeat_ema20=False, second_band=False,
           entry_filter=None, confirm_ema_exit=None, invalidate=False, fill_filter=None,
           execution_bars=None):
    """Keep the original stage restrictions for historical studies unless opted in."""
    trades = []
    curve = []
    cash = 0.0
    diagnostics = dict(slow_signals=0, slow_without_reclaim=0, slow_fills=0,
                       hour_blocked_signals=0)
    pos = pending = previous = None
    trend_before = entries = 0
    locked = False
    slip = tick * slip_ticks
    schedule = fee_schedule or dict(byvolume=True, open=OPEN_FEE, close=CLOSE_FEE,
                                    closetoday=CLOSE_TODAY_FEE)

    def fee(action, price):
        amount = schedule[action]
        return round(amount if schedule["byvolume"] else amount * price * multiplier, 2)

    def close_position(raw_price, stamp, day, reason):
        nonlocal pos, cash
        side = pos.order.side
        exit_price = round(raw_price - side * slip, 2)
        fees = round(fee("open", pos.entry) + fee("closetoday" if day == pos.day else "close", exit_price), 2)
        gross = round(side * (exit_price - pos.entry) * multiplier, 2)
        net = round(gross - fees, 2)
        risk = side * (pos.entry - pos.order.stop) * multiplier
        trades.append(dict(
            signal_end=pos.order.signal_end, entry_time=pos.time, exit_time=stamp,
            entry_day=pos.day, exit_day=day, contract=pos.contract,
            side="Long" if side == 1 else "Short", group=pos.order.group,
            stage=pos.order.stage, entry=pos.entry, exit=exit_price,
            signal_hour_slope=pos.order.hour_slope,
            stop=pos.order.stop, reason=reason, gross=gross, fee=fees,
            net=net, initial_risk=risk, r_multiple=net / risk,
        ))
        cash += net
        pos = None

    for bar in bars.itertuples(index=False):
        slices = (bar,) if execution_bars is None else execution_bars[bar.start]
        new_segment = previous is not None and bar.segment != previous.segment
        new_contract = previous is not None and bar.contract != previous.contract
        if new_segment or new_contract:
            if pos is not None:
                if np.isfinite(bar.old_open):
                    close_position(bar.old_open, bar.start, slices[0].day, "roll" if new_contract else "data_gap")
                else:
                    quote = (recovered_quotes or {}).get((pos.contract, bar.start))
                    if quote is None:
                        raise ValueError(f"Missing outgoing quote for {pos.contract} at {bar.start}")
                    close_position(quote.price, quote.stamp, quote.day, "data_gap")
                    curve.append((quote.stamp, quote.day, cash))
            pending = None
        if new_segment:
            trend_before = entries = 0
            locked = False
            previous = None

        filled = False
        for child in slices:
            if pos is not None:
                price = stop_fill(pos.order.side, pos.order.stop, child.open, child.high, child.low)
                if price is not None:
                    close_position(price, child.end, child.day, "stop")
                    break
            elif pending is not None:
                if execution_bars is not None and invalidate and pending.side * (child.open - pending.stop) <= 1e-8:
                    break
                raw_entry, raw_stop = entry_and_stop(pending, child.open, child.high, child.low,
                                                    child.close, reverse_path, invalidate)
                if raw_entry is None:
                    adverse = child.low if pending.side == 1 else child.high
                    if invalidate and pending.side * (adverse - pending.stop) <= 1e-8:
                        break
                    continue
                entry = round(raw_entry + pending.side * slip, 2)
                if fill_filter is not None and not fill_filter(pending, child, entry):
                    break
                pos = Position(pending, entry, child.start, child.day, child.contract)
                filled = True
                pending = None
                if pos.order.group == GROUPS[3]:
                    diagnostics["slow_fills"] += 1
                if raw_stop is not None:
                    close_position(raw_stop, child.end, child.day, "stop")
                    break
            else:
                break
        pending = None

        if not getattr(bar, "confirm_close", True):
            unrealized = 0.0 if pos is None else (
                pos.order.side * (bar.close - pos.entry) * multiplier - fee("open", pos.entry))
            curve.append((bar.end, bar.day, cash + unrealized))
            previous = bar
            continue

        m, b, k, z = bar.ema20, bar.ema60, bar.ema144, bar.ema169
        trend = 1 if m > b > k > z else -1 if m < b < k < z else 0
        if filled:
            entries += 1
        if trend != trend_before:
            entries = 0
            locked = False
        if trend and trend * (bar.adj_close - z) < 0:
            locked = True

        # Pine checks the position snapshot before the EMA close order fills.
        flat_at_close = pos is None
        if pos is not None:
            side = pos.order.side
            signed_distance = side * (bar.adj_close - m)
            if (pos.armed and signed_distance < 0 and
                    (confirm_ema_exit is None or confirm_ema_exit(pos, bar, previous))):
                close_position(bar.close, bar.end, bar.day, "ema20")
            elif signed_distance > 0:
                pos.armed = True
            if pos is not None and early_exit is not None and early_exit(pos, bar, filled, previous):
                close_position(bar.close, bar.end, bar.day, "early_exit")

        if flat_at_close and trend and not locked and previous is not None and bar.age >= 169:
            extreme = bar.adj_low if trend == 1 else bar.adj_high
            body = trend * (bar.adj_close - bar.adj_open) > 0
            touch20 = (trend * (previous.adj_close - previous.ema20) >= 0
                       and trend * (extreme - m) <= 0 and trend * (bar.adj_close - m) > 0)
            touch60 = (trend * (previous.adj_close - previous.ema60) >= 0
                       and trend * (extreme - b) <= 0 and trend * (bar.adj_close - b) > 0)
            base_band = (trend * (previous.adj_close - previous.ema144) >= 0
                    and trend * (extreme - k) <= 0 and trend * (bar.adj_close - z) >= 0
                    )
            reclaimed = trend * (bar.adj_close - k) > 0
            eligible_band = entries >= (1 if second_band else 2) and base_band
            band = eligible_band and (not require_144 or reclaimed)
            # Overlapping levels share one trigger and stop. Label the deepest valid level.
            group = None
            if entries == 0 and touch20:
                group = GROUPS[0]
            elif band:
                group = GROUPS[3]
            elif entries >= 1 and touch60:
                group = GROUPS[1] if entries == 1 else GROUPS[2]
            elif repeat_ema20 and entries >= 1 and touch20:
                group = REPEAT_EMA20
            pivot = bar.last_low if trend == 1 else bar.last_high
            if (group or eligible_band) and body and np.isfinite(pivot):
                # Convert the adjusted pivot back into the current contract and
                # round away from entry to an executable tick before placing SL.
                raw_pivot = pivot / bar.factor
                stop = (np.floor(raw_pivot / tick + 1e-7) - 1 if trend == 1
                        else np.ceil(raw_pivot / tick - 1e-7) + 1) * tick
                stop = round(stop, 2)
                if trend * (extreme / bar.factor - stop) > 0:
                    if eligible_band:
                        diagnostics["slow_signals"] += 1
                        if not reclaimed:
                            diagnostics["slow_without_reclaim"] += 1
                    if group and (entry_filter is None or entry_filter(bar, trend, entries, group)):
                        if hour_filter and not trend * bar.hour_slope > 0:
                            diagnostics["hour_blocked_signals"] += 1
                        else:
                            trigger = round(bar.high + tick if trend == 1 else bar.low - tick, 2)
                            pending = Order(trend, group, entries + 1, bar.end, trigger, stop, bar.hour_slope)

        unrealized = 0.0 if pos is None else (
            pos.order.side * (bar.close - pos.entry) * multiplier - fee("open", pos.entry))
        curve.append((bar.end, bar.day, cash + unrealized))
        trend_before = trend
        previous = bar

    if pos is not None:
        close_position(previous.close, previous.end, previous.day, "end")
        curve[-1] = (previous.end, previous.day, cash)
    trades = pd.DataFrame(trades, columns=[
        "signal_end", "entry_time", "exit_time", "entry_day", "exit_day", "contract",
        "side", "group", "stage", "entry", "exit", "signal_hour_slope", "stop",
        "reason", "gross", "fee", "net", "initial_risk", "r_multiple",
    ])
    equity = pd.DataFrame(curve, columns=["time", "day", "equity"])
    equity["drawdown"] = np.maximum(0, equity.equity.cummax().clip(lower=0) - equity.equity)
    assert abs(equity.equity.iloc[-1] - trades.net.sum()) < 1e-5
    return trades, equity, diagnostics


def metrics(trades):
    wins = trades.net > 0
    losses = trades.net < 0
    n = len(trades)
    return dict(
        trades=n, win_rate=wins.mean(), net=trades.net.sum(),
        avg_net=trades.net.mean(), avg_r=trades.r_multiple.mean(),
        stop_rate=trades.reason.eq("stop").mean(),
        profit_factor=trades.loc[wins, "net"].sum() / -trades.loc[losses, "net"].sum()
        if losses.any() else np.nan,
        fees=trades.fee.sum(),
    )


def main():
    bars = prepare()
    print(f"{len(bars):,} bars; {bars.day.nunique()} days; {bars.day.min()}–{bars.day.max()}")
    summaries, groups, annual = [], [], []
    curves = {}
    for slip_ticks in [1, 0]:
        for require_144 in [False, True]:
            mode = "strict" if require_144 else "baseline"
            trades, equity, diagnostics = replay(bars, require_144, slip_ticks)
            label = dict(mode=mode, slip_ticks=slip_ticks)
            summary = {**label, **metrics(trades), "max_drawdown": equity.drawdown.max(), **diagnostics}
            summaries.append(summary)
            for group in GROUPS:
                for side in ["Long", "Short", "Both"]:
                    subset = trades[trades.group.eq(group)]
                    if side != "Both":
                        subset = subset[subset.side.eq(side)]
                    groups.append({**label, "group": group, "side": side, **metrics(subset)})
            for year, subset in trades.groupby(trades.exit_day // 10000):
                annual.append({**label, "year": year, **metrics(subset)})
            if slip_ticks == 1:
                trades.to_csv(OUT / f"{mode}_trades.csv", index=False)
                equity.to_csv(OUT / f"{mode}_equity.csv", index=False)
                curves[mode] = equity
            print(summary, flush=True)
    pd.DataFrame(summaries).to_csv(OUT / "summary.csv", index=False)
    pd.DataFrame(groups).to_csv(OUT / "groups.csv", index=False)
    pd.DataFrame(annual).to_csv(OUT / "annual.csv", index=False)

    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, (ax, dd) = plt.subplots(2, 1, figsize=(12, 7), sharex=True,
                                 gridspec_kw={"height_ratios": [2, 1]})
    for mode, color in [("baseline", "#64748b"), ("strict", "#0d9488")]:
        daily = curves[mode].groupby("day").last()
        dates = pd.to_datetime(daily.index.astype(str), format="%Y%m%d")
        label = "Require EMA144" if mode == "strict" else "Original"
        ax.plot(dates, daily.equity / 1000, label=label, color=color, lw=1.5)
        dd.plot(dates, -daily.drawdown / 1000, color=color, lw=1.2)
    ax.axhline(0, color="#94a3b8", lw=.7)
    ax.set_title("SHFE AU 5-minute | 1 lot, 1 tick slippage per side", loc="left")
    ax.set_ylabel("Cumulative P&L (CNY thousands)")
    dd.set_ylabel("Drawdown (CNY thousands)")
    for axis in [ax, dd]:
        axis.grid(alpha=.18)
        axis.spines[["right", "top"]].set_visible(False)
    ax.legend(frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(OUT / "equity_comparison.png", dpi=170)
    plt.close(fig)


if __name__ == "__main__":
    main()
