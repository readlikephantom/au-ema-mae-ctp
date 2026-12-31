"""Single-session EMA runner for the configured SimNow route. Explicit launch modes only."""
from dataclasses import astuple
from math import isfinite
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
from mae import Model, STRATEGY_ID, invalid_before_fill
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
        self.last_end = plan["warmup_through"]
        self.alarm = ""
        self.feed_stale = False
        self.boundary_closed = None
        carry = plan.get("recovery")
        self.resume_grid = None
        self.partial = None
        if carry and carry.get("model_v1"):
            saved = carry["model_v1"]
            m = self.model
            m.levels = {n:saved["levels"][str(n)] for n in (20,60,144,169)}
            m.history.clear()
            m.history.extend(Bar(*r) for r in saved["history"])
            m.pivot = {n:saved["pivot"][str(n)] for n in (1,-1)}
            m.age, m.trend, m.entries, m.locked = (saved[k] for k in ("age","trend","entries","locked"))
            m.position = dict(carry["position"]) if carry["position"] else None
            self.exit_reason = carry["exit_reason"]
            self.last_end = carry["last_end"]
            if not m.history or m.history[-1].end != self.last_end:
                raise ValueError("恢复快照与收盘水位不一致")
            grid = [r for r in plan["intervals"] if r[1] > self.last_end]
            if plan["intervals"][0][0] > self.last_end and self.last_end < plan["warmup"][0][0]:
                raise ValueError("恢复点早于可验证日历")
            source = {r[1]:r for r in plan["warmup"] + plan.get("restart_bars",[])}
            for start,end,day,bucket in grid:
                if end not in source:
                    break
                bar = Bar(*source[end])
                if ((bar.start,bar.day,bar.bucket,bar.contract) != (start,day,bucket,self.symbol)
                        or not all(isfinite(v) for v in (bar.open,bar.high,bar.low,bar.close))
                        or not 0 < bar.low <= min(bar.open,bar.close) <= max(bar.open,bar.close) <= bar.high):
                    raise ValueError("补齐行情无效")
                if m.position:
                    if start == m.position["entry_bar"]:
                        self.exit_reason = self.exit_reason or "restart_unverified_entry_bar"
                    else:
                        hit = m.mark(bar.low if m.position["side"] == 1 else bar.high)
                        self.exit_reason = self.exit_reason or hit
                outcome = m.close_bar(bar,False)
                self.exit_reason = self.exit_reason or outcome
                self.last_end = end
            self.resume_grid = [r[0] for r in grid if r[1] > self.last_end]
            self.bars.seed_end = self.last_end
            self.partial = saved.get("partial")
        elif carry:
            self.model.position = dict(carry["position"])
            if "first_adverse" not in self.model.position:
                self.alert("成交首根记录未完成，请人工核对，禁止新增仓位")
                self.stopping=True
            self.exit_reason = carry["exit_reason"]
            if self.last_end == carry["last_end"]:
                self.model.entries = carry["entries"]
                self.model.trend = carry["trend"]
                self.model.locked = carry["locked"]
            elif self.last_end < carry["last_end"]:
                self.alert("重启缺少当日K线，暂停新仓，请核对持仓")
                self.stopping = True
                self.last_end = carry["last_end"]
            else:
                # Missed close(s) require human reconciliation, never infer a fill.
                self.alert("跨日缺失收盘记录，暂停新仓，请人工核对原仓")
                self.stopping = True
        self.ticks = self.closed = self.count = 0
        self.wait_until = None
        self.log("started", symbol=self.symbol, orders_enabled=armed, strategy=STRATEGY_ID)

    def alert(self, message):
        if self.alarm != message:
            self.alarm = message
            print("\a风控告警",message,flush=True)

    def finish_boundary(self, now):
        # No following quote at a session break. Confirm the bar exactly once.
        i = self.bars.current
        if i is None or i == self.boundary_closed:
            return
        start,end,day,bucket = self.bars.plan[i]
        if i+1<len(self.bars.plan) and self.bars.plan[i+1][0]==end:
            return
        if now < boundary(end):
            return
        self.boundary_closed = i
        self.pending = None
        if self.resume_grid is None and self.bars.prices and not self.bars.first:
            self.on_close(Bar(start,end,day,bucket,self.symbol,1,False,True,
                              self.bars.gap,False,*self.bars.prices),False)
        if self.model.position or self.order:
            self.alert("休市持仓或挂单，请核对。待退出将在可交易时尝试。")
        self.save()

    def on_close(self, bar, allow):
        self.closed += 1
        self.last_end = bar.end
        result = self.model.close_bar(bar,allow)
        if isinstance(result,dict):
            self.pending = result
            self.log("signal", **result)
        elif result:
            self.exit_reason = self.exit_reason or result
        self.log("bar",end=bar.end,close=bar.close,levels=self.model.levels)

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
                                last_end=self.last_end,alarm=self.alarm,status="online" if self.ready else "starting",first_mae=first_mae,
                                position=self.model.position, order=self.order, pending=self.pending,
                                risk=self.risk.snapshot(), exit_reason=self.exit_reason,
                                model_v1=dict(partial=self.partial_snapshot(), levels=self.model.levels, pivot=self.model.pivot,
                                    history=[astuple(b) for b in self.model.history],age=self.model.age,
                                    trend=self.model.trend,entries=self.model.entries,locked=self.model.locked),
                                entries=self.model.entries, trend=self.model.trend, locked=self.model.locked,
                                ticks=self.ticks, bars=self.closed))
        tmp.replace(self.out/"health.json")

    def partial_snapshot(self):
        b = self.bars
        if self.resume_grid is not None:
            return self.partial
        if b.current is None or b.first or b.plan[b.current][1] <= self.last_end:
            return None
        return dict(start=b.plan[b.current][0], volume=b.last_volume, prices=b.prices,
                    gap=b.gap, stamp=b.last_quote.isoformat())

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
        return recovery.matches(rows,side,self.risk.overnight)

    def send(self, q, signal_data=None):
        if not self.armed or self.order:
            return
        entry = signal_data is not None
        p = self.model.position
        side = signal_data["side"] if entry else -p["side"]
        price = price_tick((q.ask if side == 1 else q.bid) +
                           side*self.cfg["price_pad_ticks"]*self.cfg["tick"], self.cfg["tick"])
        bounds = getattr(self,"limits",{})
        bound = bounds.get("upper" if side==1 else "lower")
        if bound:
            price = min(price,bound) if side==1 else max(price,bound)
        if entry:
            chase = round(side*(price-signal_data["trigger"])/self.cfg["tick"])
            if chase > self.cfg.get("max_chase_ticks",5):
                self.log("blocked",reason="入场限价偏离触发价过大")
                return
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

    def check_pre_stop(self, price):
        # Wait for the broker's cancellation acknowledgement. A racing fill
        # must still be booked, counted and protected.
        o = self.order
        signal = o.get("signal") if o else self.pending
        if not signal or not invalid_before_fill(signal, price):
            return
        self.pending = None
        if o:
            if o.get("invalidated"):
                return
            o["invalidated"] = True
        self.log("invalidated", reason="pre_stop", price=price, stop=signal["stop"])
        if o and "cancel" not in o:
            self.service()

    def service(self):
        order = self.order
        if not order:
            return
        now = time.monotonic()
        timeout = self.cfg["entry_timeout_seconds"]
        if "cancel" in order:
            if now-order["cancel"] >= timeout:
                raise ValueError("撤单回报超时，请核查柜台")
        elif order.get("invalidated") or now-order["submitted"] >= timeout or (order["signal"] and (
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
            self.model.position.update(entry_day=self.plan["intervals"][o["bar"]][2],entry_at=datetime.now(SHANGHAI).isoformat(), entry_id=oid)
            if o.get("invalidated") or o["bar"] != self.bars.current or self.model.mark(price):
                self.exit_reason = "late_or_invalid_fill"
        else:
            self.model.position = self.exit_reason = None
            self.alarm = ""
            gross = round(old["side"]*(price-old["entry_price"])*self.cfg["multiplier"],2)
            with (self.out/"trades.jsonl").open("a") as f:
                print(json.dumps(dict(**old, exit_price=price, reason=o["reason"], gross=gross,
                                      symbol=self.symbol, exit_at=datetime.now(SHANGHAI).isoformat())),file=f)
        self.risk.fill(old, self.model.position, price)
        self.log("fill", order_id=oid, size=1, buy=o["buy"], price=price, reason=o["reason"])

    def tick(self, tick, snapshot):
        book = ctp.quote_sample(tick, monitor=True)
        if not self.context or not book or not isinstance(book["total_volume"],(int,float)) or not 0 <= book["total_volume"] < 1e12 or not 0 < tick["price"] < 1e6:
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
        if self.boundary_closed is not None and stamp < boundary(self.bars.plan[self.boundary_closed][1]):
            return
        self.limits = {k:v for k in ("upper","lower") if isinstance((v:=tick.get(k+"_limit")),(float,int)) and 0<v<1e6}
        interrupted = self.feed_stale
        self.feed_stale = False
        if interrupted:
            self.pending = None
        if not self.ready:
            if not self.aligned(snapshot):
                if self.model.position:
                    self.exit_reason = self.model.mark(q.last) or self.exit_reason
                    self.alert("原仓核对中，本地平仓尚不可用")
                return
            self.ready = True
            self.log("connected", symbol=self.symbol)
        if q.executable and not self.stopping and not self.exit_reason:
            self.alarm = ""
        self.last_quote_time = stamp.timestamp()
        self.ticks += 1
        traded = self.bars.last_volume is not None and q.volume > self.bars.last_volume
        if self.resume_grid and self.partial:
            part = self.partial
            if (part["start"] == self.resume_grid[0]
                    and part["start"] == int(stamp.strftime("%Y%m%d%H%M")) // 5 * 5
                    and stamp >= datetime.fromisoformat(part["stamp"])
                    and 0 <= q.volume - part["volume"] <= 1):
                i = self.bars.starts.index(part["start"])
                self.bars.current = self.bars.last_index = i
                self.bars.last_quote = datetime.fromisoformat(part["stamp"])
                self.bars.last_volume = part["volume"]
                self.bars.prices = part["prices"]
                self.bars.first, self.bars.gap = False, part["gap"]
                self.resume_grid = None
                traded = q.volume > part["volume"]
        prior = self.bars.current
        closed = self.bars.update(q)
        if prior != self.bars.current:
            self.pending = None
        if self.resume_grid is not None:
            current_start = self.bars.plan[self.bars.current][0]
            expected = self.resume_grid[0] if self.resume_grid else None
            if prior is None and current_start == expected and stamp == boundary(current_start):
                self.bars.first = False
                self.bars.prices = [q.last] * 4
                self.resume_grid = None
            else:
                self.stopping = True
                self.alert("恢复行情存在缺口，暂停新仓；请补齐已收盘行情后重启")
        if self.resume_grid is None and closed and prior != self.boundary_closed:
            contiguous = self.bars.plan[self.bars.current][0] == closed.end
            self.on_close(closed, contiguous and not interrupted and not self.order and not self.stopping and not self.bars.gap)
        p = self.model.position
        if traded and not p:
            self.check_pre_stop(q.last)
        if p and (traded or (self.ticks == 1 and p.get("entry_day"))):
            old = p["adverse"]
            self.exit_reason = self.model.mark(q.last) or self.exit_reason
            if self.exit_reason or ("first_adverse" not in p and p["adverse"] != old):
                self.save()
        if not q.executable:
            self.alert("单边或无盘口，暂停开仓，检查退出状态")
            self.pending = None
            self.save()
        trip = self.risk.trip
        self.risk.update(p, q.bid if p and p["side"] == 1 else q.ask)
        if not trip and self.risk.trip:
            self.log("risk_trip", reason=self.risk.trip)
        if self.order and self.order.get("signal") and not q.executable and "cancel" not in self.order:
            self.order["submitted"] = 0
        if self.order or not self.armed:
            return
        if not self.aligned(snapshot):
            if self.wait_until and time.monotonic() < self.wait_until:
                return
            raise ValueError("本地与柜台仓位或委托不一致，请人工接管")
        self.wait_until = None
        if self.exit_reason:
            if not p or not (q.bid if p["side"]==1 else q.ask):
                self.alert("退出待执行，缺少对手方报价")
                self.save()
                return
            self.send(q)
        elif self.pending and traded and not self.stopping and self.pending["side"]*(q.last-self.pending["trigger"]) >= 0:
            intent, self.pending = self.pending, None
            i = self.bars.current
            grid = self.bars.plan
            if i+1 == len(grid) or grid[i][1] != grid[i+1][0]:
                self.log("blocked", reason="休市前最后一根禁止入场")
                return
            if round((q.ask-q.bid)/self.cfg["tick"]) > self.cfg.get("max_spread_ticks", 4):
                self.log("blocked",reason="价差超限")
                return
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
            if queue.empty():
                self.finish_boundary(datetime.now(SHANGHAI))
            if self.ready and time.time()-self.last_quote_time>10 and self.boundary_closed!=self.bars.current:
                self.pending = None
                self.feed_stale = True
                self.alert("行情超过10秒未更新，信号取消，请人工核对保护状态")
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

    if mode not in ("observe","check","interactive") or plan["launch_mode"] != mode or plan["strategy_id"] != STRATEGY_ID:
        raise ValueError("启动模式或版本错误")
    print(f"SimNow V3-A {day} {raw} 5分钟双向，每次1手。停止程序后本地保护失效，未平仓需人工接管。")
    if carry and carry["position"]:
        print("授权后接管",raw,carry["position"],"待退出",carry["exit_reason"],flush=True)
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
                                  proof=recovery.proof(day,raw,carry))
    ctp.write_json(out/"broker_recheck.json", result)
    if not (result.get("passed") and result.get("position_verified") and result["trading_day"] == day
            and not broker_orders.active_orders(result["orders"])):
        raise ValueError("柜台持仓或挂单不符")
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
        session.finish_boundary(datetime.now(SHANGHAI))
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
