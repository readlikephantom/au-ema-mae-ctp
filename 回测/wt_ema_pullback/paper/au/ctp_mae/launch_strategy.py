"""Build a new SimNow session from a live preflight and prior trading days."""
import argparse
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import time
import threading
import sys

HERE = Path(__file__).resolve().parent
RUNS = HERE / "runs"
CONFIG = HERE / "ctp.local.json"
if not CONFIG.exists():
    CONFIG = HERE.parent / "ctp" / "ctp.example.json"
WORKSPACE = HERE.parents[4]
sys.path[:0] = [str(HERE.parent), str(HERE.parents[2]), str(WORKSPACE / "pipelines")]
import preflight
from prepare_au import prepare
from mae import STRATEGY_ID
from market import trading_dates
from preflight import check_route
import recovery
import risk_manager
import broker_orders


def supplemental_bars(day, contract):
    from import_shfe_cffex_5m_hour1_day import (
        Minio, urllib3, load_credentials, get_object_bytes, parse_archive, assess_minutes,
    )
    from daily_update_shfe_cffex_5m_hour1_day import DEFAULT_CREDENTIALS

    obj = f"SHFE/au/L1/kline_5m/{day}.tar.gz"
    cache = RUNS / "history"
    try:
        client = None
        if not (cache / obj).is_file():
            client = Minio(os.environ["KS_MINIO_ENDPOINT"], *load_credentials(DEFAULT_CREDENTIALS), secure=False,
                           http_client=urllib3.PoolManager(timeout=urllib3.Timeout(connect=5, read=15), retries=1))
        data = get_object_bytes(client, "ks-data", obj, cache)
        rows, _, _ = parse_archive(data, "SHFE", "au", is_day=False)
        assess_minutes(rows, "SHFE", "au", "kline_5m", day)
        return {r.time: (r.open, r.high, r.low, r.close) for r in rows[contract]}
    except Exception as exc:
        raise ValueError(f"无法补齐 {contract} 在 {day} 的历史行情，请检查金仕达数据连接或更新本地库。"
                         f"（{type(exc).__name__}）") from None


def build_plan(report, settings, out, broker=None, *, mode="interactive"):
    if not (report.get("passed") and report.get("trade_channel_ready")
            and report.get("account_snapshot_received")):
        raise ValueError("未确认交易连接和账户快照，暂停启动。")
    if report.get("pending_volume") != 0 and not (broker and report.get("pending_volume") == 1):
        raise ValueError("目标合约存在挂单或未能核对挂单量，暂停启动。请在仿真终端核对。")
    symbol = report["target"]
    raw = "au" + symbol[-4:]
    day = report["au_top_of_book"]["trading_day"]
    today = datetime.strptime(str(day), "%Y%m%d")
    start = int((today - timedelta(days=130)).strftime("%Y%m%d"))
    days = list(trading_dates(start, day))
    if day > 20261231 or len(days) < 2 or days[-1] != day:
        raise ValueError("交易日超出已验证日历。")
    account = recovery.account_key(settings)
    if (report.get("pending_volume") != 0
            or not broker or not broker.get("passed") or broker["trading_day"] != day
            or broker_orders.active_orders(broker["orders"])):
        raise ValueError("柜台或委托状态异常，暂停启动。")
    carry = recovery.checkpoint(RUNS,account,symbol,day,report["au_positions"],STRATEGY_ID)
    if carry and carry["position"]:
        print("待核对原仓", symbol, carry["position"]["side"], carry["position"]["entry_price"],
              "保护在重新授权并收到有效行情后恢复。", flush=True)
    if settings["contract"] == "auto":
        path = preflight.catalog_path(RUNS, settings)
        catalog = preflight.cached_catalog(path, datetime.now(preflight.SHANGHAI), {})
        if report.get("catalog_cache_write_failed") or not catalog or raw not in catalog:
            raise ValueError("未找到本次预检对应的有效合约定义。")
    else:
        catalog = json.loads((preflight.REFERENCES / "wt_contracts_snapshot.json").read_text())["SHFE"]
    args = argparse.Namespace(contract=raw, start=start, end=days[-2], calendar_through=day,
                              database=WORKSPACE / "wondertrader-local/data/min5/SHFE",
                              lookback=100, output=out / "warmup.json")
    plan = prepare(args, supplement=supplemental_bars)
    if plan["warmup"][-1][2] != days[-2] or set(days[-26:-1]).intersection(plan["warmup_skipped_days"]):
        raise ValueError("最近 25 个完整交易日存在缺口，已停止启动。")
    plan.update(strategy_id=STRATEGY_ID, launch_mode=mode, instrument=catalog[raw], trading_day=day, account_key=account, recovery=carry)
    if carry and carry.get("model_v1"):
        import lmdb
        from market import signal_layout, read_product
        now = int(datetime.now(preflight.SHANGHAI).strftime("%Y%m%d%H%M"))
        missing = [(s,e,b,c) for s,e,b,c in signal_layout("au",day)
                   if carry["last_end"] < e <= now]
        plan["restart_bars"] = []
        if missing:
            with lmdb.open(str(args.database),readonly=True,lock=False,readahead=False) as env:
                prices = read_product(env,"au",[(raw,day,day)],day,day)[day][raw]
            if any(c not in prices for _,_,_,c in missing):
                try:
                    prices.update(supplemental_bars(day,raw))
                except ValueError:
                    pass
            for s,e,b,c in missing:
                if c not in prices:
                    break
                plan["restart_bars"].append([s,e,day,b,symbol,1,False,False,False,False,*prices[c][:4]])
    limits = risk_manager.validate(json.loads((HERE / "risk_limits.json").read_text()))
    execution = risk_manager.execution_limits(json.loads((HERE/"execution_limits.json").read_text()))
    plan["settings"].update(execution)
    print("仿真执行预算",execution,flush=True)
    plan["risk_limits"] = limits
    plan["risk_seed"] = risk_manager.restore(RUNS, plan)
    print("仿真风控参数", limits, "已触发", plan["risk_seed"].get("trip") or "无", flush=True)
    preflight.write_json(out / "plan.json", plan)
    print(f"合约 {symbol}，历史预热截至 {plan['warmup_through']}，仅运行交易日 {day}。", flush=True)


