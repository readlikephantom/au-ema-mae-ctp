"""V3-A R13. Run with local continuous data. R is the planned risk before fill."""
from evaluate_v3a import (pd,np,DATA,OUT,DEST,CAPITAL,prepare,replay,EarlyExitPolicy,
                          Rule,v3a_entry,evaluate)
from concurrent.futures import ProcessPoolExecutor
out=DEST/'chase'
schedule=pd.read_csv(OUT/'contract_costs.csv').set_index('product')
class Input:
    def __init__(self,df):self.rows=list(df.itertuples(index=False))
    def itertuples(self,index=False):return iter(self.rows)
def study(code):
    cost=schedule.loc[code]
    bars=Input(prepare(data_path=DATA/'continuous'/f'{code}.parquet').assign(atr14=np.nan))
    fees={k:float(cost[k]) for k in ['open','close','closetoday']}
    fees['byvolume']=bool(cost.byvolume)
    quotes={(r.contract,r.resume):r for r in pd.read_csv(DATA/'recovered.csv').itertuples()}
    scenarios=[('standard',1,False,None),('gap_only',1,False,None)]
    if code=='au': scenarios+= [('reverse',1,True,None),('slip2',2,False,None),('five_ticks',1,False,5),('sessions',1,False,5)]
    excluded={b.start for i,b in enumerate(bars.rows) if not i or bars.rows[i-1].end!=b.start
              or i+1==len(bars.rows) or bars.rows[i+1].start!=b.end}
    rows=[]
    for mode,slip,rev,hard in scenarios:
        for name,cap in [('old',None),('R13',None),('0.1R',.1),('0.25R',.25),('0.5R',.5)]:
            info={}
            def allow(o,b,px):
                distance=round(o.side*(px-o.trigger)/cost.tick)
                risk=round(abs(o.trigger-o.stop)/cost.tick)
                gap=round(o.side*(b.open-o.trigger)/cost.tick)>0
                ok=(mode!="sessions" or b.start not in excluded) and (hard is None or distance<=hard) and (cap is None or (mode=="gap_only" and not gap) or distance<=cap*risk+1e-8)
                info[b.start]=dict(gap=gap,chase=distance/risk,ok=ok)
                return ok
            t,e,_=replay(bars,False,slip,early_exit=EarlyExitPolicy(Rule('mae_r','>=',.5,1),rev),
                reverse_path=rev,tick=float(cost.tick),multiplier=float(cost.multiplier),fee_schedule=fees,
                recovered_quotes=quotes,repeat_ema20=True,second_band=True,entry_filter=v3a_entry,
                invalidate=name!='old',fill_filter=allow)
            if mode=='standard' and name=='old':
                pd.testing.assert_frame_equal(t,pd.read_csv(DEST/f'{code}_trades.csv'),check_dtype=False,check_exact=False,atol=1e-7)
            if mode=='standard' and code=='au' and name=='R13':
                t.to_csv(out/'au_R13_trades.csv',index=False)
            t['gap']=[info[k]['gap'] for k in t.entry_time]
            t['chase']=[info[k]['chase'] for k in t.entry_time]
            t['cost']=t.fee+2*slip*cost.tick*cost.multiplier
            e=e.set_index('time')
            if name=='R13':base=t.copy()
            if name=='old':base=t.copy()
            gap=t[t.gap]
            rejected=base[base.chase.gt(cap+1e-9)&(base.gap if mode=="gap_only" else True)] if cap else base.iloc[:0]
            lost=base[base.r_multiple.ge(3)&~base.entry_time.isin(t.entry_time)]
            rows.append(dict(code=code,mode=mode,rule=name,blocked=sum(not v['ok'] for v in info.values()),
                gap_first=(gap.stage==1).sum(),gap_first_net=gap.loc[gap.stage==1,'net'].sum(),gap_1r=gap.r_multiple.ge(1).sum(),gap_n=len(gap),gap_losses=gap.net.clip(upper=0).sum(),gap_net=gap.net.sum(),gap_big=gap.r_multiple.ge(3).sum(),
                cut=len(rejected),cut_gap=rejected.gap.sum(),gap_cut_loss=rejected[rejected.gap].net.clip(upper=0).sum(),gap_cut_profit=rejected[rejected.gap].net.clip(lower=0).sum(),gap_cut_big=rejected[rejected.gap].r_multiple.ge(3).sum(),cut_net=rejected.net.sum(),cut_big=rejected.r_multiple.ge(3).sum(),
                lost_big=len(lost),late=t.loc[t.exit_day>=20250101,'net'].sum(),
                **evaluate(t,e.equity,e.day,CAPITAL)))
            if mode=='standard' and code=='au' and name=='R13':
                gap.to_csv(out/'au_gaps.csv',index=False)
    print(code,flush=True)
    return rows
if __name__=='__main__':
    out.mkdir(exist_ok=True)
    with ProcessPoolExecutor(3) as pool:
        data=pd.DataFrame([r for batch in pool.map(study,sorted(schedule.index,key=lambda x:x!='au')) for r in batch])
    data.to_csv(out/'comparison.csv',index=False,encoding='utf-8-sig')
