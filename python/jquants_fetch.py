"""
J-Quants API (V2) データ取得層
==============================

セクター間資金フロー有向ネットワーク プロジェクト用。
取得したデータを Google Drive 同期フォルダ配下に parquet で蓄積する。

認証情報の扱い
--------------
API キーはコードにもドキュメントにも書かない。環境変数から読む。
名前は JQUANTS_API_KEY / JQUANTS_API のどちらでもよい（先に見つかった方）。

    export JQUANTS_API_KEY="..."          # macOS / Linux
    setx JQUANTS_API_KEY "..."            # Windows

または同ディレクトリの .env（.gitignore 必須）:

    JQUANTS_API_KEY=...

メールアドレスとパスワードは V2 では使わない。ダッシュボードで API キーを
発行するときだけのもので、このスクリプトには渡さないし、渡す口も無い。

★ 実行前に必ず確認すべき項目（未検証）
--------------------------------------
本モジュールは実 API に対して一度も実行されていない。以下は公式ドキュメント
ベースの記述であり、実レスポンスとの突合が済んでいない。
最初に必ず `python jquants_fetch.py probe` を実行し、下の定数を実物に
合わせること。probe は候補パスを順に叩いて、通ったものを教えてくれる。

  1. BASE_URL              : ベース URL
  2. ENDPOINTS             : 各エンドポイントのパス
  3. COLUMNS               : レスポンスのカラム名（特に売買代金 = "Va"）
  4. RESULT_KEY            : レスポンス JSON のうちデータ本体が入るキー名
  5. PAGINATION_KEY        : ページネーションのキー名
  6. レート制限の具体値     : プランごとに異なる。429 の挙動を実測すること

使い方（仕様書 §9 のフェーズに対応）
------------------------------------
    python jquants_fetch.py probe                       # フェーズ1
    python jquants_fetch.py month  --root <Drive> --year 2026 --month 7
    python jquants_fetch.py master --root <Drive> --from 2016-01-01
    python jquants_fetch.py bulk   --root <Drive> --from 2016 --to 2026
    python jquants_fetch.py panel  --root <Drive> --sector sector17
    python jquants_fetch.py csv    --root <Drive> --out panel.csv

最後の csv が、ブラウザ側（web/index.html）に食わせる形の CSV を書き出す。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Sequence

import numpy as np
import pandas as pd
import requests

# ---------------------------------------------------------------------------
# 要検証の定数（probe の出力に合わせて修正すること）
# ---------------------------------------------------------------------------

BASE_URL = "https://api.jquants.com"

# 2026-08-20 に probe で実測した値（run #2）。推測ではない。
ENDPOINTS = {
    "daily_quotes": "/v2/equities/bars/daily",
    "master": "/v2/equities/master",
    "short_ratio": "/v2/markets/short-ratio",
    # 信用取引週末残高。weekly- が付くと 404 だった。実測は margin-interest。
    "margin_weekly": "/v2/markets/margin-interest",
    # 投資部門別情報。公式仕様（2026-08、eq-investor-types）より。
    # v1 の /markets/trades_spec は 2026-06-01 に廃止済み。旧パスは使わない。
    "investor_type": "/v2/equities/investor-types",
}

# probe が順に試す候補。当たったものを --write-config で保存できる。
# ここに並べているのは「試す価値がある綴り」であって、
# どれが正しいかを知っているわけではない。
ENDPOINT_CANDIDATES = {
    "daily_quotes": [
        "/v2/equities/bars/daily",
        "/v2/prices/daily_quotes",
        "/v2/equities/daily_quotes",
    ],
    "master": [
        "/v2/equities/master",
        "/v2/listed/info",
        "/v2/equities/listed",
    ],
    "short_ratio": [
        "/v2/markets/short-ratio",
        "/v2/markets/short_selling",
        "/v2/markets/short-selling",
    ],
    "margin_weekly": [
        "/v2/markets/margin-interest",          # 実測で通ったもの
        "/v2/markets/weekly-margin-interest",
        "/v2/markets/weekly_margin_interest",
    ],
    # 投資部門別売買状況（需給フロー投資システムの Layer 2 が使う）。
    # ★ どれも未検証。probe を通していない。
    # 仕様書は /markets/trading_by_investor_type と名指ししているが、
    # これは V1 の綴りである可能性が高い。他の4つはすべて V2 で
    # ハイフン区切りだったので、その線も並べてある。
    #
    # なお、これは市場区分（プライム等）ごとの集計で、17業種の内訳は
    # 持たない。業種別に結合することはできない（demand_flow.py の C.1）。
    "investor_type": [
        "/v2/equities/investor-types",          # 公式仕様の値
        # 以下は当てずっぽうで並べていたもの。全部外れだった
        # （/markets/ ではなく /equities/ の下だった）。
        # probe が当たりを探すときのために残してある。
        "/v2/markets/trades-spec",
        "/v2/markets/trading-by-investor-type",
    ],
}

# レスポンス JSON のデータ本体キー。エンドポイントごとに異なる可能性がある。
# 実測: 4エンドポイントとも本体は "data"。トップレベルは ['data'] だけだった。
RESULT_KEY = {
    "daily_quotes": "data",
    "master": "data",
    "short_ratio": "data",
    "margin_weekly": "data",
    "investor_type": "data",
}

# 公式仕様（eq-investor-types）が pagination_key と明記しているのを確認した。
# 長らく「どの応答にもトークンが現れず名前を確認できていない」ままだったが、
# 少なくとも名前は正しい。
PAGINATION_KEY = "pagination_key"

# 実測済み（2026-08-20）。
#   daily_quotes: Date Code O H L C UL LL Vo Va AdjFactor AdjO AdjH AdjL
#                 AdjC AdjVo MktCap ExRT
#   master:       Date Code CoName CoNameEn S17 S17Nm S33 S33Nm ScaleCat
#                 Mkt MktNm Mrgn MrgnNm ProdCat
#   short_ratio:  Date S33 SellExShortVa ShrtWithResVa ShrtNoResVa
#                 → 33業種単位。銘柄単位ではない
#   margin_weekly: Date Code ShrtVol LongVol ShrtNegVol LongNegVol
#                 ShrtStdVol LongStdVol IssType
#                 → 銘柄単位・週次。金曜の日付で 4,257 行。
#                   平日を指定すると 0 行が返るので注意
# 業種コードは Sector17Code ではなく S17 だった。ここを間違えたまま回すと
# build_sector_turnover が KeyError で止まる（黙って壊れはしない）。
COLUMNS = {
    "date": "Date",
    "code": "Code",
    "turnover": "Va",     # 売買代金。実測で確認
    "volume": "Vo",
    "close": "C",
    "sector17": "S17",
    "sector33": "S33",
}

TIMEOUT = 60
MAX_RETRY = 6

CONFIG_NAME = "jquants_schema.json"


# ---------------------------------------------------------------------------
# 認証と HTTP
# ---------------------------------------------------------------------------

# キーを探す環境変数の名前。先に見つかったものを使う。
# JQUANTS_API_KEY が本来の名前だが、JQUANTS_API で登録されている環境が
# あるので両方見る。どちらでも動くようにしておけば、名前を直すか
# そのままにするかを後から選べる。
API_KEY_ENV_NAMES = ("JQUANTS_API_KEY", "JQUANTS_API")


def get_api_key() -> str:
    """環境変数または .env から API キーを読む。コードに直接書かないこと。"""
    for name in API_KEY_ENV_NAMES:
        key = os.environ.get(name)
        if key and key.strip():
            return key.strip()

    env_path = Path(__file__).with_name(".env")
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            for name in API_KEY_ENV_NAMES:
                if line.startswith(name + "="):
                    v = line.split("=", 1)[1].strip().strip('"').strip("'")
                    if v:
                        return v

    raise RuntimeError(
        "API キーが見つかりません。次のどれかに入れてください: "
        + " / ".join(API_KEY_ENV_NAMES) + "\n"
        "  export JQUANTS_API_KEY='...'   (macOS / Linux)\n"
        "  setx JQUANTS_API_KEY \"...\"     (Windows、開き直しが要る)\n"
        "か、このファイルと同じ場所に .env を置いてください（.gitignore 必須）。"
    )


def load_config() -> None:
    """probe --write-config が書いた実測スキーマがあれば読み込む。

    ここで上書きするのは「実際に叩いて通った」パスとキーだけ。
    無ければ上の既定値のまま動く（＝未検証のまま動く）ので、
    最初に probe を通すこと。
    """
    p = Path(__file__).with_name(CONFIG_NAME)
    if not p.exists():
        return
    cfg = json.loads(p.read_text(encoding="utf-8"))
    global BASE_URL, PAGINATION_KEY
    BASE_URL = cfg.get("base_url", BASE_URL)
    PAGINATION_KEY = cfg.get("pagination_key", PAGINATION_KEY)
    ENDPOINTS.update(cfg.get("endpoints", {}))
    RESULT_KEY.update(cfg.get("result_key", {}))
    COLUMNS.update(cfg.get("columns", {}))
    print(f"[config] {p.name} を読み込みました（{cfg.get('probed_at', '?')} 時点）")


class OutOfCoverage(RuntimeError):
    """契約している期間の外を要求した。

    J-Quants は契約範囲外の日付に対して 400 を返し、本文で
    「Your subscription covers the following dates: YYYY-MM-DD ~ 」と
    教えてくれる。10年ローリングなので、古い側の境界は毎日動く。

    これは「取れない」であって「壊れた」ではないので、普通の
    RuntimeError と分けておく。呼ぶ側は境界まで日付を進めればよい。
    """

    def __init__(self, message: str, start: str | None = None,
                 end: str | None = None):
        super().__init__(message)
        self.start = start
        self.end = end


# 実際に返ってきた契約範囲。最初の 400 で埋まる。
COVERAGE: dict[str, str | None] = {"start": None, "end": None}

_COVERAGE_RE = re.compile(
    r"covers the following dates:\s*(\d{4}-\d{2}-\d{2})\s*~\s*(\d{4}-\d{2}-\d{2})?"
)


def _request(path: str, params: dict | None = None,
             raise_on_error: bool = True) -> dict | None:
    """GET 一発。429 / 5xx は指数バックオフで再試行する。

    raise_on_error=False なら 4xx で例外を投げずに None を返す。
    probe が候補パスを総当たりするときに使う。
    """
    url = BASE_URL + path
    headers = {"x-api-key": get_api_key()}
    wait = 1.0

    for attempt in range(MAX_RETRY):
        r = requests.get(url, headers=headers, params=params, timeout=TIMEOUT)

        if r.status_code == 200:
            return r.json()

        if r.status_code in (429, 500, 502, 503, 504):
            retry_after = r.headers.get("Retry-After")
            sleep = float(retry_after) if retry_after else wait
            print(f"  [{r.status_code}] {sleep:.0f}秒待機して再試行 "
                  f"({attempt + 1}/{MAX_RETRY})")
            time.sleep(sleep)
            wait = min(wait * 2, 120)
            continue

        # 契約範囲外。日付を進めれば取れるので、他の 4xx と区別する。
        # raise_on_error に関係なく投げる ── probe が「通らず」と誤解して
        # 別のパスを試し始めるのを避けるため。
        if r.status_code == 400:
            m = _COVERAGE_RE.search(r.text)
            if m:
                start, end = m.group(1), m.group(2)
                if COVERAGE["start"] is None:
                    COVERAGE["start"], COVERAGE["end"] = start, end
                raise OutOfCoverage(
                    f"契約範囲は {start} 〜 {end or '（現在まで）'}。"
                    f"要求 {params} はその外です。", start, end)

        if not raise_on_error:
            return None

        # 認証エラーだけは、何が起きているか分かる形で出す
        if r.status_code in (401, 403):
            raise RuntimeError(
                f"{r.status_code} {url}\n"
                "API キーが違うか、プランで使えないエンドポイントです。\n"
                "ダッシュボードでキーを再発行して、環境変数を入れ直してください。\n"
                f"{r.text[:300]}"
            )
        raise RuntimeError(f"{r.status_code} {url}\n{r.text[:500]}")

    raise RuntimeError(f"再試行上限に到達: {url}")


def _extract_records(payload: dict, dataset: str) -> list[dict]:
    """レスポンス JSON からデータ本体のリストを取り出す。"""
    key = RESULT_KEY.get(dataset)
    if key is not None:
        return payload[key]

    candidates = [
        k for k, v in payload.items()
        if isinstance(v, list) and k != PAGINATION_KEY
    ]
    if len(candidates) != 1:
        raise RuntimeError(
            f"データ本体のキーを自動判定できません: {list(payload.keys())}\n"
            f"RESULT_KEY['{dataset}'] を明示的に設定してください。"
        )
    return payload[candidates[0]]


def _body_key(payload: dict, dataset: str) -> str:
    """レスポンスのうち、データ本体が入っているキー名を返す。"""
    key = RESULT_KEY.get(dataset)
    if key is not None:
        return key
    cands = [k for k, v in payload.items()
             if isinstance(v, list) and k != PAGINATION_KEY]
    return cands[0] if len(cands) == 1 else ""


def fetch_paginated(dataset: str, params: dict) -> pd.DataFrame:
    """ページネーションを追い切って 1 つの DataFrame にまとめる。

    PAGINATION_KEY の名前が実物と違うと、1ページ目だけ取って
    「取り切った」と勘違いする。これは例外を出さないまま
    データを落とすので、いちばん見つけにくい壊れ方になる。

    そこで、本体キー以外に文字列の値を持つキーがレスポンスに現れ、
    それが PAGINATION_KEY でないときは、続きがあるとみなして落とす。
    黙って欠けるより、止まって名前を教えてくれる方がよい。
    """
    path = ENDPOINTS[dataset]
    records: list[dict] = []
    p = dict(params)
    pages = 0

    while True:
        payload = _request(path, p)
        body = _body_key(payload, dataset)
        records.extend(_extract_records(payload, dataset))
        pages += 1

        token = payload.get(PAGINATION_KEY)

        if not token:
            unknown = [
                k for k, v in payload.items()
                if k != body and k != PAGINATION_KEY
                and isinstance(v, str) and v
            ]
            if unknown:
                raise RuntimeError(
                    f"{dataset}: 見覚えのないキーが返っています: {unknown}\n"
                    f"これがページネーションのトークンなら、いまの設定"
                    f"（PAGINATION_KEY = {PAGINATION_KEY!r}）では続きを取りに行けず、"
                    f"{len(records)}行で打ち切られます。\n"
                    f"PAGINATION_KEY を実物に合わせてから回し直してください。"
                )
            break

        p[PAGINATION_KEY] = token
        if pages > 10000:
            raise RuntimeError(f"{dataset}: ページ数が異常です。無限ループの疑い。")

    return pd.DataFrame(records)


# ---------------------------------------------------------------------------
# 最初に必ず実行するもの（仕様書 §9 フェーズ1）
# ---------------------------------------------------------------------------

def probe_schema(sample_date: str | None = None,
                 write_config: bool = False,
                 show_samples: bool = False,
                 datasets: Sequence[str] | None = None) -> dict:
    """候補パスを順に叩いて、通ったものとカラム名を報告する。

    **他のどの関数よりも先にこれを実行すること。**
    ここが合っていないまま10年分を回すと、全部やり直しになる。

    --write-config を付けると、通った組み合わせを jquants_schema.json に
    書き出す。以後の実行はそれを読む。認証情報は書き込まない。

    show_samples は既定で False。カラムの中身を1件だけ表示する機能だが、
    それは実データそのものなので、CI のログに出すと公開リポジトリでは
    そのまま配布になる（仕様書 §10 の第三者提供の可否は未確認）。
    手元で目視するときだけ --show-samples を付けること。

    datasets を渡すとそれだけを試す。1つのエンドポイントの綴りを
    詰めるときに、通っているものまで叩き直さずに済む。

    ★ 回す対象は ENDPOINT_CANDIDATES のキーそのものにしてある。
    以前ここに別のタプルを直書きしていたせいで、最後の missing 判定
    （ENDPOINT_CANDIDATES 側を見ている）と食い違い、候補に足したのに
    probe されないデータセットが常に missing に残って、他が全部通っても
    「⚠ ゲート1は未通過」と出ていた。表は1つにする。
    """
    if sample_date is None:
        # 直近の平日。祝日なら空が返るので、数日ぶん試す
        d = date.today() - timedelta(days=1)
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        sample_date = d.isoformat()

    # 週末残高は週次なので、平日の日付では 0 行が返る。金曜も試す。
    d0 = datetime.strptime(sample_date, "%Y-%m-%d").date()
    fridays = []
    d = d0
    while len(fridays) < 3:
        if d.weekday() == 4:
            fridays.append(d.isoformat())
        d -= timedelta(days=1)

    # 投資部門別は週次で、公表は木曜。単日の date では 0 行が返るだけの
    # 可能性が高いので、期間を先に試す。8週あれば公表ラグと祝日週を
    # 跨いでも1本は入る。
    eight_weeks_ago = (d0 - timedelta(days=56)).isoformat()

    PARAM_CANDIDATES = {
        "margin_weekly": [{"date": f} for f in fridays] + [{"date": sample_date}, {}],
        # 公式仕様（eq-investor-types）は from / to（公表日の範囲）。
        # YYYYMMDD でも YYYY-MM-DD でも通る、と書かれている。
        # 週次で公表は木曜なので、8週あれば祝日週を跨いでも1本は入る。
        "investor_type": [
            {"from": eight_weeks_ago, "to": sample_date},
            {"from": eight_weeks_ago.replace("-", ""),
             "to": sample_date.replace("-", "")},
            {},
        ],
    }
    DEFAULT_PARAMS = [{"date": sample_date}, {}]

    targets = list(datasets) if datasets else list(ENDPOINT_CANDIDATES)
    unknown = [d for d in targets if d not in ENDPOINT_CANDIDATES]
    if unknown:
        raise KeyError(
            f"知らないデータセットです: {unknown}。"
            f" 候補があるのは {list(ENDPOINT_CANDIDATES)}。"
        )

    print(f"サンプル日: {sample_date}")
    print(f"BASE_URL  : {BASE_URL}")
    if len(targets) != len(ENDPOINT_CANDIDATES):
        print(f"対象      : {targets}（一部だけ）")
    print()

    found: dict[str, dict] = {}

    for dataset in targets:
        print("=" * 72)
        print(f"[{dataset}]")
        # targets は ENDPOINT_CANDIDATES のキーから作っているので直接引く。
        # .get(dataset, [ENDPOINTS[dataset]]) と書くと、既定値が先に
        # 評価されて ENDPOINTS に無いデータセットで KeyError になる。
        cands = ENDPOINT_CANDIDATES[dataset]
        plist = PARAM_CANDIDATES.get(dataset, DEFAULT_PARAMS)
        best = None          # 行が取れたもの。無ければ 200 が返った最初のもの

        for path in cands:
            for params in plist:
                try:
                    raw = _request(path, params, raise_on_error=False)
                except OutOfCoverage as exc:
                    print(f"  {path} {params} … 契約範囲外: {exc}")
                    continue
                except RuntimeError as exc:
                    print(f"  {path} {params} … {exc}")
                    continue
                if raw is None:
                    print(f"  {path} {params} … 通らず")
                    continue

                try:
                    df = pd.DataFrame(_extract_records(raw, dataset))
                except RuntimeError as exc:
                    print(f"  {path} {params} … 本体キーの判定に失敗: {exc}")
                    continue

                body_key = RESULT_KEY.get(dataset) or next(
                    (k for k, v in raw.items()
                     if isinstance(v, list) and k != PAGINATION_KEY), None)

                # 本体以外のキー。ページネーションのトークンがここに出る。
                others = {k: type(v).__name__ for k, v in raw.items() if k != body_key}

                rec = {
                    "path": path, "params": params, "result_key": body_key,
                    "columns": list(df.columns), "rows": len(df),
                    "keys": list(raw.keys()), "other_keys": others,
                    "df": df,
                }
                if len(df):
                    best = rec
                    break
                print(f"  △ {path} {params} … 通ったが 0 行")
                if best is None:
                    best = rec
            if best is not None and best["rows"]:
                break

        if best is None:
            print(f"  ❌ どの候補も通りませんでした: {cands}")
            continue

        df = best.pop("df")
        print(f"  ✅ {best['path']}  params={best['params']}")
        print(f"     トップレベルのキー: {best['keys']}")
        print(f"     行数: {best['rows']}")
        print("     カラム:")
        for c in df.columns:
            if show_samples:
                ex = df[c].iloc[0] if len(df) else None
                print(f"       {c:<24} {str(df[c].dtype):<10} 例: {ex!r}")
            else:
                print(f"       {c:<24} {str(df[c].dtype)}")
        if not show_samples:
            print("     （中身は出していません。見るなら --show-samples）")

        # ページネーション。ここを取り違えると黙ってデータが欠ける
        if best["other_keys"]:
            print(f"     本体以外のキー: {best['other_keys']}")
            if PAGINATION_KEY in best["other_keys"]:
                print(f"     → PAGINATION_KEY = {PAGINATION_KEY!r} は実在します")
            else:
                print(f"     ⚠ PAGINATION_KEY = {PAGINATION_KEY!r} が見当たりません。"
                      f"上のキーのどれかがトークンなら、そちらに直すこと")
        else:
            print(f"     本体以外のキーなし（この応答は1ページで収まっている）")

        found[dataset] = best

    print("=" * 72)

    # 売買代金カラムの当たりを付ける。ゲート1はここが要
    if "daily_quotes" in found:
        cols = found["daily_quotes"]["columns"]
        guess = [c for c in cols
                 if c in ("Va", "TurnoverValue", "Turnover", "Value")]
        print(f"売買代金らしいカラム: {guess or '見つからず ← COLUMNS を手で直すこと'}")
        if guess:
            COLUMNS["turnover"] = guess[0]

    if "master" in found:
        cols = found["master"]["columns"]
        for key, pats in (("sector17", ("Sector17Code", "Sector17", "S17")),
                          ("sector33", ("Sector33Code", "Sector33", "S33"))):
            hit = [c for c in cols if c in pats]
            print(f"{key} らしいカラム: {hit or '見つからず'}")
            if hit:
                COLUMNS[key] = hit[0]

    if write_config and found:
        cfg = {
            "probed_at": datetime.now().isoformat(timespec="seconds"),
            "base_url": BASE_URL,
            "pagination_key": PAGINATION_KEY,
            "endpoints": {k: v["path"] for k, v in found.items()},
            "result_key": {k: v["result_key"] for k, v in found.items()},
            "columns": dict(COLUMNS),
        }
        p = Path(__file__).with_name(CONFIG_NAME)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n書き出しました: {p}（認証情報は含みません）")

    # ページネーションの総括。ここが未確定のまま10年分を回すのは危ない
    seen_pag = {d: (PAGINATION_KEY in f["other_keys"]) for d, f in found.items()}
    if any(seen_pag.values()):
        print(f"ページネーション: {PAGINATION_KEY!r} を実際に確認しました")
    else:
        print(f"ページネーション: どの応答にも {PAGINATION_KEY!r} が出ませんでした。")
        print("  1日分が1ページに収まっているだけかもしれないし、キー名が")
        print("  違うのかもしれません。fetch_paginated は、本体以外に文字列の")
        print("  キーが出てきたら止まるようにしてあるので、黙って欠けることは")
        print("  ありませんが、10年分を回す前に一度は確認しておくこと。")

    # 判定する対象は、回した対象と同じにする。ここを ENDPOINT_CANDIDATES
    # 固定にすると、--dataset で一部だけ試したときに残りが全部
    # 「通らなかった」ことになる。
    missing = [d for d in targets if d not in found]
    if missing:
        print(f"\n⚠ ゲート1は未通過です。通らなかったもの: {missing}")
        print("  ここが合っていないまま先へ進むと、10年分の取得をやり直すことになります。")
    elif len(targets) == len(ENDPOINT_CANDIDATES):
        print("\n✅ ゲート1: 全エンドポイントが取得できました。")
    else:
        rest = [d for d in ENDPOINT_CANDIDATES if d not in targets]
        print(f"\n✅ {targets} は取得できました。")
        print(f"  ゲート1の判定には残り {rest} も要ります（--dataset を外して回すこと）。")

    return found


# ---------------------------------------------------------------------------
# 保存先のレイアウト
# ---------------------------------------------------------------------------

def storage_paths(root: str | Path) -> dict[str, Path]:
    """Google Drive 同期フォルダ配下のディレクトリ構成を作る。

    root には Drive for Desktop でマウントされたローカルパスを渡す。
    例) macOS: ~/Library/CloudStorage/GoogleDrive-<mail>/My Drive/jquants
        Windows: G:/マイドライブ/jquants
        Colab  : /content/drive/MyDrive/jquants
    """
    root = Path(root).expanduser()
    paths = {
        "root": root,
        "raw_quotes": root / "raw" / "daily_quotes",
        "raw_master": root / "raw" / "master",
        "raw_short": root / "raw" / "short_ratio",
        "raw_margin": root / "raw" / "margin_weekly",
        "raw_investor": root / "raw" / "investor_type",
        "interim": root / "interim",
        "processed": root / "processed",
        "meta": root / "meta",
    }
    for p in paths.values():
        p.mkdir(parents=True, exist_ok=True)
    return paths


def _month_file(dirpath: Path, year: int, month: int) -> Path:
    return dirpath / f"year={year}" / f"{year}-{month:02d}.parquet"


def _year_file(dirpath: Path, year: int) -> Path:
    return dirpath / f"year={year}" / f"{year}.parquet"


def year_parts(dirpath: Path, year: int) -> list[Path]:
    """その年を読むときに開くべきファイルを返す。

    compact_year は月次ファイルを残したまま年次1本を作る。両方あるところへ
    `*.parquet` を掛けると、同じ行を二度読むことになる。売買代金なら
    ちょうど2倍。しかも当年は圧縮しないので1倍のままで、年の境目に
    log(0.5) ≒ −0.69 の段差が全業種同時に立つ。対数階差を取る変数なので、
    これは「全業種が一斉に半減した日」として VAR に入ってしまう。

    年次1本があるならそれだけを読む。無ければ月次を全部読む。
    """
    ydir = dirpath / f"year={year}"
    yf = _year_file(dirpath, year)
    if yf.exists():
        return [yf]
    return sorted(ydir.glob(f"{year}-*.parquet"))


def write_month(df: pd.DataFrame, dirpath: Path, year: int, month: int) -> Path:
    """月次ファイルとして書き出す（既存があればマージして重複排除）。

    Drive for Desktop は部分更新できずファイル全体を再アップロードするため、
    進行中の年は月次に分割しておく。年次1ファイルに日次追記すると
    毎日ファイル全体を上げ直すことになる。
    """
    path = _month_file(dirpath, year, month)
    path.parent.mkdir(parents=True, exist_ok=True)

    if path.exists():
        old = pd.read_parquet(path)
        df = pd.concat([old, df], ignore_index=True)

    subset = [c for c in (COLUMNS["date"], COLUMNS["code"]) if c in df.columns]
    if subset:
        df = df.drop_duplicates(subset=subset, keep="last")

    df.to_parquet(path, index=False, compression="zstd")
    return path


# データセット → storage_paths のキー。
# storage_paths と fetch_simple_range が別々のリストを持っていたので、
# 片方にだけ足すと KeyError になっていた。表を1つにする。
RAW_DIR_KEYS = {
    "short_ratio":   "raw_short",
    "margin_weekly": "raw_margin",
    "investor_type": "raw_investor",
}

# 年ファイルの重複判定に使う鍵。データセットごとに違う。
# 鍵が無いデータセットは全列で重複を見る。
#
# investor_type に PubDate を入れているのは意図的である。
# 2023-04-03 以降の過誤訂正は、訂正前と訂正後の両方が配信される
# （(Section, StDate, EnDate) が同じで PubDate が違う）。
# 生の置き場は両方を残す ── どちらを採るかは読む側（アダプタ）の判断で、
# 保存の時点で捨てると、あとから「訂正前は何だったか」を追えなくなる。
YEAR_FILE_KEYS = {
    "short_ratio":   ("Date", "S33"),
    "margin_weekly": ("Date", "Code"),
    "investor_type": ("Section", "StDate", "EnDate", "PubDate"),
}

# from/to が通らなかったときに日付ループへ落としてよいか。
#
# investor_type は from/to（公表日の範囲）しか受け付けない ── 公式仕様に
# date パラメータは無い。ここを日付ループに落とすと、10年ぶん約2,600営業日を
# 意味の無いパラメータで叩き続ける。実際にそれをやって、25分経っても
# 終わらなかった（run #15、中断）。
#
# short_ratio と margin_weekly は日付指定が通ることを実測済みなので残す。
ALLOW_DAILY_LOOP = {
    "short_ratio": True,
    "margin_weekly": True,
    "investor_type": False,
}

# 年ファイルに切るとき、どの列で年を見るか。
# investor_type は Date 列を持たない（PubDate / StDate / EnDate）。
# COLUMNS["date"] 決め打ちだと KeyError で落ちる。
DATE_COLUMN_CANDIDATES = {
    "investor_type": ("EnDate", "PubDate", "StDate"),
}


def write_year(df: pd.DataFrame, dirpath: Path, year: int,
               dataset: str | None = None, verbose: bool = True) -> Path:
    """年次ファイルとして書き出す（既存があれば併合して重複排除）。

    ★ ここを素の to_parquet にしてはいけない。

    J-Quants は10年ローリング（仕様書 §3.3）なので、同じ `--from` で
    取り直しても古い側は返ってこなくなる。上書きすると、手元にあって
    API からはもう取れない行が消える。実際に消えた:

        margin_weekly 2016   72,261行 → 68,459行   開始 08-26 → 09-02
        short_ratio   2016    3,026行 →  2,856行   開始 08-22 → 08-29

    週次で回すと毎週1週ぶん削れていく。write_month と同じ併合にする。
    """
    path = _year_file(dirpath, year)
    path.parent.mkdir(parents=True, exist_ok=True)

    n_old = 0
    if path.exists():
        old = pd.read_parquet(path)
        n_old = len(old)
        df = pd.concat([old, df], ignore_index=True)

    keys = YEAR_FILE_KEYS.get(dataset or "", ())
    subset = [c for c in keys if c in df.columns]
    df = df.drop_duplicates(subset=subset or None, keep="last")

    if n_old and len(df) < n_old:
        # 併合しているので減るはずがない。減ったら鍵の取り違えを疑う。
        print(f"::warning::{path} が {n_old} → {len(df)} 行に減りました。"
              f" 重複判定の鍵 {subset} が実物と合っていない可能性があります。")

    df.to_parquet(path, index=False, compression="zstd")
    if verbose and n_old:
        print(f"     （既存 {n_old} 行と併合 → {len(df)} 行）")
    return path


def compact_year(dirpath: Path, year: int, delete_months: bool = False) -> Path:
    """確定した年の月次ファイルを年次1ファイルにまとめる。

    年が明けたら実行する。以後そのファイルは書き換えないので
    Drive の再アップロードが発生しなくなる。
    """
    ydir = dirpath / f"year={year}"
    months = sorted(ydir.glob(f"{year}-*.parquet"))
    if not months:
        raise FileNotFoundError(f"月次ファイルがありません: {ydir}")

    df = pd.concat([pd.read_parquet(p) for p in months], ignore_index=True)
    subset = [c for c in (COLUMNS["date"], COLUMNS["code"]) if c in df.columns]
    if subset:
        df = df.drop_duplicates(subset=subset, keep="last")

    out = _year_file(dirpath, year)
    df.to_parquet(out, index=False, compression="zstd")

    if delete_months:
        for p in months:
            p.unlink()
    return out


def log_fetch(meta_dir: Path, record: dict) -> None:
    """取得ログを追記する。何をいつ取ったかを必ず残す。"""
    record = {"ts": datetime.now().isoformat(timespec="seconds"), **record}
    with (meta_dir / "fetch_log.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# 取得ジョブ
# ---------------------------------------------------------------------------

def business_days(start: str, end: str) -> list[str]:
    """営業日カレンダーは別途取得すべきだが、暫定で平日を返す。

    土日は API が空を返すだけなので実害はないが、リクエスト数が
    約 1.4 倍になる。取引カレンダーのエンドポイントを確認したら
    そちらに差し替えること。
    """
    d0 = datetime.strptime(start, "%Y-%m-%d").date()
    d1 = datetime.strptime(end, "%Y-%m-%d").date()
    out = []
    d = d0
    while d <= d1:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _already_have(paths: dict, year: int, month: int) -> set[str]:
    """その月について既に取れている日付。再実行を安くする。

    10年分を回すと途中で必ず落ちる。落ちたところから続けられないと、
    そのたびに最初からになる。
    """
    f = _month_file(paths["raw_quotes"], year, month)
    if not f.exists():
        f2 = _year_file(paths["raw_quotes"], year)
        if not f2.exists():
            return set()
        f = f2
    try:
        col = COLUMNS["date"]
        got = pd.read_parquet(f, columns=[col])[col].astype(str)
        return set(got.str.slice(0, 10))
    except Exception:
        return set()


def fetch_daily_quotes_range(
    root: str | Path,
    start: str,
    end: str,
    sleep: float = 0.2,
    verbose: bool = True,
    skip_existing: bool = True,
) -> None:
    """株価四本値を日付ループで取得し、月次 parquet に蓄積する。

    途中で落ちても、既に書けている月次ファイルは残る。
    再実行すると、既に取れている日は飛ばす（skip_existing）。
    飛ばさない設定でも write_month が重複排除するので冪等に動く。
    """
    paths = storage_paths(root)
    days = business_days(start, end)
    buf: dict[tuple[int, int], list[pd.DataFrame]] = {}
    seen_cache: dict[tuple[int, int], set[str]] = {}
    n_skip = 0

    # 契約範囲の外は、何度叩いても 400 が返るだけ。1回で学習して飛ばす。
    floor = COVERAGE["start"]
    n_out = 0

    for i, d in enumerate(days, 1):
        y, m = int(d[:4]), int(d[5:7])

        if floor and d < floor:
            n_out += 1
            continue

        if skip_existing:
            if (y, m) not in seen_cache:
                seen_cache[(y, m)] = _already_have(paths, y, m)
            if d in seen_cache[(y, m)]:
                n_skip += 1
                continue

        try:
            df = fetch_paginated("daily_quotes", {"date": d})
        except OutOfCoverage as exc:
            n_out += 1
            if exc.start and (floor is None or exc.start > floor):
                floor = exc.start
                if verbose:
                    print(f"  契約範囲は {exc.start} から。"
                          f"それより前は飛ばします")
            continue

        if verbose and i % 20 == 0:
            print(f"  {i}/{len(days)}  {d}  {len(df)}行")
        if not df.empty:
            buf.setdefault((y, m), []).append(df)

        # 月が変わったら書き出してメモリを解放する
        nxt = days[i] if i < len(days) else None
        if (nxt is None or (int(nxt[:4]), int(nxt[5:7])) != (y, m)) and (y, m) in buf:
            merged = pd.concat(buf.pop((y, m)), ignore_index=True)
            path = write_month(merged, paths["raw_quotes"], y, m)
            log_fetch(paths["meta"], {
                "dataset": "daily_quotes", "year": y, "month": m,
                "rows": len(merged), "path": str(path),
            })
            if verbose:
                print(f"  -> {path.name} ({len(merged)}行)")

        time.sleep(sleep)

    if verbose and n_skip:
        print(f"  （既に取れていた {n_skip} 日は飛ばしました）")
    if verbose and n_out:
        print(f"  （契約範囲外の {n_out} 日は飛ばしました。"
              f"範囲は {floor or '?'} から）")


def _year_split_column(dataset: str, df: pd.DataFrame) -> str:
    """年ファイルに切るときに見る日付列を選ぶ。

    investor_type は Date を持たない（PubDate / StDate / EnDate）。
    COLUMNS["date"] 決め打ちだと KeyError で落ちる。
    """
    cands = DATE_COLUMN_CANDIDATES.get(dataset, (COLUMNS["date"],))
    for c in cands:
        if c in df.columns:
            return c
    raise RuntimeError(
        f"{dataset}: 年に切るための日付列がありません。"
        f" 候補 {cands} / 実物 {list(df.columns)}。"
        f" probe --dataset {dataset} で実測し、DATE_COLUMN_CANDIDATES を直してください。"
    )


def fetch_simple_range(
    dataset: str,
    root: str | Path,
    start: str,
    end: str,
    sleep: float = 0.3,
    verbose: bool = True,
) -> None:
    """業種別空売り比率・信用取引週末残高を期間で取る。

    日次ループではなく from/to を投げられるなら1回で済むが、
    パラメータ名が未確認なので、まず from/to を試して、
    駄目なら日付ループに落とす。

    書き出しは write_year（併合）で行う。10年ローリングなので、
    取り直すと古い側が返ってこなくなる。上書きすると消える。
    """
    paths = storage_paths(root)
    key = RAW_DIR_KEYS[dataset]
    outdir = paths[key]

    # from/to を試す。契約範囲外だと 400 が返るが、本文が境界を教えて
    # くれるので、そこまで詰めて1回だけやり直す。
    #
    # ここを「駄目だったら日付ループ」で済ませていたのが run #15 の失敗。
    # --from 2016-01-01 は10年ローリングの窓の外（境界は 2016-08 頃）なので
    # 必ず 400 になり、そのまま日付ループへ落ちていた。
    attempts = [{"from": start, "to": end}]
    for params in attempts:
        try:
            df = fetch_paginated(dataset, params)
        except OutOfCoverage as exc:
            if exc.start and exc.start > params["from"] and len(attempts) < 2:
                if verbose:
                    print(f"  契約範囲は {exc.start} から。開始日を詰めて再試行します")
                attempts.append({**params, "from": exc.start})
            elif verbose:
                print(f"  {params} は通らず: {exc}")
            continue
        except RuntimeError as exc:
            if verbose:
                print(f"  {params} は通らず: {exc}")
            continue
        if not df.empty:
            col = _year_split_column(dataset, df)
            df["_y"] = df[col].astype(str).str.slice(0, 4).astype(int)
            for y, g in df.groupby("_y"):
                if verbose:
                    print(f"  -> year={y} ({len(g)}行)")
                p = write_year(g.drop(columns=["_y"]), outdir, int(y),
                               dataset=dataset, verbose=verbose)
                log_fetch(paths["meta"], {"dataset": dataset, "year": int(y),
                                          "rows": len(g), "path": str(p)})
            return

    # 日付ループに落とす
    if not ALLOW_DAILY_LOOP.get(dataset, True):
        raise RuntimeError(
            f"{dataset}: from/to が通りませんでした。"
            f" このデータセットは日付ループに落とせません"
            f"（公式仕様に date パラメータが無く、営業日ぶん叩いても無駄になる）。"
            f" エンドポイント {ENDPOINTS[dataset]} とパラメータの綴りを"
            f" probe --dataset {dataset} で確かめてください。"
        )
    if verbose:
        print(f"  {dataset}: 期間指定が通らないので日付ループにします")
    frames = []
    for d in business_days(start, end):
        try:
            df = fetch_paginated(dataset, {"date": d})
        except OutOfCoverage:
            continue
        except RuntimeError:
            continue
        if not df.empty:
            frames.append(df)
        time.sleep(sleep)
    if frames:
        allg = pd.concat(frames, ignore_index=True)
        col = _year_split_column(dataset, allg)
        allg["_y"] = allg[col].astype(str).str.slice(0, 4).astype(int)
        for y, g in allg.groupby("_y"):
            if verbose:
                print(f"  -> year={y} ({len(g)}行)")
            write_year(g.drop(columns=["_y"]), outdir, int(y),
                       dataset=dataset, verbose=verbose)
        return

    # ここまで来たということは1行も取れていない。黙って正常終了しない ──
    # 「取得は成功したのにゲートが閉じたまま」になると、原因の切り分けが
    # 効かなくなる（データが無いのか、売り越しなのか分からない）。
    raise RuntimeError(
        f"{dataset}: {start} 〜 {end} で1行も取れませんでした。"
        f" エンドポイント {ENDPOINTS[dataset]} かパラメータの綴りが"
        f" 実物と違う可能性があります。probe --dataset {dataset} を先に通してください。"
    )


def fetch_master_snapshots(
    root: str | Path,
    dates: list[str],
    sleep: float = 0.2,
    verbose: bool = True,
) -> pd.DataFrame:
    """上場銘柄一覧を指定日について取得し、変更差分だけを保存する。

    **株価より優先度が高い**（仕様書 §9 フェーズ3-1）。
    業種変更・上場廃止は後から復元できない。

    日次スナップショットをそのまま並べると 1GB 近くになる。
    中身はほぼ同一なので、業種コード等が変わった行だけを
    「いつ何が何に変わったか」として持つ。
    """
    paths = storage_paths(root)
    frames = []
    prev: pd.DataFrame | None = None

    for n, d in enumerate(dates, 1):
        try:
            df = fetch_paginated("master", {"date": d})
        except OutOfCoverage:
            continue                      # 契約範囲外。静かに飛ばす
        except RuntimeError as exc:
            if verbose:
                print(f"  {d}: {exc}")
            continue
        if df.empty:
            continue
        df = df.copy()
        df["_asof"] = d

        if prev is None:
            frames.append(df)
            if verbose:
                print(f"  {d}: 初回 {len(df)}行")
        else:
            key = COLUMNS["code"]
            cols = [c for c in df.columns if c != "_asof"]
            merged = df[cols].merge(
                prev[cols], on=key, how="outer", indicator=True,
                suffixes=("", "_prev"),
            )
            changed_codes = merged.loc[
                (merged["_merge"] != "both")
                | _any_col_changed(merged, cols, key),
                key,
            ]
            if len(changed_codes):
                frames.append(df[df[key].isin(changed_codes)])
                if verbose:
                    print(f"  {d}: 変更 {len(changed_codes)}件")

        prev = df
        time.sleep(sleep)

    if not frames:
        return pd.DataFrame()

    out = pd.concat(frames, ignore_index=True)
    path = paths["raw_master"] / "master_changelog.parquet"
    if path.exists():
        out = pd.concat([pd.read_parquet(path), out], ignore_index=True)
        out = out.drop_duplicates()
    out.to_parquet(path, index=False, compression="zstd")
    log_fetch(paths["meta"], {"dataset": "master", "rows": len(out),
                              "path": str(path)})
    return out


# 差分判定から外す列。中身が変わっていなくても毎回値が変わるもの。
#
# master のレスポンスには Date 列があり、これは問い合わせた日付そのもの。
# 比較に入れると全行が毎回「変わった」と判定され、差分のつもりが
# 全スナップショットの保存になる（実際にそうなっていた。120時点で
# 497,031行）。いつの状態かは _asof が持っているので、Date は要らない。
MASTER_DIFF_IGNORE = ("Date",)

# TOPIX-17 の表示名。web/flow-engine.js の SECTOR17 と同じ並び。
SECTOR17_JA = {
    "1": "食品", "2": "エネルギー資源", "3": "建設・資材", "4": "素材・化学",
    "5": "医薬品", "6": "自動車・輸送機", "7": "鉄鋼・非鉄", "8": "機械",
    "9": "電機・精密", "10": "情報通信・サービスその他", "11": "電気・ガス",
    "12": "運輸・物流", "13": "商社・卸売", "14": "小売", "15": "銀行",
    "16": "金融（除く銀行）", "17": "不動産",
}

# 空売り比率の「金額」列（実測 2026-08-20）。すでに円なので換算は要らない。
SHORT_RATIO_VALUE_COLS = ("SellExShortVa", "ShrtWithResVa", "ShrtNoResVa")

# 信用残高の「株数」列（実測 2026-08-20）。終値を掛けて円に直す。
MARGIN_VOLUME_COLS = ("ShrtVol", "LongVol", "ShrtNegVol", "LongNegVol",
                      "ShrtStdVol", "LongStdVol")


def _any_col_changed(merged: pd.DataFrame, cols: list[str], key: str):
    """マージ済みフレームで、いずれかの列が前回と変わっているかを判定する。"""
    mask = pd.Series(False, index=merged.index)
    for c in cols:
        if c == key or c in MASTER_DIFF_IGNORE:
            continue
        if f"{c}_prev" not in merged.columns:
            continue
        mask |= merged[c].astype(str) != merged[f"{c}_prev"].astype(str)
    return mask


def month_starts(start: str, end: str) -> list[str]:
    """月初の営業日らしい日付を並べる。マスタはこの粒度で十分。"""
    d0 = datetime.strptime(start, "%Y-%m-%d").date()
    d1 = datetime.strptime(end, "%Y-%m-%d").date()
    out, d = [], date(d0.year, d0.month, 1)
    while d <= d1:
        c = d
        while c.weekday() >= 5:
            c += timedelta(days=1)
        if c >= d0:
            out.append(c.isoformat())
        d = date(d.year + (d.month == 12), (d.month % 12) + 1, 1)
    return out


# ---------------------------------------------------------------------------
# パネル構築（仕様書 §4）
# ---------------------------------------------------------------------------

# 業種として扱わないコード。
#
# S17 = 99 は「その他」で、実測では 4,445 銘柄中 541 が該当する（12%）。
# ETF・REIT などが入っていて、業種ではない。仕様書 §5 は N=17 なので、
# 混ぜると18本目のノードができてしまう。しかも ETF の売買代金は大きいので、
# 残すとネットワークの重心がそちらに寄る。既定で落とす。
NON_SECTOR_CODES = ("99", "0099", "-", "")


def build_sector_turnover(
    root: str | Path,
    years: list[int] | None = None,
    sector_col: str = "sector17",
    as_of: bool = True,
    append: bool = False,
    keep_other: bool = False,
) -> pd.DataFrame:
    """業種別日次売買代金パネルを作る（interim/ に保存）。

    as_of=True なら master_changelog から **各時点の業種コード** を
    as-of 結合する（仕様書 §4-2）。現在のコードで過去を遡ると、
    業種変更のあった銘柄の売買代金が誤った業種に積まれる。

    as_of=False は「最新の業種コードで全期間を集計する」暫定版。
    比較のために残してあるが、本番の結論に使わないこと。

    keep_other=True にすると「その他」(99) も1業種として残す。
    既定は落とす。NON_SECTOR_CODES を参照。

    append=True なら、既にあるパネルの最終日より後の日だけを足す。
    日次運用でこれを使う。全期間を組み直すには10年ぶんの生データを
    手元に降ろす必要があり、Drive との往復が毎日 350MB になる。
    差分なら当月ぶんとマスタだけで済む。

    ただし append は **業種の付け替えを遡って直さない**。マスタが
    後から訂正された場合は、append を外して組み直すこと。
    """
    paths = storage_paths(root)
    tv_col = COLUMNS["turnover"]
    date_col = COLUMNS["date"]
    code_col = COLUMNS["code"]
    sec_col = COLUMNS[sector_col]

    master_path = paths["raw_master"] / "master_changelog.parquet"
    if not master_path.exists():
        raise FileNotFoundError(
            "先に fetch_master_snapshots を実行してください（master がありません）。")
    master = pd.read_parquet(master_path)
    if sec_col not in master.columns:
        raise KeyError(
            f"master に {sec_col} がありません。あるのは {list(master.columns)}。\n"
            "probe の出力に合わせて COLUMNS['%s'] を直してください。" % sector_col)

    suffix = "" if as_of else "_latestcode"
    out_path = paths["interim"] / f"sector_turnover_{sector_col}{suffix}.parquet"

    prev_panel = None
    since = None
    if append and out_path.exists():
        prev_panel = pd.read_parquet(out_path)
        prev_panel.index = pd.to_datetime(prev_panel.index)
        if len(prev_panel):
            since = prev_panel.index.max()
            print(f"  既存パネルの最終日: {since.date()}。これより後だけ足します。")

    if years is None:
        years = sorted(int(p.name.split("=")[1])
                       for p in paths["raw_quotes"].glob("year=*"))
        if not years:
            raise FileNotFoundError("株価データがありません。先に bulk を回してください。")
    # 差分のときは、その年以降のファイルだけ読めばよい
    if since is not None:
        years = [y for y in years if y >= since.year]
        if not years:
            print("  足す年がありません。")
            return prev_panel

    frames = []
    for y in years:
        for p in year_parts(paths["raw_quotes"], y):
            frames.append(pd.read_parquet(p, columns=[date_col, code_col, tv_col]))
    if not frames:
        raise FileNotFoundError(f"{years} に読めるファイルがありません。")

    q = pd.concat(frames, ignore_index=True)
    q["_d"] = pd.to_datetime(q[date_col])
    q = q.dropna(subset=["_d", tv_col])

    if since is not None:
        q = q[q["_d"] > since]
        if q.empty:
            print("  新しい日はありませんでした。")
            return prev_panel

    if as_of:
        # 各時点の業種コードを引き当てる。merge_asof は両側とも
        # キーで整列していないと黙って間違うので、必ず並べ替える。
        m = master[[code_col, sec_col, "_asof"]].copy()
        m["_d"] = pd.to_datetime(m["_asof"])
        m = m.dropna(subset=["_d"]).sort_values("_d")
        q = q.sort_values("_d")
        merged = pd.merge_asof(
            q, m[[code_col, sec_col, "_d"]],
            on="_d", by=code_col, direction="backward",
        )
        merged = merged.rename(columns={sec_col: "_sector"})
        n_lost = merged["_sector"].isna().sum()
        if n_lost:
            print(f"  ⚠ {n_lost} 行は、その日より前のマスタが無く業種を当てられません"
                  f"（全体の {n_lost / len(merged) * 100:.2f}%）。"
                  "マスタの遡り開始を早めると減ります。")
        q = merged
    else:
        latest = master.sort_values("_asof").drop_duplicates(code_col, keep="last")
        q["_sector"] = q[code_col].map(latest.set_index(code_col)[sec_col])

    q = q.dropna(subset=["_sector", tv_col])

    if not keep_other:
        drop = q["_sector"].astype(str).str.strip().isin(NON_SECTOR_CODES)
        if drop.any():
            share = q.loc[drop, tv_col].sum() / q[tv_col].sum() * 100
            print(f"  「その他」({', '.join(NON_SECTOR_CODES[:1])}) を落とします: "
                  f"{drop.sum()} 行、売買代金の {share:.1f}%")
            q = q[~drop]

    panel = (
        q.groupby(["_d", "_sector"])[tv_col].sum()
        .unstack("_sector")
        .sort_index()
    )
    panel.index.name = "date"

    n_new = len(panel)
    if prev_panel is not None:
        # 新しい業種が現れたら列が増える。concat が NaN で埋める。
        panel = pd.concat([prev_panel, panel])
        panel = panel[~panel.index.duplicated(keep="last")].sort_index()
        panel.index.name = "date"

    out = out_path
    panel.to_parquet(out, compression="zstd")
    log_fetch(paths["meta"], {"dataset": "sector_turnover", "as_of": as_of,
                              "append": append, "new_days": n_new,
                              "shape": list(panel.shape), "path": str(out)})
    print(f"  -> {out}  {panel.shape[0]}日 × {panel.shape[1]}業種"
          + (f"（うち今回 {n_new} 日）" if prev_panel is not None else ""))
    return panel


def s33_to_s17(master: pd.DataFrame) -> dict[str, str]:
    """S33 → S17 の対応表をマスタから作る。

    表を手で書き写さない。マスタは銘柄ごとに S17 と S33 の両方を持って
    いるので、そこから引けば実データと必ず一致する。実測では 34 の S33 が
    18 の S17 に落ち、1つの S33 が複数の S17 にまたがることは無かった。
    またがるものが出たら、その時点で対応表の前提が崩れているので落とす。
    """
    s17c, s33c = COLUMNS["sector17"], COLUMNS["sector33"]
    sub = master[[s17c, s33c]].dropna()
    # 落とすのは S17 の側で判定する。NON_SECTOR_CODES は S17 の語彙
    # （99 = その他）で書かれていて、S33 の番号体系とは別物だから。
    # 実データでは S17=99 に対応する S33 は 9999 で、これを S33 側の
    # 判定に掛けても引っかからない。
    sub = sub[~sub[s17c].astype(str).str.strip().isin(NON_SECTOR_CODES)]
    multi = sub.groupby(s33c)[s17c].nunique()
    bad = multi[multi > 1]
    if len(bad):
        raise ValueError(
            f"S33 {list(bad.index)} が複数の S17 に対応しています。"
            "1対1を前提にした集計はできません。")
    return (sub.drop_duplicates(s33c)
            .set_index(s33c)[s17c].astype(str).to_dict())


def build_short_ratio_panel(root: str | Path, keep_other: bool = False) -> pd.DataFrame:
    """業種別空売り比率を S17 に畳んだパネル（interim/ に保存）。

    このデータは最初から金額（列名の末尾が Va）なので、換算は要らない。
    ただし単位が S33 なので、S17 に落としてから足す。

    返すのは「金額」3種を業種ごとに合計した long 形式ではなく、
    列を (業種, 指標) の MultiIndex にした wide 形式。
    """
    paths = storage_paths(root)
    src = paths["raw_short"]
    if not src.exists():
        raise FileNotFoundError("short_ratio がありません。先に extras を回してください。")

    master = pd.read_parquet(paths["raw_master"] / "master_changelog.parquet")
    mapping = s33_to_s17(master)

    frames = [pd.read_parquet(f)
              for y in sorted(int(d.name.split("=")[1]) for d in src.glob("year=*"))
              for f in year_parts(src, y)]
    df = pd.concat(frames, ignore_index=True)
    df["_d"] = pd.to_datetime(df[COLUMNS["date"]].astype(str))

    s33c = COLUMNS["sector33"]
    df["_sector"] = df[s33c].astype(str).str.strip().map(mapping)
    n_lost = df["_sector"].isna().sum()
    if n_lost:
        print(f"  ⚠ {n_lost} 行は S33 を S17 に落とせません"
              f"（{sorted(df.loc[df['_sector'].isna(), s33c].unique())[:5]}）。")
    df = df.dropna(subset=["_sector"])

    if not keep_other:
        drop = df["_sector"].astype(str).str.strip().isin(NON_SECTOR_CODES)
        if drop.any():
            print(f"  「その他」を落とします: {drop.sum()} 行")
            df = df[~drop]

    value_cols = [c for c in SHORT_RATIO_VALUE_COLS if c in df.columns]
    if not value_cols:
        raise KeyError(
            f"金額の列が見つかりません。あるのは {list(df.columns)}。"
            "SHORT_RATIO_VALUE_COLS を実レスポンスに合わせてください。")

    panel = (df.groupby(["_d", "_sector"])[value_cols].sum()
             .unstack("_sector").sort_index())
    panel.index.name = "date"

    out = paths["interim"] / "sector_short_ratio_sector17.parquet"
    panel.to_parquet(out, compression="zstd")
    log_fetch(paths["meta"], {"dataset": "sector_short_ratio",
                              "shape": list(panel.shape), "path": str(out)})
    print(f"  -> {out}  {panel.shape[0]}日 × {len(value_cols)}指標 × "
          f"{panel.shape[1] // len(value_cols)}業種")
    return panel


def build_margin_value_panel(root: str | Path, keep_other: bool = False) -> pd.DataFrame:
    """業種別信用取引残高を「金額」に直したパネル（interim/ に保存）。

    信用残高が持っているのは **株数** で、売買代金パネルは金額なので
    そのままでは並べられない。各時点の終値を掛けて金額に直す。

    掛けるのは生の終値 C であって調整後終値 AdjC ではない。信用残高の
    株数は未調整（分割の前後で実測 2倍・4倍に飛ぶことを確認した）で、
    生の終値も未調整なので、この2つを掛けるとその時点の実際の円になる。
    片方だけ調整済みのものを掛けると、分割のたびに残高が跳ねる。

    残高の日付は金曜が基本だが、金曜が休みの週は木曜・水曜にずれる
    （実測で木曜 57,166 行・水曜 12,128 行）。終値は日付をそのまま
    突き合わせる。
    """
    paths = storage_paths(root)
    src = paths["raw_margin"]
    if not src.exists():
        raise FileNotFoundError("margin_weekly がありません。先に extras を回してください。")

    date_col, code_col = COLUMNS["date"], COLUMNS["code"]
    close_col, sec_col = COLUMNS["close"], COLUMNS["sector17"]

    years = sorted(int(d.name.split("=")[1]) for d in src.glob("year=*"))
    mg = pd.concat([pd.read_parquet(f) for y in years for f in year_parts(src, y)],
                   ignore_index=True)
    mg["_d"] = pd.to_datetime(mg[date_col].astype(str))
    mg[code_col] = mg[code_col].astype(str)

    # 終値。残高のある年だけ読めばよい
    qframes = []
    for y in years:
        for f in year_parts(paths["raw_quotes"], y):
            qframes.append(pd.read_parquet(f, columns=[date_col, code_col, close_col]))
    if not qframes:
        raise FileNotFoundError("株価データがありません。先に bulk を回してください。")
    q = pd.concat(qframes, ignore_index=True)
    q["_d"] = pd.to_datetime(q[date_col].astype(str))
    q[code_col] = q[code_col].astype(str)
    q = q.dropna(subset=["_d", close_col]).drop_duplicates(["_d", code_col])

    n_before = len(mg)
    mg = mg.merge(q[["_d", code_col, close_col]], on=["_d", code_col], how="left")
    n_noprice = mg[close_col].isna().sum()
    if n_noprice:
        print(f"  ⚠ {n_noprice} 行（{n_noprice / n_before * 100:.2f}%）は"
              "その日の終値が無く、金額に直せません。落とします。")
        print("    残高だけあって株価が無い銘柄は、上場廃止・売買停止などが典型。")
    mg = mg.dropna(subset=[close_col])

    vol_cols = [c for c in MARGIN_VOLUME_COLS if c in mg.columns]
    if not vol_cols:
        raise KeyError(
            f"株数の列が見つかりません。あるのは {list(mg.columns)}。"
            "MARGIN_VOLUME_COLS を実レスポンスに合わせてください。")
    for c in vol_cols:
        mg[c + "Val"] = mg[c] * mg[close_col]
    val_cols = [c + "Val" for c in vol_cols]

    # 業種は as-of で当てる（売買代金パネルと同じ扱い。仕様書 §4-2）
    master = pd.read_parquet(paths["raw_master"] / "master_changelog.parquet")
    m = master[[code_col, sec_col, "_asof"]].copy()
    m["_d"] = pd.to_datetime(m["_asof"])
    m = m.dropna(subset=["_d"]).sort_values("_d")
    m[code_col] = m[code_col].astype(str)
    mg = mg.sort_values("_d")
    mg = pd.merge_asof(mg, m[[code_col, sec_col, "_d"]],
                       on="_d", by=code_col, direction="backward")
    mg = mg.rename(columns={sec_col: "_sector"})
    n_lost = mg["_sector"].isna().sum()
    if n_lost:
        print(f"  ⚠ {n_lost} 行は、その日より前のマスタが無く業種を当てられません"
              f"（全体の {n_lost / len(mg) * 100:.2f}%）。")
    mg = mg.dropna(subset=["_sector"])

    if not keep_other:
        drop = mg["_sector"].astype(str).str.strip().isin(NON_SECTOR_CODES)
        if drop.any():
            share = mg.loc[drop, val_cols[0]].sum() / mg[val_cols[0]].sum() * 100
            print(f"  「その他」を落とします: {drop.sum()} 行、"
                  f"{val_cols[0]} の {share:.1f}%")
            mg = mg[~drop]

    panel = (mg.groupby(["_d", "_sector"])[val_cols].sum()
             .unstack("_sector").sort_index())
    panel.index.name = "date"

    out = paths["interim"] / "sector_margin_value_sector17.parquet"
    panel.to_parquet(out, compression="zstd")
    log_fetch(paths["meta"], {"dataset": "sector_margin_value",
                              "shape": list(panel.shape), "path": str(out)})
    print(f"  -> {out}  {panel.shape[0]}週 × {len(val_cols)}指標 × "
          f"{panel.shape[1] // len(val_cols)}業種（単位: 円）")
    return panel


def export_flow_csv(root: str | Path, out: str | Path,
                    sector_col: str = "sector17") -> Path:
    """ブラウザ側（web/index.html）が読む形の CSV を書き出す。

    1列目に日付、2列目以降に業種、値は日次の売買代金（円）。
    これがデータ取得層と可視化のつなぎ目になる。
    """
    paths = storage_paths(root)
    src = paths["interim"] / f"sector_turnover_{sector_col}.parquet"
    if not src.exists():
        raise FileNotFoundError(f"{src} がありません。先に panel を作ってください。")

    panel = pd.read_parquet(src)
    panel.index = pd.to_datetime(panel.index).strftime("%Y-%m-%d")
    panel.index.name = "date"

    out = Path(out).expanduser()
    panel.to_csv(out, encoding="utf-8")
    size = out.stat().st_size / 1024
    print(f"  -> {out}  ({size:.0f} KB, {panel.shape[0]}日 × {panel.shape[1]}業種)")
    print("     ブラウザ側の「CSV を選ぶ」に、このファイルを渡してください。")
    return out


def export_extras_csv(root: str | Path, out: str | Path, kind: str) -> Path:
    """フェーズ6の突合用に、金額パネルを CSV で書き出す。

    kind="margin_long"  信用買残（円）。sector_margin_value の LongVolVal
    kind="margin_short" 信用売残（円）。同 ShrtVolVal
    kind="short_ratio"  空売り比率（0〜1）。金額ベースで
                        (規制あり + 規制なし) / 総売り金額
    kind="short_market" 市場全体の 空売り金額 / 総売り金額（2列・円）。
                        6-1c で空売り比率を残差化する市場因子に使う。
                        比率ではなく分子と分母を別々に出す ── 市場の比率は
                        業種比率の単純平均ではなく Σ空売り ÷ Σ売り である。
                        単純平均を市場因子にすると、同じ窓の OLS β の合計が
                        ちょうど業種数になり、残差の業種合計が毎日 0 になって
                        VAR が特異になる（実際になった）

    どれも売買代金パネルと同じ形（1列目が日付、2列目以降が業種）にして
    返すので、そのまま web/flow-engine.js の parseCsv に渡せる。
    """
    paths = storage_paths(root)

    if kind in ("margin_long", "margin_short"):
        src = paths["interim"] / "sector_margin_value_sector17.parquet"
        if not src.exists():
            raise FileNotFoundError(f"{src} がありません。先に extras-panel を回してください。")
        mv = pd.read_parquet(src)
        col = "LongVolVal" if kind == "margin_long" else "ShrtVolVal"
        if col not in set(c[0] for c in mv.columns):
            raise KeyError(f"{col} がありません。あるのは {sorted(set(c[0] for c in mv.columns))}")
        panel = mv[col].copy()
    elif kind == "short_ratio":
        src = paths["interim"] / "sector_short_ratio_sector17.parquet"
        if not src.exists():
            raise FileNotFoundError(f"{src} がありません。先に extras-panel を回してください。")
        sr = pd.read_parquet(src)
        num = sr["ShrtWithResVa"] + sr["ShrtNoResVa"]
        den = sr["SellExShortVa"] + num
        panel = (num / den)
    elif kind == "short_market":
        src = paths["interim"] / "sector_short_ratio_sector17.parquet"
        if not src.exists():
            raise FileNotFoundError(f"{src} がありません。先に extras-panel を回してください。")
        sr = pd.read_parquet(src)
        num = (sr["ShrtWithResVa"] + sr["ShrtNoResVa"]).sum(axis=1)
        den = (sr["SellExShortVa"] + sr["ShrtWithResVa"] + sr["ShrtNoResVa"]).sum(axis=1)
        panel = pd.DataFrame({"short": num, "total": den})
    else:
        raise ValueError("kind は margin_long / margin_short / short_ratio / short_market。"
                         f"渡されたのは {kind}")

    # 業種コードを数値順に並べる。文字列順だと 1, 10, 11, ... になる
    # short_market は業種ではないので並べ替えない（short, total の順で出す）
    if kind != "short_market":
        try:
            panel = panel[sorted(panel.columns, key=lambda c: int(str(c)))]
        except ValueError:
            panel = panel[sorted(panel.columns, key=str)]

    panel.index = pd.to_datetime(panel.index).strftime("%Y-%m-%d")
    panel.index.name = "date"
    out = Path(out).expanduser()
    panel.to_csv(out, encoding="utf-8")
    unit = "列" if kind == "short_market" else "業種"
    print(f"  -> {out}  ({panel.shape[0]}行 × {panel.shape[1]}{unit}, kind={kind})")
    return out



# ---------------------------------------------------------------------------
# 業種別 売買シェアの遷移（記述のみ。推定も検定もしない）
# ---------------------------------------------------------------------------

# 銘柄ごとの「平常時」を測る窓。**暦日**で数える（営業日 250 におおよそ対応）。
#
# 行数（250本）で数えてはいけない。行数だと、毎日商いのある銘柄と薄商いの
# 銘柄とで遡る暦の長さが変わり、**どこからデータを読み込んだかで結果が変わる**。
# 実測でも、助走を 1.6倍から 2.5倍に伸ばしても差が縮まらなかった
# （最大 0.065 → 0.069）。暦で数えれば、助走さえ足りていれば同じ答えになる。
BREADTH_BASE_WIN = "365D"
BREADTH_BASE_DAYS = 365          # 助走の計算に使う暦日数
BREADTH_BASE_MIN = 60            # この本数に満たない銘柄は平常時を出さない
# 業種内の銘柄がこれ未満の日は、中央値が当てにならないので落とす
BREADTH_MIN_STOCKS = 10


def _stock_daily_with_sector(root: str | Path, since: pd.Timestamp) -> pd.DataFrame:
    """銘柄×日の売買代金に、その時点の業種を当てて返す。

    since より前も読む。銘柄ごとの平常時を測るのに BREADTH_BASE_WIN 本
    ぶんの助走が要るため、呼ぶ側が余裕を持った since を渡すこと。
    """
    paths = storage_paths(root)
    date_col, code_col = COLUMNS["date"], COLUMNS["code"]
    tv_col, sec_col = COLUMNS["turnover"], COLUMNS["sector17"]

    years = sorted(int(d.name.split("=")[1]) for d in paths["raw_quotes"].glob("year=*"))
    years = [y for y in years if y >= since.year]
    if not years:
        raise FileNotFoundError("株価データがありません。先に bulk を回してください。")

    frames = []
    for y in years:
        for f in year_parts(paths["raw_quotes"], y):
            d = pd.read_parquet(f, columns=[date_col, code_col, tv_col])
            d = d[d[tv_col] > 0]
            d[date_col] = pd.to_datetime(d[date_col].astype(str)).astype("datetime64[ns]")
            d = d[d[date_col] >= since]
            if len(d):
                d[code_col] = d[code_col].astype(str)
                frames.append(d)
    if not frames:
        raise FileNotFoundError(f"{since:%Y-%m-%d} 以降のデータがありません。")
    q = pd.concat(frames, ignore_index=True).drop_duplicates([date_col, code_col])

    master = pd.read_parquet(paths["raw_master"] / "master_changelog.parquet")
    m = master[[code_col, sec_col, "_asof"]].copy()
    # merge_asof は両側の時刻の刻みが揃っていないと落ちる。ns に寄せる。
    m[date_col] = pd.to_datetime(m["_asof"]).astype("datetime64[ns]")
    m[code_col] = m[code_col].astype(str)
    m = m.dropna(subset=[date_col]).sort_values(date_col)

    q = q.sort_values(date_col)
    q = pd.merge_asof(q, m[[code_col, sec_col, date_col]],
                      on=date_col, by=code_col, direction="backward")
    q = q.dropna(subset=[sec_col])
    q[sec_col] = q[sec_col].astype(str)
    q = q[~q[sec_col].isin(NON_SECTOR_CODES)]
    return q


def build_breadth_panel(root: str | Path, since: pd.Timestamp) -> dict[str, pd.DataFrame]:
    """業種ごとの「広がり」と集中度を日次で作る。

    シェア（売買代金の構成比）は、その業種にいくら集まったかを測る。
    ただし1銘柄が業種の半分を占めることがあるので、それだけでは
    「業種のローテーション」なのか「特定銘柄の話」なのか区別できない。
    実測では 2026-07 の電機・精密で、キオクシア1社が業種の 52.6%、
    市場全体の 26.4% を占めていた。

    そこで、値ウェイトでない指標を並べて置く。

      広がり  銘柄ごとに「自分の平常時の何倍か」を出し、その業種内の
              中央値を市場全体の中央値で割る。1.00 なら市場の典型銘柄と
              同じ活発さ。中央値なので、1銘柄がいくら大きくても動かない。
      実効銘柄数  HHI の逆数。その業種の売買代金が実質何社ぶんか。
      上位1社     いちばん大きい銘柄の業種内シェア。

    平常時は直近 BREADTH_BASE_WIN 営業日の対数平均（＝幾何平均）で取る。
    中央値のほうが頑健だが、rolling median は銘柄数×日数だと重い。
    対数を取ってしまえば裾は十分に抑えられる。
    """
    date_col, code_col = COLUMNS["date"], COLUMNS["code"]
    tv_col, sec_col = COLUMNS["turnover"], COLUMNS["sector17"]

    q = _stock_daily_with_sector(root, since)
    q["_lv"] = np.log(q[tv_col])
    # 暦の窓で平常時を取る。日付を index に置かないと時間窓が使えない。
    q = q.sort_values([code_col, date_col]).set_index(date_col)
    q["_base"] = q.groupby(code_col)["_lv"].transform(
        lambda s: s.rolling(BREADTH_BASE_WIN, min_periods=BREADTH_BASE_MIN).mean())
    q = q.reset_index()
    q = q.dropna(subset=["_base"])
    q["_ratio"] = np.exp(q["_lv"] - q["_base"])

    sec = q.groupby([date_col, sec_col])["_ratio"].median().unstack(sec_col)
    cnt = q.groupby([date_col, sec_col])[code_col].nunique().unstack(sec_col)
    mkt = q.groupby(date_col)["_ratio"].median()
    breadth = sec.div(mkt, axis=0).where(cnt >= BREADTH_MIN_STOCKS)

    g = q.groupby([date_col, sec_col])[tv_col]
    effn = g.apply(lambda v: 1.0 / ((v / v.sum()) ** 2).sum()).unstack(sec_col)
    top1 = g.apply(lambda v: v.max() / v.sum()).unstack(sec_col)

    for df in (breadth, effn, top1, cnt):
        df.index.name = "date"
    return {"breadth": breadth, "effn": effn, "top1": top1, "stocks": cnt}


def export_share_json(root: str | Path, out: str | Path, months: int = 4,
                      ref_years: int = 3) -> Path:
    """画面（web/share.html）が読む JSON を書き出す。

    months  表示する期間。画面側はこの中から4か月〜2週間を切り出す。
    ref_years  色の基準に使う期間。表示期間ではなくこちらで固定するので、
               画面で期間を切り替えても色の意味が変わらない。

    ここで書き出したファイルは J-Quants のデータから作ったものなので、
    公開リポジトリには置かない。画面側もこのファイルを同梱せず、
    閲覧者が手元のものを読み込む作り にしてある（web/share.html）。
    """
    paths = storage_paths(root)
    src = paths["interim"] / "sector_turnover_sector17.parquet"
    if not src.exists():
        raise FileNotFoundError(f"{src} がありません。先に panel を作ってください。")

    share = pd.read_parquet(src)
    share.index = pd.to_datetime(share.index)
    share = share.div(share.sum(axis=1), axis=0) * 100
    last = share.index.max()

    # 表示ぶん＋平常時の助走。DateOffset どうしは足せないので順に引く。
    # 平常時は暦の窓なので、その日数＋余裕だけあれば足りる。これ以上
    # 読み込んでも答えは変わらない（test/fetch-check.py で固定してある）。
    since = (last - pd.DateOffset(months=months)
             - pd.Timedelta(days=BREADTH_BASE_DAYS + 30))
    b = build_breadth_panel(root, since)

    idx = share.index.intersection(b["breadth"].index)
    idx = idx[idx >= last - pd.DateOffset(months=months)]
    if not len(idx):
        raise ValueError("表示できる日がありません。months を減らすか、データを増やしてください。")

    cols = [c for c in share.columns if c in b["breadth"].columns]
    ref_from = last - pd.DateOffset(years=ref_years)
    ref_src = share.loc[share.index >= ref_from]

    def col(df, c, scale=1.0, nd=3):
        out = []
        for d in idx:
            v = df.loc[d, c] if (d in df.index and c in df.columns) else float("nan")
            out.append(None if pd.isna(v) else round(float(v) * scale, nd))
        return out

    payload = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "sectors": [str(c) for c in cols],
        "labels": {str(c): SECTOR17_JA.get(str(c), str(c)) for c in cols},
        "dates": [d.strftime("%Y-%m-%d") for d in idx],
        # 色の下限・上限。桁を残しても色は変わらないので丸める
        "ref": {str(c): [round(float(np.nanpercentile(ref_src[c], 5)), 3),
                         round(float(np.nanpercentile(ref_src[c], 95)), 3)] for c in cols},
        "share": {str(c): col(share, c) for c in cols},
        "breadth": {str(c): col(b["breadth"], c) for c in cols},
        "effn": {str(c): col(b["effn"], c, 1.0, 1) for c in cols},
        "top1": {str(c): col(b["top1"], c, 100.0, 1) for c in cols},
    }

    out = Path(out).expanduser()
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    size = out.stat().st_size / 1024
    print(f"  -> {out}  ({size:.0f} KB, {len(idx)}営業日 × {len(cols)}業種)")
    print(f"     {payload['dates'][0]} 〜 {payload['dates'][-1]}")
    print("     画面側の「データを選ぶ」に、このファイルを渡してください。")
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="J-Quants V2 データ取得層（仕様書 §9 のフェーズに対応）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p0 = sub.add_parser("probe", help="フェーズ1: スキーマ突合")
    p0.add_argument("--date", default=None)
    p0.add_argument("--write-config", action="store_true",
                    help="通った組み合わせを jquants_schema.json に保存する")
    p0.add_argument("--show-samples", action="store_true",
                    help="カラムの中身を1件だけ表示する。実データなので CI では使わない")
    p0.add_argument("--dataset", nargs="*", default=None,
                    choices=list(ENDPOINT_CANDIDATES),
                    help="これだけを試す。1つの綴りを詰めるとき用。"
                         "省略すると全部（ゲート1の判定は全部でないとできない）")

    p1 = sub.add_parser("month", help="フェーズ2: 1か月だけ試走")
    p1.add_argument("--root", required=True)
    p1.add_argument("--year", type=int, required=True)
    p1.add_argument("--month", type=int, required=True)

    p2 = sub.add_parser("master", help="フェーズ3-1: 上場銘柄一覧（株価より先）")
    p2.add_argument("--root", required=True)
    p2.add_argument("--from", dest="start", required=True)
    p2.add_argument("--to", dest="end", default=None)

    p3 = sub.add_parser("bulk", help="フェーズ3-2: 株価を年ごとに")
    p3.add_argument("--root", required=True)
    p3.add_argument("--from", dest="y0", type=int, required=True)
    p3.add_argument("--to", dest="y1", type=int, required=True)

    p4b = sub.add_parser("flow", help="Layer 2: 投資部門別情報（週次・市場区分別）")
    p4b.add_argument("--root", required=True)
    p4b.add_argument("--from", dest="start", required=True,
                     help="公表日の範囲の始まり")
    p4b.add_argument("--to", dest="end", default=None)

    p4 = sub.add_parser("extras", help="フェーズ3-3: 空売り比率と信用残高")
    p4.add_argument("--root", required=True)
    p4.add_argument("--from", dest="start", required=True)
    p4.add_argument("--to", dest="end", default=None)

    p5 = sub.add_parser("panel", help="フェーズ4: 業種別パネル")
    p5.add_argument("--root", required=True)
    p5.add_argument("--sector", default="sector17")
    p5.add_argument("--latest-code", action="store_true",
                    help="as-of 結合せず最新の業種コードで集計する（暫定版）")
    p5.add_argument("--append", action="store_true",
                    help="既存パネルの最終日より後だけ足す（日次運用用）")
    p5.add_argument("--keep-other", action="store_true",
                    help="業種 99「その他」も1業種として残す（既定は落とす）")

    p5b = sub.add_parser("extras-panel",
                         help="フェーズ6: 空売り比率と信用残高を業種別・金額に直す")
    p5b.add_argument("--root", required=True)
    p5b.add_argument("--keep-other", action="store_true",
                     help="業種 99「その他」も1業種として残す（既定は落とす）")

    p5c = sub.add_parser("share-json",
                         help="業種別 売買シェアの遷移（web/share.html が読む JSON）")
    p5c.add_argument("--root", required=True)
    p5c.add_argument("--out", required=True)
    p5c.add_argument("--months", type=int, default=4,
                     help="書き出す期間。画面はこの中から切り出す（既定 4）")
    p5c.add_argument("--ref-years", type=int, default=3,
                     help="色の基準に使う期間（既定 3年）")

    p6 = sub.add_parser("csv", help="ブラウザに渡す CSV を書き出す")
    p6.add_argument("--root", required=True)
    p6.add_argument("--out", required=True)
    p6.add_argument("--kind", default="turnover",
                    choices=["turnover", "margin_long", "margin_short", "short_ratio",
                             "short_market"],
                    help="turnover は売買代金パネル。ほかはフェーズ6の突合用")
    p6.add_argument("--sector", default="sector17")

    a = ap.parse_args(argv)
    load_config()

    if a.cmd == "probe":
        probe_schema(a.date, write_config=a.write_config,
                     show_samples=a.show_samples, datasets=a.dataset)
        return 0

    if a.cmd == "month":
        last = (date(a.year + (a.month == 12), (a.month % 12) + 1, 1)
                - timedelta(days=1))
        fetch_daily_quotes_range(
            a.root, f"{a.year}-{a.month:02d}-01", last.isoformat())
        return 0

    if a.cmd == "master":
        end = a.end or date.today().isoformat()
        dates = month_starts(a.start, end)
        print(f"マスタを {len(dates)} 時点で取ります（{a.start} 〜 {end}）")
        fetch_master_snapshots(a.root, dates)
        return 0

    if a.cmd == "bulk":
        for y in range(a.y0, a.y1 + 1):
            print(f"=== {y} ===")
            fetch_daily_quotes_range(a.root, f"{y}-01-01", f"{y}-12-31")
            if y < date.today().year:
                try:
                    # 月次は消す。年次1本に同じ行が入っているので、
                    # 残しても容量が倍になるだけ（2017年で 54MB → 27MB）。
                    compact_year(storage_paths(a.root)["raw_quotes"], y,
                                 delete_months=True)
                except FileNotFoundError:
                    pass
        return 0

    if a.cmd == "flow":
        # extras に相乗りさせない。未検証のエンドポイントが落ちたときに
        # short_ratio と margin_weekly の取得まで巻き添えで止まるのを避ける。
        end = a.end or date.today().isoformat()
        fetch_simple_range("investor_type", a.root, a.start, end)
        return 0

    if a.cmd == "extras":
        end = a.end or date.today().isoformat()
        for ds in ("short_ratio", "margin_weekly"):
            print(f"=== {ds} ===")
            fetch_simple_range(ds, a.root, a.start, end)
        return 0

    if a.cmd == "panel":
        build_sector_turnover(a.root, None, a.sector,
                              as_of=not a.latest_code, append=a.append,
                              keep_other=a.keep_other)
        return 0

    if a.cmd == "extras-panel":
        print("=== 空売り比率（もともと金額）===")
        build_short_ratio_panel(a.root, keep_other=a.keep_other)
        print("=== 信用残高（株数 × 終値 → 金額）===")
        build_margin_value_panel(a.root, keep_other=a.keep_other)
        return 0

    if a.cmd == "share-json":
        export_share_json(a.root, a.out, months=a.months, ref_years=a.ref_years)
        return 0

    if a.cmd == "csv":
        if a.kind == "turnover":
            export_flow_csv(a.root, a.out, a.sector)
        else:
            export_extras_csv(a.root, a.out, a.kind)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
