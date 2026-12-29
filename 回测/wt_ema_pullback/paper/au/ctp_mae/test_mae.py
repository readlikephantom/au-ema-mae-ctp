import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch
from datetime import datetime
from strategy_ctp import ROOT, Session, Model, Bar
from pathlib import Path


def intent(side=1):
    return dict(side=side, stop=800-2*side, signal_end=202612290900,
                trigger=800, stage=1, group="EMA20 first")


class Checks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.out = Path(directory.name)
        self.plan = dict(symbol="SHFE.au.2702", warmup=[[1,2,1,1,"au",1,False,False,False,False,800,800,800,800]],
                         risk_limits=json.loads((ROOT/"risk_limits.json").read_text()),
                         intervals=[[209912290900,209912290905,20991229,1]],warmup_through=2,
                         settings=dict(multiplier=1000,tick=.02,price_pad_ticks=2,fee_bps=1,entry_timeout_seconds=4))
        stream = redirect_stdout(io.StringIO())
        stream.__enter__()
        self.addCleanup(stream.__exit__, None,None,None)
        self.s = Session(self.plan,self.out,True)
        self.s.bars.current = 0
        self.ctx = self.s.context = Mock()
        self.ctx.stra_get_position.return_value = self.ctx.stra_get_undone.return_value = 0
        self.ctx.stra_buy.return_value = [1]
        self.ctx.stra_sell.return_value = [2]
        self.q = SimpleNamespace(bid=799.98,ask=800.02)

    def test_long(self):
        self.roundtrip(1,1,2)

    def test_short(self):
        self.roundtrip(-1,2,1)

    def roundtrip(self,side,first,last):
        s = self.s
        s.send(self.q,intent(side))
        self.assertEqual(s.model.entries,0)
        s.report("on_entrust",first,True,"","mae1")
        s.report("on_trade",first,side==1,1,800,"mae1")
        self.assertEqual(s.model.entries,1)
        self.ctx.stra_get_position.return_value=side
        self.assertIsNone(s.model.mark(800-side))
        bar = Bar(209912290900,209912290905,20991229,1,"au",1,False,True,False,False,800,801,799,800)
        s.exit_reason=s.model.close_bar(bar)
        self.assertEqual(s.exit_reason,"early_exit")
        s.send(self.q)
        s.report("on_trade",last,side==-1,1,800-side,"mae2")
        self.assertIsNone(s.model.position)
        self.assertEqual(json.loads((self.out/"trades.jsonl").read_text())["gross"],-1000)
        with self.assertRaises(ValueError):
            s.report("on_trade",last,side==-1,1,800-side,"mae2")

    def test_cancel(self):
        s = self.s
        s.send(self.q,intent())
        s.order["submitted"] -= 5
        s.service()
        self.ctx.stra_cancel.assert_called_once_with(1)
        s.report("on_order",1,True,1,1,800,True,"")
        self.assertIsNone(s.order)
        self.assertEqual(s.model.entries,0)

    def test_observe(self):
        self.s.armed=False
        self.s.send(self.q,intent())
        self.assertEqual(self.ctx.mock_calls,[])

    def test_risk(self):
        self.s.send(self.q,dict(intent(),stop=790))
        self.assertIsNone(self.s.order)

    def test_snapshot(self):
        path=self.out/"snapshot.json"
        path.write_text(json.dumps(dict(funds=[1],positions=[])))
        self.assertTrue(self.s.aligned(path))
        self.ctx.stra_get_position.return_value=-1
        self.assertFalse(self.s.aligned(path))

    def test_next_bar_and_mae(self):
        plan=dict(self.plan,trading_day=20991229,intervals=[
            [209912290900+i,209912290905+i,20991229,1] for i in (0,5,10,15)])
        s=Session(plan,self.out,True)
        s.context=self.ctx
        path=self.out/"rtdata.json"
        path.write_text(json.dumps(dict(funds=[1],positions=[])))
        with patch("strategy_ctp.datetime",wraps=datetime) as clock, patch("strategy_ctp.ctp.quote_sample") as sample:
            def push(minute,volume,last):
                stamp=datetime.fromisoformat(f"2099-12-29T09:{minute:02d}:00+08:00")
                clock.now.return_value=stamp
                sample.return_value=dict(quote_time=stamp.isoformat(),trading_day=20991229,
                                        bid=last-.02,ask=last+.02,bid_size=5,ask_size=5,total_volume=volume)
                s.tick(dict(price=last),path)
            push(1,10,799)
            push(5,11,799)
            push(9,12,799.98)
            with patch.object(s.model,"close_bar",return_value=intent()):
                push(10,13,800)
            self.ctx.stra_buy.assert_called_once()
            s.report("on_trade",1,True,1,800,"mae1")
            self.ctx.stra_get_position.return_value=1
            path.write_text(json.dumps(dict(funds=[1],positions=[dict(code=s.symbol,
                       long=dict(prevol=0,newvol=1,newavail=1))])))
            push(11,14,799)
            self.ctx.stra_sell.assert_not_called()
            push(15,15,800)
            self.ctx.stra_sell.assert_called_once()
            self.assertEqual(s.order["reason"],"early_exit")

    def test_v3a_entry_priority(self):
        # Mirror the long setup around 800 for the short cases.
        for side in (1, -1):
            for count, depth, group in [
                (0, 3, "EMA20 first"), (1, 3, "EMA60 second"),
                (2, 3, None), (3, 1, "EMA20 later"), (2, 5, "EMA144/169"),
            ]:
                with self.subTest(side=side, count=count, depth=depth):
                    m = Model(.02)
                    m.age = 169
                    m.entries = count
                    m.trend = side
                    m.levels = {n: 800-side*i*2 for i, n in enumerate((20,60,144,169))}
                    m.pivot[side] = 800-side*8
                    prices = [800-side*depth, 800+side*2]
                    bar = Bar(1,2,1,1,"au",1,False,True,False,False,
                              800,max(prices),min(prices),800+side)
                    m.history.append(bar)
                    result = m.close_bar(bar)
                    self.assertEqual(result and result["group"], group)
                    self.assertEqual(m.entries, count)

    def test_stop(self):
        for d in (1,-1):
            m=Model(.02)
            m.opened(intent(d),800,1)
            self.assertEqual(m.mark(800-2*d),"stop")

if __name__ == "__main__":
    unittest.main()
