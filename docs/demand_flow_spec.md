# 需給フロー投資システム 仕様書

> 仕様書は2つある。**A. プロンプト版**が元で、**B. SDD 版**はそこから
> 生成した構造化仕様。両方とも受け取ったまま載せてあり、変えていない。
> 実装時に分かった食い違いは C に分けて書いてある。
>
> 実装は `python/demand_flow.py`、検査は `test/test_demand_flow.py`（94件）。
>
> **食い違うところはプロンプト版を採る**（そちらが元だから）。
> 実際に食い違ったのは C.7 の2点。どちらも引数で SDD 版に戻せる。

---

# A. プロンプト版（元の仕様書）

## A-1. プロジェクトの目的と概要
J-Quants API（スタンダードプラン）のデータを用いて、日本株（TOPIX 17業種）を対象とした数ヶ月〜数年スパンの中長期投資向け「エントリータイミング最適化システム」を構築する。
本システムの最大の目的は、「セクターローテーションの早期検知」と「需給の歪みの可視化」により、高値掴みや底割れでの買いといった【エントリータイミングのミスを完全に排除すること】である。

## A-2. 投資戦略のコア思想（マクロからミクロへの3レイヤー結合）
本システムは、独立した複数のインジケーターを作るのではなく、以下の3つのプロセスを1つのパイプラインとして連動させ、銘柄を段階的に絞り込む。

1. **【Layer 1: セクターローテーションの検知】（マクロ選定）**
   - 資金が流入し始めた「強いセクター」の土俵に立つためのスクリーニング。
2. **【Layer 2: 投資部門別売買動向の裏付け】（トレンドの真贋判定）**
   - 相場の主役である「海外投資家」の数週連続の買い越しを確認し、そのローテーションが中長期的に継続する「ホンモノの波」であるかを担保する。
3. **【Layer 3: ボリューム・プロファイル】（ミクロの執行・価格最適化）**
   - ターゲット銘柄の「価格帯別出来高（Volume-at-Price）」を算出し、最も売買が交錯した価格帯（POC: Point of Control）を特定。株価がPOCのすぐ上に位置する「下値支持線（サポート）」まで引き付けられた瞬間を捉え、安全にエントリーする。

## A-3. 実装すべき3つのコアロジックと計算仕様

### ロジック①：17業種別 信用需給ストレスの算出
個別銘柄の信用残をそのまま合算すると時価総額に歪められるため、出来高で標準化したスコアを業種ごとに集計する。
- **銘柄別の Margin Pressure 算出式**：
  $$\text{Margin Pressure} = \frac{\text{信用買い残高} - \text{信用売り残高}}{\text{過去20日間の平均出来高}}$$
- **業種別集計**：
  `J-Quants /listed/info` の `Sector17Code` を用いて、各銘柄の Margin Pressure を業種ごとに【時価総額加重平均（または単純平均）】し、「業種別信用需給スコア」の時系列データを生成する。
- **目的**：信用買い残の整理（シコリの解消）が進み、需給が軽くなっている底入れセクター（フェーズ1〜2）を自動検出する。

### ロジック②：主体別動向（海外投資家フロー）のナウキャスティング
`J-Quants /markets/trading_by_investor_type` から得られる週次の投資部門別売買動向を活用する。
- **仕様**：海外投資家が特定セクター、あるいは市場全体を「3週連続で買い越しているか」を判定する。週次データの遅行性を補うため、日次のTOPIX騰落や為替動向から、現在の海外勢の動きを推計するプロキシモデルの導入も検討する。

### ロジック③：ボリューム・プロファイル（価格帯別出来高）と需給診断
特定銘柄またはセクターETFの過去1〜2年の `J-Quants /stocks/prices`（調整後終値・調整後出来高）を使用。
- **仕様**：
  1. 過去の価格レンジ（Min〜Max）を $N$ 分割（例：30〜50ビン）し、各価格帯に属する出来高をグループ集計する。
  2. 出来高が最大となる価格帯を **POC（Point of Control）** として特定する。
  3. 直近の現在値とPOC、および信用残のトレンドから、以下の3レジームに機械的に診断（分類）する。
     - **診断A（揉み合い）**：現在値がPOCの内部にある。
     - **診断B（鉄板のエントリー期）**：現在値がPOCのすぐ上（+1%〜+5%）にあり、かつ信用買い残が過去1年で低水準。⇒ **買いトリガー点灯**
     - **診断C（シコリ割れ・見送り）**：現在値がPOCを下抜けた直後（大衆が全員含み損の状態）。⇒ **エントリー厳禁**

