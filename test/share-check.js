/* ==========================================================================
   業種別 売買シェアの遷移 ── 画面の通し検査

     node test/share-check.js
     PB_PAGE=/workspace/playbench/share.html node test/share-check.js

   見るのは配線だけ。読み込む JSON は、この検査の中で組み立てた
   作り物である（市場データではないし、意味のある図にもならない）。
   仕様書 §0 は架空データでの「検証」を禁じているが、ここで確かめるのは
   手法の妥当性ではなく DOM が組み上がるかどうかである。

   実データを通した確認は、python/jquants_fetch.py share-json が
   書き出したものを手で読ませて行う。
   ========================================================================== */
'use strict';
const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');
const http = require('http');

const PAGE = process.env.PB_PAGE || path.join(__dirname, '..', 'web', 'share.html');
const ROOT = path.dirname(PAGE);
const MIME = { '.html': 'text/html', '.css': 'text/css', '.js': 'text/javascript' };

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

/* 乱数を引かない作り物。日付だけ実在の営業日っぽく並べる。 */
function fixture(nDays) {
  const sectors = ['9', '10', '15'];
  const labels = { '9': '電機・精密', '10': '情報通信', '15': '銀行' };
  const dates = [];
  let d = new Date(Date.UTC(2026, 3, 20));
  while (dates.length < nDays) {
    const w = d.getUTCDay();
    if (w !== 0 && w !== 6) dates.push(d.toISOString().slice(0, 10));
    d.setUTCDate(d.getUTCDate() + 1);
  }
  const mk = (f) => {
    const o = {};
    sectors.forEach((c, j) => o[c] = dates.map((_, i) => f(i, j)));
    return o;
  };
  /* 合計が 100 になるように作る（画面はそれを前提にしていないが、
     実物と同じ形にしておく） */
  const raw = mk((i, j) => 20 + 10 * j + 5 * Math.sin(i * 0.3 + j));
  const share = {};
  dates.forEach((_, i) => {
    const tot = sectors.reduce((s, c) => s + raw[c][i], 0);
    sectors.forEach(c => { (share[c] = share[c] || [])[i] = raw[c][i] / tot * 100; });
  });
  return {
    generated: '2026-08-21 00:00',
    sectors, labels, dates, share,
    breadth: mk((i, j) => 1.0 + 0.25 * Math.sin(i * 0.21 + j * 1.3)),
    effn: mk((i, j) => 6 + j * 4 + 2 * Math.cos(i * 0.17)),
    top1: mk((i, j) => 40 - j * 8 + 5 * Math.sin(i * 0.11)),
    ref: { '9': [20, 45], '10': [10, 30], '15': [3, 12] }
  };
}

async function feed(page, obj, name) {
  await page.setInputFiles('#sh-load input[type=file]', {
    name: name || 'share.json', mimeType: 'application/json',
    buffer: Buffer.from(JSON.stringify(obj), 'utf8')
  });
  await page.waitForTimeout(250);
}

