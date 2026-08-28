/* ==========================================================================
   需給フロー ── 画面の通し検査

     node test/demand-check.js
     PB_PAGE=/workspace/playbench/demand.html node test/demand-check.js

   見るのは配線だけ。読み込む JSON は、この検査の中で組み立てた作り物で
   ある（市場データではない）。仕様書 §0 は架空データでの「検証」を
   禁じているが、ここで確かめるのは手法の妥当性ではなく DOM が組み上がるか
   どうかである。

   実データを通した確認は、demand_flow.py screen --out-json が書き出した
   ものを手で読ませて行う。

   ★ この頁がデータを同梱していないことも、ここで見る。診断には銘柄コードが
     入るので、public な置き場に同梱すると銘柄別データの再配布になる。
     同梱は「うっかり足す」形で入りうるし、入っても画面は正常に見える。
   ========================================================================== */
'use strict';
const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');
const http = require('http');

const PAGE = process.env.PB_PAGE || path.join(__dirname, '..', 'web', 'demand.html');
const ROOT = path.dirname(PAGE);
const MIME = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript', '.json': 'application/json' };

let bad = 0;
const ok = (label, cond, detail) => {
  console.log((cond ? '  ✅ ' : '  ❌ ') + label + (detail ? '   ' + detail : ''));
  if (!cond) bad++;
};
const head = s => console.log('\n' + s + '\n' + '─'.repeat(s.length));

function serve(root) {
  return new Promise(resolve => {
    const srv = http.createServer((req, res) => {
      let p = decodeURIComponent(req.url.split('?')[0]);
      if (p === '/') p = '/' + path.basename(PAGE);
      /* ブラウザが必ず取りに来る。ここで 404 を返すと、その1件を
         見逃すために resource エラー全体を無視することになり、
         demand.css の取り違えのような本物の 404 まで隠れる。 */
      if (p === '/favicon.ico') { res.writeHead(204); res.end(); return; }
      const file = path.join(root, p);
      if (!file.startsWith(root) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
        res.writeHead(404); res.end('not found'); return;
      }
      res.writeHead(200, { 'Content-Type': MIME[path.extname(file)] || 'application/octet-stream' });
      res.end(fs.readFileSync(file));
    });
    srv.listen(0, '127.0.0.1', () => resolve({ srv, port: srv.address().port }));
  });
}

/* 作り物。ゲートが開いた日を模す。 */
function fixture(over) {
  const sectors = ['9', '5', '2', '4', '7'];
  const stress = [0.319, 0.377, 0.426, 0.435, 0.474];
  const weeks = [];
  for (let i = 0; i < 8; i++) {
    const d = new Date(Date.UTC(2026, 3, 3 + i * 7));
    const end = d.toISOString().slice(0, 10);
    const pub = new Date(d.getTime() + 6 * 864e5).toISOString().slice(0, 10);
    /* 末尾3週は買い越し。手前に売り越しを挟んで、連続が切れる形にする */
    const net = (i >= 5) ? 1e6 * (i + 1) : (i === 4 ? -2e6 : 5e5);
    weeks.push({ week_end: end, available_from: pub, net: net, buying: net > 0 });
  }
  const stock = (code, regime, price, lo, hi, trend) => ({
    Code: code, Sector17Code: '9', SectorMarginStress: 0.319, Regime: regime,
    Action: regime === 'REGIME_B' ? 'BUY_SIGNAL' : 'HOLD_OR_WATCH',
    Label: regime, Reason: '検査用', CurrentPrice: price,
    POCLow: lo, POCHigh: hi, POCMidPrice: (lo + hi) / 2,
    DistanceFromPOC: (price - hi) / hi, MarginTrend: trend
  });
  const base = {
    generated: '2026-08-28T00:00:00Z',
    as_of: '2026-05-29',
    gate_open: true,
    foreign_streak: 3,
    top_sectors: ['9', '5', '2'],
    note: '',
    flow_source: '検査用',
    sector_stress: sectors.map((s, i) => ({
      sector: s, stress: stress[i], rank: i + 1, passed: i < 3, date: '2026-05-29'
    })),
    flow_weeks: weeks,
    counts: { buy: 2, avoid: 1, watch: 1 },
    buy: [stock('68070', 'REGIME_B', 2527, 2400, 2500, 'DECREASING'),
          stock('51870', 'REGIME_B', 1124, 1000, 1100, 'DECREASING')],
    avoid: [stock('11110', 'REGIME_C', 900, 1000, 1100, 'INCREASING')],
    watch: [stock('22220', 'REGIME_A', 1050, 1000, 1100, 'FLAT')],
    config: { top_n: 3, weeks: 3 }
  };
  return Object.assign(base, over || {});
}

