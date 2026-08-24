"""
需給フロー投資システム
======================

SDD Spec「需給フロー投資システム」§2〜§4 の実装。

このモジュールは I/O をしない。DataFrame を受け取って DataFrame を返す。
実データ（data/jquants/ の parquet）を仕様書の語彙に直す変換は
最後の「実データとの接続」節にまとめてある。

構成
----
    SectorMomentumAnalyzer   §3.1  Layer 1 & 2  業種別の信用需給ストレス
    VolumeProfileDiagnoser   §3.2  Layer 3      価格帯別出来高と3段階診断
    DemandFlowPipeline       §4    買い推奨リスト／厳禁リストへの振り分け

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
        海外投資家が売り越しなら候補を出さないか。
        投資部門別情報は業種別の内訳を持たないので、業種ごとの結合は
        できない。市場全体のゲートとしてのみ使える。
    min_foreign_net_buying
        ゲートの閾値。既定 0.0（売り越しなら止める）。
    flow_publication_lag_days
        投資部門別情報の公表ラグ（暦日）。週次で、翌週木曜に出る。
    require_flow
        フローが1行も無いときにどうするか。True なら空を返す
        （metadata の Fail-Safe に倒す）。False ならゲートを素通り。
    """

    top_n: int = 3
    ascending: bool = True
    foreign_gate: bool = True
    foreign_section: str = SECTION_FOREIGN
    min_foreign_net_buying: float = 0.0
    flow_publication_lag_days: int = 6
    require_flow: bool = True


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

        merged = merged.dropna(subset=[COL_SECTOR17, COL_PRESSURE, COL_MKTCAP])
        merged = merged[merged[COL_MKTCAP] > 0]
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

    def _foreign_flow_is_positive(
        self,
        trading_flow: pd.DataFrame,
        when: pd.Timestamp,
    ) -> bool:
        """判断日の時点で公表済みの、直近の海外投資家フローが買い越しか。"""
        cfg = self.sector_config

        if trading_flow is None or len(trading_flow) == 0:
            return not cfg.require_flow

        _require_columns(trading_flow, [COL_DATE, COL_SECTION, COL_NET_BUY],
                         "filter_top_sectors(trading_flow)")
        f = trading_flow.copy()
        f[COL_DATE] = _to_ns(f[COL_DATE])
        f = f[f[COL_SECTION].astype(str) == cfg.foreign_section]
        f = f.dropna(subset=[COL_DATE, COL_NET_BUY])
        if f.empty:
            return not cfg.require_flow

        f["_available_from"] = f[COL_DATE] + pd.Timedelta(days=cfg.flow_publication_lag_days)
        f = f[f["_available_from"] <= when]
        if f.empty:
            return not cfg.require_flow

        latest = f.sort_values("_available_from").iloc[-1]
        return bool(latest[COL_NET_BUY] > cfg.min_foreign_net_buying)


# ---------------------------------------------------------------------------
# §3.2  Layer 3: VolumeProfileDiagnoser
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RegimeConfig:
    """diagnose_regime / classify_margin_trend の設定。

    upper_band
        §3.2 Regime_B の「POC の上 5%」。0.05 は仕様書の値。
    trend_lookback
        §4 の「過去1年間」。信用残高は週次なので 52 本。
    trend_bottom_pct / trend_top_pct
        §4 の「ボトム20%以下」。上側は対称に 80%。
    trend_min_periods
        観測が少ないうちに 'DECREASING' を出さないための下限。
    """

    upper_band: float = 0.05
    trend_lookback: int = 52
    trend_bottom_pct: float = 0.20
    trend_top_pct: float = 0.80
    trend_min_periods: int = 20


