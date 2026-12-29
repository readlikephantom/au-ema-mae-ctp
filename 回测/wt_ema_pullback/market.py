"""Read SHFE month contracts and build a causal, session-aware replay stream."""

from collections import defaultdict
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
import json
import math
import re
import struct
import sys

import lmdb

from strategy import TIMEFRAMES

WORKSPACE = Path(__file__).resolve().parents[2]
REFERENCE = WORKSPACE / "wondertrader-local/dist/wtpy/tools/ks2wtpy/references"
sys.path.insert(0, str(WORKSPACE / "pipelines"))
from minute_quality import bucket_map, night_date, trading_dates

EXCHANGE = b"SHFE".ljust(16, b"\0")
SOURCE_BAR = struct.Struct("<IIQ9d")
FRAME = struct.Struct("<qI4d")  # natural bar close, TradingDay, raw OHLC
TIME_OFFSET = 199000000000


def month_series(env):
    result = defaultdict(list)
    with env.begin() as txn, txn.cursor() as cursor:
        seek = EXCHANGE
        while cursor.set_range(seek):
            key, first = cursor.item()
            if not key.startswith(EXCHANGE):
                break
            prefix = key[:48]
            seek = prefix + b"\xff" * 4
            contract = prefix[16:].rstrip(b"\0").decode("ascii")
            match = re.fullmatch(r"([a-z]+)\d{4}", contract)
            if match:
                if not (cursor.prev() if cursor.set_range(seek) else cursor.last()):
                    raise ValueError(f"No last record for {contract}")
                if cursor.key()[:48] != prefix:
                    raise ValueError(f"Invalid LMDB series boundary for {contract}")
                result[match[1]].append(
                    (contract, SOURCE_BAR.unpack(first)[0], SOURCE_BAR.unpack(cursor.value())[0])
                )
    return result


