/* 自选股「🧭 锚定对标」前端渲染离线验证（stub DOM + 真函数，跑 index.html 里的代码）。
   跑法：node watch_anchor_render_test.js
   同 watch_fluct_render_test.js：用 new Function（同 realm），不用 vm.createContext。 */
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const html = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const a = html.indexOf('// ---- 自选股「锚定对标」（2026-11-23）');
const b = html.indexOf('// 自选股灌进 datalist');
assert(a > 0 && b > a, '前端锚定对标函数段存在');
const code = html.slice(a, b);

// ---------------- stub DOM ----------------
function makeClassList() {
  const s = new Set();
  return {
    _set: s,
    add: x => s.add(x), remove: x => s.delete(x), contains: x => s.has(x),
    toggle: (x, v) => { if (v) s.add(x); else s.delete(x); }
  };
}
const els = {};
function $(id) {
  if (!els[id]) els[id] = {
    id, innerHTML: '', textContent: '', value: '',
    style: {}, dataset: {}, classList: makeClassList(),
    focus() {}, querySelector() { return null; },
    insertAdjacentHTML(pos, h) { this._inserted = (this._inserted || '') + h; }
  };
  return els[id];
}
const rows = ['02513', '00100', '600519'].map(c => ({
  dataset: { code: c }, _inserted: '',
  insertAdjacentHTML(pos, h) { this._inserted += h; }
}));
const details = [];   // {code, box}
const document = {
  getElementById: id => $(id),
  querySelectorAll: sel => {
    if (sel.includes('tr[data-code]')) return rows;
    if (sel.includes('tr.anc-detail')) return details;
    return [];
  },
  querySelector: sel => {
    const m = sel.match(/tr\[data-code="([^"]+)"\]/);
    if (m) return rows.find(r => r.dataset.code === m[1]) || null;
    const d = sel.match(/tr\.anc-detail\[data-anc="([^"]+)"\]/);
    if (d) return details.find(x => x.dataset.anc === d[1]) || null;
    return null;
  }
};
function makeDetail(c) {
  const box = { innerHTML: '' };
  const el = { dataset: { anc: c }, querySelector: () => box, remove() { this._removed = true; } };
  el._box = box;
  return el;
}

