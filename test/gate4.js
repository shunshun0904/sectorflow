/* 仕様書 §9 フェーズ4 のゲート4（最重要）の判定。

     node test/gate4.js data/jquants/processed/panel_sector17.csv

   「危機時に総連結度が上がる」は Diebold-Yilmaz 系実証でもっとも頑健な
   現象なので、これが出れば実装の外部検証になる。使うのはブラウザと同じ
   web/flow-engine.js で、画面で押すのと同じ計算を node から回している。

   ── 判定の作り方に二つ落とし穴がある。両方踏んだので書き残す。

   (1) 窓は「終了日」で名前が付く（flow-engine.js の rollingRunner）。
       窓250日なら 2020-03-13 の暴落を含む窓は、終了日が 2020-03 から
       2021-03 までずっと続く。「2020年2〜4月の窓」だけを危機期として
       取り出すと、その窓は250日のうち暴落を15日しか含まない一方、
       暴落をまるごと抱えた 2020-05〜2021-03 の窓が比較対象の側に入る。
       山を平らに均してから「山が無い」と言うことになる。

   (2) 総連結度は年単位でゆっくり漂う（2018年 28%、2021年 36%、
       2026年 45%）。全期間をプールした標準偏差を分母にすると、その
       漂いを「ばらつき」として数えてしまい、危機の山が埋もれる。
       比較は危機直前の同じ長さの区間に対して取る。

   最後にプラセボ検定を置く。同じ統計量を標本内のあらゆる偽の危機日に
   ついて計算し、上位が2020年に集まるかを見る。集まらなければ、その z は
   検定の作り方が生む一般的な副産物であって、危機の証拠ではない。 */
'use strict';
const path = require('path');
const F = require(path.join(__dirname, '..', 'web', 'flow-engine.js'));
const fs = require('fs');

const csvPath = process.argv[2];
if (!csvPath) {
  console.error('使い方: node test/gate4.js <パネルCSV>');
  process.exit(2);
}

const CRISIS = '2020-03-13';   // 売買代金のピーク近辺。日経の底もこの週
const WIN = 250, STEP = 5, H = 10;

const t = F.parseCsv(fs.readFileSync(csvPath, 'utf8'));
console.log(`パネル: ${t.values.length} 日 × ${t.names.length} 業種  (${t.dates[0]} 〜 ${t.dates[t.dates.length - 1]})`);

let nan = 0, nonpos = 0, tot = 0;
for (const row of t.values) for (const v of row) {
  tot++; if (!isFinite(v)) nan++; else if (v <= 0) nonpos++;
}
console.log(`欠損 ${(nan / tot * 100).toFixed(2)}%  非正値 ${(nonpos / tot * 100).toFixed(2)}%`);

/* 仕様書 §9 フェーズ4-2 が指定する変数。residualize=True, beta_window=250 */
const flow = F.buildFlowSeries(t, { residualize: true, betaWindow: 250 });
console.log(`フロー変数: ${flow.values.length} 日  (${flow.dates[0]} 〜 ${flow.dates[flow.dates.length - 1]})`);

const avg = a => a.reduce((s, x) => s + x[1], 0) / a.length;
const sd = a => { const m = avg(a); return Math.sqrt(a.reduce((s, x) => s + (x[1] - m) ** 2, 0) / (a.length - 1)); };

let failures = 0;
function check(ok, label, detail) {
  console.log(`  ${ok ? '✅' : '❌'} ${label}${detail ? '  ' + detail : ''}`);
  if (!ok) failures++;
}

/* ラグ次数を変えても結論が変わらないことを見る。p を選び直せば通る、
   という類の結果なら、それは危機ではなく当てはめの都合を見ている */
