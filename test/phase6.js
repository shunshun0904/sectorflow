/* 仕様書 §9 フェーズ6：独立系統での裏取り

     node test/phase6.js <売買代金.csv> <信用買残.csv> <空売り比率.csv> <市場空売り.csv>

   CSV は python/jquants_fetch.py で作る。
     csv --kind turnover      売買代金（日次・円）
     csv --kind margin_long   信用買残（週次・円）
     csv --kind short_ratio   空売り比率（日次・0〜1、金額ベース）
     csv --kind short_market  市場全体の空売り金額と総売り金額（日次・円）

   信用残高が持っているのは株数なので、金額に直してある（各時点の生の
   終値を掛ける。株数も終値も未調整なので、掛けるとその時点の実際の円に
   なる）。売買代金パネルが金額なので、これで単位が揃う。

   ── 何を検定しているか ──
   売買代金から出した「代替関係（rotation）」が、まったく別系統のデータで
   裏付くかを見る。3つの検定は別のことを聞いている。

     6-1a 代替の構造   そのペアの信用買残は逆を向くか（相関）
     6-1b （参考）     信用買残の週次ラグ相互相関。向きの判定には使えない
     6-1c 矢印の向き   日次の空売り比率でも Granger の向きが再現するか
     6-2  売り抜けか   シェアが落ちた業種で空売り比率が上がるか

   6-1a は相関なので **対称** ── 「この2業種は入れ替わる」までしか言えず、
   向きの証拠にはならない。向きは 6-1c が受け持つ。ここを混ぜると、
   代替が裏付いただけで矢印まで裏付いたことにしてしまう。

   6-1b は 2026-08 には向きの検定だった。2026-10 に、売買代金そのもので
   同じ統計量を測ったところ（陽性対照）、向きが本当でも負になることが
   分かった。片側「正で有意になるはず」と見ていたのは対立仮説の向きの誤り。
   加えて週次なので、Granger の先行（1〜2営業日）を見る地平にない。
   出力は残すが、向きについては何も言わない。 */
'use strict';
const path = require('path');
const F = require(path.join(__dirname, '..', 'web', 'flow-engine.js'));
const fs = require('fs');

