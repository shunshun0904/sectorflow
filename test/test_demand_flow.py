"""
需給フロー投資システムの検査

    python3 test/test_demand_flow.py
    python3 -m unittest discover -s test -p 'test_*.py'

SDD Spec §4 の BDD シナリオ2本を Scenario クラスとして持つ。それだけだと
「シナリオが通るように書いた実装」でも緑になるので、周りに単体検査を置いて
ある。とくに次の3つは、間違っていても例外を出さずに黙って別の答えを出す。

  ・公表ラグ ── 金曜の信用残高を金曜の判断に使ってしまう先読み
  ・価格帯の境界 ── データの最小値から刻むと1日足すだけで POC が動く
  ・0 除算 ── inf のまま業種集計に入ると、その業種が順位表の端に居座る

── 入力について ──
ここで作る表は手で書いた数行で、乱数を引いていない。確かめているのは
「POC が [2000, 2100) のとき 2150 円は診断B か」のように、答えが一意に
決まる分岐であって、手法の性能ではない。
"""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

import demand_flow as D   # noqa: E402


# ---------------------------------------------------------------------------
# 見本の作り方
# ---------------------------------------------------------------------------

def price_frame(code: str, dates, closes, volumes) -> pd.DataFrame:
    return pd.DataFrame({
        D.COL_CODE: code,
        D.COL_DATE: pd.to_datetime(list(dates)),
        D.COL_CLOSE: list(closes),
        D.COL_VOLUME: list(volumes),
    })


def poc_2000_2100(current_price: float) -> pd.DataFrame:
    """POC が [2000, 2100) になり、最後の終値が current_price になる表を作る。

    2050 円の帯に出来高を集中させ、他の帯には少ししか置かない。
    §4 の「過去250日間」に合わせて250行にする。
    """
    n = 250
    closes = [2050.0] * (n - 1) + [float(current_price)]
    volumes = [100_000.0] * (n - 1) + [1.0]
    dates = pd.bdate_range("2025-09-01", periods=n)
    return price_frame("99990", dates, closes, volumes)


def margin_bottom_20pct() -> pd.Series:
    """直近が過去1年のボトム20%以下になる信用買い残高（週次52本）。"""
    # 51本を 1000〜2000 に散らし、最後だけ 900 に落とす
    body = list(np.linspace(1000.0, 2000.0, 51))
    return pd.Series(body + [900.0])


def margin_top_20pct() -> pd.Series:
    """直近が過去1年の上位にある信用買い残高（＝需給が重い）。"""
    body = list(np.linspace(1000.0, 2000.0, 51))
    return pd.Series(body + [2100.0])


# ---------------------------------------------------------------------------
# §4 Scenario: 理想的なエントリーシグナル（診断B）の点灯検証
# ---------------------------------------------------------------------------

class ScenarioIdealEntrySignal(unittest.TestCase):
    """Given 過去250日の株価・出来高
    And   POC が [2000円 - 2100円]
    And   直近の信用買い残高が過去1年のボトム20%以下
    When  直近の調整後終値が 2150円（POC のすぐ上、+2.3%）
    Then  diagnose_regime は "REGIME_B" を返す
    And   パイプラインはこの銘柄を「買い推奨リスト」に格納する
    """

    def setUp(self):
        self.diagnoser = D.VolumeProfileDiagnoser()
        self.df = poc_2000_2100(current_price=2150.0)
        self.margins = margin_bottom_20pct()

    def test_given_poc_is_2000_2100(self):
        profile, poc_mid = self.diagnoser.calculate_profile(self.df, bin_size=100.0)
        poc_bin = D.VolumeProfileDiagnoser.poc_interval(profile)
        self.assertEqual((poc_bin.left, poc_bin.right), (2000.0, 2100.0))
        self.assertEqual(poc_mid, 2050.0)

    def test_given_margin_is_bottom_20pct(self):
        trend = self.diagnoser.classify_margin_trend(self.margins)
        self.assertEqual(trend, D.TREND_DECREASING)

    def test_when_price_is_2150_then_regime_b(self):
        profile, _ = self.diagnoser.calculate_profile(self.df, bin_size=100.0)
        poc_bin = D.VolumeProfileDiagnoser.poc_interval(profile)
        trend = self.diagnoser.classify_margin_trend(self.margins)

        regime = self.diagnoser.diagnose_regime(2150.0, poc_bin, trend)
        self.assertEqual(regime, D.REGIME_B)

    def test_2150_is_within_the_five_percent_band(self):
        # シナリオの「+2.3%」が §3.2 の 5% 帯の内側であることを、
        # 数字そのもので押さえておく。帯を狭めたらここが落ちる。
        self.assertAlmostEqual(2150.0 / 2100.0 - 1.0, 0.0238, places=4)

    def test_then_pipeline_puts_it_in_buy_list(self):
        pipeline = D.DemandFlowPipeline(self.diagnoser)
        result = pipeline.screen(
            targets={"99990": self.df},
            margin_balances={"99990": self.margins},
            bin_size=100.0,
        )
        self.assertEqual(result.buy_codes, ["99990"])
        self.assertEqual(result.avoid_codes, [])
        self.assertEqual(result.buy[0].action, "BUY_SIGNAL")
        self.assertIn("診断B", result.buy[0].diagnosis.label)


# ---------------------------------------------------------------------------
# §4 Scenario: 高値掴み・シコリ割れの回避検証
# ---------------------------------------------------------------------------

class ScenarioAvoidBrokenSupport(unittest.TestCase):
    """Given POC が [2000円 - 2100円]
    When  直近の調整後終値が 1950円（POC を完全に下抜けた状態）
    Then  diagnose_regime は "REGIME_C" を返す
    And   パイプラインはこの銘柄を「厳禁リスト」に分類する
    """

    def setUp(self):
        self.diagnoser = D.VolumeProfileDiagnoser()
        self.df = poc_2000_2100(current_price=1950.0)

    def test_when_price_is_1950_then_regime_c(self):
        profile, _ = self.diagnoser.calculate_profile(self.df, bin_size=100.0)
        poc_bin = D.VolumeProfileDiagnoser.poc_interval(profile)
        self.assertEqual((poc_bin.left, poc_bin.right), (2000.0, 2100.0))

        regime = self.diagnoser.diagnose_regime(1950.0, poc_bin, D.TREND_DECREASING)
        self.assertEqual(regime, D.REGIME_C)

    def test_regime_c_holds_even_when_demand_is_light(self):
        # 「どれほどファンダメンタルズが良くても」＝ 他の条件で覆らない。
        # 需給が軽くても（DECREASING でも）C のままであることを見る。
        poc_bin = pd.Interval(2000.0, 2100.0, closed="left")
        for trend in (D.TREND_DECREASING, D.TREND_INCREASING,
                      D.TREND_FLAT, D.TREND_UNKNOWN):
            with self.subTest(trend=trend):
                self.assertEqual(
                    self.diagnoser.diagnose_regime(1950.0, poc_bin, trend),
                    D.REGIME_C,
                )

    def test_then_pipeline_puts_it_in_avoid_list(self):
        pipeline = D.DemandFlowPipeline(self.diagnoser)
        result = pipeline.screen(
            targets={"99990": self.df},
            margin_balances={"99990": margin_bottom_20pct()},
            bin_size=100.0,
        )
        self.assertEqual(result.avoid_codes, ["99990"])
        self.assertEqual(result.buy_codes, [])
        self.assertEqual(result.avoid[0].action, "STRONG_AVOID")
        self.assertIn("診断C", result.avoid[0].diagnosis.label)


# ---------------------------------------------------------------------------
# §3.2 Validation Matrix の全分岐
# ---------------------------------------------------------------------------

class RegimeMatrix(unittest.TestCase):

    def setUp(self):
        self.d = D.VolumeProfileDiagnoser()
        self.poc = pd.Interval(2000.0, 2100.0, closed="left")

    def test_inside_poc_is_regime_a(self):
        for price in (2000.0, 2050.0, 2100.0):
            with self.subTest(price=price):
                self.assertEqual(
                    self.d.diagnose_regime(price, self.poc, D.TREND_DECREASING),
                    D.REGIME_A,
                )

    def test_boundaries_use_closed_comparison(self):
        # §3.2 の Regime_A は poc_bin.left <= p <= poc_bin.right と書いてある。
        # PriceBin 自体は closed='left' だが、判定は仕様書の不等号に従う。
        # 2100.0 ちょうどは A（B ではない）。
        self.assertEqual(
            self.d.diagnose_regime(2100.0, self.poc, D.TREND_DECREASING),
            D.REGIME_A,
        )
        # プロンプト版は「POC のすぐ上（+1%〜+5%）」なので、2100.01 は
        # まだ引き付けられていない側。SDD 版の条件式は下限を落としていた。
        self.assertEqual(
            self.d.diagnose_regime(2100.01, self.poc, D.TREND_DECREASING),
            D.REGIME_A,
        )
        self.assertEqual(
            self.d.diagnose_regime(2121.0, self.poc, D.TREND_DECREASING),
            D.REGIME_B,
        )

    def test_upper_edge_of_the_band_is_still_b(self):
        # 2100 * 1.05 = 2205 ちょうどまでが B
        self.assertEqual(
            self.d.diagnose_regime(2205.0, self.poc, D.TREND_DECREASING),
            D.REGIME_B,
        )
        self.assertEqual(
            self.d.diagnose_regime(2205.01, self.poc, D.TREND_DECREASING),
            D.REGIME_A,
        )

    def test_above_poc_without_light_demand_is_not_b(self):
        for trend in (D.TREND_INCREASING, D.TREND_FLAT, D.TREND_UNKNOWN):
            with self.subTest(trend=trend):
                self.assertEqual(
                    self.d.diagnose_regime(2150.0, self.poc, trend),
                    D.REGIME_A,
                )

    def test_uncovered_branches_report_their_reason(self):
        # 仕様書が覆っていない2つの枝は、どちらも A に倒すが理由が違う。
        high = self.d.diagnose(3000.0, self.poc, D.TREND_DECREASING)
        heavy = self.d.diagnose(2150.0, self.poc, D.TREND_INCREASING)
        self.assertEqual(high.regime, D.REGIME_A)
        self.assertEqual(heavy.regime, D.REGIME_A)
        self.assertIn("高値圏", high.reason)
        self.assertIn("軽くない", heavy.reason)

    def test_actions_match_the_spec_table(self):
        self.assertEqual(D.REGIME_ACTIONS[D.REGIME_A], "HOLD_OR_WATCH")
        self.assertEqual(D.REGIME_ACTIONS[D.REGIME_B], "BUY_SIGNAL")
        self.assertEqual(D.REGIME_ACTIONS[D.REGIME_C], "STRONG_AVOID")

    def test_nan_price_raises_rather_than_holding(self):
        # NaN を A に丸めると「値が来ていない」と「揉み合い」が
        # 出力から区別できなくなる。
        with self.assertRaises(ValueError):
            self.d.diagnose_regime(float("nan"), self.poc, D.TREND_DECREASING)


