"""Offline AU execution sensitivity. Does not simulate the CTP account limits or order queue."""
from evaluate_v3a import (pd, np, DATA, DEST, OUT, CAPITAL, Rule, EarlyExitPolicy,
                          v3a_entry, prepare, replay, evaluate, GROUPS)
from backtest import intrabar_path

def main():
    out=DEST/'execution_audit'
    out.mkdir(exist_ok=True)
    bars=prepare(data_path=DATA/'continuous/au.parquet').reset_index(drop=True)
    bars['atr14']=np.nan
    cost=pd.read_csv(OUT/'contract_costs.csv').set_index('product').loc['au']
    q={(r.contract,r.resume):r for r in pd.read_csv(DATA/'recovered.csv').itertuples()}
    rows=[]
    for cutoff,fee,slip,rev in [(0,0,1,False),(0,0,1,True),(0,1,1,False),(0,1,2,False),
                                (1455,0,1,False),(1455,1,1,False),(1455,1,2,False),(1450,0,1,False),(1450,1,1,False)]:
        if cutoff: assert bars[bars.end%10000==cutoff].day.nunique()==bars.day.nunique()
        mae=EarlyExitPolicy(Rule('mae_r','>=',.5,1),reverse_path=rev)
        def halt(bar):return bool(cutoff and cutoff<=bar.end%10000<=1500)
        def policy(p,b,filled,prev):return mae(p,b,filled,prev) or halt(b)
        def filt(bar,trend,entries,group):return v3a_entry(bar,trend,entries,group) and not halt(bar)
        fees=dict(byvolume=False,open=.0001,close=.0001,closetoday=.0001) if fee else dict(byvolume=True,open=cost.open,close=cost.close,closetoday=cost.closetoday)
        t,e,_=replay(bars,False,slip,early_exit=policy,reverse_path=rev,tick=cost.tick,multiplier=cost.multiplier,
                     fee_schedule=fees,recovered_quotes=q,repeat_ema20=True,second_band=True,entry_filter=filt)
        if not rows:
            pd.testing.assert_frame_equal(t,pd.read_csv(DEST/'au_trades.csv'),check_dtype=False,check_exact=False,atol=1e-7)
            base=t.copy()
        if cutoff: assert t.entry_day.eq(t.exit_day).all()
        t['cost']=t.fee+2*slip*cost.tick*cost.multiplier
        e=e.set_index('time')
        rows.append(dict(flat_time=cutoff,fee_model='1bp' if fee else 'archive',slip=slip,reverse_path=rev,
                         **evaluate(t,e.equity,e.day,CAPITAL)))
    x=pd.DataFrame(rows)
    x.to_csv(out/'scenarios.csv',index=False,encoding='utf-8-sig')
    print(x[['flat_time','fee_model','slip','reverse_path','net','cagr','dd_rate','pf','big3']].round(5).to_string(index=False))
    start=bars.set_index('start')
    end=bars.set_index('end')
    flags=[]
    for r in base.itertuples():
        b=start.loc[r.entry_time]
        p=end.loc[r.signal_end]
        d=1 if r.side=='Long' else -1
        tr=round((p.high if d==1 else p.low)+d*cost.tick,2)
        path=intrabar_path(b.open,b.high,b.low,b.close)
        before=path[:next(j for j,v in enumerate(path) if d*(v-tr)>=-1e-6)]
        extreme=p.low if d==1 else p.high
        flags.append(dict(carry=r.entry_day!=r.exit_day,signal_prev_day=p.day!=b.day,
             pre_stop=any(d*(v-r.stop)<=1e-6 for v in before),
             pre_break=any(d*(v-extreme)<-1e-6 for v in before),
             first_deep=r.group==GROUPS[0] and d*(extreme*p.factor-p.ema60)<=0,
             boundary_exit=r.reason in ['early_exit','ema20'] and r.exit_time%10000 in [230,1015,1130,1500],
             over_budget=round(r.initial_risk,2)>5000,loss_beyond_2R=r.r_multiple<-2))
    flags=pd.DataFrame(flags)
    # Fixed trade comparison only. No assumed fill if the contract changes.
    delay=[]
    for r in base[flags.boundary_exit].itertuples():
        j=bars.end.searchsorted(r.exit_time)
        if j+1>=len(bars) or bars.contract.iloc[j+1]!=r.contract:
            continue
        b=bars.iloc[j+1]
        d=1 if r.side=="Long" else -1
        px=round(b.open-d*cost.tick,2)
        charge=cost.open+(cost.closetoday if b.day==r.entry_day else cost.close)
        delay.append(dict(exit_time=r.exit_time,next_start=b.start,old_net=r.net,
                          net_difference=round((px-r.entry)*d*cost.multiplier-charge-r.net,2)))
    delta=pd.DataFrame(delay)
    print(delta.groupby(delta.exit_time%10000).net_difference.agg(["count","sum","min","max"]))
    delta.to_csv(out/"boundary.csv",index=False)
    print(flags.sum())
    print(base.groupby(flags.carry).net.agg(['count','sum']))
    pd.concat([base,flags],axis=1).to_csv(out/'trades.csv',index=False,encoding='utf-8-sig')
if __name__=='__main__': main()
