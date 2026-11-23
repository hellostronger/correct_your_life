/* 分钟K线蜡烛图：前端渲染离线验证（stub DOM + canvas，跑 index.html 里的真函数）。
   跑法：node kline_candle_render_test.js
   用 new Function（同 realm）——vm 跨 realm 共享对象在 async 边界会分裂（踩过）。 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 分钟K线蜡烛图（2026-11-23）');
const b = html.indexOf('async function addWatch()');
assert(a > 0 && b > a, '前端分钟K线函数段存在');
const code = html.slice(a, b);

const els = {};
const apiCalls = [];
const toasts = [];
const ctxCalls = [];
const ctxSets = {};
const ctxProxy = new Proxy({}, {
  get(t, k) {
    if (k in t) return t[k];
    return (...args) => { ctxCalls.push(k); return undefined; };
  },
  set(t, k, v) { ctxSets[k] = v; ctxCalls.push('set:' + k); return true; }
});
function $(id) {
  if (!els[id]) els[id] = {
    textContent: '', innerHTML: '', value: '', clientWidth: 900, style: {},
    parentElement: { clientWidth: 900 },
    getContext: () => ctxProxy
  };
  return els[id];
}
const CSS = { '--up': '#d92d2d', '--down': '#0f9d58', '--border': '#e3e7ee', '--text-3': '#8b95a7' };
const document = { documentElement: {} };
const Q = {
  ok: true, code: '600519', name: '贵州茅台', date: '2026-11-20', klt: 5,
  from_cache: false, source: 'sina',
  bars: [
    { t: '09:35', o: 1450.89, h: 1459.0, l: 1449.6, c: 1452.9, v: 1346, amt: 1 },
    { t: '09:40', o: 1452.9, h: 1453.0, l: 1443.02, c: 1447.72, v: 900.5, amt: 2 },   // 阴线
    { t: '09:45', o: 1447.72, h: 1452.0, l: 1446.0, c: 1451.0, v: 500, amt: 3 }       // 阳线
  ]
};
const esc = s => String(s == null ? '' : s);
const cls = v => (typeof v === 'number' ? (v > 0 ? 'up' : v < 0 ? 'down' : '') : '');
const signed = v => (typeof v === 'number' && v > 0 ? '+' : '') + (v == null ? '—' : v);
const toastErr = m => { toasts.push(m); };
async function api(url) { apiCalls.push(url); return Q; }

const factory = new Function('$', 'esc', 'cls', 'signed', 'toastErr', 'api',
  'document', 'window', 'getComputedStyle', 'encodeURIComponent',
  code + '\n;return { loadKlineCandle, renderKlineCandle, drawKlineCandles };');
const app = factory($, esc, cls, signed, toastErr, api, document,
  { devicePixelRatio: 2 }, () => ({ getPropertyValue: k => CSS[k.trim()] || '' }),
  encodeURIComponent);

(async () => {
  // 1) 渲染：summary + canvas 调用
  app.renderKlineCandle(Q);
  const summary = $('kc-summary').innerHTML;
  assert(summary.includes('贵州茅台') && summary.includes('2026-11-20'), 'summary 股票+日期');
  assert(summary.includes('3 根') && summary.includes('5 分钟K'), 'bar 数与周期');
  assert(summary.includes('新浪源（经101）· 已落库'), '非缓存标记');
  assert($('kc-cv').width === 1800 && $('kc-cv').height === 640, 'canvas 按 DPR=2 放大');
  for (const k of ['clearRect', 'setTransform', 'moveTo', 'lineTo', 'stroke',
                   'fillRect', 'fillText']) {
    assert(ctxCalls.includes(k), 'canvas 调用了 ' + k);
  }
  // 3 根 bar → 3 实体 + 3 量柱 = 6 次 fillRect
  assert((ctxCalls.filter(k => k === 'fillRect')).length === 6, '蜡烛实体+量柱各 3 次');

  // 2) 红涨绿跌：fillStyle 出现过 --up 红与 --down 绿
  assert(ctxSets.fillStyle === '#d92d2d' || Object.values(ctxSets).includes('#d92d2d'),
    '阳线/标注用红');
  assert(Object.values(ctxSets).includes('#0f9d58'), '阴线/标注用绿');

  // 3) 缓存命中标记
  const q2 = JSON.parse(JSON.stringify(Q));
  q2.from_cache = true; q2.source = 'db';
  app.renderKlineCandle(q2);
  assert($('kc-summary').innerHTML.includes('已落库直读（本次未请求数据源）'), '缓存命中标记');

  // 4) 错误路径
  app.renderKlineCandle({ ok: false, error: '该日期在数据窗口之外或非交易日' });
  assert($('kc-summary').textContent.includes('窗口之外'), '错误文案透出');

  // 5) 输入校验拦截
  $('kc-code').value = ''; $('kc-date').value = '2026-11-20';
  await app.loadKlineCandle();
  assert(toasts.some(t => t.includes('股票代码')), '空代码拦截');
  $('kc-code').value = '600519'; $('kc-date').value = '';
  await app.loadKlineCandle();
  assert(toasts.some(t => t.includes('选择日期')), '空日期拦截');

  // 6) 请求串（数据源开关默认 remote）
  $('kc-code').value = '600519'; $('kc-date').value = '2026-11-20';
  $('kc-klt').value = '5';
  apiCalls.length = 0;
  await app.loadKlineCandle();
  await new Promise(r => setTimeout(r, 0));
  assert(apiCalls.length === 1 && apiCalls[0] === '/api/kline-candle?code=600519&date=2026-11-20&klt=5&src=remote',
    '请求参数齐备: ' + apiCalls[0]);
  // 切本地源 → src=local
  $('kc-src').value = 'local';
  apiCalls.length = 0;
  await app.loadKlineCandle();
  await new Promise(r => setTimeout(r, 0));
  assert(apiCalls[0].endsWith('&src=local'), '本地源显式传 src=local');

  console.log('kline_candle_render_test: 全过');
})().catch(e => { console.error(e); process.exit(1); });
