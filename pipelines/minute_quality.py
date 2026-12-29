"""Session calendar subset used by the strategy."""
import json
from pathlib import Path
from datetime import datetime, timedelta
from functools import lru_cache
NIGHT_MINUTES = dict(ag=330, au=330, cu=240, al=240, zn=240, pb=240,
                    ni=240, sn=240, ss=240, ao=240, ad=240,
                    rb=120, hc=120, bu=120, ru=120, fu=120, sp=120, br=120, wr=0)
AGGREGATION_REVISION=4

@lru_cache(maxsize=1)
def calendar():
    spec=json.loads(Path(__file__).with_name('trading_calendar_2026.json').read_text())
    closed=set()
    for start,end in spec['closed_ranges']:
        day=datetime.strptime(start,'%Y%m%d').date();last=datetime.strptime(end,'%Y%m%d').date()
        while day<=last:closed.add(day);day+=timedelta(days=1)
    # Prior-year dates are needed to determine the preceding session at New Year.
    ref=Path(__file__).resolve().parents[1]/'wondertrader-local/dist/wtpy/tools/ks2wtpy/references'
    historic=json.loads((ref/'wt_holidays_snapshot.json').read_text())['CHINA']
    extra=json.loads((ref/'extra_holidays_2023_2026.json').read_text())['CHINA']
    historic+=sum([v for year,v in extra.items() if int(year)<2026],[])
    closed.update(datetime.strptime(s,'%Y%m%d').date() for s in historic)
    return closed,set(spec['no_night_evenings'])

def trading_dates(start,end):
    first=datetime.strptime(str(start),'%Y%m%d').date();last=datetime.strptime(str(end),'%Y%m%d').date()
    if first.year<2021 or last.year>2026:raise ValueError('verified trading calendar only covers2021–2026')
    closed,_=calendar();out=[]
    while first<=last:
        if first.weekday()<5 and first not in closed:out.append(int(first.strftime('%Y%m%d')))
        first+=timedelta(days=1)
    return out

def night_date(exchange,product,date):
    if exchange!='SHFE' or not NIGHT_MINUTES[product]:return None
    day=datetime.strptime(str(date),'%Y%m%d').date()
    if day.year>2026:raise ValueError('verified night calendar requires update')
    closed,no_night=calendar();previous=day-timedelta(days=1)
    while previous.weekday()>=5 or previous in closed:previous-=timedelta(days=1)
    if previous.strftime('%Y%m%d') in no_night or (day-previous).days>3:return None
    return previous


def session_minutes(exchange, product):
    if exchange == 'SHFE':
        day = list(range(540, 615)) + list(range(630, 690)) + list(range(810, 900))
        night = list(range(1260, 1260 + NIGHT_MINUTES[product]))
    else:
        end = 915 if product in {'T', 'TF', 'TS', 'TL'} else 900
        day = list(range(570, 690)) + list(range(780, end))
        night = []
    return {'day': day, 'night': night}


def bucket_map(exchange, product, period, date=None):
    step = {'kline_5m': 5, 'kline_1h': 60}[period]
    result = {}
    source=session_minutes(exchange, product)
    if date is not None and night_date(exchange,product,date) is None:source['night']=[]
    if period=='kline_1h':
        minutes=source['night']+source['day'];night_set=set(source['night'])
        for offset,minute in enumerate(minutes):
            anchor=minutes[(offset//step)*step];clock=anchor%1440
            result[minute]=('night' if anchor in night_set else 'day',clock//60*100+clock%60)
        return result
    for session, minutes in source.items():
        for offset, minute in enumerate(minutes):
            start = minutes[(offset // step) * step] % 1440
            result[minute] = (session, start // 60 * 100 + start % 60)
    return result


