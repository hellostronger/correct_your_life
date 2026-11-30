/* 每日总资产曲线：前端渲染离线验证（不启浏览器，用 stub DOM + canvas 跑真函数）。
   跑法：node daily_assets_render_test.js
   只抽取 index.html 里新增的那段函数，避免整页脚本的顶层 DOM 依赖。 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 每日账户真实总资产曲线');
const b = html.indexOf('async function loadHoldings()');
assert(a > 0 && b > a, '前端新增函数段存在');
const code = html.slice(a, b);

const els = {};
const calls = [];
const ctx = new Proxy({}, {
  get(t, k) { return (k in t) ? t[k] : (...args) => calls.push(k); },
  set(t, k, v) { t[k] = v; return true; }
});
function $(id) {
  if (!els[id]) els[id] = {
    textContent: '', innerHTML: '', value: '', clientWidth: 900,
    parentElement: { clientWidth: 900 }, style: {},
    getContext: () => ctx, classList: { toggle() {}, add() {}, remove() {} },
    addEventListener() {}, removeEventListener() {},
    getBoundingClientRect: () => ({ left: 0, width: 900 })
  };
  return els[id];
}
const payload = {
  ok: true, ready: true, month: '2026-11', fx: 0.8508, fx_source: 'quote',
  rows: [
    { date: '2026-11-02', holdings_mv_cny: 100, cash_cny: 10, total_cny: 110, day_change_cny: null },
    { date: '2026-11-03', holdings_mv_cny: 90, cash_cny: 30, total_cny: 120, day_change_cny: 10 },
    { date: '2026-11-04', holdings_mv_cny: 80, cash_cny: 20, total_cny: 100, day_change_cny: -20 }
  ],
  peak: { date: '2026-11-03', total_cny: 120, holdings_mv_cny: 90, cash_cny: 30 },
  lowest: { date: '2026-11-04', total_cny: 100 },
  month_change_cny: -10,
  anchor_check: { diff_cny: 0 },
  negative_cash_days: [],
  notes: ['真实总资产 = 当日持仓市值 + 真实现金']
};
const sandbox = {
  $, esc: s => String(s == null ? '' : s), cls: () => '', signed: v => String(v),
  fmt: v => String(v), api: async () => payload,
  getComputedStyle: () => ({ getPropertyValue: () => '#2f62f4' }),
  window: { devicePixelRatio: 2 }, document: { documentElement: {} },
  encodeURIComponent, Math, Number, Date, String, Array, Object, JSON, console
};
vm.createContext(sandbox);
vm.runInContext(code, sandbox);

// 1) 正常渲染
sandbox.renderDailyAssets(payload);
const summary = $('da-summary').innerHTML;
assert(summary.includes('本月最高') && summary.includes('2026-11-03'), '摘要显示峰值日');
assert(summary.includes('120'), '摘要显示峰值金额');
const body = $('da-body').innerHTML;
assert((body.match(/<tr/g) || []).length === 3, '日表 3 行');
assert(body.includes('峰值') && body.indexOf('2026-11-04') < body.indexOf('2026-11-02'),
  '峰值行高亮且表格倒序');
assert($('da-notes').textContent.includes('汇率'), '口径说明含汇率');
assert($('da-notes').textContent.includes('真实总资产'), '口径说明含项目 notes');

// 2) canvas 真被绘制，且按 DPR 放大
assert($('daily-assets-cv').width === 1800, 'canvas 宽度按 DPR 放大');
assert($('daily-assets-cv').height === 480, 'canvas 高度按 DPR 放大');
for (const k of ['clearRect', 'setTransform', 'stroke', 'fill', 'arc', 'fillText']) {
  assert(calls.includes(k), 'canvas 调用了 ' + k);
}

// 3) 未录入锚点 / 空数据不炸
sandbox.renderDailyAssets({ ready: false, error: '未录入账户锚点' });
assert($('da-summary').textContent.includes('未录入'), '未录入时给出提示');
sandbox.renderDailyAssets(null);
assert($('da-summary').textContent.length > 0, 'null 响应不抛错');

// 4) 月份选择器与加载函数接线
assert(typeof sandbox.loadDailyAssets === 'function' && typeof sandbox.daCurMonth === 'function',
  '加载函数与月份工具存在');
const m = sandbox.daCurMonth();
assert(/^\d{4}-\d{2}$/.test(m), '月份格式 YYYY-MM');

console.log('daily_assets_render_test: 全过');
