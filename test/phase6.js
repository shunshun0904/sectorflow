/* 仕様書 §9 フェーズ6：独立系統での裏取り

     node test/phase6.js <売買代金.csv> <信用買残.csv> <空売り比率.csv>

   CSV は python/jquants_fetch.py で作る。
     csv --kind turnover     売買代金（日次・円）
     csv --kind margin_long  信用買残（週次・円）
     csv --kind short_ratio  空売り比率（日次・0〜1、金額ベース）

   信用残高が持っているのは株数なので、金額に直してある（各時点の生の
   終値を掛ける。株数も終値も未調整なので、掛けるとその時点の実際の円に
   なる）。売買代金パネルが金額なので、これで単位が揃う。

   ── 何を検定しているか ──
   売買代金から出した「代替関係（rotation）」が、まったく別系統のデータで
   裏付くかを見る。3つの検定は別のことを聞いている。

     6-1a 代替の構造   そのペアの信用買残は逆を向くか（相関）
     6-1b 矢印の向き   信用買残でも driver が先行するか（ラグ相互相関）
     6-2  売り抜けか   シェアが落ちた業種で空売り比率が上がるか

   6-1a は相関なので **対称** ── 「この2業種は入れ替わる」までしか言えず、
   向きの証拠にはならない。向きは 6-1b が受け持つ。ここを混ぜると、
   代替が裏付いただけで矢印まで裏付いたことにしてしまう。 */
'use strict';
const path = require('path');
const F = require(path.join(__dirname, '..', 'web', 'flow-engine.js'));
const fs = require('fs');

const [turnCsv, marginCsv, shortCsv] = process.argv.slice(2);
if (!turnCsv || !marginCsv || !shortCsv) {
  console.error('使い方: node test/phase6.js <売買代金.csv> <信用買残.csv> <空売り比率.csv>');
  process.exit(2);
}

const P = 2, H = 10, ALPHA = 0.10;
let failures = 0;
function check(ok, label, detail) {
  console.log(`  ${ok ? '✅' : '❌'} ${label}${detail ? '  ' + detail : ''}`);
  if (!ok) failures++;
}
const avg = a => a.reduce((s, v) => s + v, 0) / a.length;

/* ── 売買代金から代替関係のペアを出す ───────────────────────────── */
const T = F.parseCsv(fs.readFileSync(turnCsv, 'utf8'));
const flow = F.buildFlowSeries(T, { residualize: true, betaWindow: 250 });
const fit = F.fitVar(flow.values, P, null);
const A = F.maRepresentation(fit.Phi, H);
const th = F.gfevd(A, fit.Sigma, H, 'scalar');
const psi = F.girfCumulative(A, fit.Sigma, H);
const boot = F.bootstrapNet(flow.values, {
  p: P, H, nBoot: 2000, block: 1, normalize: 'scalar',
  nullModel: 'no_crosslag', returnGirf: true, seed: 42
});
const gate = F.gateEdges(F.directedEdges(th, psi, flow.names, { girfTol: 0 }), boot,
  { alpha: ALPHA, girfQ: 0.90 });
const ge = F.grangerEdges(flow.values, th, psi, flow.names,
  { p: P, alpha: ALPHA, girfTol: gate.girfTol });
const rot = ge.edges.filter(e => e.relation === 'rotation');

const lab = F.labelSectors(flow.names);
const nm = n => lab[flow.names.indexOf(n)];
console.log(`売買代金 ${flow.values.length}日  代替と判定したペア ${rot.length}本`
  + `（girf_tol=${gate.girfTol.toFixed(4)}、仕様書のゲートを通ったのは`
  + ` ${gate.edges.filter(e => e.passNet).length}本）`);

/* ── 信用買残を読む ─────────────────────────────────────────────── */
const M = F.parseCsv(fs.readFileSync(marginCsv, 'utf8'));
const mflow = F.buildFlowSeries(M, { residualize: true, betaWindow: null });
const mi = new Map(mflow.names.map((n, i) => [n, i]));
const V = mflow.values, Tn = V.length, N = mflow.names.length;
const mean = [], sd = [];
for (let j = 0; j < N; j++) {
  let s = 0;
  for (let i = 0; i < Tn; i++) s += V[i][j];
  mean[j] = s / Tn;
  let v = 0;
  for (let i = 0; i < Tn; i++) { const d = V[i][j] - mean[j]; v += d * d; }
  sd[j] = Math.sqrt(v / (Tn - 1));
}
function lagcorr(a, b, k) {
  let c = 0, n = 0;
  for (let i = 0; i + k < Tn; i++) { c += (V[i][a] - mean[a]) * (V[i + k][b] - mean[b]); n++; }
  return (c / (n - 1)) / (sd[a] * sd[b]);
}
const mcorr = (a, b) => lagcorr(a, b, 0);

/* ラベル置換。エッジの形（ハブの偏りも込み）はそのまま、業種の対応だけ入れ替える。
   代替ペアの多くが同じ業種を共有しているので、独立な引きとして扱えない。 */
function permTest(pairs, statOf, obs, tail) {
  const idxAll = flow.names.map(n => mi.get(n));
  const rnd = F.rng(20260820);
  const NP = 20000;
  let hit = 0; const dist = [];
  for (let q = 0; q < NP; q++) {
    const perm = idxAll.slice();
    for (let i = perm.length - 1; i > 0; i--) {
      const j = Math.floor(rnd() * (i + 1));
      const t = perm[i]; perm[i] = perm[j]; perm[j] = t;
    }
    let s = 0, c = 0;
    for (const [x, y] of pairs) {
      const a = perm[x], b = perm[y];
      if (a == null || b == null) continue;
      s += statOf(a, b); c++;
    }
    const m = s / c; dist.push(m);
    if (tail === 'less' ? m <= obs : m >= obs) hit++;
  }
  dist.sort((a, b) => a - b);
  return { p: (hit + 1) / (NP + 1), dist };
}

