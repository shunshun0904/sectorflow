import { chromium } from 'playwright';
const b = await chromium.launch({ executablePath: '/opt/pw-browsers/chromium' });
const p = await b.newPage();
p.on('response', r => { if (r.status() >= 400) console.log('  ' + r.status() + '  ' + r.url()); });
await p.goto('http://127.0.0.1:8765/demand.html', { waitUntil: 'networkidle' });
await (await p.$('input[type=file]')).setInputFiles('/tmp/claude-0/-home-user-sectorflow/4c63b182-2efe-5db5-ab61-076ee06e357e/scratchpad/demand_open.json');
await p.waitForTimeout(1500);
// demand.css が効いているか（クラス固有の値で確かめる）
const ok = await p.evaluate(() => {
  const w = document.querySelector('.dm-warn');
  const bar = document.querySelector('.dm-bar');
  const poc = document.querySelector('.dm-poc');
  return {
    warnBorder: w ? getComputedStyle(w).borderLeftWidth : null,
    barHeight: bar ? getComputedStyle(bar).height : null,
    pocPos: poc ? getComputedStyle(poc).position : null,
    l3rows: document.querySelectorAll('#dm-l3 tbody tr').length,
  };
});
console.log('スタイル適用:', JSON.stringify(ok));
await b.close();