class VolumeProfileDiagnoser:
    """§3.2 価格帯別出来高から POC を出し、需給レジームを3段階で診断する。"""

    def __init__(self, config: RegimeConfig | None = None) -> None:
        self.config = config or RegimeConfig()

    # -- 価格帯別出来高 -----------------------------------------------------

    def calculate_profile(
        self,
        ticker_df: pd.DataFrame,
        bin_size: float,
    ) -> tuple[pd.DataFrame, float]:
        """価格帯別出来高と POC の中央値を返す。

        Parameters
        ----------
        ticker_df
            [AdjustmentClose, AdjustmentVolume]。1銘柄ぶん。
        bin_size
            価格帯の幅（円）。

        Returns
        -------
        (profile, poc_mid_price)
            profile : [PriceBin, VolumeSum]。PriceBin は pd.Interval
                      （closed='left'）で、価格の昇順。
            poc_mid_price : 出来高が最大の価格帯の中央値。

        価格帯の境界は bin_size の倍数に固定する（データの最小値から
        刻むのではない）。そうしないと、1日足すだけで全部の境界が動いて
        POC が別の帯に移る。同じ銘柄を毎日診断するのに、昨日と今日で
        帯が違っては話にならない。

        出来高が最大の帯が複数あるときは、価格の低いほうを採る。
        """
        _require_columns(ticker_df, [COL_CLOSE, COL_VOLUME], "calculate_profile(ticker_df)")
        if not np.isfinite(bin_size) or bin_size <= 0:
            raise ValueError(f"bin_size は正の有限値である必要があります: {bin_size!r}")

        d = ticker_df[[COL_CLOSE, COL_VOLUME]].copy()
        d = d[np.isfinite(d[COL_CLOSE]) & np.isfinite(d[COL_VOLUME])]
        d = d[d[COL_CLOSE] > 0]
        if d.empty:
            raise ValueError(
                "calculate_profile: 有効な行がありません。"
                " AdjustmentClose と AdjustmentVolume が両方とも数値で、"
                " 終値が正である行が要ります。"
            )

        idx = np.floor(d[COL_CLOSE].to_numpy(dtype=float) / bin_size).astype(np.int64)
        d["_bin"] = idx

        agg = (d.groupby("_bin", sort=True)[COL_VOLUME]
                 .sum()
                 .reset_index()
                 .rename(columns={COL_VOLUME: "VolumeSum"}))

        # 端数の丸め。bin_size が 0.1 のようなときに 2100.0000000000002 に
        # ならないようにする。円建ての価格帯なので 10 桁もあれば足りる。
        left = np.round(agg["_bin"].to_numpy(dtype=float) * bin_size, 10)
        right = np.round(left + bin_size, 10)
        agg["PriceBin"] = [pd.Interval(l, r, closed="left") for l, r in zip(left, right)]

        profile = agg[["PriceBin", "VolumeSum"]].reset_index(drop=True)

        # idxmax は最初に現れた最大値の位置を返す。profile は価格の昇順
        # なので、同点なら価格の低いほうになる。
        poc_row = profile.loc[profile["VolumeSum"].idxmax()]
        poc_bin: pd.Interval = poc_row["PriceBin"]
        poc_mid_price = float((poc_bin.left + poc_bin.right) / 2.0)

        return profile, poc_mid_price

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
        """
        cfg = self.config
        s = pd.Series(margin_buy_balance).dropna().astype(float)
        if len(s) < cfg.trend_min_periods:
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

        upper = right * (1.0 + cfg.upper_band)
        if right < price <= upper:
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

    @property
    def regime(self) -> str:
        return self.diagnosis.regime

    @property
    def action(self) -> str:
        return self.diagnosis.action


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

    @property
    def buy_codes(self) -> list[str]:
        return [v.code for v in self.buy]

    @property
    def avoid_codes(self) -> list[str]:
        return [v.code for v in self.avoid]


class DemandFlowPipeline:
    """§3.2 の診断を銘柄群に当てて、買い推奨／厳禁に振り分ける。"""

    def __init__(self, diagnoser: VolumeProfileDiagnoser | None = None) -> None:
        self.diagnoser = diagnoser or VolumeProfileDiagnoser()

    def screen(
        self,
        targets: Mapping[str, pd.DataFrame],
        margin_balances: Mapping[str, pd.Series] | None = None,
        bin_size: float = 100.0,
        lookback: int = 250,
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
        bin_size
            価格帯の幅（円）。
        lookback
            価格帯別出来高を測る営業日数。

        現在値は、渡された表の最後の AdjustmentClose を使う。
        Date 列があればそれで並べ替えてから採る。無ければ行の順を信じる。
        """
        margin_balances = margin_balances or {}
        result = ScreenResult()

        for code, df in targets.items():
            _require_columns(df, [COL_CLOSE, COL_VOLUME], f"screen(targets[{code!r}])")
            d = df.copy()
            if COL_DATE in d.columns:
                d = d.sort_values(COL_DATE)
            d = d.tail(lookback)

            profile, poc_mid = self.diagnoser.calculate_profile(d, bin_size)
            poc_bin = VolumeProfileDiagnoser.poc_interval(profile)

            current_price = float(d[COL_CLOSE].dropna().iloc[-1])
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
