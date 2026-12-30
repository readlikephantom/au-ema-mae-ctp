"""Disposable SimNow CTP session. Query full AU orders; cancel only an exact authorized order."""
from datetime import datetime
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

import preflight

# CTP order statuses: all traded, part traded no longer queued,
# not traded no longer queued, canceled are terminal.
TERMINAL = {"0", "2", "4", "5"}
FIELDS = ("InstrumentID", "ExchangeID", "OrderSysID", "OrderRef", "FrontID", "SessionID",
          "TradingDay", "InsertDate", "InsertTime", "Direction", "CombOffsetFlag", "CombHedgeFlag",
          "OrderPriceType", "LimitPrice", "VolumeTotalOriginal", "VolumeTraded", "VolumeTotal",
          "OrderStatus", "OrderSubmitStatus", "TimeCondition")


def active_orders(rows):
    return [r for r in rows if r["OrderStatus"] not in TERMINAL]


def read_row(p):
    return {key: getattr(p, key) for key in FIELDS}


def order_key(row):
    return (row["ExchangeID"], row["InstrumentID"], row["OrderSysID"],
            row["FrontID"], row["SessionID"], row["OrderRef"], row["TradingDay"])


def same_order(row, expected):
    return all(row.get(k) == expected.get(k) for k in FIELDS)


def matched_target(row, symbol, day, age, price, requested_at, broker_id=None):
    """Legacy ledger lacks exchange ID: require unique exact terms and submission time."""
    try:
        stamp = datetime.fromisoformat(requested_at).astimezone(preflight.SHANGHAI)
        entered = datetime.strptime(row["InsertDate"] + row["InsertTime"], "%Y%m%d%H:%M:%S").replace(
            tzinfo=preflight.SHANGHAI)
        return (row["ExchangeID"] == "SHFE" and row["InstrumentID"] == "au" + symbol[-4:]
                and row["TradingDay"] == str(day) and row["OrderSysID"].strip()
                and row["Direction"] == "0" and row["CombOffsetFlag"] in
                (("1", "4") if age == "pre" else ("3",))
                and row["CombHedgeFlag"] == "1" and row["OrderPriceType"] == "2"
                and row["TimeCondition"] == "3" and abs(row["LimitPrice"] - price) < 1e-6
                and row["VolumeTotalOriginal"] == row["VolumeTotal"] == 1 and row["VolumeTraded"] == 0
                and row["OrderStatus"] == "3" and row["OrderSubmitStatus"] == "3"
                and abs((entered - stamp).total_seconds()) <= 5
                and (broker_id is None or row["OrderSysID"] == broker_id))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def find_active_target(rows, symbol, day, age, price, requested_at, broker_id=None):
    active = active_orders(rows)
    if len(active) != 1 or not matched_target(active[0], symbol, day, age, price, requested_at, broker_id):
        raise ValueError("柜台挂单与原策略止盈委托无法唯一对应，请核对委托明细。")
    return active[0]


def instrument_row(data):
    """Translate CTP AU futures into WonderTrader's contract definition."""
    if (data.ExchangeID != "SHFE" or data.ProductID != "au"
            or not re.fullmatch(r"au\d{4}", data.InstrumentID)
            or data.ProductClass != "1"):
        return None
    if not data.IsTrading:
        return None
    if data.VolumeMultiple != 1000 or not math.isclose(data.PriceTick, 0.02, abs_tol=1e-9):
        raise ValueError("沪金合约乘数或最小变动价位与本地交易配置不一致")
    row = dict(name=data.InstrumentID, code=data.InstrumentID, exchg=data.ExchangeID,
               product=data.ProductID, opendate=int(data.OpenDate), expiredate=int(data.ExpireDate),
               maxlimitqty=data.MaxLimitOrderVolume, minlimitqty=data.MinLimitOrderVolume,
               maxmarketqty=data.MaxMarketOrderVolume, minmarketqty=data.MinMarketOrderVolume,
               longmarginratio=data.LongMarginRatio, shortmarginratio=data.ShortMarginRatio)
    if not all(math.isfinite(row[k]) and row[k] >= 0 for k in
               ("longmarginratio", "shortmarginratio", "maxlimitqty", "minlimitqty",
                "maxmarketqty", "minmarketqty")):
        raise ValueError("沪金柜台合约参数异常")
    return row


