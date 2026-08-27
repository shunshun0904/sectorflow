"""
需給フロー投資システムのバックテスト
====================================

プロンプト版仕様書 A-1 は「エントリータイミングのミスを完全に排除する」を
目的に掲げている。それが起きているかどうかは、過去の各時点で診断を出して、
その後のリターンを見るしかない。

    python python/demand_flow_backtest.py --root data/jquants --years 2016 2026

何を測るか
----------
過去の判断日ごとに全銘柄を診断し、レジーム別に「その後 H 営業日の
リターン」を集める。比べるのは4つ。

    診断B   買い推奨          仕様書が「鉄板の仕込み」と呼ぶもの
    診断A   様子見
    診断C   厳禁              「エントリー厳禁」
    全体    その日に診断した全銘柄   ものさし

**合否は「下振れ」で見る。リターンで見てはいけない。**

仕様書 A-1 の目的は「高値掴みや底割れでの買いといった
エントリータイミングのミスを完全に排除すること」であって、リターンの
最大化ではない。10年の実測はその区別をはっきり示している。

    リターンの中央値   3ヶ月と1年で A と C の順序が入れ替わる
                       診断B の上乗せは 3ヶ月・6ヶ月で有意でない
    下振れ             3つの保有期間すべてで B < A < C
                       年ごとに見ても 9/10 年で B が「B以外」より低い

診断C は平均リターンがむしろ高い（値幅が大きいだけ）。リターンで測ると
「厳禁のはずの C が良い」と出て判定が逆になる。避けるべきものを避けて
いるかは、下振れで見るのが筋である。

リターンの順序も必ず出す。**合否には使わないが、消さない** ──
消すと「下振れで合格＝儲かる」と読まれる。上乗せが無いことは見えて
いないといけない。

先読みについて
--------------
バックテストで唯一きちんとやるべきことは「判断日より後のものを1つも
使わない」ことである。この実装では次の3つで担保している。

  株価      screen() が Date <= 判断日 で切る
  信用残    run() が 判断日 − 公表ラグ で切る
  業種・時価総額  _stocks_in_sectors が as-of で引く

いずれも demand_flow.py 側の仕組みで、ここで作り直してはいない。
リターンの計算だけがこのファイルの責任で、そこは判断日より後を見る
（見なければリターンにならない）。境界は「判断日の終値で買う」。

速度
----
Layer 1（MarginPressure と SectorStress）は判断日に依存しないので、
一度だけ計算して使い回す（build_layer1）。10年・週次520回で
65分 → 31分。

── 入力について ──
ここで使うのは実データである。乱数も合成データも使わない。
仕様書 §0 が禁じているのは「架空データの合成による手法の検証」で、
これはその逆 ── 実データで手法を検証するもの。
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import demand_flow as D   # noqa: E402


# ---------------------------------------------------------------------------
# 保有期間。営業日で数える
# ---------------------------------------------------------------------------

HORIZONS = {
    "3ヶ月": 63,
    "6ヶ月": 126,
    "1年": 250,
}

REGIME_ORDER = [D.REGIME_B, D.REGIME_A, D.REGIME_C]

# 「エントリーの失敗」の目安。これより悪くなった割合を比べる。
BIG_LOSS = -0.20

COL_DATE_ = D.COL_DATE


@dataclass
class BacktestResult:
    """判断日 × 銘柄 の診断と、その後のリターン。"""

    rows: pd.DataFrame          # [Date, Code, Sector17Code, Regime, ret_63, ...]
    judged: list[pd.Timestamp]  # 実際に診断できた判断日
    skipped: list[tuple]        # (判断日, 理由)

    def summary(self) -> pd.DataFrame:
        """レジーム × 保有期間 の中央値・勝率・件数。

        「測れた」列を必ず出す。保有期間が長いほど、データの終わりに
        近い判断日は先の株価が無くて測れない。1年の行だけ判断日の
        前半に偏る、ということが起きるので、その偏りを数字で見せる。
        隠すと「1年では効かない」のか「前半だけ見ている」のか区別が
        つかない。
        """
        out = []
        for name, h in HORIZONS.items():
            col = f"ret_{h}"
            if col not in self.rows.columns:
                continue
            for regime in REGIME_ORDER + ["全体"]:
                whole = (self.rows if regime == "全体"
                         else self.rows[self.rows["Regime"] == regime])
                s = whole[col].dropna()
                out.append({
                    "保有": name,
                    "レジーム": _label(regime),
                    "件数": len(s),
                    "測れた": len(s) / len(whole) if len(whole) else np.nan,
                    "中央値": s.median() if len(s) else np.nan,
                    "平均": s.mean() if len(s) else np.nan,
                    "勝率": (s > 0).mean() if len(s) else np.nan,
                })
        return pd.DataFrame(out)

    def coverage_note(self) -> str:
        """測れた期間が判断日の全体を覆っているか、1行で。"""
        lines = []
        for name, h in HORIZONS.items():
            col = f"ret_{h}"
            if col not in self.rows.columns:
                continue
            got = self.rows.loc[self.rows[col].notna(), COL_DATE_]
            if got.empty:
                lines.append(f"  {name}: 1件も測れていません")
                continue
            share = len(got) / len(self.rows)
            lines.append(
                f"  {name}: 判断日 {got.min():%Y-%m} 〜 {got.max():%Y-%m}"
                f"（全体の {share:.0%} が測れた）")
        return "\n".join(lines)

    def downside(self, threshold: float = BIG_LOSS) -> tuple[bool, str]:
        """本番に載せてよいか。**下振れ**が B < A < C の順に並んでいるか。

        ★ ここを「リターンの順序」で測ってはいけない。

        仕様書 A-1 の目的は「高値掴みや底割れでの買いといった
        エントリータイミングのミスを完全に排除すること」であって、
        リターンの最大化ではない。実際、10年で測ると:

          リターンの中央値   3ヶ月と1年で A と C の順序が入れ替わる
          下振れ             3つの保有期間すべてで B < A < C

        診断C は平均リターンが高い（値幅が大きいだけ）。リターンで測ると
        「厳禁のはずの C が良い」と出て、判定が逆になる。避けるべきものを
        避けられているかは、下振れで見るのが筋である。

        threshold より悪くなった割合を比べる。既定は −20%。
        """
        lines, all_ok = [], True
        for name, h in HORIZONS.items():
            col = f"ret_{h}"
            if col not in self.rows.columns:
                continue
            share, empty = {}, False
            for r in REGIME_ORDER:
                s = self.rows.loc[self.rows["Regime"] == r, col].dropna()
                if s.empty:
                    empty = True
                    break
                share[r] = float((s <= threshold).mean())
            if empty:
                lines.append(f"  {name}: 判定できません（どれかのレジームが空）")
                all_ok = False
                continue
            ok = share[D.REGIME_B] < share[D.REGIME_A] < share[D.REGIME_C]
            all_ok = all_ok and ok
            lines.append(
                f"  {name}: B {share[D.REGIME_B]:.2%} / A {share[D.REGIME_A]:.2%}"
                f" / C {share[D.REGIME_C]:.2%}   {'○' if ok else '✗ 順序が出ていない'}"
            )
        return all_ok, "\n".join(lines)

    def yearly_stability(self, horizon: int = 126,
                         threshold: float = BIG_LOSS) -> tuple[int, int, str]:
        """年ごとに、診断B が「B以外」より下振れが少なかったか。

        全期間の1つの数字だけだと、1回の相場で説明されていないかが
        分からない。2020年の暴落1回で順序が出ているのなら、それは
        「効いている」とは言わない。
        """
        col = f"ret_{horizon}"
        if col not in self.rows.columns:
            return 0, 0, "  （その保有期間の列がありません）"
        x = self.rows.dropna(subset=[col]).copy()
        if x.empty:
            return 0, 0, "  （測れた行がありません）"

        x["_y"] = pd.to_datetime(x[COL_DATE_]).dt.year
        lines, win, total = [], 0, 0
        for y, g in x.groupby("_y"):
            b = g.loc[g["Regime"] == D.REGIME_B, col]
            o = g.loc[g["Regime"] != D.REGIME_B, col]
            if b.empty or o.empty:
                continue
            rb, ro = float((b <= threshold).mean()), float((o <= threshold).mean())
            total += 1
            good = rb < ro
            win += good
            lines.append(f"  {y}  B {rb:6.1%} / B以外 {ro:6.1%}"
                         f"  {'○' if good else '✗'}   （B {len(b)} 件）")
        return win, total, "\n".join(lines)

    def return_note(self) -> str:
        """リターンの順序。**合否には使わない**が、必ず出す。

        ここを消すと、使う人が「下振れで合格＝儲かる」と読んでしまう。
        上乗せが無いことは、見えていないといけない。
        """
        lines = []
        for name, h in HORIZONS.items():
            col = f"ret_{h}"
            if col not in self.rows.columns:
                continue
            med, mean = {}, {}
            for r in REGIME_ORDER:
                s = self.rows.loc[self.rows["Regime"] == r, col].dropna()
                med[r] = s.median() if len(s) else np.nan
                mean[r] = s.mean() if len(s) else np.nan
            lines.append(
                f"  {name}  中央値 B {med[D.REGIME_B]:+.2%} / A {med[D.REGIME_A]:+.2%}"
                f" / C {med[D.REGIME_C]:+.2%}"
                f"   平均 B {mean[D.REGIME_B]:+.2%} / A {mean[D.REGIME_A]:+.2%}"
                f" / C {mean[D.REGIME_C]:+.2%}")
        return "\n".join(lines)


def _label(regime: str) -> str:
    return {D.REGIME_B: "診断B 買い推奨", D.REGIME_A: "診断A 様子見",
            D.REGIME_C: "診断C 厳禁", "全体": "全体（ものさし）"}.get(regime, regime)


# ---------------------------------------------------------------------------
# 先の株価
# ---------------------------------------------------------------------------

def forward_returns(
    prices: pd.DataFrame,
    horizons: dict[str, int] | None = None,
) -> pd.DataFrame:
    """銘柄ごとに H 営業日先のリターンを付けた表を返す。

    [Code, Date, ret_63, ret_126, ret_250]

    営業日で数えるので、その銘柄が実際に取引された日を数える。
    暦日で数えると、薄商いの銘柄ほど先の日付になる。

    上場廃止などで先の株価が無い銘柄は NaN。**除外はしない** ──
    除外すると「生き残った銘柄だけ」を見ることになる（生存バイアス）。
    NaN のまま中央値を取れば、その銘柄は勘定に入らないが、
    「何件が測れなかったか」は件数の差として残る。
    """
    horizons = horizons or HORIZONS
    p = prices[[D.COL_CODE, D.COL_DATE, D.COL_CLOSE]].copy()
    p[D.COL_CODE] = p[D.COL_CODE].astype(str)
    p[D.COL_DATE] = D._to_ns(p[D.COL_DATE])
    p = (p.dropna(subset=[D.COL_DATE, D.COL_CLOSE])
          .drop_duplicates([D.COL_CODE, D.COL_DATE], keep="last")
          .sort_values([D.COL_CODE, D.COL_DATE]))
    p = p[p[D.COL_CLOSE] > 0]

    g = p.groupby(D.COL_CODE, sort=False)[D.COL_CLOSE]
    for h in sorted(set(horizons.values())):
        p[f"ret_{h}"] = g.shift(-h) / p[D.COL_CLOSE] - 1.0

    return p.drop(columns=[D.COL_CLOSE])


def judgment_dates(
    prices: pd.DataFrame,
    freq: str = "W-WED",
    start: str | None = None,
    end: str | None = None,
    warmup_days: int = 400,
) -> list[pd.Timestamp]:
    """判断日を選ぶ。実際に市場が開いていた日だけを返す。

    freq の日が休場なら、その直前の営業日に寄せる。カレンダーに無い日を
    判断日にすると、その日の終値が存在せず全銘柄が診断不能になる。

    warmup_days ぶんは助走に使うので判断日にしない。価格帯別出来高の
    250営業日と、信用残の52週がそこで埋まる。
    """
    days = pd.Index(sorted(D._to_ns(prices[D.COL_DATE]).unique()))
    if len(days) == 0:
        return []

    first = days.min() + pd.Timedelta(days=warmup_days)
    lo = max(first, pd.Timestamp(start)) if start else first
    hi = pd.Timestamp(end) if end else days.max()

    wanted = pd.date_range(lo, hi, freq=freq)
    out = []
    for w in wanted:
        # その日以前の直近の営業日
        idx = days.searchsorted(w, side="right") - 1
        if idx < 0:
            continue
        d = days[idx]
        if d >= lo and d not in out:
            out.append(d)
    return out


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------

def run_backtest(
    prices: pd.DataFrame,
    margins: pd.DataFrame,
    info: pd.DataFrame,
    trading_flow: pd.DataFrame | None = None,
    *,
    dates: list[pd.Timestamp] | None = None,
    freq: str = "W-WED",
    start: str | None = None,
    end: str | None = None,
    top_n: int = 3,
    no_gate: bool = False,
    consecutive_weeks: int = 3,
    bin_size: float | None = 100.0,
    n_bins: int | None = None,
    lookback: int = 250,
    weighting: str = "mktcap",
    max_stocks_per_sector: int | None = None,
    verbose: bool = True,
) -> BacktestResult:
    """各判断日で診断し、その後のリターンを付けて返す。"""
    analyzer = D.SectorMomentumAnalyzer(
        sector_config=D.TopSectorConfig(
            top_n=top_n,
            foreign_gate=not no_gate,
            foreign_consecutive_weeks=consecutive_weeks,
        )
    )
    pipeline = D.DemandFlowPipeline(analyzer=analyzer)

    if verbose:
        print("Layer 1 を全期間ぶん計算します（判断日ごとには計算し直さない）...")
    t0 = time.time()
    layer1 = D.build_layer1(analyzer, prices, margins, info, weighting=weighting)
    if verbose:
        print(f"  {time.time() - t0:.1f}s  業種×日 {len(layer1.stress):,} 行")

    fwd = forward_returns(prices)
    ret_cols = [c for c in fwd.columns if c.startswith("ret_")]

    dates = dates if dates is not None else judgment_dates(
        prices, freq=freq, start=start, end=end)
    if verbose:
        print(f"判断日 {len(dates)} 回"
              f"（{dates[0]:%Y-%m-%d} 〜 {dates[-1]:%Y-%m-%d}）" if dates else "判断日なし")

    rows, judged, skipped = [], [], []
    t0 = time.time()
    for i, when in enumerate(dates, 1):
        r = pipeline.run(
            prices, margins, info, trading_flow, as_of=when,
            bin_size=bin_size, n_bins=n_bins, lookback=lookback,
            weighting=weighting, max_stocks_per_sector=max_stocks_per_sector,
            layer1=layer1,
        )
        verdicts = r.buy + r.avoid + r.watch
        if not verdicts:
            skipped.append((when, r.note or "診断0件"))
        else:
            judged.append(when)
            for v in verdicts:
                rows.append({
                    D.COL_DATE: when,
                    D.COL_CODE: v.code,
                    D.COL_SECTOR17: v.sector17,
                    "Regime": v.regime,
                    "CurrentPrice": v.diagnosis.current_price,
                    "MarginTrend": v.diagnosis.margin_trend,
                })
        if verbose and (i % 25 == 0 or i == len(dates)):
            el = time.time() - t0
            print(f"  {i}/{len(dates)}  {el:.0f}s"
                  f"  （残り約 {el / i * (len(dates) - i):.0f}s）")

    if not rows:
        return BacktestResult(
            rows=pd.DataFrame(columns=[D.COL_DATE, D.COL_CODE, "Regime"] + ret_cols),
            judged=judged, skipped=skipped)

    out = pd.DataFrame(rows)
    out = out.merge(fwd, on=[D.COL_CODE, D.COL_DATE], how="left")
    return BacktestResult(rows=out, judged=judged, skipped=skipped)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="需給フロー投資システムのバックテスト")
    ap.add_argument("--root", default="data/jquants")
    ap.add_argument("--years", type=int, nargs="+", default=None,
                    help="読む年。2つなら範囲（例: --years 2016 2026）")
    ap.add_argument("--flow", default=None,
                    help="投資部門別情報の CSV [Date, Section, NetBuyingAmount]。"
                         "省略時は root/raw/investor_type/ を読む")
    ap.add_argument("--market", default=D.MARKET_ALL_JP,
                    help=f"投資部門別情報の市場名。既定 {D.MARKET_ALL_JP}")
    ap.add_argument("--date-basis", choices=["published", "week_end"],
                    default="published")
    ap.add_argument("--freq", default="W-WED",
                    help="判断日の間隔。既定は毎週水曜（信用残の公表後）")
    ap.add_argument("--start", default=None)
    ap.add_argument("--end", default=None)
    ap.add_argument("--top-n", type=int, default=3)
    ap.add_argument("--no-gate", action="store_true",
                    help="Layer 2 のゲートを外す。フローがまだ無いとき用")
    ap.add_argument("--weeks", type=int, default=3)
    ap.add_argument("--bin-size", type=float, default=100.0)
    ap.add_argument("--n-bins", type=int, default=None)
    ap.add_argument("--lookback", type=int, default=250)
    ap.add_argument("--weighting", choices=["mktcap", "equal"], default="mktcap")
    ap.add_argument("--max-per-sector", type=int, default=None)
    ap.add_argument("--out", default=None, help="判断日×銘柄の明細 CSV")
    ap.add_argument("--out-summary", default=None, help="集計 CSV")
    a = ap.parse_args(argv)

    years = a.years
    if years and len(years) == 2:
        years = list(range(years[0], years[1] + 1))

    print(f"読み込み: {a.root}  年 {years}")
    frames = D.load_jquants_frames(a.root, years)
    for k, v in frames.items():
        print(f"  {k:8s} {len(v):>10,} 行"
              f"  {v[D.COL_DATE].min():%Y-%m-%d} .. {v[D.COL_DATE].max():%Y-%m-%d}")

    flow = None
    if a.flow:
        flow = pd.read_csv(a.flow)
        D._require_columns(flow, [D.COL_DATE, D.COL_SECTION, D.COL_NET_BUY],
                           f"backtest({a.flow})")
        src = a.flow
    else:
        flow = D.load_trading_flow(a.root, market=a.market,
                                   date_basis=a.date_basis)
        src = f"{a.root}/raw/investor_type（{a.market}/{a.date_basis}）"

    if flow is not None:
        f = flow[flow[D.COL_SECTION].astype(str) == D.SECTION_FOREIGN]
        print(f"フロー: {src}")
        print(f"  海外投資家 {len(f):,} 週"
              f"  {pd.to_datetime(f[D.COL_DATE]).min():%Y-%m-%d}"
              f" .. {pd.to_datetime(f[D.COL_DATE]).max():%Y-%m-%d}")
    elif not a.no_gate:
        print("\n注意: フローが無いので Layer 2 のゲートは閉じたままです。")
        print("      Layer 1+3 だけで測るなら --no-gate を付けてください。")

    print()
    res = run_backtest(
        frames["prices"], frames["margins"], frames["info"], flow,
        freq=a.freq, start=a.start, end=a.end, top_n=a.top_n,
        no_gate=a.no_gate, consecutive_weeks=a.weeks,
        bin_size=None if a.n_bins else a.bin_size, n_bins=a.n_bins,
        lookback=a.lookback, weighting=a.weighting,
        max_stocks_per_sector=a.max_per_sector,
    )

    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        res.rows.to_csv(a.out, index=False)
    summary = res.summary()
    if a.out_summary:
        Path(a.out_summary).parent.mkdir(parents=True, exist_ok=True)
        summary.to_csv(a.out_summary, index=False)

    print()
    print(f"診断できた判断日 {len(res.judged)} 回 / 飛ばした {len(res.skipped)} 回")
    if res.skipped:
        why = pd.Series([s[1][:40] for s in res.skipped]).value_counts()
        for reason, n in why.items():
            print(f"  {n:>4} 回  {reason}")
    print(f"診断×銘柄 {len(res.rows):,} 件")

    if len(res.rows):
        print()
        fmt = summary.copy()
        for c in ("中央値", "平均", "勝率"):
            fmt[c] = fmt[c].map(lambda x: f"{x:+.2%}" if pd.notna(x) else "―")
        fmt["測れた"] = fmt["測れた"].map(lambda x: f"{x:.0%}" if pd.notna(x) else "―")
        print(fmt.to_string(index=False))

        print()
        print("測れた範囲（保有期間が長いほど、終わりに近い判断日は測れない）:")
        print(res.coverage_note())

        print()
        print("【合否】下振れ ── -20% 以下になった割合が B < A < C か")
        print("（低いほど良い。仕様書 A-1 の目的は『エントリーのミスの排除』）")
        ok, lines = res.downside()
        print(lines)

        win, total, yearly = res.yearly_stability()
        print()
        print(f"年ごとの安定性（6ヶ月）: 診断B が「B以外」より下振れが少なかった年"
              f" {win}/{total}")
        print(yearly)
        stable = total > 0 and win / total >= 0.8

        print()
        print("【参考】リターン ── 合否には使わない")
        print(res.return_note())
        print()
        print("  ↑ 診断B にリターンの上乗せは、ほぼありません。平均はむしろ低い")
        print("    ことがあります（値幅の小さい銘柄を選ぶため）。このシステムは")
        print("    「儲けを増やす道具」ではなく「失敗を減らす道具」です。")

        print()
        if ok and stable:
            print("○ 下振れの順序が出ていて、年ごとにも安定しています。")
            print("  これは「エントリーの失敗が減っている」ことであって、")
            print("  「リターンが上がる」ことではありません。")
        elif ok:
            print("△ 全期間では順序が出ていますが、年ごとの安定性が足りません")
            print(f"  （{win}/{total}、8割が目安）。1回の相場で説明されていないか")
            print("  確かめてください。")
        else:
            print("✗ 下振れの順序が出ていません。本番に載せる前に、診断の向きか")
            print("  実装の先読みを疑ってください。")

    if a.out:
        print(f"\n明細: {a.out}")
    if a.out_summary:
        print(f"集計: {a.out_summary}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
