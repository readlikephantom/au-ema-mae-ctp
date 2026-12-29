"""Single-session EMA runner for the configured SimNow route. Explicit launch modes only."""
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import signal
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT.parent), str(ROOT.parents[2])]
import preflight as ctp
import recovery
from risk_manager import RiskManager
import broker_orders
from recovery import flat
from mae import Model, STRATEGY_ID
from feed import BarBuilder, Quote, SHANGHAI, boundary
from strategy import price_tick, TIMEFRAMES, Bar, check_timeframes


check_route = ctp.check_route

def callbacks(base, symbol, events):
    class Strategy(base):
        def __init__(self):
            super().__init__(STRATEGY_ID)

        def on_init(self, context):
            context.stra_sub_ticks(symbol)

        def on_channel_ready(self, context):
            events.put(("channel_ready", context))

        def on_channel_lost(self, context):
            events.put(("channel_lost",))

        def on_tick(self, context, code, tick):
            if code == symbol:
                events.put(("tick", tick))

        def on_entrust(self, context, localid, code, success, msg, tag):
            if code == symbol:
                events.put(("on_entrust", localid, success, "" if success else "CTP rejected", tag))

        def on_order(self, context, localid, code, buy, total, left, price, cancelled, tag):
            if code == symbol:
                events.put(("on_order", localid, buy, total, left, price, cancelled, tag))

        def on_trade(self, context, localid, code, buy, qty, price, tag):
            if code == symbol:
                events.put(("on_trade", localid, buy, qty, price, tag))

    return Strategy()


