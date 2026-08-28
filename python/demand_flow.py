"""
需給フロー投資システム
======================

仕様書は2つある。docs/demand_flow_spec.md に両方が入っている。

    プロンプト版  元の文章。3レイヤーの連動と、細かい条件はこちらが持つ
    SDD 版        そこから生成した構造化仕様。型と数式はこちらが持つ

食い違うところはプロンプト版を採る（そちらが元だから）。実際に食い違ったのは
診断B の下限（プロンプト版 +1%、SDD 版は下限なし）と、海外投資家の
3週連続買い越し（SDD 版はこの条件ごと落ちていた）の2点。どちらも引数で
SDD 版の挙動に戻せる。

このモジュールは I/O をしない。DataFrame を受け取って DataFrame を返す。
実データ（data/jquants/ の parquet）を仕様書の語彙に直す変換は
「実データとの接続」節に、ディスクから読んで回す口は最後の
「自動出力」節にまとめてある。

構成
----
    SectorMomentumAnalyzer   Layer 1 & 2  業種別の信用需給ストレスと
                                          海外投資家フローのゲート
    VolumeProfileDiagnoser   Layer 3      価格帯別出来高と3段階診断
    DemandFlowPipeline       連動         Layer 1→2→3 を1本に通す
                                          （run）／Layer 3 だけ（screen）

3レイヤーは独立したインジケーターではなく、段階的な絞り込みである。

    全業種 ─(Layer 1: 信用需給ストレスで上位N業種)─→ 上位業種
           ─(Layer 2: 海外投資家の3週連続買い越し)─→ ゲート開／閉
           ─(Layer 3: その業種の銘柄だけを診断)───→ 買い推奨リスト

Layer 3 に渡るのは Layer 1-2 を通った業種の銘柄だけ。ここを切ると
「強いセクターの土俵に立つ」が効かなくなり、全銘柄から診断B を拾う
だけの別物になる。

    python python/demand_flow.py screen --root data/jquants --out buy.csv

★ 仕様書のスキーマと実 API の食い違い（2026-08-20 実測）
--------------------------------------------------------
仕様書 §2.1 のフィールド名は、J-Quants V2 の実レスポンスと一致しない。
実測値は jquants_fetch.py の冒頭に記録がある。対応は次のとおり。

    仕様書 §2.1                    実 API (V2)        備考
    ---------------------------    ---------------    ------------------------
    AdjustmentClose                AdjC               一致
    AdjustmentVolume               AdjVo              一致
    Sector17Code                   S17                master 側
    CompanyName                    CoName             master 側
    MarginBuyBalance               LongVol            ★ 株数。金額ではない
    MarginSellBalance              ShrtVol            ★ 株数。金額ではない
    MarketCapitalization           MktCap             ★ master ではなく日足側

このうち後ろ2つは、実装の意味を変えるので個別に書いておく。

1. 信用残高は「株数」である
   仕様書は MarginBuyBalance を Float としか書いていないが、実物は株数
   （ShrtVol / LongVol）で、金額ではない。§3.1 の式は これを
   MeanVolume20D（株数）で割るので、単位が消えて「何日分の出来高に
   相当する信用残か」という無次元量になる。これは意図として筋が通って
   いるので、株数のまま使う。もし金額に直してから割ると、分子だけが
   円・分母が株数になり、株価水準の高い銘柄ほど大きく出る別物になる。

2. 時価総額は日足に付いている
   仕様書は MarketCapitalization を JQuantsListedInfo（= master）の
   フィールドとして定義しているが、実物は master に無く、日足
   （daily_quotes.MktCap）に日付ごとに付いている。
   これは仕様書より良い。静的な時価総額で過去を加重すると、
   その後に大きくなった銘柄の重みを過去に持ち込むことになる
   （先読み）。本実装は info に Date 列があれば時点別の重みとして
   as-of 結合し、無ければ仕様書どおり静的に扱う。

3. 投資部門別情報は、業種別ではない
   §3.1 の filter_top_sectors は「海外投資家のフローと結合して」と
   書いているが、投資部門別売買状況は市場区分（プライム等）ごとの
   集計で、17業種の内訳を持たない。したがって業種ごとに結合する
   ことはできない。本実装では市場全体のゲート（海外投資家が売り越し
   なら候補を出さない）として使う。§3.1 に数式が無い箇所なので、
   これは仕様の解釈であって仕様そのものではない。
   なお、このリポジトリには投資部門別情報の取得口がまだ無い
   （jquants_fetch.py の ENDPOINTS に候補すら入っていない）。
   filter_top_sectors は DataFrame を受け取る形なので単体では動くが、
   実データで通すには先にエンドポイントの probe が要る。

★ 公表ラグについて（仕様書に記述が無い）
----------------------------------------
信用取引週末残高は金曜時点の残高で、公表は翌週水曜（3営業日後）。
金曜の日付でそのまま結合すると、月曜の判断に水曜公表の数字を使う
ことになり、バックテストだけが儲かる。既定では公表日まで遅らせる
（publication_lag_days=5）。0 を渡せば仕様書の字面どおりになる。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# 仕様書 §2.1 の語彙。実 API の列名との対応は冒頭の表を見ること。
# ---------------------------------------------------------------------------

COL_CODE = "Code"
COL_DATE = "Date"
COL_CLOSE = "AdjustmentClose"
COL_VOLUME = "AdjustmentVolume"
COL_MARGIN_BUY = "MarginBuyBalance"
COL_MARGIN_SELL = "MarginSellBalance"
COL_SECTOR17 = "Sector17Code"
COL_MKTCAP = "MarketCapitalization"
COL_SECTION = "Section"
COL_NET_BUY = "NetBuyingAmount"
# その週の数字が実際に読めるようになった日（公表日）。
# Date（集計週）とは別物。同じ公表日に2週ぶんが載ることがあるので、
# 公表日を行の識別子にしてはいけない。
COL_AVAILABLE = "AvailableFrom"

COL_PRESSURE = "MarginPressure"
COL_MEANVOL = "MeanVolume20D"
COL_STRESS = "SectorMarginStress"

# §2.1 JQuantsInvestorTradingFlow.Section の allowed
SECTION_FOREIGN = "Foreign"
SECTION_INDIVIDUAL = "Individual"
SECTION_TRUSTBANK = "TrustBank"
SECTIONS_ALLOWED = (SECTION_FOREIGN, SECTION_INDIVIDUAL, SECTION_TRUSTBANK)

# §3.2 Regime Classification Rules
REGIME_A = "REGIME_A"
REGIME_B = "REGIME_B"
REGIME_C = "REGIME_C"

REGIME_LABELS = {
    REGIME_A: "🔄 診断A: 出来高集中地帯の内部（揉み合い・方向感模索）",
    REGIME_B: "🛡️ 診断B: 支持帯の上（鉄板の仕込み・追撃期）",
    REGIME_C: "⚠️ 診断C: シコリ割れ（下落トレンド・見送り）",
}

REGIME_ACTIONS = {
    REGIME_A: "HOLD_OR_WATCH",
    REGIME_B: "BUY_SIGNAL",
    REGIME_C: "STRONG_AVOID",
}

# §4 の margin_buy_trend の語彙。仕様書は 'DECREASING' しか名指ししていない。
TREND_DECREASING = "DECREASING"
TREND_INCREASING = "INCREASING"
TREND_FLAT = "FLAT"
TREND_UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# 共通の下ごしらえ
# ---------------------------------------------------------------------------

def _require_columns(df: pd.DataFrame, cols: Sequence[str], who: str) -> None:
    missing = [c for c in cols if c not in df.columns]
    if missing:
        raise KeyError(
            f"{who}: 列が足りません {missing}。"
            f" 渡された列は {list(df.columns)}。"
            " 実 API の列名（AdjC / AdjVo / LongVol / ShrtVol / S17 / MktCap）を"
            " そのまま渡していませんか。from_jquants_* を通してください。"
        )


def _to_ns(s: pd.Series) -> pd.Series:
    """日付を datetime64[ns] に寄せる。

    merge_asof は左右の時刻の刻みが揃っていないと落ちる。parquet から
    読むと [us]、pd.Timestamp から作ると [ns] になって、ここで実際に
    落ちたことがある（jquants_fetch.py の _stock_daily_with_sector も同じ）。
    """
    return pd.to_datetime(s).astype("datetime64[ns]")


def _safe_divide(num: pd.Series, den: pd.Series) -> pd.Series:
    """0 除算を inf ではなく NaN にする。

    inf のまま業種集計に入れると、その業種の加重平均がまるごと inf に
    なって、順位表の一番上か一番下に居座る。例外も出ないので気づかない。
    """
    den = den.where((den != 0) & den.notna())
    return num / den


# ---------------------------------------------------------------------------
# §3.1  Layer 1 & 2: SectorMomentumAnalyzer
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MarginPressureConfig:
    """calculate_margin_pressure の設定。

    volume_window
        §3.1 の MeanVolume20D の窓。仕様書は 20 固定。
    min_periods
        窓が埋まっていない期間をどう扱うか。None なら volume_window と
        同じ（＝20本揃うまで NaN）。仕様書の式は20項の総和なので、
        既定は「揃うまで出さない」。
    publication_lag_days
        信用残高が実際に公表されるまでの暦日数。金曜時点の残高は
        翌週水曜（3営業日後 ＝ 暦5日後）に出る。0 にすると仕様書の
        字面どおり、金曜の残高を金曜の判断に使う（先読み）。
    """

    volume_window: int = 20
    min_periods: int | None = None
    publication_lag_days: int = 5

    def periods(self) -> int:
        return self.volume_window if self.min_periods is None else self.min_periods


@dataclass(frozen=True)
class TopSectorConfig:
    """filter_top_sectors の設定。

    ★ ここは仕様書に数式が無い。以下はすべて解釈である。

    top_n
        返す業種数。
    ascending
        SectorMarginStress の小さい順に採るか。
        MarginPressure = (信用買残 - 信用売残) / 出来高 なので、
        大きい ＝ 買い残が厚い ＝ 戻り売り圧力（シコリ）が重い。
        §3.2 の診断Bも「信用買い残が減っている（需給が軽い）」ときに
        買いとしているので、小さいほど良い。既定は昇順。
    foreign_gate
        Layer 2。海外投資家の買い越しが続いていなければ候補を出さない。
        投資部門別情報は業種別の内訳を持たないので、業種ごとの結合は
        できない。市場全体のゲートとしてのみ使える。
    foreign_consecutive_weeks
        「3週連続で買い越しているか」（プロンプト版 ロジック②）。
        直近の公表済み N 週がすべて閾値を超えていることを見る。
        SDD 版はこの条件を落としていて、最新1週だけになっていた。
        1 を渡せば最新1週だけの判定に戻る。
    min_foreign_net_buying
        ゲートの閾値。既定 0.0（売り越しなら止める）。
    flow_publication_lag_days
        投資部門別情報の公表ラグ（暦日）。週次で、翌週木曜に出る。
    require_flow
        フローが足りないときにどうするか。True なら空を返す
        （metadata の Fail-Safe に倒す）。False ならゲートを素通り。
        「3週ぶん揃っていない」も足りない側に数える ── 2週しか無いのに
        通すと、上場直後や取得直後に必ず買いが出る。
    """

    top_n: int = 3
    ascending: bool = True
    foreign_gate: bool = True
    foreign_section: str = SECTION_FOREIGN
    foreign_consecutive_weeks: int = 3
    min_foreign_net_buying: float = 0.0
    flow_publication_lag_days: int = 6
    require_flow: bool = True


def _flow_available_from(f: pd.DataFrame, lag_days: int) -> pd.Series:
    """その週の数字がいつから読めたかを返す。

    AvailableFrom（実際の公表日）があればそれを使い、無い行だけ
    週末 + lag_days で見積もる。実物があるのに見積もりを使う理由は無い。
    """
    est = f[COL_DATE] + pd.Timedelta(days=lag_days)
    if COL_AVAILABLE not in f.columns:
        return est
    return _to_ns(f[COL_AVAILABLE]).fillna(est)


class SectorMomentumAnalyzer:
    """§3.1 17業種別の信用需給ストレスを計算し、上位セクターを抽出する。"""

    def __init__(
        self,
        pressure_config: MarginPressureConfig | None = None,
        sector_config: TopSectorConfig | None = None,
    ) -> None:
        self.pressure_config = pressure_config or MarginPressureConfig()
        self.sector_config = sector_config or TopSectorConfig()

    # -- Layer 1 ------------------------------------------------------------

    def calculate_margin_pressure(
        self,
        prices: pd.DataFrame,
        margins: pd.DataFrame,
        keep_inputs: bool = False,
    ) -> pd.DataFrame:
        """銘柄別マージンプレッシャーを日次で返す。

        Parameters
        ----------
        prices
            [Code, Date, AdjustmentVolume]（AdjustmentClose は任意）。日次。
        margins
            [Code, Date, MarginBuyBalance, MarginSellBalance]。週次（金曜）。
        keep_inputs
            True なら結合した信用残高の列も残す。既定 False（仕様書の
            出力どおり4列だけ）。

        Returns
        -------
        [Code, Date, MarginPressure, MeanVolume20D]

        週次の残高を日次の株価に載せるので、Date は株価側の日付になる。
        結合は as-of（backward）で、その日に公表済みの直近の残高を当てる。
        公表ラグの扱いは MarginPressureConfig を見ること。
        """
        cfg = self.pressure_config
        _require_columns(prices, [COL_CODE, COL_DATE, COL_VOLUME],
                         "calculate_margin_pressure(prices)")
        _require_columns(margins, [COL_CODE, COL_DATE, COL_MARGIN_BUY, COL_MARGIN_SELL],
                         "calculate_margin_pressure(margins)")

        p = prices[[COL_CODE, COL_DATE, COL_VOLUME]].copy()
        p[COL_DATE] = _to_ns(p[COL_DATE])
        p[COL_CODE] = p[COL_CODE].astype(str)
        p = p.dropna(subset=[COL_DATE]).sort_values([COL_CODE, COL_DATE])
        # 同じ銘柄・同じ日が2行あると rolling が二重に数える。
        p = p.drop_duplicates([COL_CODE, COL_DATE], keep="last")

        # MeanVolume20D。銘柄をまたいで窓が漏れないよう groupby してから rolling。
        p[COL_MEANVOL] = (
            p.groupby(COL_CODE, sort=False)[COL_VOLUME]
            .transform(lambda s: s.rolling(cfg.volume_window,
                                           min_periods=cfg.periods()).mean())
        )

        m = margins[[COL_CODE, COL_DATE, COL_MARGIN_BUY, COL_MARGIN_SELL]].copy()
        m[COL_DATE] = _to_ns(m[COL_DATE])
        m[COL_CODE] = m[COL_CODE].astype(str)
        m = m.dropna(subset=[COL_DATE])
        # 「いつから使ってよいか」。ここを Date のままにすると先読みになる。
        m["_available_from"] = m[COL_DATE] + pd.Timedelta(days=cfg.publication_lag_days)
        m = (m.drop(columns=[COL_DATE])
               .drop_duplicates([COL_CODE, "_available_from"], keep="last")
               .sort_values("_available_from"))

        left = p.sort_values(COL_DATE)
        joined = pd.merge_asof(
            left, m,
            left_on=COL_DATE, right_on="_available_from",
            by=COL_CODE, direction="backward",
        )

        joined[COL_PRESSURE] = _safe_divide(
            joined[COL_MARGIN_BUY] - joined[COL_MARGIN_SELL],
            joined[COL_MEANVOL],
        )

        out_cols = [COL_CODE, COL_DATE, COL_PRESSURE, COL_MEANVOL]
        if keep_inputs:
            out_cols += [COL_MARGIN_BUY, COL_MARGIN_SELL]
        return (joined[out_cols]
                .sort_values([COL_CODE, COL_DATE])
                .reset_index(drop=True))

    # -- Layer 2 ------------------------------------------------------------

    def aggregate_sector_stress(
        self,
        joined_df: pd.DataFrame,
        info: pd.DataFrame,
        weighting: str = "mktcap",
    ) -> pd.DataFrame:
        """業種別の時価総額加重平均ストレスを返す。

        Parameters
        ----------
        joined_df
            calculate_margin_pressure の出力（[Code, Date, MarginPressure, ...]）。
        info
            [Code, Sector17Code, MarketCapitalization]。
            Date 列があれば時点別の業種・時価総額として as-of 結合する
            （実 API の MktCap は日足に付いているので、こちらが本筋）。
        weighting
            'mktcap'（時価総額加重、既定）か 'equal'（単純平均）。
            プロンプト版 ロジック① が「時価総額加重平均（または単純平均）」
            としているので両方できる。

            単純平均にすると、時価総額の小さい銘柄も1票になる。業種の
            「多くの銘柄で需給が軽くなっているか」を見たいときはこちら。
            加重だと業種内の1〜2銘柄でほぼ決まる（電機・精密のように
            上位が突出している業種では顕著）。

        Returns
        -------
        [Sector17Code, Date, SectorMarginStress]

        MarginPressure か重みが欠けている銘柄は、その日その業種の計算から
        外す。外さずに NaN のまま総和を取ると、1銘柄の欠損で業種全体が
        NaN になって順位表から消える。
        """
        _require_columns(joined_df, [COL_CODE, COL_DATE, COL_PRESSURE],
                         "aggregate_sector_stress(joined_df)")
        _require_columns(info, [COL_CODE, COL_SECTOR17, COL_MKTCAP],
                         "aggregate_sector_stress(info)")

        left = joined_df[[COL_CODE, COL_DATE, COL_PRESSURE]].copy()
        left[COL_DATE] = _to_ns(left[COL_DATE])
        left[COL_CODE] = left[COL_CODE].astype(str)
        left = left.dropna(subset=[COL_DATE])

        right = info.copy()
        right[COL_CODE] = right[COL_CODE].astype(str)
        right[COL_SECTOR17] = right[COL_SECTOR17].astype(str)

        if COL_DATE in right.columns:
            # 時点別。業種変更も時価総額の変化も、その日のものを使う。
            right[COL_DATE] = _to_ns(right[COL_DATE])
            right = (right[[COL_CODE, COL_DATE, COL_SECTOR17, COL_MKTCAP]]
                     .dropna(subset=[COL_DATE])
                     .drop_duplicates([COL_CODE, COL_DATE], keep="last")
                     .sort_values(COL_DATE))
            merged = pd.merge_asof(
                left.sort_values(COL_DATE), right,
                on=COL_DATE, by=COL_CODE, direction="backward",
            )
        else:
            right = (right[[COL_CODE, COL_SECTOR17, COL_MKTCAP]]
                     .drop_duplicates([COL_CODE], keep="last"))
            merged = left.merge(right, on=COL_CODE, how="left")

        if weighting not in ("mktcap", "equal"):
            raise ValueError(f"weighting は 'mktcap' か 'equal': {weighting!r}")

        need = [COL_SECTOR17, COL_PRESSURE]
        if weighting == "mktcap":
            need.append(COL_MKTCAP)
        merged = merged.dropna(subset=need)
        if weighting == "mktcap":
            merged = merged[merged[COL_MKTCAP] > 0]
        else:
            # 単純平均は全員1票。時価総額が欠けている銘柄も数える。
            merged = merged.assign(**{COL_MKTCAP: 1.0})
        if merged.empty:
            return pd.DataFrame(columns=[COL_SECTOR17, COL_DATE, COL_STRESS])

        merged["_wx"] = merged[COL_PRESSURE] * merged[COL_MKTCAP]
        g = merged.groupby([COL_SECTOR17, COL_DATE], sort=True).agg(
            _num=("_wx", "sum"), _den=(COL_MKTCAP, "sum"),
        ).reset_index()
        g[COL_STRESS] = _safe_divide(g["_num"], g["_den"])

        return (g[[COL_SECTOR17, COL_DATE, COL_STRESS]]
                .sort_values([COL_DATE, COL_SECTOR17])
                .reset_index(drop=True))

    # -- 上位セクターの抽出 -------------------------------------------------

    def filter_top_sectors(
        self,
        sector_stress: pd.DataFrame,
        trading_flow: pd.DataFrame,
        as_of: pd.Timestamp | str | None = None,
    ) -> list[str]:
        """上位セクターの Sector17Code を返す。

        Parameters
        ----------
        sector_stress
            aggregate_sector_stress の出力。
        trading_flow
            [Date, Section, NetBuyingAmount]。市場全体の投資部門別フロー。
        as_of
            判断日。None なら sector_stress の最終日。

        Returns
        -------
        Sector17Code のリスト（最大 top_n 件）。
        海外投資家が売り越しならば空リスト。

        ★ 仕様書 §3.1 にこの関数の数式は無い。順位付けの向き、ゲートの
        置き方、閾値はすべて TopSectorConfig の既定値であって、
        仕様から導いたものではない。
        """
        cfg = self.sector_config
        _require_columns(sector_stress, [COL_SECTOR17, COL_DATE, COL_STRESS],
                         "filter_top_sectors(sector_stress)")

        if sector_stress.empty:
            return []

        s = sector_stress.copy()
        s[COL_DATE] = _to_ns(s[COL_DATE])
        s = s.dropna(subset=[COL_DATE, COL_STRESS])
        if s.empty:
            return []

        when = pd.Timestamp(as_of) if as_of is not None else s[COL_DATE].max()
        today = s[s[COL_DATE] == when]
        if today.empty:
            # ちょうどその日が無ければ、それ以前の直近の日を使う
            earlier = s[s[COL_DATE] <= when]
            if earlier.empty:
                return []
            when = earlier[COL_DATE].max()
            today = s[s[COL_DATE] == when]

        if cfg.foreign_gate and not self._foreign_flow_is_positive(trading_flow, when):
            return []

        ranked = today.sort_values([COL_STRESS, COL_SECTOR17],
                                   ascending=[cfg.ascending, True])
        return ranked[COL_SECTOR17].astype(str).head(cfg.top_n).tolist()

    def foreign_flow_streak(
        self,
        trading_flow: pd.DataFrame,
        when: pd.Timestamp | str | None = None,
    ) -> int:
        """判断日の時点で、海外投資家が何週連続で買い越しているかを返す。

        公表済みの週だけを新しいほうから数え、閾値を割った週で止める。
        「公表済み」は AvailableFrom（実際の公表日）で判定し、それが
        無い行だけ Date + flow_publication_lag_days で見積もる。

        週次データが飛んでいても「連続」と数える点は承知しておくこと。
        欠測を挟んで数えないようにするには、呼ぶ側で埋めてから渡す。
        """
        cfg = self.sector_config
        if trading_flow is None or len(trading_flow) == 0:
            return 0

        _require_columns(trading_flow, [COL_DATE, COL_SECTION, COL_NET_BUY],
                         "foreign_flow_streak(trading_flow)")
        f = trading_flow.copy()
        f[COL_DATE] = _to_ns(f[COL_DATE])
        f = f[f[COL_SECTION].astype(str) == cfg.foreign_section]
        f = f.dropna(subset=[COL_DATE, COL_NET_BUY])
        if f.empty:
            return 0

        f["_available_from"] = _flow_available_from(f, cfg.flow_publication_lag_days)
        if when is not None:
            f = f[f["_available_from"] <= pd.Timestamp(when)]
        if f.empty:
            return 0

        f = f.sort_values("_available_from").drop_duplicates(COL_DATE, keep="last")
        streak = 0
        for value in reversed(f[COL_NET_BUY].tolist()):
            if value > cfg.min_foreign_net_buying:
                streak += 1
            else:
                break
        return streak

    def _foreign_flow_is_positive(
        self,
        trading_flow: pd.DataFrame,
        when: pd.Timestamp,
    ) -> bool:
        """Layer 2 のゲート。N週連続の買い越しが確認できたか。"""
        cfg = self.sector_config
        need = max(1, cfg.foreign_consecutive_weeks)

        if trading_flow is None or len(trading_flow) == 0:
            return not cfg.require_flow

        _require_columns(trading_flow, [COL_DATE, COL_SECTION, COL_NET_BUY],
                         "filter_top_sectors(trading_flow)")

        # 観測そのものが N 週ぶん無いなら「確認できていない」。
        # 連続が途切れて 0 になったのとは別だが、どちらも通さない。
        available = self._published_foreign_rows(trading_flow, when)
        if len(available) < need:
            return not cfg.require_flow

        return self.foreign_flow_streak(trading_flow, when) >= need

    def _published_foreign_rows(
        self,
        trading_flow: pd.DataFrame,
        when: pd.Timestamp,
    ) -> pd.DataFrame:
        cfg = self.sector_config
        f = trading_flow.copy()
        f[COL_DATE] = _to_ns(f[COL_DATE])
        f = f[f[COL_SECTION].astype(str) == cfg.foreign_section]
        f = f.dropna(subset=[COL_DATE, COL_NET_BUY])
        if f.empty:
            return f
        f["_available_from"] = _flow_available_from(f, cfg.flow_publication_lag_days)
        return f[f["_available_from"] <= when].drop_duplicates(COL_DATE, keep="last")


# ---------------------------------------------------------------------------
# §3.2  Layer 3: VolumeProfileDiagnoser
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RegimeConfig:
    """diagnose_regime / classify_margin_trend の設定。

    lower_band
        診断B の下限。プロンプト版仕様書は「POC のすぐ上（+1%〜+5%）」
        と書いており、下限が 1% ある。SDD 版 §3.2 の条件式
        （poc_bin.right < current_price）は下限を落としてしまっていて、
        POC の +0.01% でも買いになる。プロンプト版のほうが元なので
        こちらを採る。0.0 を渡せば SDD 版の字面どおりになる。
    upper_band
        診断B の上限。「+5%」。両版とも同じ。
    trend_lookback
        §4 の「過去1年間」。信用残高は週次なので 52 本。
    trend_bottom_pct / trend_top_pct
        §4 の「ボトム20%以下」。上側は対称に 80%。
    trend_min_periods
        判定に要る観測数。None なら trend_lookback と同じ（＝52週揃うまで
        'UNKNOWN'）。§4 は「過去1年間のボトム20%」なので、1年ぶん無いなら
        それは別のものを測っている。明示的に下げれば短い窓でも判定するが、
        そのとき出る 'DECREASING' は「過去1年の下位20%」ではない。
    """

    lower_band: float = 0.01
    upper_band: float = 0.05
    trend_lookback: int = 52
    trend_bottom_pct: float = 0.20
    trend_top_pct: float = 0.80
    trend_min_periods: int | None = None

    def periods(self) -> int:
        return self.trend_lookback if self.trend_min_periods is None \
            else self.trend_min_periods


class VolumeProfileDiagnoser:
    """§3.2 価格帯別出来高から POC を出し、需給レジームを3段階で診断する。"""

    def __init__(self, config: RegimeConfig | None = None) -> None:
        self.config = config or RegimeConfig()

    # -- 価格帯別出来高 -----------------------------------------------------

    def calculate_profile(
        self,
        ticker_df: pd.DataFrame,
        bin_size: float | None = None,
        n_bins: int | None = None,
    ) -> tuple[pd.DataFrame, float]:
        """価格帯別出来高と POC の中央値を返す。

        Parameters
        ----------
        ticker_df
            [AdjustmentClose, AdjustmentVolume]。1銘柄ぶん。
        bin_size
            価格帯の幅（円）。SDD 版 §3.2 のインターフェイスはこちら。
        n_bins
            価格レンジ（Min〜Max）の分割数。プロンプト版 ロジック③の
            「N 分割（例：30〜50ビン）」はこちら。

        bin_size と n_bins は、どちらか一方だけを渡すこと。

        Returns
        -------
        (profile, poc_mid_price)
            profile : [PriceBin, VolumeSum]。PriceBin は pd.Interval
                      （closed='left'）で、価格の昇順。
            poc_mid_price : 出来高が最大の価格帯の中央値。

        ★ 2つの刻み方は性質が違う。

        bin_size（既定・推奨）
            境界を bin_size の倍数に固定する。1日足しても境界は動かない。
        n_bins
            境界がデータの Min〜Max に貼り付くので、**新高値か新安値が
            1本出るだけで全部の境界が動き、POC が別の価格に移る。**
            昨日「POC は 2,050円」と言ったのに、今日は同じ過去データで
            「2,080円」になる。毎日回して同じ銘柄を追う使い方だと、
            これは効いてくる。分割数を仕様書どおりにしたいとき用。

        出来高が最大の帯が複数あるときは、価格の低いほうを採る。
        """
        _require_columns(ticker_df, [COL_CLOSE, COL_VOLUME], "calculate_profile(ticker_df)")
        if (bin_size is None) == (n_bins is None):
            raise ValueError(
                "bin_size と n_bins は、どちらか一方だけを渡してください"
                f"（bin_size={bin_size!r}, n_bins={n_bins!r}）。"
            )

        d = ticker_df[[COL_CLOSE, COL_VOLUME]].copy()
        d = d[np.isfinite(d[COL_CLOSE]) & np.isfinite(d[COL_VOLUME])]
        d = d[d[COL_CLOSE] > 0]
        if d.empty:
            raise ValueError(
                "calculate_profile: 有効な行がありません。"
                " AdjustmentClose と AdjustmentVolume が両方とも数値で、"
                " 終値が正である行が要ります。"
            )

        if n_bins is not None:
            profile = self._profile_by_count(d, int(n_bins))
        else:
            profile = self._profile_by_width(d, float(bin_size))

        # idxmax は最初に現れた最大値の位置を返す。profile は価格の昇順
        # なので、同点なら価格の低いほうになる。
        poc_row = profile.loc[profile["VolumeSum"].idxmax()]
        poc_bin: pd.Interval = poc_row["PriceBin"]
        poc_mid_price = float((poc_bin.left + poc_bin.right) / 2.0)

        return profile, poc_mid_price

    @staticmethod
    def _profile_by_width(d: pd.DataFrame, bin_size: float) -> pd.DataFrame:
        """幅を決めて刻む。境界は bin_size の倍数に固定する。

        データの最小値から刻むと、1日足すだけで全部の境界が動いて POC が
        別の帯に移る。同じ銘柄を毎日診断するのに、昨日と今日で帯が違っては
        話にならない。
        """
        if not np.isfinite(bin_size) or bin_size <= 0:
            raise ValueError(f"bin_size は正の有限値である必要があります: {bin_size!r}")

        d = d.copy()
        d["_bin"] = np.floor(d[COL_CLOSE].to_numpy(dtype=float) / bin_size).astype(np.int64)

        agg = (d.groupby("_bin", sort=True)[COL_VOLUME]
                 .sum()
                 .reset_index()
                 .rename(columns={COL_VOLUME: "VolumeSum"}))

        # 端数の丸め。bin_size が 0.1 のようなときに 2100.0000000000002 に
        # ならないようにする。円建ての価格帯なので 10 桁もあれば足りる。
        left = np.round(agg["_bin"].to_numpy(dtype=float) * bin_size, 10)
        right = np.round(left + bin_size, 10)
        agg["PriceBin"] = [pd.Interval(l, r, closed="left") for l, r in zip(left, right)]
        return agg[["PriceBin", "VolumeSum"]].reset_index(drop=True)

    @staticmethod
    def _profile_by_count(d: pd.DataFrame, n_bins: int) -> pd.DataFrame:
        """レンジ（Min〜Max）を n_bins 等分する。プロンプト版 ロジック③。

        出来高が 0 の帯も残す。「この価格帯は誰も売買していない」ことは
        情報なので、詰めてしまうと隣の帯とつながって見える。
        """
        if n_bins < 1:
            raise ValueError(f"n_bins は 1 以上である必要があります: {n_bins!r}")

        prices = d[COL_CLOSE].to_numpy(dtype=float)
        lo, hi = float(prices.min()), float(prices.max())
        if hi <= lo:
            # 全部同じ値。1本の帯にまとめる。等分しようがない。
            width = max(lo * 1e-9, 1e-9)
            return pd.DataFrame({
                "PriceBin": [pd.Interval(lo, lo + width, closed="left")],
                "VolumeSum": [float(d[COL_VOLUME].sum())],
            })

        width = (hi - lo) / n_bins
        idx = np.floor((prices - lo) / width).astype(np.int64)
        # 最大値はちょうど右端に来るので、最後の帯に入れる
        idx = np.clip(idx, 0, n_bins - 1)

        sums = np.zeros(n_bins, dtype=float)
        np.add.at(sums, idx, d[COL_VOLUME].to_numpy(dtype=float))

        edges = lo + width * np.arange(n_bins + 1)
        return pd.DataFrame({
            "PriceBin": [pd.Interval(float(edges[i]), float(edges[i + 1]), closed="left")
                         for i in range(n_bins)],
            "VolumeSum": sums,
        })

    @staticmethod
    def poc_interval(profile: pd.DataFrame) -> pd.Interval:
        """profile から POC の価格帯そのものを取り出す。

        calculate_profile が返すのは中央値だけだが、diagnose_regime は
        価格帯の上端と下端を要る。同じ選び方（同点なら価格の低いほう）に
        なるよう、ここも idxmax を使う。
        """
        _require_columns(profile, ["PriceBin", "VolumeSum"], "poc_interval(profile)")
        if profile.empty:
            raise ValueError("poc_interval: profile が空です。")
        return profile.loc[profile["VolumeSum"].idxmax(), "PriceBin"]

    # -- 需給トレンド -------------------------------------------------------

    def classify_margin_trend(self, margin_buy_balance: pd.Series) -> str:
        """信用買い残高の水準を 'DECREASING' / 'INCREASING' / 'FLAT' に分ける。

        §4 の「直近の信用買い残高が過去1年間のボトム20%以下に減少して
        いる（需給が軽い）」をそのまま実装する。

        Parameters
        ----------
        margin_buy_balance
            時系列順（古い→新しい）の信用買い残高。週次を想定。

        Returns
        -------
        'DECREASING' | 'INCREASING' | 'FLAT' | 'UNKNOWN'

        ★ 名前は trend（傾き）だが、§4 が定義しているのは水準の分位で
        あって傾きではない。直近が1年の下位20%にあれば、先週より
        増えていても 'DECREASING' になる。§4 の字面に合わせてある。

        観測が trend_min_periods（既定では trend_lookback と同じ＝52週）に
        足りなければ 'UNKNOWN' を返す。ここを緩めると、30週しか無い銘柄で
        「30週の下位20%」を「過去1年の下位20%」と呼ぶことになる。
        例外は出ず、上場したての銘柄が軒並み「需給が軽い」と出る。
        短い窓で判定したいときは trend_min_periods を明示的に下げること。
        """
        cfg = self.config
        s = pd.Series(margin_buy_balance).dropna().astype(float)
        if len(s) < cfg.periods():
            return TREND_UNKNOWN

        window = s.iloc[-cfg.trend_lookback:]
        latest = float(window.iloc[-1])

        if latest <= float(window.quantile(cfg.trend_bottom_pct)):
            return TREND_DECREASING
        if latest >= float(window.quantile(cfg.trend_top_pct)):
            return TREND_INCREASING
        return TREND_FLAT

    # -- 3段階診断 ----------------------------------------------------------

    def diagnose_regime(
        self,
        current_price: float,
        poc_bin: pd.Interval,
        margin_trend: str,
    ) -> str:
        """§3.2 の Validation Matrix をそのまま判定する。

        Returns
        -------
        'REGIME_A' | 'REGIME_B' | 'REGIME_C'

        ★ 仕様書の3条件は互いに排他だが、全体を覆っていない。
        次の2つが宙に浮く。

          ・POC の上だが、信用買い残が減っていない
          ・POC の +5% より上（高値圏）

        どちらも「買わない・投げない」なので REGIME_A（HOLD_OR_WATCH）に
        倒す。ラベルの文言（揉み合い）は当たらないが、行動は正しい。
        どちらの枝に落ちたかを知りたいときは diagnose() を使うこと。
        """
        return self.diagnose(current_price, poc_bin, margin_trend).regime

    def diagnose(
        self,
        current_price: float,
        poc_bin: pd.Interval,
        margin_trend: str,
    ) -> "Diagnosis":
        """diagnose_regime と同じ判定に、理由を付けて返す。"""
        cfg = self.config

        if not isinstance(poc_bin, pd.Interval):
            raise TypeError(f"poc_bin は pd.Interval である必要があります: {type(poc_bin)!r}")
        price = float(current_price)
        if not np.isfinite(price):
            # ここを REGIME_A で握り潰すと、値が来ていないのか
            # 揉み合いなのか、出力から区別できなくなる。
            raise ValueError(f"current_price が数値ではありません: {current_price!r}")

        left, right = float(poc_bin.left), float(poc_bin.right)
        trend = str(margin_trend) if margin_trend is not None else TREND_UNKNOWN

        if left <= price <= right:
            return Diagnosis(REGIME_A, "POC の内部", price, poc_bin, trend)

        if price < left:
            return Diagnosis(REGIME_C, "POC を下抜け", price, poc_bin, trend)

        lower = right * (1.0 + cfg.lower_band)
        upper = right * (1.0 + cfg.upper_band)

        if right < price < lower:
            # POC を抜けたばかりで、まだ引き付けられていない。
            # プロンプト版の「すぐ上（+1%〜+5%）」の下限より内側。
            return Diagnosis(
                REGIME_A, f"POC の上だが +{cfg.lower_band:.0%} に届かない",
                price, poc_bin, trend,
            )

        if lower <= price <= upper:
            if trend == TREND_DECREASING:
                return Diagnosis(REGIME_B, "POC の上 + 需給が軽い", price, poc_bin, trend)
            return Diagnosis(
                REGIME_A, f"POC の上だが信用買い残が軽くない（{trend}）",
                price, poc_bin, trend,
            )

        return Diagnosis(
            REGIME_A, f"POC の +{cfg.upper_band:.0%} より上（高値圏）",
            price, poc_bin, trend,
        )


@dataclass(frozen=True)
class Diagnosis:
    """diagnose() の結果。regime / label / action は §3.2 の対応表どおり。"""

    regime: str
    reason: str
    current_price: float
    poc_bin: pd.Interval
    margin_trend: str

    @property
    def label(self) -> str:
        return REGIME_LABELS[self.regime]

    @property
    def action(self) -> str:
        return REGIME_ACTIONS[self.regime]


# ---------------------------------------------------------------------------
# §4  買い推奨リスト／厳禁リストへの振り分け
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Verdict:
    """1銘柄ぶんの診断結果。"""

    code: str
    diagnosis: Diagnosis
    poc_mid_price: float
    sector17: str | None = None
    sector_stress: float | None = None

    @property
    def regime(self) -> str:
        return self.diagnosis.regime

    @property
    def action(self) -> str:
        return self.diagnosis.action

    def as_row(self) -> dict:
        d = self.diagnosis
        # 診断できなかった銘柄は POC が [0, 0] で入っている。ここで
        # そのまま割ると ZeroDivisionError で表全体が作れなくなる
        # ── 1銘柄の欠損で、他の何百銘柄の出力まで消える。
        right = float(d.poc_bin.right)
        distance = (d.current_price / right - 1.0) if right > 0 else float("nan")
        return {
            "Code": self.code,
            "Sector17Code": self.sector17,
            "SectorMarginStress": self.sector_stress,
            "Regime": d.regime,
            "Action": d.action,
            "Label": d.label,
            "Reason": d.reason,
            "CurrentPrice": d.current_price,
            "POCLow": float(d.poc_bin.left),
            "POCHigh": float(d.poc_bin.right),
            "POCMidPrice": self.poc_mid_price,
            "DistanceFromPOC": distance,
            "MarginTrend": d.margin_trend,
        }


@dataclass
class ScreenResult:
    """§4 の Then 節に出てくる3つのリスト。

    buy   : 買い推奨リスト   (REGIME_B / BUY_SIGNAL)
    avoid : 厳禁リスト       (REGIME_C / STRONG_AVOID)
    watch : どちらでもない   (REGIME_A / HOLD_OR_WATCH)
    """

    buy: list[Verdict] = field(default_factory=list)
    avoid: list[Verdict] = field(default_factory=list)
    watch: list[Verdict] = field(default_factory=list)

    # run() で埋まる。screen() だけを使ったときは空のまま。
    as_of: pd.Timestamp | None = None
    top_sectors: list[str] = field(default_factory=list)
    foreign_streak: int | None = None
    gate_open: bool = True
    note: str = ""
    # フローの出どころ。「取得口が無い」と「売り越しだった」と
    # 「公表が3週に足りない」は運用上まったく別の話なのに、
    # 出さないと出力から区別できない。
    flow_source: str | None = None

    # 画面用。**落ちたものも持つ。**
    # top_sectors だけだと「9位と10位が僅差だったのか、大差だったのか」が
    # 分からず、ゲートが閉じた日は何も残らない。絞り込みの過程が見えないと、
    # 0件という結果を読む手がかりが無い。
    sector_stress: list[dict] = field(default_factory=list)   # 全業種の順位
    flow_weeks: list[dict] = field(default_factory=list)      # 海外投資家の週次

    @property
    def buy_codes(self) -> list[str]:
        return [v.code for v in self.buy]

    @property
    def avoid_codes(self) -> list[str]:
        return [v.code for v in self.avoid]

    def to_payload(self, config: dict | None = None) -> dict:
        """画面（web/demand.html）が読む形にする。

        **銘柄コードを含む。** playbench は public なので、この出力を
        あちらへ同梱してはいけない ── 頁のほうがファイルを読む作りに
        してある（web/demand.html はデータを持たない）。
        """
        def rows(which):
            f = self.to_frame(which)
            if f.empty:
                return []
            f = f.replace({np.nan: None})
            return f.to_dict("records")

        return {
            "generated": pd.Timestamp.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "as_of": None if self.as_of is None else self.as_of.strftime("%Y-%m-%d"),
            "gate_open": bool(self.gate_open),
            "foreign_streak": self.foreign_streak,
            "top_sectors": [str(x) for x in self.top_sectors],
            "note": self.note,
            "flow_source": self.flow_source,
            "sector_stress": self.sector_stress,
            "flow_weeks": self.flow_weeks,
            "counts": {"buy": len(self.buy), "avoid": len(self.avoid),
                       "watch": len(self.watch)},
            "buy": rows("buy"),
            "avoid": rows("avoid"),
            "watch": rows("watch"),
            "config": config or {},
        }

    def to_frame(self, which: str = "buy") -> pd.DataFrame:
        """買い推奨／厳禁／様子見を表にする。自動出力用。"""
        lists = {"buy": self.buy, "avoid": self.avoid, "watch": self.watch}
        if which == "all":
            rows = self.buy + self.avoid + self.watch
        elif which in lists:
            rows = lists[which]
        else:
            raise ValueError(f"which は buy / avoid / watch / all: {which!r}")
        cols = ["Code", "Sector17Code", "SectorMarginStress", "Regime", "Action",
                "Label", "Reason", "CurrentPrice", "POCLow", "POCHigh",
                "POCMidPrice", "DistanceFromPOC", "MarginTrend"]
        if not rows:
            return pd.DataFrame(columns=cols)
        out = pd.DataFrame([v.as_row() for v in rows])
        return out[cols].sort_values(
            ["SectorMarginStress", "DistanceFromPOC"], na_position="last"
        ).reset_index(drop=True)

    def summary(self) -> str:
        """人が読む1画面ぶん。CLI が標準出力に出すもの。"""
        when = f"{self.as_of:%Y-%m-%d}" if self.as_of is not None else "―"
        lines = [f"判断日 {when}"]
        if self.foreign_streak is not None:
            src = self.flow_source or "取得口なし"
            lines.append(f"海外投資家の連続買い越し  {self.foreign_streak} 週"
                         f"（フロー: {src}）")
        lines.append(f"Layer 2 ゲート  {'開' if self.gate_open else '閉'}")
        lines.append(f"Layer 1-2 上位セクター  {', '.join(self.top_sectors) or '（なし）'}")
        if self.note:
            lines.append(f"注記  {self.note}")
        lines.append("")
        lines.append(f"買い推奨（診断B） {len(self.buy)} 件"
                     f" / 厳禁（診断C） {len(self.avoid)} 件"
                     f" / 様子見（診断A） {len(self.watch)} 件")
        return "\n".join(lines)


@dataclass(frozen=True)
class Layer1Cache:
    """Layer 1 の計算結果。判断日には依存しない。

    MarginPressure も SectorMarginStress も、入力の全期間ぶんが一度に
    出る。判断日ごとに計算し直しても答えは同じなので、バックテストでは
    一度だけ作って使い回す。

    ★ 使い回してよいのは Layer 1 だけである。Layer 2（フローの連続週数）と
    Layer 3（POC と信用残の水準）は判断日ごとに違う。ここを混ぜると
    先読みになる。
    """

    pressure: pd.DataFrame
    stress: pd.DataFrame
    weighting: str


def build_layer1(
    analyzer: "SectorMomentumAnalyzer",
    prices: pd.DataFrame,
    margins: pd.DataFrame,
    info: pd.DataFrame,
    weighting: str = "mktcap",
) -> Layer1Cache:
    """Layer 1 を全期間ぶん計算する。"""
    pressure = analyzer.calculate_margin_pressure(prices, margins)
    stress = analyzer.aggregate_sector_stress(pressure, info, weighting=weighting)
    return Layer1Cache(pressure=pressure, stress=stress, weighting=weighting)


class DemandFlowPipeline:
    """3レイヤーを1本に連動させる（プロンプト版 §2）。

    独立したインジケーターを3つ作るのではなく、段階的に絞り込む。

        Layer 1  業種別の信用需給ストレス       全業種 → 上位N業種
        Layer 2  海外投資家の3週連続買い越し     ゲート（閉じたら全部落とす）
        Layer 3  価格帯別出来高と3段階診断       上位業種の銘柄だけを診断

    Layer 3 に渡るのは Layer 1-2 を通った業種の銘柄だけである。ここを
    切ると「強いセクターの土俵に立つ」が効かなくなり、全銘柄から診断B を
    拾うだけの別物になる。
    """

    def __init__(
        self,
        diagnoser: VolumeProfileDiagnoser | None = None,
        analyzer: SectorMomentumAnalyzer | None = None,
    ) -> None:
        self.diagnoser = diagnoser or VolumeProfileDiagnoser()
        self.analyzer = analyzer or SectorMomentumAnalyzer()

    # -- 3レイヤーを通す ----------------------------------------------------

    # -- 画面用のスナップショット ------------------------------------------

    def _stress_snapshot(self, stress: pd.DataFrame, when: pd.Timestamp,
                         top: list[str]) -> list[dict]:
        """判断日時点の全業種の需給ストレスを、順位つきで返す。

        上位N業種だけでなく**全部**返す。9位と10位が僅差だったのか
        大差だったのかは、絞り込みの結果だけを見ても分からない。
        """
        if stress is None or len(stress) == 0:
            return []
        at = (stress[_to_ns(stress[COL_DATE]) <= when]
              .sort_values(COL_DATE)
              .drop_duplicates(COL_SECTOR17, keep="last"))
        if at.empty:
            return []
        # ストレスが低いほど「需給が軽い」＝上位（filter_top_sectors と同じ向き）
        at = at.sort_values(COL_STRESS).reset_index(drop=True)
        picked = set(map(str, top))
        return [
            {
                "sector": str(r[COL_SECTOR17]),
                "stress": None if pd.isna(r[COL_STRESS]) else float(r[COL_STRESS]),
                "rank": i + 1,
                "passed": str(r[COL_SECTOR17]) in picked,
                "date": pd.Timestamp(r[COL_DATE]).strftime("%Y-%m-%d"),
            }
            for i, r in at.iterrows()
        ]

    def _flow_snapshot(self, flow: pd.DataFrame, when: pd.Timestamp,
                       weeks: int = 26) -> list[dict]:
        """判断日の時点で読めていた、海外投資家の週次差引を新しい順に返す。

        判断日より後に公表された週は含めない ── 含めると画面が
        「その日には見えなかったはずの週」を見せることになる。
        """
        if flow is None or len(flow) == 0:
            return []
        cfg = self.analyzer.sector_config
        f = flow.copy()
        f[COL_DATE] = _to_ns(f[COL_DATE])
        f = f[f[COL_SECTION].astype(str) == cfg.foreign_section]
        f = f.dropna(subset=[COL_DATE, COL_NET_BUY])
        if f.empty:
            return []
        f["_available_from"] = _flow_available_from(f, cfg.flow_publication_lag_days)
        f = f[f["_available_from"] <= when]
        if f.empty:
            return []
        f = (f.sort_values("_available_from")
               .drop_duplicates(COL_DATE, keep="last")
               .sort_values(COL_DATE)
               .tail(weeks))
        return [
            {
                "week_end": pd.Timestamp(r[COL_DATE]).strftime("%Y-%m-%d"),
                "available_from": pd.Timestamp(r["_available_from"]).strftime("%Y-%m-%d"),
                "net": float(r[COL_NET_BUY]),
                "buying": bool(r[COL_NET_BUY] > cfg.min_foreign_net_buying),
            }
            for _, r in f.iterrows()
        ]

    def run(
        self,
        prices: pd.DataFrame,
        margins: pd.DataFrame,
        info: pd.DataFrame,
        trading_flow: pd.DataFrame | None = None,
        as_of: pd.Timestamp | str | None = None,
        bin_size: float | None = 100.0,
        n_bins: int | None = None,
        lookback: int = 250,
        weighting: str = "mktcap",
        max_stocks_per_sector: int | None = None,
        layer1: "Layer1Cache | None" = None,
    ) -> ScreenResult:
        """Layer 1 → 2 → 3 を通して、買い推奨リストを返す。

        Parameters
        ----------
        prices, margins, info
            load_jquants_frames が返すもの。
        trading_flow
            [Date, Section, NetBuyingAmount]。None なら Layer 2 は
            「確認できない」＝ ゲートを閉じる（Fail-Safe）。
            通したくなければ TopSectorConfig(foreign_gate=False) を使う。
        as_of
            判断日。None なら prices の最終日。
        bin_size / n_bins
            価格帯の刻み方。どちらか一方。
        lookback
            価格帯別出来高を測る営業日数。プロンプト版は「過去1〜2年」
            なので 250（1年）〜500（2年）。
        max_stocks_per_sector
            1業種あたり何銘柄まで診断するか。None なら全部。
            時価総額の大きい順に採る。
        layer1
            Layer 1 の計算結果を使い回す（build_layer1 が作る）。
            Layer 1 は判断日に依存しない ── 全期間ぶんが一度に出るので、
            バックテストで判断日ごとに計算し直すのは無駄。
            10年・週次で 65分 → 31分 になる。
            None なら毎回計算する（通常運用はこちら）。
        """
        if layer1 is None:
            layer1 = build_layer1(self.analyzer, prices, margins, info,
                                 weighting=weighting)
        stress = layer1.stress

        when = pd.Timestamp(as_of) if as_of is not None else _to_ns(prices[COL_DATE]).max()

        flow = trading_flow if trading_flow is not None else pd.DataFrame(
            columns=[COL_DATE, COL_SECTION, COL_NET_BUY]
        )
        streak = self.analyzer.foreign_flow_streak(flow, when)
        top = self.analyzer.filter_top_sectors(stress, flow, as_of=when)

        result = ScreenResult(as_of=when, top_sectors=top, foreign_streak=streak,
                              gate_open=bool(top))
        # 画面用の内訳。ゲートが閉じていても埋める ── 閉じた日ほど
        # 「なぜ閉じたか」を見たいので、ここで早期 return の前に置く。
        result.sector_stress = self._stress_snapshot(stress, when, top)
        result.flow_weeks = self._flow_snapshot(flow, when)
        if not top:
            cfg = self.analyzer.sector_config
            if cfg.foreign_gate:
                result.note = (
                    f"Layer 2 のゲートが閉じています"
                    f"（海外投資家の連続買い越し {streak} 週 <"
                    f" 必要 {cfg.foreign_consecutive_weeks} 週、"
                    f" または公表済みデータ不足）。診断は行いません。"
                )
            else:
                result.note = "Layer 1 が候補を出しませんでした。"
            return result

        stress_at = (stress[stress[COL_DATE] <= when]
                     .sort_values(COL_DATE)
                     .drop_duplicates(COL_SECTOR17, keep="last")
                     .set_index(COL_SECTOR17)[COL_STRESS])

        targets = self._stocks_in_sectors(info, top, when, max_stocks_per_sector)
        sector_of = dict(zip(targets[COL_CODE], targets[COL_SECTOR17]))

        px = prices[prices[COL_CODE].astype(str).isin(sector_of)]
        mg = margins[margins[COL_CODE].astype(str).isin(sector_of)]

        # 信用残を判断日で切る。株価は screen() が when で切るが、こちらを
        # 切らないと判断日より後の残高で「過去1年の下位20%」を判定する。
        # 公表ラグも掛ける ── calculate_margin_pressure と同じ基準にしないと、
        # 同じ日の同じ銘柄で Layer 1 と Layer 3 が別の残高を見ることになる。
        #
        # 実運用（判断日＝今日）では未来のデータが無いので効かないが、
        # バックテストではこれが無いと成績が実態より良く出る。例外は出ない。
        lag = pd.Timedelta(days=self.analyzer.pressure_config.publication_lag_days)
        mg = mg.copy()
        mg[COL_DATE] = _to_ns(mg[COL_DATE])
        mg = mg[mg[COL_DATE] + lag <= when]

        by_code = {c: g for c, g in px.groupby(px[COL_CODE].astype(str))}
        balances = {
            c: g.sort_values(COL_DATE)[COL_MARGIN_BUY]
            for c, g in mg.groupby(mg[COL_CODE].astype(str))
        }

        screened = self.screen(
            targets=by_code, margin_balances=balances,
            bin_size=bin_size, n_bins=n_bins, lookback=lookback, as_of=when,
        )
        for bucket in ("buy", "avoid", "watch"):
            enriched = [
                Verdict(v.code, v.diagnosis, v.poc_mid_price,
                        sector17=sector_of.get(v.code),
                        sector_stress=float(stress_at.get(sector_of.get(v.code), np.nan)))
                for v in getattr(screened, bucket)
            ]
            setattr(result, bucket, enriched)
        return result

    @staticmethod
    def _stocks_in_sectors(
        info: pd.DataFrame,
        sectors: Sequence[str],
        when: pd.Timestamp,
        max_per_sector: int | None,
    ) -> pd.DataFrame:
        """判断日時点で対象業種に属する銘柄を返す。

        業種は動くので、判断日時点のものを使う。今の業種で遡ると、
        当時は別の業種だった銘柄を混ぜることになる。
        """
        f = info.copy()
        f[COL_CODE] = f[COL_CODE].astype(str)
        f[COL_SECTOR17] = f[COL_SECTOR17].astype(str)
        if COL_DATE in f.columns:
            f[COL_DATE] = _to_ns(f[COL_DATE])
            f = (f[f[COL_DATE] <= when]
                 .sort_values(COL_DATE)
                 .drop_duplicates(COL_CODE, keep="last"))
        else:
            f = f.drop_duplicates(COL_CODE, keep="last")

        f = f[f[COL_SECTOR17].isin(list(sectors))]
        if max_per_sector is not None and COL_MKTCAP in f.columns:
            f = (f.sort_values(COL_MKTCAP, ascending=False)
                  .groupby(COL_SECTOR17, sort=False)
                  .head(max_per_sector))
        return f

    # -- Layer 3 だけ -------------------------------------------------------

    def screen(
        self,
        targets: Mapping[str, pd.DataFrame],
        margin_balances: Mapping[str, pd.Series] | None = None,
        bin_size: float | None = 100.0,
        n_bins: int | None = None,
        lookback: int = 250,
        as_of: pd.Timestamp | str | None = None,
    ) -> ScreenResult:
        """銘柄ごとに診断して振り分ける。

        Parameters
        ----------
        targets
            {Code: [Date, AdjustmentClose, AdjustmentVolume]}。
            §4 は「過去250日間」なので、既定では末尾 lookback 行を使う。
        margin_balances
            {Code: 信用買い残高の時系列}。無い銘柄は 'UNKNOWN' 扱い
            ＝ 診断B にはならない。
        bin_size / n_bins
            価格帯の刻み方。どちらか一方。
        lookback
            価格帯別出来高を測る営業日数。
        as_of
            判断日。渡すと、その日までの行だけを使う。None なら表の末尾。

        現在値は、切り取ったあとの最後の AdjustmentClose を使う。
        Date 列があればそれで並べ替えてから採る。無ければ行の順を信じる。

        診断できない銘柄（有効な行が無い、価格が全部欠けている等）は
        黙って飛ばさず、様子見に入れて理由を残す。落とすと、その銘柄が
        「診断Aだった」のか「見ていない」のか出力から分からなくなる。
        """
        margin_balances = margin_balances or {}
        result = ScreenResult()
        when = pd.Timestamp(as_of) if as_of is not None else None

        for code, df in targets.items():
            _require_columns(df, [COL_CLOSE, COL_VOLUME], f"screen(targets[{code!r}])")
            d = df.copy()
            if COL_DATE in d.columns:
                d[COL_DATE] = _to_ns(d[COL_DATE])
                if when is not None:
                    d = d[d[COL_DATE] <= when]
                d = d.sort_values(COL_DATE)
            d = d.tail(lookback)

            try:
                profile, poc_mid = self.diagnoser.calculate_profile(
                    d, bin_size=bin_size, n_bins=n_bins)
                poc_bin = VolumeProfileDiagnoser.poc_interval(profile)
                current_price = float(d[COL_CLOSE].dropna().iloc[-1])
            except (ValueError, IndexError) as exc:
                result.watch.append(Verdict(
                    code=str(code),
                    diagnosis=Diagnosis(
                        REGIME_A, f"診断できません: {exc}", float("nan"),
                        pd.Interval(0.0, 0.0, closed="left"), TREND_UNKNOWN),
                    poc_mid_price=float("nan"),
                ))
                continue
            trend = self.diagnoser.classify_margin_trend(
                margin_balances.get(code, pd.Series(dtype=float))
            )

            diag = self.diagnoser.diagnose(current_price, poc_bin, trend)
            verdict = Verdict(code=str(code), diagnosis=diag, poc_mid_price=poc_mid)

            if diag.regime == REGIME_B:
                result.buy.append(verdict)
            elif diag.regime == REGIME_C:
                result.avoid.append(verdict)
            else:
                result.watch.append(verdict)

        return result


# ---------------------------------------------------------------------------
# 実データとの接続
#
# data/jquants/ の parquet は実 API の列名（AdjC / AdjVo / LongVol / ...）で
# 入っている。仕様書 §2.1 の語彙に直すのがここ。列名の対応は冒頭の表。
# ---------------------------------------------------------------------------

JQ_CLOSE = "AdjC"
JQ_VOLUME = "AdjVo"
JQ_MARGIN_BUY = "LongVol"       # 信用買い残（株数）
JQ_MARGIN_SELL = "ShrtVol"      # 信用売り残（株数）
JQ_SECTOR17 = "S17"
JQ_MKTCAP = "MktCap"            # 日足側。master には無い

# 17業種に入らないもの。S17 の "99" は「その他」で、ETF や REIT が入る。
# 落とさないと18業種になり、業種別の順位表に「その他」が混ざる。
# jquants_fetch.NON_SECTOR_CODES と同じ考え方。
NON_SECTOR_CODES = ("99", "0099", "-", "", "nan", "None")


def from_jquants_prices(raw: pd.DataFrame) -> pd.DataFrame:
    """日足 parquet を [Code, Date, AdjustmentClose, AdjustmentVolume] に直す。"""
    _require_columns(raw, ["Code", "Date", JQ_CLOSE, JQ_VOLUME], "from_jquants_prices")
    out = raw[["Code", "Date", JQ_CLOSE, JQ_VOLUME]].rename(
        columns={JQ_CLOSE: COL_CLOSE, JQ_VOLUME: COL_VOLUME}
    ).copy()
    out[COL_CODE] = out[COL_CODE].astype(str)
    out[COL_DATE] = _to_ns(out[COL_DATE])
    return out


def from_jquants_margins(raw: pd.DataFrame) -> pd.DataFrame:
    """信用残高 parquet を [Code, Date, MarginBuyBalance, MarginSellBalance] に直す。

    LongVol / ShrtVol は株数である。金額に直さないこと ── §3.1 の式は
    出来高（株数）で割るので、株数のままで単位が消える。
    """
    _require_columns(raw, ["Code", "Date", JQ_MARGIN_BUY, JQ_MARGIN_SELL],
                     "from_jquants_margins")
    out = raw[["Code", "Date", JQ_MARGIN_BUY, JQ_MARGIN_SELL]].rename(
        columns={JQ_MARGIN_BUY: COL_MARGIN_BUY, JQ_MARGIN_SELL: COL_MARGIN_SELL}
    ).copy()
    out[COL_CODE] = out[COL_CODE].astype(str)
    out[COL_DATE] = _to_ns(out[COL_DATE])
    return out


def from_jquants_info(master: pd.DataFrame, prices: pd.DataFrame,
                      keep_other: bool = False) -> pd.DataFrame:
    """業種と時価総額を [Code, Date, Sector17Code, MarketCapitalization] にまとめる。

    仕様書 §2.1 は MarketCapitalization を master のフィールドとして
    定義しているが、実物は master に無く日足に付いている。したがって
    2つを突き合わせる必要がある。

      業種      master_changelog の _asof で as-of 結合（各時点の業種）
      時価総額  日足の MktCap をその日のまま

    Date 列を残して返すので、aggregate_sector_stress は時点別の重みとして
    扱う。静的な時価総額で過去を加重する先読みを避けられる。
    """
    _require_columns(master, ["Code", JQ_SECTOR17, "_asof"], "from_jquants_info(master)")
    _require_columns(prices, ["Code", "Date", JQ_MKTCAP], "from_jquants_info(prices)")

    p = prices[["Code", "Date", JQ_MKTCAP]].copy()
    p["Code"] = p["Code"].astype(str)
    p["Date"] = _to_ns(p["Date"])
    p = p.dropna(subset=["Date", JQ_MKTCAP]).sort_values("Date")

    m = master[["Code", JQ_SECTOR17, "_asof"]].copy()
    m["Code"] = m["Code"].astype(str)
    m["Date"] = _to_ns(m["_asof"])
    m = (m.dropna(subset=["Date"])
          .drop(columns=["_asof"])
          .sort_values("Date"))

    joined = pd.merge_asof(p, m, on="Date", by="Code", direction="backward")
    joined = joined.dropna(subset=[JQ_SECTOR17])
    joined = joined.rename(columns={JQ_SECTOR17: COL_SECTOR17, JQ_MKTCAP: COL_MKTCAP})
    joined[COL_SECTOR17] = joined[COL_SECTOR17].astype(str)
    if not keep_other:
        joined = joined[~joined[COL_SECTOR17].isin(NON_SECTOR_CODES)]
    return joined[[COL_CODE, COL_DATE, COL_SECTOR17, COL_MKTCAP]].reset_index(drop=True)


# ---------------------------------------------------------------------------
# 投資部門別売買状況（Layer 2）
#
# ★ 実 API のカラム名は未確認。probe --dataset investor_type で実測したら、
#   下の候補表の先頭に実測値を足すこと。
#
# ここに無い名前は「知らない」であって「無い」ではないので、当たらなければ
# 例外にする。0行を返すと「海外投資家が買っていない」に化けて、買い推奨が
# 永久に0件になる。ゲートが閉じた理由が消えるのが、いちばん見つけにくい。
# ---------------------------------------------------------------------------

# 実 API のカラム名（公式仕様 eq-investor-types、2026-08）。
#
#   共通    PubDate 公表日 / StDate 集計開始日 / EnDate 集計終了日 / Section 市場名
#   数値    主体プレフィックス × {Sell, Buy, Tot, Bal}
#           Frgn 海外投資家 / Ind 個人 / TrstBnk 信託銀行 ほか全13主体
#
# ★ 単位は千円。株数ベースは配信されない。
#   ここでは換算しない ── 勝手に1000倍すると、実際は円だった場合に
#   黙って別の答えになる。min_foreign_net_buying を 0 以外にするときだけ効く。

# 集計終了日（週末）。EndDate ではなく EnDate である。
# **行の識別子は常にこちら。** どの週の需給かを表す。
JQ_FLOW_WEEK_COLS = ("EnDate", "EndDate", "WeekEnd", "Date")

# 公表日。いつからその週の数字が読めたかを表す。
#
# ★ 公表日を Date にしてはいけない。過誤訂正があると、訂正後の2週ぶんが
#   同じ日にまとめて再公表される（実測: 2024-09-10 に 08-23 週と 08-30 週）。
#   公表日で行を識別すると、その2週が1行に潰れる。
JQ_FLOW_PUB_COLS = ("PubDate", "PublishedDate")

# date_basis は「いつ読めたか」をどう決めるかの選択であって、
# Date に何を入れるかの選択ではない。
#   published … 実際の公表日を使う（既定。こちらが正確）
#   week_end  … 公表日を使わず、週末 + flow_publication_lag_days で見積もる
JQ_FLOW_DATE = {
    "published": JQ_FLOW_PUB_COLS,
    "week_end":  (),
}

# 差引（買 − 売）が1列で来る。Bal 接尾辞。
JQ_FLOW_NET = {
    SECTION_FOREIGN:    ("FrgnBal",),
    SECTION_INDIVIDUAL: ("IndBal",),
    SECTION_TRUSTBANK:  ("TrstBnkBal",),
}

# 差引が無いときは 買 − 売 を自分で作る。Buy / Sell 接尾辞。
JQ_FLOW_BUY_SELL = {
    SECTION_FOREIGN:    (("FrgnBuy",), ("FrgnSell",)),
    SECTION_INDIVIDUAL: (("IndBuy",), ("IndSell",)),
    SECTION_TRUSTBANK:  (("TrstBnkBuy",), ("TrstBnkSell",)),
}

# 市場区分の実測値（2016-08-26 〜 2026-08-21 で確認）。
#
#   TokyoNagoya   2016-08-26 〜 2026-08-21   東証+名証の全体。通しで途切れない
#   TSE1st        2016-08-26 〜 2022-04-01 ┐
#   TSE2nd        2016-08-26 〜 2022-04-01 │ 旧区分。2022-04-04 の
#   TSEMothers    2016-08-26 〜 2022-04-01 │ 市場区分見直しで終了
#   TSEJASDAQ     2016-08-26 〜 2022-04-01 ┘
#   TSEPrime      2022-04-08 〜 2026-08-21 ┐
#   TSEStandard   2022-04-08 〜 2026-08-21 │ 新区分
#   TSEGrowth     2022-04-08 〜 2026-08-21 ┘
#
# ★ 既定は TokyoNagoya。10年を通して切れないのはこれだけで、
#   旧区分を選ぶと 2022-04 で系列が終わり、そこから先は
#   「海外投資家の買い越しが確認できない」＝買い推奨が0件になる。
#   例外は出ないので気づきにくい。
#   なお TokyoNagoya は名証を含むぶん、東証だけの合計とは1%ほどずれる。
MARKET_ALL_JP = "TokyoNagoya"
SECTION_MARKETS_OLD = ("TSE1st", "TSE2nd", "TSEMothers", "TSEJASDAQ")
SECTION_MARKETS_NEW = ("TSEPrime", "TSEStandard", "TSEGrowth")
SECTION_MARKETS = (MARKET_ALL_JP,) + SECTION_MARKETS_OLD + SECTION_MARKETS_NEW

# ★ Section は市場名（TSEPrime 等）であって投資部門ではない。
#   仕様書 §2.1 の Section とは別物。取り違えると Foreign が0行になり、
#   買い推奨が永久に0件になる。例外は出ない。
JQ_FLOW_MARKET_COLS = ("Section", "Sect", "Mkt", "MktNm", "MarketDivision")

# 過誤訂正の判定に使う組。同じ組で PubDate が新しいほうが訂正後。
JQ_FLOW_REVISION_KEY = ("Section", "StDate", "EnDate")

# 縦持ちのときの投資部門ラベル（この API は横持ちだが、念のため）
JQ_FLOW_SECTION_LABELS = {
    "海外投資家": SECTION_FOREIGN, "外国人": SECTION_FOREIGN,
    "Foreigners": SECTION_FOREIGN, "Foreign": SECTION_FOREIGN,
    "個人": SECTION_INDIVIDUAL, "Individuals": SECTION_INDIVIDUAL,
    "Individual": SECTION_INDIVIDUAL,
    "信託銀行": SECTION_TRUSTBANK, "TrustBanks": SECTION_TRUSTBANK,
    "TrustBank": SECTION_TRUSTBANK,
}


def drop_revised_rows(raw: pd.DataFrame) -> pd.DataFrame:
    """過誤訂正の重複を落とす。同じ週の組で PubDate が最大のものだけ残す。

    2023-04-03 以降に公表された訂正は、訂正前と訂正後の**両方**が配信される。
    (Section, StDate, EnDate) が同じで PubDate が違う行が並ぶ。
    落とさないと、同じ週が2回数えられて連続買い越しの判定が狂う。
    例外は出ない。

    2023-04-03 以前の訂正は訂正後のみ配信されるので重複しない。
    """
    keys = [c for c in JQ_FLOW_REVISION_KEY if c in raw.columns]
    if not keys or "PubDate" not in raw.columns:
        return raw
    return (raw.sort_values("PubDate")
               .drop_duplicates(subset=keys, keep="last")
               .reset_index(drop=True))


def from_jquants_trading_flow(
    raw: pd.DataFrame,
    market: str | None = None,
    date_basis: str = "published",
) -> pd.DataFrame:
    """投資部門別情報を [Date, Section, NetBuyingAmount] に直す。

    Parameters
    ----------
    raw
        /v2/equities/investor-types の応答をそのまま表にしたもの。
    market
        市場名（TSEPrime 等）を1つに絞る。市場名が2つ以上あるのに None なら
        例外にする ── 合算すべきか1つを採るべきかは仕様に無いので、
        勝手に決めない。実測値は MARKET_ALL_JP ほか SECTION_MARKETS を参照。

        ★ 2022-04-04 の市場区分見直しで、TSE1st/2nd/Mothers/JASDAQ は
          2022-04-01 で終わり、TSEPrime/Standard/Growth が 2022-04-08 から
          始まる。**旧区分を選ぶと系列が 2022年で切れる。** 10年を通して
          途切れないのは MARKET_ALL_JP（TokyoNagoya）だけなので、
          長期の判定にはこれを使う。
    date_basis
        いつ読めたようになったかをどう決めるか。Date に何が入るかは
        これによらず常に集計週（EnDate）。
        'published'（既定）… 実際の公表日を AvailableFrom に入れる。
        'week_end'         … 公表日を使わず、呼ぶ側が
                             Date + flow_publication_lag_days で見積もる。

    Returns
    -------
    [Date, Section, NetBuyingAmount, AvailableFrom]。
    Date は集計週（週末日）。AvailableFrom はその週が読めるようになった日で、
    date_basis='week_end' のときや公表日が無いときは NaT。
    単位は千円のまま（換算しない）。

    当たらなければ例外にする。0行を返すと「海外投資家が買っていない」に
    化けて、買い推奨が永久に0件になる。そこが一番見つけにくい壊れ方。
    """
    if date_basis not in JQ_FLOW_DATE:
        raise ValueError(f"date_basis は {list(JQ_FLOW_DATE)}: {date_basis!r}")
    if raw is None or len(raw) == 0:
        raise ValueError("from_jquants_trading_flow: 空の表を渡されました。")

    df = drop_revised_rows(raw.copy())
    cols = list(df.columns)

    # 行の識別子は常に集計週。公表日ではない（同じ公表日に2週載ることがある）
    date_col = next((c for c in JQ_FLOW_WEEK_COLS if c in cols), None)
    if date_col is None:
        raise KeyError(
            f"from_jquants_trading_flow: 集計週の列が見つかりません。"
            f" 候補 {JQ_FLOW_WEEK_COLS} / 実物 {cols}。"
            " probe --dataset investor_type で実測し、JQ_FLOW_WEEK_COLS を直してください。"
        )

    avail_col = None
    if date_basis == "published":
        avail_col = next((c for c in JQ_FLOW_PUB_COLS if c in cols), None)
        if avail_col is None:
            raise KeyError(
                f"from_jquants_trading_flow: 公表日の列が見つかりません。"
                f" 候補 {JQ_FLOW_PUB_COLS} / 実物 {cols}。"
                " date_basis='week_end' なら公表日なしで（推定ラグで）動きます。"
            )

    # -- 市場名 -------------------------------------------------------------
    mkt_col = next((c for c in JQ_FLOW_MARKET_COLS if c in cols), None)
    if mkt_col is not None:
        vals = sorted(set(df[mkt_col].dropna().astype(str)))
        if not set(vals) <= set(SECTIONS_ALLOWED):
            if market is not None:
                df = df[df[mkt_col].astype(str) == str(market)]
                if df.empty:
                    raise ValueError(
                        f"市場名 {market!r} の行がありません。あるのは {vals}。")
            elif len(vals) > 1:
                raise ValueError(
                    f"市場名の列 {mkt_col!r} に {vals} が入っています。"
                    " 合算するのか1つを採るのかは仕様に無いので決められません。"
                    f" market= でどれを市場全体とみなすか指定してください"
                    f"（通しで切れないのは {MARKET_ALL_JP!r}）。"
                )

    out, how = _flow_long(df, date_col, cols, avail_col)

    # -- 検証。当たらなかったものを黙って0行にしない -------------------------
    out[COL_SECTION] = out[COL_SECTION].astype(str)
    found = set(out[COL_SECTION])
    bad = found - set(SECTIONS_ALLOWED)
    if bad:
        raise ValueError(f"知らない投資部門が混じっています: {sorted(bad)}")

    missing = set(SECTIONS_ALLOWED) - found
    if missing:
        # 一部だけ当たるのがいちばん危ない。Foreign だけ拾えて他が
        # 落ちていても「Foreign はある」ので検査を素通りしてしまう。
        # この API は13主体すべてを毎回返すので、欠けるのは候補表の誤り。
        raise KeyError(
            f"投資部門が {sorted(missing)} だけ見つかりませんでした"
            f"（拾えたのは {sorted(found)}）。実物の列: {cols}。"
            " 候補表（JQ_FLOW_NET / JQ_FLOW_BUY_SELL）が実物と"
            " 食い違っています。probe --dataset investor_type で実測してください。"
        )

    dup = out.duplicated([COL_DATE, COL_SECTION]).sum()
    if dup:
        raise ValueError(
            f"(Date, Section) が {dup} 件重複しています。"
            " 市場名が畳めていないか、過誤訂正が落ちていません ──"
            " このまま渡すと foreign_flow_streak が黙って1件だけを採ります。"
        )
    if out[COL_NET_BUY].isna().all():
        raise ValueError("NetBuyingAmount が全部欠損しています。")

    out = out[[COL_DATE, COL_SECTION, COL_NET_BUY, COL_AVAILABLE]]
    return out.sort_values([COL_DATE, COL_SECTION]).reset_index(drop=True)


def _flow_long(df: pd.DataFrame, date_col: str, cols: list,
               avail_col: str | None = None) -> tuple[pd.DataFrame, str]:
    """横持ち（部門ごとに列）と縦持ち（部門が行）の両方を受ける。

    date_col は集計週、avail_col はその週が読めるようになった日。
    どちらにも当たらなければ例外。どの形で読んだかも返す。
    """
    rows = []

    def avail(frame: pd.DataFrame) -> pd.Series:
        if avail_col is None:
            return pd.Series(pd.NaT, index=frame.index, dtype="datetime64[ns]")
        return _to_ns(frame[avail_col])

    # 横持ち: 差引が1列（Bal）
    for section, cands in JQ_FLOW_NET.items():
        c = next((x for x in cands if x in cols), None)
        if c is not None:
            rows.append(pd.DataFrame({
                COL_DATE: _to_ns(df[date_col]),
                COL_SECTION: section,
                COL_NET_BUY: pd.to_numeric(df[c], errors="coerce"),
                COL_AVAILABLE: avail(df),
            }))
    if rows:
        return pd.concat(rows, ignore_index=True), "net"

    # 横持ち: 買と売が別列。差引はこちらで作る
    for section, (pur, sal) in JQ_FLOW_BUY_SELL.items():
        cp = next((x for x in pur if x in cols), None)
        cs = next((x for x in sal if x in cols), None)
        if cp is not None and cs is not None:
            rows.append(pd.DataFrame({
                COL_DATE: _to_ns(df[date_col]),
                COL_SECTION: section,
                # 買 − 売。逆にすると売り越しでゲートが開く
                COL_NET_BUY: (pd.to_numeric(df[cp], errors="coerce")
                              - pd.to_numeric(df[cs], errors="coerce")),
                COL_AVAILABLE: avail(df),
            }))
    if rows:
        return pd.concat(rows, ignore_index=True), "buy_sell"

    # 縦持ち: 投資部門が行方向。
    # dtype では選ばない ── pandas の版によって文字列が object だったり
    # str だったりする（この環境の parquet は str で返る）。値で見る。
    label_col = next((c for c in cols
                      if c != date_col
                      and set(df[c].dropna().astype(str)) & set(JQ_FLOW_SECTION_LABELS)),
                     None)
    if label_col is not None:
        value_col = next((c for c in cols
                          if c not in (date_col, label_col, avail_col)
                          and pd.api.types.is_numeric_dtype(df[c])), None)
        if value_col is not None:
            m = df[df[label_col].astype(str).isin(JQ_FLOW_SECTION_LABELS)]
            return pd.DataFrame({
                COL_DATE: _to_ns(m[date_col]),
                COL_SECTION: m[label_col].astype(str).map(JQ_FLOW_SECTION_LABELS),
                COL_NET_BUY: pd.to_numeric(m[value_col], errors="coerce"),
                COL_AVAILABLE: avail(m),
            }), "long"

    raise KeyError(
        "from_jquants_trading_flow: 投資部門の列が見つかりません。"
        f" 実物の列: {cols}。"
        f" 差引の候補 {JQ_FLOW_NET} / 買売の候補 {JQ_FLOW_BUY_SELL}。"
        " probe --dataset investor_type で実測し、候補表を直してください。"
    )


def load_trading_flow(
    root: str | Path,
    years: Iterable[int] | None = None,
    market: str | None = None,
    date_basis: str = "published",
) -> pd.DataFrame | None:
    """raw/investor_type/ を読んで [Date, Section, NetBuyingAmount] にする。

    ディレクトリごと無ければ None（取得口がまだ無い、の意）。
    ファイルはあるのに読めないときは例外にする ── そこは「まだ無い」
    ではなく「壊れている」。
    """
    d = Path(root) / "raw" / "investor_type"
    if not d.is_dir():
        return None

    parts = []
    for ydir in sorted(d.glob("year=*")):
        y = int(ydir.name.split("=")[1])
        if years is not None and y not in set(years):
            continue
        yf = ydir / f"{y}.parquet"
        parts.extend([yf] if yf.exists() else sorted(ydir.glob(f"{y}-*.parquet")))
    if not parts:
        return None

    raw = pd.concat([pd.read_parquet(f) for f in parts], ignore_index=True)
    return from_jquants_trading_flow(raw, market=market, date_basis=date_basis)


def load_jquants_frames(
    root: str | Path,
    years: Iterable[int],
) -> dict[str, pd.DataFrame]:
    """data/jquants/ から price / margin / info を仕様書の語彙で読み出す。

    years で読む年を絞る。全部読むと日足だけで950万行になる。
    """
    root = Path(root)
    quotes_dir = root / "raw" / "daily_quotes"
    margin_dir = root / "raw" / "margin_weekly"
    master_file = root / "raw" / "master" / "master_changelog.parquet"

    def _year_parts(dirpath: Path, year: int) -> list[Path]:
        """その年を読むのに開くファイル。jquants_fetch.year_parts と同じ規則。

        compact_year は月次を残したまま年次1本を作るので、両方あるところへ
        *.parquet を掛けると同じ行を二度読む。年次があればそれだけ、
        無ければ月次を全部。

        ここを「年次1本だけ」にすると、まだ圧縮していない当年が
        まるごと落ちる。例外も警告も出ず、最終日が去年の大晦日になる
        だけなので、結果を見ても気づけない（実際にそうなった）。
        """
        ydir = dirpath / f"year={year}"
        yf = ydir / f"{year}.parquet"
        if yf.exists():
            return [yf]
        return sorted(ydir.glob(f"{year}-*.parquet"))

    def _read_years(dirpath: Path, cols: list[str]) -> pd.DataFrame:
        wanted = sorted(set(years))
        frames, found = [], []
        for y in wanted:
            parts = _year_parts(dirpath, y)
            if parts:
                found.append(y)
            for f in parts:
                frames.append(pd.read_parquet(f, columns=cols))
        if not frames:
            raise FileNotFoundError(f"{dirpath} に {wanted} のデータがありません。")
        missing = [y for y in wanted if y not in found]
        if missing:
            # 黙って欠けさせない。1年抜けても後段は普通に動いてしまう。
            raise FileNotFoundError(
                f"{dirpath} に {missing} のデータがありません"
                f"（見つかったのは {found}）。"
            )
        return pd.concat(frames, ignore_index=True)

    q = _read_years(quotes_dir, ["Date", "Code", JQ_CLOSE, JQ_VOLUME, JQ_MKTCAP])
    mg = _read_years(margin_dir, ["Date", "Code", JQ_MARGIN_BUY, JQ_MARGIN_SELL])
    master = pd.read_parquet(master_file)

    return {
        "prices": from_jquants_prices(q),
        "margins": from_jquants_margins(mg),
        "info": from_jquants_info(master, q),
    }


# ---------------------------------------------------------------------------
# 自動出力（プロンプト版 §4-2）
#
#   python python/demand_flow.py screen --root data/jquants
#
# 毎週／毎日これを回して、買い推奨リストを CSV に落とす。
# Actions に載せるなら jquants-fetch.yml の「業種別パネルと CSV を作る」の
# 後ろに1ステップ足せばよい（投資部門別情報の取得口ができてから）。
# ---------------------------------------------------------------------------

def _latest_data_date(root: str | Path) -> pd.Timestamp:
    """ディスクにある日足の、最後の年から日付を1つ取る。

    「今日」を基準にしない。正月三日は year=<今年>/ がまだ存在せず、
    _read_years が正しく例外を出すが、定時実行が3日続けて赤くなるのは
    運用の雑音でしかない。実データの最終日を基準にすれば起きない。
    """
    quotes = Path(root) / "raw" / "daily_quotes"
    years = sorted(int(d.name.split("=")[1]) for d in quotes.glob("year=*"))
    if not years:
        raise FileNotFoundError(f"{quotes} に日足がありません。")
    for y in reversed(years):
        parts = sorted(quotes.glob(f"year={y}/*.parquet"))
        if not parts:
            continue
        last = max(pd.read_parquet(f, columns=["Date"])["Date"].max()
                   for f in parts)
        return pd.Timestamp(str(last))
    raise FileNotFoundError(f"{quotes} に読めるファイルがありません。")


def default_years(root: str | Path, lookback: int = 250,
                  trend_weeks: int = 52) -> list[int]:
    """何年ぶん読めばよいかを、必要な暦日数から逆算する。

    「今年と去年」で固定していたときは、1月に余裕がほぼ無かった。
    実測（1月15日時点）で営業日251日／必要250日、信用残52週／必要52週。
    祝日が1日増えるだけで診断が出なくなる細さだった。

    要るのは次の長いほう。
      価格帯別出来高   lookback 営業日 ≒ 1.45倍の暦日
      信用残のトレンド trend_weeks 週
    それに公表ラグと年末年始のぶんを足す。
    """
    need_days = max(int(lookback * 1.45), trend_weeks * 7) + 30
    anchor = _latest_data_date(root)
    first = anchor - pd.Timedelta(days=need_days)
    return list(range(first.year, anchor.year + 1))


def _require_enough_history(prices: pd.DataFrame, margins: pd.DataFrame,
                            lookback: int, trend_weeks: int = 52) -> None:
    """読めた量が足りているかを確かめる。

    年が揃っていても、中身が足りているとは限らない。とくに信用残は
    52週に足りなくても classify_margin_trend が UNKNOWN を返すだけなので、
    「全銘柄が UNKNOWN ＝ 買い推奨が永久に0件」が静かに起きる。
    そこは読み込みの設定ミスなので、例外にする。
    """
    span = (_to_ns(prices[COL_DATE]).max() - _to_ns(prices[COL_DATE]).min()).days
    need_days = max(int(lookback * 1.45), trend_weeks * 7)
    if span < need_days:
        raise ValueError(
            f"読み込めた株価が {span} 日ぶんしかありません（必要 {need_days} 日）。"
            f" lookback={lookback} と信用残の {trend_weeks} 週に足りません。"
            " --years で年を足してください。"
        )
    n_weeks = margins[COL_DATE].nunique()
    if n_weeks < trend_weeks:
        raise ValueError(
            f"信用残高が {n_weeks} 週ぶんしかありません（{trend_weeks} 週必要）。"
            " このままだと全銘柄の信用残の水準が UNKNOWN になり、"
            " 買い推奨が0件のまま静かに終わります。"
        )


def screen_from_disk(
    root: str | Path,
    years: Iterable[int] | None = None,
    trading_flow_csv: str | Path | None = None,
    as_of: str | None = None,
    bin_size: float | None = 100.0,
    n_bins: int | None = None,
    lookback: int = 250,
    top_n: int = 3,
    weighting: str = "mktcap",
    max_stocks_per_sector: int | None = None,
    consecutive_weeks: int = 3,
    no_gate: bool = False,
    market: str | None = MARKET_ALL_JP,
    date_basis: str = "published",
) -> ScreenResult:
    """data/jquants/ を読んで3レイヤーを通す。

    trading_flow_csv
        [Date, Section, NetBuyingAmount] の CSV。渡せばこちらを優先する。
        無ければ raw/investor_type/ を読む。それも無ければ Layer 2 は
        「確認できない」＝ ゲートを閉じる。--no-gate で外せる。
    market
        市場名。投資部門別情報は市場ごとに来るので、どれを市場全体と
        みなすかを決める必要がある。既定は MARKET_ALL_JP（TokyoNagoya）で、
        10年を通して切れないのはこれだけ。
    date_basis
        'published'（既定）なら実際の公表日を使う。'week_end' なら
        週末 + 6日で見積もる。どちらでも Date は集計週。
    """
    if years is None:
        years = default_years(root, lookback)

    frames = load_jquants_frames(root, years)
    _require_enough_history(frames["prices"], frames["margins"], lookback)

    flow, flow_source = None, None
    if trading_flow_csv is not None:
        flow = pd.read_csv(trading_flow_csv)
        _require_columns(flow, [COL_DATE, COL_SECTION, COL_NET_BUY],
                         f"screen_from_disk({trading_flow_csv})")
        flow_source = str(trading_flow_csv)
    else:
        flow = load_trading_flow(root, market=market, date_basis=date_basis)
        if flow is not None:
            flow_source = f"{root}/raw/investor_type（{date_basis}）"

    # Date は常に集計週なので、ラグは常に要る。ただし date_basis='published'
    # なら AvailableFrom に実際の公表日が入っていて、そちらが優先される
    # （_flow_available_from）。ここの 6 は公表日が欠けた行の保険。
    lag = 6

    pipeline = DemandFlowPipeline(
        analyzer=SectorMomentumAnalyzer(
            sector_config=TopSectorConfig(
                top_n=top_n,
                foreign_gate=not no_gate,
                foreign_consecutive_weeks=consecutive_weeks,
                flow_publication_lag_days=lag,
            )
        )
    )
    result = pipeline.run(
        frames["prices"], frames["margins"], frames["info"], flow,
        as_of=as_of, bin_size=bin_size, n_bins=n_bins, lookback=lookback,
        weighting=weighting, max_stocks_per_sector=max_stocks_per_sector,
    )
    result.flow_source = flow_source
    return result


def main(argv=None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="需給フロー投資システム")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("screen", help="3レイヤーを通して買い推奨リストを出す")
    sc.add_argument("--root", default="data/jquants")
    sc.add_argument("--years", type=int, nargs="*", default=None)
    sc.add_argument("--flow", default=None,
                    help="投資部門別情報の CSV [Date, Section, NetBuyingAmount]")
    sc.add_argument("--as-of", default=None)
    sc.add_argument("--bin-size", type=float, default=100.0)
    sc.add_argument("--n-bins", type=int, default=None,
                    help="価格レンジの分割数。--bin-size と排他")
    sc.add_argument("--lookback", type=int, default=250,
                    help="価格帯別出来高を測る営業日数（1年=250、2年=500）")
    sc.add_argument("--top-n", type=int, default=3)
    sc.add_argument("--weighting", choices=["mktcap", "equal"], default="mktcap")
    sc.add_argument("--max-per-sector", type=int, default=None)
    sc.add_argument("--weeks", type=int, default=3,
                    help="海外投資家の連続買い越し週数")
    sc.add_argument("--no-gate", action="store_true",
                    help="Layer 2 のゲートを外す（フローが無いとき用）")
    sc.add_argument("--market", default=MARKET_ALL_JP,
                    help=f"投資部門別情報の市場名。既定 {MARKET_ALL_JP}"
                         f"（10年を通して切れないのはこれだけ）。"
                         f"選べるのは {'/'.join(SECTION_MARKETS)}")
    sc.add_argument("--date-basis", choices=["published", "week_end"],
                    default="published",
                    help="いつ読めたかを実際の公表日で見るか（published）、"
                         "集計週+6日で見積もるか（week_end）。"
                         "Date はどちらでも集計週")
    sc.add_argument("--out", default=None, help="買い推奨リストの CSV 出力先")
    sc.add_argument("--out-all", default=None, help="全診断の CSV 出力先")
    sc.add_argument("--out-json", default=None,
                    help="画面（web/demand.html）が読む JSON の出力先。"
                         "銘柄コードを含むので public に置かないこと")

    args = ap.parse_args(argv)

    bin_size = None if args.n_bins is not None else args.bin_size
    result = screen_from_disk(
        root=args.root, years=args.years, trading_flow_csv=args.flow,
        as_of=args.as_of, bin_size=bin_size, n_bins=args.n_bins,
        lookback=args.lookback, top_n=args.top_n, weighting=args.weighting,
        max_stocks_per_sector=args.max_per_sector,
        consecutive_weeks=args.weeks, no_gate=args.no_gate,
        market=args.market, date_basis=args.date_basis,
    )

    buy = result.to_frame("buy")

    # 書き出しを先にする。表示を先にすると、head に繋いだときに
    # BrokenPipe でここまで来ず、CSV が書かれないまま終わる。
    written = []
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        buy.to_csv(args.out, index=False)
        written.append(f"買い推奨リスト: {args.out}")
    if args.out_all:
        Path(args.out_all).parent.mkdir(parents=True, exist_ok=True)
        result.to_frame("all").to_csv(args.out_all, index=False)
        written.append(f"全診断: {args.out_all}")
    if args.out_json:
        import json as _json
        Path(args.out_json).parent.mkdir(parents=True, exist_ok=True)
        payload = result.to_payload(config={
            "top_n": args.top_n, "weeks": args.weeks, "lookback": args.lookback,
            "bin_size": bin_size, "n_bins": args.n_bins,
            "weighting": args.weighting, "market": args.market,
            "date_basis": args.date_basis, "no_gate": bool(args.no_gate),
        })
        with open(args.out_json, "w", encoding="utf-8") as fh:
            _json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        written.append(f"画面用 JSON: {args.out_json}")

    try:
        print(result.summary())
        for line in written:
            print(line)
        if len(buy):
            print()
            print(buy.to_string(index=False))
    except BrokenPipeError:
        pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
