"""An explicit local quote format and the backtest's AU session boundaries."""

from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
import math
from zoneinfo import ZoneInfo

from strategy import Bar

SHANGHAI = ZoneInfo("Asia/Shanghai")


def minute_key(when):
    return int(when.strftime("%Y%m%d%H%M"))


def boundary(value):
    return datetime.strptime(str(value), "%Y%m%d%H%M").replace(tzinfo=SHANGHAI)


@dataclass(frozen=True)
class Quote:
    when: datetime
    trading_day: int
    last: float
    bid: float
    ask: float
    bid_size: int
    ask_size: int
    volume: int

    @classmethod
    def from_row(cls, row, contract):
        if row["contract"] != contract:
            raise ValueError(f"Expected {contract}, received {row['contract']}")
        when = datetime.fromisoformat(row["timestamp"])
        when = when.replace(tzinfo=SHANGHAI) if when.tzinfo is None else when.astimezone(SHANGHAI)
        quote = cls(
            when, int(row["trading_day"]), float(row["last"]), float(row["bid"]), float(row["ask"]),
            int(row["bid_size"]), int(row["ask_size"]), int(row["volume"]),
        )
        if (not all(math.isfinite(value) for value in (quote.last, quote.bid, quote.ask))
            or quote.last <= 0 or min(quote.bid, quote.ask) < 0
            or (quote.bid > 0 and quote.ask > 0 and quote.bid > quote.ask) or
            min(quote.bid_size, quote.ask_size, quote.volume) < 0):
            raise ValueError(f"Invalid quote at {when.isoformat()}")
        return quote

    @property
    def executable(self):
        return 0 < self.bid <= self.ask and min(self.bid_size, self.ask_size) > 0


class BarBuilder:
    def __init__(self, contract, intervals, seed_end):
        self.contract = contract
        self.plan = [tuple(row) for row in intervals]
        self.starts = [row[0] for row in self.plan]
        self.current = None
        self.last_quote = None
        self.last_volume = None
        self.last_index = None
        self.seed_end = seed_end
        self.prices = None
        self.first = True
        self.gap = False

    def accepts(self, quote):
        key = minute_key(quote.when)
        index = bisect_right(self.starts, key) - 1
        if index >= 0:
            _, end, trading_day, _ = self.plan[index]
            return key < end and quote.trading_day == trading_day
        return False

    def update(self, quote):
        key = minute_key(quote.when)
        index = bisect_right(self.starts, key) - 1
        if self.last_quote is not None and quote.when < self.last_quote:
            raise ValueError("Quote timestamps went backwards")
        if not self.accepts(quote):
            raise ValueError(f"Quote outside the verified AU session: {quote.when.isoformat()}/{quote.trading_day}")
        start, _, day, _ = self.plan[index]
        if key < self.seed_end:
            raise ValueError("Quote overlaps the warm-up bars")
        if self.last_index is not None and self.plan[self.last_index][2] == day:
            change = quote.volume - self.last_volume
            if change < 0:
                raise ValueError(f"Cumulative volume decreased on trading day {day}")
        else:
            change = quote.volume if self.last_index is not None else 0
        closed = None
        if index != self.current:
            if self.current is not None and not self.first and self.prices is not None:
                begin, end, trade_day, bucket = self.plan[self.current]
                closed = Bar(begin, end, trade_day, bucket, self.contract, 1, False, True,
                             self.gap, False, *self.prices)
            self.gap = (self.current is None and start != self.seed_end) or (
                self.current is not None and (index != self.current + 1 or self.prices is None)
            )
            self.first = self.current is None
            self.current = index
            self.prices = None
        if change > 0:
            if self.prices is None:
                self.prices = [quote.last] * 4
            else:
                self.prices[1] = max(self.prices[1], quote.last)
                self.prices[2] = min(self.prices[2], quote.last)
                self.prices[3] = quote.last
        self.last_quote, self.last_volume, self.last_index = quote.when, quote.volume, index
        return closed
