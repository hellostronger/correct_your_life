# -*- coding: utf-8 -*-
"""实操亏损归因分析（一次性排查脚本，2026-12-13）。
从 101 PG 拉 sa_trades / sa_daily_pnl / sa_broker_cash_flows，经 101 data_service
取现价与日K，重算持仓、已实现/浮动盈亏，并把亏损拆成：
  市场(beta)带动 / 个股特质(alpha) / 交易成本 三块，并按买入时点、持有期分组。
用法：cd stock-advisor && python _loss_attribution.py
"""
import json, os, sys, bisect, datetime as dt
from collections import defaultdict
sys.stdout.reconfigure(encoding='utf-8')
import psycopg2
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cost_estimate as CE

DATA_SVC = 'http://101.43.25.101:8080'
FX_FALLBACK = 0.8531
OUT = os.path.dirname(os.path.abspath(__file__))

def db():
    return psycopg2.connect(host=os.getenv('DB_HOST'), port=int(os.getenv('DB_PORT')),
        user=os.getenv('DB_USERNAME'), password=os.getenv('DB_PASSWORD'),
        dbname=os.getenv('DB_DATABASE'), connect_timeout=15)

def is_hk(c): return len(c) == 5 and c.isdigit()
def tx(c):
    if is_hk(c): return 'hk' + c
    return ('sh' + c) if c.startswith(('6', '9', '5')) else ('sz' + c)
def secid(c):
    if is_hk(c): return '116.' + c
    return ('1.' + c) if c.startswith(('6', '9', '5')) else ('0.' + c)

def http_get(path, params, timeout=25):
    import urllib.request, urllib.parse
    url = DATA_SVC + path + '?' + urllib.parse.urlencode(params)
    rq = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    return json.loads(urllib.request.urlopen(rq, timeout=timeout).read().decode('utf-8', 'ignore'))

def parse_k(ks):
    o = {}
    for row in ks:
        p = row.split(',')
        try: o[p[0]] = float(p[2])
        except Exception: pass
    return o

def close_le(s, date):
    ks = sorted(s.keys()); i = bisect.bisect_right(ks, date) - 1
    return s[ks[i]] if i >= 0 else None

def high_le(s, date, win=90):
    ks = [k for k in sorted(s.keys()) if k <= date]
    return max(s[k] for k in ks[-win:]) if ks else None

def bucket(rel):
    if rel >= 0.90: return '1 追高(>=90%近90日高)'
    if rel >= 0.75: return '2 半山腰(75-90%)'
    if rel >= 0.55: return '3 下跌途中(55-75%)'
    return '4 深跌抄底(<55%)'

def load():
    c = db(); cur = c.cursor()
    cur.execute('SELECT code,name FROM sa_watchlist'); names = dict(cur.fetchall())
    cur.execute('SELECT id,code,trade_date,side,shares,price,note FROM sa_trades ORDER BY trade_date,id')
    tr = [[str(a), b, str(cc), d, e, (None if f is None else float(f)), g] for a,b,cc,d,e,f,g in cur.fetchall()]
    cur.execute('SELECT date,holdings_mv_cny,cash_cny,total_cny,day_pnl_cny,net_ext_flow_cny,positions_count FROM sa_daily_pnl ORDER BY date')
    dp = []
    for row in cur.fetchall():
        dp.append([str(row[0])] + [(None if v is None else float(v)) for v in row[1:5]]
                   + [(None if row[5] is None else float(row[5])), row[6]])
    cur.execute('SELECT cash_cny,reference_pnl_cny,asof_date,system_pnl_snapshot_cny FROM sa_account_anchors')
    anc = cur.fetchone(); c.close()
    return tr, dp, names, anc

def fetch_market(codes):
    from concurrent.futures import ThreadPoolExecutor
    out = {'quotes': {}, 'klines': {}}
    syms = [tx(c) for c in codes] + ['sh000300', 'sh000905', 'sh000001', 'sz399006', 'hkHSI', 'whHKDCNY']
    chunks = [syms[i:i+20] for i in range(0, len(syms), 20)]
    def qc(lst):
        try: return http_get('/quote', {'symbols': ','.join(lst)})
        except Exception: return {'quotes': {}}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for res in ex.map(qc, chunks): out['quotes'].update(res.get('quotes') or {})
    targets = [(c, secid(c)) for c in codes] + [('HS300','1.000300'),('ZZ500','1.000905'),('SSE','1.000001'),('CYB','0.399006'),('HSI','100.HSI')]
    def fk(t):
        name, sid = t
        for _ in range(3):
            try:
                p = http_get('/kline', {'secid': sid, 'days': 300})
                if p.get('klines'): return name, p['klines']
            except Exception: pass
        return name, []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for name, ks in ex.map(fk, targets): out['klines'][name] = ks
    return out