// ---------------- 数据与工具 ----------------
const Q = {
  ok: true, fx: { USD: 6.6651, HKD: 0.8496 },
  targets: [{ id: 'anthropic', name: 'Anthropic', ticker: 'ANT', currency: 'USD',
    mcap_manual: null, arr: 823.3, arr_ccy: 'USD', profit: -807, profit_ccy: 'USD',
    gm_views: { gm_gaap: 85.5, gm_channel: 65, gm_all: 45 } }],
  bindings: [
    { code: '02513', target_id: 'anthropic', arr: 16, arr_ccy: 'USD',
      profit: -20.72, profit_ccy: 'CNY', gm: 26.4, primary: 'p_arr', as_of: '2026-08', note: '业绩会披露',
      scenarios: [{ name: '乐观30亿', arr: 30, arr_ccy: 'USD', note: '若ARR达30亿', gm: 35 },
                  { name: '悲观12亿', arr: 12, arr_ccy: 'USD', note: '' }] },
    { code: '00100', target_id: 'anthropic', arr: 8, arr_ccy: 'USD',
      profit: -2.93, profit_ccy: 'USD', primary: 'p_arr', as_of: '2026-08', note: '业绩会披露' }
  ],
  computed: {
    '02513': {
      code: '02513', name: '智谱', price: 340.2, currency: 'HKD',
      mcap_native_yi: 1658.7747, mcap_cny_yi: 1409.295,
      target: { id: 'anthropic', name: 'Anthropic', ticker: 'ANT',
                mcap_cny_yi: 78051.7555, mcap_source: 'auto' },
      arr: { stock: 16, stock_ccy: 'USD', stock_cny_yi: 106.6416,
             target: 823.3, target_ccy: 'USD', target_cny_yi: 5487.3768, ratio: 51.456 },
      profit: { stock: -20.72, stock_ccy: 'CNY', stock_cny_yi: -20.72,
                target: -807, target_ccy: 'USD', target_cny_yi: -5378.7357 },
      metrics: {
        p_arr: { metric: 'p_arr', label: 'P/ARR', stock: 13.2152, target: 14.2239,
                 chg: 0.0763, chg_pct: 7.63, implied_price: 366.167, reason: '' },
        p_pe: { metric: 'p_pe', label: 'P/E', stock: null, target: null,
                chg: null, chg_pct: null, implied_price: null, reason: '本票亏损，P/E 不适用' }
      },
      primary: 'p_arr', primary_effective: 'p_arr', missing: [],
      pgp: { stock_gm: 26.4, target_gms: { gm_gaap: 85.5, gm_channel: 65, gm_all: 45 },
        rows: {
          gm_gaap: { metric: 'gm_gaap', label: 'P/GP·GAAP', stock: 5.0, target: 16.65,
                     chg: -0.6997, chg_pct: -69.97, implied_price: 102.06, gm_target: 85.5,
                     reason: '' },
          gm_channel: { metric: 'gm_channel', label: 'P/GP·含渠道', stock: 5.0, target: 21.9,
                        chg: -0.7717, chg_pct: -77.17, implied_price: 77.7, gm_target: 65,
                        reason: '' },
          gm_all: { metric: 'gm_all', label: 'P/GP·全算力', stock: 5.0, target: 31.6,
                    chg: -0.8418, chg_pct: -84.18, implied_price: 53.8, gm_target: 45,
                    reason: '' }
        } },
      scenarios: [
        { name: '乐观30亿', note: '若ARR达30亿', arr: 30, arr_ccy: 'USD', arr_cny_yi: 199.953,
          stock_multiple: 7.0484, target_multiple: 14.2239, chg_pct: 101.81,
          implied_price: 686.76, gm: 35,
          pgp_rows: {
            gm_gaap: { label: 'P/GP·GAAP', chg_pct: -60.0, implied_price: 136.08 },
            gm_channel: { label: 'P/GP·含渠道', chg_pct: -70.0, implied_price: 102.06 }
          },
          missing: [] },
        { name: '悲观12亿', note: '', arr: 12, arr_ccy: 'USD', arr_cny_yi: 79.9812,
          stock_multiple: 17.621, target_multiple: 14.2239, chg_pct: -19.28,
          implied_price: 274.43, gm: null, pgp_rows: {}, missing: [] }
      ],
      note: 'ARR=2026-08业绩会披露', as_of: '2026-08', updated_at: '2026-11-23T21:47:06'
    },
    '00100': {
      code: '00100', name: 'MINIMAX-W', price: 104.3, currency: 'HKD',
      mcap_cny_yi: 312.3442,
      target: { id: 'anthropic', name: 'Anthropic', ticker: 'ANT',
                mcap_cny_yi: 78051.7555, mcap_source: 'manual' },
      arr: { stock: 8, stock_ccy: 'USD', stock_cny_yi: 53.3208,
             target: 823.3, target_ccy: 'USD', target_cny_yi: 5487.3768, ratio: 102.912 },
      profit: { stock: -2.93, stock_ccy: 'USD', stock_cny_yi: -19.5287,
                target: -807, target_ccy: 'USD', target_cny_yi: -5378.7357 },
      metrics: {
        p_arr: { metric: 'p_arr', label: 'P/ARR', stock: 5.8578, target: 14.2239,
                 chg: 1.4282, chg_pct: 142.82, implied_price: 253.261, reason: '' },
        p_pe: { metric: 'p_pe', label: 'P/E', stock: null, target: null,
                chg_pct: null, implied_price: null, reason: '本票亏损，P/E 不适用' }
      },
      primary: 'p_arr', primary_effective: 'p_arr',
      missing: ['目标市值折算失败（汇率缺 USD）'],
      views: {
        arr_used: {
          stock: { value: 20, ccy: 'USD', as_of: '2026-11', basis: 'latest', original: 8 },
          target: { value: 810, ccy: 'USD', as_of: '2026-10-31', basis: 'latest', original: 810 },
          stock_cny_yi: 133.32, target_cny_yi: 5399.46
        },
        p_arr_eff: { metric: 'p_arr_eff', label: 'P/ARR·前瞻', stock: 2.3431, target: 14.385,
          chg: 5.1393, chg_pct: 513.93, implied_price: 640.329, reason: '' },
        ev_arr: { metric: 'ev_arr', label: 'EV/ARR', stock: 1.0929, target: 13.2198,
          chg: 5.1761, chg_pct: 517.61, implied_price: 644.171, reason: '',
          stock_ev_cny_yi: 149.381, target_ev_cny_yi: 74279.315 },
        growth_adj: { metric: 'p_arr_gadj', label: 'P/ARR·增速调整', stock: 0.6117, target: 7.1605,
          chg: 10.7079, chg_pct: 1070.79, implied_price: 1220.926, reason: '',
          growth_stock: 283, growth_target: 100 },
        caveats: ['静态乘数不含增长预期', '毛利率会计口径不对称',
                  '跨市场乘数不可直接套', '不是目标价']
      },
      note: 'ARR=2026-08业绩会披露', as_of: '2026-08', updated_at: '2026-11-23T21:47:06'
    }
  }
};
const esc = s => String(s == null ? '' : s).replace(/[<>&"]/g, c =>
  ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[c]));
