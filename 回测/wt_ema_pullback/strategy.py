"""1H / 5-minute pullback signal and TradingView-style historical execution."""

from collections import deque
from dataclasses import dataclass
import math


TIMEFRAMES = {"signal_minutes": 5, "trend_minutes": 60}


def check_timeframes(plan):
    if any(plan.get(key) != value for key, value in TIMEFRAMES.items()):
        raise ValueError("请重新生成 1 小时 / 5 分钟计划，旧周期数据不可混用。")


TRADE_FIELDS = [
    "contract", "signal_time", "entry_day", "entry_time", "entry_price", "stop",
    "target", "stop_source_time", "target_source", "target_source_time",
    "planned_r", "exit_day", "exit_time", "exit_phase", "exit_price", "exit_reason",
    "actual_r", "gross_pnl", "fees", "net_pnl",
]


@dataclass(frozen=True)
class Bar:
    start: int
    end: int
    day: int
    bucket: int
    contract: str
    factor: float
    roll_after: bool
    can_enter: bool
    gap_before: bool
    restart: bool
    open: float
    high: float
    low: float
    close: float


def ema(value, previous, length):
    return value if previous is None else previous + (value - previous) * 2 / (length + 1)


def price_tick(price, tick):
    return round(math.floor(price / tick + 0.5 + 1e-9) * tick, 10)


def stop_or_target(bar, stop, target):
    if bar.open >= stop:
        return bar.open, "stop_gap"
    if bar.open <= target:
        return bar.open, "target_gap"
    stop_hit = bar.high >= stop
    target_hit = bar.low <= target
    if stop_hit and target_hit:
        if bar.high - bar.open <= bar.open - bar.low:
            return stop, "stop_both"
        return target, "target_both"
    if stop_hit:
        return stop, "stop"
    if target_hit:
        return target, "target"
    return None


class Pullback:
    def __init__(self, settings):
        self.s = settings
        self.ema144 = self.ema169 = self.ema20 = self.prior20 = self.previous_close = None
        self.bucket = self.high = self.low = self.close = self.low_time = None
        self.bar_number = -1
        self.closed_1h = -1
        self.swings = deque()
        self.pivot_window = deque(maxlen=2 * settings["pivot_strength"] + 1)
        self.reset()

    def reset(self):
        self.pullback = self.test = None

    def confirm_bucket(self):
        self.closed_1h += 1
        self.prior20, self.ema20 = self.ema20, ema(self.close, self.ema20, 20)
        self.pivot_window.append((self.closed_1h, self.bucket, self.high, self.low))
        if len(self.pivot_window) == self.pivot_window.maxlen:
            wing = self.s["pivot_strength"]
            bars = list(self.pivot_window)
            index, time, high, low = bars[wing]
            left, right = bars[:wing], bars[wing + 1:]
            top = all(high >= r[2] for r in left) and all(high > r[2] for r in right)
            bottom = all(low <= r[3] for r in left) and all(low < r[3] for r in right)
            if top or bottom:
                self.swings.appendleft((index, time, high if top else None, low if bottom else None))
        lookback = max(self.s["stop_lookback"], self.s["target_lookback"])
        while self.swings and self.closed_1h - self.swings[-1][0] + 1 > lookback:
            self.swings.pop()

    def on_bar(self, bar, may_enter):
        self.bar_number += 1
        close, high, low, open_ = (p * bar.factor for p in (bar.close, bar.high, bar.low, bar.open))
        if self.bucket != bar.bucket:
            if self.bucket is not None:
                self.confirm_bucket()
            self.bucket, self.high, self.low, self.low_time = bar.bucket, high, low, bar.start
        self.high = max(self.high, high)
        if low < self.low:
            self.low, self.low_time = low, bar.start
        self.close = close
        prior144, prior169, prior_close = self.ema144, self.ema169, self.previous_close
        self.ema144 = ema(close, prior144, 144)
        self.ema169 = ema(close, prior169, 169)
        self.previous_close = close
        if not may_enter or self.bar_number < 168 or self.prior20 is None or self.ema20 >= self.prior20:
            self.reset()
            return None
        index = self.bar_number
        if prior_close < prior144 and low <= self.ema144 <= high:
            self.pullback = index
        if self.pullback is None or index - self.pullback >= self.s["pullback_window"]:
            return None
        tolerance = self.s["near_fraction"]
        if (low <= self.ema169 <= high or
            self.ema169 - abs(self.ema169) * tolerance <= high < self.ema169 or
            (prior_close >= prior169 and close < self.ema169)):
            self.test = index
        if (self.test is None or self.test < self.pullback or
            index - self.test > self.s["confirmation_wait"] or close >= min(open_, self.ema169)):
            return None

        stop, stop_time, target, target_time = None, None, None, None
        for center, time, top, bottom in self.swings:
            age = self.closed_1h - center + 1
            if (age <= self.s["stop_lookback"] and top is not None and top > close
                    and (stop is None or top > stop)):
                stop, stop_time = top, time
            if (age <= self.s["target_lookback"] and bottom is not None and bottom < close
                    and (target is None or bottom < target)):
                target, target_time = bottom, time
        source = "swing1h"
        if self.low < close and (target is None or self.low < target):
            target, target_time, source = self.low, self.low_time, "current1h"
        if stop is None or target is None:
            return None
        tick = self.s["tick"]
        stop = price_tick(stop / bar.factor + tick, tick)
        target = price_tick(target / bar.factor, tick)
        if not target < bar.close < stop:
            return None
        self.reset()
        return stop, target, stop_time, source, target_time


