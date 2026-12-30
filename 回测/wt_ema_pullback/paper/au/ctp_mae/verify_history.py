"""Offline signal and exit regression, without network, credentials or order APIs."""
from pathlib import Path
import sys
import pandas as pd
from strategy_ctp import Bar, Model, invalid_before_fill
base = Path(__file__).resolve().parents[4]/"ema_pullback_au5m"
sys.path.insert(0, str(base))
from backtest import intrabar_path

def verify():
    source = base/"shfe_mae"
    bars = pd.read_parquet(source/"data/continuous/au.parquet")
    expected = pd.read_csv(source/"v3a/chase/au_R13_trades.csv")
    prior = pending = None
    actual = []
    for r in bars.itertuples():
        if prior is None or prior.contract != r.contract or prior.segment != r.segment:
            if prior and model.position:
                actual[-1].update(reason="roll" if prior.contract != r.contract else "data_gap", exit_time=r.start)
                model.position = None
            pending = None
            if not prior or prior.segment != r.segment:
                model = Model(.02)
        path = intrabar_path(r.open,r.high,r.low,r.close)
        for i, price in enumerate(path):
            if pending and invalid_before_fill(pending, price):
                pending = None
            if pending and pending["side"]*(price-pending["trigger"]) >= -1e-8:
                d = pending["side"]
                fill = round((price if not i else pending["trigger"]) + d*.02, 2)
                actual.append(dict(signal_end=pending["signal_end"], entry_time=r.start,
                                   side="Long" if d==1 else "Short", group=pending["group"],
                                   stage=pending["stage"], entry=fill, stop=pending["stop"]))
                model.opened(pending, fill, r.start)
                model.mark(price if i==0 else pending["trigger"])
                pending = None
            if model.mark(price):
                actual[-1].update(reason="stop",exit_time=r.end)
                model.position = None
                break
        bar = Bar(r.start,r.end,r.day,0,r.contract,r.factor,False,True,False,False,
                  *(x*r.factor for x in (r.open,r.high,r.low,r.close)))
        pending = model.close_bar(bar)
        if isinstance(pending,str):
            actual[-1].update(reason=pending, exit_time=r.end)
            pending = model.position = None
        prior = r
    if model.position:
        actual[-1].update(reason="end",exit_time=r.end)
    results = pd.DataFrame(actual)
    pd.testing.assert_frame_equal(results,expected[results.columns],check_exact=True)
    print("Matched",len(bars),"bars,",len(results),"trades",results.reason.value_counts().to_dict())

if __name__ == "__main__":
    verify()