## A-4. 次のAIモデルへの指示・依頼事項
現在のGitHubリポジトリには、J-Quants APIとの通信や認証Token更新などの基本インフラは既に構築されている前提である。

上記の仕様と計算ロジックに基づき、以下のタスクを実行してください。
1. `listed/info`, `stocks/prices`, `trading_by_investor_type` の各Pandas DataFrameが手元にあると仮定し、上記の**「業種別信用需給スコアの計算」**および**「ボリューム・プロファイルと3段階レジーム診断」**を行う、実務に耐えうる堅牢なPython関数を設計・実装してください。
2. 計算された需給データを基に、「今、どのセクターのどの銘柄が『診断B（安全な仕込み場）』にあるか」を毎週/毎日自動出力する**スクリーニング・パイプラインのコード構造**を提案してください。

---

# B. SDD 版（プロンプト版から生成した構造化仕様）

## 1. Meta / System Configuration
metadata:
  target_framework: "Python 3.10+"
  data_provider: "J-Quants API (Standard Plan)"
  execution_mode: "Batch Pipeline (Weekly/Daily)"
  error_handling: "Fail-Safe / Imputation via Last Observation Carried Forward (LOCF)"

---

## 2. Data Contract & Domain Models (Schemas)

### 2.1 Inputs (External API Proximity)
```yaml
schema: JQuantsListedInfo
fields:
  Code: {type: String, required: true, pattern: '^[0-9]{4}0$'}
  CompanyName: {type: String, required: true}
  Sector17Code: {type: String, required: true, pattern: '^[0-9]{2}$'}
  MarketCapitalization: {type: Float, required: true, min: 0.0}

schema: JQuantsDailyStockPrice
fields:
  Code: {type: String, required: true}
  Date: {type: Date, required: true, format: "YYYY-MM-DD"}
  AdjustmentClose: {type: Float, required: true, min: 0.0}
  AdjustmentVolume: {type: Float, required: true, min: 0.0}

schema: JQuantsWeeklyMarginInterest
fields:
  Code: {type: String, required: true}
  Date: {type: Date, required: true}
  MarginBuyBalance: {type: Float, required: true, min: 0.0}
  MarginSellBalance: {type: Float, required: true, min: 0.0}

schema: JQuantsInvestorTradingFlow
fields:
  Date: {type: Date, required: true}
  Section: {type: String, required: true, allowed: ["Foreign", "Individual", "TrustBank"]}
  NetBuyingAmount: {type: Float, required: true} # 正: 買い越し, 負: 売り越し
```

---

## 3. Component Specification & Interfaces

### 3.1 Layer 1 & 2: `SectorMomentumAnalyzer`
* **Purpose**: 17業種別の信用需給ストレスを計算し、海外投資家のフローと結合して上位セクターを抽出する。

#### Interface
```typescript
interface SectorMomentumAnalyzer {
  calculate_margin_pressure(prices: DataFrame, margins: DataFrame): DataFrame;
  // Output: [Code, Date, MarginPressure, MeanVolume20D]

  aggregate_sector_stress(joined_df: DataFrame, info: DataFrame): DataFrame;
  // Output: [Sector17Code, Date, SectorMarginStress]

  filter_top_sectors(sector_stress: DataFrame, trading_flow: DataFrame): Array<String>;
  // Output: Array of Sector17Code (Top-N Candidates)
}
```

#### Mathematical Logic
1. **銘柄別マージンプレッシャー（Margin Pressure）**:
   $$\text{MeanVolume20D}_{i,t} = \frac{1}{20}\sum_{k=0}^{19} \text{AdjustmentVolume}_{i,t-k}$$
   $$\text{MarginPressure}_{i,t} = \frac{\text{MarginBuyBalance}_{i,t} - \text{MarginSellBalance}_{i,t}}{\text{MeanVolume20D}_{i,t}}$$
2. **業種別加重平均ストレス（Sector Margin Stress）**:
   $$\text{SectorMarginStress}_{s,t} = \frac{\sum_{i \in s} \left( \text{MarginPressure}_{i,t} \times \text{MarketCapitalization}_{i} \right)}{\sum_{i \in s} \text{MarketCapitalization}_{i}}$$

---

