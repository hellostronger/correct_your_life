import time, os, sys
import psycopg2

CONF = dict(host="101.43.25.101", port=5432, user="jqeval",
            password="jqeval123", dbname="dify")

def step(msg, fn):
    t = time.time()
    try:
        r = fn()
        print(f"[OK] {msg} {round(time.time()-t,1)}s -> {r}", flush=True)
        return r
    except Exception as e:
        print(f"[ERR] {msg} {round(time.time()-t,1)}s {type(e).__name__}: {e}", flush=True)
        return None

conn = psycopg2.connect(connect_timeout=15, **CONF)
conn.autocommit = True
cur = conn.cursor()

step("select 1", lambda: cur.execute("select 1") or "ok")

def q1():
    cur.execute("SELECT count(*) FROM sa_t_advisory_log")
    return cur.fetchone()
step("count rows", q1)

def q2():
    cur.execute("SELECT reltuples::bigint, pg_size_pretty(pg_total_relation_size('sa_t_advisory_log')) FROM pg_class WHERE relname='sa_t_advisory_log'")
    return cur.fetchone()
step("table stats", q2)

def q3():
    cur.execute("SELECT indexname, indexdef FROM pg_indexes WHERE tablename='sa_t_advisory_log'")
    return cur.fetchall()
step("indexes", q3)

def q4():
    cur.execute("SET statement_timeout='20s'")
    cur.execute("SELECT id, code, action, created_at FROM sa_t_advisory_log WHERE created_at >= %s ORDER BY created_at DESC, id DESC", ["2026-11-28 00:00:00"])
    rows = cur.fetchall()
    return f"{len(rows)} rows, newest={rows[0] if rows else None}"
step("t-log query (20s stmt timeout)", q4)

def q5():
    cur.execute("SELECT max(created_at), min(created_at) FROM sa_t_advisory_log")
    return cur.fetchone()
step("created_at range", q5)

def q6():
    cur.execute("""SELECT a.pid, a.state, a.wait_event_type, a.wait_event, now()-a.query_start AS dur,
                   left(a.query,120) FROM pg_stat_activity a
                   WHERE datname='dify' AND state <> 'idle' ORDER BY a.query_start""")
    return cur.fetchall()
step("active queries on dify", q6)

def q7():
    cur.execute("""SELECT relname, n_live_tup, n_dead_tup, last_analyze, last_autoanalyze
                   FROM pg_stat_user_tables WHERE relname='sa_t_advisory_log'""")
    return cur.fetchall()
step("table stats2", q7)
cur.close(); conn.close()
