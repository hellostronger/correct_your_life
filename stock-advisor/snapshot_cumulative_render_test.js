/* 快照「累计收益（今年至今）」卡片（2026-12-18）前端离线验证。
   跑法：node snapshot_cumulative_render_test.js
   覆盖：① 主脚本语法自检
         ② 静态接线（卡片容器、位置、调用点）
         ③ 纯逻辑（金额/收益率/差额方向/口径说明/缺数据兜底） */
const fs = require('fs');
const path = require('path');
const os = require('os');
const assert = require('assert');
const { execFileSync } = require('child_process');

const raw = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const html = raw.replace(/\r\n/g, '\n');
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
  const tmp = path.join(os.tmpdir(), '_snapcum_syntax_' + process.pid + '.js');
  fs.writeFileSync(tmp, html.slice(s, e), 'utf8');
  try { execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' }); }
  finally { try { fs.unlinkSync(tmp); } catch (_) {} }
});

// ---------------- ② 静态接线 ----------------
ok('快照 tab 里有「累计收益」卡片容器', () => {
  assert(html.includes('id="snap-cumulative"'), '缺 snap-cumulative 容器');
  assert(html.includes('累计收益（今年至今）'), '缺卡片标题');
});

ok('卡片插在 tab-snapshot 里、且在「快照对照」之前', () => {
  const sec = html.indexOf('<section id="tab-snapshot"');
  assert(sec > 0, '没找到 tab-snapshot');
  const cum = html.indexOf('id="snap-cumulative"');
  const rep = html.indexOf('id="snap-report"');
  assert(cum > sec && rep > 0 && cum < rep, '累计收益卡片不在快照对照之前');
});

ok('报告加载后调用了累计收益渲染', () => {
  assert(html.includes('renderSnapshotCumulative(rep.ytd, rep.account, rep.snapshot)'),
    'loadSnapshotReport 没调用 renderSnapshotCumulative');
  assert(html.includes('function renderSnapshotCumulative('), '缺 renderSnapshotCumulative');
});

ok('函数名不与既有前端函数冲突', () => {
  const cnt = (html.match(/function renderSnapshotCumulative\(/g) || []).length;
  assert(cnt === 1, 'renderSnapshotCumulative 定义了 ' + cnt + ' 次');
});

// ---------------- ③ 纯逻辑 ----------------
function extractFn(name) {
  const start = html.indexOf('function ' + name + '(');
  assert(start >= 0, '未找到函数 ' + name);
  const end = html.indexOf('\n}\n', start);
  assert(end > start, '未找到函数 ' + name + ' 的结尾');
  return html.slice(start, end + 3);
}

const SNMONEY = (v, signed) => {
  if (v == null) return '\u2014';
  const n = Number(v);
  const s = Math.abs(n).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (signed && n > 0) return '+' + s;
  return (n < 0 ? '-' : '') + s;
};
const SNCOLOR = () => 'COLOR';
const ESC = (s) => String(s == null ? '' : s).replace(/[&<>]/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));

function run(ytd, account, snap) {
  const captured = {};
  const $ = () => ({ set innerHTML(v) { captured.html = v; }, get innerHTML() { return captured.html; } });
  const src = extractFn('renderSnapshotCumulative');
  const fn = new Function('$', '_snMoney', '_snColor', 'esc',
    src + '; return renderSnapshotCumulative;')(
      $, SNMONEY, SNCOLOR, ESC);
  fn(ytd, account, snap);
  return captured.html || '';
}

const YTD = {
  total: -610961.45, delta: 21737.38, before: -632698.83, flat_gain: 18503.94,
  flat_total: -614194.89, gap_vs_flat: 3233.44, anchor_real_pnl: -522411.13,
  anchor_gap: 88550.32, source: 'system', snap_date: '2026-11-19',
};
const ACC = { computed: { implied_principal_cny: 1105759.1 } };

ok('卡片显示躺平与实际两个累计金额', () => {
  const out = run(YTD, ACC, { date: '2026-11-19' });
  assert(out.includes(SNMONEY(-614194.89, true)), '缺躺平累计金额');
  assert(out.includes(SNMONEY(-610961.45, true)), '缺实际累计金额');
});

ok('收益率按隐含本金计算并写明分母', () => {
  const out = run(YTD, ACC, { date: '2026-11-19' });
  const pct = (-610961.45 / 1105759.1 * 100).toFixed(2) + '%';
  assert(out.includes(pct), '缺实际累计收益率 ' + pct);
  assert(out.includes('隐含本金'), '没写明收益率分母');
});

ok('差额为正时显示「少亏」，为负时显示「多亏」', () => {
  const out = run(YTD, ACC, { date: '2026-11-19' });
  assert(out.includes('少亏'), 'gap>0 应显示少亏');
  const out2 = run(Object.assign({}, YTD, { gap_vs_flat: -5000 }), ACC, { date: '2026-11-19' });
  assert(out2.includes('多亏'), 'gap<0 应显示多亏');
});

ok('差额文案不带多余正号', () => {
  const out = run(YTD, ACC, { date: '2026-11-19' });
  assert(out.includes('少亏 ' + SNMONEY(3233.44)), '差额文案不对');
  assert(!out.includes('少亏 +'), '差额带了多余正号');
});

ok('写清躺平口径（不是从第一笔起全程躺平）', () => {
  const out = run(YTD, ACC, { date: '2026-11-19' });
  assert(out.includes('快照前实际盈亏'), '缺躺平口径拆解');
  assert(out.includes('不是'), '没提醒躺平口径的边界');
});

ok('没有 ytd 时给占位而不是报错', () => {
  const out = run(null, ACC, null);
  assert(out.includes('没有累计收益数据'), '缺数据兜底文案');
  assert(!out.includes('NaN'), '兜底里出现 NaN');
});

ok('缺隐含本金时收益率给破折号，不显示 NaN', () => {
  const out = run(YTD, { computed: {} }, { date: '2026-11-19' });
  assert(!out.includes('NaN'), '缺本金时出现 NaN');
  assert(!out.includes('Infinity'), '缺本金时出现 Infinity');
});

console.log('');
console.log(pass + ' passed, ' + fail + ' failed');
if (fail) process.exit(1);
