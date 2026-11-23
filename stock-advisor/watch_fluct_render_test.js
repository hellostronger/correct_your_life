/* 区间波动对比：前端渲染离线验证（stub DOM + canvas，跑 index.html 里的真函数）。
   跑法：node watch_fluct_render_test.js
   注意用 new Function（同 realm）而非 vm.createContext——vm 跨 realm 共享可变对象
   在 async 边界两侧属性写入会分裂（2026-11-22 盈亏日历实测踩过）。 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 区间波动对比（2026-11-23）');
const b = html.indexOf('async function addWatch()');
assert(a > 0 && b > a, '前端区间波动对比函数段存在');
const code = html.slice(a, b);

const els = {};
const ctxCalls = [];
function $(id) {
  if (!els[id]) els[id] = {
    textContent: '', innerHTML: '', value: '', clientWidth: 900, style: {},
    parentElement: { clientWidth: 900 },
    getContext: () => ctxProxy
  };
  return els[id];
}
const ctxProxy = new Proxy({}, {
  get(t, k) {
    if (k in t) return t[k];
    return (...args) => { ctxCalls.push(k); return undefined; };
  },
  set(t, k, v) { t[k] = v; return true; }
});
const fakeCbs = [
  { dataset: { code: '600519' }, checked: false },
  { dataset: { code: '02513' }, checked: false }
];
const document = {
  documentElement: {},
  getElementById: id => $(id),
  querySelectorAll: sel => (sel.includes('.wf-cb') ? fakeCbs : []),
  // 2026-11-23：冻结表头/镜像表头代码也落在本段抽取范围内，注册监听会立即执行；
  // stub 掉即可（回调不触发，产品逻辑不受影响），否则 TypeError: addEventListener。
  querySelector: () => null,
  addEventListener: () => {}, removeEventListener: () => {}
};
const Q = {
  ok: true, date: '2026-11-02', today: '2026-11-10', ok_count: 2, failed_count: 1,
  dates: ['2026-11-02', '2026-11-03', '2026-11-06', '2026-11-07', '2026-11-10'],
  values: {
    '600519': [11.0, 12.0, 9.0, 12.0, 12.0],
    '02513': [210.0, 220.0, 220.0, 200.0, 198.0]
  },
  items: [
    { code: '600519', name: '贵州茅台?', ok: true, base_price: 11, base_date: '2026-11-02',
      now_price: 13.2, change_pct: 20.0, max_price: 12, max_date: '2026-11-03',
      min_price: 9, min_date: '2026-11-06' },
    { code: '02513', name: '智谱', ok: true, base_price: 210, base_date: '2026-11-02',
      now_price: 198, change_pct: -5.71, max_price: 220, max_date: '2026-11-03',
      min_price: 198, min_date: '2026-11-10' },
    { code: '999999', name: '999999', ok: false, reason: '所选日期之前没有K线数据' }
  ]
};
const esc = s => String(s == null ? '' : s);
const cls = v => (typeof v === 'number' ? (v > 0 ? 'up' : v < 0 ? 'down' : '') : '');
const signed = v => (typeof v === 'number' && v > 0 ? '+' : '') + (v == null ? '—' : v);
const fmt = v => String(v);
const yi = v => String(v);
let toasts = [];
const toastErr = m => { toasts.push(m); };
let apiCalls = [];
async function api(url) { apiCalls.push(url); return Q; }
const daCurNow = new Date();

const factory = new Function('$', 'esc', 'cls', 'signed', 'fmt', 'yi', 'toastErr', 'api',
  'document', 'window', 'getComputedStyle', 'encodeURIComponent',
  code + '\n;return { loadFluctuation, renderFluctuation, drawFluctChart, wfQuickRange,'
    + ' wfSelOne, wfToggleAll, wfClearSel, wfSyncSelInfo, wfLocalDate, _wfSel, WF_COLORS, _wfData };');
const app = factory($, esc, cls, signed, fmt, yi, toastErr, api, document,
  { devicePixelRatio: 2, addEventListener: () => {}, removeEventListener: () => {} },
  () => ({ getPropertyValue: () => '' }), encodeURIComponent);

(async () => {
  // 1) 渲染：summary、表格按涨跌幅降序、失败码提示
  app.renderFluctuation(Q);
  const summary = $('wf-summary').innerHTML;
  assert(summary.includes('2 只对比') && summary.includes('2026-11-02'), 'summary 基准日');
  assert(summary.includes('1 只无数据') && summary.includes('999999'), '失败码透出');
  const body = $('wf-body').innerHTML;
  assert((body.match(/<tr>/g) || []).length === 2, '表格 2 行（失败码不进表）');
  assert(body.indexOf('600519') < body.indexOf('02513'), '按涨跌幅降序（+20% 在前）');
  assert(body.includes('+20%') && body.includes('-5.71%'), '涨跌幅带符号');
  assert(body.includes('2026-11-03') && body.includes('2026-11-06'), '极值带日期');

  // 2) canvas：DPR 放大 + 画线调用 + 基准线
  assert($('wf-cv').width === 1800, 'canvas 宽按 DPR 放大');
  for (const k of ['clearRect', 'moveTo', 'lineTo', 'stroke', 'fillText', 'setLineDash']) {
    assert(ctxCalls.includes(k), 'canvas 调用了 ' + k);
  }

  // 3) 图例：调色板色 + 名称 + 涨跌幅着色
  const legend = $('wf-legend').innerHTML;
  assert(legend.includes(app.WF_COLORS[0]) && legend.includes(app.WF_COLORS[1]), '图例用调色板色');
  assert(legend.includes('+20%') && legend.includes('-5.71%'), '图例带涨跌幅');

  // 4) 错误路径
  app.renderFluctuation({ ok: false, error: 'date 格式应为 YYYY-MM-DD' });
  assert($('wf-summary').textContent.includes('date 格式'), '错误文案透出');
  assert($('wf-body').innerHTML === '', '错误时清表');

  // 5) 未选股票拦截
  app._wfSel.clear();
  await app.loadFluctuation();
  assert(toasts.some(t => t.includes('先在自选表勾选')), '未勾选拦截提示');

  // 6) 勾选 + 表头三态
  app.wfSelOne('600519', true);
  assert(app._wfSel.has('600519'), 'wfSelOne 加入');
  fakeCbs[0].checked = true; fakeCbs[1].checked = true;
  app.wfToggleAll(true);
  assert(app._wfSel.has('600519') && app._wfSel.has('02513'), '全选加入所有行');
  assert($('wf-sel-all').indeterminate === false, '全选后表头不半选');
  fakeCbs[1].checked = false;
  app.wfSelOne('02513', false);           // 真实路径：取消勾选走 onchange -> wfSelOne
  assert($('wf-sel-all').indeterminate === true, '部分选中 -> 表头半选');
  assert($('wf-sel-info').textContent.includes('已选 1 只'), '计数同步');
  app.wfClearSel();
  assert(app._wfSel.size === 0 && fakeCbs.every(cb => !cb.checked), '清空');
  assert(!$('wf-sel-all').checked && !$('wf-sel-all').indeterminate, '清空后表头复位');

  // 7) 快捷区间（本地日期，勿用 toISOString 的 UTC 坑）
  app.wfQuickRange(0);
  assert(/^\d{4}-01-01$/.test($('wf-date').value), '今年以来 = 当年 1 月 1 日');
  app.wfQuickRange(30);
  const d30 = $('wf-date').value;
  assert(/^\d{4}-\d{2}-\d{2}$/.test(d30), '近1月格式 YYYY-MM-DD');
  const expect = app.wfLocalDate(new Date(Date.now() - 30 * 86400000));
  assert(d30 === expect, '近1月 = 本地今天-30天');

  // 8) loadFluctuation 请求串（勾选 + 默认日期补齐）
  app._wfSel.add('600519'); app._wfSel.add('02513');
  $('wf-date').value = '';
  apiCalls.length = 0;
  await app.loadFluctuation();
  await new Promise(r => setTimeout(r, 0));
  assert(apiCalls.length === 1 && apiCalls[0].includes('/api/watchlist-fluctuation?date='),
    '对比请求发出');
  assert(apiCalls[0].includes('codes=600519%2C02513'), 'codes 编码进请求');
  assert(/^\d{4}-\d{2}-\d{2}$/.test($('wf-date').value), '空日期自动补默认（近3月）');

  console.log('watch_fluct_render_test: 全过');
})().catch(e => { console.error(e); process.exit(1); });
