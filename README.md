# sectorflow

日本株のセクターローテーションについて、**どの業種からどの業種へ資金が移って
いるか**を有向ネットワークとして推定・可視化する。

仕様は [`docs/sector_flow_network_handoff_v3.md`](docs/sector_flow_network_handoff_v3.md)
（引き継ぎ仕様 v3）。以下はその実装の状況で、仕様そのものではない。

予測機能は無い。記述的な構造可視化だけを目的にしている。投資助言ではない。

---

## いま何が動くか

| | 状態 |
|---|---|
| 推定エンジン（JS 移植） | ✅ 恒等式45件で検証済み |
| ブラウザ可視化 | ✅ 画面の配線46件を検証済み |
| データ取得層（HTTP 層以外） | ✅ 検証済み |
| データ取得層（HTTP 層） | ✅ **ゲート1 通過**（2026-08-20、Actions で実測） |
| 実データでの取得 | ✅ **10年分 取得済み**（10,114,932行 / 2016-08-20〜2026-08-20） |
| フェーズ4のゲート（2020年3月） | ✅ **ゲート4 通過**（2026-08-20、`test/gate4.js`） |
| フェーズ5（矢印の推定） | ❌ 未着手 |

フェーズ1〜4は通った。**矢印はまだ読めない** ── 仕様書 §9 のフェーズ5
（ブートストラップ＋FDR で有意なペアだけを残す）が未着手で、いま図に
出る矢印は有意性の選別を受けていない。

---

## 構成

```
data/jquants/       取得したデータ（このリポジトリが private である前提）
  raw/                取得したまま。追記のみ
  interim/            業種別売買代金パネル
  processed/          panel_sector17.csv ← ブラウザに渡すのはこれ
  meta/               取得ログと probe の実測スキーマ
web/                ブラウザ可視化（単体版）
  index.html          器
  flow-engine.js      推定エンジン。DOM に触らない。node でも動く ← 正本
  flow-app.js         画面の組み立て
  flow.css            装い
python/
  jquants_fetch.py    データ取得層（CLI）
  sector_flow_network.py  推定エンジン（Python 版・受領したまま）
  selftest.py         乱数を使う検証（未実行。§0 の許可が要る）
test/
  engine-check.js     恒等式の代数的検証（乱数不使用）
  fetch-check.py      取得層のうちネットワークを使わない部分
  page-smoke.js       ブラウザの通し検査
docs/
  sector_flow_network_handoff_v3.md   引き継ぎ仕様
```

