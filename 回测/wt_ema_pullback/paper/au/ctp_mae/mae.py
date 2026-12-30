"""5-minute AU signals. Only actual fills advance the entry count."""
from collections import deque
from math import floor, ceil


STRATEGY_ID = "au_mae_v3a"


def invalid_before_fill(signal, price):
    return signal["side"] * (price - signal["stop"]) <= 1e-8


class Model:
    def __init__(self, tick):
        self.tick = tick
        self.history = deque(maxlen=7)
        self.levels = {}
        self.trend = self.entries = self.age = 0
        self.locked = False
        self.pivot = {1: None, -1: None}
        self.position = None

    def opened(self, signal, price, bar_start):
        self.entries += 1
        self.position = dict(**signal, entry_price=price, entry_bar=bar_start,
                             armed=False, adverse=0)

    def mark(self, price):
        p = self.position
        if p is None:
            return
        move = p["side"] * (p["entry_price"] - price)
        p["adverse"] = max(p["adverse"], round(move / self.tick))
        if p["side"] * (price - p["stop"]) <= 0:
            return "stop"

    def close_bar(self, bar, allow=True):
        prev = self.levels
        last = self.history[-1].close if self.history else None
        self.age += 1
        self.history.append(bar)
        if len(self.history) == 7:
            for side in (1, -1):
                values = [x.low if side == 1 else -x.high for x in self.history]
                if values[3] <= min(values[:3]) and values[3] < min(values[4:]):
                    self.pivot[side] = side * values[3]
        c = bar.close
        self.levels = {n: (prev[n] + (c-prev[n])*2/(n+1) if prev else c)
                       for n in (20, 60, 144, 169)}
        a, b, k, z = self.levels.values()
        d = 1 if a > b > k > z else -1 if a < b < k < z else 0
        if d != self.trend:
            self.trend, self.entries, self.locked = d, 0, False
        if d*(c-z) < 0:
            self.locked = True
        p = self.position
        if p:
            distance = p["side"]*(c-a)
            if bar.start == p["entry_bar"]:
                p["first_adverse"] = p["adverse"]
            if p["armed"] and distance < 0:
                return "ema20"
            p["armed"] |= distance > 0
            risk = round(p["side"]*(p["entry_price"]-p["stop"])/self.tick)
            if bar.start == p["entry_bar"] and 2*p["adverse"] >= risk:
                return "early_exit"
            return
        if not allow or not d or self.locked or self.age < 169 or d*(c-bar.open) <= 0:
            return
        extreme = bar.low if d == 1 else bar.high
        def touch(n):
            return d*(last-prev[n]) >= 0 and d*(extreme-self.levels[n]) <= 0
        if self.entries and touch(144) and d*(c-z) >= 0:
            group = "EMA144/169"
        elif self.entries and touch(60) and d*(c-b) > 0:
            # V3-A skips the whole EMA60 setup, including overlapping EMA20 touches.
            if self.entries >= 2:
                return
            group = "EMA60 second"
        elif touch(20) and d*(c-a) > 0:
            group = "EMA20 later" if self.entries else "EMA20 first"
        else:
            return
        if self.pivot[d] is None:
            return
        # Live fixed-month bars use factor 1. Historical bars carry adjusted OHLC.
        units = self.pivot[d] / bar.factor / self.tick
        aligned = floor(units+1e-7) if d == 1 else ceil(units-1e-7)
        stop = round((aligned-d)*self.tick, 2)
        if d*(extreme/bar.factor-stop) <= 0:
            return
        trigger = round((bar.high if d == 1 else bar.low)/bar.factor+d*self.tick, 2)
        return dict(side=d, stage=self.entries+1, group=group, stop=stop,
                    trigger=trigger, signal_end=bar.end)
