"""Inside the disposable viewer container. No trader, no order callbacks."""
import json
import math
import os
from pathlib import Path
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
import yaml

sys.path.insert(0, "/wt")
from wtpy import WtEngine, EngineType, BaseHftStrategy

tz = ZoneInfo("Asia/Shanghai")
folder = Path(tempfile.mkdtemp())
os.chdir(folder)
os.umask(0o077)
request = json.loads(sys.stdin.readline())
symbol = request["symbol"]
row = request["instrument"]
raw = row["code"]
assert row["exchg"] == "SHFE" and raw == "au" + symbol[-4:]
cfg = request["market"]
assert cfg["front"] == "tcp://182.254.243.31:30011"
resources = {k: json.loads(Path(f"/references/wt_{k}_snapshot.json").read_text())
             for k in ("commodities", "sessions", "holidays")}
commodity = resources["commodities"]["SHFE"]["au"]
resources.update(commodities={"SHFE":{"au":commodity}}, contracts={"SHFE":{raw:row}}, hots={"SHFE":{}})
for name, obj in resources.items():
    Path(name+".json").write_text(json.dumps(obj, ensure_ascii=False))

Path("policy.json").write_text(json.dumps({"default":{"order":[{"action":"close","limit":0}]}}))
config = dict(
    bspolicy=str(folder/"policy.json"),
    basefiles={key: str(folder / (name+".json")) for key, name in
               zip(("commodity","contract","session","holiday","hot"),
                   ("commodities","contracts","sessions","holidays","hots"))},
    env=dict(name="hft", mode="product", product=dict(session=commodity["session"])),
    data=dict(store=dict(path=str(folder/"storage"))),
    parsers=[dict(cfg, active=True,id="au_view",module="ParserCTP",ctpmodule="thostmduserapi_se",
                  flowdir=str(folder/"flow"),localtime=False)],
    traders=[],
)
Path("engine.json").write_text(json.dumps(config))
log = yaml.safe_load(Path("/logcfg.yaml").read_text())
log["root"]["sinks"] = [s for s in log["root"]["sinks"] if s.get("filename")]
for s in log["root"]["sinks"]:
    s["filename"] = str(folder/"Runner.log")
Path("log.yaml").write_text(yaml.safe_dump(log))


class Viewer(BaseHftStrategy):
    def on_init(self, context):
        context.stra_sub_ticks(symbol)

    def on_tick(self, context, code, tick):
        if code != symbol:
            return
        try:
            stamp = datetime.strptime(f"{tick['action_date']:08d}{tick['action_time']:09d}",
                                      "%Y%m%d%H%M%S%f").replace(tzinfo=tz)
            if not -2 <= (datetime.now(tz)-stamp).total_seconds() <= 10:
                return
            values = [tick[key] for key in ("price","bid_price_0","ask_price_0","bid_qty_0","ask_qty_0",
                                             "total_volume","open_interest","pre_settle","open","high","low")]
            if not 0 < values[0] < 1e6:
                return
            clean = [round(v, 4) if math.isfinite(v) and 0 <= v < 1e12 else None for v in values]
            print("QUOTE " + json.dumps([round(stamp.timestamp()*1000),tick["trading_date"],*clean]),flush=True)
        except (KeyError, ValueError, OverflowError):
            return
        except BrokenPipeError:
            os._exit(0)


engine = WtEngine(EngineType.ET_HFT, logCfg=str(folder/"log.yaml"), genDir=str(folder/"generated"))
engine.init(str(folder), str(folder/"engine.json"))
engine.commitConfig()
Path("engine.json").unlink()
engine.add_hft_strategy(Viewer("au_market_only"), trader="viewer", agent=False)
engine.run(bAsync=True)
sys.stdin.read()
os._exit(0)