def make_spi(td, events):
    class Spi(td.CThostFtdcTraderSpi):
        def OnFrontConnected(self):
            events.put(("connected", None))
        def OnFrontDisconnected(self, reason):
            events.put(("error", "交易前置断线"))
        def OnRspAuthenticate(self, data, info, rid, last):
            events.put(("auth", (rid, info.ErrorID if info else 0, last)))
        def OnRspUserLogin(self, data, info, rid, last):
            events.put(("login", (rid, info.ErrorID if info else 0, last,
                                  data.TradingDay if data else None)))
        def OnRspQryInstrument(self, data, info, rid, last):
            try:
                row = instrument_row(data) if data else None
            except (ValueError, TypeError, AttributeError) as exc:
                events.put(("error", str(exc)))
                return
            events.put(("instruments", (rid, info.ErrorID if info else 0, last, row)))
        def OnRspQryInvestorPositionDetail(self, data, info, rid, last):
            row = None
            if data and re.fullmatch(r"au\d{4}", data.InstrumentID, re.I):
                row = {key: getattr(data, key) for key in (
                    "BrokerID", "InvestorID", "ExchangeID", "InstrumentID", "TradingDay",
                    "OpenDate", "OpenPrice", "Direction", "HedgeFlag", "Volume")}
            events.put(("details", (rid, info.ErrorID if info else 0, last, row)))
        def OnRspQryOrder(self, data, info, rid, last):
            row = None
            if data and re.fullmatch(r"au\d{4}", data.InstrumentID, re.I):
                row = read_row(data)
            events.put(("orders", (rid, info.ErrorID if info else 0, last, row)))
        def OnRspOrderAction(self, data, info, rid, last):
            if info and info.ErrorID:
                events.put(("error", f"撤单响应错误 {info.ErrorID}"))
        def OnErrRtnOrderAction(self, data, info):
            events.put(("error", f"撤单拒绝 {info.ErrorID if info else '未知'}"))
        def OnRspError(self, info, rid, last):
            events.put(("error", f"CTP 错误 {info.ErrorID if info else '未知'}"))
    return Spi()


def verify_positions(rows, settings, day, proof):
    """Compare the open AU lots, not the aggregate net position or settlement price."""
    if proof["day"] != day:
        raise ValueError("柜台交易日变化，禁止自动授权。")
    if any(r["Volume"] < 0 for r in rows):
        raise ValueError("柜台沪金持仓明细数量异常。")
    lots = [r for r in rows if r["Volume"] != 0]
    if proof["short"] is None:
        if lots:
            raise ValueError("预检空仓但柜台仍有沪金持仓，禁止自动授权。")
        return
    short = proof["short"]
    if len(lots) != 1:
        raise ValueError("柜台未确认唯一沪金持仓，禁止自动接管。")
    row = lots[0]
    if not (row["BrokerID"] == settings["broker_id"] and row["InvestorID"] == settings["user_id"]
            and row["ExchangeID"] == "SHFE" and row["InstrumentID"] == short["instrument"]
            and row["TradingDay"] == str(day) and row["OpenDate"] == str(short["entry_day"])
            and row["Volume"] == 1 and row["Direction"] == ("0" if short["side"] == 1 else "1") and row["HedgeFlag"] == "1"
            and abs(row["OpenPrice"] - short["entry_price"]) < 1e-6):
        raise ValueError("柜台持仓明细与策略开仓记录不符，禁止自动接管。")


