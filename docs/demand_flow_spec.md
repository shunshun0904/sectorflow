# Specification-Driven Development (SDD) Spec: 需給フロー投資システム

> 受領した仕様書の原文（§1〜§5）と、実装側の注記（§6）。
> 実装は `python/demand_flow.py`、検査は `test/test_demand_flow.py`。
>
> §1〜§5 は受け取ったまま。変えていない。
> 実装時に分かった食い違いは §6 に分けて書いてある。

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

## 6. 実装側の注記

ここから下は仕様書ではない。実装するときに分かったことと、
仕様書に書かれていなかったので決めたことの記録である。

### 6.1 §2.1 のフィールド名は実 API と一致しない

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
できないので、市場全体のゲートとして使っている（§6.3）。
なお、このリポジトリには取得口がまだ無い ── `jquants_fetch.py` の
`ENDPOINTS` に候補すら入っていない。`filter_top_sectors` は DataFrame を
受け取る形なので単体では動くが、実データで通すには先に probe が要る。

### 6.2 公表ラグ（仕様書に記述が無い）

信用取引週末残高は金曜時点の残高で、公表は翌週水曜（3営業日後）。
金曜の日付でそのまま結合すると、月曜の判断に水曜公表の数字を使う
ことになり、バックテストだけが儲かる。

既定では公表日まで遅らせる（`publication_lag_days=5`）。実データでの
確認 ── 2026-08-14（金）の残高は 08-19（水）から使われ、それまでは
08-07 の残高が据え置かれる（LOCF、§1 の error_handling どおり）。

`publication_lag_days=0` を渡せば仕様書の字面どおりになる。

### 6.3 §3.1 `filter_top_sectors` には数式が無い

順位付けの向きも、フローの使い方も、閾値も書かれていない。
決めたことは `TopSectorConfig` の既定値としてまとめてあり、
すべて引数で変えられる。

- **昇順**（ストレスが小さいほど上位）。`MarginPressure` は
  買い残 − 売り残 なので、大きい＝買い残が厚い＝戻り売り圧力が重い。
  §3.2 の診断Bも「信用買い残が減っている（需給が軽い）」ときに買いと
  しているので、小さいほど良い。
- **海外投資家が売り越しなら空リスト**を返す（市場全体のゲート）。
- **フローが未公表・不在なら空リスト**（§1 の Fail-Safe に倒す）。

これらは仕様の解釈であって仕様ではない。

### 6.4 §3.2 の3条件は全体を覆っていない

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

### 6.5 `margin_buy_trend` は傾きではなく水準

§4 は「過去1年間のボトム20%以下に減少している」と書いており、
これは水準の分位であって傾きではない。`classify_margin_trend` は
§4 の字面どおり分位で判定するので、先週より増えていても直近が
下位20%にあれば `'DECREASING'` になる。名前と中身が食い違っている
ことだけ承知しておくこと。

### 6.6 価格帯の境界は `bin_size` の倍数に固定

データの最小値から刻むと、1日足すだけで全部の境界が動いて POC が
別の帯に移る。同じ銘柄を毎日診断するのに、昨日と今日で帯が違っては
使えない。`floor(price / bin_size) * bin_size` で絶対的な格子に
貼り付けてある。§4 の POC が [2000, 2100] ちょうどになるのも、
`bin_size=100` の格子だからである。
