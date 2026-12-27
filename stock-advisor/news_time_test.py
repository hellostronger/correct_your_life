# -*- coding: utf-8 -*-
"""news_fetcher 时间戳口径的离线回归测试（不连库、不 import app）。

跑法：python news_time_test.py

为什么要有（2026-12-27 实测出来的，不是推演）：
  同花顺页面的 JSON-LD 里是 datePublished=2026-10-23T05:03:20.000Z（UTC），
  而解析器原来用**未锚定尾部**的正则去匹配前缀，把偏移静默丢掉、按北京时间
  理解 ⇒ 真实时刻（北京时间 13:03）被存成 05:03，**整整早 8 小时**，
  盘后/凌晨稿的交易日归属会直接错一天。
  另一侧：带偏移的串在中文相对时间解析器里**直接返回 None** ⇒ 一条真新闻被白丢。

这组测试把三条规矩钉死：
  1. 能识别偏移就一定尊重偏移（UTC 必须换算成北京）；
  2. 没有日期就不猜（裸 HH:MM 不许按「抓取当天」编）；
  3. 没有真值就不入库（不写 NULL，不让下游回退到 fetched_at）。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import news_fetcher as NF  # noqa: E402

N = 0
BJ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 27, 23, 0, tzinfo=BJ)


def ck(cond, label):
    global N
    N += 1
    if not cond:
        raise AssertionError('#%d %s' % (N, label))


# ---------------- 1. 带偏移的 ISO：偏移必须被尊重 ----------------

out = NF._normalize_pub_dt('2026-10-23T05:03:20.000Z')
ck(out == '2026-10-23T13:03:20+08:00',
   'UTC 的 Z 要换算成北京时间（实得 %s）' % out)

out = NF._normalize_pub_dt('2026-10-23T05:03:20+00:00')
ck(out == '2026-10-23T13:03:20+08:00',
   '+00:00 要换算成北京时间（实得 %s）' % out)

out = NF._normalize_pub_dt('2026-10-23T05:03:20+08:00')
ck(out == '2026-10-23T05:03:20+08:00',
   '+08:00 要原样保留墙钟（实得 %s）' % out)

out = NF._normalize_pub_dt('2026-10-23 13:03:20')
ck(out == '2026-10-23T13:03:20+08:00',
   '朴素串仍按北京墙钟理解（实得 %s）' % out)

out = NF._normalize_pub_dt('2026年12月12日')
ck(out == '2026-12-12T00:00:00+08:00',
   '中文日期仍按北京解析（实得 %s）' % out)

out = NF._normalize_pub_dt('1761200000000')
ck(out is not None and out.endswith('+08:00'),
   '13 位毫秒时间戳仍按 UTC 换算（实得 %s）' % out)


# ---------------- 2. 中文相对时间解析器：带偏移不再被丢 ----------------

out = NF._cn_relative_to_iso('2026-12-12T02:42:00+00:00', now=NOW)
ck(out == '2026-12-12T10:42:00+08:00',
   '带 +00:00 的串要换算而不是丢掉（实得 %s）' % out)

out = NF._cn_relative_to_iso('2026-12-12T02:42:00+08:00', now=NOW)
ck(out == '2026-12-12T02:42:00+08:00',
   '带 +08:00 的串要保留（实得 %s）' % out)

out = NF._cn_relative_to_iso('2026-12-12T02:42:00', now=NOW)
ck(out == '2026-12-12T02:42:00+08:00',
   '朴素 ISO 仍按北京解析（实得 %s）' % out)


# ---------------- 3. 没有日期就不猜 ----------------

out = NF._cn_relative_to_iso('00:50', now=NOW)
ck(out is None, '裸 HH:MM 不许按抓取当天编（实得 %s）' % out)

out = NF._cn_relative_to_iso('昨天16:23', now=NOW)
ck(out == '2026-12-26T16:23:00+08:00',
   '「昨天 HH:MM」口径不变（实得 %s）' % out)

out = NF._cn_relative_to_iso('3小时前', now=NOW)
ck(out == '2026-12-27T20:00:00+08:00',
   '「N 小时前」口径不变（实得 %s）' % out)

out = NF._cn_relative_to_iso('刚刚', now=NOW)
ck(out == '2026-12-27T23:00:00+08:00',
   '「刚刚」= 抓取时刻（实得 %s）' % out)

out = NF._cn_relative_to_iso('2026年12月12日', now=NOW)
ck(out == '2026-12-12T00:00:00+08:00',
   '中文日期口径不变（实得 %s）' % out)


# ---------------- 4. 页面抽取：UTC 的 datePublished 要落成北京 ----------------

html = '<script type="application/ld+json">{"datePublished": "2026-10-23T05:03:20.000Z"}</script>'
out = NF.extract_publish_time(html, now=datetime(2026, 12, 27, tzinfo=BJ))
ck(out == '2026-10-23T13:03:20+08:00',
   '页面 JSON-LD 的 UTC 要落成北京 13:03（实得 %s）' % out)

html_future = '<script type="application/ld+json">{"datePublished": "2027-06-01T05:03:20.000Z"}</script>'
out = NF.extract_publish_time(html_future, now=datetime(2026, 12, 27, tzinfo=BJ))
ck(out is None, '未来时间仍被闸门拦掉（实得 %s）' % out)


# ---------------- 5. 写入侧：不写 NULL、同文异址判重 ----------------

here = Path(__file__).resolve().parent
src = (here / 'news_fetcher.py').read_text(encoding='utf-8')
ck('pub = _pub_iso(it.get("publish_time"))' in src and 'if not pub:' in src,
   '主题轮入库前先判 publish_time 有没有真值')
ck('skipped_dup_title' in src and 'seen_titles' in src,
   'save_to_db 有同文异址判重（标题 + 12 小时窗口）')
ck('_parse_dt_offset_aware' in src,
   '偏移感知的解析器在（不许改回未锚定正则）')

xq = (here / 'xq_bridge.py').read_text(encoding='utf-8')
ck('fromtimestamp(int(ts) / 1000.0, tz=timezone.utc)' in xq,
   '雪球桥输出带偏移的 ISO')
ck('time.localtime(int(ts)' not in xq,
   '雪球桥不再用进程本地墙钟（容器 TZ 一变就差 8 小时）')

snap = (here / 'scripts' / 'snapshot.py').read_text(encoding='utf-8')
ck('COALESCE(publish_time' not in snap,
   '读侧不再用 fetched_at 兜底发布时间')
ck('publish_time IS NOT NULL' in snap,
   '读侧过滤掉没有发布时间的行')


# ---------------- 6. 未来时间闸：写入侧也必须有 ----------------

ck('skipped_future' in src and 'timedelta(hours=24)' in src,
   '写入侧有未来时间闸（渠道直接给的时间原来没有闸）')

dt = NF._parse_dt_offset_aware('2026-10-23T05:03:20.000Z')
ck(dt is not None and dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0,
   '带 Z 的串解析出来必须是 aware 的 UTC（实得 %r）' % dt)

dt = NF._parse_dt_offset_aware('2026-10-23 13:03:20')
ck(dt is not None and dt.tzinfo is None,
   '朴素串保持 naive（由 _bj_iso 按北京理解）（实得 %r）' % dt)

dt = NF._parse_dt_offset_aware('2026年12月12日')
ck(dt is None, '解析不了的串返回 None（不猜）（实得 %r）' % dt)

print('=' * 60)
print('新闻时间戳口径测试：%d/%d 通过' % (N, N))