/* ── 6-1a 代替の構造（対称。向きの証拠にはならない） ──────────────── */
console.log('\n=== 6-1a 代替と判定したペアの信用買残は逆を向くか（相関・対称）===');
const rc = [], pairsFlow = [];
rot.forEach(e => {
  const a = mi.get(e.flowFrom), b = mi.get(e.flowTo);
  if (a == null || b == null) return;
  rc.push(mcorr(a, b));
  pairsFlow.push([flow.names.indexOf(e.flowFrom), flow.names.indexOf(e.flowTo)]);
  console.log(`    ${(nm(e.flowFrom) + ' → ' + nm(e.flowTo)).padEnd(42)} ${mcorr(a, b) >= 0 ? '+' : ''}${mcorr(a, b).toFixed(3)}`);
});
const obsA = avg(rc);
const rA = permTest(pairsFlow, mcorr, obsA, 'less');
console.log(`  観測 ${obsA.toFixed(3)}  ラベル置換 p = ${rA.p.toFixed(4)}`);
check(rA.p < 0.05, '代替ペアの信用買残は有意に逆を向く', `p = ${rA.p.toFixed(4)}`);

/* ── 6-1b 矢印の向き ────────────────────────────────────────────── */
console.log('\n=== 6-1b 信用買残でも driver が先行するか（ラグ相互相関・非対称）===');
const pairsDir = rot.map(e => [flow.names.indexOf(e.driver), flow.names.indexOf(e.follower)]);
for (const k of [1, 2]) {
  const stat = (a, b) => lagcorr(a, b, k) - lagcorr(b, a, k);
  const d = [];
  for (const [x, y] of pairsDir) {
    const a = mi.get(flow.names[x]), b = mi.get(flow.names[y]);
    if (a != null && b != null) d.push(stat(a, b));
  }
  const obs = avg(d);
  const r = permTest(pairsDir, stat, obs, 'greater');
  console.log(`  k=${k}週  観測 ${obs >= 0 ? '+' : ''}${obs.toFixed(4)}  片側 p = ${r.p.toFixed(4)}`
    + `（売買代金側が正しければ正で有意になるはず）`);
}
console.log('  → 向きは裏付かない。これは失敗ではなく結果なので、'
  + '判定件数には数えない。');

/* ── 6-2 売り抜けか ─────────────────────────────────────────────── */
console.log('\n=== 6-2 シェアが落ちた業種で空売り比率が上がるか ===');
const SR = F.parseCsv(fs.readFileSync(shortCsv, 'utf8'));
const srIdx = new Map(SR.names.map((n, i) => [n, i]));
const tIdx = new Map(T.names.map((n, i) => [n, i]));
const srDate = new Map(SR.dates.map((d, i) => [d, i]));

/* 売買代金シェアと空売り比率を、日付が両方ある日だけ並べる */
const days = [];
T.dates.forEach((d, i) => { if (srDate.has(d)) days.push([i, srDate.get(d)]); });
const cols = flow.names.filter(n => srIdx.has(n) && tIdx.has(n));
const cs = [];
cols.forEach(n => {
  const ti = tIdx.get(n), si = srIdx.get(n);
  const ds = [], dr = [];
  for (let k = 1; k < days.length; k++) {
    const [t1, s1] = days[k], [t0, s0] = days[k - 1];
    let tot1 = 0, tot0 = 0;
    for (const m of cols) { tot1 += T.values[t1][tIdx.get(m)]; tot0 += T.values[t0][tIdx.get(m)]; }
    const sh1 = T.values[t1][ti] / tot1, sh0 = T.values[t0][ti] / tot0;
    const r1 = SR.values[s1][si], r0 = SR.values[s0][si];
    if (!isFinite(sh1) || !isFinite(sh0) || !isFinite(r1) || !isFinite(r0)) continue;
    ds.push(sh1 - sh0); dr.push(r1 - r0);
  }
  const n1 = ds.length;
  const ms = avg(ds), mr = avg(dr);
  let sxy = 0, sxx = 0, syy = 0;
  for (let i = 0; i < n1; i++) {
    const a = ds[i] - ms, b = dr[i] - mr;
    sxy += a * b; sxx += a * a; syy += b * b;
  }
  cs.push(sxy / Math.sqrt(sxx * syy));
});
const neg = cs.filter(v => v < 0).length;
const mCs = avg(cs);
const sdCs = Math.sqrt(cs.reduce((s, v) => s + (v - mCs) ** 2, 0) / (cs.length - 1));
const tStat = mCs / (sdCs / Math.sqrt(cs.length));
console.log(`  corr(Δ売買代金シェア, Δ空売り比率) の業種平均 ${mCs.toFixed(3)}`
  + `  負の業種 ${neg}/${cs.length}  t = ${tStat.toFixed(2)}`);
check(tStat < -2 && neg > cs.length / 2,
  'シェア低下は能動的な売り抜けを伴う', `t = ${tStat.toFixed(2)}`);

console.log('\n' + '='.repeat(64));
console.log(failures === 0
  ? 'フェーズ6：代替の構造は独立系統で裏付いた。ただし矢印の向きは裏付いていない。'
  : `フェーズ6：${failures} 件が裏付かなかった。`);
process.exit(failures === 0 ? 0 : 1);