class Session:
    def __init__(self, plan, out, armed):
        self.plan, self.out, self.armed = plan, out, armed
        self.symbol = plan["symbol"]
        self.cfg = plan["settings"]
        self.model = Model(self.cfg["tick"])
        for row in plan["warmup"]:
            self.model.close_bar(Bar(*row), False)
        self.risk = RiskManager(plan)
        self.bars = BarBuilder(self.symbol, plan["intervals"], plan["warmup_through"])
        self.context = self.pending = self.order = self.exit_reason = None
        self.completed = set()
        self.stopping = self.force = self.ready = False
        self.last_quote_time = None
        self.ticks = self.closed = self.count = 0
        self.wait_until = None
        self.log("started", symbol=self.symbol, orders_enabled=armed, strategy=STRATEGY_ID)

    def log(self, kind, **values):
        record = dict(kind=kind, at=datetime.now(SHANGHAI).isoformat(), **values)
        with (self.out/"events.jsonl").open("a") as f:
            print(json.dumps(record, ensure_ascii=False), file=f)
        if kind != "bar":
            print(kind, values, flush=True)
        self.save()

    def save(self):
        tmp = self.out/"health.tmp"
        p = self.model.position
        first_mae = None
        if p:
            risk_ticks = round(abs(p["entry_price"]-p["stop"])/self.cfg["tick"])
            adverse = p.get("first_adverse", p["adverse"])
            if risk_ticks:
                first_mae = adverse / risk_ticks
        ctp.write_json(tmp, dict(at=time.time(),tick=self.last_quote_time,armed=self.armed,
                                status="online" if self.ready else "starting",first_mae=first_mae,
                                position=self.model.position, order=self.order, pending=self.pending,
                                risk=self.risk.snapshot(), exit_reason=self.exit_reason,
                                entries=self.model.entries, trend=self.model.trend, locked=self.model.locked,
                                ticks=self.ticks, bars=self.closed))
        tmp.replace(self.out/"health.json")

    def stop(self, *_):
        self.force = self.stopping
        self.stopping = True
        self.pending = None
        print("停止新开仓，等待平仓。再次中断会停止本地保护，请人工接管。", flush=True)

    def aligned(self, snapshot):
        ok, rows = ctp.account_snapshot(snapshot, self.symbol, check_other_au=True)
        side = (self.model.position or {}).get("side", 0)
        if not ok or self.context.stra_get_position(self.symbol) != side or self.context.stra_get_undone(self.symbol) != 0:
            return False
        if not side:
            return flat(rows)
        return all(rows[key].get("prevol") == 0 and rows[key].get("newvol") == int(side == d)
                   and (side != d or rows[key].get("newavail") == 1)
                   for key,d in (("long",1),("short",-1)))

    def send(self, q, signal_data=None):
        if not self.armed or self.order:
            return
        entry = signal_data is not None
        p = self.model.position
        side = signal_data["side"] if entry else -p["side"]
        price = price_tick((q.ask if side == 1 else q.bid) +
                           side*self.cfg["price_pad_ticks"]*self.cfg["tick"], self.cfg["tick"])
        if entry:
            reason = self.risk.check(price, signal_data["stop"], side)
            if reason and self.risk.cfg["enforce"]:
                self.log("blocked", reason=reason)
                return
        if self.context.stra_get_position(self.symbol) != (0 if entry else -side) or self.context.stra_get_undone(self.symbol):
            raise ValueError("委托前仓位或挂单发生变化")
        self.count += 1
        tag = f"mae{self.count}"
        self.order = dict(tag=tag, buy=side==1, signal=signal_data, reason="entry" if entry else self.exit_reason,
                          submitted=time.monotonic(), bar=self.bars.current, price=price)
        self.log("request", **self.order)
        method = self.context.stra_buy if side == 1 else self.context.stra_sell
        ids = method(self.symbol, price, 1, tag, 0)
        if len(ids) != 1 or ids[0] <= 0:
            raise ValueError("委托编号异常")
        self.order["id"] = ids[0]
        self.save()

    def service(self):
        order = self.order
        if not order:
            return
        now = time.monotonic()
        timeout = self.cfg["entry_timeout_seconds"]
        if "cancel" in order:
            if now-order["cancel"] >= timeout:
                raise ValueError("撤单回报超时，请核查柜台")
        elif now-order["submitted"] >= timeout or (order["signal"] and (
                self.stopping or self.bars.current != order["bar"] or
                datetime.now(SHANGHAI) >= boundary(self.bars.plan[order["bar"]][1]))):
            order["cancel"] = now
            self.log("cancel", order_id=order["id"])
            if not self.context.stra_cancel(order["id"]):
                raise ValueError("撤单失败，请核查柜台")

    def report(self, action, oid, *args):
        if oid in self.completed and action != "on_trade":
            return
        o = self.order
        if not o or oid != o["id"] or (args[-1] and args[-1] != o["tag"]):
            raise ValueError("未知或重复的委托成交回报")
        if action == "on_entrust":
            if not args[0]:
                raise ValueError("CTP 拒单，请核对账户")
            return
        if args[0] != o["buy"] or args[1] != 1:
            raise ValueError("委托方向或数量不符")
        if action == "on_order":
            if args[4] and args[2] == 1:
                self.completed.add(oid)
                self.order = None
                self.wait_until = time.monotonic()+10
                self.log("cancelled", order_id=oid)
            return
        price = args[2]
        if not 0 < price < 1e6:
            raise ValueError("成交价无效")
        old = self.model.position
        self.completed.add(oid)
        self.order = None
        self.wait_until = time.monotonic()+10
        if o["signal"]:
            self.model.opened(o["signal"], price, self.bars.plan[o["bar"]][0])
            self.model.position.update(entry_at=datetime.now(SHANGHAI).isoformat(), entry_id=oid)
            if o["bar"] != self.bars.current or self.model.mark(price):
                self.exit_reason = "late_or_invalid_fill"
        else:
            self.model.position = self.exit_reason = None
            gross = round(old["side"]*(price-old["entry_price"])*self.cfg["multiplier"],2)
            with (self.out/"trades.jsonl").open("a") as f:
                print(json.dumps(dict(**old, exit_price=price, reason=o["reason"], gross=gross,
                                      symbol=self.symbol, exit_at=datetime.now(SHANGHAI).isoformat())),file=f)
        self.risk.fill(old, self.model.position, price)
        self.log("fill", order_id=oid, size=1, buy=o["buy"], price=price, reason=o["reason"])

    def tick(self, tick, snapshot):
        book = ctp.quote_sample(tick)
        if not self.context or not book or book["total_volume"] is None or not 0 < tick["price"] < 1e6:
            return
        stamp = datetime.fromisoformat(book["quote_time"])
        if not -2 <= (datetime.now(SHANGHAI)-stamp).total_seconds() <= 5:
            return
        if book["trading_day"] != self.plan["trading_day"]:
            raise ValueError("交易日变化，请核对持仓")
        q = Quote(stamp, book["trading_day"], tick["price"], book["bid"], book["ask"],
                  book["bid_size"], book["ask_size"], book["total_volume"])
        if not self.bars.accepts(q):
            return
        if not self.ready:
            if not self.aligned(snapshot):
                return
            self.ready = True
            self.log("connected", symbol=self.symbol)
        self.last_quote_time = stamp.timestamp()
        self.ticks += 1
        traded = self.bars.last_volume is not None and q.volume > self.bars.last_volume
        prior = self.bars.current
        closed = self.bars.update(q)
        if prior != self.bars.current:
            self.pending = None
        if closed:
            self.closed += 1
            result = self.model.close_bar(closed, not self.order and not self.stopping and not self.bars.gap)
            self.log("bar", end=closed.end, close=closed.close, levels=self.model.levels)
            if isinstance(result, dict):
                self.pending = result
                self.log("signal", **result)
            elif result:
                self.exit_reason = self.exit_reason or result
        p = self.model.position
        if p and traded:
            self.exit_reason = self.model.mark(q.last) or self.exit_reason
        trip = self.risk.trip
        self.risk.update(p, q.bid if p and p["side"] == 1 else q.ask)
        if not trip and self.risk.trip:
            self.log("risk_trip", reason=self.risk.trip)
        if self.order or not self.armed:
            return
        if not self.aligned(snapshot):
            if self.wait_until and time.monotonic() < self.wait_until:
                return
            raise ValueError("本地与柜台仓位或委托不一致，请人工接管")
        self.wait_until = None
        if self.exit_reason:
            self.send(q)
        elif self.pending and traded and not self.stopping and self.pending["side"]*(q.last-self.pending["trigger"]) >= 0:
            intent, self.pending = self.pending, None
            self.send(q, intent)

    def run(self, queue, snapshot, check):
        start = heartbeat = pulse = time.monotonic()
        end = boundary(self.plan["intervals"][-1][1])
        while not self.force and datetime.now(SHANGHAI) < end:
            try:
                action, *args = queue.get(timeout=.2)
            except Empty:
                action = None
            if action == "channel_ready":
                self.context = args[0]
            elif action == "channel_lost":
                raise ValueError("CTP 通道断开，请核对仿真持仓和挂单")
            elif action == "tick":
                self.tick(args[0], snapshot)
            elif action and self.armed:
                self.report(action, *args)
            self.service()
            if time.monotonic()-pulse >= 2:
                self.save()
                pulse=time.monotonic()
            elapsed = time.monotonic()-start
            if (check and elapsed >= 15) or (not self.ready and elapsed >= 90):
                break
            if self.stopping and not (self.model.position or self.order):
                break
            if time.monotonic()-heartbeat >= 30:
                heartbeat = time.monotonic()
                self.save()
                print(f"行情 {self.ticks}，完整 5 分钟 K 线 {self.closed}，持仓 {self.model.position}", flush=True)