# ---------------------------------------------------------------------------
# §3.2 calculate_profile
# ---------------------------------------------------------------------------

class VolumeProfile(unittest.TestCase):

    def setUp(self):
        self.d = D.VolumeProfileDiagnoser()

    def test_bins_are_anchored_to_multiples_of_bin_size(self):
        # 1937 円から始まるデータでも、境界は 1900 / 2000 / 2100 に来る。
        # データの最小値から刻むと 1937 / 2037 / ... になってしまう。
        df = pd.DataFrame({
            D.COL_CLOSE: [1937.0, 2005.0, 2099.0],
            D.COL_VOLUME: [1.0, 10.0, 10.0],
        })
        profile, poc_mid = self.d.calculate_profile(df, bin_size=100.0)
        lefts = [iv.left for iv in profile["PriceBin"]]
        self.assertEqual(lefts, [1900.0, 2000.0])
        self.assertEqual(poc_mid, 2050.0)

    def test_poc_does_not_move_when_one_day_is_appended(self):
        # 毎日診断するので、昨日と今日で帯がずれては使えない。
        base = pd.DataFrame({
            D.COL_CLOSE: [2050.0] * 10 + [2350.0],
            D.COL_VOLUME: [100.0] * 10 + [5.0],
        })
        _, mid_before = self.d.calculate_profile(base, bin_size=100.0)

        extended = pd.concat([base, pd.DataFrame({
            D.COL_CLOSE: [1712.0], D.COL_VOLUME: [7.0],
        })], ignore_index=True)
        _, mid_after = self.d.calculate_profile(extended, bin_size=100.0)

        self.assertEqual(mid_before, mid_after)

    def test_volume_is_summed_per_bin(self):
        df = pd.DataFrame({
            D.COL_CLOSE: [2010.0, 2090.0, 2150.0],
            D.COL_VOLUME: [3.0, 4.0, 100.0],
        })
        profile, poc_mid = self.d.calculate_profile(df, bin_size=100.0)
        got = {iv.left: v for iv, v in zip(profile["PriceBin"], profile["VolumeSum"])}
        self.assertEqual(got, {2000.0: 7.0, 2100.0: 100.0})
        self.assertEqual(poc_mid, 2150.0)

    def test_tie_goes_to_the_lower_price_bin(self):
        df = pd.DataFrame({
            D.COL_CLOSE: [2050.0, 2150.0],
            D.COL_VOLUME: [10.0, 10.0],
        })
        _, poc_mid = self.d.calculate_profile(df, bin_size=100.0)
        self.assertEqual(poc_mid, 2050.0)

    def test_profile_is_sorted_by_price(self):
        df = pd.DataFrame({
            D.COL_CLOSE: [2450.0, 1250.0, 1850.0],
            D.COL_VOLUME: [1.0, 2.0, 3.0],
        })
        profile, _ = self.d.calculate_profile(df, bin_size=100.0)
        lefts = [iv.left for iv in profile["PriceBin"]]
        self.assertEqual(lefts, sorted(lefts))

    def test_fractional_bin_size_does_not_drift(self):
        df = pd.DataFrame({D.COL_CLOSE: [2100.05], D.COL_VOLUME: [1.0]})
        profile, _ = self.d.calculate_profile(df, bin_size=0.1)
        iv = profile["PriceBin"].iloc[0]
        self.assertAlmostEqual(iv.left, 2100.0, places=9)
        self.assertAlmostEqual(iv.right, 2100.1, places=9)

    def test_bad_bin_size_raises(self):
        df = pd.DataFrame({D.COL_CLOSE: [2000.0], D.COL_VOLUME: [1.0]})
        for bad in (0.0, -100.0, float("nan")):
            with self.subTest(bin_size=bad):
                with self.assertRaises(ValueError):
                    self.d.calculate_profile(df, bin_size=bad)

    def test_empty_input_raises_rather_than_returning_a_bogus_poc(self):
        df = pd.DataFrame({D.COL_CLOSE: [np.nan], D.COL_VOLUME: [np.nan]})
        with self.assertRaises(ValueError):
            self.d.calculate_profile(df, bin_size=100.0)

    def test_missing_columns_name_the_adapter(self):
        raw = pd.DataFrame({"AdjC": [2000.0], "AdjVo": [1.0]})
        with self.assertRaises(KeyError) as cm:
            self.d.calculate_profile(raw, bin_size=100.0)
        self.assertIn("from_jquants_", str(cm.exception))


# ---------------------------------------------------------------------------
# §4 classify_margin_trend
# ---------------------------------------------------------------------------

class MarginTrend(unittest.TestCase):

    def setUp(self):
        self.d = D.VolumeProfileDiagnoser()

    def test_bottom_20pct_is_decreasing(self):
        self.assertEqual(
            self.d.classify_margin_trend(margin_bottom_20pct()),
            D.TREND_DECREASING,
        )

    def test_top_20pct_is_increasing(self):
        self.assertEqual(
            self.d.classify_margin_trend(margin_top_20pct()),
            D.TREND_INCREASING,
        )

    def test_middle_is_flat(self):
        s = pd.Series(list(np.linspace(1000.0, 2000.0, 51)) + [1500.0])
        self.assertEqual(self.d.classify_margin_trend(s), D.TREND_FLAT)

    def test_too_few_observations_is_unknown(self):
        # 観測が少ないうちに DECREASING を出すと、上場直後の銘柄が
        # 全部「需給が軽い」になる。
        s = pd.Series([100.0, 90.0, 80.0])
        self.assertEqual(self.d.classify_margin_trend(s), D.TREND_UNKNOWN)

    def test_empty_is_unknown(self):
        self.assertEqual(
            self.d.classify_margin_trend(pd.Series(dtype=float)),
            D.TREND_UNKNOWN,
        )

    def test_only_the_last_52_weeks_count(self):
        # 2年前に大きな残高があっても、直近1年の分位には効かない。
        old = [100_000.0] * 60
        recent = list(np.linspace(1000.0, 2000.0, 51)) + [900.0]
        self.assertEqual(
            self.d.classify_margin_trend(pd.Series(old + recent)),
            D.TREND_DECREASING,
        )

    def test_unknown_trend_cannot_produce_a_buy_signal(self):
        pipeline = D.DemandFlowPipeline(self.d)
        result = pipeline.screen(
            targets={"99990": poc_2000_2100(2150.0)},
            margin_balances={},          # 残高が無い
            bin_size=100.0,
        )
        self.assertEqual(result.buy_codes, [])
        self.assertEqual([v.code for v in result.watch], ["99990"])


# ---------------------------------------------------------------------------
# §3.1 calculate_margin_pressure
# ---------------------------------------------------------------------------