@lru_cache(maxsize=None)
def signal_layout(product, day):
    mapping = bucket_map("SHFE", product, "kline_5m", day)
    night = night_date("SHFE", product, day)
    daytime = datetime.strptime(str(day), "%Y%m%d")
    layout = []
    for session, clock in set(mapping.values()):
        anchor = datetime.combine(night, datetime.min.time()) if session == "night" else daytime
        start = anchor + timedelta(hours=clock // 100, minutes=clock % 100)
        if session == "night" and clock < 600:
            start += timedelta(days=1)
        close = start + timedelta(minutes=5)
        # Each source bar is one signal bar. Group by local civil hour,
        # including the natural date after midnight and any session breaks.
        layout.append((int(start.strftime("%Y%m%d%H%M")), int(close.strftime("%Y%m%d%H%M")),
                       int(start.strftime("%Y%m%d%H00")), clock))
    return sorted(layout)


def session_layout(product, day):
    """Preserve the grouped source interface used by au_5m_gru.extract."""
    return [(start, bucket, [(clock, end)])
            for start, end, bucket, clock in signal_layout(product, day)]


def read_product(env, product, series, start, end):
    result = defaultdict(lambda: defaultdict(dict))
    with env.begin() as txn, txn.cursor() as cursor:
        for contract, first, last in series:
            if first > end or last < start:
                continue
            prefix = EXCHANGE + contract.encode().ljust(32, b"\0")
            begin = prefix + struct.pack(">I", (start - 19900000) * 10000)
            if not cursor.set_range(begin):
                continue
            for key, value in cursor:
                if key[:48] != prefix:
                    break
                day, _, time, o, h, low, close, _, _, volume, oi, _ = SOURCE_BAR.unpack(value)
                if day > end:
                    break
                if time // 10000 + 19900000 != day or struct.unpack(">I", key[48:])[0] != time:
                    raise ValueError(f"Invalid Ksta key/time for {contract}, {day}")
                if math.isfinite(o + h + low + close + volume + oi) and 0 < low <= min(o, close) <= max(o, close) <= h and volume >= 0 and oi >= 0:
                    result[day][contract][time % 10000] = (o, h, low, close, volume, oi)
    return result


def eligible_for_next_day(contract, day):
    return int(contract[-4:]) > day // 100 % 10000


def build_stream(env, product, series, warmup, start, end):
    days = trading_dates(warmup, end)
    after_end = datetime.strptime(str(end), "%Y%m%d") + timedelta(days=15)
    next_days = trading_dates(warmup, min(20261231, int(after_end.strftime("%Y%m%d"))))
    day_data = read_product(env, product, series, warmup, end)
    raw_days = sorted(day for day in day_data if day >= start)
    # The post-window date is for delivery-month eligibility only.
    next_day_lookup = dict(zip(next_days, next_days[1:]))
    active = None
    factor = 1.0
    missing_streak = 0
    restart = False
    used, missing, rolls, signals, events = [], [], [], [], []
    available_full_days = 0
    for day in days:
        layout = signal_layout(product, day)
        clocks = [clock for _, _, _, clock in layout]
        contracts = day_data.get(day, {})
        complete = {code: bars for code, bars in contracts.items()
                    if set(bars) == set(clocks) and any(bar[4] for bar in bars.values())}
        next_day = next_day_lookup.get(day, day)
        candidates = [code for code in complete
                      if eligible_for_next_day(code, next_day)
                      and (active is None or int(code[-4:]) >= int(active[-4:]))]
        chosen = max(candidates, key=lambda code: (
            complete[code][clocks[-1]][5], sum(row[4] for row in complete[code].values()),
            -int(code[-4:]),
        ), default=None)
        if complete and day >= start:
            available_full_days += 1
        if active not in complete:
            if day >= start:
                missing.append({"trading_day": day, "contract": active, "full_month_contracts": len(complete)})
            if active is None:
                active = chosen
            else:
                missing_streak += 1
                if chosen and (missing_streak >= 3 or not eligible_for_next_day(active, next_day)):
                    rolls.append({"decision_day": day, "outgoing": active, "incoming": chosen,
                                  "reason": "unmatched_data_gap"})
                    active, factor, restart = chosen, 1.0, True
            continue
        bars = complete[active]
        used.append(day)
        roll = bool(chosen and chosen != active and day != end)
        for index, (begin, close, bucket, clock) in enumerate(layout):
            prices = bars[clock][:4]
            events.append((close, day, *prices))
            signals.append([
                begin, close, day, bucket, active, factor,
                bool(roll and index == len(layout) - 1),
                bool(day >= start and eligible_for_next_day(active, day)),
                bool(missing_streak and index == 0),
                bool(restart and index == 0),
                *prices,
            ])
        if roll:
            new_factor = factor * bars[clocks[-1]][3] / complete[chosen][clocks[-1]][3]
            rolls.append({"decision_day": day, "outgoing": active, "incoming": chosen,
                          "old_factor": factor, "new_factor": new_factor, "reason": "matched_close"})
            active, factor = chosen, new_factor
        missing_streak, restart = 0, False
    trading = [day for day in used if day >= start]
    coverage = {
        "expected_days": sum(day >= start for day in days),
        "raw_month_days": len(raw_days), "has_complete_month_days": available_full_days,
        "replayed_days": len(trading), "first_replayed_day": min(trading, default=None),
        "last_replayed_day": max(trading, default=None), "missing_days": missing,
        "contract_rolls": len([row for row in rolls if row["decision_day"] >= start]),
    }
    return events, signals, rolls, coverage


def write_replay(folder, product, events, signals, rolls, coverage, settings):
    folder.mkdir(parents=True, exist_ok=False)
    target = folder / "storage/min5/SHFE"
    target.mkdir(parents=True)
    raw = product + "0001"
    prefix = EXCHANGE + raw.encode().ljust(32, b"\0")
    with (folder / "feed.bin").open("wb") as feed, lmdb.open(
        str(target), map_size=128 * 1024**2, lock=False
    ) as env, env.begin(write=True) as txn:
        for close, day, o, high, low, last in events:
            feed.write(FRAME.pack(close, day, o, high, low, last))
            key = prefix + struct.pack(">I", close - TIME_OFFSET)
            value = prefix + SOURCE_BAR.pack(day, 0, close, o, high, low, last, 0, 0, 0, 0, 0)
            if not txn.put(key, value, append=True, overwrite=False):
                raise ValueError(f"Non-increasing staged m5 data for {product}: {close}")
    manifest = {"product": product, "raw": raw, "bars5": len(events), **TIMEFRAMES,
                "settings": settings, "coverage": coverage, "rolls": rolls}
    (folder / "input.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with (folder / "signals.jsonl").open("w") as out:
        for row in signals:
            out.write(json.dumps(row, separators=(",", ":")) + "\n")