class Backtest:
    def __init__(self, settings):
        self.settings = settings
        self.signal = Pullback(settings)
        self.position = None
        self.trades = []
        self.unresolved = []
        self.daily = {}
        self.net = self.peak = self.max_drawdown = 0.0
        self.slip = settings["tick"] * settings["slippage_ticks"]
        self.multiplier = settings["multiplier"]
        self.fee_rate = settings["fee_bps"] / 10000

    def close(self, bar, fill, reason):
        trade = self.position
        if bar.contract != trade["contract"]:
            raise ValueError("A simulated position crossed a contract roll")
        price = price_tick(fill + (0 if reason.startswith("target") else self.slip), self.settings["tick"])
        gross = (trade["entry_price"] - price) * self.multiplier
        fees = (trade["entry_price"] + price) * self.multiplier * self.fee_rate
        risk = trade["stop"] - trade["entry_price"]
        net = gross - fees
        self.net += net
        opens_bar = reason.endswith("_gap")
        phase = "open" if opens_bar else "close" if reason == "roll" else "intrabar"
        trade.update(exit_day=bar.day, exit_time=bar.start if opens_bar else bar.end,
                     exit_phase=phase, exit_price=price, exit_reason=reason,
                     actual_r=(trade["entry_price"] - price) / risk, gross_pnl=gross, fees=fees, net_pnl=net)
        self.trades.append(trade)
        self.position = None

    def on_bar(self, bar):
        if bar.restart:
            if self.position:
                self.unresolved.append(dict(self.position, observed_until=bar.end,
                                            reason="outgoing_contract_unobservable"))
                self.position = None
            self.signal = Pullback(self.settings)
        if bar.gap_before:
            self.signal.reset()
        if self.position:
            if bar.gap_before:
                result = bar.open, "source_gap"
            else:
                result = stop_or_target(bar, self.position["stop"], self.position["target"])
            if result:
                self.close(bar, *result)
            elif bar.roll_after:
                self.close(bar, bar.close, "roll")
        intent = self.signal.on_bar(bar, self.position is None and bar.can_enter and not bar.roll_after)
        if intent:
            stop, target, stop_time, source, target_time = intent
            price = price_tick(bar.close - self.slip, self.settings["tick"])
            self.position = dict(
                contract=bar.contract, signal_time=bar.end, entry_day=bar.day, entry_time=bar.end,
                entry_price=price, stop=stop, target=target, stop_source_time=stop_time,
                target_source=source, target_source_time=target_time,
                planned_r=(price - target) / (stop - price) if price > target else None,
            )
        if bar.can_enter or bar.day >= self.settings["start"]:
            mark = 0.0
            if self.position:
                mark = ((self.position["entry_price"] - bar.close)
                        - self.position["entry_price"] * self.fee_rate) * self.multiplier
            value = self.net + mark
            self.peak = max(self.peak, value)
            self.max_drawdown = max(self.max_drawdown, self.peak - value)
            self.daily[bar.day] = (self.net, mark, value)

    def summary(self):
        trades = self.trades
        wins = sum(trade["net_pnl"] > 0 for trade in trades)
        positive = sum(max(trade["net_pnl"], 0) for trade in trades)
        negative = sum(max(-trade["net_pnl"], 0) for trade in trades)
        return {
            "closed_trades": len(trades), "wins": wins, "win_rate": wins / len(trades) if trades else None,
            "gross_pnl": sum(trade["gross_pnl"] for trade in trades),
            "fees": sum(trade["fees"] for trade in trades), "net_pnl": self.net,
            "profit_factor": positive / negative if negative else None,
            "actual_r_mean": sum(trade["actual_r"] for trade in trades) / len(trades) if trades else None,
            "max_drawdown": self.max_drawdown, "open_positions": int(self.position is not None),
            "unresolved_positions": len(self.unresolved),
            "open_mark": list(self.daily.values())[-1][1] if self.daily else 0,
        }
