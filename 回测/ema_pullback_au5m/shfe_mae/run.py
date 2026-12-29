"""Fixed-lot SHFE MAE replay. Execute after extract_market.py with the research Python."""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from backtest import ROOT, prepare, replay, metrics
from early_feature_study import feature_bars, EarlyExitPolicy, Rule

CAPITAL = 500000
DATA = HERE / "data"
OUT = HERE / "results"
OUT.mkdir(exist_ok=True)
FEES = json.loads((ROOT / "wondertrader-local/dist/wtpy/demos/common/fees.json").read_text())
FALLBACK = dict(byvolume=False, open=.0001, close=.0001, closetoday=.0001)
NAMES = dict(ag="沪银",al="沪铝",ao="氧化铝",au="沪金",br="丁二烯橡胶",bu="沥青",
             cu="沪铜",fu="燃料油",hc="热轧卷板",ni="沪镍",pb="沪铅",rb="螺纹钢",
             ru="天然橡胶",sn="沪锡",sp="纸浆",ss="不锈钢",wr="线材",zn="沪锌")


def analyze(pnl, first, last, capital):
    years = (pd.Timestamp(str(int(last))) - pd.Timestamp(str(int(first)))).days / 365.2425
    equity = pnl.to_numpy() + capital
    peak = np.maximum.accumulate(np.maximum(equity, capital))
    dd = peak - equity
    assert np.min(equity) > 0
    return dict(capital=capital, years=years, cagr=(equity[-1]/capital)**(1/years)-1,
                max_dd=dd.max(), dd_rate=(dd/peak).max(),
                dd_trough=pnl.index[np.argmax(dd/peak)], ending=equity[-1])


def simulate(bars, tick, multiplier, fees, quotes=None, *, repeat_ema20=False, second_band=False):
    return replay(bars, require_144=False, slip_ticks=1, hour_filter=False,
                  early_exit=EarlyExitPolicy(Rule("mae_r", ">=", .5, 1)),
                  tick=tick, multiplier=multiplier, fee_schedule=fees, recovered_quotes=quotes,
                  repeat_ema20=repeat_ema20, second_band=second_band)[:2]


def validate_gold():
    trades, equity = simulate(feature_bars(), .02, 1000, FEES["SHFE.au"])
    saved = pd.read_csv(HERE.parent / "early_feature_study/mae_trades.csv")
    pd.testing.assert_frame_equal(trades, saved, check_dtype=False, check_exact=False,
                                  rtol=1e-9, atol=1e-7)
    pnl = equity.set_index("time").equity
    result = analyze(pnl, equity.day.min(), equity.day.max(), CAPITAL)
    assert np.isclose(result["max_dd"], 56810)
    print("Original AU reproduced",result,flush=True)
    return pnl, equity.day.min(), equity.day.max()


def main():
    old = validate_gold()
    inventory = pd.read_csv(DATA/"inventory.csv").dropna(subset=["first"])
    quotes = {(q.contract, q.resume): q for q in pd.read_csv(DATA/"recovered.csv").itertuples()}
    summary, yearly, schedules, sensitivity = [], [], [], []
    curves = {}
    for row in inventory.itertuples():
        code = row.product
        if row.last < row.first + 30000:
            continue
        bars = prepare(data_path=DATA/"continuous"/f"{code}.parquet")
        # Tracker also exposes ATR-based diagnostics; only MAE is read by the exit rule.
        bars["atr14"] = np.nan
        key = f"SHFE.{code}"
        fees = FEES.get(key, FALLBACK)
        schedules.append(dict(product=code, tick=row.tick, multiplier=row.multiplier,
                              source="local" if key in FEES else "estimated", **fees))
        trades, equity = simulate(bars, row.tick, row.multiplier, fees, quotes)
        assert (trades.entry_time.values[1:] >= trades.exit_time.values[:-1]).all()
        assert (trades.initial_risk > 0).all()
        assert np.allclose(trades.net, trades.gross-trades.fee)
        assert np.allclose((trades.exit-trades.entry)*row.multiplier*
                           trades.side.map({"Long":1,"Short":-1}), trades.gross)
        pnl = equity.set_index("time").equity.round(2)
        curves[code] = pnl
        result = analyze(pnl, row.first, row.last, CAPITAL)
        zero_entries = int(bars.set_index("start").volume.loc[trades.entry_time].eq(0).sum())
        record = dict(product=code, name=NAMES[code], first=int(row.first), last=int(row.last),
                      valid_days=int(row.valid_days), bars=int(row.bars), zero_pct=row.zero_pct,
                      zero_entries=zero_entries, **metrics(trades), **result,
                      early_exits=int(trades.reason.eq("early_exit").sum()),fee_source=schedules[-1]["source"])
        summary.append(record)
        trades.to_csv(OUT/f"{code}_trades.csv",index=False)
        equity.to_parquet(OUT/f"{code}_equity.parquet",index=False)
        for year, subset in trades.groupby(trades.exit_day//10000):
            yearly.append(dict(product=code,year=year,**metrics(subset)))
        if code == "au":
            for period, path, first, last in [("prior",*old),("latest",pnl,row.first,row.last)]:
                for capital in (200000,300000,500000,1000000):
                    sensitivity.append(dict(sample=period,first=int(first),last=int(last),
                                            **analyze(path,first,last,capital)))
        print(code,len(trades),round(trades.net.sum(),2),round(result["cagr"]*100,3),flush=True)
    frame = pd.DataFrame(summary).sort_values("cagr", ascending=False)
    frame.to_csv(OUT/"summary.csv",index=False,encoding="utf-8-sig")
    pd.DataFrame(yearly).to_csv(OUT/"annual.csv",index=False)
    pd.DataFrame(schedules).to_csv(OUT/"contract_costs.csv",index=False)
    pd.DataFrame(sensitivity).to_csv(OUT/"au_capital.csv",index=False)
    portfolio=[]
    for label,products in [("all",list(curves)),("ex_wr",[k for k in curves if k!="wr"])]:
        matrix = pd.concat([curves[k] for k in products],axis=1).sort_index().ffill().fillna(0)
        combined = matrix.sum(axis=1)
        selected = frame[frame["product"].isin(products)]
        assert np.isclose(combined.iloc[-1],selected.net.sum())
        portfolio.append(dict(portfolio=label,n=len(products),net=combined.iloc[-1],
                              **analyze(combined,selected["first"].min(),selected["last"].max(),CAPITAL*len(products))))
    pd.DataFrame(portfolio).to_csv(OUT/"portfolio.csv",index=False)


if __name__ == "__main__":
    main()