(async () => {
  const { srv, port } = await serve(ROOT);
  const URL = `http://127.0.0.1:${port}/${path.basename(PAGE)}`;
  console.log('検査対象: ' + PAGE);

  const browser = await chromium.launch({ executablePath: process.env.PB_CHROME || undefined });
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
  await ctx.route(u => u.hostname === 'www.googletagmanager.com', r =>
    r.fulfill({ status: 200, contentType: 'application/javascript', body: '' }));
  const page = await ctx.newPage();
  const errors = [];
  /* 同梱データが無い頁では fetch が 404 になる。画面側は捕まえていて
     赤字も出さないが、ブラウザは必ずコンソールに resource エラーを残す。
     これは想定どおりの結末なので数えない ── ただし「404 を全部無視」に
     すると本物の取りこぼしまで見えなくなるので、どの URL が 404 だったかを
     記録して、同梱データのぶんだけを外す。 */
  const notFound = [];
  page.on('response', r => { if (r.status() === 404) notFound.push(r.url()); });
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => {
    if (m.type() !== 'error') return;
    const t = m.text();
    const isResource = /Failed to load resource/.test(t);
    const onlyBundled = notFound.length > 0
      && notFound.every(u => /share_sector17\.json$/.test(u));
    if (isResource && onlyBundled) return;
    errors.push('console: ' + t);
  });
  await page.goto(URL, { waitUntil: 'networkidle' });

  /* ══════════════════════════════════════════════════════════════════ */
  head('0. 同梱データを自動で読むこと');

  {
    /* 頁と同じ場所に data/share_sector17.json があれば、選ばなくても出る。
       無い頁（単体版など）では 404 になるが、そこで赤字を出さないこと。 */
    const bundled = path.join(ROOT, 'data', 'share_sector17.json');
    const has = fs.existsSync(bundled);
    console.log('  （同梱データ: ' + (has ? bundled : 'なし') + '）');

    if (has) {
      const st0 = await page.locator('#sh-state').textContent();
      ok('選ばなくても読み込まれる', /業種/.test(st0) && /営業日/.test(st0), st0.trim());
      ok('表が組み上がっている', await page.locator('#sh-table tbody tr').count() > 0);
      ok('期間の切り替えが出ている', await page.locator('#sh-tabs button').count() === 5);
      /* 同梱データが本物かどうかまでは見ない。形だけ確かめる */
      const n = await page.evaluate(() => {
        const tr = document.querySelector('#sh-table tbody tr');
        return tr ? tr.querySelectorAll('td.sh-band')[0].querySelectorAll('i').length : 0;
      });
      ok('色帯が引かれている', n > 0, n + 'コマ');
    } else {
      const st0 = await page.locator('#sh-state').textContent();
      ok('同梱データが無くても赤字を出さない', !/読めません|失敗|エラー/.test(st0), st0.trim());
      ok('読み込みの箱は出ている', await page.locator('#sh-load input[type=file]').count() === 1);
    }
    /* どちらの場合も、ファイルを選ぶ道は残っていること */
    ok('ファイル選択は常に使える',
      await page.locator('#sh-load input[type=file]').count() === 1);
  }

  /* ══════════════════════════════════════════════════════════════════ */
  head('1. 読み込み前 ── 頁自身は数字を埋め込んでいないこと');

  ok('計算の芯が載っている', await page.evaluate(() => typeof window.PBSHARE === 'object'));
  ok('読み込みの箱がある', await page.locator('#sh-load input[type=file]').count() === 1);

  /* 数字は別ファイルから来る。頁そのものに焼き込まない ── 焼き込むと
     データを差し替えるたびに頁を組み直すことになる。 */
  const embedded = await page.evaluate(() => {
    const txt = Array.from(document.scripts)
      .filter(s => !s.src)
      .map(s => s.textContent || '').join('');
    return /\d{4}-\d{2}-\d{2}/.test(txt) || /\[\s*\d+\.\d+\s*,\s*\d+\.\d+\s*,/.test(txt);
  });
  ok('頁のインライン script に日付や数字の並びが無い', !embedded);

  /* ══════════════════════════════════════════════════════════════════ */
  head('2. 壊れた JSON で黙らないこと');

  await feed(page, { hello: 'world' }, 'wrong.json');
  ok('形が違えば断る', /がありません/.test(await page.locator('#sh-state').textContent()),
    (await page.locator('#sh-state').textContent()).trim());

  const short = fixture(30);
  short.share['9'] = short.share['9'].slice(0, 5);
  await feed(page, short, 'ragged.json');
  ok('本数が合わなければ断る', /合いません/.test(await page.locator('#sh-state').textContent()),
    (await page.locator('#sh-state').textContent()).trim());
  ok('断ったあとも表を出したままにしない',
    await page.locator('#sh-table .blank').count() === 1);

  /* ══════════════════════════════════════════════════════════════════ */
  head('3. 読み込んで描く');

  const fx = fixture(90);
  await feed(page, fx, 'share.json');
  const state = await page.locator('#sh-state').textContent();
  ok('形と期間を言う', /3業種/.test(state) && /90営業日/.test(state), state.trim());
  ok('期間の切り替えが5つ出る', await page.locator('#sh-tabs button').count() === 5);
  ok('行が業種の数だけ出る', await page.locator('#sh-table tbody tr').count() === 3);
  ok('既定は直近3か月',
    /直近3か月/.test(await page.locator('#sh-tabs button.is-on').textContent()));

  /* 並びは直近シェアの降順 */
  const names = await page.locator('#sh-table tbody tr td:first-child').allTextContents();
  const lastShare = fx.sectors.map(c => [fx.labels[c], fx.share[c][fx.share[c].length - 1]])
    .sort((a, b) => b[1] - a[1]).map(x => x[0]);
  ok('並びは直近シェアの降順', JSON.stringify(names) === JSON.stringify(lastShare),
    names.join(' / '));

  /* ══════════════════════════════════════════════════════════════════ */
  head('4. 期間を切り替える');

  const seen = [];
  for (const [k, t] of [['m4', '直近4か月'], ['m3', '直近3か月'], ['m2', '直近2か月'],
                        ['m1', '直近1か月'], ['w2', '直近2週間']]) {
    await page.locator('#sh-tabs button', { hasText: t }).click();
    await page.waitForTimeout(120);
    /* :first-of-type は要素型（td）で判定されるのでクラスには効かない。
       1列目は業種名で .sh-band を持たないため、素直に添字で取る。 */
    const cells = await page.evaluate(() => {
      const tr = document.querySelector('#sh-table tbody tr');
      return tr ? tr.querySelectorAll('td.sh-band')[0].querySelectorAll('i').length : 0;
    });
    const range = (await page.locator('#sh-range').textContent()).trim();
    seen.push({ k, cells, range });
    ok(t + ' が描ける', cells > 0, cells + '営業日  ' + range);
  }
  const cnt = seen.map(x => x.cells);
  ok('期間が短いほどコマ数が少ない',
    cnt[0] > cnt[1] && cnt[1] > cnt[2] && cnt[2] > cnt[3] && cnt[3] > cnt[4],
    cnt.join(' > '));

  /* 2週間は暦で14日ぶん。営業日なら10日前後になる */
  ok('直近2週間が営業日で10日前後', seen[4].cells >= 8 && seen[4].cells <= 12,
    seen[4].cells + '営業日');

  /* ══════════════════════════════════════════════════════════════════ */
  head('5. 色が意味どおりか');

  await page.locator('#sh-tabs button', { hasText: '直近3か月' }).click();
  await page.waitForTimeout(120);

  ok('1コマに日付と値が付く（title）', await page.evaluate(() => {
    const i = document.querySelector('#sh-table .sh-band i');
    return !!i && /\d{4}-\d{2}-\d{2}/.test(i.title);
  }));

  /* 広がりが 1.00 ちょうどの日は、どちらの色も付かない（透明に近い） */
  const flat = fixture(40);
  flat.breadth['9'] = flat.dates.map(() => 1.0);
  await feed(page, flat, 'flat.json');
  await page.waitForTimeout(150);
  ok('広がり 1.00 は無色', await page.evaluate(() => {
    const tr = Array.from(document.querySelectorAll('#sh-table tbody tr'))
      .find(r => r.cells[0].textContent === '電機・精密');
    const i = tr.querySelectorAll('.sh-band')[1].querySelector('i');
    const bg = i.style.background || i.style.backgroundColor;
    return /,\s*0\)/.test(bg) || /0\.000/.test(bg);
  }));

  const hi = fixture(40);
  hi.breadth['9'] = hi.dates.map(() => 1.40);   // 上限より上
  await feed(page, hi, 'hi.json');
  await page.waitForTimeout(150);
  ok('広がりが上限を超えても頭打ちで壊れない', await page.evaluate(() => {
    const tr = Array.from(document.querySelectorAll('#sh-table tbody tr'))
      .find(r => r.cells[0].textContent === '電機・精密');
    const i = tr.querySelectorAll('.sh-band')[1].querySelector('i');
    return /176,\s*58,\s*36/.test(i.style.background || i.style.backgroundColor);
  }));

  /* ══════════════════════════════════════════════════════════════════ */
  head('6. 欠測を落とさず、埋めもしないこと');

  const gap = fixture(40);
  gap.breadth['15'] = gap.breadth['15'].map((v, i) => (i % 7 === 0 ? null : v));
  await feed(page, gap, 'gap.json');
  await page.waitForTimeout(150);
  ok('欠測の日はコマを飛ばさない', await page.evaluate(() => {
    const tr = Array.from(document.querySelectorAll('#sh-table tbody tr'))
      .find(r => r.cells[0].textContent === '銀行');
    const b = tr.querySelectorAll('.sh-band')[1];
    return b.querySelectorAll('i').length === tr.querySelectorAll('.sh-band')[0].querySelectorAll('i').length;
  }));
  ok('欠測の日は色を塗らない', await page.evaluate(() => {
    const tr = Array.from(document.querySelectorAll('#sh-table tbody tr'))
      .find(r => r.cells[0].textContent === '銀行');
    const is = tr.querySelectorAll('.sh-band')[1].querySelectorAll('i');
    return Array.from(is).some(i => /transparent/.test(i.style.background));
  }));

  /* ══════════════════════════════════════════════════════════════════ */
  head('7. 見た目');

  /* 期間を変えても表の幅が変わらないこと。以前はコマ幅を px で決めていて、
     期間が延びるほど帯が伸び、4か月では表 1994px に対し器が 1024px で
     横スクロールが要った。いまは残り幅を flex で等分するので、コマが
     細くなるだけで幅は動かない。 */
  {
    await page.setViewportSize({ width: 1280, height: 1200 });
    const seen2 = [];
    for (const t of ['直近2週間', '直近1か月', '直近4か月']) {
      await page.locator('#sh-tabs button', { hasText: t }).click();
      await page.waitForTimeout(150);
      seen2.push(await page.evaluate(() => {
        const wrap = document.querySelector('#sh-table .grid__wrap');
        const tbl = wrap.querySelector('table');
        const tr = document.querySelector('#sh-table tbody tr');
        const band = tr.querySelectorAll('td.sh-band')[0];
        return {
          table: Math.round(tbl.scrollWidth),
          wrap: Math.round(wrap.clientWidth),
          band: Math.round(band.getBoundingClientRect().width),
          nameH: Math.round(tr.cells[0].getBoundingClientRect().height),
          cells: band.querySelectorAll('i').length
        };
      }));
    }
    const widths = seen2.map(x => x.table);
    ok('期間を変えても表の幅が変わらない',
      Math.max(...widths) - Math.min(...widths) <= 2, widths.join(' / ') + ' px');
    ok('どの期間でも横スクロールしない',
      seen2.every(x => x.table <= x.wrap + 1),
      seen2.map(x => x.table + '≦' + x.wrap).join(' / '));

    const bands = seen2.map(x => x.band);
    ok('帯の幅も期間で変わらない',
      Math.max(...bands) - Math.min(...bands) <= 4, bands.join(' / ') + ' px');
    ok('帯が潰れていない（見出しに幅を取られていない）',
      Math.min(...bands) > 200, Math.min(...bands) + ' px');

    /* コマ数が増えたぶんだけ細くなる ── 幅は同じなので当然そうなるが、
       ここが崩れると「はみ出す」か「隙間が空く」のどちらかになる */
    ok('期間が長いほどコマは細い',
      seen2[0].cells < seen2[2].cells,
      seen2.map(x => x.cells + 'コマ').join(' < '));

    /* 業種名の折り返し。以前は4行になって高さ82pxだった */
    const heights = seen2.map(x => x.nameH);
    ok('業種名が1行に収まる', Math.max(...heights) < 45,
      '高さ ' + heights.join(' / ') + ' px');
    ok('いちばん長い業種名でも折り返さない', await page.evaluate(() => {
      const rows = [...document.querySelectorAll('#sh-table tbody tr')];
      const hs = rows.map(r => Math.round(r.cells[0].getBoundingClientRect().height));
      return Math.max(...hs) - Math.min(...hs) <= 2;
    }));
  }


  for (const w of [1280, 720, 390]) {
    await page.setViewportSize({ width: w, height: 1000 });
    await page.waitForTimeout(150);
    const over = await page.evaluate(() =>
      document.documentElement.scrollWidth - document.documentElement.clientWidth);
    ok(w + 'px で横に溢れない', over <= 1, 'はみ出し ' + over + 'px');
  }
  await page.setViewportSize({ width: 1280, height: 1000 });

  /* ══════════════════════════════════════════════════════════════════ */
  head('8. 例外');
  ok('画面側の例外がゼロ', errors.length === 0, errors.join(' / '));

  console.log('\n' + '═'.repeat(60));
  await browser.close();
  srv.close();
  if (bad) { console.log('❌ ' + bad + ' 件が通らなかった'); process.exit(1); }
  console.log('✅ 画面の配線はすべて通った');
  console.log('   通したのは作り物であって市場データではない。');
  console.log('   この頁は推定も検定もしないので、外部検証にあたるものは無い。');
})();