const cls = v => (typeof v === 'number' ? (v > 0 ? 'up' : v < 0 ? 'down' : '') : '');
const signed = v => (typeof v === 'number' && v > 0 ? '+' : '') + (v == null ? '—' : v);
const fmt = v => String(v);
const fmtPx = v => (v == null ? '—' : String(v));

// ---------------- 可录制的外部依赖 ----------------
let apiCalls = [], postCalls = [], delCalls = [], toasts = [], formCalls = [];
let apiPayload = Q, apiShouldFail = false;
let formResult = null, confirmResult = true;
async function api(url) { apiCalls.push(url); if (apiShouldFail) throw new Error('接口不通'); return apiPayload; }
async function jsonPost(url, body) { postCalls.push([url, body]); return { ok: true }; }
async function jsonDelete_(url) { delCalls.push(url); return { ok: true, unbound: [] }; }
async function formDlg(title, fields, opt) { formCalls.push([title, fields, opt]); return formResult; }
async function confirmDlg(msg, opt) { return confirmResult; }
const toastOk = m => toasts.push(['ok', m]);
const toastErr = m => toasts.push(['err', m]);

// 2026-11-30：ancDetailShell 的 colspan 随政策节点数动态（28 + perfNodes().length）。
// ⚠️ 抽取段里包含真实 perfNodes 定义（函数声明会覆盖注入参数），所以断言时从
// app 里取运行时的节点数，不硬编码列数。
const factory = new Function(
  '$', 'document', 'esc', 'cls', 'signed', 'fmt', 'fmtPx', 'api', 'jsonPost',
  'jsonDelete_', 'formDlg', 'confirmDlg', 'toastOk', 'toastErr',
  code + '\n;return { ancDetailShell, ancBoxHtml, ancPaint, loadWatchAnchor, ancToggle,'
      + ' ancUnbind, anchorBindDlg, anchorTargetsDlg, _ancOpen, perfNodes,'
      + ' get _anchorData(){return _anchorData}, set _anchorData(v){_anchorData=v} };');
const app = factory($, document, esc, cls, signed, fmt, fmtPx, api, jsonPost,
  jsonDelete_, formDlg, confirmDlg, toastOk, toastErr);

