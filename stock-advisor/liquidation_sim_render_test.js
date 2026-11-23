/* 清仓模拟：前端渲染离线验证（不启浏览器，用 stub DOM 跑 index.html 真函数）。
   跑法：node liquidation_sim_render_test.js */
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 清仓模拟（2026-11-24）');
const b = html.indexOf('async function loadHoldings()');
assert(a > 0 && b > a, '前端清仓模拟函数段存在');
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

const LIQ_Q = {
  ok: true, date: '2026-09-30', today: '2026-11-24', is_today: false, fx: 0.8497,
  at: { total_cny: -60000, realized_cny: -20000, float_cny: -40000,
        market_value_cny: 200000, positions_count: 5 },
  now: { total_cny: -648304.14, realized_cny: -100000, float_cny: -548304.14,
         market_value_cny: 282866.12, positions_count: 28 },
  diff_cny: -588304.14, benefit_cny: 588304.14, benefit_word: '少亏',
  verdict: '清仓会少亏 ¥588,304.14',
  hold_drift_cny: -500000, trade_effect_cny: -88304.14, complete: true,
  rows: [
    { code: '02513', name: '智谱', currency: 'HKD', shares_at: 300, avg_cost_at: 400,
      price_at: 641, price_at_date: '2026-09-30', mv_at_cny: 163400, realized_at_cny: -20000,
      pnl_at_cny: -155834.98, shares_now: 400, avg_cost_now: 410, price_now: 340.2,
      price_now_date: '2026-11-24', mv_now_cny: 115600, realized_now_cny: -30000,
      pnl_now_cny: -182753.49, diff_cny: -26918.51, benefit_cny: 26918.51,
      hold_drift_cny: -76682, chg_since_pct: -46.93,
      trades_after: [{ date: '2026-10-15', side: 'buy', shares: 100, price: 360 }],
      missing: [] },
    { code: '688795', name: '摩尔线程', currency: 'CNY', shares_at: 307, avg_cost_at: 597,
      price_at: 393.94, price_at_date: '2026-09-30', mv_at_cny: 120939.58,
      realized_at_cny: 0, pnl_at_cny: -62337.58, shares_now: 307, avg_cost_now: 597,
      price_now: 420, price_now_date: '2026-11-24', mv_now_cny: 128940,
      realized_now_cny: 0, pnl_now_cny: -54339, diff_cny: 7998.58, benefit_cny: -7998.58,
      hold_drift_cny: 7998.58, chg_since_pct: 6.62, trades_after: [], missing: [] },
    { code: '600000', name: '缺价票', currency: 'CNY', shares_at: 100, avg_cost_at: 10,
      price_at: null, price_at_date: null, mv_at_cny: 0, realized_at_cny: 0,
      pnl_at_cny: null, shares_now: 100, avg_cost_now: 10, price_now: 12,
      price_now_date: '2026-11-24', mv_now_cny: 1200, realized_now_cny: 0,
      pnl_now_cny: 200, diff_cny: null, benefit_cny: null, hold_drift_cny: null,
      chg_since_pct: null, trades_after: [], missing: ['清仓价'] }
  ],
  missing: [{ code: '600000', why: ['清仓价'] }],
  notes: ['清仓假设：按所选日收盘价一次性卖出全部持仓', '港股按当前汇率统一折算两端'],
  summary: { rows_count: 3, missing_count: 1, closed_before_date: 2 }
};

async function api(url, opts) {
  apiCalls.push([url, opts]);
  return LIQ_Q;
}
const esc = s => String(s == null ? '' : s);
const cls = v => (typeof v === 'number' ? (v > 0 ? 'up' : v < 0 ? 'down' : '') : '');
const signed = v => (typeof v === 'number' && v > 0 ? '+' : '') + (v == null ? '—' : v);
const fmt = v => String(v);
const fmtPx = v => (v == null ? '—' : String(v));

const factory = new Function('$', 'esc', 'cls', 'signed', 'fmt', 'fmtPx', 'api',
  code + '\n;return { loadLiquidationSim, renderLiquidationSim, liqSetDate,'
    + ' liqTodayStr, liqPrevMonthEnd };');
const app = factory($, esc, cls, signed, fmt, fmtPx, api);

(async () => {
  // 1) 首次加载：日期默认上月末，请求带上日期
  $('liq-date').value = '';
  await app.loadLiquidationSim();
  const url = apiCalls[0][0];
  assert(/^\/api\/liquidation-sim\?date=\d{4}-\d{2}-\d{2}$/.test(url), '请求带合法日期');
  assert($('liq-date').value === app.liqPrevMonthEnd(), '空日期默认上月末');

  // 2) 汇总条：清仓/现在/少亏/拆解
  const sum = $('liq-summary').innerHTML;
  assert(sum.includes('2026-09-30 收盘清仓'), '清仓日');
  assert(sum.includes('-60000') && sum.includes('已实现') && sum.includes('浮动'), '清仓累计拆已实现/浮动');
  assert(sum.includes('-648304.14'), '现在累计');
  assert(sum.includes('清仓会少亏'), '少亏结论');
  assert(sum.includes('清仓后纯行情') && sum.includes('后续实际买卖'), '差额拆解');
  assert(sum.includes('+500000') || sum.includes('500,000'), '纯行情金额');

  // 3) 行：持股/价格/盈亏/清仓 vs 现在/涨跌/后续交易
  const body = $('liq-body').innerHTML;
  assert(body.includes('02513') && body.includes('智谱'), '港股行');
  assert(body.includes('港'), '港股标记');
  assert(body.includes('26918.51'), '清仓更好金额');
  assert(body.includes('-46.93%'), '清仓后涨跌');
  assert(body.includes('1 笔'), '后续交易笔数');
  assert(body.includes('买 100@360'), '后续交易明细进 title');
  assert(body.includes('-7998.58'), '清仓更差的行（负收益）');
  assert(body.includes('缺价'), '缺价行显示缺价');
  assert((body.match(/<tr/g) || []).length === 3, '三行');

  // 4) notes 合并 + 已清仓计数
  const notes = $('liq-notes').textContent;
  assert(notes.includes('清仓假设'), '口径说明');
  assert(notes.includes('另有 2 只'), '已清仓计数透出');

  // 5) 错误路径
  app.renderLiquidationSim({ ok: false, error: '所选日早于第一笔交易（2026-01-09），无法清仓' });
  assert($('liq-summary').textContent.includes('早于第一笔交易'), '错误文案');
  assert($('liq-body').innerHTML === '', '错误清空表格');
  app.renderLiquidationSim(null);
  assert($('liq-summary').textContent.length > 0, 'null 不炸');

  // 6) 快捷日期：今天 / 上月末 都触发请求
  apiCalls.length = 0;
  app.liqSetDate('today');
  await new Promise(r => setTimeout(r, 0));
  assert($('liq-date').value === app.liqTodayStr(), '今天按钮');
  assert(apiCalls.length === 1 && apiCalls[0][0].includes(app.liqTodayStr()), '今天触发请求');
  apiCalls.length = 0;
  app.liqSetDate('prev');
  await new Promise(r => setTimeout(r, 0));
  assert($('liq-date').value === app.liqPrevMonthEnd(), '上月末按钮');
  assert(apiCalls.length === 1, '上月末触发请求');

  // 7) 日期格式
  assert(/^\d{4}-\d{2}-\d{2}$/.test(app.liqTodayStr()), '今天字符串格式');
  assert(app.liqPrevMonthEnd() < app.liqTodayStr(), '上月末早于今天');

  console.log('liquidation_sim_render_test: 全过');
})().catch(e => { console.error(e); process.exit(1); });