async function feed(page, obj) {
  await page.setInputFiles('#dm-load input[type=file]', {
    name: 'demand.json', mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(obj), 'utf8')
  });
  await page.waitForTimeout(250);
}

const text = (page, sel) => page.$eval(sel, n => n.innerText).catch(() => '');

(async () => {
  const { srv, port } = await serve(ROOT);
  const browser = await chromium.launch({
    executablePath: process.env.PW_CHROMIUM || '/opt/pw-browsers/chromium'
  });
  const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
  const errors = [];
  const notFound = [];
  /* playbench 版は計測タグ（外部ホスト）を読む。この環境は外へ出られない
     ので必ず失敗するが、それは頁の不具合ではない。
     ただし**この頁自身のファイル**が読めないのは不具合なので、
     ホストで分ける ── 外部だけを見逃し、127.0.0.1 のものは落とす。 */
  const foreign = [];
  const isLocal = (u) => u.indexOf('http://127.0.0.1:') === 0;
  page.on('requestfailed', r => { if (!isLocal(r.url())) foreign.push(r.url()); });
  /* data/demand_flow.json の 404 は設計どおりの落ち方（データを置かない
     配備では「無い」のが正しい）。それ以外の 404 は不具合として拾う。 */
  const expected404 = (u) => /\/data\/demand_flow[^/]*\.json$/.test(u);
  page.on('response', r => {
    if (r.status() === 404 && isLocal(r.url()) && !expected404(r.url())) notFound.push(r.url());
  });
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  page.on('console', m => {
    if (m.type() !== 'error') return;
    const t = m.text();
    /* 「読めなかった」系は、外部ホストのぶんだけ見逃す。
       この頁のファイルが読めなければ notFound / 下の判定で落ちる。 */
    if (/Failed to load resource/.test(t) && notFound.length === 0) return;
    errors.push('console: ' + t);
  });

  await page.goto('http://127.0.0.1:' + port + '/' + path.basename(PAGE),
                  { waitUntil: 'networkidle' });

  /* ══════════════════════════════════════════════════════════════════ */
  head('1. データがあってもなくても壊れないこと');

  /* 頁は data/demand_flow.json があれば自動で読み、無ければファイル選択に
     落ちる。どちらの配備でも壊れないことを見る。

     ★ この JSON は 390銘柄ぶんの銘柄コードと終値（J-Quants の生の値）を
       持つ。2026-08-28、所有者の判断で public な playbench にも置く
       ことになった（金額を落とした版を配る案は採らなかった）。
       したがって「公開の配備には置かない」という不変条件は、
       もう成り立たない。

       PB_NO_DATA=1 は残してある ── 方針を戻すときに、置かれていないことを
       機械で確かめる口が要るため。 */
  const dataFiles = fs.existsSync(path.join(ROOT, 'data'))
    ? fs.readdirSync(path.join(ROOT, 'data')).filter(f => /^demand_flow.*\.json$/.test(f))
    : [];
  const mustBeEmpty = process.env.PB_NO_DATA === '1';
  const dataOk = !mustBeEmpty && dataFiles.length > 0;
  if (mustBeEmpty) {
    ok('公開の配備に診断データが置かれていない', dataFiles.length === 0,
       dataFiles.join(' / ') + ' ── 置くと銘柄コードと終値が誰でも取れる');
  } else if (dataOk) {
    ok('診断データが置いてある（自動で読む配備）', dataFiles.length > 0,
       dataFiles.join(' / ') || ('無し ── ' + ROOT + '/data/ を見た'));
  } else {
    ok('診断データは置かれていない（読み込み式で動く配備）', dataFiles.length === 0);
  }

  /* 頁そのものが銘柄コードを抱えていないか。うっかり書き込んでも画面は
     正常に見えるので、ここで見ないと気づけない。 */
  const html = fs.readFileSync(PAGE, 'utf8');
  ok('頁に4桁以上の銘柄コードらしき塊が無い',
     !/["'](\d{4,5})0?["']\s*:/.test(html),
     'データが埋め込まれていないか');

  await page.waitForTimeout(500);
  if (dataOk) {
    /* 置いてあるなら、何も操作せずに描けていること（アップロード不要） */
    const st0 = await text(page, '#dm-state');
    ok('置いてあるデータを自動で読む', /判断日/.test(st0), st0);
    /* Layer 1 の順位はゲートの開閉によらず必ず出る。
       Layer 3 の行数で見ると、ゲートが閉じた日（＝ほとんどの週）に
       赤くなってしまう ── 0件はこの系の正常な状態である。 */
    ok('操作なしで Layer 1 が描かれる',
       (await page.$$('#dm-l1 tbody tr')).length > 0);
  } else {
    /* 無い配備では、自動読み込みが 404 になっても壊れず、
       ファイル選択に落ちること。public 側はこれが正常な状態 */
    const before = await text(page, '#dm-l3');
    ok('読み込む前は空の案内が出る', /読み込むと/.test(before),
       JSON.stringify(before.slice(0, 40)));
    const st0 = await text(page, '#dm-state');
    ok('データが無くても壊れず、ファイル選択に落ちる', /未読込/.test(st0), st0);
  }

  /* ══════════════════════════════════════════════════════════════════ */
  head('2. 壊れた JSON は理由を言って止まる');

  await feed(page, { as_of: '2026-05-29' });   // buy/avoid/watch が無い
  let state = await text(page, '#dm-state');
  ok('配列が無ければ、どれが無いかを言う', /配列ではありません/.test(state), state);

  await feed(page, { buy: [], avoid: [], watch: [], sector_stress: [], flow_weeks: [] });
  state = await text(page, '#dm-state');
  ok('as_of が無ければ、作り方を案内する', /as_of/.test(state) && /out-json/.test(state), state);

  /* ══════════════════════════════════════════════════════════════════ */
  head('3. ゲートが開いた日');

  await feed(page, fixture());
  const headTxt = await text(page, '#dm-head');
  ok('判断日が出る', /2026-05-29/.test(headTxt));
  ok('ゲートが「開」と出る', /開/.test(headTxt) && !/ゲート\s*閉/.test(headTxt));
  ok('連続買い越しの週数が出る', /3 週/.test(headTxt), headTxt.replace(/\n/g, ' ').slice(0, 90));
  ok('絞り込みの3段が出る',
     /Layer 1/.test(headTxt) && /Layer 2/.test(headTxt) && /Layer 3/.test(headTxt));

  const l1 = await text(page, '#dm-l1');
  ok('Layer 1 は落ちた業種も出す（5件）',
     (await page.$$('#dm-l1 tbody tr')).length === 5,
     '上位だけだと、足切りが僅差かどうか分からない');
  ok('業種コードが表示名になる', /電機・精密/.test(l1) && /医薬品/.test(l1));
  ok('通過した業種に印が付く',
     (await page.$$('#dm-l1 tbody tr.is-pass')).length === 3);
  ok('足切りの差を数字で言う', /差は 0\.009/.test(l1), l1.split('\n').pop());

  const l2 = await text(page, '#dm-l2');
  ok('Layer 2 は週次を並べる', (await page.$$('#dm-l2 tbody tr')).length === 8);
  ok('集計週と公表日の両方を出す', /2026-04-03/.test(l2) && /2026-04-09/.test(l2));
  ok('末尾から連続した買い越しだけを強調する',
     (await page.$$('#dm-l2 tbody tr.dm-streak')).length === 3,
     '手前の買い越しまで数えると、連続の意味が変わる');

  /* ══════════════════════════════════════════════════════════════════ */
  head('4. Layer 3 の表とタブ');

  ok('既定で買い推奨が出る', (await page.$$('#dm-l3 tbody tr')).length === 2);
  ok('診断B の行に印が付く', (await page.$$('#dm-l3 tbody tr.dm-b')).length === 2);
  ok('POC の図が銘柄ごとに出る', (await page.$$('#dm-l3 .dm-poc')).length === 2);

  ok('タブが3つ（買い・様子見・厳禁）', (await page.$$('#dm-l3tabs button')).length === 3);
  /* タブは押すたびに組み直されるので、押す前に取り直す。
     古い handle を使い回すと DOM から外れていて落ちる。 */
  const tab = async (i) => {
    const t = await page.$$('#dm-l3tabs button');
    await t[i].click();
    await page.waitForTimeout(150);
  };
  await tab(2);
  ok('厳禁に切り替わる', (await page.$$('#dm-l3 tbody tr.dm-c')).length === 1);
  await tab(1);
  ok('様子見に切り替わる', (await page.$$('#dm-l3 tbody tr')).length === 1);
  await tab(0);
  ok('買い推奨に戻る', (await page.$$('#dm-l3 tbody tr.dm-b')).length === 2);

  /* ══════════════════════════════════════════════════════════════════ */
  head('5. ゲートが閉じた日');

  /* いちばん普通に起きる状態。過去10年で3週連続の買い越しは19%しか
     成立しないので、ほとんどの週はこちらになる。
     ここが「壊れている」と読まれない形になっていること。 */
  await feed(page, fixture({
    gate_open: false, foreign_streak: 0, top_sectors: [],
    note: 'Layer 2 のゲートが閉じています（海外投資家の連続買い越し 0 週 < 必要 3 週）。診断は行いません。',
    sector_stress: fixture().sector_stress.map(s => Object.assign({}, s, { passed: false })),
    counts: { buy: 0, avoid: 0, watch: 0 }, buy: [], avoid: [], watch: []
  }));
  const shut = await text(page, '#dm-head');
  ok('ゲートが「閉」と出る', /閉/.test(shut));
  ok('閉じた理由が出る', /連続買い越し 0 週/.test(shut), '売り越しなのか未取得なのかは別の話');
  ok('Layer 1 を「上位0業種」と書かない',
     !/上位0業種/.test(shut) && /順位づけ/.test(shut),
     '止めたのは Layer 2。Layer 1 が失敗したように読ませない');
  ok('Layer 1 の順位は閉じた日も出る',
     (await page.$$('#dm-l1 tbody tr')).length === 5);
  const shutL3 = await text(page, '#dm-l3');
  ok('0件を「異常ではない」と言う', /異常ではありません/.test(shutL3), shutL3.slice(0, 60));

  /* ══════════════════════════════════════════════════════════════════ */
  head('6. 儲けの道具ではない、と書いてあること');

  const body = await page.evaluate(() => document.body.innerText);
  ok('リターンの上乗せを主張していないと明記', /リターンの上乗せは主張できません/.test(body));
  ok('下振れの数字を出している', /7\.98%/.test(body) && /14\.04%/.test(body));
  ok('0件が設計どおりだと書いてある', /19%/.test(body));
  ok('POC を支持線と呼んでいない', /POC は支持線ではありません/.test(body));
  ok('投資助言ではないと書いてある', /投資助言ではありません/.test(body));

  /* ══════════════════════════════════════════════════════════════════ */
  head('7. 狭い画面');

  await feed(page, fixture());
  for (const w of [1280, 900, 600, 390]) {
    await page.setViewportSize({ width: w, height: 1000 });
    await page.waitForTimeout(150);
    const over = await page.evaluate(() =>
      document.documentElement.scrollWidth - document.documentElement.clientWidth);
    ok(w + 'px で横に溢れない', over <= 1, 'はみ出し ' + over + 'px');
  }
  await page.setViewportSize({ width: 1280, height: 1000 });

  /* ══════════════════════════════════════════════════════════════════ */
  head('8. 明暗どちらの地でも読めること');

  for (const theme of ['dark', 'light']) {
    await page.evaluate(t => {
      if (t === 'light') document.documentElement.setAttribute('data-theme', 'light');
      else document.documentElement.removeAttribute('data-theme');
    }, theme);
    await page.waitForTimeout(120);
    const same = await page.evaluate(() => {
      const b = getComputedStyle(document.body);
      const cell = document.querySelector('#dm-l1 tbody td');
      return cell ? (b.backgroundColor === getComputedStyle(cell).color) : false;
    });
    ok(theme + ' で文字と地が同色になっていない', !same);
  }

  /* ══════════════════════════════════════════════════════════════════ */
  head('9. 例外');
  ok('この頁のファイルはすべて読めた', notFound.length === 0, notFound.join(' / '));
  if (foreign.length) {
    console.log('  （外部ホストへの ' + foreign.length + ' 件は、この環境が外へ出られないため。頁の不具合ではない）');
  }
  ok('画面側の例外がゼロ', errors.length === 0, errors.join(' / '));

  console.log('\n' + '═'.repeat(60));
  await browser.close();
  srv.close();
  if (bad) { console.log('❌ ' + bad + ' 件が通らなかった'); process.exit(1); }
  console.log('✅ 画面の配線はすべて通った');
  console.log('   通したのは作り物であって市場データではない。');
  console.log('   実データでの確認は --out-json の出力を手で読ませて行う。');
})();