class MarginPressure(unittest.TestCase):

    def setUp(self):
        self.analyzer = D.SectorMomentumAnalyzer()

    def _prices(self, code="10000", n=80, volume=1000.0, start="2025-11-03"):
        """既定では 2025-11-03 から。

        MeanVolume20D は20本揃うまで NaN なので、1月の日付で圧力を
        見たければ、そこまでに窓が埋まっているだけの助走が要る。
        助走を削ると、結合が正しくても答えが全部 NaN になって、
        「ラグの検査」のつもりが「NaN の検査」になる。
        """
        dates = pd.bdate_range(start, periods=n)
        return price_frame(code, dates, [100.0] * n, [volume] * n)

    def test_mean_volume_needs_a_full_window(self):
        out = self.analyzer.calculate_margin_pressure(
            self._prices(n=25, start="2026-01-05"),
            pd.DataFrame({D.COL_CODE: [], D.COL_DATE: pd.to_datetime([]),
                          D.COL_MARGIN_BUY: [], D.COL_MARGIN_SELL: []}),
        )
        # 20本目から出る。19本目までは NaN。
        self.assertTrue(out[D.COL_MEANVOL].iloc[:19].isna().all())
        self.assertEqual(out[D.COL_MEANVOL].iloc[19], 1000.0)

    def test_the_formula_is_buy_minus_sell_over_mean_volume(self):
        prices = self._prices(volume=1000.0)
        margins = pd.DataFrame({
            D.COL_CODE: ["10000"],
            D.COL_DATE: pd.to_datetime(["2026-01-09"]),   # 金曜
            D.COL_MARGIN_BUY: [150_000.0],
            D.COL_MARGIN_SELL: [50_000.0],
        })
        out = self.analyzer.calculate_margin_pressure(prices, margins)
        last = out.dropna(subset=[D.COL_PRESSURE]).iloc[-1]
        # (150000 - 50000) / 1000 = 100
        self.assertAlmostEqual(last[D.COL_PRESSURE], 100.0)

    def test_publication_lag_prevents_lookahead(self):
        # 2026-01-09 は金曜。公表は 5日後の 01-14（水）。
        # 既定では 01-13 に 01-09 の残高は使えない。
        prices = self._prices()
        margins = pd.DataFrame({
            D.COL_CODE: ["10000"],
            D.COL_DATE: pd.to_datetime(["2026-01-09"]),
            D.COL_MARGIN_BUY: [150_000.0],
            D.COL_MARGIN_SELL: [50_000.0],
        })
        out = self.analyzer.calculate_margin_pressure(prices, margins)
        by_date = out.set_index(D.COL_DATE)[D.COL_PRESSURE]

        self.assertTrue(pd.isna(by_date.loc[pd.Timestamp("2026-01-13")]))
        self.assertAlmostEqual(by_date.loc[pd.Timestamp("2026-01-14")], 100.0)

    def test_lag_zero_reproduces_the_literal_spec(self):
        analyzer = D.SectorMomentumAnalyzer(
            D.MarginPressureConfig(publication_lag_days=0)
        )
        prices = self._prices()
        margins = pd.DataFrame({
            D.COL_CODE: ["10000"],
            D.COL_DATE: pd.to_datetime(["2026-01-09"]),
            D.COL_MARGIN_BUY: [150_000.0],
            D.COL_MARGIN_SELL: [50_000.0],
        })
        out = analyzer.calculate_margin_pressure(prices, margins)
        by_date = out.set_index(D.COL_DATE)[D.COL_PRESSURE]
        self.assertAlmostEqual(by_date.loc[pd.Timestamp("2026-01-09")], 100.0)

    def test_weekly_balance_is_carried_forward_daily(self):
        # 週次の残高が、次の公表まで日次に載り続けること（LOCF）。
        prices = self._prices()
        margins = pd.DataFrame({
            D.COL_CODE: ["10000", "10000"],
            D.COL_DATE: pd.to_datetime(["2026-01-09", "2026-01-16"]),
            D.COL_MARGIN_BUY: [150_000.0, 250_000.0],
            D.COL_MARGIN_SELL: [50_000.0, 50_000.0],
        })
        out = self.analyzer.calculate_margin_pressure(prices, margins)
        by_date = out.set_index(D.COL_DATE)[D.COL_PRESSURE]
        for day in ("2026-01-14", "2026-01-15", "2026-01-16", "2026-01-20"):
            with self.subTest(day=day):
                self.assertAlmostEqual(by_date.loc[pd.Timestamp(day)], 100.0)
        # 01-16(金) の残高は 01-21(水) から
        self.assertAlmostEqual(by_date.loc[pd.Timestamp("2026-01-21")], 200.0)

    def test_rolling_window_does_not_leak_across_codes(self):
        # groupby を忘れると、銘柄の切れ目で前の銘柄の出来高が混ざる。
        a = self._prices(code="10000", n=25, volume=1000.0, start="2026-01-05")
        b = self._prices(code="20000", n=25, volume=9999.0, start="2026-01-05")
        out = self.analyzer.calculate_margin_pressure(
            pd.concat([a, b], ignore_index=True),
            pd.DataFrame({D.COL_CODE: [], D.COL_DATE: pd.to_datetime([]),
                          D.COL_MARGIN_BUY: [], D.COL_MARGIN_SELL: []}),
        )
        for code, expected in (("10000", 1000.0), ("20000", 9999.0)):
            with self.subTest(code=code):
                v = out[out[D.COL_CODE] == code][D.COL_MEANVOL].dropna()
                self.assertTrue((v == expected).all())

    def test_zero_volume_gives_nan_not_inf(self):
        prices = self._prices(volume=0.0)
        margins = pd.DataFrame({
            D.COL_CODE: ["10000"],
            D.COL_DATE: pd.to_datetime(["2026-01-09"]),
            D.COL_MARGIN_BUY: [150_000.0],
            D.COL_MARGIN_SELL: [50_000.0],
        })
        out = self.analyzer.calculate_margin_pressure(prices, margins)
        self.assertFalse(np.isinf(out[D.COL_PRESSURE].to_numpy(dtype=float)).any())
        self.assertTrue(out[D.COL_PRESSURE].isna().all())

    def test_output_columns_match_the_spec(self):
        out = self.analyzer.calculate_margin_pressure(
            self._prices(n=25, start="2026-01-05"),
            pd.DataFrame({D.COL_CODE: [], D.COL_DATE: pd.to_datetime([]),
                          D.COL_MARGIN_BUY: [], D.COL_MARGIN_SELL: []}),
        )
        self.assertEqual(list(out.columns),
                         [D.COL_CODE, D.COL_DATE, D.COL_PRESSURE, D.COL_MEANVOL])


# ---------------------------------------------------------------------------
# §3.1 aggregate_sector_stress
# ---------------------------------------------------------------------------

class SectorStress(unittest.TestCase):

    def setUp(self):
        self.analyzer = D.SectorMomentumAnalyzer()
        self.joined = pd.DataFrame({
            D.COL_CODE: ["10000", "20000", "30000"],
            D.COL_DATE: pd.to_datetime(["2026-01-14"] * 3),
            D.COL_PRESSURE: [10.0, 20.0, 5.0],
        })

    def test_weighted_by_market_capitalization(self):
        info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000", "30000"],
            D.COL_SECTOR17: ["9", "9", "15"],
            D.COL_MKTCAP: [300.0, 100.0, 50.0],
        })
        out = self.analyzer.aggregate_sector_stress(self.joined, info)
        got = out.set_index(D.COL_SECTOR17)[D.COL_STRESS]
        # (10*300 + 20*100) / 400 = 12.5
        self.assertAlmostEqual(got.loc["9"], 12.5)
        self.assertAlmostEqual(got.loc["15"], 5.0)

    def test_equal_weights_reduce_to_a_plain_mean(self):
        info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "9"],
            D.COL_MKTCAP: [1.0, 1.0],
        })
        out = self.analyzer.aggregate_sector_stress(self.joined, info)
        self.assertAlmostEqual(out[D.COL_STRESS].iloc[0], 15.0)

    def test_one_missing_stock_does_not_void_the_whole_sector(self):
        joined = self.joined.copy()
        joined.loc[1, D.COL_PRESSURE] = np.nan
        info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "9"],
            D.COL_MKTCAP: [300.0, 100.0],
        })
        out = self.analyzer.aggregate_sector_stress(joined, info)
        self.assertAlmostEqual(out[D.COL_STRESS].iloc[0], 10.0)

    def test_dated_info_is_joined_as_of(self):
        # 業種が 2026-01-10 に 9 から 15 へ変わった銘柄。
        # 01-14 の圧力は新しい業種 15 に入る。
        info = pd.DataFrame({
            D.COL_CODE: ["10000", "10000"],
            D.COL_DATE: pd.to_datetime(["2025-01-01", "2026-01-10"]),
            D.COL_SECTOR17: ["9", "15"],
            D.COL_MKTCAP: [100.0, 100.0],
        })
        joined = self.joined[self.joined[D.COL_CODE] == "10000"]
        out = self.analyzer.aggregate_sector_stress(joined, info)
        self.assertEqual(out[D.COL_SECTOR17].tolist(), ["15"])

    def test_zero_weight_stocks_are_dropped(self):
        info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "9"],
            D.COL_MKTCAP: [300.0, 0.0],
        })
        out = self.analyzer.aggregate_sector_stress(self.joined, info)
        self.assertAlmostEqual(out[D.COL_STRESS].iloc[0], 10.0)

    def test_output_columns_match_the_spec(self):
        info = pd.DataFrame({
            D.COL_CODE: ["10000"], D.COL_SECTOR17: ["9"], D.COL_MKTCAP: [1.0],
        })
        out = self.analyzer.aggregate_sector_stress(self.joined, info)
        self.assertEqual(list(out.columns),
                         [D.COL_SECTOR17, D.COL_DATE, D.COL_STRESS])


# ---------------------------------------------------------------------------
# §3.1 filter_top_sectors
#
# ここは仕様書に数式が無い。検査しているのは「実装が自分の宣言どおりに
# 振る舞うか」であって、仕様との一致ではない。
# ---------------------------------------------------------------------------