### 3.2 Layer 3: `VolumeProfileDiagnoser`
* **Purpose**: ターゲット銘柄の価格帯別出来高からPOCを算出し、現在の需給レジームを3段階で診断する。

#### Interface
```typescript
interface VolumeProfileDiagnoser {
  calculate_profile(ticker_df: DataFrame, bin_size: number): Tuple<DataFrame, number>;
  // Output: (ProfileDataFrame[PriceBin, VolumeSum], POC_MidPrice)

  diagnose_regime(current_price: number, poc_bin: Interval, margin_trend: String): String;
  // Output: "REGIME_A" | "REGIME_B" | "REGIME_C"
}
```

#### Regime Classification Rules (Validation Matrix)
```yaml
Regime_A:
  condition: "poc_bin.left <= current_price <= poc_bin.right"
  label: "🔄 診断A: 出来高集中地帯の内部（揉み合い・方向感模索）"
  action: "HOLD_OR_WATCH"

Regime_B:
  condition: "poc_bin.right < current_price <= (poc_bin.right * 1.05) AND margin_buy_trend == 'DECREASING'"
  label: "🛡️ 診断B: 支持帯の上（鉄板の仕込み・追撃期）"
  action: "BUY_SIGNAL"

Regime_C:
  condition: "current_price < poc_bin.left"
  label: "⚠️ 診断C: シコリ割れ（下落トレンド・見送り）"
  action: "STRONG_AVOID"
```

---

## 4. Behavior Driven (BDD) Test Scenarios / Acceptance Criteria
仕様書駆動開発の検証用として、以下のテストシナリオを完全に満たす実装コードを要求する。

```gherkin
Scenario: 理想的なエントリーシグナル（診断B）の点灯検証
  Given ターゲット銘柄の過去250日間の株価データと出来高データが存在する
  And 算出された最高出来高価格帯（POC）が [2000円 - 2100円] である
  And 直近の信用買い残高が過去1年間のボトム20%以下に減少している（需給が軽い）
  When 直近の調整後終値が 2150円（POCのすぐ上、+2.3%）になった場合
  Then `diagnose_regime` 関数は "REGIME_B" を返さなければならない
  And パイプラインはこの銘柄を「買い推奨リスト」に格納しなければならない

Scenario: 高値掴み・シコリ割れの回避検証
  Given ターゲット銘柄の最高出来高価格帯（POC）が [2000円 - 2100円] である
  When 直近の調整後終値が 1950円（POCを完全に下抜けた状態）になった場合
  Then `diagnose_regime` 関数は "REGIME_C" を返さなければならない
  And パイプラインはどれほどファンダメンタルズが良くてもこの銘柄を「厳禁リスト」に分類しなければならない
```

---

## 5. Next AI Prompt Instructions
次のAIモデルは、上記セクション2, 3, 4の定義に厳密に従い、以下の実装を行ってください。
1. 各インターフェース（`SectorMomentumAnalyzer`, `VolumeProfileDiagnoser`）をPythonクラスとして完全実装する。データ入力には `pandas.DataFrame` を使用し、型ヒント（Type Hints）を明記すること。
2. セクション4に記載されたBBDシナリオを模したユニットテスト（`unittest` または `pytest`）を同時に生成すること。

---

---

# C. 実装側の注記

ここから下は仕様書ではない。実装するときに分かったことと、
仕様書に書かれていなかったので決めたことの記録である。

### C.1 §2.1 のフィールド名は実 API と一致しない

J-Quants V2 の実レスポンス（2026-08-20 実測、`python/jquants_fetch.py`
冒頭に記録）と付き合わせた結果は次のとおり。

| 仕様書 §2.1 | 実 API (V2) | 一致 |
|---|---|---|
| `AdjustmentClose` | `AdjC` | ○ 名前だけ |
| `AdjustmentVolume` | `AdjVo` | ○ 名前だけ |
| `Sector17Code` | `S17`（master） | ○ 名前だけ |
| `CompanyName` | `CoName`（master） | ○ 名前だけ |
| `MarginBuyBalance` | `LongVol` | **株数。金額ではない** |
| `MarginSellBalance` | `ShrtVol` | **株数。金額ではない** |
| `MarketCapitalization` | `MktCap` | **master ではなく日足側** |
| `JQuantsInvestorTradingFlow` | 取得口が無い | **未実装** |

変換は `demand_flow.from_jquants_*` にまとめてある。

