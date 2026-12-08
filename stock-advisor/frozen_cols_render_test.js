/* 冻结列（横向滚动时「代码/名称」冻结在左侧）前端离线验证。
   跑法：node frozen_cols_render_test.js
   覆盖：① 整段主脚本语法自检  ② 冻结列模块纯逻辑（打类/跳过合并单元格/偏移计算/
   行重绘后自动重算）  ③ 静态接线（CSS 规则、data-frozen 标记、镜像表头联动）。 */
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
  const tmp = path.join(os.tmpdir(), '_frozen_syntax_check_' + process.pid + '.js');
  fs.writeFileSync(tmp, html.slice(s, e), 'utf8');
  try { execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' }); }
  finally { try { fs.unlinkSync(tmp); } catch (_) {} }
});

// ---------------- stub DOM ----------------
function makeClassList() {
  const s = new Set();
  return {
    add: (...xs) => xs.forEach(x => s.add(x)), remove: x => s.delete(x), contains: x => s.has(x),
    toggle: (x, v) => { if (v) s.add(x); else s.delete(x); },
    _set: s,
  };
}
function makeStyle() {
  const props = {};
  return {
    setProperty(k, v) { props[k] = String(v); },
    getPropertyValue(k) { return props[k] === undefined ? '' : props[k]; },
    get length() { return Object.keys(props).length; },
  };
}
function makeCell(w, colSpan) {
  return {
    w, colSpan: colSpan || 1, classList: makeClassList(),
    getBoundingClientRect: () => ({ width: w, left: 0, top: 0, right: w, bottom: 0 }),
  };
}
function makeRow(cells) { return { cells }; }

const WIDTHS = [26, 72, 96, 60, 60, 50];   // 勾选框/代码/名称/现价/涨跌幅/...
function headCells() { return makeRow(WIDTHS.map(w => makeCell(w))); }
function bodyCells(colSpanFirst) {
  const cs = WIDTHS.map(w => makeCell(w));
  if (colSpanFirst) cs[0] = makeCell(900, 19);   // 自选表锚定展开子行 <td colspan="19">
  return makeRow(cs);
}

// ---------------- ② 冻结列模块逻辑 ----------------
const a = html.indexOf('// ---- 冻结列（2026-12-08');
const b = html.indexOf('// ---- 首屏引导 ----');
assert(a > 0 && b > a, '冻结列函数段存在');

function runModule(table, extra) {
  const wrap = Object.assign({ paddingLeft: '0px', overflowX: 'auto' }, (extra && extra.wrap) || {});
  const rows = extra && extra.rows ? extra.rows : [headCells(), bodyCells()];
  const style = makeStyle();
  const tbl = {
    tagName: 'TABLE',
    dataset: { frozen: String((extra && extra.frozen) || 3) },
    style,
    parentElement: wrap,
    querySelectorAll: sel => (sel === 'tr' ? rows : []),
    querySelector: sel => (sel === 'thead tr' ? rows[0] : null),
  };
  const moCallbacks = [];
  class MO { constructor(cb) { moCallbacks.push(cb); } observe() {} }
  class RO { constructor(cb) { this.cb = cb; } observe() {} }
  const document = { querySelectorAll: sel => (sel === '[data-frozen]' ? [tbl] : []) };
  const getComputedStyle = el => ({
    paddingLeft: (el && el.paddingLeft !== undefined) ? el.paddingLeft : '0px',
    overflowX: (el && el.overflowX) ? el.overflowX : 'auto',
  });
  const window = { ResizeObserver: RO };
  const fn = new Function('document', 'getComputedStyle', 'MutationObserver', 'ResizeObserver', 'window',
    html.slice(a, b) + '\nreturn { setupFrozenTable, initFrozenCols };');
  const api = fn(document, getComputedStyle, MO, RO, window);
  api.initFrozenCols();
  return { tbl, rows, style, moCallbacks, api, wrap };
}

ok('initFrozenCols 给前 N 列打 .fzc / .fzc-j', () => {
  const m = runModule(null);
  const h = m.rows[0];
  assert(h.cells[0].classList.contains('fzc') && h.cells[0].classList.contains('fzc-0'), '第1列未打类');
  assert(h.cells[1].classList.contains('fzc-1'), '第2列未打类');
  assert(h.cells[2].classList.contains('fzc-2'), '第3列未打类');
  assert(!h.cells[3].classList.contains('fzc'), '第4列不该冻结');
  assert(h.cells[2].classList.contains('fzc-last'), '最后一根冻结列缺 fzc-last');
});