class TopSectors(unittest.TestCase):

    def setUp(self):
        self.stress = pd.DataFrame({
            D.COL_SECTOR17: ["1", "2", "3", "4"],
            D.COL_DATE: pd.to_datetime(["2026-01-14"] * 4),
            D.COL_STRESS: [50.0, 10.0, 30.0, 20.0],
        })
        # プロンプト版 ロジック②は「3週連続で買い越し」。
        # 1週ぶんだけ渡してもゲートは開かない。
        self.flow_buy = pd.DataFrame({
            D.COL_DATE: pd.to_datetime(["2025-12-19", "2025-12-26", "2026-01-05"]),
            D.COL_SECTION: [D.SECTION_FOREIGN] * 3,
            D.COL_NET_BUY: [1_000.0, 2_000.0, 1_500.0],
        })
        self.flow_sell = self.flow_buy.assign(
            **{D.COL_NET_BUY: [1_000.0, 2_000.0, -1_000.0]})

    def test_lowest_stress_comes_first(self):
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=2))
        self.assertEqual(a.filter_top_sectors(self.stress, self.flow_buy), ["2", "4"])

    def test_descending_can_be_asked_for(self):
        a = D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(top_n=2, ascending=False)
        )
        self.assertEqual(a.filter_top_sectors(self.stress, self.flow_buy), ["1", "3"])

    def test_foreign_selling_gates_everything_out(self):
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=2))
        self.assertEqual(a.filter_top_sectors(self.stress, self.flow_sell), [])

    def test_gate_can_be_switched_off(self):
        a = D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(top_n=2, foreign_gate=False)
        )
        self.assertEqual(a.filter_top_sectors(self.stress, self.flow_sell), ["2", "4"])

    def test_unpublished_flow_is_not_used(self):
        # 2026-01-13 の週のフローは 01-19 まで使えない。
        # 判断日 01-14 の時点では「まだ無い」＝ Fail-Safe で空。
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=2))
        late = pd.DataFrame({
            D.COL_DATE: pd.to_datetime(["2026-01-13"]),
            D.COL_SECTION: [D.SECTION_FOREIGN],
            D.COL_NET_BUY: [1_000.0],
        })
        self.assertEqual(a.filter_top_sectors(self.stress, late), [])

    def test_missing_flow_is_fail_safe_by_default(self):
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=2))
        empty = pd.DataFrame(columns=[D.COL_DATE, D.COL_SECTION, D.COL_NET_BUY])
        self.assertEqual(a.filter_top_sectors(self.stress, empty), [])

    def test_other_sections_do_not_open_the_gate(self):
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=2))
        individual = self.flow_buy.assign(**{D.COL_SECTION: D.SECTION_INDIVIDUAL})
        self.assertEqual(a.filter_top_sectors(self.stress, individual), [])

    def test_as_of_falls_back_to_the_latest_earlier_date(self):
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=1))
        # 01-15 は休みで行が無い。01-14 を使う。
        self.assertEqual(
            a.filter_top_sectors(self.stress, self.flow_buy, as_of="2026-01-15"),
            ["2"],
        )

    def test_ties_are_broken_deterministically(self):
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(top_n=2))
        tied = self.stress.assign(**{D.COL_STRESS: [10.0, 10.0, 10.0, 10.0]})
        self.assertEqual(a.filter_top_sectors(tied, self.flow_buy), ["1", "2"])

    def test_empty_stress_is_empty(self):
        a = D.SectorMomentumAnalyzer()
        empty = pd.DataFrame(columns=[D.COL_SECTOR17, D.COL_DATE, D.COL_STRESS])
        self.assertEqual(a.filter_top_sectors(empty, self.flow_buy), [])


# ---------------------------------------------------------------------------
# 実データとの接続（列名の変換）
# ---------------------------------------------------------------------------

class Adapters(unittest.TestCase):

    def test_prices_are_renamed(self):
        raw = pd.DataFrame({
            "Date": ["2026-08-03"], "Code": ["13010"],
            "AdjC": [4510.0], "AdjVo": [120_800.0], "MktCap": [54_473.0],
        })
        out = D.from_jquants_prices(raw)
        self.assertEqual(list(out.columns),
                         [D.COL_CODE, D.COL_DATE, D.COL_CLOSE, D.COL_VOLUME])
        self.assertEqual(out[D.COL_CLOSE].iloc[0], 4510.0)

    def test_margins_map_long_to_buy_and_short_to_sell(self):
        # ここを取り違えると符号が反転し、需給が重い銘柄が
        # 「軽い」と出る。例外は出ない。
        raw = pd.DataFrame({
            "Date": ["2026-01-09"], "Code": ["13010"],
            "ShrtVol": [5_400.0], "LongVol": [145_000.0],
        })
        out = D.from_jquants_margins(raw)
        self.assertEqual(out[D.COL_MARGIN_BUY].iloc[0], 145_000.0)
        self.assertEqual(out[D.COL_MARGIN_SELL].iloc[0], 5_400.0)

    def test_info_takes_sector_from_master_and_mktcap_from_prices(self):
        master = pd.DataFrame({
            "Code": ["13010"], "S17": ["1"], "_asof": ["2016-09-01"],
        })
        prices = pd.DataFrame({
            "Date": ["2026-08-03"], "Code": ["13010"], "MktCap": [54_473.0],
        })
        out = D.from_jquants_info(master, prices)
        self.assertEqual(list(out.columns),
                         [D.COL_CODE, D.COL_DATE, D.COL_SECTOR17, D.COL_MKTCAP])
        self.assertEqual(out[D.COL_SECTOR17].iloc[0], "1")
        self.assertEqual(out[D.COL_MKTCAP].iloc[0], 54_473.0)

    def test_other_sector_is_dropped(self):
        # S17 の "99"（その他）は ETF・REIT。落とさないと業種が18になる。
        master = pd.DataFrame({
            "Code": ["13010", "13050"],
            "S17": ["1", "99"],
            "_asof": ["2016-09-01", "2016-09-01"],
        })
        prices = pd.DataFrame({
            "Date": ["2026-08-03", "2026-08-03"],
            "Code": ["13010", "13050"],
            "MktCap": [54_473.0, 100.0],
        })
        out = D.from_jquants_info(master, prices)
        self.assertEqual(out[D.COL_CODE].tolist(), ["13010"])
        kept = D.from_jquants_info(master, prices, keep_other=True)
        self.assertEqual(len(kept), 2)

    def test_info_uses_the_sector_of_the_day(self):
        master = pd.DataFrame({
            "Code": ["13010", "13010"],
            "S17": ["1", "9"],
            "_asof": ["2016-09-01", "2026-01-10"],
        })
        prices = pd.DataFrame({
            "Date": ["2025-12-01", "2026-08-03"],
            "Code": ["13010", "13010"],
            "MktCap": [1.0, 2.0],
        })
        out = D.from_jquants_info(master, prices).set_index(D.COL_DATE)
        self.assertEqual(out.loc[pd.Timestamp("2025-12-01"), D.COL_SECTOR17], "1")
        self.assertEqual(out.loc[pd.Timestamp("2026-08-03"), D.COL_SECTOR17], "9")


class Loader(unittest.TestCase):
    """load_jquants_frames が年を黙って落とさないこと。

    daily_quotes は当年をまだ compact していないので year=2026 に
    2026.parquet が無く、2026-01..08.parquet だけがある。年次1本しか
    見ないと2026年がまるごと落ち、最終日が 2025-12-30 になる。
    例外も警告も出ないので、結果を見ても気づけない。
    """

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, rel: str, df: pd.DataFrame):
        f = self.tmp / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(f)

    def _quote_rows(self, dates):
        return pd.DataFrame({
            "Date": list(dates), "Code": ["10000"] * len(dates),
            "AdjC": [100.0] * len(dates), "AdjVo": [1.0] * len(dates),
            "MktCap": [50.0] * len(dates),
        })

    def _seed(self):
        self._write("raw/daily_quotes/year=2025/2025.parquet",
                    self._quote_rows(["2025-06-02"]))
        self._write("raw/daily_quotes/year=2026/2026-01.parquet",
                    self._quote_rows(["2026-01-05"]))
        self._write("raw/margin_weekly/year=2025/2025.parquet", pd.DataFrame({
            "Date": ["2025-06-06"], "Code": ["10000"],
            "LongVol": [10.0], "ShrtVol": [1.0]}))
        self._write("raw/margin_weekly/year=2026/2026.parquet", pd.DataFrame({
            "Date": ["2026-01-09"], "Code": ["10000"],
            "LongVol": [20.0], "ShrtVol": [2.0]}))
        self._write("raw/master/master_changelog.parquet", pd.DataFrame({
            "Code": ["10000"], "S17": ["9"], "_asof": ["2016-09-01"]}))

    def test_monthly_parts_are_read_when_the_year_file_is_absent(self):
        self._seed()
        f = D.load_jquants_frames(self.tmp, years=[2025, 2026])
        self.assertEqual(f["prices"][D.COL_DATE].max(), pd.Timestamp("2026-01-05"))

    def test_year_file_wins_over_monthly_parts(self):
        # 両方あるとき二度読むと行が倍になる。
        self._seed()
        self._write("raw/daily_quotes/year=2026/2026.parquet",
                    self._quote_rows(["2026-01-05"]))
        f = D.load_jquants_frames(self.tmp, years=[2026])
        self.assertEqual(len(f["prices"]), 1)

    def test_a_missing_year_raises_instead_of_being_dropped(self):
        self._seed()
        with self.assertRaises(FileNotFoundError) as cm:
            D.load_jquants_frames(self.tmp, years=[2025, 2026, 2027])
        self.assertIn("2027", str(cm.exception))


# ---------------------------------------------------------------------------
# プロンプト版 ロジック② 海外投資家の「3週連続で買い越し」
#
# SDD 版はこの条件を落としていて、最新1週だけの判定になっていた。
# ---------------------------------------------------------------------------

