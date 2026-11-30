/* 日内总资产变化：前端渲染离线验证（stub DOM + canvas 跑真函数，不启浏览器）。
   跑法：node intraday_assets_render_test.js
   抽取段与 daily_assets_render_test.js 相同（含两套视图函数），避免整页顶层 DOM 依赖。 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 每日账户真实总资产曲线');
const b = html.indexOf('async function loadHoldings()');
assert(a > 0 && b > a, '前端新增函数段存在');
const code = html.slice(a, b);
assert(code.includes('renderIntradayAssets') && code.includes('drawIntradayCurve')
  && code.includes('setDaView'), '日内函数在该段内');

const els = {};
const calls = [];
const ctx = new Proxy({}, {
  get(t, k) { return (k in t) ? t[k] : (...args) => calls.push(k); },
  set(t, k, v) { t[k] = v; return true; }
});
function $(id) {
  if (!els[id]) els[id] = {
    textContent: '', innerHTML: '', value: '', clientWidth: 900,
    parentElement: { clientWidth: 900 }, style: {}, cssText: '',
    getContext: () => ctx, classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {}, removeEventListener() {},
    getBoundingClientRect: () => ({ left: 0, width: 900 })
  };
  return els[id];
}

const pts = [];
for (let i = 0; i < 90; i++) {
  const t = `${String(9 + Math.floor(i / 60)).padStart(2, '0')}:${String(i % 60).padStart(2, '0')}`;
  pts.push({ t, total_cny: 500000 + i * 15, mv_cny: 300000 + i * 10, cash_cny: 200000 });
}
const intradayPayload = {
  ok: true, ready: true, date: '2026-11-28', source: '分时（1 分钟，经101）',
  klt: null, fx: 0.85, fx_source: 'quote', is_today: true, stale_min: 2,
  prev_close_total_cny: 500000, change_vs_prev_close_cny: 1335,
  change_vs_open_cny: 1335 - 400,
  peak: { t: pts[pts.length - 1].t, total_cny: pts[pts.length - 1].total_cny },
  lowest: { t: pts[0].t, total_cny: pts[0].total_cny },
  points: pts, missing_codes: [],
  notes: ['现金按成交记录价分段（未计佣金/费用）']
};
const dailyPayload = {
  ok: true, ready: true, month: '2026-11', fx: 0.85, fx_source: 'quote',
  rows: [{ date: '2026-11-27', holdings_mv_cny: 100, cash_cny: 10, total_cny: 110, day_change_cny: null },
         { date: '2026-11-28', holdings_mv_cny: 90, cash_cny: 30, total_cny: 120, day_change_cny: 10 }],
  peak: { date: '2026-11-28', total_cny: 120, holdings_mv_cny: 90, cash_cny: 30 },
  lowest: { date: '2026-11-27', total_cny: 110 },
  month_change_cny: 10, anchor_check: { skipped: 'x' }, negative_cash_days: [],
  notes: ['真实总资产 = 当日持仓市值 + 真实现金']
};

let lastUrl = '';
const sandbox = {
  $, esc: s => String(s == null ? '' : s), cls: () => '', signed: v => String(v),
  fmt: v => String(v),
  api: async url => { lastUrl = url; return url.includes('intraday-assets') ? intradayPayload : dailyPayload; },
  getComputedStyle: () => ({ getPropertyValue: () => '#2f62f4' }),
  window: { devicePixelRatio: 2 }, document: { documentElement: {} },
  setInterval: () => 42, clearInterval: () => {},
  encodeURIComponent, Math, Number, Date, String, Array, Object, JSON, console,
  Date: Date
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

(async () => {
  // 1) 日内正常渲染：摘要/表格/画布
  await sandbox.loadIntradayAssets('2026-11-28');
  assert(lastUrl.includes('/api/intraday-assets?date=2026-11-28'), '请求日内端点带日期');
  const summary = $('da-summary').innerHTML;
  assert(summary.includes('日内') && summary.includes('分时'), '摘要含视图与来源');
  assert(summary.includes('1335'), '摘要含较昨收金额');
  assert(summary.includes('2 分钟前'), '今天视图显示数据延迟');
  const body = $('ia-body').innerHTML;
  const nRows = (body.match(/<tr/g) || []).length;
  assert(nRows === 30, `日内表 90 点按 step=3 采样 30 行（实得 ${nRows}）`);
  assert(body.indexOf(pts[pts.length - 1].t) !== -1
    && body.indexOf(pts[pts.length - 1].t) < body.indexOf(pts[2].t), '表格最新在前');
  assert($('da-notes').textContent.includes('费用未计入'), 'notes 含费用口径');
  assert($('intraday-assets-cv').width === 1800 && $('intraday-assets-cv').height === 480,
    '日内 canvas 按 DPR 放大');
  assert(calls.includes('setLineDash'), '昨收虚线基线被绘制');
  assert(calls.includes('arc') && calls.includes('fillText'), '末点标注与时间轴绘制');

  // 2) ready:false / null 不炸
  sandbox.renderIntradayAssets({ ok: true, ready: false, error: '非交易日' });
  assert($('da-summary').textContent.includes('非交易日'), '失败路径给出原因');
  sandbox.renderIntradayAssets(null);
  assert($('da-summary').textContent.length > 0, 'null 响应不抛错');

  // 3) 月视图日期格点击跳日内
  sandbox.renderDailyAssets(dailyPayload);
  assert($('da-body').innerHTML.includes("setDaView('intraday'"), '月表日期格带日内跳转');

  // 4) 视图切换
  sandbox.setDaView('intraday', '2026-11-27');
  assert(lastUrl.includes('date=2026-11-27'), '切换传入日期并立即加载');
  assert($('daily-assets-cv').style.display === 'none'
    && $('intraday-assets-cv').style.display === '', '切换后画布可见性翻转');
  assert($('ia-date').value === '2026-11-27', '日内日期回填');
  await new Promise(r => setTimeout(r, 10));
  sandbox.setDaView('month');
  assert($('daily-assets-cv').style.display === ''
    && $('intraday-assets-cv').style.display === 'none', '切回月视图');
  assert(lastUrl.includes('/api/daily-assets'), '切回触发月视图加载');

  // 5) iaToday 格式
  assert(/^\d{4}-\d{2}-\d{2}$/.test(sandbox.iaToday()), '本地今天格式 YYYY-MM-DD');

  console.log('intraday_assets_render_test: 全过');
})().catch(e => { console.error('FAIL', e.message); process.exit(1); });