def main():
    os.umask(0o077)
    out = Path("/results")
    settings = ctp.load_settings(Path("/input/ctp.local.json"))
    check_route(settings)
    plan = json.loads((out / "plan.json").read_text())
    check_timeframes(plan)
    RiskManager(plan)
    if plan.get("account_key") != recovery.account_key(settings):
        raise ValueError("预检账户与当前配置不一致。")
    carry = plan.get("recovery")
    symbol, raw, day = plan["symbol"], plan["raw_contract"], plan["trading_day"]
    if (not re.fullmatch(r"SHFE\.au\.\d{4}", symbol) or raw != "au" + symbol[-4:]
            or settings["contract"] not in ("auto", symbol) or int(raw[-4:]) <= day // 100 % 10000
            or plan["warmup"][-1][2] >= day or plan["intervals"][-1][2] != day):
        raise ValueError("合约或交易日不匹配")
    contracts = ctp.eligible_catalog({raw: plan["instrument"]}, datetime.now(SHANGHAI))
    mode = sys.argv[1] if len(sys.argv) == 2 else None
    if mode != "check" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("必须从终端手动启动")

    if mode not in ("observe","check","interactive") or plan["launch_mode"] != mode or carry or plan["strategy_id"] != STRATEGY_ID:
        raise ValueError("仅支持空仓启动新版 MAE 仿真")
    print(f"SimNow V3-A {day} {raw} 5分钟双向，每次1手。停止程序后本地保护失效，未平仓需人工接管。")
    armed = False
    if mode == "interactive":
        expected = f"SIM {raw}"
        answer = input(f"授权本次仿真开平仓输入 {expected}，直接回车只观察，q 退出 > ").strip()
        if answer and answer != expected:
            return 0
        armed = answer == expected
    print("已授权 SimNow 仿真委托" if armed else "仅观察，禁止委托。", flush=True)
    _, (base, engine_type, engine_class) = ctp.inspect_local(settings["trade_sdk"], settings["market_sdk"])
    result = broker_orders.invoke([sys.executable, str(ROOT/"broker_orders.py"), "--verify-auto"],
                                  proof=dict(day=day, short=None))
    ctp.write_json(out/"broker_recheck.json", result)
    if not (result.get("passed") and result.get("position_verified") and result["trading_day"] == day
            and not broker_orders.active_orders(result["orders"])):
        raise ValueError("柜台未确认空仓无挂单")
    folder = Path(tempfile.mkdtemp(prefix="mae-ctp-"))
    os.chdir(folder)
    session = Session(plan, out, armed)
    signal.signal(signal.SIGINT, session.stop)
    signal.signal(signal.SIGTERM, session.stop)
    queue = SimpleQueue()
    engine = ctp.start_engine(folder, settings, contracts, engine_type, engine_class, callbacks(base, symbol, queue))
    snapshot = folder/"generated"/"traders"/ctp.CTP_CHANNEL/"rtdata.json"
    ok = False
    try:
        session.run(queue, snapshot, mode == "check")
        ok = session.ready and not (session.model.position or session.order or session.force) and session.aligned(snapshot)
    finally:
        session.save()
        ctp.write_json(out/"summary.json", dict(passed=ok, symbol=symbol, armed=armed, ticks=session.ticks,
                       bars=session.closed, position=session.model.position, order=session.order))
        if not ok:
            print("仿真未正常结束，请手动核对仓位与挂单。本地保护已停止。", flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    status = 1
    try:
        status = main()
    except Exception as exc:
        print("策略停止。", str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