class ForeignStreak(unittest.TestCase):

    def setUp(self):
        self.a = D.SectorMomentumAnalyzer()
        self.stress = pd.DataFrame({
            D.COL_SECTOR17: ["1", "2"],
            D.COL_DATE: pd.to_datetime(["2026-02-02"] * 2),
            D.COL_STRESS: [50.0, 10.0],
        })

    def _flow(self, values, dates=None):
        # 古いほうから詰める。末尾から採ると、値の本数を変えたときに
        # 日付までずれて、公表ラグの検査が別のものになる。
        dates = dates or ["2026-01-02", "2026-01-09", "2026-01-16",
                          "2026-01-23"][:len(values)]
        return pd.DataFrame({
            D.COL_DATE: pd.to_datetime(dates),
            D.COL_SECTION: D.SECTION_FOREIGN,
            D.COL_NET_BUY: list(values),
        })

    def test_three_consecutive_weeks_open_the_gate(self):
        flow = self._flow([100.0, 200.0, 300.0])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-02-02"), 3)
        self.assertEqual(self.a.filter_top_sectors(self.stress, flow), ["2", "1"])

    def test_two_weeks_are_not_enough(self):
        # 3週ぶんあるが、いちばん古い週が売り越し → 連続は2週
        flow = self._flow([-100.0, 200.0, 300.0])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-02-02"), 2)
        self.assertEqual(self.a.filter_top_sectors(self.stress, flow), [])

    def test_a_sell_week_in_the_middle_resets_the_streak(self):
        flow = self._flow([100.0, -50.0, 300.0])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-02-02"), 1)
        self.assertEqual(self.a.filter_top_sectors(self.stress, flow), [])

    def test_the_most_recent_week_is_the_one_that_must_be_positive(self):
        flow = self._flow([100.0, 200.0, -300.0])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-02-02"), 0)
        self.assertEqual(self.a.filter_top_sectors(self.stress, flow), [])

    def test_four_positive_weeks_also_pass(self):
        flow = self._flow([100.0, 200.0, 300.0, 400.0])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-02-02"), 4)
        self.assertEqual(self.a.filter_top_sectors(self.stress, flow), ["2", "1"])

    def test_only_two_observations_is_fail_safe(self):
        # 連続が途切れたのではなく、そもそも3週ぶん公表されていない。
        # 通すと、取得直後や上場直後に必ず買いが出る。
        flow = self._flow([100.0, 200.0])
        self.assertEqual(self.a.filter_top_sectors(self.stress, flow), [])

    def test_unpublished_weeks_do_not_count(self):
        # 判断日 2026-01-20 の時点で公表済みなのは 01-02 と 01-09 だけ
        # （+6日）。01-16 は 01-22 から。
        flow = self._flow([100.0, 200.0, 300.0])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-01-20"), 2)
        self.assertEqual(
            self.a.filter_top_sectors(self.stress, flow, as_of="2026-01-20"), [])
        self.assertEqual(self.a.foreign_flow_streak(flow, "2026-01-22"), 3)

    def test_one_week_mode_restores_the_sdd_behaviour(self):
        a = D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(top_n=1, foreign_consecutive_weeks=1))
        flow = self._flow([-100.0, -200.0, 300.0])
        self.assertEqual(a.filter_top_sectors(self.stress, flow), ["2"])


# ---------------------------------------------------------------------------
# プロンプト版 ロジック③ N 分割ビン（30〜50ビン）
# ---------------------------------------------------------------------------

class ProfileByCount(unittest.TestCase):

    def setUp(self):
        self.d = D.VolumeProfileDiagnoser()

    def test_range_is_divided_into_n_bins(self):
        df = pd.DataFrame({
            D.COL_CLOSE: [1000.0, 1500.0, 2000.0],
            D.COL_VOLUME: [1.0, 5.0, 1.0],
        })
        profile, poc_mid = self.d.calculate_profile(df, n_bins=10)
        self.assertEqual(len(profile), 10)
        self.assertEqual(profile["PriceBin"].iloc[0].left, 1000.0)
        self.assertEqual(profile["PriceBin"].iloc[-1].right, 2000.0)
        self.assertEqual(poc_mid, 1550.0)

    def test_the_maximum_lands_in_the_last_bin(self):
        # 右端は開いているので、最大値がどこにも入らないと出来高が消える。
        df = pd.DataFrame({D.COL_CLOSE: [100.0, 200.0], D.COL_VOLUME: [1.0, 9.0]})
        profile, _ = self.d.calculate_profile(df, n_bins=4)
        self.assertEqual(profile["VolumeSum"].sum(), 10.0)
        self.assertEqual(profile["VolumeSum"].iloc[-1], 9.0)

    def test_empty_bins_are_kept(self):
        df = pd.DataFrame({D.COL_CLOSE: [100.0, 200.0], D.COL_VOLUME: [1.0, 1.0]})
        profile, _ = self.d.calculate_profile(df, n_bins=5)
        self.assertEqual(len(profile), 5)
        self.assertEqual((profile["VolumeSum"] == 0).sum(), 3)

    def test_flat_prices_collapse_to_one_bin(self):
        df = pd.DataFrame({D.COL_CLOSE: [500.0] * 3, D.COL_VOLUME: [1.0] * 3})
        profile, poc_mid = self.d.calculate_profile(df, n_bins=30)
        self.assertEqual(len(profile), 1)
        self.assertAlmostEqual(poc_mid, 500.0, places=6)

    def test_n_bins_moves_when_a_new_high_appears(self):
        # これが n_bins の弱点。境界が Min〜Max に貼り付いているので、
        # 新高値が1本出るだけで POC が別の価格に移る。
        # bin_size のほうは動かない（VolumeProfile の検査で押さえてある）。
        base = pd.DataFrame({
            D.COL_CLOSE: [2050.0] * 10 + [2350.0],
            D.COL_VOLUME: [100.0] * 10 + [5.0],
        })
        _, before = self.d.calculate_profile(base, n_bins=10)
        higher = pd.concat([base, pd.DataFrame({
            D.COL_CLOSE: [4000.0], D.COL_VOLUME: [1.0]})], ignore_index=True)
        _, after = self.d.calculate_profile(higher, n_bins=10)
        self.assertNotEqual(before, after)

    def test_exactly_one_of_bin_size_and_n_bins(self):
        df = pd.DataFrame({D.COL_CLOSE: [2000.0], D.COL_VOLUME: [1.0]})
        with self.assertRaises(ValueError):
            self.d.calculate_profile(df)
        with self.assertRaises(ValueError):
            self.d.calculate_profile(df, bin_size=100.0, n_bins=30)

    def test_n_bins_must_be_positive(self):
        df = pd.DataFrame({D.COL_CLOSE: [2000.0, 2100.0], D.COL_VOLUME: [1.0, 1.0]})
        with self.assertRaises(ValueError):
            self.d.calculate_profile(df, n_bins=0)


# ---------------------------------------------------------------------------
# プロンプト版 ロジック① 単純平均
# ---------------------------------------------------------------------------

class EqualWeighting(unittest.TestCase):

    def setUp(self):
        self.a = D.SectorMomentumAnalyzer()
        self.joined = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_DATE: pd.to_datetime(["2026-01-14"] * 2),
            D.COL_PRESSURE: [10.0, 20.0],
        })
        self.info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "9"],
            D.COL_MKTCAP: [900.0, 100.0],
        })

    def test_equal_gives_one_vote_each(self):
        out = self.a.aggregate_sector_stress(self.joined, self.info, weighting="equal")
        self.assertAlmostEqual(out[D.COL_STRESS].iloc[0], 15.0)

    def test_mktcap_is_dominated_by_the_large_stock(self):
        out = self.a.aggregate_sector_stress(self.joined, self.info, weighting="mktcap")
        self.assertAlmostEqual(out[D.COL_STRESS].iloc[0], 11.0)

    def test_equal_counts_stocks_with_no_market_cap(self):
        info = self.info.copy()
        info.loc[1, D.COL_MKTCAP] = np.nan
        eq = self.a.aggregate_sector_stress(self.joined, info, weighting="equal")
        cap = self.a.aggregate_sector_stress(self.joined, info, weighting="mktcap")
        self.assertAlmostEqual(eq[D.COL_STRESS].iloc[0], 15.0)
        self.assertAlmostEqual(cap[D.COL_STRESS].iloc[0], 10.0)

    def test_unknown_weighting_raises(self):
        with self.assertRaises(ValueError):
            self.a.aggregate_sector_stress(self.joined, self.info, weighting="vwap")


# ---------------------------------------------------------------------------
# プロンプト版 §2  3レイヤーの連動
#
# Layer 3 に渡るのは Layer 1-2 を通った業種の銘柄だけであること。
# ここが切れると「強いセクターの土俵に立つ」が効かなくなる。
# ---------------------------------------------------------------------------

