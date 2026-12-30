"""Account identity and single-lot recovery checks."""
import math
import hashlib
import json



def account_key(settings):
    identity = [settings[k] for k in ("environment", "trade_front", "broker_id", "user_id")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def flat(positions):
    return all(positions.get(side, {}).get(field) == 0
               for side in ("long", "short") for field in ("prevol", "newvol"))


def matches(rows, side, overnight):
    age = "pre" if overnight else "new"
    return all(rows.get(k, {}).get(a+"vol") == int(side == d and a == age)
               for k,d in (("long",1),("short",-1)) for a in ("pre","new")) and (
               rows["long" if side == 1 else "short"].get(age+"avail") == 1)


def checkpoint(root, account, symbol, day, rows, strategy):
    """Only the last authorized run may supply a lot. Never search past a flat run."""
    if flat(rows):
        return None
    for f in sorted(root.glob("ema_*/events.jsonl"), reverse=True):
        plan = json.loads(f.with_name("plan.json").read_text())
        if plan.get("account_key") != account:
            continue
        with f.open() as stream:
            first = json.loads(next(stream))
        if not first.get("orders_enabled"):
            continue
        state = json.loads(f.with_name("health.json").read_text())
        p = state.get("position") or {}
        if (plan.get("strategy_id") != strategy or plan["symbol"] != symbol
                or not state.get("armed") or state.get("order") or plan["trading_day"] > day
                or not 0 < p.get("entry_day",0) <= plan["trading_day"]
                or not all(0 < p.get(k,0) < 1e6 for k in ("entry_price","stop"))
                or type(p.get("armed")) is not bool or not math.isfinite(p.get("adverse",float("nan")))
                or not p.get("entry_day") or p["side"] not in (1,-1)
                or not matches(rows,p["side"],p["entry_day"] < day)
                or p["side"]*(p["entry_price"]-p["stop"]) <= 0):
            break
        return dict(position=p, age="pre" if p["entry_day"] < day else "new",
                    exit_reason=state.get("exit_reason"), last_end=state["last_end"],
                    entries=state["entries"],trend=state["trend"],locked=state["locked"])
    raise ValueError("未找到与可用持仓一致的新版授权快照，请人工核对。")


def proof(day, raw, carry):
    p = carry and carry["position"]
    return dict(day=day,short=p and dict(instrument=raw,side=p["side"],
                entry_day=p["entry_day"],entry_price=p["entry_price"]))