def main():
    tr, dp, names, anc = load()
    codes = sorted(set(r[1] for r in tr))
    mkt = fetch_market(codes)
    json.dump(mkt, open(os.path.join(OUT, '_loss_mkt_cache.json'), 'w', encoding='utf-8'), ensure_ascii=False)
    FX = float((mkt['quotes'].get('whHKDCNY') or {}).get('price') or FX_FALLBACK)
    K = {c: parse_k(v) for c, v in mkt['klines'].items()}
    HS300, HSI = K.get('HS300', {}), K.get('HSI', {})
    print('HKD/CNY =', FX, ' 交易 %d 笔 / %d 只标的' % (len(tr), len(codes)))
    # 1) 账务自洽
    bad = sum(1 for i in range(1, len(dp)) if dp[i][3] is not None and dp[i-1][3] is not None
              and abs(dp[i-1][3] + (dp[i][4] or 0) + (dp[i][5] or 0) - dp[i][3]) > 1)
    print('账务恒等式不成立天数:', bad, '/', len(dp)-1)
    if anc:
        cum = 0.0
        for r in dp:
            if r[4] is not None: cum += r[4]
            if r[0] == str(anc[2])[:10]: print('截至锚点日累计盈亏 %.0f（锚点手工基准 %.0f）' % (cum, float(anc[1]))); break
    # 2) FIFO 拆批
    lots = []
    groups = defaultdict(list)
    for r in tr: groups[r[1]].append(r)
    for code, ts in groups.items():
        fifo = []
        for t in sorted(ts, key=lambda x: (x[2], int(x[0]))):
            n, px, day = int(t[4] or 0), float(t[5] or 0), t[2][:10]
            if t[3] == 'buy': fifo.append([day, n, px])
            else:
                rem = n
                while rem > 0 and fifo:
                    l = fifo[0]; take = min(rem, l[1])
                    lots.append(dict(code=code, bd=l[0], sd=day, n=take, bp=l[2], sp=px, closed=True))
                    l[1] -= take; rem -= take
                    if l[1] <= 0: fifo.pop(0)
        for l in fifo:
            if l[1] > 0:
                lots.append(dict(code=code, bd=l[0], sd=None, n=l[1], bp=l[2],
                                 sp=(mkt['quotes'].get(tx(code)) or {}).get('price'), closed=False))
    # 3) 逐批归因
    tot_mkt = tot_alpha = tot_cost = tot_inv = 0.0
    per = defaultdict(lambda: dict(pnl=0.0, mkt=0.0, alpha=0.0, cost=0.0, invested=0.0))
    byb = defaultdict(lambda: dict(n=0, invested=0.0, pnl=0.0))
    for L in lots:
        code = L['code']; k = FX if is_hk(code) else 1.0
        B = HSI if is_hk(code) else HS300
        pnl = ((L['sp'] or 0) - L['bp']) * L['n']
        inv = L['bp'] * L['n']
        b0, b1 = close_le(B, L['bd']), (close_le(B, L['sd']) if L['sd'] else None)
        brt = (b1 / b0 - 1) if (b0 and b1) else None
        mktp = inv * brt if brt is not None else 0.0
        alpha = pnl - mktp
        mk = 'HK' if is_hk(code) else 'A'
        fee = CE.buy_fees(inv, CE.FeeConf(), mk)['total']
        if L['closed']: fee += CE.sell_fees(L['sp'] * L['n'], CE.FeeConf(), mk)['total']
        tot_mkt += mktp * k; tot_alpha += alpha * k; tot_cost += fee * k; tot_inv += inv * k
        c = per[code]; c['pnl'] += pnl * k; c['mkt'] += mktp * k; c['alpha'] += alpha * k; c['cost'] += fee * k; c['invested'] += inv * k
        h = high_le(K.get(code, {}), L['bd'])
        if h and L['bp']:
            g = bucket(L['bp'] / h); byb[g]['n'] += 1; byb[g]['invested'] += inv * k; byb[g]['pnl'] += pnl * k
    print()
    print('=== 亏损三分解（人民币）===')
    print('  个股特质 alpha %+10.0f' % tot_alpha)
    print('  市场/板块带动 %+10.0f' % tot_mkt)
    print('  交易成本       %+10.0f' % (-tot_cost))
    print('  合计           %+10.0f  (投入 %.0f)' % (tot_alpha + tot_mkt - tot_cost, tot_inv))
    print()
    print('=== 按买入时点分组 ===')
    for g in sorted(byb):
        a = byb[g]; print('  %-24s 批次 %3d  投入 %10.0f  盈亏 %+10.0f' % (g, a['n'], a['invested'], a['pnl']))
    print()
    print('=== 亏损 top12 ===')
    for code, c in sorted(per.items(), key=lambda x: x[1]['pnl'])[:12]:
        print('  %-8s %-10s 盈亏 %+10.0f  市场 %+9.0f  alpha %+9.0f' % (code, names.get(code, code)[:8], c['pnl'], c['mkt'], c['alpha']))
    json.dump({k: dict(v) for k, v in per.items()}, open(os.path.join(OUT, '_loss_per_code.json'), 'w', encoding='utf-8'), ensure_ascii=False)