**信用残高が株数であること**は、むしろ式と噛み合っている。
§3.1 は これを `MeanVolume20D`（株数）で割るので単位が消え、
「何日分の出来高に相当する信用買い越し残か」という無次元量になる。
金額に直してから割ると分子が円・分母が株数になり、株価水準の高い
銘柄ほど大きく出る別物になる。株数のまま使うこと。

実データでの確認（72030、2026-08-20）:

```
信用買残 19,687,200株 − 信用売残 1,500,200株
────────────────────────────────────────────  = 0.5159
        20日平均出来高 35,251,825株
```

**時価総額が日足側にあること**は、仕様書より良い。§3.1 の式は
`MarketCapitalization_i` と時点添字を持たないが、静的な時価総額で過去を
加重すると、その後に大きくなった銘柄の重みを過去に持ち込むことになる
（先読み）。実装は `info` に `Date` 列があれば時点別の重みとして
as-of 結合する。無ければ仕様書どおり静的に扱う。

**投資部門別情報は、業種別ではない。** §3.1 は「海外投資家のフローと
結合して」と書いているが、投資部門別売買状況は市場区分（プライム等）
ごとの集計で、17業種の内訳を持たない。業種ごとに結合することは
できないので、市場全体のゲートとして使っている（C.3）。
なお、このリポジトリには取得口がまだ無い ── `jquants_fetch.py` の
`ENDPOINTS` に候補すら入っていない。`filter_top_sectors` は DataFrame を
受け取る形なので単体では動くが、実データで通すには先に probe が要る。

### C.2 公表ラグ（仕様書に記述が無い）

信用取引週末残高は金曜時点の残高で、公表は翌週水曜（3営業日後）。
金曜の日付でそのまま結合すると、月曜の判断に水曜公表の数字を使う
ことになり、バックテストだけが儲かる。

既定では公表日まで遅らせる（`publication_lag_days=5`）。実データでの
確認 ── 2026-08-14（金）の残高は 08-19（水）から使われ、それまでは
08-07 の残高が据え置かれる（LOCF、§1 の error_handling どおり）。

`publication_lag_days=0` を渡せば仕様書の字面どおりになる。

### C.3 `filter_top_sectors` の順位付けは解釈

SDD 版 §3.1 に数式が無い。プロンプト版 ロジック① の「目的」が
順位の向きを決めてくれるが、閾値や件数は書かれていない。
決めたことは `TopSectorConfig` の既定値で、すべて引数で変えられる。

- **昇順**（ストレスが小さいほど上位）。`MarginPressure` は
  買い残 − 売り残 なので、大きい＝買い残が厚い＝戻り売り圧力が重い。
  プロンプト版 ロジック① の「信用買い残の整理が進み、需給が軽くなって
  いる底入れセクターを自動検出する」と、診断B の「信用買い残が過去1年で
  低水準」がどちらも同じ向きなので、小さいほど良い。
- **海外投資家の3週連続買い越しが確認できなければ空リスト**
  （プロンプト版 ロジック②。C.7 を見ること）。
- **フローが3週ぶん公表されていなければ空リスト**（Fail-Safe）。
  連続が途切れて 0 になったのとは別だが、どちらも通さない。
  2週しか無いのに通すと、取得直後に必ず買いが出る。

件数（`top_n=3`）と閾値（`min_foreign_net_buying=0.0`）は仕様の
解釈であって仕様ではない。

### C.4 §3.2 の3条件は全体を覆っていない

3つは互いに排他だが、次の2つが宙に浮く。

- POC の上だが、信用買い残が減っていない
- POC の +5% より上（高値圏）

どちらも「買わない・投げない」なので `REGIME_A`（HOLD_OR_WATCH）に
倒している。行動は正しいが、**ラベルの文言は当たらない。**
実データで実際に出た例（72030、2026-08-20）:

```
現在値 3,066円  POC [2900, 3000)  信用買残の水準 INCREASING
→ REGIME_A / HOLD_OR_WATCH
   ラベル「🔄 診断A: 出来高集中地帯の内部（揉み合い・方向感模索）」
   実際は POC の上にいるので、揉み合いではない
```

どちらの枝に落ちたかを知りたいときは `diagnose()` を使うと
`reason` が付いてくる。ラベルを直す場合は §3.2 に第4のレジーム
（高値圏／需給が重い）を足すのが筋で、そこは仕様の変更になる。

### C.5 `margin_buy_trend` は傾きではなく水準