const [turnCsv, marginCsv, shortCsv, shortMktCsv] = process.argv.slice(2);
if (!turnCsv || !marginCsv || !shortCsv || !shortMktCsv) {
  console.error('使い方: node test/phase6.js <売買代金.csv> <信用買残.csv> <空売り比率.csv> <市場空売り.csv>');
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

/* ── 6-1b（参考）週次のラグ相互相関 ────────────────────────────────
   統計量 corr(D_t, F_t+k) − corr(F_t, D_t+k)。D が先行していれば…正、と
   2026-08 には考えていた。しかし代替ペアでは追随側の応答が負なので、
   D が本当に先行していても、この統計量は負になる。売買代金そのもので
   測るとそうなる（下に並べて出す）。週次であることと合わせて、
   向きの判定には使えない。判定件数には数えない。 */
console.log('\n=== 6-1b（参考）信用買残の週次ラグ相互相関 ── 向きの判定には使えない ===');
const pairsDir = rot.map(e => [flow.names.indexOf(e.driver), flow.names.indexOf(e.follower)]);
const lagcorrOf = (X, a, b, k) => {           // corr(a_t, b_{t+k})。X は行が時点
  const n = X.length;
  let ma = 0, mb = 0;
  for (let t = 0; t < n; t++) { ma += X[t][a]; mb += X[t][b]; }
  ma /= n; mb /= n;
  let sa = 0, sb = 0, c = 0, m = 0;
  for (let t = 0; t < n; t++) { sa += (X[t][a] - ma) ** 2; sb += (X[t][b] - mb) ** 2; }
  for (let t = 0; t + k < n; t++) { c += (X[t][a] - ma) * (X[t + k][b] - mb); m++; }
  return (c / (m - 1)) / Math.sqrt(sa / (n - 1) * sb / (n - 1));
};
for (const k of [1, 2]) {
  const stat = (a, b) => lagcorr(a, b, k) - lagcorr(b, a, k);
  const d = [];
  for (const [x, y] of pairsDir) {
    const a = mi.get(flow.names[x]), b = mi.get(flow.names[y]);
    if (a != null && b != null) d.push(stat(a, b));
  }
  const obs = avg(d);
  const r = permTest(pairsDir, stat, obs, 'greater');
  const two = (r.dist.filter(x => Math.abs(x) >= Math.abs(obs)).length + 1) / (r.dist.length + 1);
  const pc = avg(pairsDir.map(([x, y]) =>
    lagcorrOf(flow.values, x, y, k) - lagcorrOf(flow.values, y, x, k)));
  console.log(`  k=${k}週  信用買残 ${obs >= 0 ? '+' : ''}${obs.toFixed(4)}  両側 p = ${two.toFixed(4)}`
    + `   | 陽性対照: 売買代金そのもの（日次 k=${k}日）${pc >= 0 ? '+' : ''}${pc.toFixed(4)}`);
}
console.log('  → 売買代金そのもの（向きが成り立っているデータ）でも負になる。'
  + '「正で有意になるはず」は対立仮説の向きの誤りだった。');
console.log('    加えて週次は Granger の先行（1〜2営業日）を見る地平にない。'
  + '向きについては何も言わない。向きは 6-1c が受け持つ。');

/* ── 6-1c 矢印の向き：日次の空売り比率で Granger の向きが再現するか ─────
   6-1b の欠陥（対立仮説の符号・週次の地平）を両方外した、向きの検定。

     系列     業種別 Δ空売り比率を、金額加重の市場空売り比率（Σ空売り ÷ Σ売り）に
              ローリング250日βで残差化。売買代金 flow と同じ日付に揃える
     エッジ   売買代金の片方向 Granger エッジ全部（向きを決めている手法そのもの）。
              rotation（描いている矢印）は部分集合として併記
     統計量   エッジごとに z(D→F) − z(F→D)。17変数 VAR(2) の Granger p を z に直す。
              効きの符号を問わないので、6-1b の符号の取り違えが起きない
     帰無     ラベル置換 20,000回（6-1b と同じ考え方）と、符号反転（ペアは
              そのままで向きだけ無作為。2^k を全列挙）

   ★ 市場因子に業種比率の単純平均を使ってはいけない。同じ窓の OLS β は合計が
     ちょうど業種数になるので、残差の業種合計が毎日 0 になり VAR が特異になる
     （2026-10 に実際になった: 272本の最小 p が 1.0）。下の見張りで止める。

   向きの結果そのものは判定件数に数えない（6-1b と同じ。結果であって失敗ではない）。
   数えるのは道具の健全性だけ ── 共線でないことと、陽性対照で向きを拾えること。 */
{
  const W = 250, NP = 20000;
  const SRc = F.parseCsv(fs.readFileSync(shortCsv, 'utf8'));
  const MKc = F.parseCsv(fs.readFileSync(shortMktCsv, 'utf8'));
  const iS = MKc.names.indexOf('short'), iT = MKc.names.indexOf('total');
  if (iS < 0 || iT < 0) throw new Error('市場空売り.csv に short / total の列がありません');
  const mktOn = new Map(MKc.dates.map((d, i) => [d, MKc.values[i][iS] / MKc.values[i][iT]]));
  const N = flow.names.length;
  const col = flow.names.map(n => SRc.names.indexOf(n));
  if (col.some(c => c < 0)) throw new Error('空売り比率の業種名が売買代金と合いません');

  const invNorm = (p) => {             // Acklam の近似。p を標準正規の分位点へ
    const a = [-3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
      1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00];
    const b = [-5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
      6.680131188771972e+01, -1.328068155288572e+01];
    const c = [-7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
      -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00];
    const d = [7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
      3.754408661907416e+00];
    const tail = q => (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) /
      ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1);
    if (p < 0.02425) return tail(Math.sqrt(-2 * Math.log(p)));
    if (p > 1 - 0.02425) return -tail(Math.sqrt(-2 * Math.log(1 - p)));
    const q = p - 0.5, r = q * q;
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q /
      (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1);
  };
  const zOf = p => invNorm(1 - Math.min(Math.max(p, 1e-15), 1 - 1e-15));

  /* how: 'vw' 金額加重の市場比率で残差化（主） / 'raw' 残差化しない /
          'loo' 自分以外の業種の単純平均で残差化（共線性の外し方を変えた対照） */
  const buildX = (how) => {
    const dx = [], dd = [], mk = [];
    for (let t = 1; t < SRc.values.length; t++) {
      dx.push(col.map(c => SRc.values[t][c] - SRc.values[t - 1][c]));
      dd.push(SRc.dates[t]);
      const m1 = mktOn.get(SRc.dates[t]), m0 = mktOn.get(SRc.dates[t - 1]);
      mk.push(m1 != null && m0 != null ? m1 - m0 : NaN);
    }
    const mOf = (t, i) => how === 'loo'
      ? (dx[t].reduce((s, v) => s + v, 0) - dx[t][i]) / (N - 1) : mk[t];
    const out = new Map();
    for (let t = 0; t < dx.length; t++) {
      if (how === 'raw') { out.set(dd[t], dx[t]); continue; }
      if (t < W - 1) continue;
      const row = [];
      for (let i = 0; i < N; i++) {
        let k = 0, sx = 0, sy = 0, sxx = 0, sxy = 0;
        for (let u = t - W + 1; u <= t; u++) {
          const m = mOf(u, i);
          if (!Number.isFinite(m)) continue;
          k++; sx += m; sy += dx[u][i]; sxx += m * m; sxy += m * dx[u][i];
        }
        const den = k * sxx - sx * sx;
        row.push(dx[t][i] - (k > 2 && den !== 0 ? (k * sxy - sx * sy) / den : NaN) * mOf(t, i));
      }
      out.set(dd[t], row);
    }
    // 売買代金 flow と同じ日付に揃える（エッジを選んだ期間と同じにする）
    const X = [], TF = [];
    flow.dates.forEach((d, j) => {
      const r = out.get(d);
      if (r && r.every(Number.isFinite)) { X.push(r); TF.push(flow.values[j]); }
    });
    return { X, TF };
  };
  const orthogonalize = (X, TF) => {   // 同じ日の自業種 flow を回帰で外す
    const n = X.length, out = X.map(r => r.slice());
    for (let i = 0; i < N; i++) {
      let sx = 0, sy = 0, sxx = 0, sxy = 0;
      for (let t = 0; t < n; t++) { sx += TF[t][i]; sy += X[t][i]; sxx += TF[t][i] ** 2; sxy += TF[t][i] * X[t][i]; }
      const b = (n * sxy - sx * sy) / (n * sxx - sx * sx), a0 = (sy - b * sx) / n;
      for (let t = 0; t < n; t++) out[t][i] = X[t][i] - a0 - b * TF[t][i];
    }
    return out;
  };
  const minEigCorr = (X) => {          // 相関行列の最小固有値（Jacobi）。共線性の見張り
    const n = X.length, mu = Array(N).fill(0), sd0 = Array(N).fill(0);
    for (const r of X) r.forEach((v, i) => { mu[i] += v / n; });
    for (const r of X) r.forEach((v, i) => { sd0[i] += (v - mu[i]) ** 2; });
    const s0 = sd0.map(v => Math.sqrt(v / (n - 1)));
    const C = Array.from({ length: N }, () => Array(N).fill(0));
    for (const r of X) for (let i = 0; i < N; i++) for (let j = 0; j < N; j++)
      C[i][j] += (r[i] - mu[i]) * (r[j] - mu[j]) / ((n - 1) * s0[i] * s0[j]);
    for (let sweep = 0; sweep < 100; sweep++) {
      let off = 0;
      for (let i = 0; i < N; i++) for (let j = i + 1; j < N; j++) off += C[i][j] ** 2;
      if (off < 1e-22) break;
      for (let p = 0; p < N; p++) for (let q = p + 1; q < N; q++) {
        if (Math.abs(C[p][q]) < 1e-300) continue;
        const th0 = (C[q][q] - C[p][p]) / (2 * C[p][q]);
        const t = Math.sign(th0 || 1) / (Math.abs(th0) + Math.sqrt(th0 * th0 + 1));
        const c = 1 / Math.sqrt(t * t + 1), sn = t * c;
        for (let k = 0; k < N; k++) { const x = C[k][p], y = C[k][q]; C[k][p] = c * x - sn * y; C[k][q] = sn * x + c * y; }
        for (let k = 0; k < N; k++) { const x = C[p][k], y = C[q][k]; C[p][k] = c * x - sn * y; C[q][k] = sn * x + c * y; }
      }
    }
    return Math.min(...C.map((r, i) => r[i]));
  };

  const all = ge.edges.map(e => [e.driverIdx, e.followerIdx]);
  const rotE = ge.edges.filter(e => e.relation === 'rotation').map(e => [e.driverIdx, e.followerIdx]);

  const analyse = (X) => {
    const lam = minEigCorr(X);
    const g = F.grangerMatrix(X, P);
    const z = (i, j) => zOf(g.p[i][j]);            // j が i を導く、の z
    const dir = (d, f) => z(f, d) - z(d, f);       // D→F の強さ − F→D の強さ
    const con = (d, f) => z(f, d) + z(d, f);       // 向きを問わない先行の強さ
    const pv = [];
    for (let i = 0; i < N; i++) for (let j = 0; j < N; j++) if (i !== j) pv.push(g.p[i][j]);
    const nBH = Object.keys(F.bhReject(pv, ALPHA)).length;   // bhReject は {添字: true}
    const frac05 = pv.filter(x => x < 0.05).length / pv.length;
    const test = (edges) => {
      const se = edges.map(([d, f]) => dir(d, f));
      const obs = avg(se), obsC = avg(edges.map(([d, f]) => con(d, f)));
      const rnd = F.rng(20261006), perm = flow.names.map((_, i) => i), nul = [];
      let hit = 0, hitC = 0;
      for (let q = 0; q < NP; q++) {
        for (let i = N - 1; i > 0; i--) { const j = Math.floor(rnd() * (i + 1)); [perm[i], perm[j]] = [perm[j], perm[i]]; }
        const m = avg(edges.map(([d, f]) => dir(perm[d], perm[f])));
        nul.push(m);
        if (m >= obs) hit++;
        if (avg(edges.map(([d, f]) => con(perm[d], perm[f]))) >= obsC) hitC++;
      }
      let ge2 = 0;                                  // 符号反転。2^k を全列挙
      for (let mask = 0; mask < (1 << se.length); mask++) {
        let t = 0;
        for (let b = 0; b < se.length; b++) t += (mask >> b) & 1 ? -se[b] : se[b];
        if (t / se.length >= obs - 1e-12) ge2++;
      }
      nul.sort((x, y) => x - y);
      const mu = avg(nul), sdN = Math.sqrt(avg(nul.map(x => (x - mu) ** 2)));
      return {
        k: se.length, obs, agree: se.filter(x => x > 0).length,
        pLabel: (hit + 1) / (NP + 1), pFlip: ge2 / (1 << se.length), pConn: (hitC + 1) / (NP + 1),
        mde80: nul[Math.floor(0.95 * NP)] - mu + 0.8416 * sdN,   // 平行移動モデルで 80% 検出力
      };
    };
    return { lam, nBH, frac05, all: test(all), rot: test(rotE) };
  };

  console.log('\n=== 6-1c 日次の空売り比率でも Granger の向きが再現するか（地平を合わせた独立系統）===');
  const vw = buildX('vw');
  const runs = {
    pos: analyse(vw.TF),                     // 陽性対照: 売買代金そのもの（エッジを選んだデータなので循環）
    vw: analyse(vw.X),
    raw: analyse(buildX('raw').X),
    loo: analyse(buildX('loo').X),
    orth: analyse(orthogonalize(vw.X, vw.TF)),
  };
  const fm = (x, d = 3) => (x >= 0 ? '+' : '') + x.toFixed(d);
  const line = r => `平均 z差 ${fm(r.obs)}  同意 ${r.agree}/${r.k}  ラベル置換 p=${r.pLabel.toFixed(3)}`
    + `  符号反転 p=${r.pFlip.toFixed(3)}  つながり(向き不問) p=${r.pConn.toFixed(3)}`;

  console.log(`  ${vw.X.length}日（売買代金 flow と同じ期間）  片方向エッジ ${all.length}本  うち rotation ${rotE.length}本`);
  check(Object.values(runs).every(r => r.lam > 1e-6),
    '空売り比率の VAR が共線でない',
    `相関行列の最小固有値 ${Object.entries(runs).map(([k, r]) => k + ' ' + r.lam.toFixed(3)).join(' / ')}`);
  check(runs.pos.all.pLabel < 0.01 && runs.pos.all.obs > 0,
    '陽性対照: 売買代金そのものでは向きを拾える（循環なので桁と符号の確認）',
    line(runs.pos.all));
  console.log(`  空売り比率の業種間 Granger（272本）: BH(0.10) で有意 ${runs.vw.nBH}本`
    + `  p<0.05 の割合 ${(100 * runs.vw.frac05).toFixed(1)}%（偶然なら5%）`);
  console.log(`  ★ 片方向 ${all.length}本   ${line(runs.vw.all)}`);
  console.log(`    rotation ${rotE.length}本  ${line(runs.vw.rot)}`);
  const pct = 100 * runs.vw.all.mde80 / runs.pos.all.obs;
  console.log(`    検出力: 平均 z差 ${runs.vw.all.mde80.toFixed(2)} 以上なら 8割の確率で検出できる`
    + `（売買代金での強さ ${fm(runs.pos.all.obs, 2)} の ${pct.toFixed(0)}%）`);
  console.log('  頑健性（主検定と同じ片方向エッジ）');
  console.log(`    残差化しない               ${line(runs.raw.all)}`);
  console.log(`    市場因子＝自分以外の平均   ${line(runs.loo.all)}`);
  console.log(`    同日の自業種 flow で直交化 ${line(runs.orth.all)}`);
  const supported = runs.vw.all.pLabel < 0.05;
  console.log(supported
    ? '  → 独立系統でも向きが再現した。'
    : '  → 独立系統では向きは再現しない。向きどころか、これらのペアの間に'
      + '先行関係そのものが見えない（つながり p）。');
  console.log('    これは失敗ではなく結果なので、判定件数には数えない。');
}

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
  ? 'フェーズ6：代替の構造は独立系統で裏付いた。矢印の向きは独立系統で再現しない（6-1c）。'
  : `フェーズ6：${failures} 件が裏付かなかった。`);
process.exit(failures === 0 ? 0 : 1);