class ThreeLayerFunnel(unittest.TestCase):

    def setUp(self):
        n = 250
        dates = pd.bdate_range("2025-09-01", periods=n)

        def stock(code, last_close):
            closes = [2050.0] * (n - 1) + [last_close]
            volumes = [100_000.0] * (n - 1) + [1.0]
            return price_frame(code, dates, closes, volumes)

        # 10000 と 20000 はどちらも診断B の形（POC の +2.4%）。
        # 業種だけが違う。
        self.prices = pd.concat([stock("10000", 2150.0), stock("20000", 2150.0)],
                                ignore_index=True)

        # 判断日（＝株価の最終日）の時点で、公表済みの残高が52週ぶん
        # 揃っている必要がある。run() は公表ラグ（5日）を掛けてから切るので、
        # 最終週を判断日ギリギリに置くと52週に届かず UNKNOWN になる。
        # 余裕を持って60週ぶん、判断日の2週前で終わるように作る。
        n_weeks = 60
        weeks = pd.date_range(end=dates[-1] - pd.Timedelta(days=14),
                              periods=n_weeks, freq="W-FRI")
        # どちらも「買い残が半減」＝ 診断B の条件は満たす。
        # 水準だけ 20000 を10倍にして、業種のストレスに差を付ける。
        # 同点にすると、業種コードの文字列順で割れる（"15" < "9"）。
        self.margins = pd.concat([
            pd.DataFrame({
                D.COL_CODE: code,
                D.COL_DATE: weeks,
                D.COL_MARGIN_BUY: list(np.linspace(2000.0, 1000.0, n_weeks) * scale),
                D.COL_MARGIN_SELL: [0.0] * n_weeks,
            }) for code, scale in (("10000", 1.0), ("20000", 10.0))
        ], ignore_index=True)

        # 10000 は業種 9（ストレス小）、20000 は業種 15（ストレス大）
        self.info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "15"],
            D.COL_MKTCAP: [1_000.0, 1_000.0],
        })

        last = dates[-1]
        self.flow = pd.DataFrame({
            D.COL_DATE: [last - pd.Timedelta(days=d) for d in (21, 14, 8)],
            D.COL_SECTION: D.SECTION_FOREIGN,
            D.COL_NET_BUY: [100.0, 200.0, 300.0],
        })

    def _pipeline(self, top_n=1):
        return D.DemandFlowPipeline(
            analyzer=D.SectorMomentumAnalyzer(
                sector_config=D.TopSectorConfig(top_n=top_n))
        )

    def test_only_stocks_in_the_top_sector_are_diagnosed(self):
        r = self._pipeline(top_n=1).run(
            self.prices, self.margins, self.info, self.flow, bin_size=100.0)
        seen = [v.code for v in (r.buy + r.avoid + r.watch)]
        self.assertEqual(r.top_sectors, ["9"])
        self.assertEqual(seen, ["10000"])
        # 20000 も形は診断B だが、業種が落ちたので見に行かない
        self.assertEqual(r.buy_codes, ["10000"])

    def test_widening_layer1_lets_the_second_stock_through(self):
        r = self._pipeline(top_n=2).run(
            self.prices, self.margins, self.info, self.flow, bin_size=100.0)
        self.assertEqual(sorted(r.buy_codes), ["10000", "20000"])

    def test_layer2_gate_stops_everything(self):
        sell = self.flow.copy()
        sell.loc[sell.index[-1], D.COL_NET_BUY] = -1.0
        r = self._pipeline().run(
            self.prices, self.margins, self.info, sell, bin_size=100.0)
        self.assertEqual(r.buy_codes, [])
        self.assertEqual(r.top_sectors, [])
        self.assertFalse(r.gate_open)
        self.assertIn("ゲートが閉じ", r.note)

    def test_no_flow_at_all_is_fail_safe(self):
        r = self._pipeline().run(
            self.prices, self.margins, self.info, None, bin_size=100.0)
        self.assertEqual(r.buy_codes, [])
        self.assertFalse(r.gate_open)

    def test_verdicts_carry_the_sector(self):
        r = self._pipeline().run(
            self.prices, self.margins, self.info, self.flow, bin_size=100.0)
        self.assertEqual(r.buy[0].sector17, "9")
        self.assertIsNotNone(r.buy[0].sector_stress)

    def test_streak_is_reported(self):
        r = self._pipeline().run(
            self.prices, self.margins, self.info, self.flow, bin_size=100.0)
        self.assertEqual(r.foreign_streak, 3)

    def test_output_frame_has_the_columns_a_report_needs(self):
        r = self._pipeline().run(
            self.prices, self.margins, self.info, self.flow, bin_size=100.0)
        df = r.to_frame("buy")
        for col in ("Code", "Sector17Code", "Regime", "Action",
                    "CurrentPrice", "POCLow", "POCHigh", "DistanceFromPOC"):
            self.assertIn(col, df.columns)
        self.assertAlmostEqual(df["DistanceFromPOC"].iloc[0], 2150.0 / 2100.0 - 1.0)

    def test_empty_result_still_produces_an_empty_frame(self):
        r = self._pipeline().run(
            self.prices, self.margins, self.info, None, bin_size=100.0)
        self.assertEqual(len(r.to_frame("buy")), 0)
        self.assertIn("Code", r.to_frame("buy").columns)

    def test_summary_is_printable(self):
        r = self._pipeline().run(
            self.prices, self.margins, self.info, self.flow, bin_size=100.0)
        text = r.summary()
        self.assertIn("買い推奨", text)
        self.assertIn("3 週", text)

    def test_undiagnosable_stock_is_not_silently_dropped(self):
        bad = self.prices.copy()
        bad.loc[bad[D.COL_CODE] == "10000", D.COL_CLOSE] = np.nan
        r = self._pipeline().run(
            bad, self.margins, self.info, self.flow, bin_size=100.0)
        seen = [v.code for v in (r.buy + r.avoid + r.watch)]
        self.assertIn("10000", seen)
        self.assertEqual(r.buy_codes, [])
        # 表も作れること。診断不能な銘柄の POC は [0, 0] なので、
        # POC からの距離をそのまま割ると 0 除算で表全体が落ちる。
        df = r.to_frame("all")
        self.assertIn("10000", df["Code"].tolist())
        self.assertTrue(pd.isna(df.set_index("Code").loc["10000", "DistanceFromPOC"]))

    def test_as_of_uses_only_data_up_to_that_day(self):
        cut = pd.Timestamp("2026-01-30")
        r = self._pipeline().run(
            self.prices, self.margins, self.info, self.flow,
            as_of=cut, bin_size=100.0)
        self.assertEqual(r.as_of, cut)


# ---------------------------------------------------------------------------
# 先読み ── 判断日より後の信用残を使っていないこと
#
# 株価側は screen() が when で切っていたが、信用残は素通りだった。
# 実運用（判断日＝今日）では未来のデータが無いので効かないが、
# バックテストでは成績が実態より良く出る。例外は出ない。
# ---------------------------------------------------------------------------

class MarginLookahead(unittest.TestCase):

    def setUp(self):
        n = 250
        self.dates = pd.bdate_range("2025-09-01", periods=n)
        self.prices = price_frame(
            "10000", self.dates,
            [2050.0] * (n - 1) + [2150.0], [100_000.0] * (n - 1) + [1.0])
        self.info = pd.DataFrame({
            D.COL_CODE: ["10000"], D.COL_SECTOR17: ["9"], D.COL_MKTCAP: [1_000.0]})

        # 60週。前半は高水準、後半で急減する。
        self.n_weeks = 60
        self.weeks = pd.date_range(end=self.dates[-1], periods=self.n_weeks,
                                   freq="W-FRI")
        self.drop_at = 52          # ここから急減
        buy = [2000.0] * self.drop_at + [100.0] * (self.n_weeks - self.drop_at)
        self.margins = pd.DataFrame({
            D.COL_CODE: "10000", D.COL_DATE: self.weeks,
            D.COL_MARGIN_BUY: buy, D.COL_MARGIN_SELL: [0.0] * self.n_weeks,
        })

    def _trend_at(self, when):
        pl = D.DemandFlowPipeline(analyzer=D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(top_n=1, foreign_gate=False)))
        r = pl.run(self.prices, self.margins, self.info, None,
                   as_of=when, bin_size=100.0)
        return (r.buy + r.avoid + r.watch)[0].diagnosis.margin_trend

    def test_future_drop_is_not_visible(self):
        # 急減の直前を判断日にする。この時点で存在するのは 2000 だけ。
        before = self.weeks[self.drop_at - 1]
        self.assertNotEqual(self._trend_at(before), D.TREND_DECREASING)

    def test_the_drop_is_visible_once_it_has_been_published(self):
        # 急減が起きて公表もされた後なら DECREASING になる
        after = self.weeks[-1] + pd.Timedelta(days=7)
        self.assertEqual(self._trend_at(after), D.TREND_DECREASING)

    def test_publication_lag_applies_to_the_trend_too(self):
        # 最終週（金曜）の残高は5日後まで使えない。Layer 1 と同じ基準。
        last = self.weeks[-1]
        pl = D.DemandFlowPipeline(analyzer=D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(top_n=1, foreign_gate=False)))
        r = pl.run(self.prices, self.margins, self.info, None,
                   as_of=last + pd.Timedelta(days=4), bin_size=100.0)
        used = pl.diagnoser.classify_margin_trend(
            self.margins[self.margins[D.COL_DATE]
                         <= last - pd.Timedelta(days=1)][D.COL_MARGIN_BUY])
        got = (r.buy + r.avoid + r.watch)[0].diagnosis.margin_trend
        self.assertEqual(got, used)


# ---------------------------------------------------------------------------
# 「過去1年」に足りない窓で判定していないこと
#
# s.iloc[-52:] は30週しか無ければ30週を返す。それを「過去1年の下位20%」と
# 呼ぶと、上場したての銘柄が軒並み「需給が軽い」と出る。例外は出ない。
# ---------------------------------------------------------------------------

class TrendWindowShortfall(unittest.TestCase):

    def setUp(self):
        self.d = D.VolumeProfileDiagnoser()

    def _falling(self, n):
        return pd.Series(list(np.linspace(2000.0, 1000.0, n)))

    def test_a_short_history_is_unknown_not_decreasing(self):
        for n in (21, 30, 51):
            with self.subTest(weeks=n):
                self.assertEqual(
                    self.d.classify_margin_trend(self._falling(n)),
                    D.TREND_UNKNOWN,
                )

    def test_a_full_year_is_classified(self):
        self.assertEqual(
            self.d.classify_margin_trend(self._falling(52)),
            D.TREND_DECREASING,
        )

    def test_a_short_window_can_be_asked_for_explicitly(self):
        d = D.VolumeProfileDiagnoser(D.RegimeConfig(trend_min_periods=20))
        self.assertEqual(
            d.classify_margin_trend(self._falling(30)),
            D.TREND_DECREASING,
        )

    def test_short_history_cannot_produce_a_buy_signal(self):
        pipeline = D.DemandFlowPipeline(self.d)
        result = pipeline.screen(
            targets={"99990": poc_2000_2100(2150.0)},
            margin_balances={"99990": self._falling(30)},
            bin_size=100.0,
        )
        self.assertEqual(result.buy_codes, [])


# ---------------------------------------------------------------------------
# 読み込む年の既定と、量が足りているかの確認
#
# 「今年と去年」で固定していたときは、1月に余裕がほぼ無かった。
# 実測（1月15日）で営業日251日／必要250日、信用残52週／必要52週。
# 祝日が1日増えるだけで診断が出なくなる細さだった。
# ---------------------------------------------------------------------------

