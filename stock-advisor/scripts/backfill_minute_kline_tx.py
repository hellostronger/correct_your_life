# -*- coding: utf-8 -*-
"""腾讯源港股 1 分钟 K 回填 —— 东财对本机 IP 限流时的备用源。

2026-12-27：东财 push2his 对本机 IP 限流（RemoteDisconnected），12 个交易日补不上。
腾讯 appstock/app/day/query 可用，返回多日历史 1 分钟 K。

口径（与东财对齐，五条实测踩出来的）：
  1) 只取港股连续交易时段 09:30~12:00 / 13:00~16:00（腾讯原始含 09:00~09:29 盘前竞价，
     无真实成交，必须剔除，否则第一根 bar_time 落在 09:00）；
  2) **分组不能直接用 (mm-1)//5** —— 港股上午 09:30~12:00 只有 150 分钟，
     (mm-1)//5 会算出 09:60 这种非法时刻（12:00 那组）。
     ⇒ 用「上午/下午各自的经过分钟数 // 5」分组：
        上午 idx = (hh*60+mm - 9*60-30) // 5，bar_time = 09:35 + 5*idx；
        下午 idx = (hh*60+mm - 13*60) // 5，bar_time = 13:05 + 5*idx。
  3) **腾讯 16:00 那根价格不可信** —— 实测 12-18 15:59=208.60 而腾讯 16:00=218.80
     （日K收盘 209.00），12-23 同理（15:59=243.00 -> 腾讯 241.00，日K 245.40）。
     但 16:00 的**累计量是对的**。
  4) **末根收盘价用日K收盘价覆盖**：日K收盘是收盘集合竞价的成交价，1 分钟接口拿不到。
     实测腾讯分时最高/最低与日K高度吻合（差 0.2~1.4），只有收盘价对不上。
  5) vol/amt：腾讯是累计量 => 差分还原区间量；bar_time = 该 5 分钟结束时刻
     （与东财同口径）；source 标 tx 区分来源。
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys
import time

import requests

BASE = pathlib.Path(__file__).resolve().parent.parent


def load_db_conf():
    env_file = BASE.parent / '.env'
    conf = {
        'host': os.environ.get('DB_HOST', '127.0.0.1'),
        'port': int(os.environ.get('DB_PORT', '5432')),
        'user': os.environ.get('DB_USERNAME', 'postgres'),
        'password': os.environ.get('DB_PASSWORD', ''),
        'dbname': os.environ.get('DB_DATABASE', 'postgres'),
    }
    if env_file.exists():
        for line in env_file.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if '=' not in line or line.startswith('#'):
                continue
            key, _, value = line.partition('=')
            key, value = key.strip(), value.strip()
            mapping = {'DB_HOST': 'host', 'DB_PORT': 'port', 'DB_USERNAME': 'user',
                       'DB_PASSWORD': 'password', 'DB_DATABASE': 'dbname'}
            if key in mapping:
                conf[mapping[key]] = int(value) if mapping[key] == 'DB_PORT' else value
    return conf


HEADERS = {'User-Agent': ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
                        'AppleWebKit/537.36 (KHTML, like Gecko) '
                        'Chrome/126.0 Safari/537.36')}


def in_session(t):
    if len(t) < 4:
        return False
    hh = int(t[:2])
    mm = int(t[2:4])
    if hh == 9:
        return mm >= 30
    if 10 <= hh <= 11:
        return True
    if hh == 12:
        return mm == 0
    if 13 <= hh <= 15:
        return True
    return False


def fetch_days(code, session):
    url = 'https://ifzq.gtimg.cn/appstock/app/day/query'
    r = session.get(url, timeout=25, headers=HEADERS,
                    params={'code': 'hk' + code})
    r.raise_for_status()
    j = r.json() or {}
    blk = ((j.get('data') or {}).get('hk' + code) or {}).get('data') or []
    out = {}
    for b in blk:
        d = str(b.get('date') or '')
        if len(d) == 8:
            d = d[0:4] + '-' + d[4:6] + '-' + d[6:8]
        parsed = []
        for line in (b.get('data') or []):
            p = str(line).split()
            if len(p) < 3:
                continue
            t = p[0]
            if not in_session(t):
                continue
            try:
                parsed.append((t, float(p[1]), float(p[2]),
                               float(p[3]) if len(p) > 3 else 0.0))
            except ValueError:
                continue
        if parsed:
            out[d] = parsed
    return out


def to_5min(rows, kline_close=None):
    """1 分钟 -> 5 分钟 bar（bar_time = 该组结束时刻）。"""
    groups = {}
    order = []
    prev_cv = None
    prev_ca = None
    for t, px, cv, ca in rows:
        hh = int(t[:2])
        mm = int(t[2:4])
        mins = hh * 60 + mm
        if mins < 13 * 60:
            idx = (mins - (9 * 60 + 30)) // 5
            end = 9 * 60 + 35 + idx * 5
        else:
            idx = (mins - 13 * 60) // 5
            end = 13 * 60 + 5 + idx * 5
        key = '%02d:%02d' % (end // 60, end % 60)
        dv = cv - prev_cv if prev_cv is not None else cv
        da = ca - prev_ca if prev_ca is not None else ca
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append({'px': px, 'dv': dv, 'da': da})
        prev_cv = cv
        prev_ca = ca
    out = []
    for key in order:
        g = groups[key]
        prices = [x['px'] for x in g]
        out.append({'t': key, 'o': prices[0], 'h': max(prices),
                    'l': min(prices), 'c': prices[-1],
                    'v': sum(x['dv'] for x in g),
                    'amt': sum(x['da'] for x in g)})
    if out and kline_close is not None:
        kc = float(kline_close)
        out[-1]['c'] = kc
        out[-1]['h'] = max(out[-1]['h'], kc)
        out[-1]['l'] = min(out[-1]['l'], kc)
    return out


def save(conn, code, day, bars):
    sql = ('INSERT INTO sa_kline_minute (code, klt, bar_time, open, high, low,'
           ' close, volume, amount, source, fetched_at)'
           ' VALUES (%s, 5, %s, %s, %s, %s, %s, %s, %s, ' + chr(39) + 'tx' + chr(39) + ', now())'
           ' ON CONFLICT (code, klt, bar_time) DO UPDATE SET'
           ' open=EXCLUDED.open, high=EXCLUDED.high, low=EXCLUDED.low,'
           ' close=EXCLUDED.close, volume=EXCLUDED.volume,'
           ' amount=EXCLUDED.amount, source=EXCLUDED.source, fetched_at=now()')
    n = 0
    with conn.cursor() as cur:
        for b in bars:
            cur.execute(sql,
                        (code, day + ' ' + b['t'] + ':00', b['o'], b['h'], b['l'],
                         b['c'], b['v'], b['amt']))
            n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument('--codes', required=True)
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()

    import psycopg2
    conn = psycopg2.connect(connect_timeout=20, **load_db_conf())
    cur = conn.cursor()
    session = requests.Session()
    session.trust_env = False
    total = 0
    for code in [c.strip() for c in args.codes.split(',') if c.strip()]:
        try:
            days = fetch_days(code, session)
        except Exception as exc:
            print('  [FAIL] %s 取数失败：%s' % (code, str(exc)[:90]))
            continue
        print('%s 腾讯返回 %d 天：%s' % (code, len(days), sorted(days)))
        for day in sorted(days):
            cur.execute('SELECT close FROM sa_hk_kline WHERE code=%s AND trade_date=%s',
                        (code, day))
            row = cur.fetchone()
            kclose = float(row[0]) if row else None
            bars = to_5min(days[day], kclose)
            if not bars:
                continue
            if args.dry_run:
                print('   %s %d根 首=%s 末=%s(%.2f) 日K=%s 量=%.0f'
                      % (day, len(bars), bars[0]['t'], bars[-1]['t'], bars[-1]['c'],
                         ('%.2f' % kclose) if kclose is not None else '-',
                         sum(b['v'] for b in bars)))
                continue
            try:
                n = save(conn, code, day, bars)
                conn.commit()
                total += n
                print('   %s 写入 %d 根（末根收盘 %.2f = 日K）'
                      % (day, n, bars[-1]['c']))
            except Exception as exc:
                conn.rollback()
                print('   [FAIL] %s 写库：%s' % (day, str(exc)[:90]))
        time.sleep(1.5)
    if not args.dry_run:
        print('合计写入 %d 根' % total)
    return 0


if __name__ == '__main__':
    sys.exit(main())