def execute(settings, expected=None, *, catalog=None, timeout=45, proof=None):
    # Use the configured, verified simulation route only.
    preflight.check_route(settings)
    from openctp_ctp import tdapi as td
    events = Queue()
    spi = make_spi(td, events)
    flow = tempfile.mkdtemp(prefix="au-broker-query-") + "/"
    api = td.CThostFtdcTraderApi.CreateFtdcTraderApi(flow)
    api.RegisterSpi(spi)
    api.SubscribePrivateTopic(td.THOST_TERT_QUICK)
    api.SubscribePublicTopic(td.THOST_TERT_QUICK)
    api.RegisterFront(settings["trade_front"])
    api.Init()
    deadline = time.monotonic() + timeout
    rid = 0
    last_request = 0

    def request(method, field):
        nonlocal rid, last_request
        delay = 1.1 - (time.monotonic() - last_request)
        if delay > 0:
            time.sleep(delay)
        if time.monotonic() >= deadline:
            raise ValueError("CTP 委托查询超时")
        rid += 1
        result = method(field, rid)
        last_request = time.monotonic()
        if result != 0:
            if catalog is not None:
                catalog["ctp_error_codes"].append(result)
            raise ValueError(f"CTP 请求失败 {result}")
        return rid

    def receive(kind):
        while time.monotonic() < deadline:
            try:
                event, value = events.get(timeout=max(.01, deadline - time.monotonic()))
            except Empty:
                break
            if event == "error":
                if catalog is not None:
                    catalog["status"] = "error"
                raise ValueError(value)
            if event == kind:
                return value
        if catalog is not None:
            catalog["status"] = "timeout"
        raise ValueError("CTP 查询或撤单确认超时")

    receive("connected")
    if catalog is not None:
        catalog["front_connected"] = True
    auth = td.CThostFtdcReqAuthenticateField()
    auth.BrokerID, auth.UserID = settings["broker_id"], settings["user_id"]
    auth.AppID, auth.AuthCode = settings["app_id"], settings["auth_code"]
    number = request(api.ReqAuthenticate, auth)
    response = receive("auth")
    if catalog is not None:
        catalog["authentication_response"] = True
        if response[1]:
            catalog["ctp_error_codes"].append(response[1])
    if response != (number, 0, True):
        raise ValueError("CTP 查询认证失败")
    login = td.CThostFtdcReqUserLoginField()
    login.BrokerID, login.UserID, login.Password = settings["broker_id"], settings["user_id"], settings["password"]
    number = request(api.ReqUserLogin, login)
    response = receive("login")
    if catalog is not None and response[1]:
        catalog["ctp_error_codes"].append(response[1])
    if response[:3] != (number, 0, True) or not re.fullmatch(r"\d{8}", response[3] or ""):
        raise ValueError("CTP 委托查询登录失败")
    day = int(response[3])
    if catalog is not None:
        catalog["login_response"] = True
        field = td.CThostFtdcQryInstrumentField()
        field.ExchangeID, field.ProductID = "SHFE", "au"
        number = request(api.ReqQryInstrument, field)
        catalog["instrument_query_sent"] = True
        rows = {}
        while True:
            identifier, error, last, row = receive("instruments")
            if error:
                catalog["ctp_error_codes"].append(error)
            if identifier != number or error:
                raise ValueError(f"CTP 沪金合约查询错误 {error}")
            if row:
                if row["code"] in rows and row != rows[row["code"]]:
                    raise ValueError("柜台返回重复且不一致的沪金合约定义")
                rows[row["code"]] = row
            if last:
                catalog["status"] = "ok" if rows else "empty"
                return dict(trading_day=day, contracts=rows)

    if proof is not None:
        field = td.CThostFtdcQryInvestorPositionDetailField()
        field.BrokerID, field.InvestorID = settings["broker_id"], settings["user_id"]
        number = request(api.ReqQryInvestorPositionDetail, field)
        details = []
        while True:
            identifier, error, last, row = receive("details")
            if identifier != number or error:
                raise ValueError(f"CTP 持仓明细查询错误 {error}，禁止自动授权。")
            if row:
                details.append(row)
            if last:
                break
        verify_positions(details, settings, day, proof)

    def query():
        field = td.CThostFtdcQryOrderField()
        field.BrokerID, field.InvestorID = settings["broker_id"], settings["user_id"]
        number = request(api.ReqQryOrder, field)
        rows = []
        while True:
            identifier, error, last, row = receive("orders")
            if identifier != number or error:
                raise ValueError(f"CTP 柜台委托查询错误 {error}")
            if row:
                rows.append(row)
            if last:
                return rows

    rows = query()
    result = dict(trading_day=day, orders=rows, cancelled=None)
    if expected is None:
        return result

    active = active_orders(rows)
    expected_time = datetime.strptime(expected["InsertDate"] + expected["InsertTime"], "%Y%m%d%H:%M:%S")
    expected_time = expected_time.replace(tzinfo=preflight.SHANGHAI).isoformat()
    symbol = "SHFE.au." + expected["InstrumentID"][-4:]
    age = "new" if expected["CombOffsetFlag"] == "3" else "pre"
    if not matched_target(expected, symbol, day, age, expected["LimitPrice"], expected_time):
        raise ValueError("仅允许撤销已确认的单手买平止盈委托。")
    if day != int(expected["TradingDay"]) or len(active) != 1 or not same_order(active[0], expected):
        raise ValueError("授权后柜台挂单发生变化，未撤单，请重新启动核对。")
    # Only the matched exchange order is cancellable. Preserve leading spaces in the CTP ID.
    field = td.CThostFtdcInputOrderActionField()
    field.BrokerID, field.InvestorID, field.UserID = settings["broker_id"], settings["user_id"], settings["user_id"]
    field.ExchangeID, field.InstrumentID = expected["ExchangeID"], expected["InstrumentID"]
    field.OrderSysID = expected["OrderSysID"]
    field.ActionFlag = td.THOST_FTDC_AF_Delete
    request(api.ReqOrderAction, field)
    while time.monotonic() < deadline:
        rows = query()
        matched = [row for row in rows if order_key(row) == order_key(expected)]
        if len(matched) == 1 and matched[0]["OrderStatus"] == "5" and matched[0]["VolumeTraded"] == 0:
            if active_orders(rows):
                raise ValueError("原止盈单已撤，但出现其他沪金挂单，暂停接管。")
            return dict(trading_day=day, orders=rows, cancelled=matched[0])
        if len(matched) != 1 or matched[0]["VolumeTraded"] != 0 or matched[0]["OrderStatus"] in TERMINAL:
            raise ValueError("撤单期间原委托发生变化，暂停接管并核对持仓。")
    raise ValueError("原止盈撤单尚未获得柜台确认，暂停接管。")


