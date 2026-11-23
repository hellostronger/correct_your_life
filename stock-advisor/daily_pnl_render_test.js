/* 盈亏日历：前端渲染离线验证（不启浏览器，用 stub DOM 跑真函数）。
   跑法：node daily_pnl_render_test.js
   只抽取 index.html 里盈亏日历那段函数。注意用 new Function（同 realm）
   而不是 vm.createContext —— vm 的跨 realm 对象在 async 边界两侧属性写入
   会分裂成两个视图（实测：宿主写 vm 看不见、vm 写宿主看不见），同步时代
   码看不出来，一加 await 断言就开始假失败。 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 盈亏日历（2026-11-22）');
const b = html.indexOf('async function loadHoldings()');
assert(a > 0 && b > a, '前端盈亏日历函数段存在');
const code = html.slice(a, b);

const els = {};
const apiCalls = [];
function $(id) {
  if (!els[id]) els[id] = {
    textContent: '', innerHTML: '', value: '', style: {},
    classList: { toggle() {}, add() {}, remove() {} }
  };
  return els[id];
}
const MONTH_Q = {
  ok: true, month: '2026-11', today: '2026-11-22', persisted: false,
  fx: 0.85, fx_source: 'quote',
  rows: [
    { date: '2026-11-02', holdings_mv_cny: 190000, cash_cny: 15000, total_cny: 205000,
      day_pnl_cny: -5000, net_ext_flow_cny: 10000, positions_count: 12 },
    { date: '2026-11-03', holdings_mv_cny: 188000, cash_cny: 10000, total_cny: 198000,
      day_pnl_cny: -7000, net_ext_flow_cny: 0, positions_count: 12 },
    { date: '2026-11-20', holdings_mv_cny: 200000, cash_cny: 10000, total_cny: 210000,
      day_pnl_cny: 12000, net_ext_flow_cny: 0, positions_count: 11 },
    { date: '2026-11-22', holdings_mv_cny: 205000, cash_cny: 15000, total_cny: 220000,
      day_pnl_cny: 10000, net_ext_flow_cny: 0, positions_count: 11 }
  ],
  summary: { month: '2026-11', pnl_cny: 10000, days: 4, up_days: 2, down_days: 2,
             best: { date: '2026-11-20', pnl_cny: 12000 },
             worst: { date: '2026-11-03', pnl_cny: -7000 } },
  meta: { fx: 0.85, notes: ['真实总资产 = 当日持仓市值 + 当日真实现金'],
          negative_cash_days: [], missing_codes: [] }
};
const MONTHS_Q = { ok: true, months: [
  { month: '2026-11', pnl_cny: 10000, days: 4, up_days: 2, down_days: 2 } ] };

// 逐股归因：与 MONTH_Q 同月，汇总故意用亏损股 02513/688795 + 盈利股 001309
const ATTR_Q = {
  ok: true, month: '2026-11', today: '2026-11-22', d0: '2026-10-31', d1: '2026-11-22',
  fx: 0.85, fx_note: '实时汇率（当月未收官）', partial: true,
  rows: [
    { code: '02513', name: '智谱', currency: 'HKD', q0: 300, q1: 400,
      p0: 1195, p1: 641, chg_pct: -46.36, mv0_cny: 304617.45, mv1_cny: 217863.08,
      buy_cny: 69080.61, sell_cny: 0, net_flow_cny: -69080.61, pnl_cny: -155834.98,
      price_effect_cny: -141220.14, trade_effect_cny: -14614.84, share_of_loss_pct: 87.6,
      trades: [{ date: '2026-09-10', side: 'buy', shares: 100, price: 813 }], missing: [] },
    { code: '688795', name: '摩尔线程', currency: 'CNY', q0: 307, q1: 307,
      p0: 535.89, p1: 393.94, chg_pct: -26.49, mv0_cny: 164518.23, mv1_cny: 120939.58,
      buy_cny: 0, sell_cny: 0, net_flow_cny: 0, pnl_cny: -43578.65,
      price_effect_cny: -43578.65, trade_effect_cny: 0, share_of_loss_pct: 24.5,
      trades: [], missing: [] },
    { code: '001309', name: '德明利', currency: 'CNY', q0: 200, q1: 0,
      p0: 310.71, p1: 254.97, chg_pct: -17.94, mv0_cny: 62142, mv1_cny: 0,
      buy_cny: 0, sell_cny: 83702, net_flow_cny: 83702, pnl_cny: 21560,
      price_effect_cny: -11148, trade_effect_cny: 32708, share_of_loss_pct: null,
      trades: [{ date: '2026-09-10', side: 'sell', shares: 200, price: 418.51 }], missing: [] }
  ],
  summary: { total_cny: -177853.63, reference_total_cny: -177853.63, diff_cny: 0,
    reconciled: true, loss_total_cny: -199413.63, gain_total_cny: 21560,
    loss_count: 2, gain_count: 1, flat_count: 0, rows_count: 3, missing_count: 0,
    top_losers: [{ code: '02513', name: '智谱', pnl_cny: -155834.98, share_of_loss_pct: 87.6 },
                 { code: '688795', name: '摩尔线程', pnl_cny: -43578.65, share_of_loss_pct: 24.5 }],
    top_gainers: [{ code: '001309', name: '德明利', pnl_cny: 21560 }] },
  missing: [], notes: ['口径：个股本月盈亏 = 期末市值 − 期初市值 + 期间净卖出'],
  daily_pnl: { pnl_cny: -177853.63, persisted: false, trading_days: 4 }
};

async function api(url, opts) {
  apiCalls.push([url, opts]);
  if (url.includes('/api/pnl-attribution')) return ATTR_Q;
  if (url.includes('/api/daily-pnl/months')) return MONTHS_Q;
  return MONTH_Q;
}
const esc = s => String(s == null ? '' : s);
const cls = v => (typeof v === 'number' ? (v > 0 ? 'up' : v < 0 ? 'down' : '') : '');
const signed = v => (typeof v === 'number' && v > 0 ? '+' : '') + (v == null ? '—' : v);
const fmt = v => String(v);
const daCurMonth = () => '2026-11';

const factory = new Function('$', 'esc', 'cls', 'signed', 'fmt', 'api', 'daCurMonth',
  code + '\n;return { loadPnlCal, renderPnlCal, renderPnlGrid, showPnlDay, renderPnlYear,'
    + ' loadPnlMonths, pnlShiftMonth, recomputePnlMonth, openPnlMonth, pnlMonthStr,'
    + ' loadPnlAttribution, renderPnlAttribution };');
const app = factory($, esc, cls, signed, fmt, api, daCurMonth);

(async () => {
  // 1) 月数据请求 + 渲染
  $('pnl-month').value = '';
  await app.loadPnlCal();
  await new Promise(r => setTimeout(r, 0));   // loadPnlMonths / 归因未被 await，冲刷微任务
  await new Promise(r => setTimeout(r, 0));
  assert(apiCalls.some(c => c[0] === '/api/daily-pnl?month=2026-11'), '空选择器默认当月');
  const summary = $('pnl-month-summary').innerHTML;
  assert(summary.includes('当月盈亏合计'), '月汇总显示');
  assert(summary.includes('10000'), '月盈亏合计数值');
  assert(summary.includes('盈利') && summary.includes('亏损'), '盈/亏天数');
  assert(summary.includes('2026-11-03'), '最大单日亏损带日期');
  assert(summary.includes('实时计算'), '未落库标记实时计算');

  // 2) 网格：11 月 30 天全画，非交易日淡显，今天带实时徽标
  const grid = $('pnl-grid').innerHTML;
  assert((grid.match(/pnl-cell/g) || []).length >= 30, '30 个日格');
  assert(!grid.includes('>期初<'), '无 NULL 行时不显示期初');
  assert(grid.includes('>实时<'), '今天格带实时徽标');
  assert(grid.includes('-5000'), '亏损金额入格');
  assert(grid.includes('+12000'), '盈利金额带 + 号');
  assert((grid.match(/pnl-cell off/g) || []).length === 26, '26 个非交易日淡显');
  assert(grid.includes("onclick=\"showPnlDay('2026-11-03')\""), '格子可点看明细');

  // 3) 点格子 -> 明细行 + 选中框
  app.showPnlDay('2026-11-02');
  const detail = $('pnl-day-detail').innerHTML;
  assert(detail.includes('2026-11-02') && detail.includes('总资产'), '明细显示总资产');
  assert(detail.includes('+10000'), '明细含当日出入金（11-02 有 1 万入金）');
  assert((($('pnl-grid').innerHTML.match(/pnl-cell trade[^"]*sel\b/g)) || []).length === 1,
    '选中格唯一高亮');

  // 4) 年览条：12 格，已算月份显数、未算显示 ·，当月高亮
  const year = $('pnl-year').innerHTML;
  assert((year.match(/pnl-mon/g) || []).length === 12, '12 个月格');
  assert(year.includes('+10000'), '11 月格显示月盈亏');
  assert((year.match(/muted">·/g) || []).length === 11, '未算月份 11 个 ·');
  assert(year.includes('pnl-mon cur'), '当前月高亮');

  // 5) 期初行（首日 NULL）显示「期初」而不是 NaN
  const q2 = JSON.parse(JSON.stringify(MONTH_Q));
  q2.rows[0].day_pnl_cny = null;
  app.renderPnlCal(q2);
  assert($('pnl-grid').innerHTML.includes('期初'), 'NULL 行显示期初');

  // 6) 落库 fast path 标记 + 警示透出
  const q3 = JSON.parse(JSON.stringify(MONTH_Q));
  q3.persisted = true;
  q3.meta.negative_cash_days = ['2026-11-02'];
  q3.meta.missing_codes = ['512710'];
  app.renderPnlCal(q3);
  assert($('pnl-month-summary').innerHTML.includes('已落库直读'), 'fast path 标记');
  const notes = $('pnl-notes').textContent;
  assert(notes.includes('回溯现金为负'), '负现金警示透出');
  assert(notes.includes('512710'), '缺价代码透出');
  assert(notes.includes('汇率'), '汇率与冻结说明透出');

  // 7) 错误路径：ok=false 与 api 抛错都不炸
  app.renderPnlCal({ ok: false, error: '未来月份还没有数据' });
  assert($('pnl-month-summary').textContent.includes('未来月份'), '错误文案透出');
  assert($('pnl-grid').innerHTML === '', '错误时清空网格');
  app.renderPnlCal(null);
  assert($('pnl-month-summary').textContent.length > 0, 'null 响应不抛错');
  const realApi = api;
  app2retry();
  async function app2retry() {
    // 临时换抛错的 api 再调 loadPnlCal：工厂闭包引用的是形参 api，
    // 换全局不行，这里直接构造一个带抛错 api 的新实例验证 catch 路径
    const factory2 = new Function('$', 'esc', 'cls', 'signed', 'fmt', 'api', 'daCurMonth', code
      + '\n;return { loadPnlCal };');
    const app2 = factory2($, esc, cls, signed, fmt,
      async () => { throw new Error('boom'); }, daCurMonth);
    await app2.loadPnlCal();
    assert($('pnl-month-summary').textContent.includes('加载失败'), 'api 抛错有提示');
  }

  // 8) 月份切换跨年 + 重算请求
  $('pnl-month').value = '2026-01';
  app.pnlShiftMonth(-1);
  assert($('pnl-month').value === '2025-12', '1 月往前切到去年 12 月');
  $('pnl-month').value = '2025-12';
  app.pnlShiftMonth(1);
  assert($('pnl-month').value === '2026-01', '12 月往后切回今年 1 月');
  apiCalls.length = 0;
  await app.recomputePnlMonth();
  assert(apiCalls.some(c => c[0] === '/api/daily-pnl/recompute?month=2026-01'
    && c[1] && c[1].method === 'POST'), '重算走 POST');

  // 9) 年览点击打开月份
  apiCalls.length = 0;
  app.openPnlMonth('2026-03');
  assert($('pnl-month').value === '2026-03', '点年览格设置月份');
  await new Promise(r => setTimeout(r, 0));
  await new Promise(r => setTimeout(r, 0));
  assert(apiCalls.some(c => c[0] === '/api/daily-pnl?month=2026-03'), '点年览触发当月加载');
  assert(apiCalls.some(c => c[0] === '/api/pnl-attribution?month=2026-03'),
    '归因跟随月份切换');
  void realApi;

  // 10) 逐股归因渲染：TOP 标记、占亏损、清仓股、对齐标记、汇率状态
  $('pnl-month').value = '2026-11';
  await app.loadPnlAttribution('2026-11');
  const ab = $('attr-body').innerHTML;
  assert(ab.includes('02513') && ab.includes('智谱'), '归因表出亏损股行');
  assert(ab.includes('001309') && ab.includes('德明利'), '清仓股也列出');
  assert(ab.includes('attr-rank') && ab.includes('attr-hot'), '亏损前三标记');
  assert(ab.includes('87.6%'), '占月亏损百分比');
  assert(ab.includes('attr-bar'), '盈亏贡献条');
  assert(!ab.includes('缺价'), '无缺价时不显示缺价');
  assert(ab.includes('卖 200@418.51'), '交易明细进 title');
  const asum = $('attr-summary').innerHTML;
  assert(asum.includes('最大拖累') && asum.includes('最大对冲'), '结论行含拖累/对冲');
  assert(asum.includes('与日历对齐'), '月度合计对齐标记');
  assert(asum.includes('亏损') && asum.includes('盈利'), '亏损/盈利票数与合计');
  assert($('attr-status').textContent.includes('汇率 0.85'), '汇率状态');
  assert($('attr-status').textContent.includes('日历实时计算'), '状态行显示日历口径');

  // 11) 归因错误路径与缺价行
  app.renderPnlAttribution({ ok: false, error: '未来月份还没有数据' });
  assert($('attr-summary').textContent.includes('未来月份'), '归因错误文案');
  assert($('attr-body').innerHTML === '', '归因错误清空表');
  const qm = JSON.parse(JSON.stringify(ATTR_Q));
  qm.rows[0].pnl_cny = null;
  qm.rows[0].missing = ['期末价'];
  app.renderPnlAttribution(qm);
  assert($('attr-body').innerHTML.includes('缺价'), '缺价行显示缺价');
  assert($('attr-summary').innerHTML.includes('最大拖累'), '缺价不影响其他行结论');

  console.log('daily_pnl_render_test: 全过');
})().catch(e => { console.error(e); process.exit(1); });