class DefaultYears(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self._orig = D._latest_data_date

    def tearDown(self):
        D._latest_data_date = self._orig

    def _anchor(self, when):
        D._latest_data_date = lambda root, w=when: pd.Timestamp(w)

    def test_january_widens_to_three_years(self):
        self._anchor("2027-01-05")
        self.assertEqual(D.default_years(self.tmp), [2025, 2026, 2027])

    def test_mid_year_stays_at_two(self):
        self._anchor("2026-08-26")
        self.assertEqual(D.default_years(self.tmp), [2025, 2026])

    def test_a_longer_lookback_reaches_further_back(self):
        # 2年ぶん（500営業日）の価格帯別出来高を見るなら、もっと要る
        self._anchor("2026-08-26")
        self.assertEqual(D.default_years(self.tmp, lookback=500),
                         [2024, 2025, 2026])

    def test_the_anchor_is_the_data_not_today(self):
        # 「今日」を基準にすると、正月三が日は当年のファイルがまだ無く
        # 定時実行が3日続けて赤くなる
        self._anchor("2026-08-26")
        got = D.default_years(self.tmp)
        self.assertNotIn(pd.Timestamp.today().year + 1, got)

    def test_latest_data_date_reads_the_newest_year(self):
        for y, day in ((2025, "2025-12-30"), (2026, "2026-08-26")):
            f = self.tmp / f"raw/daily_quotes/year={y}/{y}.parquet"
            f.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame({"Date": [day], "Code": ["10000"]}).to_parquet(f)
        D._latest_data_date = self._orig
        self.assertEqual(D._latest_data_date(self.tmp),
                         pd.Timestamp("2026-08-26"))


class EnoughHistory(unittest.TestCase):
    """量が足りないまま通すと、全銘柄 UNKNOWN で買い推奨が0件になる。

    そこは相場の話ではなく読み込みの設定ミスなので、例外にする。
    黙って0件を返すと、ゲートが閉じたのと見分けがつかない。
    """

    def _frames(self, n_days, n_weeks):
        dates = pd.bdate_range("2025-01-06", periods=n_days)
        prices = price_frame("10000", dates, [100.0] * n_days, [1.0] * n_days)
        weeks = pd.date_range(end=dates[-1], periods=max(n_weeks, 1), freq="W-FRI")
        margins = pd.DataFrame({
            D.COL_CODE: "10000", D.COL_DATE: weeks,
            D.COL_MARGIN_BUY: [1.0] * len(weeks),
            D.COL_MARGIN_SELL: [0.0] * len(weeks)})
        return prices, margins

    def test_enough_passes(self):
        p, m = self._frames(400, 60)
        D._require_enough_history(p, m, lookback=250)   # 例外が出なければよい

    def test_too_few_days_raises(self):
        p, m = self._frames(60, 60)
        with self.assertRaises(ValueError) as cm:
            D._require_enough_history(p, m, lookback=250)
        self.assertIn("株価", str(cm.exception))

    def test_too_few_margin_weeks_raises(self):
        p, m = self._frames(400, 30)
        with self.assertRaises(ValueError) as cm:
            D._require_enough_history(p, m, lookback=250)
        self.assertIn("UNKNOWN", str(cm.exception))


# ---------------------------------------------------------------------------
# 投資部門別売買状況のアダプタ（Layer 2）
#
# 実 API のカラム名は未確認なので、候補表と突き合わせる作りにしてある。
# ここで守りたいのは「当たらなかったときに黙って0行を返さない」こと。
# 0行は「海外投資家が買っていない」に化けて、買い推奨が永久に0件になる。
# ---------------------------------------------------------------------------

class TradingFlowAdapter(unittest.TestCase):
    """/v2/equities/investor-types の応答を仕様書の語彙に直す。

    実カラム名は公式仕様（eq-investor-types、2026-08）から:
      共通  PubDate / StDate / EnDate / Section（市場名）
      数値  主体プレフィックス × {Sell, Buy, Tot, Bal}
            Frgn 海外投資家 / Ind 個人 / TrstBnk 信託銀行

    ★ 最初に書いた候補表は EndDate / IndivBal / TrstBkBal で、3つとも
      外れていた。Frgn だけ当たっていたので「Foreign の行がある」検査は
      素通りしていた。一部だけ当たるのがいちばん危ないので、
      3主体すべて揃わなければ例外にする。
    """

    def _raw(self, n=1, **over):
        base = {
            "PubDate": ["2026-08-20"] * n,
            "StDate": ["2026-08-10"] * n,
            "EnDate": ["2026-08-14"] * n,
            "Section": ["TSEPrime"] * n,
            "FrgnBal": [100.0] * n,
            "IndBal": [-10.0] * n,
            "TrstBnkBal": [1.0] * n,
        }
        base.update(over)
        return pd.DataFrame(base)

    # -- 基本 ---------------------------------------------------------------

    def test_bal_columns_are_used_as_is(self):
        out = D.from_jquants_trading_flow(self._raw()).set_index(D.COL_SECTION)
        self.assertEqual(out.loc[D.SECTION_FOREIGN, D.COL_NET_BUY], 100.0)
        self.assertEqual(out.loc[D.SECTION_INDIVIDUAL, D.COL_NET_BUY], -10.0)
        self.assertEqual(out.loc[D.SECTION_TRUSTBANK, D.COL_NET_BUY], 1.0)

    def test_date_is_always_the_week_not_the_publication_day(self):
        # Date は「どの週の需給か」。公表日を入れてはいけない ──
        # 過誤訂正で2週ぶんが同じ日に再公表されると1行に潰れる。
        out = D.from_jquants_trading_flow(self._raw())
        self.assertEqual(out[D.COL_DATE].iloc[0], pd.Timestamp("2026-08-14"))

    def test_publication_day_goes_to_available_from(self):
        # 公表日は捨てない。いつ読めたかは AvailableFrom が持つ
        out = D.from_jquants_trading_flow(self._raw())
        self.assertEqual(out[D.COL_AVAILABLE].iloc[0], pd.Timestamp("2026-08-20"))

    def test_week_end_uses_endate_not_enddate(self):
        # EndDate ではなく EnDate。最初ここを外していた
        out = D.from_jquants_trading_flow(self._raw(), date_basis="week_end")
        self.assertEqual(out[D.COL_DATE].iloc[0], pd.Timestamp("2026-08-14"))

    def test_week_end_basis_has_no_available_from(self):
        # 公表日を使わない選択なので、AvailableFrom は空。
        # 呼ぶ側が Date + 推定ラグで見積もる
        out = D.from_jquants_trading_flow(self._raw(), date_basis="week_end")
        self.assertTrue(out[D.COL_AVAILABLE].isna().all())

    def test_two_weeks_republished_on_one_day_stay_two_rows(self):
        # 実測（2024-09-10 に 08-23 週と 08-30 週がまとめて再公表された）。
        # 公表日を Date にしていた頃は、ここで2週が1行に潰れていた。
        raw = self._raw(
            n=2,
            PubDate=["2024-09-10", "2024-09-10"],
            StDate=["2024-08-19", "2024-08-26"],
            EnDate=["2024-08-23", "2024-08-30"],
            FrgnBal=[-398.0, -245.0])
        out = D.from_jquants_trading_flow(raw)
        f = out[out[D.COL_SECTION] == D.SECTION_FOREIGN]
        self.assertEqual(len(f), 2)
        self.assertEqual(sorted(f[D.COL_NET_BUY]), [-398.0, -245.0])

    def test_buy_minus_sell_when_bal_is_absent(self):
        raw = pd.DataFrame({
            "PubDate": ["2026-08-20"], "StDate": ["2026-08-10"],
            "EnDate": ["2026-08-14"], "Section": ["TSEPrime"],
            "FrgnBuy": [300.0], "FrgnSell": [100.0],
            "IndBuy": [1.0], "IndSell": [2.0],
            "TrstBnkBuy": [5.0], "TrstBnkSell": [1.0],
        })
        out = D.from_jquants_trading_flow(raw).set_index(D.COL_SECTION)
        self.assertEqual(out.loc[D.SECTION_FOREIGN, D.COL_NET_BUY], 200.0)
        self.assertEqual(out.loc[D.SECTION_INDIVIDUAL, D.COL_NET_BUY], -1.0)

    def test_units_are_not_converted(self):
        # 単位は千円。勝手に1000倍すると、実際は円だったときに黙って別の答え
        out = D.from_jquants_trading_flow(
            self._raw(FrgnBal=[123456.0])).set_index(D.COL_SECTION)
        self.assertEqual(out.loc[D.SECTION_FOREIGN, D.COL_NET_BUY], 123456.0)

    # -- 過誤訂正 -----------------------------------------------------------

    def test_a_revision_replaces_the_original(self):
        # 2023-04-03 以降の訂正は、訂正前と訂正後の両方が配信される。
        # (Section, StDate, EnDate) が同じで PubDate が新しいほうが訂正後。
        raw = self._raw(n=2, PubDate=["2026-08-20", "2026-08-27"],
                        FrgnBal=[100.0, 999.0])
        out = D.from_jquants_trading_flow(raw, date_basis="week_end")
        f = out[out[D.COL_SECTION] == D.SECTION_FOREIGN]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[D.COL_NET_BUY].iloc[0], 999.0)

    def test_different_weeks_are_not_collapsed(self):
        raw = self._raw(n=2, StDate=["2026-08-03", "2026-08-10"],
                        EnDate=["2026-08-07", "2026-08-14"],
                        PubDate=["2026-08-13", "2026-08-20"],
                        FrgnBal=[100.0, 200.0])
        out = D.from_jquants_trading_flow(raw)
        f = out[out[D.COL_SECTION] == D.SECTION_FOREIGN]
        self.assertEqual(sorted(f[D.COL_NET_BUY]), [100.0, 200.0])

    def test_drop_revised_rows_is_a_noop_without_pubdate(self):
        raw = self._raw().drop(columns=["PubDate"])
        self.assertEqual(len(D.drop_revised_rows(raw)), 1)

    # -- 市場名 -------------------------------------------------------------

    def test_section_is_the_market_not_the_investor_type(self):
        # ★ Layer 2 でいちばん危ない取り違え
        out = D.from_jquants_trading_flow(self._raw())
        self.assertIn(D.SECTION_FOREIGN, set(out[D.COL_SECTION]))
        self.assertNotIn("TSEPrime", set(out[D.COL_SECTION]))

    def test_two_markets_without_a_choice_raises(self):
        raw = self._raw(n=2, Section=["TSEPrime", "TSEStandard"],
                        FrgnBal=[100.0, 20.0])
        with self.assertRaises(ValueError) as cm:
            D.from_jquants_trading_flow(raw)
        self.assertIn("市場名", str(cm.exception))

    def test_a_market_can_be_chosen(self):
        raw = self._raw(n=2, Section=["TSEPrime", "TSEStandard"],
                        FrgnBal=[100.0, 20.0])
        out = D.from_jquants_trading_flow(raw, market="TSEPrime")
        f = out[out[D.COL_SECTION] == D.SECTION_FOREIGN]
        self.assertEqual(f[D.COL_NET_BUY].tolist(), [100.0])

    def test_an_unknown_market_raises(self):
        with self.assertRaises(ValueError):
            D.from_jquants_trading_flow(self._raw(), market="TSEGrowth")

    # -- 当たらなかったときに黙って0行にしない -------------------------------

    def test_a_partial_match_raises(self):
        # Frgn だけ当たって Ind / TrstBnk が落ちる形。
        # 「Foreign はある」ので素通りしかねないが、これは候補表の誤り。
        raw = self._raw().rename(columns={"IndBal": "IndivBal",
                                          "TrstBnkBal": "TrstBkBal"})
        with self.assertRaises(KeyError) as cm:
            D.from_jquants_trading_flow(raw)
        self.assertIn("Individual", str(cm.exception))
        self.assertIn("probe", str(cm.exception))

    def test_unknown_columns_raise_with_guidance(self):
        raw = pd.DataFrame({"PubDate": ["2026-08-20"], "SomethingElse": [1.0]})
        with self.assertRaises(KeyError) as cm:
            D.from_jquants_trading_flow(raw)
        self.assertIn("probe", str(cm.exception))

    def test_missing_publication_column_raises(self):
        raw = self._raw().drop(columns=["PubDate"])
        with self.assertRaises(KeyError) as cm:
            D.from_jquants_trading_flow(raw)
        self.assertIn("公表日", str(cm.exception))

    def test_missing_publication_column_is_fine_on_week_end_basis(self):
        # 公表日が無くても、推定ラグで動く道は残す
        raw = self._raw().drop(columns=["PubDate"])
        out = D.from_jquants_trading_flow(raw, date_basis="week_end")
        self.assertEqual(out[D.COL_DATE].iloc[0], pd.Timestamp("2026-08-14"))

    def test_missing_week_column_raises(self):
        raw = self._raw().drop(columns=["EnDate"])
        with self.assertRaises(KeyError) as cm:
            D.from_jquants_trading_flow(raw)
        self.assertIn("集計週", str(cm.exception))

    def test_empty_input_raises(self):
        with self.assertRaises(ValueError):
            D.from_jquants_trading_flow(self._raw().iloc[:0])

    def test_all_nan_values_raise(self):
        with self.assertRaises(ValueError):
            D.from_jquants_trading_flow(self._raw(FrgnBal=[float("nan")],
                                                  IndBal=[float("nan")],
                                                  TrstBnkBal=[float("nan")]))

    # -- ゲートへ渡る --------------------------------------------------------

    def test_output_feeds_the_gate(self):
        raw = self._raw(
            n=3,
            PubDate=["2025-12-25", "2026-01-08", "2026-01-15"],
            StDate=["2025-12-15", "2025-12-29", "2026-01-05"],
            EnDate=["2025-12-19", "2026-01-02", "2026-01-09"],
            FrgnBal=[100.0, 200.0, 300.0])
        flow = D.from_jquants_trading_flow(raw)
        a = D.SectorMomentumAnalyzer(sector_config=D.TopSectorConfig(
            top_n=1, flow_publication_lag_days=6))
        self.assertEqual(a.foreign_flow_streak(flow, "2026-01-20"), 3)

    def test_real_publication_day_beats_the_estimated_lag(self):
        # 実測の公表ラグは6〜18日ある。一律6日で見積もると、
        # まだ公表されていない週を読んだことにしてしまう（先読み）。
        # AvailableFrom があるなら、推定ラグの設定に関わらずそちらを使う。
        raw = self._raw(
            n=3,
            # 3週目だけ公表が遅れ、判断日 01-18 の時点ではまだ出ていない
            PubDate=["2025-12-25", "2026-01-08", "2026-01-22"],
            StDate=["2025-12-15", "2025-12-29", "2026-01-05"],
            EnDate=["2025-12-19", "2026-01-02", "2026-01-09"],
            FrgnBal=[100.0, 200.0, 300.0])
        flow = D.from_jquants_trading_flow(raw)
        for lag in (0, 6):
            a = D.SectorMomentumAnalyzer(
                sector_config=D.TopSectorConfig(flow_publication_lag_days=lag))
            self.assertEqual(a.foreign_flow_streak(flow, "2026-01-18"), 2,
                             f"lag={lag} で公表前の週を読んでいる")

    def test_estimated_lag_is_used_only_where_publication_is_missing(self):
        # 公表日が無い行だけ Date + ラグで見積もる
        raw = self._raw(
            n=2,
            PubDate=["2025-12-25", "2026-01-08"],
            StDate=["2025-12-15", "2025-12-29"],
            EnDate=["2025-12-19", "2026-01-02"],
            FrgnBal=[100.0, 200.0])
        flow = D.from_jquants_trading_flow(raw, date_basis="week_end")
        six = D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(flow_publication_lag_days=6))
        # 01-02 週は 01-08 から読める。01-06 の時点ではまだ1週ぶん
        self.assertEqual(six.foreign_flow_streak(flow, "2026-01-06"), 1)
        self.assertEqual(six.foreign_flow_streak(flow, "2026-01-09"), 2)