console.log('\n=== 危機を含む窓 vs 直前の同じ長さの区間（窓250日） ===');
for (const p of [1, 2, 3]) {
  const r = F.rollingConnectedness(flow, { window: WIN, p, H, step: STEP, normalize: 'row' });
  const fin = r.tci.map((v, i) => [r.dates[i], v]).filter(x => isFinite(x[1]));
  const idx = new Map(flow.dates.map((d, i) => [d, i]));
  const startOf = d => flow.dates[Math.max(0, idx.get(d) - WIN + 1)];

  const hit = fin.filter(x => startOf(x[0]) <= CRISIS && CRISIS <= x[0]);
  const h0 = hit[0][0];
  const preStart = flow.dates[Math.max(0, idx.get(h0) - WIN)];
  const pre = fin.filter(x => x[0] >= preStart && x[0] < h0);

  const mh = avg(hit), mp = avg(pre), z = (mh - mp) / sd(pre);
  const pk = hit.reduce((a, b) => (b[1] > a[1] ? b : a));
  check(z > 2, `p=${p}`,
    `直前 ${mp.toFixed(2)}% → 危機 ${mh.toFixed(2)}%  (${(mh - mp >= 0 ? '+' : '')}${(mh - mp).toFixed(2)}pp, z=${z.toFixed(2)})  危機内ピーク ${pk[1].toFixed(2)}% (${pk[0]})`);
}

/* プラセボ検定。p=2 で代表させる */
console.log('\n=== プラセボ検定（偽の危機日と比べた順位・p=2） ===');
const r2 = F.rollingConnectedness(flow, { window: WIN, p: 2, H, step: STEP, normalize: 'row' });
const fin2 = r2.tci.map((v, i) => [r2.dates[i], v]).filter(x => isFinite(x[1]));
const idx2 = new Map(flow.dates.map((d, i) => [d, i]));
const startOf2 = d => flow.dates[Math.max(0, idx2.get(d) - WIN + 1)];

function stat(C) {
  const hit = fin2.filter(x => startOf2(x[0]) <= C && C <= x[0]);
  if (hit.length < 40) return null;
  const h0 = hit[0][0];
  const preStart = flow.dates[Math.max(0, idx2.get(h0) - WIN)];
  const pre = fin2.filter(x => x[0] >= preStart && x[0] < h0);
  if (pre.length < 40) return null;
  const s = sd(pre);
  if (!(s > 0)) return null;
  return (avg(hit) - avg(pre)) / s;
}

const cands = [];
for (const d of flow.dates) { const z = stat(d); if (z !== null) cands.push([d, z]); }
const byZ = [...cands].sort((a, b) => b[1] - a[1]);
const top10pct = byZ.slice(0, Math.round(cands.length * 0.10));
const in2020 = top10pct.filter(x => x[0].slice(0, 4) === '2020').length;
const share2020 = cands.filter(x => x[0].slice(0, 4) === '2020').length / cands.length;

console.log(`  偽の危機日 ${cands.length} 通り。2020年は標本の ${(share2020 * 100).toFixed(0)}%`);
console.log(`  z 上位10% (${top10pct.length}日) のうち 2020年: ${in2020}日 = ${(in2020 / top10pct.length * 100).toFixed(0)}%`);
console.log(`  最上位: ${byZ[0][0]} (z=${byZ[0][1].toFixed(2)})`);

/* 日付そのものの順位は窓の名付け方に左右される。窓250日の統計量は、
   暴落が窓の真ん中に来る日を指名したときに最大になるので、暴落当日を
   指名すると数か月ぶん損をする。見るべきは上位が2020年に集まること */
check(in2020 / top10pct.length > 0.9, '上位10%が2020年に集中している',
  `（無関係なら ${(share2020 * 100).toFixed(0)}% 程度のはず）`);

console.log('\n' + '='.repeat(60));
if (failures === 0) {
  console.log('ゲート4 通過。総連結度の上昇は2020年に限局している。');
  console.log('仕様書 §9 フェーズ5（矢印の推定）に進んでよい。');
} else {
  console.log(`ゲート4 未通過（${failures}件）。仕様書 §9 は原因が変数構築`);
  console.log('（残差化・ラグ次数・欠損処理）にあることが多いとしている。');
  console.log('通らないうちは矢印を読まない。');
}
process.exit(failures === 0 ? 0 : 1);
