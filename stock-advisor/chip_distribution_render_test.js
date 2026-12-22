/* 筹码分布 / 区间抛压（2026-12-18）前端离线验证。
   跑法：node chip_distribution_render_test.js
   覆盖：① 整段主脚本语法自检
         ② 静态接线（弹窗/画布/持仓入口/接口路径）
         ③ 前后端接口一致（app.py 里真的有这两个端点）
         ④ 纯逻辑（股数/金额/数值格式化） */
const fs = require('fs');
const path = require('path');
const os = require('os');
const assert = require('assert');
const { execFileSync } = require('child_process');

const raw = fs.readFileSync(path.join(__dirname, 'static', 'index.html'), 'utf8');
const html = raw.replace(/\r\n/g, '\n');
const appPy = fs.readFileSync(path.join(__dirname, 'app.py'), 'utf8');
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
  const tmp = path.join(os.tmpdir(), '_chip_syntax_check_' + process.pid + '.js');
  fs.writeFileSync(tmp, html.slice(s, e), 'utf8');
  try { execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' }); }
  finally { try { fs.unlinkSync(tmp); } catch (_) {} }
});

// ---------------- ② 静态接线 ----------------
ok('筹码弹窗、画布、区间输入都在', () => {
  assert(html.includes('id="chip-modal"'), '缺 chip-modal 弹窗');
  assert(html.includes('id="chip-cv"'), '缺筹码画布');
  assert(html.includes('id="chip-tip"'), '缺悬停提示层');
  assert(html.includes('id="chip-low"'), '缺区间下沿输入');
  assert(html.includes('id="chip-high"'), '缺区间上沿输入');
  assert(html.includes('id="chip-steps"'), '缺抛压阶梯容器');
});

ok('持仓表每行有「筹码」入口', () => {
  assert(/chipOpen\('\$\{i\.code\}'\)/.test(html), '持仓行没接 chipOpen');
  assert(html.includes('function chipOpen('), '缺 chipOpen 函数');
  assert(html.includes('function chipClose('), '缺 chipClose 函数');
});

ok('前端调的接口与后端端点一致', () => {
  assert(html.includes('/api/chip-distribution?code='), '前端没调 chip-distribution');
  assert(html.includes('/api/chip-pressure?code='), '前端没调 chip-pressure');
  assert(appPy.includes('@app.get("/api/chip-distribution")'), '后端缺 chip-distribution 端点');
  assert(appPy.includes('@app.get("/api/chip-pressure")'), '后端缺 chip-pressure 端点');
});

ok('区间查询必须同时带 low 与 high', () => {
  assert(html.includes("'&low=' + lo + '&high=' + hi"), '区间查询没同时带 low/high');
});

ok('图例区分获利盘与套牢盘（现价上下）', () => {
  assert(html.includes('获利盘（现价下方）'), '缺获利盘图例');
  assert(html.includes('套牢盘（现价上方）'), '缺套牢盘图例');
  assert(html.includes('上方抛压阶梯'), '缺抛压阶梯标题');
});

ok('筹码相关函数名不与既有前端函数冲突', () => {
  const names = ['chipOpen', 'chipClose', 'chipReload', 'chipRender', 'chipDraw',
                 'chipHover', 'chipQueryPressure', 'chipRenderSteps',
                 'chipShares', 'chipMoney', 'chipNum'];
  names.forEach(n => {
    const cnt = (html.match(new RegExp('function ' + n + '\\(', 'g')) || []).length;
    assert(cnt === 1, n + ' 定义了 ' + cnt + ' 次（重名会静默覆盖）');
  });
});

// ---------------- ③ 纯逻辑 ----------------
function extractFn(name) {
  const start = html.indexOf('function ' + name + '(');
  assert(start >= 0, '未找到函数 ' + name);
  const end = html.indexOf('\n}\n', start);
  assert(end > start, '未找到函数 ' + name + ' 的结尾');
  return html.slice(start, end + 3);
}

ok('chipShares：亿/万/股三级单位', () => {
  const fn = new Function('fmt', extractFn('chipShares') + '; return chipShares;')(
    (v) => String(v));
  assert(fn(2.5e8).includes('亿股'), '亿股单位错: ' + fn(2.5e8));
  assert(fn(3e4).includes('万股'), '万股单位错: ' + fn(3e4));
  assert(fn(500) === '500 股', '股单位错: ' + fn(500));
  assert(fn(null) === '\u2014', '空值应给破折号，实际: ' + fn(null));
});

ok('chipMoney：亿/万/元三级单位', () => {
  const fn = new Function('fmt', extractFn('chipMoney') + '; return chipMoney;')(
    (v) => String(v));
  assert(fn(2.5e8).includes('亿'), '亿单位错: ' + fn(2.5e8));
  assert(fn(3e4).includes('万'), '万单位错: ' + fn(3e4));
  assert(fn(500) === '500', '元单位错: ' + fn(500));
  assert(fn(undefined) === '\u2014', '空值应给破折号');
});

ok('chipNum：坏值给破折号而不是 NaN', () => {
  const fn = new Function(extractFn('chipNum') + '; return chipNum;')();
  assert(fn(12.345, 2) === '12.35', '小数位不对: ' + fn(12.345, 2));
  assert(fn(null) === '\u2014', 'null 应给破折号');
  assert(fn(NaN) === '\u2014', 'NaN 应给破折号');
  assert(fn(undefined) === '\u2014', 'undefined 应给破折号');
});

console.log('');
console.log(pass + ' passed, ' + fail + ' failed');
if (fail) process.exit(1);