§4 は「過去1年間のボトム20%以下に減少している」と書いており、
これは水準の分位であって傾きではない。`classify_margin_trend` は
§4 の字面どおり分位で判定するので、先週より増えていても直近が
下位20%にあれば `'DECREASING'` になる。名前と中身が食い違っている
ことだけ承知しておくこと。

### C.6 価格帯の刻み方が2つある

2つの仕様書が別のことを言っている。**両方できるようにしてある。**

| | 引数 | 境界 |
|---|---|---|
| SDD 版 §3.2 | `bin_size`（幅） | `bin_size` の倍数に固定 |
| プロンプト版 ロジック③ | `n_bins`（分割数、例30〜50） | Min〜Max を等分 |

既定は `bin_size=100`。理由は、`n_bins` だと**境界がデータの Min〜Max に
貼り付くので、新高値か新安値が1本出るだけで全部の境界が動き、POC が
別の価格に移る**から。昨日「POC は 2,050円」と言ったのに、今日は同じ
過去データで「2,080円」になる。毎日回して同じ銘柄を追う使い方だと、
これは効いてくる。

分割数を仕様書どおりにしたいときは `n_bins=30` のように渡す。
`--n-bins` でも同じ。

なお SDD 版 §4 の POC が [2000, 2100] ちょうどになるのは、
`bin_size=100` の格子だからである。

### C.7 プロンプト版と SDD 版が食い違う2点

**SDD 版はプロンプト版から生成されたものなので、条件が落ちている
ところがある。**元であるプロンプト版を採った。どちらも引数で
SDD 版の挙動に戻せる。

#### (1) 診断B の下限

```
プロンプト版  現在値がPOCのすぐ上（+1%〜+5%）      ← 下限 +1% がある
SDD 版        poc_bin.right < current_price       ← 下限が無い
              <= poc_bin.right * 1.05
```

SDD 版の字面だと、POC の +0.01% でも買いになる。「引き付けられた
瞬間を捉える」という A-2 の狙いから外れるので、`lower_band=0.01` を
既定にした。`RegimeConfig(lower_band=0.0)` で SDD 版に戻る。

実データ（2026-08-21、上位3業種726銘柄）での差:

```
プロンプト版 +1%〜+5%   買い推奨 16 件
SDD 版       0%〜+5%    買い推奨 18 件
```

なお SDD 版 §4 の BDD シナリオ（2150円 = POC上端の +2.38%）は
どちらでも診断B になるので、シナリオでは差が出ない。

#### (2) 海外投資家の3週連続買い越し

```
プロンプト版  「3週連続で買い越しているか」を判定する
SDD 版        （条件そのものが無い。スキーマだけ）
```

SDD 版にはスキーマ（`JQuantsInvestorTradingFlow`）しかなく、
何週見るかが書かれていない。プロンプト版の3週を既定にした
（`foreign_consecutive_weeks=3`）。1 を渡せば最新1週だけになる。

`foreign_flow_streak()` が連続週数そのものを返すので、
ゲートを閉じた理由が「連続が途切れた」のか「そもそも公表が
足りない」のかは出力で区別できる。

### C.9 バックテストで分かったこと（2026-08、10年・466判断日・284,318件）

`python/demand_flow_backtest.py` で測った。Layer 2 はまだ繋がっていないので
`--no-gate`（Layer 1+3 のみ）。

#### 診断B にリターンの上乗せは、ほぼ無い

同じ日・同じ業種で診断された他の銘柄との中央値の差
（ブートストラップ2000回、95%区間）:

```
 63日先  差 +0.229%  [-0.031%, +0.517%]  0 を跨ぐ
126日先  差 +0.273%  [-0.246%, +0.784%]  0 を跨ぐ
250日先  差 +0.800%  [+0.117%, +1.491%]  0 を跨がない
```

3ヶ月・6ヶ月では**差があるとは言えない**。しかも**平均リターンは診断B の
ほうが低い**（6ヶ月で B +2.84% / A +3.99%）。値幅の小さい銘柄を選ぶため。

#### 一方、下振れは明確に減らしている

「−20% 以下になった割合」（低いほど良い）:

```
 63日先  B  4.94% < A  6.52% < C  7.16%   ○
126日先  B  8.76% < A 11.36% < C 13.32%   ○
250日先  B 13.81% < A 16.77% < C 19.60%   ○
```

3つの保有期間すべてで **B < A < C**。5%点も同じ順序
（6ヶ月で B −24.85% / A −29.35% / C −31.87%）。

