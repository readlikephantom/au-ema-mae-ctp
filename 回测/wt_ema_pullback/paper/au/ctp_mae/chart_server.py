"""Read-only AU price viewer. Only the chart document and numeric snapshots are served."""
import json
from decimal import Decimal, ROUND_HALF_UP
import os
import re
import math
import sys
import time
import threading
import webbrowser
from urllib.parse import urlsplit,parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
import chart_feed as feed
from mae import STRATEGY_ID

TZ=ZoneInfo("Asia/Shanghai")
ADDR=("127.0.0.1",18763)
URL="http://%s:%d/" % ADDR


def read_state(path):
    try:
        return json.loads(path.read_text())
    except (OSError,ValueError):
        return {}


EXIT = {"ema20":"EMA20 离场","early_exit":"首根 MAE","stop":"结构止损",
        "late_or_invalid_fill":"异常成交保护","entry":"开仓"}
GROUP = {"EMA20 first":"首次 EMA20","EMA20 later":"后续 EMA20","EMA60 second":"第二次 EMA60",
         "EMA60 later":"后续 EMA60","EMA144/169":"EMA144–169"}


def quote_path(run, plan):
    path = feed.tick_path(plan)
    return feed.OLD/"charts"/path.name if run.parent == feed.OLD else path


def closed_trades(path, active):
    """One-lot directional round trips, scoped by the closing session."""
    plan_path = path.parent / "plan.json"
    if path.is_symlink() or path.parent.is_symlink() or plan_path.is_symlink():
        return
    plan = read_state(plan_path)
    if (not isinstance(plan, dict) or plan.get("symbol") != active["symbol"]
            or plan.get("strategy_id") != active.get("strategy_id") or not active.get("strategy_id") or not active.get("account_key") or plan.get("account_key") != active["account_key"]):
        return
    try:
        lines = path.read_text().splitlines()
        settings = plan["settings"]
        multiple, rate = (float(settings[k]) for k in ("multiplier", "fee_bps"))
        if not (0 < multiple < math.inf and 0 <= rate < math.inf):
            return
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return
    for line in lines:
        try:
            row = json.loads(line)
            if row["symbol"] != active["symbol"] or row["side"] not in (1,-1):
                continue
            start, end = (datetime.fromisoformat(row[k + "_at"]) for k in ("entry", "exit"))
            if not start.tzinfo or not end.tzinfo or end < start:
                continue
            entry, exit_price = (float(row[k + "_price"]) for k in ("entry", "exit"))
            if not (0 < entry < math.inf and 0 < exit_price < math.inf):
                continue
            # Normalize CTP floating point tick noise before rounding to fen.
            a, b = (Decimal(str(round(v, 8))) for v in (entry, exit_price))
            scale = Decimal(str(multiple))
            gross = (b - a) * scale * row["side"]
            fees = (a + b) * scale * Decimal(str(rate)) / 10000
            amounts = [float(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                       for v in (gross, fees, gross - fees)]
            reason = EXIT.get(row.get("reason"), "平仓")
            yield dict(start=start.isoformat(), end=end.isoformat(), side=row["side"], entry=entry, exit=exit_price,
                       group=GROUP.get(row.get("group"),"回踩"),stage=int(row["stage"]),
                       reason=reason, rate=rate, gross=amounts[0], fees=amounts[1], net=amounts[2])
        except (ValueError, TypeError, KeyError, OverflowError, ArithmeticError):
            continue


class Data:
    def __init__(self,run):
        self.run=run
        self.plan=read_state(run/"plan.json")
        self.path=quote_path(run,self.plan)
        self.lock=threading.Lock()
        self.offset=0
        self.ticks=[]
        self.latest_run=run
        self.restart_chart=False
        self.feed_generation=0
        self.last_visit=time.monotonic()
        self.status="等待行情"
        self.set_history(run, self.plan)

    def set_history(self, run, plan):
        self.run, self.plan = run, plan
        self.trade_cache = {}
        self.preview = run.parent == feed.OLD
        self.history=dict(session=run.name, version="V3-A" if plan.get("strategy_id")==STRATEGY_ID else ("预览" if self.preview else "历史版本"), signal_minutes=plan.get("signal_minutes", 15),
                          trend_minutes=plan.get("trend_minutes", 240), symbol=self.plan["symbol"],day=self.plan["trading_day"],
                          bars=[[r[0],r[3],*r[-4:]] for r in self.plan["warmup"]],
                          through=self.plan["warmup_through"])

    def ledger(self):
        records = {}
        for path in self.run.parent.glob("ema_*/trades.jsonl"):
            if not re.fullmatch(r"ema_[0-9_]+", path.parent.name):
                continue
            try:
                info = path.stat()
                key = (info.st_mtime_ns, info.st_size, (path.parent / "plan.json").stat().st_mtime_ns)
            except OSError:
                continue
            if path not in self.trade_cache or self.trade_cache[path][0] != key:
                self.trade_cache[path] = key, list(closed_trades(path, self.plan))
            for trade in self.trade_cache[path][1]:
                records[trade["start"], trade["end"]] = trade
        return sorted(records.values(), key=lambda r: datetime.fromisoformat(r["end"]), reverse=True)

    def update(self):
        if not self.path.exists():
            return
        with self.path.open("rb") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset+=len(line)
                try:
                    tick=json.loads(line)
                except ValueError:
                    continue
                if tick[1]==self.plan["trading_day"] and (not self.ticks or tick[0]>self.ticks[-1][0]):
                    self.ticks.append(tick)

    def follow_session(self):
        """Follow the latest strategy and rotate the market feed on day/contract changes."""
        latest = feed.latest()
        if latest == self.latest_run:
            return
        plan = read_state(latest / "plan.json")
        if not plan or not (latest / "events.jsonl").stat().st_size:
            return
        path = quote_path(latest, plan)
        if path != self.path:
            self.path = path
            self.offset = 0
            self.ticks = []
            self.feed_generation += 1
            self.status = "切换行情"
        self.latest_run = latest
        self.set_history(latest, plan)

    def history_snapshot(self):
        with self.lock:
            self.last_visit = time.monotonic()
            self.follow_session()
            return self.history

    def snapshot(self,n,session=None):
        with self.lock:
            self.last_visit=time.monotonic()
            self.follow_session()
            self.update()
            if (session is not None and session != self.run.name) or n<0 or n>len(self.ticks):
                n=0
            common=dict(session=self.run.name,start=n,ticks=self.ticks[n:],now=int(time.time()*1000),
                        status=self.status,preview=self.preview)
            if self.preview:
                return dict(**common,events=[],trades=[],health={})
            s=read_state(self.run/"health.json")
            pos=s.get("position") or {}
            health_source=s
            health={k:s[k] for k in ("at","status","tick","armed","alarm","exit_reason") if k in s}
            health["side"]=pos.get("side",0)
            risk = health_source.get("risk")
            if isinstance(risk, dict):
                health["risk"] = {k:risk[k] for k in ("entries","streak","realized","worst","trip","last",
                    "exposure","stop_loss","margin","daily","drawdown") if k in risk}
                limits = self.plan.get("risk_limits", {})
                health["risk"]["limits"] = {k:limits[k] for k in ("enforce","max_trade_loss","daily_loss",
                    "max_drawdown","loss_streak","daily_entries","min_reward_risk") if k in limits}
            events=[]
            entry=None
            with (self.run/"events.jsonl").open() as f:
                for line in f:
                    try:
                        e=json.loads(line)
                    except ValueError:
                        continue
                    if e.get("kind") in ("started","bar","fill","signal","blocked","connected","cancelled"):
                        events.append(dict(timestamp=e.get("at"),role=e.get("reason"),
                            **{k:e[k] for k in ("kind","orders_enabled","price","size","buy") if k in e}))
            summary=read_state(self.run/"summary.json")
            pending=s.get("pending") or {}
            order=s.get("order") or {}
            return dict(**common, health=health, ended=bool(summary), halted=summary.get("passed") is False,
                        side=pos.get("side",0),entry=pos.get("entry_price"),stop=pos.get("stop"),
                        trigger=pending.get("trigger"),group=GROUP.get((pos or pending).get("group")),
                        stage=(pos or pending).get("stage"),entries=s.get("entries",0),locked=s.get("locked"),
                        trend=s.get("trend",0),exit_armed=pos.get("armed"),mae=s.get("first_mae"),
                        order=EXIT.get(order.get("reason")),order_price=order.get("price"),
                        closed=s.get("bars",0),events=events,trades=self.ledger())


class Server(ThreadingHTTPServer):
    allow_reuse_address=True


class Page(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        if self.headers.get("Host")!=URL.split("/")[2]:
            self.send_error(403)
            return
        path=urlsplit(self.path)
        data=self.server.data
        try:
            if path.path=="/":
                body=(feed.ROOT/"chart.html").read_bytes()
            elif path.path=="/api/history":
                body=json.dumps(data.history_snapshot()).encode()
            elif path.path=="/api/live":
                query = parse_qs(path.query)
                start=int(query.get("since",["0"])[0])
                session=query.get("session",[None])[0]
                body=json.dumps(data.snapshot(start,session),allow_nan=False).encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type",("text/html" if path.path=="/" else "application/json")+"; charset=utf-8")
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Security-Policy","default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ValueError,BrokenPipeError,ConnectionResetError):
            return


def subscribe(data,done):
    # A second chart tab shares this reader. Never start a strategy or a trader.
    while not done.is_set():
        with data.lock:
            data.follow_session()
            generation, plan, path = data.feed_generation, data.plan, data.path
            preview = data.preview
        if preview:
            done.wait(2)
            continue

        def stopped():
            with data.lock:
                return done.is_set() or data.feed_generation != generation

        def status(message):
            with data.lock:
                if data.feed_generation == generation:
                    data.status = message

        p = None
        rollover = False
        try:
            if path.exists() and time.time()-path.stat().st_mtime<8:
                while time.time()-path.stat().st_mtime<8 and not stopped():
                    status("接收行情")
                    done.wait(2)
            if not stopped():
                status("连接行情")
                p=feed.launch(plan)
                status("等待报价")
                rollover = feed.record(p,plan,stopped) == "day_changed"
                status("等待下一交易日策略" if rollover else "行情连接已结束")
        except (ValueError,OSError):
            status("请检查 Docker 和行情配置")
        finally:
            if p:
                feed.close(p)
        if rollover:
            # A new trading day must have its own plan and file.
            while not stopped():
                with data.lock:
                    data.follow_session()
                done.wait(1)
        elif not stopped():
            done.wait(5)



def main():
    os.umask(0o077)
    browser="--no-open" not in sys.argv
    try:
        server=Server(ADDR,Page)
    except OSError:
        print("行情窗口已打开或本地端口已占用。",URL)
        if browser:
            webbrowser.open(URL)
        return
    data=server.data=Data(feed.latest())
    print(f"沪金行情图   {data.plan['symbol']}   {URL}\n只读行情 · Ctrl+C 关闭图表服务，不影响策略。",flush=True)
    done=threading.Event()
    thread=threading.Thread(target=subscribe,args=(data,done),daemon=True)
    thread.start()
    server.timeout=1
    if browser:
        webbrowser.open(URL)
    try:
        while time.monotonic()-data.last_visit<600:
            server.handle_request()
    except KeyboardInterrupt:
        pass
    finally:
        done.set()
        thread.join(timeout=7)
        server.server_close()


if __name__=="__main__":
    main()
