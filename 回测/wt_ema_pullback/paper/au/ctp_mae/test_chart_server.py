import json
import tempfile
from pathlib import Path
from unittest import TestCase, main
from unittest.mock import patch
import chart_server as server


class Chart(TestCase):
    def test_preview(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server.feed,'RUNS',Path(tmp)/'new'), patch.object(server.feed,'OLD',Path(tmp)/'old'):
            run=server.feed.OLD/'ema_1'
            run.mkdir(parents=True)
            (run/'plan.json').write_text(json.dumps(dict(symbol='SHFE.au.2702',signal_minutes=5,
                trading_day=20261229,warmup=[],warmup_through=202612281500,account_key='SECRET')))
            (run/'events.jsonl').write_text('{"kind":"fill"}')
            data=server.Data(server.feed.latest())
            snap=data.snapshot(0)
            self.assertTrue(snap['preview'])
            self.assertEqual(snap['events'],[])
            self.assertEqual(snap['trades'],[])
            self.assertFalse('account_key' in json.dumps(data.history))

    def test_receipts(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(server.feed,'RUNS',Path(tmp)):
            run=Path(tmp)/'ema_12'
            run.mkdir()
            plan=dict(symbol='SHFE.au.2702',strategy_id=server.STRATEGY_ID,account_key='SECRET',
                      settings=dict(multiplier=1000,fee_bps=1),trading_day=20261229,
                      warmup=[],warmup_through=202612281500,signal_minutes=5,trend_minutes=60)
            (run/'plan.json').write_text(json.dumps(plan))
            (run/'health.json').write_text(json.dumps(dict(position=dict(side=-1,entry_price=790,stop=792),
                                                          first_mae=.25,armed=True)))
            stamp='2026-12-29T09:30:03+08:00'
            (run/'events.jsonl').write_text(json.dumps(dict(at=stamp,kind='fill',reason='entry',price=790,buy=False,size=1)))
            trade=dict(symbol=plan['symbol'],entry_at='2026-12-29T09:00:00+08:00',exit_at=stamp,
                       entry_price=790,exit_price=791,stage=2,group='EMA20 later',reason='early_exit')
            path=run/'trades.jsonl'
            path.write_text('\n'.join(json.dumps(dict(trade,side=d)) for d in (1,-1)))
            data=server.Data(run)
            self.assertEqual(data.history["version"], "V3-A")
            self.assertEqual(list(server.closed_trades(path,dict(plan,strategy_id="au_mae_v2"))),[])
            snap=data.snapshot(0)
            self.assertEqual(snap['events'][0]['timestamp'],stamp)
            self.assertEqual(snap['side'],-1)
            self.assertEqual(snap['mae'],.25)
            self.assertNotIn('SECRET',json.dumps(snap))
            self.assertEqual([t['net'] for t in server.closed_trades(path,plan)],[841.9,-1158.1])
            self.assertEqual(list(server.closed_trades(path,dict(plan,account_key="other"))),[])

if __name__=='__main__':
    main()