頑健性:
- **年ごとに見て、診断B が「B以外」より下振れが少なかったのは 9/10 年**
  （外れたのは2019年のみ、差 +0.4pt）
- **2020年（コロナ）を除いても順序はそのまま**。1回の暴落で説明されていない

#### 診断C は「厳禁」として機能している

平均リターンは高い（1年で +8.26%、A より上）が、**下振れは全期間・全保有
期間で最悪**。値幅が大きいだけで、避ける対象としては正しい。

#### つまり

**このシステムは「儲けを増やす道具」ではなく「エントリーの失敗を減らす
道具」である。** 仕様書 A-1 の目的（「エントリータイミングのミスを完全に
排除する」）とは一致しているが、**リターンが上がることを期待して使うと外す。**

#### 合否をリターンで測ってはいけない

最初はリターンの順序（B > A > C）を合格条件にしていた。それで測ると
3ヶ月と1年で不合格になる ── A と C の順序が入れ替わるからである。
診断C は平均リターンが高いので、リターンで測ると「厳禁のはずの C が良い」
と出て判定が逆になる。

仕様書が言っているのはミスの排除であって、リターンの最大化ではない。
`BacktestResult.downside()` が合否を持ち、`return_note()` がリターンを
参考値として出す。**リターンの出力は消さない** ── 消すと「下振れで合格
＝儲かる」と読まれる。

### C.10 投資部門別情報のエンドポイント（2026-08 に確定）

公式仕様（jpx-jquants.com/ja/spec/eq-investor-types）より。

```
GET /v2/equities/investor-types
  section  市場名（TSEPrime 等）。省略時は全市場
  from/to  公表日の範囲。YYYYMMDD でも YYYY-MM-DD でも可
  pagination_key  続きを取る
```

**v1 の `/markets/trades_spec` は 2026-06-01 に廃止済み。** 仕様書 A-3 が
名指ししている `/markets/trading_by_investor_type` も存在しない。
`/markets/` ではなく `/equities/` の下だった。

カラム:

```
共通  PubDate 公表日 / StDate 集計開始日 / EnDate 集計終了日 / Section 市場名
数値  主体プレフィックス × {Sell, Buy, Tot, Bal}
      Frgn 海外投資家 / Ind 個人 / TrstBnk 信託銀行 ほか全13主体
      例: FrgnBal（海外投資家_差引）
```

**単位は千円。** 売買代金ベースのみで、株数ベースは配信されない。
アダプタでは換算しない ── 勝手に1000倍すると、実際は円だった場合に
黙って別の答えになる。

#### 候補表の当たり外れ

最初に「ありそうな名前」で書いた候補表は3つ外していた。公式仕様を
もらって直したあと、2026-08-27 に実データ（2,380行）で突き合わせ、
現在の表が実物と一致していることを確認した。

```
最初の候補    公式仕様で直した   実データ   結果
EndDate       EnDate             EnDate     ✗ → ○（d が1つ多かった）
IndivBal      IndBal             IndBal     ✗ → ○
TrstBkBal     TrstBnkBal         TrstBnkBal ✗ → ○
FrgnBal       FrgnBal            FrgnBal    ○（偶然）
```

**Frgn だけ当たっていたのが危なかった。** 「Foreign の行がある」という
検査は素通りしてしまう。3主体すべてが揃わなければ例外にするようにした
（この API は毎回13主体すべてを返すので、欠けるのは候補表の誤り）。

#### 過誤訂正の重複排除

2023-04-03 以降に公表された訂正は、訂正前と訂正後の**両方**が配信される。
`(Section, StDate, EnDate)` が同じで `PubDate` が違う行が並ぶ。
落とさないと同じ週が2回数えられ、連続買い越しの判定が狂う。例外は出ない。

`drop_revised_rows()` が `PubDate` 最大のものだけ残す。

**生の置き場（parquet）には両方を残す**（年ファイルの重複判定の鍵に
`PubDate` を含めている）。どちらを採るかは読む側の判断で、保存の時点で
捨てると「訂正前は何だったか」を追えなくなる。

#### Date は集計週。公表日は別の列に持つ（当初の設計は誤りだった）

最初は「公表日が来ているのだから、週末＋推定ラグより正確」と考えて
`PubDate` を `Date` に入れていた。**これは誤り。** 実データで壊れた。

過誤訂正があると、訂正後の複数週が**同じ日にまとめて再公表される**。

