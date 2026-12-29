"""Export fixed-month AU warm-up bars and the existing verified session grid."""

import argparse
import json
from pathlib import Path
import re
import sys

import lmdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from strategy import TIMEFRAMES
from market import REFERENCE, WORKSPACE, month_series, read_product, signal_layout, trading_dates


def prepare(args, supplement=None):
    if not re.fullmatch(r"au\d{4}", args.contract):
        raise ValueError("Provide a concrete month, for example au2702")
    if not args.start <= args.end <= args.calendar_through:
        raise ValueError("Invalid warm-up/session dates")
    days = trading_dates(args.start, args.calendar_through)
    with lmdb.open(str(args.database), readonly=True, lock=False, readahead=False) as env:
        series = [row for row in month_series(env)["au"] if row[0] == args.contract]
        if not series:
            raise ValueError(f"{args.contract} is absent from the source LMDB")
        data = read_product(env, "au", series, args.start, args.end)
    if supplement:
        for day in days:
            if series[0][2] < day <= args.end:
                data[day][args.contract] = supplement(day, args.contract)
    plan, warmup, skipped = [], [], []
    for day in days:
        layout = signal_layout("au", day)
        plan.extend([start, end, day, bucket] for start, end, bucket, _ in layout)
        if day > args.end:
            continue
        month = data.get(day, {}).get(args.contract, {})
        if set(month) != {clock for _, _, _, clock in layout}:
            skipped.append(day)
            continue
        for start, end, bucket, clock in layout:
            warmup.append([
                start, end, day, bucket, "SHFE.au." + args.contract[-4:],
                1, False, False, False, False, *month[clock][:4],
            ])
    if len(warmup) < 169 or len({bar[3] for bar in warmup}) < max(25, args.lookback):
        raise ValueError(f"Insufficient verified warm-up for {args.contract}: {len(warmup)} m5 bars")
    commodity = json.loads((REFERENCE / "wt_commodities_snapshot.json").read_text())["SHFE"]["au"]
    result = {
        "symbol": "SHFE.au." + args.contract[-4:], "raw_contract": args.contract,
        "source": str(args.database / "data.mdb"), "warmup_through": warmup[-1][1],
        "calendar_through": args.calendar_through, "warmup_skipped_days": skipped,
        "settings": {
            "tick": commodity["pricetick"], "multiplier": commodity["volscale"],
            "stop_lookback": args.lookback, "target_lookback": args.lookback,
            "pivot_strength": 3, "pullback_window": 5, "confirmation_wait": 1,
            "near_fraction": 0.001, "fee_bps": 1.0, "price_pad_ticks": 2,
            "entry_timeout_seconds": 4.0, "max_signal_delay_seconds": 15.0,
        },
        **TIMEFRAMES, "intervals": plan, "warmup": warmup,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, separators=(",", ":"))
        out.write("\n")
    print(f"{result['symbol']}: {len(warmup)} m5, {len(skipped)} omitted days; {args.output}")
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--contract", required=True)
    parser.add_argument("--start", type=int, required=True)
    parser.add_argument("--end", type=int, required=True)
    parser.add_argument("--calendar-through", type=int, default=20261231)
    parser.add_argument("--lookback", type=int, default=100)
    parser.add_argument("--database", type=Path, default=WORKSPACE / "wondertrader-local/data/min5/SHFE")
    prepare(parser.parse_args())