def worker(config, allow_cancel=False, auto=False):
    # The subprocess boundary also avoids mixing two different CTP SDKs in one interpreter.
    try:
        payload = json.load(sys.stdin) if allow_cancel or auto else {}
        expected = payload.get("cancel") if allow_cancel else None
        proof = payload.get("proof") if auto else None
        if auto and (not proof or (allow_cancel and not proof.get("short"))):
            raise ValueError("缺少自动授权持仓核对条件。")
        if allow_cancel and not expected:
            raise ValueError("缺少已授权的原止盈委托。")
        result = execute(preflight.load_settings(config), expected, proof=proof)
        if auto:
            result["position_verified"] = True
        print(json.dumps(dict(passed=True, **result), ensure_ascii=False), flush=True)
        os._exit(0)
    except Exception as exc:
        # Never display credentials or raw native exception details.
        print(json.dumps(dict(passed=False, error=str(exc) if isinstance(exc, ValueError)
                              else type(exc).__name__), ensure_ascii=False), flush=True)
        os._exit(1)


def catalog_worker(timeout):
    diagnostics = dict(front_connected=False, authentication_response=False, login_response=False,
                       instrument_query_sent=False, ctp_error_codes=[], status="error",
                       method="filtered_au")
    try:
        settings = json.load(sys.stdin)
        result = execute(settings, catalog=diagnostics, timeout=timeout)
        print(json.dumps(dict(passed=True, diagnostics=diagnostics, **result), ensure_ascii=False), flush=True)
        os._exit(0)
    except Exception:
        print(json.dumps(dict(passed=False, diagnostics=diagnostics), ensure_ascii=False), flush=True)
        os._exit(1)


def invoke(command, expected=None, *, proof=None):
    try:
        result = subprocess.run(command, input=json.dumps({"cancel": expected, "proof": proof}),
                                text=True, capture_output=True, timeout=65)
    except subprocess.TimeoutExpired:
        raise ValueError("独立 CTP 委托操作超时，请核对柜台状态。") from None
    try:
        payload = json.loads(result.stdout.splitlines()[-1])
    except (ValueError, IndexError):
        reason = f"退出码 {result.returncode}"
        if "unbound variable" in result.stderr:
            reason += "，启动脚本变量错误"
        elif "locale::facet" in result.stderr:
            reason += "，CTP 本地编码环境加载失败"
        elif result.returncode in (134, -6, 139, -11):
            reason += "，CTP 原生进程异常退出"
        raise ValueError(f"独立 CTP 委托查询没有返回完整结果（{reason}）。") from None
    if result.returncode or not payload.get("passed"):
        raise ValueError(payload.get("error") or "独立 CTP 柜台委托查询失败。")
    return payload


if __name__ == "__main__":
    if sys.argv[1:] == ["--local"]:
        from openctp_ctp import tdapi
        print(tdapi.CThostFtdcTraderApi.GetApiVersion())
    elif len(sys.argv) == 3 and sys.argv[1] == "--catalog":
        catalog_worker(float(sys.argv[2]))
    elif sys.argv[1:] in (["--verify-auto"], ["--replace-auto"]):
        worker(Path("/input/ctp.local.json"), allow_cancel=sys.argv[1] == "--replace-auto", auto=True)
    elif sys.argv[1:] in (["--query"], ["--cancel-authorized"]):
        worker(Path("/input/ctp.local.json"), sys.argv[1:] == ["--cancel-authorized"])
    else:
        raise SystemExit("Expected --query, --local or --cancel-authorized")