```
StDate      EnDate      PubDate     FrgnBal
2024-08-19  2024-08-23  2024-09-10  -398,888,953
2024-08-26  2024-08-30  2024-09-10  -245,126,267
```

公表日で行を識別すると、この2週が1行に潰れる。連続買い越しの週数が
1週ぶん少なく数えられるが、例外は出ない。

「どの週の需給か」と「いつ読めるようになったか」は別の軸なので、
1つの列に畳んではいけなかった。いまは

- `Date` … 常に集計週（`EnDate`）。行の識別子
- `AvailableFrom` … その週が読めるようになった日（`PubDate`）

の2列で持つ。ゲートは `AvailableFrom` で公表済みかを判定し、それが
無い行だけ `Date + flow_publication_lag_days` で見積もる。

**これは精度の問題でもある。** 実測の公表ラグは6〜18日ばらついていて、
一律6日と見積もると521週のうち133週（25%）で、まだ公表されていない
数字を読んだことになっていた。

```
公表ラグ  6日 388週 / 7日 95週 / 8日 6週 / 9日 3週 / 10日 8週
          11日 13週 / 12日 6週 / 14日 1週 / 18日 1週
```

#### 市場区分 ── TokyoNagoya を採る

公式仕様が「対応付け方針を明示すること」を求めている箇所。
実測した `Section` の値は8つあった。

```
TokyoNagoya   2016-08-26 〜 2026-08-21   東証+名証の全体。通しで切れない
TSE1st        2016-08-26 〜 2022-04-01 ┐
TSE2nd        2016-08-26 〜 2022-04-01 │ 旧区分。2022-04-04 の
TSEMothers    2016-08-26 〜 2022-04-01 │ 市場区分見直しで終了
TSEJASDAQ     2016-08-26 〜 2022-04-01 ┘
TSEPrime      2022-04-08 〜 2026-08-21 ┐
TSEStandard   2022-04-08 〜 2026-08-21 │ 新区分
TSEGrowth     2022-04-08 〜 2026-08-21 ┘
```

**方針: `MARKET_ALL_JP = "TokyoNagoya"` を既定とする。**

理由は、10年を通して切れないのがこれだけだから。旧区分を選ぶと
2022-04 で系列が終わり、そこから先は「海外投資家の買い越しが
確認できない」＝買い推奨が永久に0件になる。例外は出ない。
新区分を選べば 2022年より前が空になり、バックテストが6年ぶん痩せる。
旧→新を継ぎ合わせる案もあるが、市場区分見直しは銘柄をまとめて
振り替えているので、継ぎ目で母集団が変わる。

**承知している欠点:** `TokyoNagoya` は名証を含むぶん、東証だけの
合計とは1%ほどずれる（2019-01-11 週で 1.4%）。Layer 1/3 の銘柄集合は
東証の日足なので、フローの母集団とは厳密には一致しない。
セクター選別に使うのは符号と連続性だけなので、この差は効かない。

市場が2つ以上あって `market=` の指定が無ければ例外にする ──
合算すべきか1つを採るべきかは仕様に無いので、勝手に決めない。

#### レコード不在 ≠ ゼロ

未集計・非開示の可能性があるので0埋めしない。フローが足りなければ
ゲートは閉じたままにする（Fail-Safe）。

#### 副産物: PAGINATION_KEY が確定した

長らく「どの応答にもトークンが現れず名前を確認できていない」（README）
ままだったが、公式仕様が `pagination_key` と明記している。
`jquants_fetch.py` の既定値と一致していた。

### C.8 まだやっていないこと

- ~~**投資部門別情報の取得口**~~ 2026-08-27 に繋がった。
  `/v2/equities/investor-types` から10年ぶん（2,380行、2016-08-26 〜
  2026-08-21）を取得済み。`raw/investor_type/` に置いてあり、
  `screen` も `backtest` も自動で読む。`--flow <CSV>` で外から
  渡す道も残してある。詳細は C.10。
- **プロキシモデル**（ロジック②の「日次のTOPIX騰落や為替動向から
  海外勢の動きを推計する」）。仕様書自身が「導入も検討する」と
  書いており必須ではない。為替データも今のところ取得していない。
- **診断C の「下抜けた直後」**。実装は「POC より下にいる」で、
  いつ抜けたかは見ていない。厳禁リストとしては、下にいる限り
  避け続けるほうが安全側なので、そのままにしてある。
