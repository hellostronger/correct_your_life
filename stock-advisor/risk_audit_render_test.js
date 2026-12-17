/* 实盘风控体检（2026-12-13）前端离线验证。
   跑法：node risk_audit_render_test.js
   覆盖：① 整段主脚本语法自检  ② riskBadges 徽标渲染（真函数，喂真 payload）
         ③ loadRiskAudit 体检卡渲染（真函数 + stub DOM）
         ④ 静态接线（CSS 类名 / DOM id / 调用点 / 口径文案）。
   口径纪律：分母与阈值**必须由后端下发**，前端不许自己编数字 ——
   断言里专门盯这条（配置一改，页面文案不能跟着撒谎）。 */
const fs = require('fs');
const path = require('path');
const os = require('os');
const assert = require('assert');
const { execFileSync } = require('child_process');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
let pass = 0, fail = 0;
function ok(name, fn) {
  try { fn(); pass++; console.log('  \u2713 ' + name); }
  catch (e) { fail++; console.log('  \u2717 ' + name + ' \u2192 ' + e.message); process.exitCode = 1; }
}

// ---------------- ① 主脚本语法自检 ----------------
ok('主脚本语法自检（node --check）', () => {
  const s = html.lastIndexOf('<script>') + '<script>'.length;
  const e = html.lastIndexOf('</script>');
  assert(s > 0 && e > s, '未找到主脚本块');
  const tmp = path.join(os.tmpdir(), '_risk_syntax_' + process.pid + '.js');
  fs.writeFileSync(tmp, html.slice(s, e), 'utf8');
  try { execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' }); }
  finally { try { fs.unlinkSync(tmp); } catch (_) {} }
});

// ---------------- 提取风控模块源码 ----------------
const A = html.indexOf('// ---- 实盘风控体检（2026-12-13）----');
const B = html.indexOf('// ---- /实盘风控体检 ----');
assert(A > 0 && B > A, '风控体检函数段存在');
const src = html.slice(A, B);

// 真机 payload（2026-12-13 /api/risk/audit 真输出，截取关键字段）
const AUDIT = {
  enabled: true,
  today: '2026-12-13', month: '2026-12',
  total_cny: 573054.6,
  basis: '持仓市值合计（实时市值折人民币，不含现金）',
  positions: 32,
  concentration: { top1_pct: 25.21, top5_pct: 80.25, max_position_pct: 15.0,
    breaches: [{ code: '600737', weight_pct: 25.21, over_limit: true },
               { code: '00136', weight_pct: 23.19, over_limit: true }] },
  themes: { ai: { theme: 'ai', mv_cny: 287187.92, pct: 50.12, over: true,
    codes: ['000158', '00100', '00136'] } },
  stale_losses: [
    { code: '600839', pnl_pct: -9.66, hold_days: 338,
      why: 'R4 亏损单超期：浮亏 9.7%、已持有 338 自然日（>30）—— **必须复核**，别再自动扛' },
  ],
  month_trades: { month: '2026-12', count: 52, limit: 8, over: true },
  findings: [
    { rule: 'R1', level: 'block', text: '2 只单票占比 ≥15%（上限）：600737 25.2%、00136 23.2%' },
    { rule: 'R1', level: 'warn', text: '主题「ai」合计 50.1% ≥30%（上限）：000158、00100、00136' },
    { rule: 'R4', level: 'warn', text: '24 只亏损单持有超期（>30 自然日）：00136 4.1%/125天' },
    { rule: 'R5', level: 'warn', text: '本月已交易 52 笔（买卖合计，上限 8）—— 降低频率比提高胜率更现实' },
  ],
  rules: [
    { id: 'R1', text: '单票 ≤15%、主题 ≤30%（达到即受限）' },
    { id: 'R2', text: '浮亏 ≥15% 禁止加仓' },
    { id: 'R3', text: '单日跌幅 ≤5% 不给卖出建议' },
    { id: 'R4', text: '亏损单持有 >30 自然日必须复核' },
    { id: 'R5', text: '每月交易 ≤8 笔' },
    { id: 'R6', text: '减仓至少保留持仓 20%' },
  ],
  note: '只读体检，不会下单；R1/R2/R3/R6 已接进做T建议闸门（命中即拦截或夹股），R4/R5 只提示',
  gates: { days: 7, total: 20, blocked: 1, adjusted: 19,
    overridden: 1, enforced: 19, available: true,
    by_rule: { R2: 18, R3: 1, R6: 1 },
    by_rule_codes: { R2: 15, R3: 1, R6: 1 },
    samples: [
      { code: '00992', name: '联想集团', action: 'hold', rules: ['R3'], blocked: true,
        why: 'R3 暴跌日禁卖：当日 -8.16% ≤ -5.0% —— 暴跌日不执行卖出类建议' },
      { code: '000723', name: '美锦能源', action: 'hold', rules: ['R2'], blocked: false,
        why: 'R2 浮亏禁加仓：浮亏 50.0% 已达禁加仓线 15.0% —— 下跌中不加仓（只可减、不可摊平）' },
      { code: '01888', name: '建滔积层板', action: 'hard_stop', rules: ['R6'], blocked: false,
        why: 'R6 减仓不清仓：原建议减 2000 股会跌破底仓线（至少保留持仓 20% = 400 股），已下调为 1600 股' },
      { code: '600406', name: '国电南瑞', action: 'hold', rules: ['R2'], blocked: false,
        overridden: true, arb_reason: '这是主题 ETF 的分散配置，浮亏来自板块系统性回撤',
        why: 'R2 浮亏禁加仓：浮亏 15.8% 已达禁加仓线 15.0%' },
    ] },
};

// 真机 /api/holdings 逐行 risk 字段（两行样例）
const ROW_OVER = { code: '600737', name: '中粮糖业', net_shares: 11500,
  market_value_cny: 144440, pnl_pct: 14.74,
  risk: { weight_pct: 25.21, theme: '', over_limit: true, max_position_pct: 15.0,
           stale_limit_days: 30, stale: null } };
const ROW_STALE = { code: '600839', name: '奥园美谷', net_shares: 100,
  market_value_cny: 285, pnl_pct: -9.66,
  risk: { weight_pct: 0.05, theme: '', over_limit: false, max_position_pct: 15.0,
           stale_limit_days: 30,
           stale: { code: '600839', pnl_pct: -9.66, hold_days: 338,
             why: 'R4 亏损单超期：浮亏 9.7%、已持有 338 自然日（>30）—— **必须复核**，别再自动扛' } } };
const ROW_CLEAN = { code: '000158', name: '常山北明', net_shares: 100,
  market_value_cny: 2382, pnl_pct: 14.74,
  risk: { weight_pct: 0.42, theme: 'ai', over_limit: false, max_position_pct: 15.0,
           stale_limit_days: 30, stale: null } };
const ROW_NORISK = { code: '001979', name: '中曼石油', net_shares: 100,
  market_value_cny: 100, pnl_pct: 1.0 };   // 后端体检失败时 risk 整个字段都没有

// ---------------- stub 环境 ----------------
function makeBox() {
  const classes = new Set();
  return {
    innerHTML: '',
    classList: {
      add: (...xs) => xs.forEach(x => classes.add(x)),
      remove: x => classes.delete(x),
      contains: x => classes.has(x),
      toggle: (x, v) => { if (v) classes.add(x); else classes.delete(x); },
    },
    _classes: classes,
  };
}
const esc = s => (s == null ? '' : String(s)).replace(/[&<>"]/g,
  c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function loadModule(opts) {
  const o = opts || {};
  const box = makeBox();
  const els = { 'risk-audit-box': box };
  const api = o.api || (async () => AUDIT);
  const fn = new Function('$', 'api', 'esc', src + '\nreturn { riskBadges, loadRiskAudit };');
  return { api: fn(id => els[id], api, esc), box: box };
}

// ---------------- ② riskBadges 徽标 ----------------
const m = loadModule();

ok('超限票出 ⚠ 徽标，且 tooltip 写清占比与上限', () => {
  const h = m.api.riskBadges(ROW_OVER.risk);
  assert(h.includes('rk-over'), '超限要用 rk-over 样式');
  assert(h.includes('25.21%'), '徽标正文显示实际占比');
  assert(h.includes('上限 15%'), 'tooltip 要写清上限');
  assert(h.includes('持仓市值合计'), 'tooltip 要写清分母口径');
});

ok('亏损超期出 🔒 徽标，tooltip 去掉 Markdown 星号', () => {
  const h = m.api.riskBadges(ROW_STALE.risk);
  assert(h.includes('rk-stale'), '超期要用 rk-stale 样式');
  assert(h.includes('338天'), '徽标正文显示持有天数');
  assert(!h.includes('**'), 'tooltip 里不能留 Markdown 星号');
  assert(h.includes('必须复核'), 'tooltip 保留 R4 的结论');
});

ok('正常票只有主题徽标，没有超限/超期徽标', () => {
  const h = m.api.riskBadges(ROW_CLEAN.risk);
  assert(!h.includes('rk-over') && !h.includes('rk-stale'), '没触发就不该出现警示徽标');
  assert(h.includes('rk-mute') && h.includes('ai'), '主题徽标用弱化样式');
});

ok('后端体检失败（risk 字段缺失）不炸、不出徽标', () => {
  assert(m.api.riskBadges(ROW_NORISK.risk) === '', 'risk 缺失 -> 空字符串');
  assert(m.api.riskBadges(undefined) === '', 'risk 为 undefined -> 空字符串');
  assert(m.api.riskBadges(null) === '', 'risk 为 null -> 空字符串');
});

ok('清仓行（weight_pct 为 null）不会被误判成超限', () => {
  const h = m.api.riskBadges({ weight_pct: null, theme: null, over_limit: false,
                              max_position_pct: 15, stale: null });
  assert(h === '', 'weight_pct 为 null 时不该出徽标');
});

// ---------------- ③ loadRiskAudit 体检卡 ----------------
(async () => {
  const m2 = loadModule();
  await m2.api.loadRiskAudit();
  const html2 = m2.box.innerHTML;

  ok('体检卡渲染出结论与关键指标', () => {
    assert(html2.includes('实盘风控体检'), '有标题');
    assert(html2.includes('25.2%') || html2.includes('25.21%'), '显示单票最大占比');
    assert(html2.includes('80.3%'), '显示前五大合计（80.25 四舍五入 80.3）');
    assert(html2.includes('超限'), '显示超限只数');
    assert(html2.includes('52'), '显示当月交易笔数');
  });

  ok('体检卡显示后端下发的口径，不自己编', () => {
    assert(html2.includes('持仓市值合计'), '显示后端给的 basis 文案');
    assert(!html2.includes('占总资产'), '不能把口径说成「占总资产」');
  });

  ok('findings 逐条渲染，block 级用红色样式', () => {
    assert(html2.includes('rk-block'), 'R1 block 级用 rk-block');
    assert(html2.includes('rk-warn'), 'warn 级用 rk-warn');
    assert(html2.includes('R4') && html2.includes('R5'), 'R4/R5 也在列表里');
  });

  ok('规则清单 6 条全列出', () => {
    for (const id of ['R1', 'R2', 'R3', 'R4', 'R5', 'R6']) {
      assert(html2.includes(id + ' '), '规则 ' + id + ' 在清单里');
    }
  });

  ok('体检卡显示闸门实际命中过什么（真实证据，不是声称）', () => {
    assert(html2.includes('闸门实际命中'), '显示实际命中次数');
    assert(html2.includes('<b>20</b>'), '显示命中总次数');
    assert(html2.includes('R2 18 次'), '按规则分条计数');
    assert(html2.includes('15 只票'), '显示涉及的不同票数（去重口径）');
    assert(html2.includes('00992'), '列出被拦的票');
    assert(html2.includes('联想集团'), '样例带票名');
  });

  ok('闸门命中区分「拦截」与「干预」，不把干预说成已拦', () => {
    assert(html2.includes('拦截 1 次'), '拦截次数单列');
    assert(html2.includes('干预 19 次'), '干预次数单列');
    assert(!html2.includes('rk-block">已拦'), '不再把全部命中写成「已拦」');
    assert(html2.includes('rk-block">R3'), '真被拦的样例标红');
    assert(html2.includes('rk-rule ">R2'), '只干预的样例不标红');
  });

  ok('被 agent 放行的命中单独标出来（没生效 ≠ 被拦）', () => {
    assert(html2.includes('agent 放行 1 次'), '总数里单列 agent 放行次数');
    assert(html2.includes('agent 放行</b>：'), '样例里标出 agent 放行');
    assert(html2.includes('国电南瑞'), '被放行的样例出现');
  });

  const m6 = loadModule({ api: async () => Object.assign({}, AUDIT, { gates: { days: 7, total: 0, blocked: 0, adjusted: 0, overridden: 0, enforced: 0, available: true, by_rule: {}, by_rule_codes: {}, samples: [] } }) });
  await m6.api.loadRiskAudit();
  ok('没有命中证据时不显示「已拦」段（不假装有数据）', () => {
    assert(!m6.box.innerHTML.includes('闸门实际命中'), '零命中 -> 不显示该段');
  });

  ok('体检卡默认可见（不再 hide）', () => {
    assert(!m2.box.classList.contains('hide'), '成功后要显示');
  });

  const m3 = loadModule({ api: async () => ({ enabled: false }) });
  await m3.api.loadRiskAudit();
  ok('规则被关闭时体检卡隐藏', () => {
    assert(m3.box.classList.contains('hide'), 'enabled=false -> 隐藏');
  });

  const m4 = loadModule({ api: async () => { throw new Error('boom'); } });
  await m4.api.loadRiskAudit();
  ok('体检接口报错不抛，隐藏卡片（不阻塞持仓页）', () => {
    assert(m4.box.classList.contains('hide'), '失败 -> 隐藏而不是抛错');
  });

  const m5 = loadModule({ api: async () => ({ enabled: true, error: '取持仓失败：x' }) });
  await m5.api.loadRiskAudit();
  ok('体检后端返回 error 时显示原因而不是空白', () => {
    assert(m5.box.innerHTML.includes('取持仓失败'), '显示后端给的错误');
  });

  // ---------------- ④ 静态接线 ----------------
  ok('CSS 有 rk-badge / rk-box / rk-find 类', () => {
    assert(/\.rk-badge/.test(html), 'rk-badge');
    assert(/\.rk-box/.test(html), 'rk-box');
    assert(/\.rk-find/.test(html), 'rk-find');
    assert(/\.rk-rule\.rk-block/.test(html), 'rk-block 样式');
  });

  ok('DOM 有 risk-audit-box 容器', () => {
    assert(html.includes('id="risk-audit-box"'), '容器存在');
  });

  ok('loadHoldings 调用 loadRiskAudit（fire-and-forget）', () => {
    const fn2 = html.slice(html.indexOf('async function loadHoldings()'));
    assert(fn2.slice(0, 600).includes('loadRiskAudit()'), '持仓页加载时拉体检');
  });

  ok('持仓表名称单元格接了 riskBadges', () => {
    assert(/riskBadges\(i\.risk\)/.test(html), '名称格调用 riskBadges(i.risk)');
  });

  ok('没新增持仓表列（th/td 数量不变 = 14）', () => {
    const seg = html.slice(html.indexOf('<table class="hold-table" data-frozen="2">'),
                           html.indexOf('<tbody id="holdings-body">'));
    const ths = (seg.match(/<th[\s>]/g) || []).length;   // <thead 不算
    assert(ths === 14, 'th 数量应为 14，实际 ' + ths);
    const rowStart = html.indexOf("return `<tr${dim} onclick=");
    assert(rowStart > 0, '找得到持仓行模板');
    const rowEnd = html.indexOf('</tr>' + String.fromCharCode(96) + ';', rowStart);
    assert(rowEnd > rowStart, '找得到持仓行模板结尾');
    const body = html.slice(rowStart, rowEnd);
    // 行模板里 4 个单元格是变量注入（priceCell/beCell/recCell/advCell），
    // 所以列数 = 字面 <td> + 变量槽位，一起数才是真实列数。
    const tds = (body.match(/<td[\s>]/g) || []).length;
    const slots = ['priceCell', 'beCell', 'recCell', 'advCell'].filter(v => body.includes('${' + v + '}')).length;
    assert(tds + slots === 14, '行内列数应为 14（字面 td ' + tds + ' + 变量槽 ' + slots + '），实际 ' + (tds + slots));
  });

  console.log('');
  console.log('共 ' + (pass + fail) + ' 项，失败 ' + fail);
  console.log(fail ? '存在失败项' : '全部通过');
})();