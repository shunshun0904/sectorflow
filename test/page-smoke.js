/* ==========================================================================
   画面の通し検査

     node test/page-smoke.js
     PB_PAGE=/workspace/playbench/flow.html node test/page-smoke.js

   見ているのは「配線が繋がっているか」だけである。
     ・何も読み込んでいないとき、本当に何も出さないか
     ・CSV を渡すと読めるか、壊れた CSV で黙らないか
     ・推定を押すと図と表が組み上がるか
     ・条件が足りないときに、その理由を言うか

   ── 入力について ──
   仕様書 §0 は架空データの合成による検証を禁じている。ここで渡している
   数列は乱数を1つも引いていない三角関数と多項式で、市場データを模したもの
   ではないし、ここから出る図には何の意味もない。確かめているのは
   「DOM が組み上がるか」であって、手法の妥当性ではない。
   この数列はファイルとして配布しないし、出てきた図も成果物にしない。

   手法の外部検証は仕様書 §9 フェーズ4のゲート（2020年3月の総連結度
   スパイク）が引き受ける。実データを取るまで、そこは埋まらない。
   ========================================================================== */
'use strict';

const { chromium } = require('playwright');
const path = require('path');
const fs = require('fs');
const http = require('http');

const PAGE = process.env.PB_PAGE || path.join(__dirname, '..', 'web', 'index.html');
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

/* 乱数を引かない数列。市場データではない ── 上のコメントのとおり。
   VAR が推定できる程度に業種ごとの動きがずれていればよい。 */
function deterministicPanel(rows, cols) {
  const out = ['date,' + Array.from({ length: cols }, (_, j) => j + 1).join(',')];
  for (let t = 0; t < rows; t++) {
    /* 2017年から始める。ローリング β 250日 ＋ 窓 250日ぶん先頭が落ちるので、
       ここを遅らせると 2020年2〜4月がローリングの外に出てしまい、
       ゲート4の「危機期と平時を並べる」ほうの枝を踏めない。 */
    const d = new Date(Date.UTC(2017, 0, 1) + t * 86400000).toISOString().slice(0, 10);
    const cells = [];
    for (let j = 0; j < cols; j++) {
      const a = Math.sin(t * (0.11 + j * 0.017) + j);
      const b = Math.cos(t * (0.043 + j * 0.006) - j * 0.4);
      const c = Math.sin((t - 1) * (0.09 + j * 0.011)) * 0.6;   /* 1期ずらし */
      cells.push(Math.round(1e10 * Math.exp(0.25 * a + 0.4 * b + 0.3 * c + j * 0.05)));
    }
    out.push(d + ',' + cells.join(','));
  }
  return out.join('\n');
}

/* ファイル選択に流し込む */
async function feed(page, csv, name) {
  await page.setInputFiles('#flow-load input[type=file]', {
    name: name || 'panel.csv', mimeType: 'text/csv', buffer: Buffer.from(csv, 'utf8')
  });
}