def flat_report():
    """「不动 vs 实际操作」：用 trade_snapshot 模块自己的口径（快照日之后的操作）。"""
    import trade_snapshot as TS
    c = db(); cur = c.cursor()
    cur.execute('SELECT payload FROM sa_trade_snapshots ORDER BY date')
    snaps = [dict(r[0]) if isinstance(r[0], dict) else json.loads(r[0]) for r in cur.fetchall()]
    cur.execute('SELECT id,code,trade_date,side,shares,price FROM sa_trades ORDER BY trade_date,id')
    trades = [{'id': a, 'code': b, 'trade_date': cc, 'side': d, 'shares': e, 'price': f}
              for a, b, cc, d, e, f in cur.fetchall()]
    cur.execute('SELECT code,name FROM sa_watchlist'); names = dict(cur.fetchall())
    cur.execute('SELECT flow_date,side,amount,currency FROM sa_broker_cash_flows ORDER BY flow_date')
    flows = [{'date': str(a)[:10], 'side': b, 'amount': float(cc), 'currency': d}
             for a, b, cc, d in cur.fetchall()]
    c.close()
    if not snaps:
        print('没有快照'); return
    mkt = fetch_market(sorted(set(t['code'] for t in trades)))
    FX = float((mkt['quotes'].get('whHKDCNY') or {}).get('price') or FX_FALLBACK)
    prices = {}
    for sym, v in (mkt['quotes'] or {}).items():
        code = v.get('code') or (sym[2:] if len(sym) > 2 else sym)
        if v.get('price'): prices[code] = float(v['price'])
    print()
    print('=== 不动 vs 实际操作（trade_snapshot 模块口径）===')
    for snap in snaps[-3:]:
        rep = TS.build_report(snap, trades, prices, FX, names, cash_flows=flows)
        t = rep.get('totals') or {}; at = rep.get('attribution') or {}
        wr = rep.get('win_rate') or {}
        print('  快照 %s：不动 %+.0f (%+.2f%%) / 实际 %+.0f (%+.2f%%) / 差额 %+.0f' % (
            snap.get('date'), t.get('flat_gain_cny') or 0, t.get('flat_pct') or 0,
            t.get('real_gain_cny') or 0, t.get('real_pct') or 0, t.get('delta_cny') or 0))
        print('     买入 %d 笔 胜率 %.1f%% 贡献 %+.0f  /  卖出 %d 笔 胜率 %.1f%% 贡献 %+.0f' % (
            (wr.get('buy') or {}).get('count', 0), (wr.get('buy') or {}).get('win_rate', 0),
            (wr.get('buy') or {}).get('contribution_cny') or 0,
            (wr.get('sell') or {}).get('count', 0), (wr.get('sell') or {}).get('win_rate', 0),
            (wr.get('sell') or {}).get('contribution_cny') or 0))
        print('     结论：%s' % (at.get('verdict') or ''))


if __name__ == '__main__':
    main()
    flat_report()