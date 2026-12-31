import json
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import strategy_ctp as st
from test_mae import intent
import risk_manager as risk


class Safety(TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.out=self.root/"ema_001"
        self.out.mkdir()
        self.d=20991229
        self.grid=[[209912290900+i,209912290905+i,self.d,1] for i in (0,5,10)]
        self.plan=dict(symbol="SHFE.au.2702",account_key="a",strategy_id=st.STRATEGY_ID,
                       trading_day=self.d,warmup=[[1,2,1,1,"au",1,False,False,False,False,800,800,800,800]],
                       intervals=self.grid,warmup_through=2,
                       risk_limits=json.loads((st.ROOT/"risk_limits.json").read_text()),
                       settings=dict(multiplier=1000,tick=.02,price_pad_ticks=2,entry_timeout_seconds=4,
                                     **risk.execution_limits(json.loads((st.ROOT/"execution_limits.json").read_text()))))
        self.s=st.Session(self.plan,self.out,True)
        self.s.context=Mock()
        self.s.context.stra_get_undone.return_value=0
        self.s.context.stra_get_position.return_value=1
        self.s.context.stra_sell.return_value=[7]
        self.s.model.opened(intent(),800,self.grid[0][0])
        self.s.model.position.update(entry_day=self.d,first_adverse=0,armed=True)
        self.s.save()
        self.rows=dict(long=dict(prevol=1,newvol=0,preavail=1),short=dict(prevol=0,newvol=0))
        (self.out/'plan.json').write_text(json.dumps(self.plan))

    def test_restore(self):
        def get():
            return st.recovery.checkpoint(self.root,"a",self.plan['symbol'],self.d+1,self.rows,st.STRATEGY_ID)
        self.s.exit_reason="ema20"
        self.s.save()
        carry=get()
        self.assertEqual(carry["age"],"pre")
        other=self.root/'next'
        other.mkdir()
        recovered=st.Session(dict(self.plan,recovery=carry),other,True)
        self.assertEqual(recovered.exit_reason,"ema20")
        self.assertTrue(recovered.model.position["armed"])
        self.assertEqual(recovered.model.entries,1)
        self.rows["long"]["preavail"]=0
        with self.assertRaises(ValueError):get()
        self.rows["long"]["preavail"]=1
        self.s.order=dict(id=3)
        self.s.save()
        with self.assertRaises(ValueError):get()

    def test_flat_restart_replays_only_contiguous_bars(self):
        from dataclasses import astuple
        m = self.s.model
        m.position = None
        for n in range(180):
            c = 800 + n * .02
            m.close_bar(st.Bar(n,n+1,1,1,self.plan["symbol"],1,False,True,
                               False,False,c,c+.04,c-.04,c),False)
        m.entries, m.locked = 2, True
        self.s.last_end = m.history[-1].end
        self.s.save()
        rows = {k:dict(prevol=0,newvol=0) for k in ("long","short")}
        carry = st.recovery.checkpoint(self.root,"a",self.plan["symbol"],self.d,rows,st.STRATEGY_ID)
        bars = [st.Bar(*r,self.plan["symbol"],1,False,True,False,False,804,805,803,804)
                for r in self.grid]
        for name,provided,count in (("gap",[bars[0],bars[2]],1),("full",bars,3)):
            directory = self.root/name
            directory.mkdir()
            recovered = st.Session(dict(self.plan,recovery=carry,
                restart_bars=[list(astuple(b)) for b in provided]),directory,True)
            import copy
            baseline = copy.deepcopy(m)
            for bar in bars[:count]:
                baseline.close_bar(bar,False)
            self.assertEqual(vars(recovered.model),vars(baseline))
            self.assertEqual(recovered.last_end,bars[count-1].end)
            self.assertIsNone(recovered.pending)

    def test_broker(self):
        for side in [1,-1]:
            row=dict(BrokerID='b',InvestorID='u',ExchangeID='SHFE',InstrumentID='au2702',
                     TradingDay=str(self.d+1),OpenDate=str(self.d),Direction='0' if side==1 else '1',
                     Volume=1,HedgeFlag='1',OpenPrice=800)
            proof=st.recovery.proof(self.d+1,'au2702',dict(position=dict(side=side,entry_day=self.d,entry_price=800)))
            def verify():
                st.broker_orders.verify_positions([row],dict(broker_id='b',user_id='u'),self.d+1,proof)
            verify()
            row['OpenPrice']=799
            with self.assertRaises(ValueError):verify()

    def test_one_sided(self):
        s=self.s
        s.aligned=Mock(return_value=True)
        def quote(minute,bid,last):
            stamp=datetime.fromisoformat(f"2099-12-29T09:{minute:02d}:00+08:00")
            tick=dict(price=last,bid_price_0=bid,bid_qty_0=int(bid>0),ask_price_0=801,ask_qty_0=1,
                      trading_date=self.d,action_date=self.d,action_time=(900+minute)*100000,total_volume=minute)
            with patch("strategy_ctp.datetime",wraps=datetime) as clock:
                clock.now.return_value=stamp
                s.tick(tick,None)
        quote(1,0,797)
        self.assertEqual(s.exit_reason,"stop")
        s.context.stra_sell.assert_not_called()
        quote(2,799,800)
        s.context.stra_sell.assert_called_once()
        self.assertEqual(s.order['reason'],'stop')

    def test_boundary(self):
        s=self.s
        s.bars.current=2
        s.bars.first=False
        s.bars.prices=[799,800,799,799]
        for _ in range(2):
            s.finish_boundary(st.boundary(self.grid[2][1]))
        self.assertEqual(s.closed,1)
        self.assertEqual(s.exit_reason,"ema20")
        self.assertEqual(s.last_end,self.grid[2][1])

    def test_pre_stop_both_sides(self):
        s=self.s
        s.model.position=None
        for d in (1,-1):
            s.pending=intent(d)
            stop=s.pending["stop"]
            s.check_pre_stop(stop+d*.02)
            self.assertIsNotNone(s.pending)
            s.check_pre_stop(stop)
            self.assertIsNone(s.pending)
            s.pending=intent(d)
            s.check_pre_stop(stop-d*.02)
            self.assertIsNone(s.pending)
        self.assertEqual(s.model.entries,1)

    def test_cancel_racing_fill(self):
        s=self.s
        s.model.position=None
        s.bars.current=0
        s.order=dict(signal=intent(),id=17,reason="entry",buy=True,tag="entry",bar=0,submitted=10**10)
        s.check_pre_stop(797)
        s.check_pre_stop(796)
        s.context.stra_cancel.assert_called_once_with(17)
        s.report("on_trade",17,True,1,800,"entry")
        self.assertEqual(s.exit_reason,"late_or_invalid_fill")
        self.assertIsNotNone(s.model.position)

    def test_chase(self):
        from types import SimpleNamespace
        self.s.model.position=None
        self.s.send(SimpleNamespace(ask=800.10,bid=800.08),intent())
        self.assertIsNone(self.s.order)
        self.s.context.stra_buy.assert_not_called()

    def test_cost(self):
        self.assertFalse(self.s.risk.check(800,798,1))
        self.assertEqual(self.s.risk.check(800,796,1),"单笔风险超限")
        self.assertEqual(self.s.risk.check(800,804,-1),"单笔风险超限")
        with self.assertRaises(ValueError):risk.execution_limits({})