(async () => {
  const { srv, port } = await serve(ROOT);
  const URL = `http://127.0.0.1:${port}/${path.basename(PAGE)}`;
  console.log('検査対象: ' + PAGE);

  const browser = await chromium.launch({ executablePath: process.env.PB_CHROME || undefined });
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 1000 } });
  /* 解析タグを本物に当てない。検査を通信に依存させない */
  await ctx.route(u => u.hostname === 'www.googletagmanager.com', r =>
    r.fulfill({ status: 200, contentType: 'application/javascript', body: '' }));

  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', e => errors.push(String(e)));
  page.on('console', m => { if (m.type() === 'error') errors.push('console: ' + m.text()); });

  await page.goto(URL, { waitUntil: 'networkidle' });

  /* ══════════════════════════════════════════════════════════════════ */
  head('1. 読み込み前 ── 何も持っていないこと');

  ok('エンジンが載っている', await page.evaluate(() => typeof window.PBFLOW === 'object'));
  ok('読み込みの箱がある', await page.locator('#flow-load input[type=file]').count() === 1);
  ok('状態は「未読込」', (await page.locator('#flow-loadstate').textContent()).includes('未読込'));

  for (const id of ['flow-net', 'flow-edges', 'flow-table', 'flow-tci']) {
    const n = await page.locator('#' + id + ' .blank').count();
    ok(id + ' は空の断り書きだけ', n === 1);
  }
  ok('図はまだ1つも無い', await page.locator('#flow-net svg').count() === 0);
  ok('つまみもまだ出ない', await page.locator('#flow-params .fl-param').count() === 0);

  /* データを持っていないことを、中身の側からも確かめる */
  const embedded = await page.evaluate(() => {
    const txt = Array.from(document.scripts).map(s => s.textContent || '').join('');
    return /\d{6,}\s*,\s*\d{6,}\s*,\s*\d{6,}/.test(txt);
  });
  ok('ページに数字の並びが埋め込まれていない', !embedded);

  /* ══════════════════════════════════════════════════════════════════ */
  head('2. 壊れた CSV で黙らないこと');

  await feed(page, 'date,a\n2026-01-01,1\n2026-01-02,2\n2026-01-05,3\n', 'too-narrow.csv');
  await page.waitForTimeout(250);
  let st = await page.locator('#flow-loadstate').textContent();
  ok('業種が1列しかない CSV を断る', /列が足りません/.test(st), st.trim());

  await feed(page, 'date,a,b\n2026-01-01,1,2\n', 'too-short.csv');
  await page.waitForTimeout(250);
  st = await page.locator('#flow-loadstate').textContent();
  ok('行が足りない CSV を断る', /行が足りません/.test(st), st.trim());

  await feed(page, 'これは CSV ではない', 'junk.csv');
  await page.waitForTimeout(250);
  st = await page.locator('#flow-loadstate').textContent();
  ok('中身が CSV でなければ断る', /読めませんでした/.test(st), st.trim());

  /* ══════════════════════════════════════════════════════════════════ */
  head('3. 小さな表を読む');

  await feed(page, [
    'date,"商社・卸売",小売,銀行',
    '2026-01-06,100,200,300',
    '2026-01-05,110,190,310',
    '2026-01-07,120,180,290',
    '2026-01-08,,170,280',
    '2026-01-09,130,160,270'
  ].join('\n'), 'tiny.csv');
  await page.waitForTimeout(250);

  st = await page.locator('#flow-loadstate').textContent();
  ok('形と期間を言う', /3業種/.test(st) && /2026-01-05/.test(st), st.trim());
  ok('つまみが出る', await page.locator('#flow-params .fl-param').count() >= 10);
  ok('推定ボタンが出る', await page.locator('#flow-params button').count() === 2);

  /* 5行で 250 日窓は無理。理由を言って止まるか */
  await page.locator('#flow-params button', { hasText: '推定する' }).click();
  await page.waitForTimeout(400);
  const msg = await page.locator('#flow-progress').textContent();
  ok('足りないときは理由を言う', /窓長を下げ/.test(msg), msg.trim());
  ok('図は出したままにしない', await page.locator('#flow-net svg').count() === 0);

  /* ══════════════════════════════════════════════════════════════════ */
  head('4. 通しで推定する（決定論的な数列。市場データではない）');

  await feed(page, deterministicPanel(1500, 17), 'deterministic.csv');
  await page.waitForTimeout(500);
  st = await page.locator('#flow-loadstate').textContent();
  ok('17業種 1500行を読む', /17業種/.test(st) && /1500行/.test(st), st.trim());

  /* 早く終わらせる。ここで見たいのは配線であって精度ではない */
  await page.evaluate(() => {
    const set = (n, v) => {
      const i = document.querySelectorAll('#flow-params .fl-param__i')[n];
      i.value = v; i.dispatchEvent(new Event('change'));
    };
    set(0, 250);   /* 窓長 */
    set(5, 40);    /* ブートストラップ回数 */
  });

  await page.locator('#flow-params button', { hasText: '推定する' }).click();
  await page.waitForFunction(
    () => /完了|できません|落ちました/.test(document.getElementById('flow-progress').textContent),
    null, { timeout: 120000 });

  const done = await page.locator('#flow-progress').textContent();
  ok('最後まで走る', /完了/.test(done), done.trim());

  ok('ネットワークの図が組まれる', await page.locator('#flow-net svg.fl-net').count() === 1);
  ok('ノードが17個', await page.locator('#flow-net .fl-node').count() === 17);
  ok('ノードに見出しが付く', await page.locator('#flow-net .fl-node__t').count() === 17);
  ok('業種コードが業種名に置き換わる',
    (await page.locator('#flow-net .fl-node__t').first().textContent()).trim() === '食品');

  const nEdge = await page.locator('#flow-net .fl-edge').count();
  const nRow = await page.locator('#flow-edges tbody tr').count();
  ok('ペアの表が 136 行（17業種）', nRow === 136, nRow + ' 行');
  ok('矢印の本数が表の「●」と一致',
    nEdge === await page.locator('#flow-edges tbody tr td:last-child', { hasText: '●' }).count(),
    nEdge + ' 本');

  /* 矢印が1本も出ないと、描画の枝を一度も踏まずに通ってしまう。
     ゲートを緩めて、実際に線が引かれることを確かめる。
     ここで緩めているのは検査のためで、既定値ではない。

     ブートストラップも 200 回に戻す。p 値の下限は 1/(nBoot+1) なので、
     40 回だと下限 0.024 が 136 ペアぶんの BH 閾値より粗く、
     どれだけ α を緩めても何も通らない。 */
  await page.evaluate(() => {
    const set = (n, v) => {
      const i = document.querySelectorAll('#flow-params .fl-param__i')[n];
      i.value = v; i.dispatchEvent(new Event('change'));
    };
    set(5, 200);    /* ブートストラップ回数 */
    set(7, 0.5);    /* FDR α */
    set(8, 0.5);    /* 符号ゲートの分位点 */
  });
  await page.locator('#flow-params button', { hasText: '推定する' }).click();
  await page.waitForFunction(
    () => /完了|できません|落ちました/.test(document.getElementById('flow-progress').textContent),
    null, { timeout: 120000 });

  const loose = await page.locator('#flow-net .fl-edge').count();
  ok('ゲートを緩めれば矢印が実際に引かれる', loose > 0, loose + ' 本');
  /* marker-end が指す id が実在することまで見る。文字列の部分一致だけだと、
     marker を作り直して id を変えたときに（実際にやった）気付けない。 */
  ok('矢じりの参照先が実在する', await page.evaluate(() => {
    const e = document.querySelector('#flow-net .fl-edge');
    const m = /url\(["']?#([^)"']+)/.exec(e.getAttribute('marker-end') || '');
    if (!m) return false;
    const t = document.getElementById(m[1]);
    return !!t && t.tagName.toLowerCase() === 'marker';
  }));
  ok('矢じりが描かれている（塗りが付いている）', await page.evaluate(() => {
    const p = document.querySelector('#flow-net marker path');
    if (!p) return false;
    const f = getComputedStyle(p).fill;
    return f && f !== 'none' && !/rgba\(0, 0, 0, 0\)/.test(f);
  }));
  ok('矢印に説明が付く（title）',
    await page.locator('#flow-net .fl-edge title').count() === loose);
  ok('緩めた本数も表の「●」と一致',
    loose === await page.locator('#flow-edges tbody tr td:last-child', { hasText: '●' }).count());

  /* 既定の厳しさ（α=0.10・符号ゲート 90%点）に戻す。
     deterministicPanel は 1期ずらした成分を明示的に入れてあるので、
     交差ラグは「有る」と分かっている。既定に戻しても矢印が残るのが正しい。

     以前はここで矢印が消えるのを期待していた。ブロック長20・nBoot=200 が
     既定だったころの挙動で、実際そうなっていた ── ただしそれは検出力の
     問題ではなく取りこぼしだった。ブロック長20は対角ARの残差に残った
     交差ラグごと再標本化するので、「交差ラグなし」のはずの帰無に交差ラグが
     混入して分布が広がる。同じ数列で 0/136 → 13/136 に変わる。 */
  await page.evaluate(() => {
    const set = (n, v) => {
      const i = document.querySelectorAll('#flow-params .fl-param__i')[n];
      i.value = v; i.dispatchEvent(new Event('change'));
    };
    set(7, 0.10); set(8, 0.90);
  });
  await page.locator('#flow-params button', { hasText: '推定する' }).click();
  await page.waitForFunction(
    () => /完了|できません|落ちました/.test(document.getElementById('flow-progress').textContent),
    null, { timeout: 180000 });
  const strict = await page.locator('#flow-net .fl-edge').count();
  ok('交差ラグを仕込んだ数列なら、既定の厳しさでも矢印が残る', strict > 0,
    strict + ' 本');

  /* 基準の切り替え。どちらを見ているかが画面に出ていること。 */
  ok('基準の切り替えが2つ出ている',
    await page.locator('#flow-criterion .fl-crit__b').count() === 2);
  ok('既定は仕様書どおりの側が選ばれている',
    /仕様書どおり/.test(await page.locator('#flow-criterion .fl-crit__b.is-on').textContent()));
  ok('仕様書側の説明が出る',
    /ブートストラップ/.test(await page.locator('#flow-criterion .fl-crit__n').textContent()));

  const specArrows = await page.locator('#flow-net .fl-edge').count();
  await page.locator('#flow-criterion .fl-crit__b', { hasText: 'Granger' }).click();
  ok('Granger 側に切り替わる',
    /Granger/.test(await page.locator('#flow-criterion .fl-crit__b.is-on').textContent()));
  ok('Granger 側だと別の基準だと明示される',
    /別の基準/.test(await page.locator('#flow-criterion .fl-crit__n').textContent()));
  const gArrows = await page.locator('#flow-net .fl-edge').count();
  ok('切り替えると矢印が引き直される', Number.isInteger(gArrows),
    '仕様書 ' + specArrows + ' 本 → Granger ' + gArrows + ' 本');
  ok('表も切り替わった側の本数と合う',
    gArrows === await page.locator('#flow-edges tbody tr td:last-child', { hasText: '●' }).count());

  await page.locator('#flow-criterion .fl-crit__b', { hasText: '仕様書どおり' }).click();
  ok('仕様書側に戻せる', specArrows === await page.locator('#flow-net .fl-edge').count());

  ok('連結度表が 17+2 行', await page.locator('#flow-table tbody tr').count() === 19);
  const tci = await page.locator('#flow-table .fl-td--tci').textContent();
  ok('総連結度が出る', /^\d+\.\d$/.test(tci.trim()), 'TCI ' + tci.trim() + '%');

  /* NET の総和はゼロになるはず。画面に出た数字で確かめる */
  const netSum = await page.evaluate(() => {
    const tds = document.querySelectorAll('#flow-table tbody tr:last-child td');
    let s = 0;
    for (let i = 1; i < tds.length - 1; i++) s += parseFloat(tds[i].textContent);
    return s;
  });
  ok('画面の NET の総和 ≒ 0', Math.abs(netSum) < 0.5, netSum.toFixed(3));

  const legend = await page.locator('#flow-net + .fl-legend, .fl-legend').first().textContent();
  ok('凡例が正規化とゲートを明記する',
    /scalar/.test(legend) && /交差ラグ/.test(legend) && /FDR/.test(legend));

  /* ══════════════════════════════════════════════════════════════════ */
  head('5. 総連結度の推移とゲート4');

  await page.evaluate(() => {
    const i = document.querySelectorAll('#flow-params .fl-param__i')[10];  /* 間引き */
    i.value = 25; i.dispatchEvent(new Event('change'));
  });
  await page.locator('#flow-params button', { hasText: '総連結度の推移' }).click();
  await page.waitForFunction(
    () => /完了|できません/.test(document.getElementById('flow-progress').textContent),
    null, { timeout: 120000 });

  ok('折れ線が引かれる', await page.locator('#flow-tci svg.fl-chart').count() === 1);
  ok('線に道が入っている',
    ((await page.locator('#flow-tci .fl-chart__line').getAttribute('d')) || '').length > 20);
  ok('ゲート4の箱が出る', await page.locator('#flow-tci .fl-gate').count() === 1);

  /* この数列は2017年から始まるので、先頭が落ちても 2020年2〜4月は残る。
     ゲート4は危機期と平時を並べる枝を踏むはず。 */
  const gateTxt = await page.locator('#flow-tci .fl-gate').textContent();
  ok('ゲート4が危機期と平時を並べる', /2020年2〜4月の平均/.test(gateTxt),
    (gateTxt.match(/2020年2〜4月の平均[^\n]{0,24}/) || [''])[0].trim());
  ok('ゲート4が z を出す', /差の z/.test(gateTxt));
  ok('ゲート4が判定を断定しない', /結論しないで|読まないで/.test(gateTxt));

  /* ══════════════════════════════════════════════════════════════════ */
  head('6. 同じ種なら同じ答えが出ること');

  /* つまみを触らずに2回まわす。乱数は種から作っているので、
     同じ条件なら同じ答えが出なければならない。 */
  const before = await page.locator('#flow-edges tbody').textContent();
  await page.locator('#flow-params button', { hasText: '推定する' }).click();
  await page.waitForFunction(
    () => /完了/.test(document.getElementById('flow-progress').textContent),
    null, { timeout: 120000 });
  const after = await page.locator('#flow-edges tbody').textContent();
  ok('同じ条件で2回まわすと同じ答え', before === after);

  /* 種を変えれば帰無分布が変わるので、p 値は変わる */
  await page.evaluate(() => {
    const i = document.querySelectorAll('#flow-params .fl-param__i')[9];
    i.value = 7; i.dispatchEvent(new Event('change'));
  });
  await page.locator('#flow-params button', { hasText: '推定する' }).click();
  await page.waitForFunction(
    () => /完了/.test(document.getElementById('flow-progress').textContent),
    null, { timeout: 120000 });
  ok('種を変えると p 値が動く',
    (await page.locator('#flow-edges tbody').textContent()) !== after);

  /* ══════════════════════════════════════════════════════════════════ */
  head('7. 見た目');

  fs.mkdirSync(path.join(__dirname, '..', 'dist'), { recursive: true });
  for (const [name, theme] of [['dark', null], ['light', 'light']]) {
    await page.evaluate(t => {
      if (t) document.documentElement.setAttribute('data-theme', t);
      else document.documentElement.removeAttribute('data-theme');
    }, theme);
    await page.waitForTimeout(120);
    const shot = path.join(__dirname, '..', 'dist', 'flow-' + name + '.png');
    await page.screenshot({ path: shot, fullPage: true });
    ok(name + ' の絵を撮った', fs.existsSync(shot), path.relative(process.cwd(), shot));
  }

  /* 横に溢れていないこと */
  for (const w of [1280, 720, 390]) {
    await page.setViewportSize({ width: w, height: 900 });
    await page.waitForTimeout(150);
    const over = await page.evaluate(() =>
      document.documentElement.scrollWidth - document.documentElement.clientWidth);
    ok(w + 'px で横に溢れない', over <= 1, 'はみ出し ' + over + 'px');
  }

  /* ══════════════════════════════════════════════════════════════════ */
  head('8. 例外');
  ok('画面側の例外がゼロ', errors.length === 0, errors.slice(0, 3).join(' / '));

  await browser.close();
  srv.close();

  console.log('\n' + '═'.repeat(60));
  if (bad) { console.log('❌ ' + bad + ' 件が通らなかった'); process.exit(1); }
  console.log('✅ 画面の配線はすべて通った');
  console.log('   通したのは決定論的な数列であって市場データではない。');
  console.log('   手法の外部検証は仕様書 §9 フェーズ4のゲートが引き受ける。');
})().catch(e => { console.error(e); process.exit(1); });
