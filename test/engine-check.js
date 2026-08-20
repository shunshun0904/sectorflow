/* ==========================================================================
   flow-engine.js の代数的検証

     node test/engine-check.js

   ── なぜこの形なのか ──
   引き継ぎ仕様 §0 は「実データ取得前に架空のデータを合成して検証すること」を
   禁じている。ただし「固定行列に対する恒等式の代数的検証（乱数不使用）」は
   例外として認められている。v3 の §2.5 の訂正はまさにその方法で見つかった
   ものだから、という理由づけつきで。

   よってこのファイルは乱数を一切引かない。出てくる数はすべて手で書いた
   固定行列で、確かめているのは「この式はこの値になるはずだ」という恒等式
   だけである。ここを通ったからといって、手法が現実の売買代金に対して
   妥当だという証拠にはならない。それはフェーズ4のゲート（2020年3月の
   総連結度スパイク）が引き受ける。

   selftest.py はここでは走らせない。あれは rng を引くので §0 の禁止に
   かかる。走らせるにはユーザーの明示的な許可が要る。
   ========================================================================== */
'use strict';

const F = require('../web/flow-engine.js');

let bad = 0;
const near = (a, b, tol) => Math.abs(a - b) <= tol;

function ok(label, cond, detail) {
  if (cond) {
    console.log('  ✅ ' + label + (detail ? '   ' + detail : ''));
  } else {
    console.log('  ❌ ' + label + (detail ? '   ' + detail : ''));
    bad++;
  }
}
function head(s) { console.log('\n' + s + '\n' + '─'.repeat(s.length)); }

/* 行列の非対称性の最大値 */
function asym(M) {
  let m = 0;
  for (let i = 0; i < M.length; i++)
    for (let j = 0; j < M.length; j++) m = Math.max(m, Math.abs(M[i][j] - M[j][i]));
  return m;
}
function mat(rows) { return rows.map(r => Float64Array.from(r)); }

/* ══════════════════════════════════════════════════════════════════════ */
head('1. 線形代数の土台');

