/* 交易记录截图存证（2026-12-13 需求 id 8）前端离线验证。
   跑法：node trade_evidence_render_test.js
   覆盖：① 整段主脚本语法自检  ② 静态接线（表单入口/接口地址/提交字段）
         ③ 纯逻辑（交易流水里的存证格子渲染、对话气泡的「带去记一笔」按钮） */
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
  const tmp = path.join(os.tmpdir(), '_ev_syntax_check_' + process.pid + '.js');
  fs.writeFileSync(tmp, html.slice(s, e), 'utf8');
  try { execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' }); }
  finally { try { fs.unlinkSync(tmp); } catch (_) {} }
});

// ---------------- ② 静态接线 ----------------
ok('记一笔表单有 📎 上传入口（文件 input + onchange）', () => {
  assert(html.includes('id="t-img-file"'), '缺 t-img-file');
  assert(html.includes('onchange="tradePickImage(event)"'), 't-img-file 没接 onchange');
  assert(html.includes('onclick="$(\'t-img-file\').click()"'), '📎 按钮没接文件选择');
});

ok('记一笔有预览条与移除按钮', () => {
  assert(html.includes('id="t-img-chip"'), '缺 t-img-chip');
  assert(html.includes('id="t-img-thumb"'), '缺 t-img-thumb');
  assert(html.includes('onclick="removePendingEvidence()"'), '移除按钮应走 removePendingEvidence');
  assert(html.includes('function removePendingEvidence()'), '缺 removePendingEvidence');
  assert(html.includes("'/api/trades/evidence/' + encodeURIComponent(name)"),
    '移除按钮应调用删除未引用存证的接口（否则每次改主意都留孤儿文件）');
  assert(/clearTradeEvidence\(\);\s*\/\/ 存证已随这笔存库/.test(html),
    '记一笔成功后只清界面、不能删文件（那是证据本体）');
  assert(/\.hide\s*\{\s*display:\s*none\s*!important/.test(html),
    '.hide 必须带 !important，否则 chip 的 inline display:flex 会盖掉隐藏');
});

ok('前端调用的存证接口与后端一致', () => {
  assert(html.includes('/api/trades/evidence/upload'), '缺上传接口');
  assert(html.includes('/api/trades/evidence/adopt'), '缺领用接口（对话截图→存证）');
  assert(html.includes("'/api/trades/' + id + '/evidence'"), '缺补挂/移除接口');
});

ok('记一笔提交带 img_name，成功后清掉暂存', () => {
  assert(html.includes('body.img_name = tEvidenceName'), '提交体没带 img_name');
  assert(/\$\('t-strategy'\)\.value = '';\n\s*clearTradeEvidence\(\);/.test(html),
    '记账成功后没清掉暂存附件');
});

ok('交易流水弹窗每行渲染存证格子', () => {
  assert(html.includes('${tradeEvidenceCell(t)}'), '流水行没渲染存证格子');
});

// ---------------- ③ 纯逻辑 ----------------
function extractFn(name) {
  const start = html.indexOf('function ' + name + '(');
  assert(start >= 0, '未找到函数 ' + name);
  const end = html.indexOf('\n}\n', start);
  assert(end > start, '未找到函数 ' + name + ' 的结尾');
  return html.slice(start, end + 3);
}

ok('tradeEvidenceCell：没挂图时给一个 📎 挂图按钮', () => {
  const fn = new Function(extractFn('tradeEvidenceCell') + '; return tradeEvidenceCell;')();
  const out = fn({ id: 12, img_name: '' });
  assert(out.includes('tradeEvidenceReplace(12)'), '缺补挂入口');
  assert(out.includes('\ud83d\udcce'), '缺 📎 图标');
  assert(!out.includes('<img'), '没挂图却渲染了缩略图');
});

ok('tradeEvidenceCell：挂过图时渲染缩略图 + 换/摘', () => {
  const fn = new Function(extractFn('tradeEvidenceCell') + '; return tradeEvidenceCell;')();
  const out = fn({ id: 12, img_name: 't-170.png' });
  assert(out.includes('/api/trades/evidence/t-170.png'), '缺存证 URL');
  assert(out.includes('<img'), '缺缩略图');
  assert(out.includes('tradeEvidenceReplace(12)'), '缺换图入口');
  assert(out.includes('tradeEvidenceRemove(12)'), '缺摘图入口');
});

ok('tradeEvidenceCell：文件名做 URL 编码（防注入/空格）', () => {
  const fn = new Function(extractFn('tradeEvidenceCell') + '; return tradeEvidenceCell;')();
  const out = fn({ id: 3, img_name: 'a b.png' });
  assert(out.includes('/api/trades/evidence/a%20b.png'), '文件名没编码');
});

ok('对话气泡：用户的截图带「带去记一笔」按钮', () => {
  const src = extractFn('chatMsgHTML');
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>]/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]));
  const fn = new Function('esc', 'fmtTs', src + '; return chatMsgHTML;')(esc, () => '');
  const user = fn({ role: 'user', text: '补一笔', img_name: 't-9.png' });
  assert(user.includes('useChatImageForTrade'), 'user 气泡缺「带去记一笔」按钮');
  assert(user.includes('t-9.png'), '按钮里没带文件名');
  const ai = fn({ role: 'assistant', text: '好', img_name: 't-9.png' });
  assert(!ai.includes('useChatImageForTrade'), 'assistant 气泡不该出现该按钮');
});

console.log('');
console.log(pass + ' passed, ' + fail + ' failed');
if (fail) process.exit(1);