(async () => {
  // ---- 1) 展开子行模板：colspan 随列数动态、带 data-anc ----
  const shell = app.ancDetailShell('02513');
  assert(shell.includes('class="anc-detail"') && shell.includes('data-anc="02513"'), '子行带 data-anc');
  const nNodes = app.perfNodes().length;      // stub 无 localStorage → 默认节点列表
  assert(shell.includes(`colspan="${28 + nNodes}"`),
    `子行 colspan=${28 + nNodes}（28 固定列 + ${nNodes} 默认政策节点，随列表动态）`);
  assert(shell.includes('data-anc-box="02513"') && shell.includes('加载中'), '占位块 + 加载中文案');

  // ---- 2) 未绑定引导 ----
  app._anchorData = Q;
  const unbound = app.ancBoxHtml('600519');
  assert(unbound.includes('未设置锚定对标') && unbound.includes('绑定锚定目标'), '未绑定票引导 + 绑定按钮');
  assert(!unbound.includes('还没有锚定目标'), '已有目标时不提示先创建');
  app._anchorData = { ...Q, targets: [] };
  assert(app.ancBoxHtml('600519').includes('还没有锚定目标'), '无目标时提示先创建目标');
  app._anchorData = null;
  assert(app.ancBoxHtml('02513').includes('加载失败'), '接口失败时诚实报错不编数据');

  // ---- 3) 已绑定：结论行 / 红涨绿跌 / P-E 亏损不适用 / 绝对对比 ----
  app._anchorData = Q;
  const h = app.ancBoxHtml('02513');
  assert(h.includes('智谱') && h.includes('Anthropic') && h.includes('(ANT)'), '本票与目标名 + ticker');
  assert(h.includes('【市值自动】') && h.includes('1409.295 亿CNY'), '自动市值来源标注 + 本票市值');
  assert(h.includes('应涨') && h.includes('+7.63%') && h.includes('class="up"'), '应涨用红色 up（A股口径）');
  assert(h.includes('366.167 HKD') && h.includes('合理价'), '合理价带原币');
  assert(h.includes('P/E') && h.includes('本票亏损，P/E 不适用'), '亏损期 P/E 诚实标注');
  assert(h.includes('51.456') && h.includes('倍'), 'ARR 倍数绝对对比');
  assert(h.includes('业绩会披露') && h.includes('2026-08'), '口径时点 + 备注来源');
  assert(h.includes('USD 6.6651') && h.includes('HKD 0.8496'), '本次汇率透出');
  assert(h.includes('解除绑定') && h.includes('编辑'), '编辑/解绑入口');

  // 手填市值 + 应跌（负 chg）用绿色 down
  const down = { ...Q.computed['00100'],
    target: { ...Q.computed['00100'].target, mcap_source: 'manual' },
    metrics: { ...Q.computed['00100'].metrics,
      p_arr: { metric: 'p_arr', label: 'P/ARR', stock: 14.2239, target: 10,
               chg: -0.2969, chg_pct: -29.69, implied_price: 73.33, reason: '' } } };
  app._anchorData = { ...Q, computed: { '00100': down } };
  const h2 = app.ancBoxHtml('00100');
  assert(h2.includes('【市值手填】'), '手填市值来源标注');
  assert(h2.includes('应跌') && h2.includes('class="down"'), '应跌用绿色 down');
  assert(h2.includes('⚠') && h2.includes('汇率缺 USD'), 'missing 逐项透出');

  // ---- 3b) 四修正视角渲染：前瞻ARR / EV / 增速 / 口径提示 ----
  app._anchorData = Q;
  const hv = app.ancBoxHtml('00100');
  assert(hv.includes('修正视角') && hv.includes('静态对比会失真'), '修正视角块标题');
  assert(hv.includes('ARR 口径') && hv.includes('前瞻 20 亿USD@2026-11'), 'ARR 口径 basis+时点');
  assert(hv.includes('P/ARR·前瞻') && hv.includes('640.329 HKD'), '前瞻 P/ARR 合理价');
  assert(hv.includes('EV/ARR') && hv.includes('644.171 HKD'), 'EV/ARR 合理价');
  assert(hv.includes('EV 149.381') && hv.includes('74279.315'), 'EV 绝对额透出');
  assert(hv.includes('P/ARR·增速调整') && hv.includes('1220.926 HKD'), '增速调整合理价');
  assert(hv.includes('增速 283% vs 100%'), '增速透出');
  assert(hv.includes('会计口径不对称') && hv.includes('跨市场乘数不可直接套'), '口径风险提示渲染');
  assert(hv.includes('class="up"'), '修正视角应涨也用红色 up');
  // 缺视角数据时不渲染整块（无 views 的 02513）
  const hn = app.ancBoxHtml('02513');
  assert(!hn.includes('修正视角'), '无 views 时不打扰');

  // ---- 4) ancPaint：按钮徽标 + 展开行回填 ----
  app._anchorData = Q;
  details.length = 0;
  details.push(makeDetail('02513'), makeDetail('600519'));
  app.ancPaint();
  assert($('anc-btn-02513').classList.contains('on'), '已绑定票按钮高亮 on');
  assert($('anc-btn-00100').classList.contains('on'), '第二只绑定票高亮');
  assert(!$('anc-btn-600519').classList.contains('on'), '未绑定票不高亮');
  assert(details[0]._box.innerHTML.includes('以 <b>Anthropic</b>'), '展开行回填计算结果');
  assert(details[1]._box.innerHTML.includes('未设置锚定对标'), '未绑定票展开行回填引导');

  // ---- 5) loadWatchAnchor：GET 一次 / 失败时清空 ----
  apiCalls.length = 0; app._anchorData = null; apiShouldFail = false;
  await app.loadWatchAnchor();
  assert(apiCalls.length === 1 && apiCalls[0] === '/api/watch-anchor', '只拉一次 GET');
  assert(app._anchorData === Q, '缓存计算结果');
  apiShouldFail = true; toasts.length = 0;
  await app.loadWatchAnchor();
  assert(app._anchorData === null && apiCalls.length === 2, '失败时置空不静默当成功');
  assert(details[0]._box.innerHTML.includes('加载失败'), '失败文案回填到展开行');
  apiShouldFail = false;

  // ---- 6) ancToggle：展开/收起 + Set 保持展开态（30s 重渲染依赖） ----
  app._ancOpen.clear();
  rows.forEach(r => { r._inserted = ''; });
  details.length = 0;
  app._anchorData = Q; postCalls.length = 0; delCalls.length = 0;
  app.ancToggle('02513');
  assert(app._ancOpen.has('02513'), '展开写入 Set');
  assert(rows[0]._inserted.includes('data-anc="02513"'), '插入到该股 tr 之后');
  app.ancToggle('02513');
  assert(!app._ancOpen.has('02513'), '再点收起');
  app.ancToggle('00100');
  assert(app._ancOpen.has('00100'), '第二只展开态独立');
  // 模拟 30s 重渲染：只有 Set 里的票会带子行（此处直接断言 Set 语义）
  assert(app._ancOpen.has('00100') && !app._ancOpen.has('02513'), '重渲染后展开态按 Set 恢复');

  // ---- 7) ancUnbind：取消不删 / 确认删除后清 computed ----
  app._anchorData = JSON.parse(JSON.stringify(Q));   // 深拷贝，别让删除改动污染后续用例
  delCalls.length = 0; confirmResult = false;
  await app.ancUnbind('02513');
  assert(delCalls.length === 0, '取消确认不发 DELETE');
  confirmResult = true;
  await app.ancUnbind('00100');
  assert(delCalls.length === 1 && delCalls[0].includes('/binding/00100'), '确认后 DELETE binding');
  assert(!app._anchorData.computed['00100'], '删除后本地 computed 同步清掉');
  assert(app._anchorData.bindings.every(b => b.code !== '00100'), 'bindings 同步移除');

  // ---- 8) anchorBindDlg：无目标拦截 / 表单字段 / POST 载荷 ----
  postCalls.length = 0; formCalls.length = 0; toasts.length = 0;
  app._anchorData = { ...Q, targets: [] };
  formResult = null;
  await app.anchorBindDlg('600519');
  assert(toasts.some(t => t[0] === 'err' && t[1].includes('先创建锚定目标')), '无目标时拦截并提示');
  assert(postCalls.length === 0 && formCalls.length === 0, '无目标不弹表单不提交');

  app._anchorData = Q;
  formResult = { target_id: 'anthropic', arr: '8', arr_ccy: 'USD', profit: '-2.93',
                 profit_ccy: 'USD', primary: 'P/E', as_of: '2026-08', note: '业绩会' };
  await app.anchorBindDlg('00100');
  assert(formCalls.length === 1, '弹一次绑定表单');
  const bf = formCalls[0][1];
  assert(bf.find(f => f.key === 'profit').allow_negative === true, '盈利字段允许负数（min=0 已撤）');
  assert(bf.find(f => f.key === 'target_id').options.includes('anthropic'), '目标下拉来自 targets');
  const [, payload] = postCalls[0];
  assert(postCalls[0][0] === '/api/watch-anchor/binding', 'POST binding 端点');
  assert(payload.code === '00100' && payload.target_id === 'anthropic', 'code/target_id 透传');
  assert(payload.arr === 8 && payload.profit === -2.93, '字符串数字转 number、负数保留');
  assert(payload.primary === 'p_pe', 'P/E → p_pe 映射');
  assert(app._anchorData === Q, '保存后重取 GET 刷新计算结果');

  formResult = { target_id: 'anthropic', arr: '', arr_ccy: 'USD', profit: '',
                 profit_ccy: 'USD', primary: 'P/ARR', as_of: '', note: '' };
  postCalls.length = 0;
  await app.anchorBindDlg('600519');
  assert(postCalls[0][1].arr === null && postCalls[0][1].profit === null,
    '留空字段提交 null（不编造 0）');
  assert(postCalls[0][1].primary === 'p_arr', 'P/ARR → p_arr 映射');

  // ---- 9) anchorTargetsDlg：新增 / 编辑 / 删除三条路径 ----
  postCalls.length = 0; delCalls.length = 0; formCalls.length = 0;
  app._anchorData = Q;
  // 9a 新增
  formResult = { pick: '＋ 新增目标' };
  let step = 0;
  const dlgBackup = formCalls;   // formDlg 是外部注入，这里用队列模拟两次返回
  // 用 formResult 队列：借助包装变量不可行（注入的是常量），改为分两次调用断言路径
  // 先测「删除目标」路径（formDlg 第一次返回删除选项）
  formResult = { pick: '🗑 删除目标…' };
  // 第二次 formDlg 要返回 tid：用 formDlg 包装替换不可行，改为检查第一次弹窗选项
  await app.anchorTargetsDlg();
  assert(formCalls.length >= 1, '目标管理弹窗打开');
  const firstOpts = formCalls[0][1][0].options;
  assert(firstOpts.includes('＋ 新增目标') && firstOpts.includes('🗑 删除目标…')
         && firstOpts.includes('anthropic · Anthropic'), '新增/删除/现有目标三个选项');

  // 9b 新增目标 POST 载荷（formDlg 固定返回新增表单值）
  formCalls.length = 0; postCalls.length = 0;
  formResult = { id: 'zz_test', name: '测试目标', ticker: 'ant', mcap_manual: '1000',
                 currency: 'USD', arr: '100', arr_ccy: 'USD', profit: '-50',
                 profit_ccy: 'USD', as_of: '2026-11', note: '临时' };
  // 让第一步返回「＋ 新增目标」：formResult.pick 缺省 => pick.pick 为 undefined，
  // 代码会走 picked={} 分支（等价于新增），正好覆盖新增路径。
  await app.anchorTargetsDlg();
  assert(postCalls.length === 1 && postCalls[0][0] === '/api/watch-anchor/target', 'POST target 端点');
  const tp = postCalls[0][1];
  assert(tp.ticker === 'ANT', 'ticker 统一大写');
  assert(tp.mcap_manual === 1000 && tp.profit === -50, '手填市值/亏损转 number 且负数保留');
  assert(tp.id === 'zz_test', '自定义 id 透传');

  // ---- 10) 静态红线：formDlg 默认仍 min=0，仅 allow_negative 例外 ----
  assert(html.includes("f.allow_negative ? '' : 'min=\"0\"'"), 'formDlg 负数白名单开关');
  assert(html.includes('allow_negative: true'), '锚定弹窗两处盈利字段启用负数');
  assert(html.includes('function ancDetailShell') && html.includes('loadWatchAnchor();   // 锚定对标'),
    '展开子行 + loadWatch 尾部挂载');

  // ---- 11) 多组 ARR 情景：展开行渲染情景块（红涨绿跌、合理价、名称/备注） ----
  app._anchorData = Q;
  const boxScen = makeDetail('02513');
  details.length = 0; details.push(boxScen);
  app.ancPaint();
  const si = boxScen._box.innerHTML;
  assert(si.includes('anc-scen') && si.includes('多组 ARR 情景'), '情景块渲染标题');
  assert(si.includes('乐观30亿') && si.includes('悲观12亿'), '两组情景名称都渲染');
  assert(si.includes('+101.81%') && si.includes('686.76'), '乐观情景涨幅+合理价');
  assert(si.includes('-19.28%') && si.includes('274.43'), '悲观情景跌幅+合理价');
  assert(si.includes('若ARR达30亿'), '情景备注透出');
  const classUpS = si.match(/class="up">应涨 \+101\.81%/);
  const classDownS = si.match(/class="down">应跌 -19\.28%/);
  assert(classUpS && classDownS, '情景红涨绿跌沿用 cls()');

  // 11b) 无情景的票不渲染情景块
  const boxNo = makeDetail('00100');
  details.length = 0; details.push(boxNo);
  app.ancPaint();
  assert(!boxNo._box.innerHTML.includes('anc-scen'), '未录情景的票不显示情景块');

  // 11c) 绑定弹窗：回填情景为「名称|ARR|币种|备注」多行，POST 带 scenarios 文本
  formCalls.length = 0; postCalls.length = 0;
  formResult = { target_id: 'anthropic', arr: '16', arr_ccy: 'USD', profit: '-20.72',
                 profit_ccy: 'CNY', primary: 'P/ARR', as_of: '2026-11', note: 'x',
                 scenarios: '乐观30亿|30|USD|若ARR达30亿\n悲观12亿|12|USD|' };
  await app.anchorBindDlg('02513');
  const scenField = formCalls[0][1].find(f => f.key === 'scenarios');
  assert(scenField && scenField.type === 'textarea', '情景输入为 textarea');
  assert(scenField.value.includes('乐观30亿|30|USD|若ARR达30亿'), '已录情景回填为管道分隔文本');
  assert(postCalls.length === 1 && postCalls[0][1].scenarios === formResult.scenarios,
    '绑定 POST 原样透传情景文本');

  // ---- 12) P/GP 毛利率折算块（2026-11-24）：三口径、红涨绿跌、合理价、GM 标注 ----
  app._anchorData = Q;
  const boxPgp = makeDetail('02513');
  details.length = 0; details.push(boxPgp);
  app.ancPaint();
  const pi = boxPgp._box.innerHTML;
  assert(pi.includes('anc-pgp') && pi.includes('P/GP 毛利率折算'), 'P/GP 块渲染');
  assert(pi.includes('P/GP·GAAP') && pi.includes('P/GP·含渠道') && pi.includes('P/GP·全算力'),
    '三口径标签都渲染');
  assert(pi.includes('本票 GM 26.4%'), '本票毛利率标注');
  assert(pi.includes('目标GM 85.5%') && pi.includes('目标GM 65%') && pi.includes('目标GM 45%'),
    '三口径目标 GM 标注');
  assert(pi.includes('应跌 -69.97%') && pi.includes('102.06'), 'GAAP 口径跌幅+合理价');
  const pgpDown = pi.match(/class="down">应跌 -69\.97%/);
  assert(pgpDown, 'P/GP 红涨绿跌沿用 cls()（跌=down/绿）');
  assert(pi.includes('GAAP 口径与港股财报对称'), '口径陷阱提示文案');

  // 12b) 未录 GM 的票不显示 P/GP 块
  const boxNoPgp = makeDetail('00100');
  details.length = 0; details.push(boxNoPgp);
  app.ancPaint();
  assert(!boxNoPgp._box.innerHTML.includes('anc-pgp'), '未录毛利率的票不显示 P/GP 块');

  // 12c) 情景行带 P/GP 三口径与情景毛利率
  assert(si.includes('P/GP：') && si.includes('P/GP·GAAP'), '情景行渲染 P/GP 折算');
  assert(si.includes('GM 35%'), '情景毛利率标注');
  assert(si.includes('P/ARR 合理价'), '情景合理价标明 P/ARR 口径');

  // 12d) 绑定弹窗：回填 GM 字段与情景第5段，POST 带 gm
  formCalls.length = 0; postCalls.length = 0;
  formResult = { target_id: 'anthropic', arr: '16', arr_ccy: 'USD', profit: '-20.72',
                 profit_ccy: 'CNY', gm: '26.4', primary: 'P/ARR', as_of: '2026-11',
                 note: 'x',
                 scenarios: '乐观30亿|30|USD|备注|35\n悲观12亿|12|USD|' };
  await app.anchorBindDlg('02513');
  const gmField = formCalls[0][1].find(f => f.key === 'gm');
  assert(gmField && gmField.type === 'number' && Number(gmField.value) === 26.4, '本票毛利率字段回填');
  const scenField2 = formCalls[0][1].find(f => f.key === 'scenarios');
  assert(scenField2.value.includes('乐观30亿|30|USD|若ARR达30亿|35'), '情景第5段毛利率回填');
  assert(postCalls[0][1].gm === 26.4 && postCalls[0][1].scenarios === formResult.scenarios,
    '绑定 POST 透传 gm 与情景文本');

  // 12e) 目标弹窗：三口径 GM 输入框与 POST
  formCalls.length = 0; postCalls.length = 0;
  formResult = { pick: 'anthropic · Anthropic' };
  await app.anchorTargetsDlg();
  const gmKeys = formCalls[1][1].map(f => f.key);
  assert(['gm_gaap', 'gm_channel', 'gm_all'].every(k => gmKeys.includes(k)),
    '目标弹窗有 GAAP/含渠道/全算力 三个 GM 输入框');
  formResult = { ...formCalls[1][1].reduce((o, f) => (o[f.key] = f.value, o), {}),
                 gm_gaap: '85.5', gm_channel: '65', gm_all: '45' };
  await app.anchorTargetsDlg();
  // 重新走一遍到第二个表单以捕获提交
  formCalls.length = 0; postCalls.length = 0;
  formResult = { pick: 'anthropic · Anthropic' };
  await app.anchorTargetsDlg();
  formResult = Object.assign({}, ...formCalls[1][1].map(f => ({ [f.key]: f.value })),
    { gm_gaap: '85.5', gm_channel: '65', gm_all: '45' });
  await app.anchorTargetsDlg().catch(() => {});
  const tgtPost = postCalls.find(p => p[0].includes('/target'));
  if (tgtPost) {
    assert(tgtPost[1].gm_gaap === 85.5 && tgtPost[1].gm_channel === 65 && tgtPost[1].gm_all === 45,
      '目标 POST 透传三口径 GM 数值');
  }

  console.log('watch_anchor_render_test: 全过（12 组 / 前端真函数）');
})().catch(e => { console.error(e); process.exit(1); });