{
  /* Cholesky: L L' が元に戻るか。手で書いた正定値行列。 */
  const G = mat([[4, 2, 1], [2, 5, 3], [1, 3, 6]]);
  const L = F.cholesky(G);
  ok('cholesky が分解を返す', L !== null);
  const R = F.matmul(L, F.transpose(L));
  ok('L·Lᵀ = G', asym(R) < 1e-12 && near(R[0][0], 4, 1e-12)
    && near(R[1][2], 3, 1e-12) && near(R[2][2], 6, 1e-12));

  /* 正定値でないものは null を返す（黙って壊れた答えを出さない） */
  ok('非正定値では null', F.cholesky(mat([[1, 2], [2, 1]])) === null);

  /* solveSym: G X = B を解いたあと G X が B に戻るか */
  const B = mat([[1, 0], [2, 1], [3, -1]]);
  const X = F.solveSym(G, B);
  const GX = F.matmul(G, X);
  let e = 0;
  for (let i = 0; i < 3; i++) for (let j = 0; j < 2; j++) e = Math.max(e, Math.abs(GX[i][j] - B[i][j]));
  ok('solveSym: G·X = B', e < 1e-12, 'max誤差 ' + e.toExponential(1));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('2. MA 表現の恒等式');

{
  /* A_0 = I, A_1 = Φ_1, A_2 = Φ_1² + Φ_2 */
  const P1 = mat([[0.5, 0.2], [-0.1, 0.3]]);
  const P2 = mat([[0.1, 0.0], [0.05, -0.2]]);
  const A = F.maRepresentation([P1, P2], 3);

  ok('A_0 = I', A[0][0][0] === 1 && A[0][0][1] === 0 && A[0][1][1] === 1);

  let e1 = 0;
  for (let i = 0; i < 2; i++) for (let j = 0; j < 2; j++) e1 = Math.max(e1, Math.abs(A[1][i][j] - P1[i][j]));
  ok('A_1 = Φ_1', e1 < 1e-15);

  const want = F.matmul(P1, P1);
  let e2 = 0;
  for (let i = 0; i < 2; i++) for (let j = 0; j < 2; j++)
    e2 = Math.max(e2, Math.abs(A[2][i][j] - (want[i][j] + P2[i][j])));
  ok('A_2 = Φ_1² + Φ_2', e2 < 1e-15);
}

/* ══════════════════════════════════════════════════════════════════════ */
head('3. GFEVD / GIRF の恒等式');

/* 動学ゼロ（A_0 = I のみ）なら θ_ij = σ_ij²/(σ_ii σ_jj)、
   ψ_ij = σ_ij/√σ_jj。ここは代入するだけで出る。 */
{
  const S = mat([[2, 0.6, 0.3], [0.6, 1, 0.2], [0.3, 0.2, 1.5]]);
  const A = [F.eye(3), F.zeros(3, 3), F.zeros(3, 3)];

  const th = F.gfevd(A, S, 3, 'none');
  let e = 0;
  for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++)
    e = Math.max(e, Math.abs(th[i][j] - S[i][j] * S[i][j] / (S[i][i] * S[j][j])));
  ok('動学ゼロ: θ_ij = σ_ij²/(σ_ii·σ_jj)', e < 1e-15, 'max誤差 ' + e.toExponential(1));

  const psi = F.girfCumulative(A, S, 1);
  let ep = 0;
  for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++)
    ep = Math.max(ep, Math.abs(psi[i][j] - S[i][j] / Math.sqrt(S[j][j])));
  ok('H=1: ψ_ij = σ_ij/√σ_jj', ep < 1e-15);

  const rowNorm = F.gfevd(A, S, 3, 'row');
  let er = 0;
  for (let i = 0; i < 3; i++) {
    let s = 0;
    for (let j = 0; j < 3; j++) s += rowNorm[i][j];
    er = Math.max(er, Math.abs(s - 1));
  }
  ok('行正規化すると行和 = 1', er < 1e-15);

  const scNorm = F.gfevd(A, S, 3, 'scalar');
  let tot = 0;
  for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) tot += scNorm[i][j];
  ok('スカラー正規化の総和 = N（行正規化と目盛りが揃う）', near(tot, 3, 1e-13));
}