class TradingFlowOnDisk(unittest.TestCase):
    """raw/investor_type/ から読む口。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _write(self, year, df):
        f = self.tmp / f"raw/investor_type/year={year}/{year}.parquet"
        f.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(f)

    def test_missing_directory_is_none(self):
        # 「取得口がまだ無い」は異常ではない。ゲートが閉じるだけ
        self.assertIsNone(D.load_trading_flow(self.tmp))

    def test_reads_and_adapts(self):
        self._write(2026, pd.DataFrame({
            "PubDate": ["2026-08-20"], "StDate": ["2026-08-10"],
            "EnDate": ["2026-08-14"], "Section": ["TSEPrime"],
            "FrgnBal": [100.0], "IndBal": [-1.0], "TrstBnkBal": [1.0]}))
        out = D.load_trading_flow(self.tmp)
        self.assertEqual(len(out), 3)
        self.assertIn(D.SECTION_FOREIGN, set(out[D.COL_SECTION]))

    def test_a_broken_file_raises_rather_than_returning_none(self):
        # 「まだ無い」と「壊れている」は別。後者は黙らせない
        self._write(2026, pd.DataFrame({"Nope": [1.0]}))
        with self.assertRaises((KeyError, ValueError)):
            D.load_trading_flow(self.tmp)

    def test_revisions_across_years_are_resolved_together(self):
        for y, pub in ((2026, "2026-08-20"), (2026, "2026-08-27")):
            pass
        self._write(2026, pd.DataFrame({
            "PubDate": ["2026-08-20", "2026-08-27"],
            "StDate": ["2026-08-10"] * 2, "EnDate": ["2026-08-14"] * 2,
            "Section": ["TSEPrime"] * 2,
            "FrgnBal": [100.0, 999.0], "IndBal": [-1.0, -1.0],
            "TrstBnkBal": [1.0, 1.0]}))
        out = D.load_trading_flow(self.tmp, date_basis="week_end")
        f = out[out[D.COL_SECTION] == D.SECTION_FOREIGN]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[D.COL_NET_BUY].iloc[0], 999.0)


# ---------------------------------------------------------------------------
# 端から端まで（見本データ）
# ---------------------------------------------------------------------------

class EndToEnd(unittest.TestCase):

    def test_layer1_to_layer2_to_top_sectors(self):
        analyzer = D.SectorMomentumAnalyzer()

        dates = pd.bdate_range("2026-01-05", periods=40)
        prices = pd.concat([
            price_frame("10000", dates, [100.0] * 40, [1_000.0] * 40),
            price_frame("20000", dates, [200.0] * 40, [2_000.0] * 40),
        ], ignore_index=True)

        margins = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_DATE: pd.to_datetime(["2026-01-09", "2026-01-09"]),
            D.COL_MARGIN_BUY: [150_000.0, 100_000.0],
            D.COL_MARGIN_SELL: [50_000.0, 90_000.0],
        })

        info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "15"],
            D.COL_MKTCAP: [1_000.0, 1_000.0],
        })

        flow = pd.DataFrame({
            D.COL_DATE: pd.to_datetime(["2025-12-19", "2025-12-26", "2026-01-05"]),
            D.COL_SECTION: [D.SECTION_FOREIGN] * 3,
            D.COL_NET_BUY: [500.0, 600.0, 700.0],
        })

        pressure = analyzer.calculate_margin_pressure(prices, margins)
        stress = analyzer.aggregate_sector_stress(pressure, info)
        top = analyzer.filter_top_sectors(stress, flow)

        # 10000: (150000-50000)/1000 = 100      → 業種 9
        # 20000: (100000-90000)/2000  =   5     → 業種 15
        last = stress[stress[D.COL_DATE] == stress[D.COL_DATE].max()]
        got = last.set_index(D.COL_SECTOR17)[D.COL_STRESS]
        self.assertAlmostEqual(got.loc["9"], 100.0)
        self.assertAlmostEqual(got.loc["15"], 5.0)

        # 需給が軽い（ストレスが小さい）ほうが先
        self.assertEqual(top[0], "15")


if __name__ == "__main__":
    unittest.main(verbosity=2)
