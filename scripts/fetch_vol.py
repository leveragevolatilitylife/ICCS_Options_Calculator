#!/usr/bin/env python3
"""Fetch Cboe delayed quotes (VIX, VIX history, option chains) and write data/vol.json.
Runs on GitHub Actions so the browser never needs cross-site access. Standard library only."""
import json, os, re, sys, time, zipfile, urllib.request, datetime as dt

BASE = 'https://cdn.cboe.com/api/global/delayed_quotes/'
TICKERS = ['SPY', 'QQQ', 'SOXX', 'IWM', 'TLT', 'GLD']   # edit this list to track more underlyings
INDEX = {'SPX': '_SPX', 'RUT': '_RUT', 'NDX': '_NDX'}
HDRS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept': 'application/json, text/plain, */*', 'Accept-Language': 'en-US,en;q=0.9',
        'Referer': 'https://www.cboe.com/', 'Origin': 'https://www.cboe.com'}
OCC = re.compile(r'^([A-Z0-9]+?)(\d{6})([CP])(\d{8})$')


def serial(n):
    return (dt.date(1899, 12, 30) + dt.timedelta(days=int(n))).isoformat()

def open_positions(path='data/positions.json'):
    """Open trades from data/positions.json (the site owner's own positions)."""
    with open(path, encoding='utf-8') as fh:
        j = json.load(fh)
    out = []
    for q in j.get('positions', []):
        if q.get('status') != 'open': continue
        if q.get('type') == 'IC':
            out.append({'type': 'IC', 'ticker': str(q['ticker']).upper(), 'near': q['expiry'], 'far': None,
                        'lp': q.get('lp'), 'sp': q.get('sp'), 'sc': q.get('sc'), 'lc': q.get('lc')})
        elif q.get('type') == 'CAL':
            out.append({'type': 'CAL', 'ticker': str(q['ticker']).upper(), 'near': q['expiry'], 'far': q.get('farExpiry'),
                        'lp': None, 'sp': q.get('K'), 'sc': None, 'lc': None})
    return out

def wanted_legs(pos):
    """Return [(ticker, 'YYYY-MM-DD', 'P'|'C', strike)] for every leg we need to price."""
    legs = set()
    for p in pos:
        if p['type'] == 'IC':
            for t, k in (('P', 'lp'), ('P', 'sp'), ('C', 'sc'), ('C', 'lc')):
                if p[k]: legs.add((p['ticker'], p['near'], t, p[k]))
        else:
            K = p['sp'] or p['lp']
            if K:
                legs.add((p['ticker'], p['near'], 'P', K))
                if p['far']: legs.add((p['ticker'], p['far'], 'P', K))
    return sorted(legs)

def f(x):
    try:
        v = float(x); return v if v == v else None
    except (TypeError, ValueError):
        return None

def leg_quotes(chains_raw, legs):
    out = []
    for (tk, date, ty, K) in legs:
        d = chains_raw.get(tk)
        if not d: continue
        for o in d.get('options', []):
            m = OCC.match(o.get('option', ''))
            if not m or m.group(3) != ty or m.group(1) != tk: continue  # 排除 SPYW、SPY1 等不同根代號的合約
            if '20%s-%s-%s' % (m.group(2)[:2], m.group(2)[2:4], m.group(2)[4:6]) != date: continue
            if abs(int(m.group(4)) / 1000 - K) > 1e-6: continue
            bid, ask, iv = f(o.get('bid')), f(o.get('ask')), f(o.get('iv'))
            mid = round((bid + ask) / 2, 4) if bid is not None and ask is not None and ask > 0 else None
            if not (ask and ask > 0): continue  # 沒有報價的不收，避免蓋掉真正的報價
            out.append({'sym': tk, 'date': date, 'type': ty, 'K': K, 'bid': bid, 'ask': ask, 'mid': mid, 'iv': round(iv * 100, 2) if iv else None})
    return out

def get(path, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(BASE + path, headers=HDRS)
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except Exception as e:
            last = e; time.sleep(2 + 3 * i)
    raise last

def pct_rank(closes, v):
    a = [x for x in closes if x and x > 0]
    return None if len(a) < 120 else round(sum(1 for x in a if x < v) / len(a) * 100, 1)

def vix_block():
    q = get('quotes/_VIX.json')['data']
    px = float(q['current_price'])
    hist = []
    try:
        h = get('charts/historical/_VIX.json')['data']
        arr = h if isinstance(h, list) else h.get('data', [])
        hist = [float(r.get('close', r.get('Close', 0)) or 0) for r in arr][-252:]
    except Exception as e:
        print('VIX history failed:', e, file=sys.stderr)
    return {'v': px, 't': str(q.get('last_trade_time', ''))[:16], 'pct': pct_rank(hist, px), 'n': len([x for x in hist if x > 0])}

def chain_block(sym, today, raw=None):
    d = get('options/%s.json' % INDEX.get(sym, sym))['data']
    if raw is not None: raw[sym] = d
    spot = float(d['current_price'])
    puts = []
    for o in d.get('options', []):
        m = OCC.match(o.get('option', ''))
        if not m or m.group(3) != 'P':
            continue
        iv = float(o.get('iv') or 0)
        if iv <= 0:
            continue
        date = '20%s-%s-%s' % (m.group(2)[:2], m.group(2)[2:4], m.group(2)[4:6])
        K = int(m.group(4)) / 1000
        if not (0.8 * spot <= K <= 1.2 * spot):
            continue
        if (dt.date.fromisoformat(date) - today).days > 200:
            continue
        puts.append([date, K, round(iv * 100, 2)])
    return {'spot': spot, 'puts': puts}

def main(out='data/vol.json'):
    today = dt.datetime.now(dt.timezone.utc).date()
    res = {'updated': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'), 'source': 'Cboe delayed quotes', 'chains': {}}
    try:
        res['vix'] = vix_block()
    except Exception as e:
        res['vixErr'] = str(e); print('VIX failed:', e, file=sys.stderr)
    try:
        pos = open_positions()
    except Exception as e:
        pos = []; print('positions read failed:', e, file=sys.stderr)
    legs = wanted_legs(pos); raw = {}
    tickers = list(dict.fromkeys(TICKERS + [l[0] for l in legs]))
    for s in tickers:
        try:
            res['chains'][s] = chain_block(s, today, raw)
        except Exception as e:
            res.setdefault('chainErr', {})[s] = str(e); print(s, 'failed:', e, file=sys.stderr)
    res['legs'] = leg_quotes(raw, legs)
    if 'vix' not in res and not res['chains']:
        sys.exit('nothing fetched')
    os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(res, f, separators=(',', ':'), ensure_ascii=False)
    print('wrote', out)

if __name__ == '__main__':
    main(*sys.argv[1:])