ok('表体行同样打类（不是只有表头）', () => {
  const m = runModule(null);
  const b = m.rows[1];
  assert(b.cells[0].classList.contains('fzc-0'), '表体第1列未打类');
  assert(b.cells[2].classList.contains('fzc-2'), '表体第3列未打类');
  assert(!b.cells[3].classList.contains('fzc'), '表体第4列不该冻结');
});

ok('合并单元格（colspan>1）不冻结', () => {
  const m = runModule(null, { rows: [headCells(), bodyCells(true)] });
  const b = m.rows[1];
  assert(!b.cells[0].classList.contains('fzc'), 'colspan=19 的展开行被冻了');
});

ok('left 偏移 = 前面各列实际宽度之和', () => {
  const m = runModule(null);
  assert.strictEqual(m.style.getPropertyValue('--fz0'), '0.00px', '--fz0');
  assert.strictEqual(m.style.getPropertyValue('--fz1'), '26.00px', '--fz1');
  assert.strictEqual(m.style.getPropertyValue('--fz2'), '98.00px', '--fz2');
});

ok('容器 padding-left 会计入偏移（sticky 原点与内容原点错开）', () => {
  const m = runModule(null, { wrap: { paddingLeft: '4px' } });
  assert.strictEqual(m.style.getPropertyValue('--fz1'), '30.00px', '--fz1 未补 padding');
});

ok('行重绘（tbody 替换）后自动重算', () => {
  const m = runModule(null);
  assert(m.moCallbacks.length >= 1, 'MutationObserver 未注册');
  const fresh = bodyCells();
  m.rows.push(fresh);
  m.moCallbacks[m.moCallbacks.length - 1]();   // 模拟 DOM 变化后的回调
  assert(fresh.cells[0].classList.contains('fzc-0'), '新行未打类');
  assert.strictEqual(m.style.getPropertyValue('--fz2'), '98.00px', '偏移被写坏');
});

ok('N=2 的表只冻结前两列', () => {
  const m = runModule(null, { frozen: 2 });
  assert(m.rows[0].cells[1].classList.contains('fzc-1'), '第2列未打类');
  assert(!m.rows[0].cells[2].classList.contains('fzc'), '第3列不该冻结');
  assert.strictEqual(m.style.getPropertyValue('--fz2'), '', '--fz2 不该写');
});

// ---------------- ③ 静态接线 ----------------
ok('HTML：5 张表标记了 data-frozen', () => {
  const n = (html.match(/<table[^>]*\sdata-frozen="/g) || []).length;
  assert.strictEqual(n, 5, 'data-frozen 标记数 = ' + n);
  assert(/<table data-frozen="3">/.test(html), '自选股表应冻结 3 列');
  assert(/<table class="hold-table" data-frozen="2">/.test(html), '持仓表应冻结 2 列');
  assert(/id="liq-table" data-frozen="2"/.test(html), '清仓模拟表未标记');
  assert(/id="attr-table" data-frozen="2"/.test(html), '月度归因表未标记');
  assert(/<table class="tbl" data-frozen="2">/.test(html), '区间波动表未标记');
});

ok('CSS：冻结列规则齐全', () => {
  assert(/\.fzc \{ position: sticky; background: var\(--card\); \}/.test(html), '缺 .fzc 基础规则');
  for (let j = 0; j < 4; j++) {
    assert(new RegExp('\\.fzc-' + j + ' \\{ left: var\\(--fz' + j + ', 0px\\); \\}').test(html), '缺 .fzc-' + j);
  }
  assert(/thead th\.fzc \{ z-index: 2; \}/.test(html), '缺表头冻结格层级');
  assert(/#wf-head-mirror th\.fzc \{ position: relative; left: 0; z-index: 2; \}/.test(html), '缺镜像表头冻结格规则');
});

ok('CSS：.watch-scroll 左边距/内边距归零（冻结列 sticky 原点对齐）', () => {
  const m = html.match(/\.watch-scroll \{[^}]*\}/);
  assert(m, '未找到 .watch-scroll 规则');
  assert(/margin-left: 0/.test(m[0]) && /padding-left: 0/.test(m[0]), '.watch-scroll 未归零：' + m[0]);
});

ok('镜像表头：冻结列单独反向平移 + 复制 --fz 变量', () => {
  assert(/th\.classList && th\.classList\.contains\('fzc'\)/.test(html), '镜像未处理冻结列位移');
  assert(/pn\.indexOf\('--fz'\) === 0/.test(html), '镜像未复制 --fz 变量');
});

console.log('frozen_cols_render_test: ' + (fail ? fail + ' 组失败' : '全过') + '（' + pass + ' 组 / 前端真函数）');
