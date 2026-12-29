"""Market-data-only sidecar for the AU chart."""
import json
import os
import select
from pathlib import Path
import subprocess
import re

from preflight import load_settings

ROOT = Path(__file__).resolve().parent
WT = ROOT.parents[4] / "wondertrader-local"
WTPY = WT / "dist/wtpy"
RUNS = ROOT / "runs"
CHARTS = RUNS / "charts"


OLD = ROOT.parent / "ctp" / "runs"


def latest():
    for p in sorted(RUNS.glob("ema_*/plan.json"),reverse=True):
        if (p.parent / "events.jsonl").is_file():
            return p.parent
    # Before first launch only borrow 5-minute price history and the quote cache.
    for p in sorted(OLD.glob("ema_*/plan.json"), reverse=True):
        if (p.parent/"events.jsonl").is_file() and json.loads(p.read_text()).get("signal_minutes")==5:
            return p.parent
    raise ValueError("未找到行情，请先启动沪金 EMA 只观察。")


def tick_path(plan):
    if not re.fullmatch(r"SHFE\.au\.\d{4}",plan["symbol"]):
        raise ValueError("合约不匹配")
    return CHARTS / ("%s-%d.jsonl" % (plan["symbol"], int(plan["trading_day"])))


def launch(plan):
    local = ROOT/"ctp.local.json"
    cfg = load_settings(local if local.exists() else ROOT.parent/"ctp"/"ctp.example.json")
    if cfg["market_front"]!="tcp://182.254.243.31:30011" or cfg["broker_id"]!="9999":
        raise ValueError("行情窗口仅支持当前 SimNow 第一组仿真行情。")
    market = {"front":cfg["market_front"],"broker":cfg.get("market_broker_id") or cfg["broker_id"],
              "user":cfg.get("market_user_id") or cfg["user_id"],"pass":cfg.get("market_password") or cfg["password"]}
    mounts = [(ROOT/"market_only.py","/viewer.py"),(WTPY/"wtpy","/wt/wtpy"),
              (WTPY/"tools/ks2wtpy/references","/references"),(WTPY/"demos/hft_fut/logcfg.yaml","/logcfg.yaml"),
              (WT/"pyroot/usr/bin/python3.10","/usr/bin/python3.10"),(WT/"pyroot/usr/lib/python3.10","/usr/lib/python3.10"),
              (WT/"pyroot/lib/x86_64-linux-gnu","/opt/wt-libs"),(WT/".venv","/home/wondertrader/.venv")]
    command = ["docker","run","--rm","-i","--pull=never","--name","wt-au-mae-chart-feed","--platform","linux/amd64",
               "-e","LD_LIBRARY_PATH=/opt/wt-libs","-e","PYTHONDONTWRITEBYTECODE=1","-e","TZ=Asia/Shanghai"]
    for src, dst in mounts:
        command.extend(["-v",f"{src}:{dst}:ro"])
    command.extend(["ubuntu:22.04","/home/wondertrader/.venv/bin/python","/viewer.py"])
    p = subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    msg = dict(symbol=plan["symbol"],instrument=plan["instrument"],market=market)
    p.stdin.write((json.dumps(msg)+"\n").encode())
    p.stdin.flush()
    return p


def record(p, plan, stopped=lambda: False):
    """Record complete quote lines until the supervisor rotates the feed."""
    CHARTS.mkdir(exist_ok=True)
    buffer = b""
    with tick_path(plan).open("ab") as fp:
        while not stopped():
            if not select.select([p.stdout], [], [], 0.5)[0]:
                continue
            chunk = os.read(p.stdout.fileno(), 65536)
            if not chunk:
                return "ended"
            *lines, buffer = (buffer + chunk).split(b"\n")
            for line in lines:
                if not line.startswith(b"QUOTE "):
                    continue
                try:
                    tick = json.loads(line[6:])
                    if not isinstance(tick, list) or len(tick) < 2:
                        continue
                except ValueError:
                    continue
                if tick[1] != plan["trading_day"]:
                    return "day_changed"
                fp.write(line[6:] + b"\n")
            fp.flush()
    return "stopped"


def close(p):
    p.stdin.close()
    try:
        p.wait(timeout=4)
    except subprocess.TimeoutExpired:
        p.terminate()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
