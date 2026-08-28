import { chromium } from 'playwright';
const b = await chromium.launch({ executablePath: '/opt/pw-browsers/chromium' });
const p = await b.newPage({ viewport: { width: 1280, height: 1000 }, deviceScaleFactor: 1 });
const errs = [];
p.on('pageerror', e => errs.push('pageerror: ' + e.message));
p.on('console', m => { if (m.type() === 'error') errs.push('console: ' + m.text()); });
await p.goto('http://127.0.0.1:8765/demand.html', { waitUntil: 'networkidle' });
await p.waitForTimeout(600);
await (await p.$('input[type=file]')).setInputFiles(process.argv[2]);
await p.waitForTimeout(1800);
await p.screenshot({ path: process.argv[3], fullPage: true });
const t = await p.evaluate(() => document.body.innerText);
console.log(t.slice(t.indexOf('判断日とゲート'), t.indexOf('判断日とゲート') + 1500));
if (errs.length) { console.log('--- エラー ---'); errs.slice(0,6).forEach(e => console.log(e)); }
else console.log('\n[JS エラーなし]');
await b.close();
