"""Entry limits for one-lot simulated AU longs and shorts. No broker or exit operations."""
import json
import math


def validate(cfg):
    keys = ("max_trade_loss", "daily_loss", "max_drawdown", "loss_streak",
            "daily_entries")
    if not isinstance(cfg, dict) or set(cfg) != {*keys, "enforce"} or type(cfg["enforce"]) is not bool:
        raise ValueError("风控配置字段不完整或未知")
    for k in keys:
        v = cfg[k]
        if (type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                or (k in ("daily_entries", "loss_streak") and type(v) is not int)):
            raise ValueError("无效风控参数 " + k)
    return cfg


class RiskManager:
    def __init__(self, plan):
        self.cfg = validate(plan["risk_limits"])
        settings = plan["settings"]
        self.mult = settings["multiplier"]
        self.rate = settings["fee_bps"] / 10000
        self.pad = settings["tick"] * (settings["price_pad_ticks"] +
                                      settings.get("gap_reserve_ticks",0) +
                                      settings.get("slippage_ticks",0))
        self.instrument = plan.get("instrument") or {}
        self.previous = plan["warmup"][-1][-1]
        self.overnight = (plan.get("recovery") or {}).get("age") == "pre"
        seed = plan.get("risk_seed", {})
        self.entries = seed.get("entries", 0)
        self.streak = seed.get("streak", 0)
        self.realized = seed.get("realized", 0)
        self.peak = seed.get("peak", 0)
        self.worst = seed.get("worst", 0)
        self.trip = seed.get("trip", "")
        self.last = ""
        self.mark = None
        self.update((plan.get("recovery") or {}).get("position"), None)

    def pnl(self, entry, exit_price, side, overnight=False):
        basis = self.previous if overnight else entry
        fees = (exit_price + (0 if overnight else entry)) * self.rate
        return round(((exit_price - basis) * side - fees) * self.mult, 2)

    def fill(self, old, new, price):
        if new:
            self.entries += 1
            self.overnight = False
        else:
            entry = old["entry_price"]
            self.realized = round(self.realized + self.pnl(entry, price, old["side"], self.overnight), 2)
            self.streak = self.streak + 1 if self.pnl(entry, price, old["side"]) < 0 else 0
            self.overnight = False
        self.update(new, self.mark)

    def update(self, position, ask):
        self.mark = ask if ask and 0 < ask < 1_000_000 else None
        self.exposure = self.stop_loss = self.margin_used = 0
        floating = 0
        if position:
            entry = position["entry_price"]
            self.stop_loss = max(0, -self.pnl(entry, position["stop"] - position["side"] * self.pad, position["side"]))
            self.exposure = round(self.mark * self.mult, 2) if self.mark else None
            margin = self.instrument.get("longmarginratio" if position["side"] == 1 else "shortmarginratio")
            self.margin_used = (round(self.exposure * margin, 2)
                                if self.exposure and isinstance(margin, (float, int))
                                and 0 < margin <= 1 else None)
            floating = self.pnl(entry, self.mark, position["side"], self.overnight) if self.mark else None
        self.daily = self.drawdown = None
        if floating is not None:
            self.daily = round(self.realized + floating, 2)
            self.peak = max(self.peak, self.daily)
            self.drawdown = round(self.peak - self.daily, 2)
            self.worst = max(self.worst, self.drawdown)
        for hit, reason in (
            (self.daily is not None and self.daily <= -self.cfg["daily_loss"], "当日亏损达限"),
            (self.worst >= self.cfg["max_drawdown"], "日内回撤达限"),
            (self.streak >= self.cfg["loss_streak"], "连续亏损达限"),
            (self.entries >= self.cfg["daily_entries"], "开仓次数达限"),
        ):
            if hit and not self.trip:
                self.trip = reason

    def check(self, limit, stop, side):
        """Use the least favorable entry limit, padded stop, and estimated fees."""
        loss = -self.pnl(limit, stop - side * self.pad, side)
        self.last = ""
        for hit, reason in (
            (side * (limit - stop) <= 0 or loss <= 0, "开平仓价格异常"),
            (loss > self.cfg["max_trade_loss"], "单笔风险超限"),
            (self.realized - loss < -self.cfg["daily_loss"], "剩余日亏额度不足"),
            (self.peak - self.realized + loss > self.cfg["max_drawdown"], "剩余回撤额度不足"),
        ):
            if hit:
                self.last = reason
                break
        return self.trip or self.last

    def snapshot(self):
        return dict(entries=self.entries, streak=self.streak, realized=self.realized,
                    peak=self.peak, worst=self.worst, trip=self.trip, last=self.last,
                    exposure=self.exposure, stop_loss=self.stop_loss, margin=self.margin_used,
                    daily=self.daily, drawdown=self.drawdown, limits=self.cfg)


def restore(root, plan):
    """Replay today's authorized fills across AU contracts. Keep intraday latches."""
    seed = {}
    for path in sorted(root.glob("ema_*/events.jsonl")):
        folder = path.parent
        try:
            with path.open() as stream:
                first = json.loads(next(stream))
                if first.get("kind") != "started" or not first.get("orders_enabled"):
                    continue
                prior = json.loads((folder / "plan.json").read_text())
                if (prior["trading_day"] != plan["trading_day"]
                        or prior.get("account_key") != plan["account_key"]):
                    continue
                risk = RiskManager(dict(prior, risk_limits=plan["risk_limits"], risk_seed=seed))
                pos = (prior.get("recovery") or {}).get("position")
                for line in stream:
                    event = json.loads(line)
                    if event["kind"] == "risk_trip":
                        risk.trip = event["reason"]
                    if event["kind"] != "fill":
                        continue
                    if event["size"] != 1 or (pos and event["buy"] != (pos["side"] == -1)) or not 0 < event["price"] < 1e6:
                        raise ValueError("成交不一致")
                    new = None if pos else dict(entry_price=event["price"], stop=event["price"], side=1 if event["buy"] else -1)
                    risk.fill(pos, new, event["price"])
                    pos = new
                health = folder / "health.json"
                saved = json.loads(health.read_text()).get("risk", {}) if health.exists() else {}
                risk.peak = max(risk.peak, saved.get("peak", 0))
                risk.worst = max(risk.worst, saved.get("worst", 0))
                risk.trip = risk.trip or saved.get("trip", "")
                seed = risk.snapshot()
        except (OSError, KeyError, TypeError, ValueError, AttributeError, StopIteration, IndexError):
            return dict(seed, trip="历史风控记录异常，需核对")
    return seed


def execution_limits(cfg):
    keys = {"fee_bps","max_spread_ticks","max_chase_ticks","gap_reserve_ticks","slippage_ticks"}
    if set(cfg)!=keys or any(type(v) not in (int,float) or not math.isfinite(v)
                            or v<=0 or (k!="fee_bps" and int(v)!=v) for k,v in cfg.items()):
        raise ValueError("执行风险参数缺失或无效")
    return cfg