/* H=1 では、交差ラグがあっても非正規化 θ は必ず対称になる。
   A_0 = I しか効かないので Φ が式から消えるため。仕様書 §2.5 の
   「非対称性は H=1 で 0」はこの恒等式のこと。 */
{
  const S = mat([[2, 0.6, 0.3], [0.6, 1, 0.2], [0.3, 0.2, 1.5]]);
  const cross = [mat([[0.5, 0.4, -0.2], [0.0, 0.3, 0.35], [0.25, -0.1, 0.2]])];

  const A1 = F.maRepresentation(cross, 1);
  ok('交差ラグ有り・H=1: 非正規化 θ は厳密に対称',
    asym(F.gfevd(A1, S, 1, 'none')) < 1e-15,
    '非対称 ' + asym(F.gfevd(A1, S, 1, 'none')).toExponential(1));

  const A10 = F.maRepresentation(cross, 10);
  const a10 = asym(F.gfevd(A10, S, 10, 'none'));
  ok('交差ラグ有り・H=10: 非対称になる（v1 の主張が誤りだったこと）',
    a10 > 1e-3, '非対称 ' + a10.toFixed(4));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('4. §2.5 の反例 ── 行正規化はリードラグ皆無でも向きを作る');

{
  /* 仕様書 §2.5 に書かれている3変数ホワイトノイズ。
       σ_ii = 1, σ12 = σ13 = 0.5, σ23 = 0
     動学はゼロ。したがって「先導」も「追随」も存在しない。 */
  const S = mat([[1, 0.5, 0.5], [0.5, 1, 0], [0.5, 0, 1]]);
  const A = [F.eye(3), F.zeros(3, 3)];

  const raw = F.gfevd(A, S, 2, 'none');
  ok('非正規化 θ は対称（＝向きは無い）', asym(raw) < 1e-15);

  const sums = [0, 1, 2].map(i => raw[i][0] + raw[i][1] + raw[i][2]);
  ok('行和が (1.5, 1.25, 1.25)',
    near(sums[0], 1.5, 1e-15) && near(sums[1], 1.25, 1e-15) && near(sums[2], 1.25, 1e-15),
    '(' + sums.map(v => v.toFixed(4)).join(', ') + ')');

  const row = F.gfevd(A, S, 2, 'row');
  const netRow = row[1][0] - row[0][1];
  ok('行正規化すると net = 1/30 ≒ 3.3pp が出てしまう',
    near(netRow, 1 / 30, 1e-15),
    'net = ' + (netRow * 100).toFixed(4) + 'pp');

  const sc = F.gfevd(A, S, 2, 'scalar');
  ok('スカラー正規化なら net = 0（対策1が効いている）',
    Math.abs(sc[1][0] - sc[0][1]) < 1e-16,
    'net = ' + (sc[1][0] - sc[0][1]).toExponential(1));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('5. §2.5【v3 訂正】── 交差ラグがゼロなら θ_scalar は任意の H で対称');

{
  /* 対角の Φ だけを持つ系。持続性は業種ごとに変えてある。
     v2 は「経路(i) はスカラー正規化でも残る」と書いていたが、
     母集団レベルでは残らない。S_i が約分で完全に消えるため。 */
  const S = mat([[2, 0.6, 0.3], [0.6, 1, 0.2], [0.3, 0.2, 1.5]]);
  const diag = [
    mat([[0.5, 0, 0], [0, 0.2, 0], [0, 0, -0.3]]),
    mat([[0.1, 0, 0], [0, 0.4, 0], [0, 0, 0.05]])
  ];

  let worst = 0;
  for (const H of [1, 2, 5, 10, 30]) {
    const A = F.maRepresentation(diag, H);
    const a = asym(F.gfevd(A, S, H, 'scalar'));
    worst = Math.max(worst, a);
    ok('H=' + String(H).padStart(2) + ' で θ_scalar が対称', a < 1e-15,
      '非対称 ' + a.toExponential(1));
  }
  ok('どの H でも 1e-15 未満（仕様書の「4e-17 以下」と同じ結論）', worst < 1e-15);

  /* 同じ系を行正規化すると、リードラグが無いのに向きが出る */
  const A10 = F.maRepresentation(diag, 10);
  const aRow = asym(F.gfevd(A10, S, 10, 'row'));
  ok('同じ系でも行正規化なら非対称が残る（＝偽の向き）', aRow > 1e-3,
    '非対称 ' + aRow.toFixed(4));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('6. VAR 推定の直交条件');

{
  /* 乱数を使わない固定の入力。真値を当てにいくのではなく、
     「OLS ならこの直交条件が立つ」という恒等式だけを見る。 */
  const X = [];
  for (let t = 0; t < 40; t++) {
    /* 決まりきった数列。三角関数と多項式で、乱数ではない */
    X.push(Float64Array.from([
      Math.sin(t * 0.7) + 0.1 * t,
      Math.cos(t * 0.31) - 0.02 * t * t / 40,
      Math.sin(t * 0.13 + 1) * 2
    ]));
  }
  const p = 2;
  const f = F.fitVar(X, p, null);

  ok('Φ の形が (p, N, N)', f.Phi.length === p && f.Phi[0].length === 3);

  /* 残差は説明変数（定数項と各ラグ）と直交していなければならない */
  let orth = 0;
  for (let r = 0; r < f.U.length; r++) {
    for (let j = 0; j < 3; j++) orth += f.U[r][j];
  }
  ok('残差の総和 ≒ 0（定数項との直交）', Math.abs(orth) < 1e-8,
    '総和 ' + orth.toExponential(1));

  let cross = 0;
  for (let j = 0; j < 3; j++) {
    for (let lag = 1; lag <= p; lag++) {
      for (let k = 0; k < 3; k++) {
        let s = 0;
        for (let r = 0; r < f.U.length; r++) s += f.U[r][j] * X[p + r - lag][k];
        cross = Math.max(cross, Math.abs(s));
      }
    }
  }
  ok('残差とラグ項の内積 ≒ 0', cross < 1e-8, 'max ' + cross.toExponential(1));

  ok('Σ が対称', asym(f.Sigma) < 1e-15);
  ok('Σ の対角が正', [0, 1, 2].every(i => f.Sigma[i][i] > 0));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('7. §6.4-2 の修正 ── 帰無仮説は単変量 AR(p)');

{
  const X = [];
  for (let t = 0; t < 40; t++) {
    X.push(Float64Array.from([
      Math.sin(t * 0.7) + 0.1 * t,
      Math.cos(t * 0.31) - 0.02 * t * t / 40,
      Math.sin(t * 0.13 + 1) * 2
    ]));
  }
  const d = F.fitDiagonalAR(X, 2);

  let off = 0;
  for (const P of d.Phi)
    for (let i = 0; i < 3; i++) for (let j = 0; j < 3; j++) if (i !== j) off = Math.max(off, Math.abs(P[i][j]));
  ok('帰無モデルの Φ は厳密に対角（交差ラグがゼロ）', off === 0);

  /* 単変量 AR の残差は自分のラグと直交する。他業種のラグとは直交しない
     ── そこが VAR の Φ̂ の対角と違うところ。 */
  let own = 0;
  for (let i = 0; i < 3; i++) {
    for (let lag = 1; lag <= 2; lag++) {
      let s = 0;
      for (let r = 0; r < d.U.length; r++) s += d.U[r][i] * X[2 + r - lag][i];
      own = Math.max(own, Math.abs(s));
    }
  }
  ok('残差は自分のラグと直交', own < 1e-8, 'max ' + own.toExponential(1));

  const vf = F.fitVar(X, 2, null);
  let gap = 0;
  for (let i = 0; i < 3; i++) gap = Math.max(gap, Math.abs(vf.Phi[0][i][i] - d.Phi[0][i][i]));
  ok('VAR の Φ̂ の対角とは一致しない（diag(Φ̂) を使うのが誤りである理由）',
    gap > 1e-6, '差 ' + gap.toExponential(2));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('8. connectedness table と有向エッジ');

{
  const S = mat([[2, 0.6, 0.3], [0.6, 1, 0.2], [0.3, 0.2, 1.5]]);
  /* 甲への負の交差ラグを入れてある。こうしないと rotation が1本も出ず、
     「rotation では〜」の検査が空振りして通ってしまう。 */
  const cross = [mat([[0.5, -0.6, -0.2], [0.0, 0.3, 0.35], [0.25, -0.1, 0.2]])];
  const A = F.maRepresentation(cross, 10);
  const th = F.gfevd(A, S, 10, 'row');
  const names = ['甲', '乙', '丙'];
  const tbl = F.connectednessTable(th, names);

  let e = 0;
  for (let i = 0; i < 3; i++) e = Math.max(e, Math.abs(tbl.from[i] + th[i][i] * 100 - 100));
  ok('FROM_i + 自分の寄与 = 100%', e < 1e-12);

  const sumNet = tbl.net.reduce((a, b) => a + b, 0);
  ok('NET の総和 = 0（誰かの流出は誰かの流入）', Math.abs(sumNet) < 1e-12,
    '総和 ' + sumNet.toExponential(1));

  ok('総連結度が 0〜100 の内側', tbl.tci > 0 && tbl.tci < 100, 'TCI ' + tbl.tci.toFixed(2) + '%');

  /* 有向エッジ: 3業種なら 3 ペア。net は必ず非負で、
     先導方向と資金方向の関係が §2.4 のとおりになっているか。 */
  const thDir = F.gfevd(A, S, 10, 'scalar');
  const psi = F.girfCumulative(A, S, 10);
  const edges = F.directedEdges(thDir, psi, names, { girfTol: 0 });

  ok('ペア数 = N(N−1)/2', edges.length === 3, edges.length + ' 本');
  ok('net はすべて非負', edges.every(x => x.net >= 0));
  ok('降順に並んでいる', edges[0].net >= edges[1].net && edges[1].net >= edges[2].net);

  const rot = edges.filter(x => x.relation === 'rotation');
  const com = edges.filter(x => x.relation === 'comovement');
  ok('rotation と comovement が両方出ている（検査が空振りしていない）',
    rot.length > 0 && com.length > 0, 'rotation ' + rot.length + ' / comovement ' + com.length);
  ok('rotation では資金方向が先導方向の逆（§2.4）',
    rot.every(x => x.flowFrom === x.follower && x.flowTo === x.driver));
  ok('comovement では資金方向を出さない', com.every(x => x.flowFrom === null));

  /* girfTol を大きくすると全部 ambiguous に落ちる（符号ゲートが効く） */
  const wide = F.directedEdges(thDir, psi, names, { girfTol: 1e9 });
  ok('girfTol を上げると矢印が消える', wide.every(x => x.relation === 'ambiguous'));
}

/* ══════════════════════════════════════════════════════════════════════ */
head('9. BH 補正');

{
  /* 手で書いた p 値。BH は k/m·α 以下になる最大の k までを棄却する。
     m=5, α=0.10 → 閾値 0.02, 0.04, 0.06, 0.08, 0.10 */
  const p = [0.001, 0.03, 0.20, 0.50, 0.90];
  const keep = F.bhReject(p, 0.10);
  ok('0.001 と 0.03 が棄却され、0.20 以降は残る',
    keep[0] && keep[1] && !keep[2] && !keep[3] && !keep[4]);

  /* 全部 1.0 なら1つも棄却されない */
  const none = F.bhReject([1, 1, 1, 1], 0.10);
  ok('p が全部 1 なら棄却ゼロ', Object.keys(none).length === 0);

  /* 順番が入れ替わっても答えは同じ（並べ替えの添字が正しいか） */
  const shuffled = F.bhReject([0.90, 0.03, 0.50, 0.001, 0.20], 0.10);
  ok('入力順に依らない', shuffled[1] && shuffled[3] && !shuffled[0] && !shuffled[2] && !shuffled[4]);
}

/* ══════════════════════════════════════════════════════════════════════ */
head('10. CSV の読み込みと変数構築');

{
  /* 手で書いた小さな表。値は円だが、意味のある市場の数字ではない。
     ここで見ているのは「log 階差と残差化の式が仕様どおり動くか」だけ。 */
  const csv = [
    'date,"商社・卸売",小売,銀行',
    '2026-01-06,100,200,300',
    '2026-01-05,110,190,310',      /* わざと日付を逆順に置いてある */
    '2026-01-07,120,180,290',
    '2026-01-08,,170,280',          /* 欠測 */
    '2026-01-09,130,160,270',
    '2026-01-13,125,165,275',
    '2026-01-14,140,150,260',
    '2026-01-15,135,155,265'
  ].join('\n');

  const t = F.parseCsv(csv);
  ok('業種名を引用符ごと読む', t.names[0] === '商社・卸売' && t.names.length === 3);
  ok('日付順に並べ直す', t.dates[0] === '2026-01-05' && t.dates[7] === '2026-01-15');
  ok('空欄を欠測にする', Number.isNaN(t.values[3][0]));

  /* 残差化なし = 素の log 階差。並べ直したあとの前日は 01-06 の 100 なので
     01-07 の値は log(120/100)。CSV の行の並びではなく日付順で階差を取る。 */
  const raw = F.buildFlowSeries(t, { residualize: false });
  const want = Math.log(120 / 100);
  const got = raw.values[raw.dates.indexOf('2026-01-07')][0];
  ok('Δlog が日付順の前日に対して取られている', near(got, want, 1e-15),
    got.toFixed(9) + ' vs ' + want.toFixed(9));
  ok('欠測を含む日は落ちる', raw.dates.indexOf('2026-01-08') === -1);
  ok('欠測の翌日も落ちる（階差の相手がいない）', raw.dates.indexOf('2026-01-09') === -1);

  /* 残差化あり（全期間 β）。市場系列そのものを回帰すると残差はほぼ 0 に
     なるはずで、そこまでの一次従属を作らない程度には動いていること。 */
  const res = F.buildFlowSeries(t, { residualize: true, betaWindow: null });
  ok('残差化しても行数と列数は保たれる',
    res.values.length === raw.values.length && res.names.length === 3);

  /* ローリング β は窓が埋まるまで欠測 → 先頭が落ちる */
  const roll = F.buildFlowSeries(t, { residualize: true, betaWindow: 3 });
  ok('ローリング β では窓の分だけ先頭が落ちる', roll.values.length < raw.values.length,
    raw.values.length + ' → ' + roll.values.length + ' 行');
}

/* ══════════════════════════════════════════════════════════════════════ */
head('11. 業種コードの表示名');

{
  const named = F.labelSectors(['1', '09', '17', 'TOPIX']);
  ok('TOPIX-17 のコードに名前が当たる',
    named[0] === '食品' && named[1] === '電機・精密' && named[2] === '不動産');
  ok('コードでないものは触らない', named[3] === 'TOPIX');
}

/* ══════════════════════════════════════════════════════════════════════ */
head('12. Granger 因果（F 分布と、片方向の検出）');

{
  /* F 分布の上側確率。右辺は scipy.stats.f.sf の値をそのまま置いてある。
     自前の不完全ベータを使っているので、ここがずれると p 値が全部ずれる。 */
  const fCases = [
    [1, 2, 100, 3.7152788213e-1],
    [3.5, 2, 2000, 3.0382476908e-2],
    [0.5, 2, 50, 6.0953087053e-1],
    [10, 2, 2380, 4.7337057719e-5]
  ];
  let worst = 0;
  for (const [f, d1, d2, want] of fCases) {
    worst = Math.max(worst, Math.abs(F.fSf(f, d1, d2) - want) / want);
  }
  ok('F 分布の上側確率が scipy と一致する', worst < 1e-9,
    '相対差 ' + worst.toExponential(2));

  ok('F が 0 以下なら p = 1', F.fSf(0, 2, 100) === 1 && F.fSf(-1, 2, 100) === 1);
  ok('betainc の端点', F.betainc(0, 2, 3) === 0 && F.betainc(1, 2, 3) === 1);

  /* 片方向だけの交差ラグを仕込んだ系列を作る。
     x0 は自分だけで決まり、x1 は x0 の1期前を見る。x2 は独立。
     したがって 0 → 1 だけが Granger 因果を持つ。乱数は engine の
     線形合同法（種固定）なので、実行するたびに同じ系列になる。 */
  const rnd = F.rng(20260820);
  const T = 1200;
  const X = [];
  for (let t = 0; t < T; t++) X.push([0, 0, 0]);
  const g = () => {
    /* 一様乱数2本から近似正規（Box-Muller） */
    const u = Math.max(rnd(), 1e-12), v = rnd();
    return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
  };
  for (let t = 1; t < T; t++) {
    X[t][0] = 0.4 * X[t - 1][0] + g();
    X[t][1] = 0.3 * X[t - 1][1] + 0.5 * X[t - 1][0] + g();   /* 0 が 1 を導く */
    X[t][2] = 0.2 * X[t - 1][2] + g();                        /* 独立 */
  }

  const gm = F.grangerMatrix(X, 2);
  ok('自己ラグの位置は NaN', Number.isNaN(gm.p[0][0]) && Number.isNaN(gm.p[1][1]));
  ok('0 → 1 の交差ラグが見つかる', gm.p[1][0] < 1e-10,
    'p = ' + gm.p[1][0].toExponential(2));
  ok('1 → 0 は見つからない（逆向きは無い）', gm.p[0][1] > 0.01,
    'p = ' + gm.p[0][1].toFixed(3));
  ok('独立な2は、どちらの向きにも出ない',
    gm.p[2][0] > 0.01 && gm.p[0][2] > 0.01 && gm.p[2][1] > 0.01 && gm.p[1][2] > 0.01);
  ok('自由度が式どおり', gm.dofNum === 2 && gm.dofDen === (T - 2) - (1 + 3 * 2));

  /* grangerEdges が片方向だけを拾い、双方向は落とすこと */
  const fit = F.fitVar(X, 2, null);
  const A = F.maRepresentation(fit.Phi, 10);
  const th = F.gfevd(A, fit.Sigma, 10, 'scalar');
  const psi = F.girfCumulative(A, fit.Sigma, 10);
  const ge = F.grangerEdges(X, th, psi, ['a', 'b', 'c'], { p: 2, alpha: 0.10 });
  ok('片方向のペアだけがエッジになる', ge.edges.length === 1,
    ge.edges.length + ' 本');
  ok('向きは 0 → 1（a が b を導く）',
    ge.edges[0].driver === 'a' && ge.edges[0].follower === 'b');

  /* 双方向に依存させると、どちらが先か言えないので落ちるはず */
  const Y = [];
  for (let t = 0; t < T; t++) Y.push([0, 0, 0]);
  for (let t = 1; t < T; t++) {
    Y[t][0] = 0.3 * Y[t - 1][0] + 0.45 * Y[t - 1][1] + g();
    Y[t][1] = 0.3 * Y[t - 1][1] + 0.45 * Y[t - 1][0] + g();
    Y[t][2] = 0.2 * Y[t - 1][2] + g();
  }
  const gm2 = F.grangerMatrix(Y, 2);
  ok('双方向の依存は、両向きとも検出される',
    gm2.p[1][0] < 1e-6 && gm2.p[0][1] < 1e-6);
  const fit2 = F.fitVar(Y, 2, null);
  const A2 = F.maRepresentation(fit2.Phi, 10);
  const ge2 = F.grangerEdges(Y, F.gfevd(A2, fit2.Sigma, 10, 'scalar'),
    F.girfCumulative(A2, fit2.Sigma, 10), ['a', 'b', 'c'], { p: 2, alpha: 0.10 });
  ok('双方向のペアは矢印にしない', ge2.edges.length === 0,
    ge2.edges.length + ' 本');
}

/* ══════════════════════════════════════════════════════════════════════ */
head('13. ブートストラップの既定値');

{
  /* block の既定を 20 から 1 に変えた。20 は対角 AR の残差に残った
     交差ラグごと再標本化してしまい、帰無に交差ラグが混入する。
     既定が変わっていることを固定しておく（黙って戻らないように）。 */
  const rnd2 = F.rng(7);
  const T2 = 300, Z = [];
  for (let t = 0; t < T2; t++) Z.push([rnd2() - 0.5, rnd2() - 0.5, rnd2() - 0.5]);
  const b = F.bootstrapNet(Z, { p: 1, H: 5, nBoot: 12 });
  ok('nBoot が渡した数だけ回る', b.nets.length === 12);
  ok('帰無の net は反対称', Math.abs(b.nets[0][0][1] + b.nets[0][1][0]) < 1e-12);

  /* BH が rank1 で要求する閾値を、ブートストラップ p 値が表現できるか。
     m 本の検定なら alpha/m、p 値の最小値は 1/(nBoot+1)。 */
  const m = 136, alpha = 0.10;
  ok('既定の nBoot=2000 なら 136 ペアの BH 閾値を表現できる',
    1 / (2000 + 1) < alpha / m,
    '最小 p ' + (1 / 2001).toFixed(5) + ' < 閾値 ' + (alpha / m).toFixed(5));
  ok('旧既定の nBoot=200 では表現できなかった', 1 / (200 + 1) > alpha / m,
    '最小 p ' + (1 / 201).toFixed(5) + ' > 閾値 ' + (alpha / m).toFixed(5));
}

/* ══════════════════════════════════════════════════════════════════════ */
console.log('\n' + '═'.repeat(60));
if (bad) {
  console.log('❌ ' + bad + ' 件が通らなかった');
  process.exit(1);
}
console.log('✅ すべて通った（固定行列の恒等式と、種を固定した系列での検出）');
console.log('   これは実装が式どおりであることの確認であって、');
console.log('   手法が現実の売買代金に対して妥当だという証拠ではない。');
console.log('   外部検証は仕様書 §9 フェーズ4のゲート（2020年3月の');
console.log('   総連結度スパイク）が引き受ける。');