def launch_mode(argv):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    group = parser.add_mutually_exclusive_group()
    for flag, mode, help_text in (
        ("--manual", "interactive", "手动输入确认文本"),
        ("--observe", "observe", "持续观察，禁止报撤单"),
        ("--check", "check", "短时观察 15 秒，禁止报撤单"),
    ):
        group.add_argument(flag, action="store_const", const=mode, dest="mode", help=help_text)
    return parser.parse_args(argv).mode or "interactive"


def main():
    mode = launch_mode(sys.argv[1:])
    os.umask(0o077)
    settings = preflight.load_settings(CONFIG)
    check_route(settings)
    if mode != "check" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("请在终端中手动启动。")
    if mode in ("observe", "check"):
        print("【仅观察】不报单、不撤单、不执行本地止损。", flush=True)
    running = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True)
    if running.returncode:
        raise ValueError("请先启动 Docker Desktop。")
    if "wt-au-ema-simnow" in running.stdout.splitlines():
        raise ValueError("已有沪金仿真容器运行。两个策略共用交易互斥锁，不允许同时启动。")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    out = RUNS / f"ema_{stamp}"
    out.mkdir(parents=True)
    report = RUNS / f"preflight_{stamp}.json"
    print(f"沪金 EMA V3-A · SimNow 仿真。先运行无委托预检，登录可能确认仿真结算单。\n记录目录 {out}", flush=True)
    runner = ["bash", str(HERE / "run_preflight.sh")]
    result = subprocess.run([*runner, "connect", str(CONFIG), str(report), "120"], stdout=subprocess.DEVNULL)
    if result.returncode:
        reason = json.loads(report.read_text()).get("error") if report.exists() else None
        if reason and reason.startswith("No fresh SHFE catalog"):
            reason = "自动选月查询超时，未取得有效合约表。"
        raise ValueError(f"预检未通过。{reason or '请检查 Docker 与当前行情。'} 记录 {report.name}")
    data = json.loads(report.read_text())
    if data.get("catalog_source") == "cache":
        age = data["catalog_age_seconds"] / 3600
        print(f"本次使用 {age:.1f} 小时前的沪金合约定义缓存，"
              "主力月份使用本次实时行情重新选择。", flush=True)
    print("正在直接向 CTP 柜台查询当日沪金委托明细。", flush=True)
    broker = broker_orders.invoke([*runner, "orders", str(CONFIG)])
    preflight.write_json(out / "broker_orders.json", broker)
    print(f"柜台返回沪金当日委托 {len(broker['orders'])} 笔，有效挂单 "
          f"{len(broker_orders.active_orders(broker['orders']))} 笔。", flush=True)
    build_plan(data, settings, out, broker, mode=mode)
    # Only monitor the worker from the host. Never restart or authorize orders.
    done = threading.Event()
    def watchdog():
        start = time.time()
        while not done.wait(5):
            try:
                state = json.loads((out/"health.json").read_text())
                stale = time.time()-state["at"]>10
            except (OSError,ValueError,KeyError):
                stale = time.time()-start>90
            if stale:
                print("\a仿真心跳异常，请立即核对持仓及委托，本地保护可能失效。", flush=True)
    threading.Thread(target=watchdog,daemon=True).start()
    worker = subprocess.Popen([*runner,"strategy",str(CONFIG),str(out),mode])
    while True:
        try:
            status = worker.wait()
            break
        except KeyboardInterrupt:
            continue  # Foreground docker client also receives SIGINT.
    done.set()
    if status:
        sys.exit("\a策略异常或留仓结束。请核对柜台，本地保护已停止。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(str(exc))
