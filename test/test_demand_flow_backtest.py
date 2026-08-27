"""
バックテストの検査

    python3 test/test_demand_flow_backtest.py

バックテストで唯一きちんとやるべきことは「判断日より後のものを1つも
使わない」ことで、それは demand_flow.py 側の仕組み（screen の as_of、
run の公表ラグ、_stocks_in_sectors の as-of）が担っている。
ここで見るのは、その手前と後ろ ── 判断日の選び方と、先のリターンの
数え方である。どちらも間違っていても例外を出さない。

  ・営業日で数えているか   暦日で数えると薄商いの銘柄ほど先の日付になる
  ・生存バイアス           先の株価が無い銘柄を捨てると、生き残りだけ見る
  ・判断日が実在するか     休場日を判断日にすると全銘柄が診断不能になる
  ・助走                   250営業日と52週が埋まる前を判断日にしない

── 入力について ──
ここで作る表は手で書いた数行で、乱数を引いていない。確かめているのは
「63営業日先のリターンは、63行あとの終値で計算されるか」のように
答えが一意に決まることであって、手法の性能ではない。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))

import demand_flow as D            # noqa: E402
import demand_flow_backtest as B   # noqa: E402


def price_frame(code, dates, closes):
    return pd.DataFrame({
        D.COL_CODE: code,
        D.COL_DATE: pd.to_datetime(list(dates)),
        D.COL_CLOSE: list(closes),
        D.COL_VOLUME: [1000.0] * len(list(dates)),
    })


# ---------------------------------------------------------------------------
# 先のリターン
# ---------------------------------------------------------------------------

class ForwardReturns(unittest.TestCase):

    def test_counts_business_days_of_that_stock(self):
        # 100 円から1日1円ずつ。63営業日先は 163 円。
        n = 200
        dates = pd.bdate_range("2025-01-06", periods=n)
        p = price_frame("10000", dates, [100.0 + i for i in range(n)])
        f = B.forward_returns(p).set_index(D.COL_DATE)
        got = f["ret_63"].iloc[0]
        self.assertAlmostEqual(got, 163.0 / 100.0 - 1.0)

    def test_a_thinly_traded_stock_is_not_measured_on_the_calendar(self):
        # 取引が月1回しかない銘柄。63「営業日」先は、その銘柄の63本先。
        # 暦で数えると3ヶ月先の株価を見ることになり、まるで別物になる。
        dates = pd.date_range("2020-01-31", periods=100, freq="ME")
        p = price_frame("20000", dates, [100.0 + i for i in range(100)])
        f = B.forward_returns(p).set_index(D.COL_DATE)
        got = f["ret_63"].iloc[0]
        self.assertAlmostEqual(got, 163.0 / 100.0 - 1.0)

    def test_delisted_stocks_are_kept_as_nan(self):
        # 先の株価が無い銘柄を捨てると、生き残った銘柄だけを見ることになる。
        n = 80
        dates = pd.bdate_range("2025-01-06", periods=n)
        p = price_frame("30000", dates, [100.0] * n)
        f = B.forward_returns(p)
        self.assertEqual(len(f), n)                    # 行は消えない
        self.assertTrue(f["ret_63"].isna().sum() > 0)  # 測れないぶんは NaN

    def test_each_code_is_counted_separately(self):
        n = 200
        dates = pd.bdate_range("2025-01-06", periods=n)
        a = price_frame("10000", dates, [100.0 + i for i in range(n)])
        b = price_frame("20000", dates, [500.0] * n)
        f = B.forward_returns(pd.concat([a, b], ignore_index=True))
        f = f.set_index([D.COL_CODE, D.COL_DATE])
        self.assertAlmostEqual(f.loc[("10000", dates[0]), "ret_63"],
                               163.0 / 100.0 - 1.0)
        self.assertAlmostEqual(f.loc[("20000", dates[0]), "ret_63"], 0.0)

    def test_duplicate_rows_do_not_shift_the_horizon(self):
        # 同じ日が2行あると、その銘柄の「63本先」が1日ぶんずれる
        n = 200
        dates = pd.bdate_range("2025-01-06", periods=n)
        p = price_frame("10000", dates, [100.0 + i for i in range(n)])
        dup = pd.concat([p, p.iloc[[5]]], ignore_index=True)
        f = B.forward_returns(dup).set_index(D.COL_DATE)
        self.assertAlmostEqual(f["ret_63"].iloc[0], 163.0 / 100.0 - 1.0)

    def test_all_horizons_are_present(self):
        n = 400
        dates = pd.bdate_range("2024-01-02", periods=n)
        p = price_frame("10000", dates, [100.0] * n)
        f = B.forward_returns(p)
        for h in (63, 126, 250):
            self.assertIn(f"ret_{h}", f.columns)


# ---------------------------------------------------------------------------
# 判断日の選び方
# ---------------------------------------------------------------------------

class JudgmentDates(unittest.TestCase):

    def setUp(self):
        self.dates = pd.bdate_range("2024-01-02", periods=700)
        self.prices = price_frame("10000", self.dates, [100.0] * 700)

    def test_every_date_is_a_real_trading_day(self):
        days = set(self.dates)
        got = B.judgment_dates(self.prices)
        self.assertTrue(got)
        self.assertTrue(all(d in days for d in got))

    def test_a_closed_wednesday_falls_back_to_the_previous_open_day(self):
        # 水曜を1日だけ休場にする
        closed = pd.Timestamp("2025-06-04")   # 水曜
        self.assertIn(closed, set(self.dates))
        thin = self.prices[self.prices[D.COL_DATE] != closed]
        got = B.judgment_dates(thin, start="2025-06-01", end="2025-06-10")
        self.assertNotIn(closed, got)
        self.assertIn(pd.Timestamp("2025-06-03"), got)   # 火曜に寄る

    def test_warmup_is_respected(self):
        got = B.judgment_dates(self.prices, warmup_days=400)
        self.assertTrue(min(got) >= self.dates.min() + pd.Timedelta(days=400))

    def test_dates_are_unique_and_sorted(self):
        got = B.judgment_dates(self.prices)
        self.assertEqual(got, sorted(set(got)))

    def test_empty_prices_give_no_dates(self):
        empty = self.prices.iloc[:0]
        self.assertEqual(B.judgment_dates(empty), [])

    def test_a_window_shorter_than_the_warmup_gives_nothing(self):
        short = price_frame("10000", self.dates[:50], [100.0] * 50)
        self.assertEqual(B.judgment_dates(short, warmup_days=400), [])


# ---------------------------------------------------------------------------
# 集計と判定
# ---------------------------------------------------------------------------

class SummaryAndVerdict(unittest.TestCase):

    def _result(self, big_loss_b, big_loss_a, big_loss_c,
                med_b=0.0, med_a=0.0, med_c=0.0, n=200):
        """レジームごとに「-20%以下の割合」と中央値を指定して作る。

        各レジーム n 件。先頭 round(n * 割合) 件を -30%（大きな損）にし、
        残りを中央値のまわりに置く。
        """
        rows = []
        for regime, share, med in ((D.REGIME_B, big_loss_b, med_b),
                                   (D.REGIME_A, big_loss_a, med_a),
                                   (D.REGIME_C, big_loss_c, med_c)):
            n_bad = round(n * share)
            vals = [-0.30] * n_bad + [med + (k - (n - n_bad) / 2) * 1e-4
                                      for k in range(n - n_bad)]
            for k, v in enumerate(vals):
                rows.append({
                    D.COL_DATE: pd.Timestamp("2020-06-03") if k % 2 else
                                pd.Timestamp("2021-06-02"),
                    D.COL_CODE: f"{regime}{k}",
                    D.COL_SECTOR17: "9",
                    "Regime": regime,
                    "ret_63": v, "ret_126": v, "ret_250": v,
                })
        return B.BacktestResult(rows=pd.DataFrame(rows), judged=[], skipped=[])

    # -- 合否は下振れで見る -------------------------------------------------

    def test_the_expected_downside_order_passes(self):
        ok, text = self._result(0.05, 0.10, 0.15).downside()
        self.assertTrue(ok)
        self.assertNotIn("✗", text)

    def test_a_reversed_downside_order_fails(self):
        ok, text = self._result(0.15, 0.10, 0.05).downside()
        self.assertFalse(ok)
        self.assertIn("順序が出ていない", text)

    def test_b_worse_than_a_fails(self):
        ok, _ = self._result(0.12, 0.10, 0.15).downside()
        self.assertFalse(ok)

    def test_an_empty_regime_is_not_a_pass(self):
        r = self._result(0.05, 0.10, 0.15)
        r.rows = r.rows[r.rows["Regime"] != D.REGIME_C]
        ok, text = r.downside()
        self.assertFalse(ok)
        self.assertIn("判定できません", text)

    def test_the_threshold_can_be_changed(self):
        # -50% で切ると、-30% の損は数えられなくなり差が消える
        r = self._result(0.05, 0.10, 0.15)
        ok, _ = r.downside(threshold=-0.50)
        self.assertFalse(ok)

    # -- リターンの順序は合否に使わない -------------------------------------

    def test_a_broken_return_order_still_passes_on_downside(self):
        # これが今回いちばん大事。10年の実測がまさにこの形だった。
        # リターンでは C が A より上（順序が崩れている）が、
        # 下振れでは B < A < C。仕様書の目的は下振れのほうである。
        r = self._result(0.05, 0.10, 0.15, med_b=0.002, med_a=0.003, med_c=0.005)
        ok, _ = r.downside()
        self.assertTrue(ok)

    def test_the_return_note_is_always_produced(self):
        # 「上乗せは無い」ことが見えないと、下振れの合格を儲かると読む
        note = self._result(0.05, 0.10, 0.15).return_note()
        for name in B.HORIZONS:
            self.assertIn(name, note)
        self.assertIn("中央値", note)
        self.assertIn("平均", note)

    # -- 年ごとの安定性 -----------------------------------------------------

    def test_yearly_stability_counts_the_good_years(self):
        win, total, text = self._result(0.05, 0.10, 0.15).yearly_stability()
        self.assertEqual(total, 2)          # 見本は2年ぶん
        self.assertEqual(win, 2)
        self.assertIn("2020", text)

    def test_yearly_stability_notices_a_bad_year(self):
        win, total, _ = self._result(0.20, 0.10, 0.15).yearly_stability()
        self.assertEqual(win, 0)
        self.assertEqual(total, 2)

    def test_yearly_stability_survives_a_missing_horizon(self):
        r = self._result(0.05, 0.10, 0.15)
        r.rows = r.rows.drop(columns=["ret_126"])
        win, total, text = r.yearly_stability(horizon=126)
        self.assertEqual((win, total), (0, 0))
        self.assertIn("列がありません", text)

    # -- 集計 ---------------------------------------------------------------

    def test_summary_has_a_row_per_regime_and_horizon(self):
        s = self._result(0.05, 0.10, 0.15).summary()
        self.assertEqual(len(s), len(B.HORIZONS) * 4)   # 3レジーム + 全体
        self.assertIn("勝率", s.columns)
        self.assertIn("測れた", s.columns)

    def test_the_whole_universe_row_uses_every_diagnosis(self):
        s = self._result(0.05, 0.10, 0.15).summary()
        whole = s[(s["保有"] == "3ヶ月") & (s["レジーム"].str.startswith("全体"))]
        self.assertEqual(int(whole["件数"].iloc[0]), 600)


# ---------------------------------------------------------------------------
# 端から端まで（見本データ・小さく）
# ---------------------------------------------------------------------------

class EndToEnd(unittest.TestCase):

    def test_runs_and_attaches_returns(self):
        n = 700
        dates = pd.bdate_range("2023-01-02", periods=n)
        prices = pd.concat([
            price_frame(code, dates, [1000.0 + i * step for i in range(n)])
            for code, step in (("10000", 1.0), ("20000", -0.5))
        ], ignore_index=True)

        weeks = pd.date_range(end=dates[-1], periods=140, freq="W-FRI")
        margins = pd.concat([
            pd.DataFrame({
                D.COL_CODE: code, D.COL_DATE: weeks,
                D.COL_MARGIN_BUY: list(np.linspace(5000.0, 1000.0, 140)),
                D.COL_MARGIN_SELL: [0.0] * 140,
            }) for code in ("10000", "20000")
        ], ignore_index=True)

        info = pd.DataFrame({
            D.COL_CODE: ["10000", "20000"],
            D.COL_SECTOR17: ["9", "15"],
            D.COL_MKTCAP: [1000.0, 1000.0],
        })

        res = B.run_backtest(
            prices, margins, info, None, no_gate=True, top_n=2,
            freq="W-WED", verbose=False)

        self.assertTrue(len(res.rows) > 0)
        self.assertIn("ret_63", res.rows.columns)
        self.assertTrue(res.rows["ret_63"].notna().any())
        # 判断日はすべて実在の営業日
        self.assertTrue(set(res.rows[D.COL_DATE]) <= set(dates))

    def test_layer1_reuse_gives_the_same_answer_as_recomputing(self):
        # 使い回しは速度のためのもの。答えが変わってはいけない。
        n = 500
        dates = pd.bdate_range("2024-01-02", periods=n)
        prices = price_frame("10000", dates, [1000.0 + i for i in range(n)])
        weeks = pd.date_range(end=dates[-1], periods=100, freq="W-FRI")
        margins = pd.DataFrame({
            D.COL_CODE: "10000", D.COL_DATE: weeks,
            D.COL_MARGIN_BUY: list(np.linspace(5000.0, 1000.0, 100)),
            D.COL_MARGIN_SELL: [0.0] * 100,
        })
        info = pd.DataFrame({D.COL_CODE: ["10000"], D.COL_SECTOR17: ["9"],
                             D.COL_MKTCAP: [1000.0]})

        analyzer = D.SectorMomentumAnalyzer(
            sector_config=D.TopSectorConfig(top_n=1, foreign_gate=False))
        pl = D.DemandFlowPipeline(analyzer=analyzer)
        when = dates[-1]

        cached = D.build_layer1(analyzer, prices, margins, info)
        a = pl.run(prices, margins, info, None, as_of=when, layer1=cached)
        b = pl.run(prices, margins, info, None, as_of=when)

        self.assertEqual(a.top_sectors, b.top_sectors)
        self.assertEqual([v.regime for v in a.buy + a.avoid + a.watch],
                         [v.regime for v in b.buy + b.avoid + b.watch])


if __name__ == "__main__":
    unittest.main(verbosity=2)
