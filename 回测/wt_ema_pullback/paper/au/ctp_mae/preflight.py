"""Check the installed CTP stack or inspect an explicitly configured simulation account."""

import argparse
import ctypes
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


WORKSPACE = Path(__file__).resolve().parents[5]
WTPY = WORKSPACE / "wondertrader-local/dist/wtpy"
WRAPPER = WTPY / "wtpy/wrapper/linux"
REFERENCES = WTPY / "tools/ks2wtpy/references"
CTP_CHANNEL = "au_ctp_sim"
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_TRADE_SDK = "thosttraderapi_se"
DEFAULT_MARKET_SDK = "thostmduserapi_se"


class ConfigError(ValueError):
    pass


def check_route(cfg):
    expected = dict(environment="simulation", broker_id="9999", app_id="simnow_client_test",
                    trade_front="tcp://182.254.243.31:30001", market_front="tcp://182.254.243.31:30011",
                    trade_sdk=DEFAULT_TRADE_SDK, market_sdk=DEFAULT_MARKET_SDK)
    if any(cfg.get(k) != v for k, v in expected.items()):
        raise ValueError("该策略只接受已核对的 SimNow 第一组仿真前置、经纪商和 SDK。")


def load_settings(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError("Unable to read the private CTP config JSON") from exc
    if not isinstance(data, dict) or data.get("environment") != "simulation":
        raise ConfigError("Set environment to simulation after confirming both fronts with the provider")
    fields = ("trade_front", "market_front", "broker_id", "user_id", "password")
    for key in fields:
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ConfigError(f"Missing or invalid field: {key}")
    data["contract"] = data.get("contract") or "auto"
    if not isinstance(data["contract"], str) or (
        data["contract"] != "auto" and not re.fullmatch(r"SHFE\.au\.\d{4}", data["contract"])
    ):
        raise ConfigError("Set contract to auto or an exact SHFE.au.YYMM month")
    for key in ("trade_front", "market_front"):
        value = data[key].strip()
        try:
            front = urlsplit(value if "://" in value else "tcp://" + value)
            host = front.hostname
            valid = (
                front.scheme == "tcp" and host and not any(char.isspace() for char in host) and front.port
                and not (front.username or front.password or front.path or front.query or front.fragment)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError(f"Set {key} to the provider's host:port or tcp://host:port")
        data[key] = "tcp://" + front.netloc
    for key in ("broker_id", "user_id", "market_broker_id", "market_user_id"):
        value = data.get(key, "")
        if not isinstance(value, str) or (value and not re.fullmatch(r"[A-Za-z0-9_.-]+", value)):
            raise ConfigError(f"Invalid identifier in {key}")
    for key in ("app_id", "auth_code", "market_password"):
        if not isinstance(data.get(key, ""), str):
            raise ConfigError(f"Invalid value in {key}")
    if bool(data.get("app_id")) != bool(data.get("auth_code")):
        raise ConfigError("Supply both app_id and auth_code if the front requires authentication")
    for key, default in (("trade_sdk", DEFAULT_TRADE_SDK), ("market_sdk", DEFAULT_MARKET_SDK)):
        data[key] = data.get(key) or default
        if not isinstance(data[key], str) or not re.fullmatch(r"[A-Za-z0-9_]+", data[key]):
            raise ConfigError(f"Set {key} to a library basename without its .so extension")
    return data


def inspect_local(trade_sdk, market_sdk):
    plugins = [
        ("traders", "libTraderCTP.so", "createTrader", trade_sdk,
         "_ZN19CThostFtdcTraderApi19CreateFtdcTraderApiEPKc", "_ZN19CThostFtdcTraderApi13GetApiVersionEv"),
        ("parsers", "libParserCTP.so", "createParser", market_sdk,
         "_ZN15CThostFtdcMdApi15CreateFtdcMdApiEPKcbb", "_ZN15CThostFtdcMdApi13GetApiVersionEv"),
    ]
    modules = []
    for directory, plugin, factory, sdk, sdk_factory, sdk_version in plugins:
        getattr(ctypes.CDLL(str(WRAPPER / directory / plugin)), factory)
        library = ctypes.CDLL(str(WRAPPER / directory / (sdk + ".so")))
        getattr(library, sdk_factory)
        version = getattr(library, sdk_version)
        version.argtypes = []
        version.restype = ctypes.c_char_p
        modules.append({"plugin": plugin, "sdk": sdk + ".so",
                        "version": version().decode("utf-8", errors="replace")})
    sys.path.insert(0, str(WTPY))
    from wtpy import BaseHftStrategy, EngineType, WtEngine
    return modules, (BaseHftStrategy, EngineType, WtEngine)


def write_json(path, payload):
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def save_catalog(path, contracts, now):
    """Atomically publish AU instrument definitions only, never account or tick data."""
    payload = {"saved_at": now.isoformat(), "contracts": contracts}
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        temp = Path(tmp) / "catalog.json"
        write_json(temp, payload)
        temp.replace(path)


def eligible_catalog(rows, now):
    try:
        eligible = au_candidates(rows, int(now.strftime("%Y%m%d")), "auto")
    except (TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise ConfigError("Malformed CTP catalog") from exc
    if any(item.get("code") != raw or item.get("exchg") != "SHFE" for raw, item in eligible.items()):
        raise ConfigError("Inconsistent SHFE instrument definitions")
    return eligible


def cached_catalog(path, now, report):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        saved = datetime.fromisoformat(payload["saved_at"])
        if saved.tzinfo is None:
            return None
        saved = saved.astimezone(SHANGHAI)
        age = (now - saved).total_seconds()
        # Instrument definitions are static, not quotes or a cached main month.
        # Allow a recent full AU catalog to bridge weekends and short outages.
        if not 0 <= age <= 7 * 24 * 3600:
            return None
        eligible = eligible_catalog(payload["contracts"], now)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None
    report.update(catalog_source="cache", catalog_age_seconds=int(age))
    return eligible


def catalog_path(cache_dir, settings):
    identity = json.dumps([settings["trade_front"], settings["broker_id"]]).encode()
    return cache_dir / (".au-catalog-" + hashlib.sha256(identity).hexdigest()[:16] + ".json")


def fetch_contracts(folder, settings, deadline, report, cache_dir=None, now=None):
    """Keep at least 35% of the total budget for login, account and live quotes."""
    start = time.monotonic()
    query_end = start + (deadline - start) * 0.65
    attempts = report["catalog_attempts"] = []
    cache = catalog_path(cache_dir, settings) if cache_dir else None
    for index in range(2):
        started = time.monotonic()
        if started >= query_end:
            break
        remaining = query_end - started
        budget = min(15, remaining / 2) if index == 0 else remaining
        try:
            check_route(settings)
        except ValueError:
            query = query_catalog
        else:
            query = query_filtered_catalog if Path(__file__).with_name("broker_orders.py").exists() else query_catalog
        data, attempt = query(folder / f"catalog-{index}", settings, started + budget)
        attempt["seconds"] = round(time.monotonic() - started, 2)
        attempts.append(attempt)
        report["ctp_contract_query"] = attempt
        if attempt["ctp_error_codes"]:
            raise ConfigError(f"CTP catalog query returned error codes {attempt['ctp_error_codes']}")
        current = now or datetime.now(SHANGHAI)
        if attempt["status"] in ("empty", "error"):
            raise ConfigError("CTP returned an empty or invalid AU catalog")
        if data:
            eligible = eligible_catalog(data, current)
            report["catalog_source"] = "ctp"
            if cache:
                try:
                    save_catalog(cache, eligible, current)
                except (OSError, ValueError):
                    report["catalog_cache_write_failed"] = True
            return eligible
        # Do not repeat a failed login. Retry only a confirmed, unanswered query.
        if not (attempt["login_response"] and attempt["instrument_query_sent"]):
            raise ConfigError("CTP did not confirm login and instrument query submission")
        if cache:
            fallback = cached_catalog(cache, current, report)
            if fallback:
                return fallback
    raise ConfigError("No fresh SHFE catalog after CTP query. Retry later or check a fixed AU month.")


def query_filtered_catalog(folder, settings, deadline):
    """An isolated OpenCTP query restricted to SHFE gold futures."""
    folder.mkdir()
    timeout = max(0.5, deadline - time.monotonic() - 1.5)
    diagnostic = dict(method="filtered_au", front_connected=False, authentication_response=False,
                      login_response=False, instrument_query_sent=False, ctp_error_codes=[], status="error")
    try:
        worker = Path(__file__).with_name("broker_orders.py")
        result = subprocess.run([sys.executable, str(worker), "--catalog", str(timeout)],
                                input=json.dumps(settings), text=True, capture_output=True,
                                cwd=folder, timeout=max(0.5, deadline - time.monotonic()))
        output = json.loads(result.stdout.splitlines()[-1])
        diagnostic = output["diagnostics"]
        contracts = output.get("contracts") if result.returncode == 0 and output.get("passed") else None
        return contracts, diagnostic
    except (OSError, ValueError, KeyError, IndexError, subprocess.TimeoutExpired):
        return None, diagnostic


def query_catalog(catalog, settings, loader_deadline):
    """Use an isolated worker and a new output directory for each query."""
    catalog.mkdir()
    config = {
        "ctp": {
            "front": settings["trade_front"], "broker": settings["broker_id"],
            "user": settings["user_id"], "pass": settings["password"],
            "appid": settings.get("app_id", ""), "authcode": settings.get("auth_code", ""),
            "module": str(WRAPPER / "traders" / (settings["trade_sdk"] + ".so")),
        },
        "config": {"path": str(catalog), "mask": 1, "contfile": "contracts.json"},
    }
    loader = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from wtpy.wrapper.ContractLoader import ContractLoader\n"
        "ContractLoader().start_with_config(json.load(sys.stdin), bAsync=False)\n"
    )
    log_path = catalog / "loader.log"
    contracts = None
    status = "timeout"
    with log_path.open("wb") as log, subprocess.Popen(
        [sys.executable, "-c", loader, str(WTPY)], cwd=catalog,
        stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True,
    ) as worker:
        try:
            worker.stdin.write(json.dumps(config, ensure_ascii=True))
            worker.stdin.close()
            while True:
                exited = worker.poll() is not None
                try:
                    data = json.loads((catalog / "contracts.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = None
                if isinstance(data, dict) and isinstance(data.get("SHFE"), dict) and data["SHFE"]:
                    contracts = data["SHFE"]
                    status = "ok"
                    break
                if exited:
                    status = "exited_without_catalog"
                    break
                remaining = loader_deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.1, remaining))
        finally:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()
    diagnostics = loader_diagnostics(log_path)
    diagnostics["status"] = "ctp_error" if diagnostics["ctp_error_codes"] else status
    return contracts, diagnostics


def loader_diagnostics(path):
    log = path.read_text(encoding="utf-8", errors="replace")
    markers = {
        "front_connected": "OnFrontConnected",
        "authentication_response": "OnRspAuthenticate",
        "login_response": "OnRspUserLogin",
        "instrument_query_sent": "Quering instruments: succeed",
    }
    return {
        **{stage: marker in log for stage, marker in markers.items()},
        "ctp_error_codes": sorted({int(code) for code in re.findall(r"ErrorID\s*=\s*(-?\d+)", log)} - {0}),
    }


def au_candidates(contracts, local_day, requested):
    if requested != "auto":
        raw = "au" + requested[-4:]
        item = contracts.get(raw)
        if item and int(item["opendate"]) <= local_day <= int(item["expiredate"]):
            return {raw: item}
        raise ConfigError("The requested contract is outside the local WonderTrader contract data")
    delivery_month = local_day // 100 % 10000
    result = {
        raw: item for raw, item in contracts.items()
        if re.fullmatch(r"au\d{4}", raw) and item.get("product") == "au"
        and int(item["opendate"]) <= local_day <= int(item["expiredate"])
        and int(raw[-4:]) > delivery_month
    }
    if not result:
        raise ConfigError("The CTP catalog contains no eligible AU month outside delivery month")
    return result


def native_config(folder, settings, contracts):
    resources = {
        key: json.loads((REFERENCES / f"wt_{key}_snapshot.json").read_text(encoding="utf-8"))
        for key in ("commodities", "sessions", "holidays")
    }
    commodity = resources["commodities"]["SHFE"]["au"]
    resources["commodities"] = {"SHFE": {"au": commodity}}
    resources["contracts"] = {"SHFE": contracts}
    resources["hots"] = {"SHFE": {}}
    for key, data in resources.items():
        write_json(folder / (key + ".json"), data)
    write_json(folder / "policy.json", {"default": {"order": [
        {"action": "closetoday", "limit": 0}, {"action": "closeyestoday", "limit": 0},
        {"action": "open", "limit": 0},
    ]}})
    config = {
        "basefiles": {key: str(folder / (name + ".json")) for key, name in (
            ("commodity", "commodities"), ("contract", "contracts"), ("session", "sessions"),
            ("holiday", "holidays"), ("hot", "hots"),
        )},
        "bspolicy": str(folder / "policy.json"),
        "env": {"name": "hft", "mode": "product", "product": {"session": commodity["session"]}},
        "data": {"store": {"path": str(folder / "storage")}},
        "traders": [{
            "active": True, "id": CTP_CHANNEL, "module": "TraderCTP",
            "front": settings["trade_front"], "broker": settings["broker_id"],
            "user": settings["user_id"], "pass": settings["password"],
            "appid": settings.get("app_id", ""), "authcode": settings.get("auth_code", ""),
            "ctpmodule": settings["trade_sdk"], "flowdir": str(folder / "trade_flow"),
            "savedata": True, "quick": True,
        }],
        "parsers": [{
            "active": True, "id": "au_ctp_quotes", "module": "ParserCTP",
            "front": settings["market_front"], "broker": settings.get("market_broker_id") or settings["broker_id"],
            "user": settings.get("market_user_id") or settings["user_id"],
            "pass": settings.get("market_password") or settings["password"],
            "ctpmodule": settings["market_sdk"], "flowdir": str(folder / "market_flow"),
            "localtime": False,
        }],
    }
    path = folder / "engine.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fp:
        json.dump(config, fp, ensure_ascii=True)
    return path


def quote_sample(tick, *, monitor=False):
    try:
        day = int(tick["trading_date"])
        stamp = datetime.strptime(
            f"{tick['action_date']:08d}{tick['action_time']:09d}", "%Y%m%d%H%M%S%f",
        ).replace(tzinfo=SHANGHAI)
        bid, ask = tick.get("bid_price_0",0), tick.get("ask_price_0",0)
        if monitor:
            # Keep trade prices even when one side of the book disappears.
            for key, price in (("bid",bid),("ask",ask)):
                qty = tick.get(key+"_qty_0")
                if not (isinstance(price,(float,int)) and 0 < price < 1e6 and
                        isinstance(qty,(float,int)) and 0 < qty < 1e10):
                    if key=="bid":
                        bid=0
                    else:
                        ask=0
            if bid and ask and bid>ask:
                bid=ask=0
            if 20000101 <= day <= 20991231:
                return dict(trading_day=day,quote_time=stamp.isoformat(timespec="milliseconds"),
                            bid=bid,ask=ask,bid_size=tick["bid_qty_0"] if bid else 0,
                            ask_size=tick["ask_qty_0"] if ask else 0,total_volume=tick.get("total_volume"))
            return None
        if (not 20000101 <= day <= 20991231 or not 0 < bid <= ask < 1_000_000
            or not all(math.isfinite(value) and value > 0 for value in (tick["bid_qty_0"], tick["ask_qty_0"]))
            or abs((datetime.now(SHANGHAI) - stamp).total_seconds()) > 30):
            return None
    except (TypeError, ValueError, KeyError):
        return None
    interest = {}
    for field in ("pre_interest", "open_interest", "total_volume"):
        value = tick.get(field)
        interest[field] = value if isinstance(value, (int, float)) and 0 <= value < 1e12 else None
    return {"trading_day": day, "quote_time": stamp.isoformat(timespec="milliseconds"),
            "bid": bid, "ask": ask, "bid_size": tick["bid_qty_0"], "ask_size": tick["ask_qty_0"], **interest}


def quote_is_fresh(quote, now):
    return -2 <= (now - datetime.fromisoformat(quote["quote_time"])).total_seconds() <= 30


def select_main(quotes, now):
    fresh = {code: quote for code, quote in quotes.items() if quote_is_fresh(quote, now)}
    if not fresh:
        return None, None
    day = max(quote["trading_day"] for quote in fresh.values())
    delivery_month = day // 100 % 10000
    eligible = {code: quote for code, quote in fresh.items()
                if quote["trading_day"] == day and int(code[-4:]) > delivery_month}
    for field in ("pre_interest", "open_interest"):
        ranked = [code for code, quote in eligible.items() if (quote[field] or 0) > 0]
        if ranked:
            winner = max(ranked, key=lambda code: (
                eligible[code][field], eligible[code]["total_volume"] or 0, -int(code[-4:]),
            ))
            return winner, field
    return None, None


def account_snapshot(path, symbol, *, check_other_au=False):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, {}
    rows = data.get("positions")
    if not isinstance(rows, list):
        return False, {}
    if check_other_au and symbol:
        for row in rows:
            code = row.get("code", "")
            if code != symbol and code.startswith("SHFE.au.") and any(
                    row.get(side, {}).get(field) != 0
                    for side in ("short", "long") for field in ("prevol", "newvol")):
                raise ConfigError("其他沪金合约存在持仓，暂停自动启动，请核对合约。")
    positions = [row for row in rows if row.get("code") == symbol]
    if len(positions) > 1:
        raise ConfigError("持仓快照存在重复记录，请核对仿真账户。")
    target = positions[0] if positions else {}
    return bool(data.get("funds")), {side: target.get(side, {"prevol": 0, "newvol": 0})
                                    for side in ("long", "short")}


def start_engine(folder, settings, contracts, engine_type, engine_class, strategy):
    import yaml

    cfg = native_config(folder, settings, contracts)
    log_config = yaml.safe_load((WTPY / "demos/hft_fut/logcfg.yaml").read_text(encoding="utf-8"))
    root = log_config["root"]
    root["sinks"] = [sink for sink in root["sinks"] if sink.get("filename")]
    log_path = folder / "logcfg.yaml"
    log_path.write_text(yaml.safe_dump(log_config), encoding="utf-8")
    engine = engine_class(engine_type.ET_HFT, logCfg=str(log_path),
                          genDir=str(folder / "generated"))
    engine.init(str(folder), str(cfg))
    engine.commitConfig()
    cfg.unlink()
    engine.add_hft_strategy(strategy, trader=CTP_CHANNEL)
    engine.run(bAsync=True)
    return engine


def inspect_remote(folder, settings, classes, deadline, report, cache_dir=None):

    base, engine_type, engine_class = classes
    requested = settings["contract"]
    auto = requested == "auto"
    if auto:
        contracts = fetch_contracts(folder, settings, deadline, report, cache_dir)
    else:
        local_day = int(datetime.now(SHANGHAI).strftime("%Y%m%d"))
        listed = json.loads((REFERENCES / "wt_contracts_snapshot.json").read_text(encoding="utf-8"))["SHFE"]
        contracts = au_candidates(listed, local_day, requested)
    symbols = sorted("SHFE.au." + raw[-4:] for raw in contracts)
    report["au_candidates"] = symbols
    subscribed = set(symbols)
    events = Queue()

    class Probe(base):
        def __init__(self):
            super().__init__("au_ctp_probe")

        def on_init(self, context):
            for code in symbols:
                context.stra_sub_ticks(code)

        def on_channel_ready(self, context):
            events.put(("ready", context))

        def on_channel_lost(self, context):
            events.put(("ready", False))

        def on_tick(self, context, code, tick):
            if code in subscribed:
                events.put(("tick", (code, quote_sample(tick))))

    engine = start_engine(folder, settings, contracts, engine_type, engine_class, Probe())
    snapshot = folder / "generated" / "traders" / CTP_CHANNEL / "rtdata.json"
    quotes = {}
    compare_until = None
    context = None
    selected = None if auto else requested
    while time.monotonic() < deadline:
        try:
            kind, value = events.get(timeout=min(0.25, max(0, deadline - time.monotonic())))
        except Empty:
            kind, value = None, None
        if kind == "ready":
            context = value
            report["trade_channel_ready"] = bool(context)
        elif kind == "tick":
            report["au_ticks_seen"] += 1
            code, quote = value
            if quote:
                quotes[code] = quote
                if compare_until is None:
                    compare_until = min(time.monotonic() + 5, deadline)
        now = datetime.now(SHANGHAI)
        if auto and compare_until is not None and time.monotonic() >= compare_until:
            selected, basis = select_main(quotes, now)
            report.update(target=selected, selection_basis=basis)
        book = quotes.get(selected)
        report["au_top_of_book"] = book if book and quote_is_fresh(book, now) else None
        if report["trade_channel_ready"]:
            report["account_snapshot_received"], positions = account_snapshot(snapshot, selected, check_other_au=True)
            if selected:
                report["pending_volume"] = context.stra_get_undone(selected)
            report["au_positions"] = positions if selected else {}
        if report["trade_channel_ready"] and report["account_snapshot_received"] and report["au_top_of_book"]:
            report["passed"] = True
            break
    report["au_contracts_with_quotes"] = sorted(quotes)
    return engine


def main():
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--local", action="store_true")
    modes.add_argument("--config", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--timeout", type=float, default=40)
    args = parser.parse_args()
    if not 0 < args.timeout <= 120:
        parser.error("--timeout must be between 0 and 120 seconds")
    os.umask(0o077)
    report = {"mode": "local" if args.local else "simulation_connection",
              "orders_enabled": False, "passed": False}
    engine = None
    try:
        settings = load_settings(args.config) if args.config else {
            "trade_sdk": DEFAULT_TRADE_SDK, "market_sdk": DEFAULT_MARKET_SDK,
        }
        report["modules"], classes = inspect_local(settings["trade_sdk"], settings["market_sdk"])
        if args.local:
            report["passed"] = True
        else:
            requested = settings["contract"]
            report.update(target=None if requested == "auto" else requested, requested_contract=requested,
                          trade_channel_ready=False, au_ticks_seen=0,
                          au_top_of_book=None, account_snapshot_received=False, au_positions={})
            # Native threads may still be using their flow directory. The
            # disposable container removes it after the process exits.
            scratch = Path(tempfile.mkdtemp(prefix="au-ctp-preflight-"))
            os.chdir(scratch)
            engine = inspect_remote(scratch, settings, classes, time.monotonic() + args.timeout, report,
                                    args.report.parent if args.report else None)
    except ConfigError as exc:
        report["error"] = str(exc)
    except (OSError, AttributeError, ImportError, RuntimeError, ValueError) as exc:
        report["error"] = type(exc).__name__
    if not args.local and not report["passed"] and "error" not in report:
        report["error"] = "Did not confirm trading channel, account snapshot and fresh AU bid/ask within the timeout"
    if args.report:
        write_json(args.report, report)
    print(json.dumps(report, ensure_ascii=False), flush=True)
    # The installed HFT library can fault during interpreter teardown. The
    # worker is disposable and only paths under its private temporary root
    # are passed to CTP.
    if engine is not None or args.config:
        os._exit(0 if report["passed"] else 1)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