`web/flow-engine.js` は、公開サイト側
（[playbench](https://github.com/shunshun0904/playbench) の
`assets/flow-engine.js`）にも同じものを置いている。**正本はこちら。**
直したらあちらにも写すこと。

---

## 手順（仕様書 §9 のフェーズに対応）

### フェーズ0：環境準備

```bash
pip install pandas pyarrow requests
export JQUANTS_API_KEY='...'          # ダッシュボードで発行したもの
```

キーはコードにもドキュメントにも書かない。`.env` を使うなら
`python/.env` に置く（`.gitignore` 済み）。
環境変数の名前は `JQUANTS_API_KEY` と `JQUANTS_API` のどちらでもよい
（両方あれば前者が勝つ）。GitHub のシークレットも同じく両対応。
メールアドレスとパスワードは V2 では使わないし、渡す口も無い。

### フェーズ1：スキーマ突合 ✅ 通過（2026-08-20）

実測できたもの（run #2）:

| | 実測値 |
|---|---|
| BASE_URL | `https://api.jquants.com` |
| 株価四本値 | `/v2/equities/bars/daily` — 4,443 行/日 |
| 上場銘柄一覧 | `/v2/equities/master` — 4,443 行 |
| 業種別空売り比率 | `/v2/markets/short-ratio` — 34 行（**S33** 単位） |
| 信用取引残高 | `/v2/markets/margin-interest` — 4,257 行（**金曜日付**・銘柄単位） |
| データ本体キー | `data`（4つとも） |
| 売買代金 | `Va` |
| 業種コード | **`S17`** / **`S33`** |

列の実測:

```
daily_quotes  Date Code O H L C UL LL Vo Va AdjFactor
              AdjO AdjH AdjL AdjC AdjVo MktCap ExRT
master        Date Code CoName CoNameEn S17 S17Nm S33 S33Nm
              ScaleCat Mkt MktNm Mrgn MrgnNm ProdCat
short_ratio   Date S33 SellExShortVa ShrtWithResVa ShrtNoResVa
margin_weekly Date Code ShrtVol LongVol ShrtNegVol LongNegVol
              ShrtStdVol LongStdVol IssType
```

空売り比率は **33業種単位**、信用残高は **銘柄単位・週次**（平日の日付では
0 行が返る）。どちらもフェーズ6の裏取り用で、本筋のパネルには使わない。

推測が外れていたのは2つ。業種コードは `Sector17Code` ではなく `S17`、
信用残高のパスは `weekly-` が付かない。ゲート1を置いた意味がここにある。

**まだ未確定**: `PAGINATION_KEY`。4エンドポイントとも応答のトップレベルは
`['data']` だけで、4,443 行・4,257 行を返しても本体以外のキーが出なかった。
1日分が1ページに収まっているだけらしいが、キー名そのものは確認できていない。
取り違えると1ページ目で打ち切られて**例外なしにデータが欠ける**ので、
`fetch_paginated` は本体以外に文字列のキーが出てきたら止まるようにしてある。

### フェーズ1をもう一度回すなら

GitHub Actions で回せる（手元に何も入れずに済む）:

**Settings → Secrets and variables → Actions → New repository secret** に
キーを入れてから（名前は `JQUANTS_API_KEY` か `JQUANTS_API`）、
Actions タブの「J-Quants スキーマ突合」を **Run workflow**。
結果は `data/jquants/meta/jquants_schema.json` に残り、取得側がそれを読む。

このワークフローは市場データを出力しない。probe は既定でカラムの中身を
伏せるので、public リポジトリの実行ログに実データが残らない
（仕様書 §10 の第三者提供の可否は未確認のため）。

手元で回すなら:

```bash
python python/jquants_fetch.py probe --write-config
python python/jquants_fetch.py probe --show-samples   # 中身も見る（手元だけ）
```

候補パスを順に叩いて、通ったものとカラム名を報告する。
`--write-config` を付けると `python/jquants_schema.json` に書き出し、
以後の実行がそれを読む（認証情報は書き込まない）。

**ゲート1**：3〜4エンドポイントすべてが取得でき、売買代金カラムが
特定できること。ここが合っていないまま先へ進むと、10年分の取得を
やり直すことになる。

`BASE_URL` と `ENDPOINTS` は公式ドキュメントベースの推測であって、
実レスポンスとの突合が済んでいない（仕様書 §10）。probe が全部
落ちたら、`ENDPOINT_CANDIDATES` に正しい綴りを足すこと。

### フェーズ2：1か月で試走

```bash
ROOT="$HOME/Library/CloudStorage/GoogleDrive-<mail>/My Drive/jquants"
python python/jquants_fetch.py month --root "$ROOT" --year 2026 --month 7
```

`raw/daily_quotes/year=2026/2026-07.parquet` ができ、`meta/fetch_log.jsonl`
が追記されることを確認する。**ゲート2**：再実行しても行が増えないこと
（検証済み）。

### フェーズ3：10年分

Actions で回すなら「J-Quants データ取得」を Run workflow。
**mode = master を先に、そのあと mode = backfill（2016〜2026）→ extras。**

取得物は `data/jquants/` に置き、そのままこのリポジトリに push する。
必要なシークレットは API キー1つだけ ── push は `GITHUB_TOKEN` でできるので、
PAT も OAuth も要らない。

`backfill` は1年ずつ回して、終わるたびに push する。Actions の6時間制限で
切れても、次回は取れているぶんを飛ばして続きから走る。

### ⚠ このリポジトリは private でなければならない

`data/` に J-Quants のデータが入る。public に戻すと、それがそのまま
誰でもダウンロードできる状態になる（利用規約での可否は仕様書 §10 で未確認）。

取得ワークフローは**可視性が `private` と読めたときだけ動く**。
空や不明のときも止める ── 通してしまう側には倒さない。
ただしこれは新しく取りに行くのを止めるだけで、**既に置いてあるデータは
可視性を変えた時点で公開される**。public に戻すなら先に消すこと。

手元で回すなら:

```bash
# マスタが先。業種変更と上場廃止は後から復元できない
python python/jquants_fetch.py master --root "$ROOT" --from 2016-01-01
python python/jquants_fetch.py bulk   --root "$ROOT" --from 2016 --to 2026
python python/jquants_fetch.py extras --root "$ROOT" --from 2016-01-01
```

`bulk` は年ごとに回し、確定年に `compact_year` を当てる。
既に取れている日は飛ばすので、落ちても叩き直せる。

10年前までは**ローリング**。放置すると古い側から取れなくなる。
2020年3月のコロナショックはフェーズ4のゲートで要るので、
先延ばしにしないこと。

### フェーズ4：パネル構築と外部検証

```bash
python python/jquants_fetch.py panel --root "$ROOT" --sector sector17
python python/jquants_fetch.py csv   --root "$ROOT" --out panel.csv
```

`panel` は master_changelog から**各時点の業種コード**を as-of 結合する
（仕様書 §4-2。§11-5 の宿題として残っていたもので、今回入れた）。
`--latest-code` を付けると旧来の暫定版になるが、本番の結論に使わないこと。
2つの答えが違うことは `test/fetch-check.py` で確かめてある。

`--append` は既存パネルの最終日より後だけを足す。日次運用はこちらを使う
（全期間を組み直すには10年ぶんの生データを降ろす必要があり、Drive との
往復が毎日 350MB になる）。差分の結果が全部組み直したものと一致することは
検査で押さえてある。ただし append はマスタの遡及訂正を反映しないので、
訂正があったら append を外して組み直すこと。

そのうえで `panel.csv` をブラウザに読ませ、「総連結度の推移を出す」を押す。

**ゲート4（最重要）**：総連結度が2020年3月に持ち上がること。
危機時の連結度上昇は Diebold-Yilmaz 系実証でもっとも頑健な現象で、
実装の外部検証になる。**通らなければ矢印を読まない。**

```bash
node test/gate4.js data/jquants/processed/panel_sector17.csv
```

#### 2026-08-20 の結果：通過

窓250日・仕様書指定の変数（`residualize=True, beta_window=250`）で、
危機を含む窓と直前の同じ長さの区間を比べた。

| ラグ | 直前 | 危機期 | 差 | z |
|---|---|---|---|---|
| p=1 | 24.83% | 28.82% | +3.98pp | 3.28 |
| p=2 | 30.58% | 33.58% | +3.00pp | 3.36 |
| p=3 | 35.46% | 37.81% | +2.35pp | 3.81 |

プラセボ検定（標本内の1,540通りの偽の危機日で同じ統計量を計算）では、
**z 上位10%の154日がすべて2020年**だった。2020年は標本の16%しか
占めていないので、この山はコロナの一件に限局している。

#### 判定を作るときに踏んだ落とし穴（二つとも一度踏んだ）

**窓は終了日で名前が付く**（`flow-engine.js` の `rollingRunner`）。
窓250日なら 2020-03-13 を含む窓は終了日が 2020-03 から 2021-03 まで続く。
「2020年2〜4月の窓」だけを危機期として取り出すと、その窓は250日のうち
暴落を15日しか含まない一方、暴落をまるごと抱えた 2020-05〜2021-03 の窓が
比較対象の側に入る。山を平らに均してから「山が無い」と言うことになる。
最初にこれをやって z=−0.05 を得た。

**総連結度は年単位でゆっくり漂う**（2018年 28%、2021年 36%、2026年 45%）。
全期間をプールした標準偏差を分母にすると、その漂いを「ばらつき」として
数えてしまい、危機の山が埋もれる。比較は危機直前の区間に対して取る。

なお日付そのものの順位は 121/1540（上位7.9%）にとどまる。窓250日の
統計量は暴落が窓の真ん中に来る日を指名したときに最大になるため、
暴落当日を指名すると数か月ぶん損をする。見るべきは上位が2020年に
集中していることの方。

#### 残差化について

危機の信号の大半は「全業種が同時に膨らむ」共通成分が担っており、
残差化はそれを設計上取り除く。残差化しない生の対数階差では総連結度が
84〜88%（共通成分が支配的）で、危機の差は +2.5pp / z=2.4。残差化すると
31〜34%まで下がるが、危機の山自体は残る（上表）。窓を120日まで詰めると
残差化ありでは山が消える（z=0.2〜0.5）が、これは小標本での GFEVD の
上方バイアスで基準線が 37〜47% まで持ち上がり、山が埋もれるため。
**窓250日を下回らないこと。**

### フェーズ5：矢印

窓長を決めてから（§2.5-2 の検出力問題）、「推定する」を押す。

---

## ブラウザ側を開く

```bash
npm run serve      # → http://localhost:8080
```

公開版は playbench の
[`flow.html`](https://shunshun0904.github.io/playbench/flow.html)（「売買資金フロー」）。

どちらも**データを持っていない**。手元の CSV を読み込むまで何も出さない。
読み込みは `FileReader` でブラウザの中だけで完結し、どこにも送らない。
J-Quants の利用規約における第三者提供の可否が未確認（仕様書 §10）なので、
公開ページ側にデータを置かない作りにしてある。

CSV の形は 1列目に日付、2列目以降に業種、値は日次の売買代金（円）。
`jquants_fetch.py csv` が出すのがちょうどこの形。

---

## 検証

```bash
npm test              # 恒等式 + 取得層
npm run test:page     # ブラウザの通し検査（playwright が要る）
```

### 何を確かめていて、何を確かめていないか

`test/engine-check.js` が見ているのは**固定行列に対する恒等式だけ**で、
乱数を引かない。仕様書 §0 は架空データの合成による検証を禁じているが、
「固定行列に対する恒等式の代数的検証（乱数不使用）」は例外として
認められている ── v3 の §2.5 の訂正がその方法で見つかったため。

押さえてある主なもの：

- 動学ゼロなら θ_ij = σ_ij²/(σ_ii·σ_jj)
- **§2.5 の反例**：3変数ホワイトノイズ（σ_ii=1, σ12=σ13=0.5, σ23=0）で
  行和が (1.5, 1.25, 1.25)、行正規化後の net = 1/30 ≒ 3.3pp。
  **リードラグが皆無なのに向きが出る。** 仕様書の数字と一致。
- **§2.5 の v3 訂正**：交差ラグがゼロなら θ_scalar は H = 1, 2, 5, 10, 30 の
  どれでも対称（非対称 < 1e-15）。仕様書の「4e-17 以下」と同じ結論。
- 交差ラグがあっても H=1 では非正規化 θ が厳密に対称（v1 の主張が
  誤りだった理由そのもの）
- **§6.4-2**：帰無仮説の Φ は単変量 AR(p) から作る。VAR の Φ̂ の対角とは
  一致しない（差 1.35e-1）ことを実際に示してある。

`test/fetch-check.py` は as-of 結合を押さえている。2020-06-01 に業種が
変わった銘柄について、5月の売買代金が旧業種に、7月が新業種に入ること。
ここは間違っていても例外を出さず、黙って別の業種に積む。

**通っていないもの**：HTTP 層、実データでの推定、フェーズ4のゲート。
`selftest.py` は乱数を引くので未実行（§0 により実行には明示的な許可が要る）。

---

## Python 版と JS 版の差

受領した `python/sector_flow_network.py` は v1 相当で、
仕様書 §6.1 が書いている修正版の機能（`normalize="scalar"`、
`bootstrap_net(null=...)`、`girf_tol`）を**持っていない**。
JS 版は仕様書 v3 の記述のほうに合わせて実装してある。差は3点：

1. `gfevd` の `normalize` が真偽値ではなく `'row' | 'scalar' | 'none'`。
   方向判定は `'scalar'`、connectedness table は `'row'`（§2.5 対策1）
2. ブートストラップの帰無仮説を業種ごとの単変量 AR(p) から作る（§6.4-2）
3. net の単位。行正規化のときだけ「%」で、スカラー正規化では割合ではない
   （§6.4-3）。`unitOf()` が返す

Python 版を JS 版に揃えるかどうかは未着手。
どちらか一方を正本に決める必要がある。
