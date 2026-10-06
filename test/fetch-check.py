"""
jquants_fetch.py のうち、ネットワークを使わない部分の検査

    python test/fetch-check.py

引き継ぎ仕様は「jquants_fetch.py は実 API に対して一度も実行されていない」と
書いている（§6.3）。HTTP 層はここでは触れないが、その手前と後ろ
── 日付の並べ方、月次ファイルの冪等性、業種コードの as-of 結合、
CSV の書き出し ── は API 無しで確かめられる。

なかでも as-of 結合（§4-2、§11-5 の宿題）は、間違っていても例外を出さず、
黙って別の業種に売買代金を積む。だから最優先で押さえる。

── 入力について ──
ここで作る parquet は手で書いた数行の表で、乱数を引いていないし、
市場データを模したものでもない。確かめているのは「2020-06-01 に業種が
変わった銘柄の、5月の売買代金は旧業種に入るか」という、答えが一意に
決まる結合の正しさである。仕様書 §0 が禁じている「架空データの合成に
よる手法の検証」ではない。
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
import jquants_fetch as J   # noqa: E402

BAD = 0


def ok(label, cond, detail=""):
    global BAD
    print(("  ✅ " if cond else "  ❌ ") + label + ("   " + str(detail) if detail else ""))
    if not cond:
        BAD += 1


def head(s):
    print("\n" + s + "\n" + "─" * len(s))


# ═══════════════════════════════════════════════════════════════════════
head("1. 日付の並べ方")

days = J.business_days("2026-01-01", "2026-01-12")
ok("土日を外す", all(pd.Timestamp(d).weekday() < 5 for d in days))
ok("両端を含む", days[0] == "2026-01-01" and days[-1] == "2026-01-12", f"{len(days)} 日")
ok("2026-01-03（土）が入っていない", "2026-01-03" not in days)

ms = J.month_starts("2026-01-01", "2026-04-30")
ok("月に1つ", len(ms) == 4, ms)
ok("月初が土日なら翌営業日へ送る",
   all(pd.Timestamp(d).weekday() < 5 for d in ms), ms)
ok("2026-02 は 02-02（月）", ms[1] == "2026-02-02", ms[1])

# ═══════════════════════════════════════════════════════════════════════
head("2. 月次ファイルの冪等性（ゲート2）")

root = Path(tempfile.mkdtemp(prefix="jq-check-"))
try:
    paths = J.storage_paths(root)
    ok("ディレクトリ構成ができる",
       all(paths[k].is_dir() for k in
           ("raw_quotes", "raw_master", "raw_short", "raw_margin",
            "interim", "processed", "meta")))

    df = pd.DataFrame({
        J.COLUMNS["date"]: ["2026-07-01", "2026-07-02", "2026-07-03"],
        J.COLUMNS["code"]: ["1000", "1000", "1000"],
        J.COLUMNS["turnover"]: [100.0, 200.0, 300.0],
    })
    p = J.write_month(df, paths["raw_quotes"], 2026, 7)
    ok("月次ファイルが指定の場所にできる",
       p.as_posix().endswith("year=2026/2026-07.parquet"), p.name)
    ok("3行", len(pd.read_parquet(p)) == 3)

    # 同じものをもう一度。増えてはいけない
    J.write_month(df, paths["raw_quotes"], 2026, 7)
    ok("同じ内容を書き直しても増えない", len(pd.read_parquet(p)) == 3,
       f"{len(pd.read_parquet(p))} 行")

    # 同じ日付・同じ銘柄で値だけ違う → 後勝ちで上書き、行数は増えない
    df2 = df.copy()
    df2[J.COLUMNS["turnover"]] = [111.0, 222.0, 333.0]
    J.write_month(df2, paths["raw_quotes"], 2026, 7)
    got = pd.read_parquet(p).sort_values(J.COLUMNS["date"])
    ok("重複は後勝ちで潰れる", len(got) == 3, f"{len(got)} 行")
    ok("値が更新されている", got[J.COLUMNS["turnover"]].tolist() == [111.0, 222.0, 333.0])

    # 年次1本と月次が両方あるとき、読むのは年次だけ。
    # 両方読むと同じ行を二度数え、売買代金がちょうど2倍になる。
    # しかも当年は圧縮しないので1倍のままで、年の境目に段差が立つ。
    parts = J.year_parts(paths["raw_quotes"], 2026)
    ok("年次がまだ無ければ月次を読む",
       len(parts) == 1 and parts[0].name == "2026-07.parquet",
       [q.name for q in parts])

    # 8月ぶんを足して年次コンパクション
    df3 = pd.DataFrame({
        J.COLUMNS["date"]: ["2026-08-03"],
        J.COLUMNS["code"]: ["1000"],
        J.COLUMNS["turnover"]: [400.0],
    })
    J.write_month(df3, paths["raw_quotes"], 2026, 8)
    y = J.compact_year(paths["raw_quotes"], 2026)
    ok("年次1ファイルにまとまる", len(pd.read_parquet(y)) == 4, f"{len(pd.read_parquet(y))} 行")

    parts = J.year_parts(paths["raw_quotes"], 2026)
    ok("年次があればそれだけを読む",
       len(parts) == 1 and parts[0].name == "2026.parquet",
       [q.name for q in parts])
    # 月次を残したまま全部読むと2倍になることを、実際に示しておく
    naive = sorted((paths["raw_quotes"] / "year=2026").glob("*.parquet"))
    dbl = pd.concat([pd.read_parquet(q) for q in naive], ignore_index=True)
    one = pd.concat([pd.read_parquet(q) for q in parts], ignore_index=True)
    ok("素朴に *.parquet を読むと2倍になる", len(dbl) == 2 * len(one),
       f"{len(dbl)} 行 vs {len(one)} 行")

    # delete_months=True なら月次が消えて、曖昧さが元から無くなる
    J.write_month(df3, paths["raw_quotes"], 2026, 9)
    J.compact_year(paths["raw_quotes"], 2026, delete_months=True)
    left = sorted((paths["raw_quotes"] / "year=2026").glob("*.parquet"))
    ok("delete_months=True なら年次1本だけ残る",
       len(left) == 1 and left[0].name == "2026.parquet", [q.name for q in left])

    # 取得ログ
    J.log_fetch(paths["meta"], {"dataset": "test", "rows": 4})
    ok("取得ログが追記される", (paths["meta"] / "fetch_log.jsonl").exists())
finally:
    shutil.rmtree(root, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════
head("3. 業種コードの as-of 結合（§4-2 / §11-5 の宿題）")

root = Path(tempfile.mkdtemp(prefix="jq-asof-"))
try:
    paths = J.storage_paths(root)
    D, C, V = J.COLUMNS["date"], J.COLUMNS["code"], J.COLUMNS["turnover"]
    S17 = J.COLUMNS["sector17"]

    # 銘柄 1000 は 2020-06-01 に業種 1 → 業種 2 へ移った。
    # 銘柄 2000 はずっと業種 2。
    # 3000 は業種 99「その他」。ETF などが入るところで、業種ではない。
    master = pd.DataFrame({
        C:     ["1000", "2000", "1000", "3000"],
        S17:   ["1",    "2",    "2",    "99"],
        "_asof": ["2020-01-01", "2020-01-01", "2020-06-01", "2020-01-01"],
    })
    master.to_parquet(paths["raw_master"] / "master_changelog.parquet",
                      index=False, compression="zstd")

    quotes = pd.DataFrame({
        D: ["2020-05-15", "2020-05-15", "2020-07-15", "2020-07-15",
            "2020-05-15", "2020-07-15"],
        C: ["1000", "2000", "1000", "2000", "3000", "3000"],
        V: [10.0, 5.0, 20.0, 7.0, 900.0, 900.0],   # 3000 は売買代金が大きい
    })
    (paths["raw_quotes"] / "year=2020").mkdir(parents=True, exist_ok=True)
    quotes.to_parquet(paths["raw_quotes"] / "year=2020" / "2020.parquet",
                      index=False, compression="zstd")

    panel = J.build_sector_turnover(root, [2020], "sector17", as_of=True)
    may = panel.loc["2020-05-15"]
    jul = panel.loc["2020-07-15"]

    ok("5月: 1000 は旧業種(1) に入る", float(may.get("1", 0)) == 10.0, dict(may))
    ok("5月: 2000 は業種2 に入る", float(may.get("2", 0)) == 5.0)
    ok("7月: 1000 は新業種(2) へ移り、2000 と合算される",
       float(jul.get("2", 0)) == 27.0, dict(jul))
    ok("7月: 業種1 は空になる",
       pd.isna(jul.get("1")) or float(jul.get("1", 0)) == 0.0)

    # 最新コードで全期間を集計する暫定版は、5月ぶんを間違える。
    # ここが §4-2 が警告している誤差そのもの。
    naive = J.build_sector_turnover(root, [2020], "sector17", as_of=False)
    may_n = naive.loc["2020-05-15"]
    ok("暫定版（最新コード）は5月を新業種に積んでしまう",
       float(may_n.get("2", 0)) == 15.0 and pd.isna(may_n.get("1")),
       dict(may_n))
    ok("2つのやり方で答えが違う（as-of が効いている証拠）",
       not panel.equals(naive))

    # 「その他」(99) は業種ではないので既定で落ちる。
    # 残すと ETF の大きな売買代金がネットワークの重心を持っていく。
    ok("既定で業種 99 が落ちる", "99" not in panel.columns, list(panel.columns))
    kept = J.build_sector_turnover(root, [2020], "sector17",
                                   as_of=True, keep_other=True)
    ok("--keep-other なら残る", "99" in kept.columns, list(kept.columns))
    ok("落とした側の方が業種数が少ない", len(panel.columns) < len(kept.columns))
    # 元に戻す
    J.build_sector_turnover(root, [2020], "sector17", as_of=True)

    # ═══════════════════════════════════════════════════════════════
    head("3b. パネルの差分更新（日次運用）")

    # 日次では全期間を組み直さない。既存パネルの続きだけを足す。
    # そこで出る答えが、全部組み直したものと一致していなければならない。
    # ずれると、毎日少しずつ静かに狂っていく。
    full = J.build_sector_turnover(root, [2020], "sector17", as_of=True)

    # いったん5月までの状態に巻き戻して保存し、そこから差分で7月を足す
    out_p = J.storage_paths(root)["interim"] / "sector_turnover_sector17.parquet"
    full.loc[full.index <= pd.Timestamp("2020-06-01")].to_parquet(
        out_p, compression="zstd")
    before = pd.read_parquet(out_p)
    ok("巻き戻した状態は1日ぶん", len(before) == 1, f"{len(before)} 日")

    appended = J.build_sector_turnover(root, [2020], "sector17",
                                       as_of=True, append=True)
    ok("差分で7月が足される", len(appended) == 2, f"{len(appended)} 日")
    ok("全部組み直したものと一致する",
       appended.sort_index().equals(full.sort_index()),
       "差分 vs 全体")

    # もう一度回しても増えない（冪等）
    again = J.build_sector_turnover(root, [2020], "sector17",
                                    as_of=True, append=True)
    ok("もう一度回しても増えない", len(again) == 2, f"{len(again)} 日")

    # 全体を組み直す側は append を通っていないので、元に戻しておく
    J.build_sector_turnover(root, [2020], "sector17", as_of=True)

    # ═══════════════════════════════════════════════════════════════
    head("4. ブラウザに渡す CSV")

    out = root / "panel.csv"
    J.export_flow_csv(root, out, "sector17")
    ok("ファイルができる", out.exists())

    text = out.read_text(encoding="utf-8")
    lines = [l for l in text.splitlines() if l.strip()]
    ok("ヘッダの1列目が date", lines[0].split(",")[0] == "date", lines[0])
    ok("データ行が2行", len(lines) == 3, f"{len(lines)} 行")
    ok("日付が YYYY-MM-DD", lines[1].split(",")[0] == "2020-05-15", lines[1])

    # ブラウザ側のパーサに、実際に食わせてみる
    import json
    import subprocess
    # node -e では process.argv[1] が最初の追加引数になる（argv[2] ではない）
    js = r"""
      const F = require(process.argv[1]);
      const fs = require('fs');
      const t = F.parseCsv(fs.readFileSync(process.argv[2], 'utf8'));
      console.log(JSON.stringify({
        names: t.names, dates: t.dates, skipped: t.skipped,
        v: Array.from(t.values[0])
      }));
    """
    engine = Path(__file__).resolve().parent.parent / "web" / "flow-engine.js"
    r = subprocess.run(["node", "-e", js, str(engine), str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        ok("ブラウザ側のパーサが読める", False, r.stderr.strip()[:200])
    else:
        got = json.loads(r.stdout)
        ok("ブラウザ側のパーサが読める", True)
        ok("業種名が一致", got["names"] == list(panel.columns), got["names"])
        ok("日付が一致", got["dates"] == ["2020-05-15", "2020-07-15"], got["dates"])
        ok("捨てた行なし", got["skipped"] == 0)
finally:
    shutil.rmtree(root, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════
head("4b. ページネーションの取りこぼし防止")

# HTTP は使わず、_request を差し替えて応答の形だけを与える。
# ここで見たいのは「続きがあるのに気付かず打ち切らないか」で、
# それは例外を出さずにデータが欠ける、いちばん見つけにくい壊れ方になる。
_orig_request = J._request
try:
    calls = {"n": 0}

    def fake_single(path, params=None, raise_on_error=True):
        calls["n"] += 1
        return {"data": [{"Date": "2026-08-19", "Code": "1000", "Va": 1.0}]}

    J._request = fake_single
    df = J.fetch_paginated("daily_quotes", {"date": "2026-08-19"})
    ok("1ページで終わる応答をそのまま読む", len(df) == 1 and calls["n"] == 1)

    # 2ページに分かれている。PAGINATION_KEY が実物と一致している場合。
    calls["n"] = 0

    def fake_paged(path, params=None, raise_on_error=True):
        calls["n"] += 1
        if params and params.get(J.PAGINATION_KEY):
            return {"data": [{"Code": "2000"}]}
        return {"data": [{"Code": "1000"}], J.PAGINATION_KEY: "tok"}

    J._request = fake_paged
    df = J.fetch_paginated("daily_quotes", {"date": "2026-08-19"})
    ok("トークンを追って2ページ目まで取る", len(df) == 2 and calls["n"] == 2,
       f"{len(df)} 行 / {calls['n']} 回")

    # キー名が実物と違う場合。黙って1ページで終わらせてはいけない。
    def fake_unknown(path, params=None, raise_on_error=True):
        return {"data": [{"Code": "1000"}], "nextToken": "abc"}

    J._request = fake_unknown
    try:
        J.fetch_paginated("daily_quotes", {"date": "2026-08-19"})
        ok("見覚えのないトークンで止まる", False, "止まらなかった（データが欠ける）")
    except RuntimeError as e:
        ok("見覚えのないトークンで止まる", True)
        ok("止まった理由とキー名を言う",
           "nextToken" in str(e) and J.PAGINATION_KEY in str(e))

    # 本体以外でも、空文字や非文字列は続きの合図ではない
    def fake_noise(path, params=None, raise_on_error=True):
        return {"data": [{"Code": "1000"}], "message": "", "count": 1}

    J._request = fake_noise
    df = J.fetch_paginated("daily_quotes", {"date": "2026-08-19"})
    ok("空文字や数値のキーは続きの合図にしない", len(df) == 1)
finally:
    J._request = _orig_request

# ═══════════════════════════════════════════════════════════════════════
head("4bis. 契約範囲外の 400 を「取れない」として扱う")

# J-Quants は契約範囲外の日付に 400 を返し、本文で範囲を教えてくる。
# 10年ローリングなので古い側の境界は毎日動く。これを致命的エラーに
# すると、範囲の1日手前を指定しただけで10年分の取得が止まる。
# 実際そうなって backfill が26秒で落ちた。

BODY = ('{"message": "Your subscription covers the following dates: '
        '2016-08-20 ~ . If you want more data, please check other plans"}')

class _Resp:
    def __init__(self, code, text): self.status_code, self.text = code, text
    headers = {}
    def json(self): return {"data": []}

import requests as _rq
_orig_get = _rq.get
try:
    _rq.get = lambda *a, **k: _Resp(400, BODY)
    import os as _os
    _os.environ["JQUANTS_API"] = "dummy"
    try:
        J._request("/v2/equities/bars/daily", {"date": "2016-01-04"})
        ok("契約範囲外は OutOfCoverage を投げる", False, "投げなかった")
    except J.OutOfCoverage as e:
        ok("契約範囲外は OutOfCoverage を投げる", True)
        ok("範囲の開始日を読み取る", e.start == "2016-08-20", e.start)
        ok("終端が空でも壊れない", e.end is None)
    except RuntimeError as e:
        ok("契約範囲外は OutOfCoverage を投げる", False, f"RuntimeError: {e}")
finally:
    _rq.get = _orig_get
    _os.environ.pop("JQUANTS_API", None)
    J.COVERAGE["start"] = J.COVERAGE["end"] = None

# 日次ループが、境界を1回学んだら手前をまとめて飛ばすこと
root2 = Path(tempfile.mkdtemp(prefix="jq-cov-"))
try:
    calls = []
    _orig_fp = J.fetch_paginated

    def fake_fp(dataset, params):
        d = params["date"]
        calls.append(d)
        if d < "2016-08-20":
            raise J.OutOfCoverage("範囲外", "2016-08-20", None)
        return pd.DataFrame({
            J.COLUMNS["date"]: [d], J.COLUMNS["code"]: ["1000"],
            J.COLUMNS["turnover"]: [1.0],
        })

    J.fetch_paginated = fake_fp
    J.fetch_daily_quotes_range(root2, "2016-01-01", "2016-08-31",
                               sleep=0, verbose=False)
    before = [d for d in calls if d < "2016-08-20"]
    after = [d for d in calls if d >= "2016-08-20"]
    ok("境界より前を叩くのは1回だけで止める", len(before) == 1, f"{len(before)} 回")
    ok("境界より後は全部叩く", len(after) >= 8, f"{len(after)} 回")

    got = pd.read_parquet(
        J.storage_paths(root2)["raw_quotes"] / "year=2016" / "2016-08.parquet")
    ok("境界以降のぶんは保存される", len(got) == len(after), f"{len(got)} 行")
    ok("保存されたのは境界以降だけ",
       got[J.COLUMNS["date"]].min() >= "2016-08-20", got[J.COLUMNS["date"]].min())
finally:
    J.fetch_paginated = _orig_fp
    J.COVERAGE["start"] = J.COVERAGE["end"] = None
    shutil.rmtree(root2, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════
head("4c. 実測スキーマとの突合（2026-08-20 の probe 結果）")

ok("売買代金は Va", J.COLUMNS["turnover"] == "Va")
ok("業種コードは S17 / S33",
   J.COLUMNS["sector17"] == "S17" and J.COLUMNS["sector33"] == "S33")
ok("信用残高は margin-interest",
   J.ENDPOINTS["margin_weekly"] == "/v2/markets/margin-interest")
ok("本体キーは data",
   all(v == "data" for v in J.RESULT_KEY.values()), J.RESULT_KEY)
# master の Date 列は問い合わせ日そのもので、毎回変わる。差分判定に入れると
# 全行が「変わった」ことになり、差分のつもりが全スナップショット保存になる。
ok("マスタの差分判定から Date を外している", "Date" in J.MASTER_DIFF_IGNORE)
ok("業種 99 を業種として扱わない", "99" in J.NON_SECTOR_CODES)

# ═══════════════════════════════════════════════════════════════════════
head("5. 認証まわり")

import os
saved = os.environ.pop("JQUANTS_API_KEY", None)
try:
    env = Path(J.__file__).with_name(".env")
    had_env = env.exists()
    if not had_env:
        try:
            J.get_api_key()
            ok("キーが無ければ例外を投げる", False, "投げなかった")
        except RuntimeError as e:
            ok("キーが無ければ例外を投げる", True)
            ok("直し方を書いてある",
               "JQUANTS_API_KEY" in str(e) and "JQUANTS_API" in str(e)
               and ".env" in str(e))
    else:
        print("  （.env があるので、この節は飛ばします）")

    os.environ["JQUANTS_API_KEY"] = "  dummy-not-a-real-key  "
    ok("環境変数から読んで前後の空白を落とす", J.get_api_key() == "dummy-not-a-real-key")

    # 名前が JQUANTS_API でも拾えること。GitHub のシークレットが
    # そちらの名前で登録されていたので、両方を見るようにしてある。
    os.environ.pop("JQUANTS_API_KEY", None)
    os.environ["JQUANTS_API"] = "short-name-key"
    ok("JQUANTS_API という名前でも拾う", J.get_api_key() == "short-name-key")

    # 両方あるときは JQUANTS_API_KEY が勝つ（本来の名前を優先）
    os.environ["JQUANTS_API_KEY"] = "primary-key"
    ok("両方あれば JQUANTS_API_KEY が勝つ", J.get_api_key() == "primary-key")

    # 空文字は「無い」と同じ扱い。Actions は未設定のシークレットを
    # 空文字で渡してくるので、ここを falsy に倒しておかないと
    # 空のキーで API を叩きにいってしまう。
    os.environ["JQUANTS_API_KEY"] = ""
    ok("空文字なら次の候補へ落ちる", J.get_api_key() == "short-name-key")
finally:
    for n in ("JQUANTS_API_KEY", "JQUANTS_API"):
        os.environ.pop(n, None)
    if saved is not None:
        os.environ["JQUANTS_API_KEY"] = saved

src = Path(J.__file__).read_text(encoding="utf-8")
ok("ソースにキーらしき文字列が埋まっていない",
   "xse3d" not in src and "Algorithm" not in src)

# ═══════════════════════════════════════════════════════════════════════
head("6. フェーズ6の金額換算（空売り比率・信用残高）")

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    paths = J.storage_paths(root)

    # --- マスタ。S33 と S17 の対応と、業種の as-of 変更を1件入れておく ---
    master = pd.DataFrame({
        "Code": ["1111", "2222", "3333", "1111"],
        "S17":  ["1",    "2",    "99",   "3"],
        "S33":  ["0050", "1050", "9999", "3100"],
        "_asof": ["2020-01-01", "2020-01-01", "2020-01-01", "2020-06-01"],
    })
    master.to_parquet(paths["raw_master"] / "master_changelog.parquet")

    m = J.s33_to_s17(master)
    ok("S33 → S17 の対応をマスタから引ける", m["0050"] == "1" and m["1050"] == "2")
    ok("「その他」の S33 は対応表に入れない", "9999" not in m)

    # 1つの S33 が2つの S17 に割れていたら、対応表の前提が崩れている
    bad = pd.concat([master, pd.DataFrame({
        "Code": ["4444"], "S17": ["5"], "S33": ["0050"], "_asof": ["2021-01-01"]})])
    try:
        J.s33_to_s17(bad)
        ok("S33 が複数の S17 に割れたら止まる", False)
    except ValueError as e:
        ok("S33 が複数の S17 に割れたら止まる", "0050" in str(e))

    # --- 株価。終値を掛けて金額にする ---
    (paths["raw_quotes"] / "year=2020").mkdir(parents=True, exist_ok=True)
    pd.DataFrame({
        "Date": ["2020-03-06", "2020-03-06", "2020-03-06"],
        "Code": ["1111", "2222", "3333"],
        "C":    [100.0,   200.0,   50.0],
        "Va":   [1e9,     2e9,     3e9],
    }).to_parquet(paths["raw_quotes"] / "year=2020" / "2020.parquet")

    # --- 信用残高。株数で入っている ---
    (paths["raw_margin"] / "year=2020").mkdir(parents=True, exist_ok=True)
    pd.DataFrame({
        "Date":    ["2020-03-06", "2020-03-06", "2020-03-06"],
        "Code":    ["1111", "2222", "3333"],
        "LongVol": [1000.0, 2000.0, 4000.0],
        "ShrtVol": [10.0,   20.0,   40.0],
    }).to_parquet(paths["raw_margin"] / "year=2020" / "2020.parquet")

    mv = J.build_margin_value_panel(root)
    # 1111 は 2020-03-06 時点では S17=1（付け替えは 2020-06-01 から）
    ok("株数 × 終値 が金額になる（1000株 × 100円 = 10万円）",
       abs(mv[("LongVolVal", "1")].iloc[0] - 100_000.0) < 1e-6,
       f"{mv[('LongVolVal','1')].iloc[0]:,.0f} 円")
    ok("別の業種も金額になる（2000株 × 200円 = 40万円）",
       abs(mv[("LongVolVal", "2")].iloc[0] - 400_000.0) < 1e-6)
    ok("売残も金額になる（10株 × 100円 = 1000円）",
       abs(mv[("ShrtVolVal", "1")].iloc[0] - 1_000.0) < 1e-6)
    ok("「その他」(99) は落ちる",
       "99" not in set(c[1] for c in mv.columns))

    # 終値が無い銘柄は落とす。黙って0円にしない
    pd.DataFrame({
        "Date": ["2020-03-13"], "Code": ["9999"], "LongVol": [500.0], "ShrtVol": [5.0],
    }).to_parquet(paths["raw_margin"] / "year=2020" / "2020-13.parquet")
    mv2 = J.build_margin_value_panel(root)
    ok("終値の無い銘柄は金額に直さず落とす（0円にしない）",
       "2020-03-13" not in [str(d.date()) for d in mv2.index])

    # --- 空売り比率。もともと金額なので換算しない ---
    (paths["raw_short"] / "year=2020").mkdir(parents=True, exist_ok=True)
    pd.DataFrame({
        "Date": ["2020-03-06", "2020-03-06"],
        "S33":  ["0050", "1050"],
        "SellExShortVa":  [6e8, 5e8],
        "ShrtWithResVa":  [3e8, 4e8],
        "ShrtNoResVa":    [1e8, 1e8],
    }).to_parquet(paths["raw_short"] / "year=2020" / "2020.parquet")

    sr = J.build_short_ratio_panel(root)
    ok("空売り比率は S33 から S17 に畳まれる",
       set(c[1] for c in sr.columns) == {"1", "2"})
    ok("金額はそのまま（換算しない）",
       abs(sr[("SellExShortVa", "1")].iloc[0] - 6e8) < 1e-3)

    # --- CSV 書き出し。ブラウザ側の parseCsv が読める形か ---
    out = root / "margin.csv"
    J.export_extras_csv(root, out, "margin_long")
    txt = out.read_text(encoding="utf-8")
    ok("信用買残 CSV の1列目は date", txt.split("\n")[0].startswith("date,"))

    out2 = root / "short.csv"
    J.export_extras_csv(root, out2, "short_ratio")
    first = out2.read_text(encoding="utf-8").split("\n")[1].split(",")
    # (3e8 + 1e8) / (6e8 + 3e8 + 1e8) = 0.4
    ok("空売り比率は (規制あり+規制なし)/総売り金額",
       abs(float(first[1]) - 0.4) < 1e-9, f"{float(first[1]):.4f}")

    # 6-1c の市場因子。業種比率の単純平均ではなく Σ空売り ÷ Σ売り にするため、
    # 比率ではなく分子と分母を別々に出す（単純平均を市場因子にすると、同じ窓の
    # OLS β の合計が業種数になり、残差の業種合計が毎日 0 になって VAR が特異になる）
    out3 = root / "short_market.csv"
    J.export_extras_csv(root, out3, "short_market")
    lines3 = out3.read_text(encoding="utf-8").split("\n")
    ok("市場空売り CSV は date,short,total の3列（業種順に並べ替えない）",
       lines3[0].strip() == "date,short,total", lines3[0].strip())
    row3 = lines3[1].split(",")
    # 空売り (3e8+1e8) + (4e8+1e8) = 9e8、総売り (6e8+3e8+1e8) + (5e8+4e8+1e8) = 2e9
    ok("市場の空売り金額は業種の和",
       abs(float(row3[1]) - 9e8) < 1e-3, f"{float(row3[1]):.4g}")
    ok("市場の総売り金額は業種の和",
       abs(float(row3[2]) - 2e9) < 1e-3, f"{float(row3[2]):.4g}")

    try:
        J.export_extras_csv(root, root / "x.csv", "でたらめ")
        ok("知らない kind は断る", False)
    except ValueError:
        ok("知らない kind は断る", True)

# ═══════════════════════════════════════════════════════════════════════
head("7. 売買シェアの遷移（広がりと集中度）")

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    paths = J.storage_paths(root)

    # 業種1には BREADTH_MIN_STOCKS 以上、業種2にはそれ未満を置く。
    # 少ないほうは広がりを出さない、という規則をここで踏む。
    big = [f"1{i:03d}" for i in range(12)]
    small = ["2001", "2002"]
    pd.DataFrame({
        "Code": big + small,
        "S17":  ["1"] * len(big) + ["2"] * len(small),
        "S33":  ["0050"] * len(big) + ["1050"] * len(small),
        "_asof": ["2024-01-01"] * (len(big) + len(small)),
    }).to_parquet(paths["raw_master"] / "master_changelog.parquet")

    # 2年ぶんの平日。big[0] だけ最後の日に売買代金を10倍にする
    days = pd.bdate_range("2024-06-03", "2026-06-30")
    rows = []
    for d in days:
        for code in big + small:
            v = 1e9
            if code == big[0] and d == days[-1]:
                v = 1e10
            rows.append({"Date": d.strftime("%Y-%m-%d"), "Code": code, "Va": v})
    q = pd.DataFrame(rows)
    for y, g in q.groupby(pd.to_datetime(q["Date"]).dt.year):
        (paths["raw_quotes"] / f"year={y}").mkdir(parents=True, exist_ok=True)
        g.to_parquet(paths["raw_quotes"] / f"year={y}" / f"{y}.parquet")

    b = J.build_breadth_panel(root, pd.Timestamp("2024-06-03"))
    last = b["breadth"].index.max()

    # 12銘柄のうち1つだけ跳ねても、中央値は動かない
    ok("1銘柄が跳ねても広がりは動かない（中央値なので）",
       abs(b["breadth"].loc[last, "1"] - 1.0) < 0.05,
       f"{b['breadth'].loc[last, '1']:.3f}")

    # 集中度のほうは動く。均等なら実効12社、1社が10倍なら下がる
    en_before = b["effn"].iloc[-2]["1"]
    en_after = b["effn"].loc[last, "1"]
    ok("均等なら実効銘柄数は銘柄数と一致", abs(en_before - 12.0) < 1e-6, f"{en_before:.3f}")
    ok("1銘柄が跳ねると実効銘柄数が下がる", en_after < 8.0, f"{en_before:.2f} → {en_after:.2f}")
    ok("上位1社シェアも上がる", b["top1"].loc[last, "1"] > 0.4,
       f"{b['top1'].iloc[-2]['1']*100:.0f}% → {b['top1'].loc[last, '1']*100:.0f}%")

    # 銘柄が少ない業種は落とす（業種2は1銘柄）
    ok("銘柄が少なすぎる業種は広がりを出さない",
       pd.isna(b["breadth"].loc[last, "2"]) if "2" in b["breadth"].columns else True)

    # 助走を変えても、同じ日の答えが変わらないこと。
    # 平常時を「行数」で数えていたときは、薄商いの銘柄だけ窓が短くなって
    # 読み込み開始日で答えが動いた。暦の窓にしてそれを止めてある。
    b2 = J.build_breadth_panel(root, pd.Timestamp("2024-09-01"))
    idx = b["breadth"].index.intersection(b2["breadth"].index)
    idx = idx[idx >= pd.Timestamp("2025-11-01")]
    d = (b["breadth"].loc[idx] - b2["breadth"].loc[idx]).abs().to_numpy()
    d = d[~pd.isna(d)]
    ok("助走の長さを変えても答えが変わらない", len(d) and d.max() < 1e-9,
       f"最大差 {d.max():.2e}（{len(d)}点）")

    ok("平常時の窓は暦で数えている", isinstance(J.BREADTH_BASE_WIN, str),
       f"BREADTH_BASE_WIN = {J.BREADTH_BASE_WIN!r}")

# ═══════════════════════════════════════════════════════════════════════
head("8. probe の対象と、揃ったかの判定が同じ表を見ている")

# 以前ここが2箇所に分かれていた。probe する対象はタプル直書き、
# 揃ったかの判定は ENDPOINT_CANDIDATES。候補にだけ足したデータセットは
# probe されないのに missing には残り続け、他が全部通っても
# 「⚠ ゲート1は未通過」と出ていた。警告が常に出ると誰も読まなくなる。

_orig_request = J._request
try:
    def fake_ok(path, params=None, raise_on_error=True):
        return {"data": [{"Date": "2026-08-21", "Code": "10000", "Va": 1.0}]}

    J._request = fake_ok

    import contextlib
    import io

    def run_probe(**kw):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            found = J.probe_schema("2026-08-21", **kw)
        return found, buf.getvalue()

    found, out = run_probe()
    ok("候補のあるデータセットを全部 probe する",
       set(found) == set(J.ENDPOINT_CANDIDATES),
       f"probe した: {sorted(found)} / 候補: {sorted(J.ENDPOINT_CANDIDATES)}")
    ok("全部通ったのに未通過とは言わない", "ゲート1は未通過" not in out)

    found1, out1 = run_probe(datasets=["investor_type"])
    ok("--dataset で1つだけ試せる", set(found1) == {"investor_type"},
       f"{sorted(found1)}")
    ok("一部だけのときは、残りを未通過と数えない",
       "ゲート1は未通過" not in out1)
    ok("一部だけのときは、ゲート1を通ったとも言わない",
       "✅ ゲート1" not in out1)

    try:
        run_probe(datasets=["nonexistent"])
        ok("知らないデータセットは弾く", False, "素通りした")
    except KeyError as exc:
        ok("知らないデータセットは弾く", "nonexistent" in str(exc))
finally:
    J._request = _orig_request

# 表そのものの食い違い。ENDPOINTS に居るのに候補が無いと、
# probe が回さないまま「実測済み」の顔をする。
ok("ENDPOINTS は全部 ENDPOINT_CANDIDATES に載っている",
   set(J.ENDPOINTS) <= set(J.ENDPOINT_CANDIDATES),
   f"候補に無い: {sorted(set(J.ENDPOINTS) - set(J.ENDPOINT_CANDIDATES))}")

# ═══════════════════════════════════════════════════════════════════════
head("9. 取得ワークフローの形")

# ここは YAML なので実行しないと分からない箇所が多い。それでも
# 「モードの一覧」と「どのステップがどのモードで動くか」だけは
# 静的に確かめられる。食い違うと、定時実行が黙って別のことをする。

try:
    import yaml as _yaml
    WF = Path(__file__).resolve().parent.parent / ".github/workflows/jquants-fetch.yml"
    wf = _yaml.safe_load(WF.read_text(encoding="utf-8"))
    steps = wf["jobs"]["fetch"]["steps"]
    by_name = {s.get("name"): s for s in steps if s.get("name")}
    names = [s.get("name") or s.get("uses") for s in steps]

    modes = wf[True]["workflow_dispatch"]["inputs"]["mode"]["options"]
    crons = [c["cron"] for c in wf[True]["schedule"]]

    ok("weekly モードがある", "weekly" in modes, modes)
    ok("screen モードがある", "screen" in modes, modes)

    # 週次データ（信用残・master）を取る定時実行があること。
    # これが無いと、定時実行は日足しか取らず、Layer 1 も診断B も
    # 古い信用残で回り続ける（例外は出ない）。
    ok("週1回の定時実行がある", any(c.split()[-1] in "0123456" and
                                    c.split()[4] != "*" for c in crons), crons)

    # mode を1箇所で決めていること
    ok("モードを決めるステップがある", "何をやるかを決める" in by_name)
    resolver = by_name.get("何をやるかを決める", {})
    ok("そのステップに id がある", resolver.get("id") == "mode")
    ok("cron から weekly を選んでいる", "weekly" in (resolver.get("run") or ""))

    # スクリーニングは push より前。あとから git add -A で拾わせるため
    scr, push = "買い推奨リストを出す（3レイヤー）", "置いたものを push する"
    ok("スクリーニングのステップがある", scr in by_name)
    ok("スクリーニングは push より前にある",
       scr in names and push in names and names.index(scr) < names.index(push),
       f"{names.index(scr) if scr in names else '?'} < {names.index(push) if push in names else '?'}")

    run = by_name.get(scr, {}).get("run", "")
    # コメント行を落としてから見る。落とさないと「--years は渡さない」と
    # 書いたコメント自体に引っかかる（実際に引っかかった）。
    cmd = "\n".join(l for l in run.splitlines() if not l.strip().startswith("#"))
    ok("出力は ROOT/processed/ に書く", "${ROOT}/processed/demand_flow_buy.csv" in cmd)
    ok("--years を渡していない（既定に任せる）", "--years" not in cmd,
       "渡すと1月に人が直す作業が復活する")

    # 画面（web/demand.html）が読む JSON も出す。CSV は診断結果しか
    # 持たないので、Layer 1 の順位と Layer 2 の週次が落ちる
    ok("画面用の JSON も出す", "--out-json" in cmd)
    ok("JSON も ROOT/processed/ に書く",
       "${ROOT}/processed/demand_flow.json" in cmd)

    # playbench へ何を配るか。
    #
    # ★ demand_flow.json は 2026-08-28 から配っている（所有者の判断）。
    #   銘柄コードと終値を public に置くことになるので、増減は意図した
    #   ときだけであってほしい。ここで一覧を固定しておく。
    dist = by_name.get("playbench へ配る", {}).get("run", "")
    ok("画面のデータを playbench に配っている",
       "share_sector17.json" in dist and "demand_flow.json" in dist)
    # CSV は配らない。JSON と同じ中身だが、頁は読まないので置く理由が無い
    ok("CSV は playbench に配っていない",
       "demand_flow_buy.csv" not in dist and "demand_flow_all.csv" not in dist,
       "頁が読まないものを public に増やさない")

    # 配布はスクリーニングより後。前にあると、その回の診断ではなく
    # 前回のものを配ることになる（例外は出ず、1週遅れるだけ）
    dist_i = names.index("playbench へ配る") if "playbench へ配る" in names else -1
    ok("配布はスクリーニングより後にある",
       dist_i > names.index(scr) if scr in names and dist_i >= 0 else False,
       f"{names.index(scr) if scr in names else '?'} < {dist_i}")

    # artifact は private のときだけ
    art = by_name.get("買い推奨リストを artifact にも出す", {})
    ok("買い推奨の artifact は private のときだけ",
       "visibility == 'private'" in str(art.get("if", "")))

    # weekly は10年ぶんを取り直さない。取り直すと74分かかるうえ、
    # 10年ローリングで古い側は取り直せない（write_year が併合するので
    # 消えはしないが、取りに行く意味も無い）。
    fetch = by_name.get("取得する", {}).get("run", "")
    weekly_block = fetch.split("weekly)")[1].split(";;")[0] if "weekly)" in fetch else ""
    ok("weekly がある", bool(weekly_block))
    ok("weekly は10年を取り直さない", "2016-01-01" not in weekly_block,
       "--from 2016-01-01 が残っている")
    ok("weekly は直近だけを見る", "SINCE" in weekly_block)
    ok("全期間の取り直しは手動モードに残っている",
       "--from 2016-01-01" in fetch, "master / extras モード")

    # 取得したらすぐ push する。最後の push ステップはスクリーニングの
    # 後ろにあるので、そこまで待つと診断が落ちたときに取得が捨てられる。
    for m in ("backfill", "weekly", "flow"):
        blk = fetch.split(f"{m})")[1].split(";;")[0] if f"{m})" in fetch else ""
        ok(f"{m} は取得したらすぐ push する", "push_now" in blk,
           "落ちたときに取得ぶんが捨てられる")

    # python は -u で呼ぶ。Actions のランナーは TTY ではないので、
    # 既定だと stdout がブロックバッファされ、走っている間ずっと何も
    # 出ない。進捗が見えないと「ハングしている」と読み違える。
    pys = [l.strip() for st in steps
           for l in (st.get("run") or "").splitlines()
           if "python" in l and "jquants_fetch.py" in l or
              ("python" in l and "demand_flow.py" in l)]
    unbuffered = [l for l in pys if l.startswith("python -u")]
    ok("python は -u（バッファ無し）で呼ぶ",
       len(pys) > 0 and len(unbuffered) == len(pys),
       [l for l in pys if l not in unbuffered])

    # MODE を使うステップは env で受け取っていること。
    # 以前は job レベルの env に置いていたが、cron から来たモードを
    # 反映できないので step の env に移した。取りこぼすと空文字になり、
    # case がどれにも当たらず黙って何もしない。
    missing = [s.get("name") for s in steps
               if "MODE" in (s.get("run") or "")
               and "MODE" not in (s.get("env") or {})]
    ok("MODE を使うステップは env で受け取っている", not missing, missing)
except ImportError:
    ok("PyYAML が無いので飛ばした", True, "pip install pyyaml で有効になる")

# ═══════════════════════════════════════════════════════════════════════
head("10. 取り直しで古い行が消えないこと（10年ローリング）")

# J-Quants は10年ローリング（仕様書 §3.3）なので、同じ --from で取り直しても
# 窓から外れた古い側は返ってこない。素の to_parquet で上書きすると、
# 手元にあって API からはもう取れない行が消える。実際に消えた:
#
#   margin_weekly 2016   72,261行 → 68,459行   開始 08-26 → 09-02
#   short_ratio   2016    3,026行 →  2,856行   開始 08-22 → 08-29
#
# 週次で回すと毎週1週ぶん削れていく。バックテストはこの歴史に乗っている。

root = Path(tempfile.mkdtemp(prefix="jq-roll-"))
try:
    paths = J.storage_paths(root)
    outdir = paths["raw_margin"]

    # いま手元にあるもの: 2016-08-26 から
    have = pd.DataFrame({
        "Date": ["2016-08-26", "2016-09-02", "2016-09-09"],
        "Code": ["10000"] * 3,
        "LongVol": [100.0, 200.0, 300.0],
        "ShrtVol": [1.0, 2.0, 3.0],
    })
    J.write_year(have, outdir, 2016, dataset="margin_weekly", verbose=False)

    # 10年が過ぎて、API は 2016-09-02 以降しか返さなくなった
    now_returns = pd.DataFrame({
        "Date": ["2016-09-02", "2016-09-09", "2016-09-16"],
        "Code": ["10000"] * 3,
        "LongVol": [200.0, 300.0, 400.0],
        "ShrtVol": [2.0, 3.0, 4.0],
    })
    J.write_year(now_returns, outdir, 2016, dataset="margin_weekly", verbose=False)

    got = pd.read_parquet(J._year_file(outdir, 2016))
    ok("窓から外れた古い行が残る（2016-08-26）",
       "2016-08-26" in set(got["Date"]), sorted(got["Date"]))
    ok("新しく取れた行も入る（2016-09-16）",
       "2016-09-16" in set(got["Date"]))
    ok("行が減らない", len(got) == 4, f"{len(got)} 行")

    # 同じものをもう一度。増えてはいけない
    J.write_year(now_returns, outdir, 2016, dataset="margin_weekly", verbose=False)
    again = pd.read_parquet(J._year_file(outdir, 2016))
    ok("同じ内容を書き直しても増えない", len(again) == 4, f"{len(again)} 行")

    # 値が変わったら後勝ち。行は増えない
    revised = now_returns.copy()
    revised["LongVol"] = [999.0, 300.0, 400.0]
    J.write_year(revised, outdir, 2016, dataset="margin_weekly", verbose=False)
    rev = pd.read_parquet(J._year_file(outdir, 2016)).set_index("Date")
    ok("同じ鍵で値が違えば後勝ち", float(rev.loc["2016-09-02", "LongVol"]) == 999.0)
    ok("後勝ちでも行は増えない", len(rev) == 4, f"{len(rev)} 行")

    # short_ratio は33業種別。鍵が [Date, S33] になっていること。
    # ここを [Date, Code] のままにすると、Code 列が無いので鍵が空になり、
    # 全列一致でしか重複を落とせず、値が改訂された行が二重に残る。
    sdir = paths["raw_short"]
    s1 = pd.DataFrame({"Date": ["2016-08-22", "2016-08-29"],
                       "S33": ["0050", "0050"], "SellExShortVa": [1.0, 2.0]})
    J.write_year(s1, sdir, 2016, dataset="short_ratio", verbose=False)
    s2 = pd.DataFrame({"Date": ["2016-08-29"], "S33": ["0050"],
                       "SellExShortVa": [22.0]})     # 改訂
    J.write_year(s2, sdir, 2016, dataset="short_ratio", verbose=False)
    sg = pd.read_parquet(J._year_file(sdir, 2016))
    ok("short_ratio も古い行が残る", "2016-08-22" in set(sg["Date"]))
    ok("short_ratio の改訂は後勝ちで行が増えない", len(sg) == 2,
       f"{len(sg)} 行 / {sg.to_dict('records')}")

    ok("鍵の表に両データセットが載っている",
       set(J.YEAR_FILE_KEYS) >= {"short_ratio", "margin_weekly"},
       sorted(J.YEAR_FILE_KEYS))
finally:
    shutil.rmtree(root, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════
head("11. from/to が契約範囲外のときの詰め直しと、日付ループの可否")

# run #15 の失敗。--from 2016-01-01 は10年ローリングの窓の外（境界は
# 2016-08 頃）なので必ず 400 になる。それを「駄目だったら日付ループ」で
# 済ませていたため、date パラメータを持たない投資部門別情報に対して
# 約2,600営業日ぶん叩き続け、25分経っても終わらなかった。

_orig_request = J._request
root = Path(tempfile.mkdtemp(prefix="jq-cov-"))
try:
    calls = []

    BODY = ('Your subscription covers the following dates: '
            '2016-08-27 ~ .')

    def fake(path, params=None, raise_on_error=True):
        calls.append(dict(params or {}))
        frm = (params or {}).get("from", "")
        if frm and frm < "2016-08-27":
            raise J.OutOfCoverage(BODY, start="2016-08-27", end=None)
        return {"data": [{
            "PubDate": "2026-08-20", "StDate": "2026-08-10",
            "EnDate": "2026-08-14", "Section": "TSEPrime",
            "FrgnBal": 1.0, "IndBal": -1.0, "TrstBnkBal": 1.0}]}

    J._request = fake
    J.fetch_simple_range("investor_type", root, "2016-01-01", "2026-08-27",
                         sleep=0, verbose=False)
    froms = [c.get("from") for c in calls]
    ok("契約範囲外なら境界まで詰めて1回だけやり直す",
       froms == ["2016-01-01", "2016-08-27"], froms)
    ok("日付ループに落ちていない（呼び出しは2回だけ）", len(calls) == 2,
       f"{len(calls)} 回")

    got = pd.read_parquet(J._year_file(J.storage_paths(root)["raw_investor"], 2026))
    ok("取れたものが year=2026 に入る", len(got) == 1, f"{len(got)} 行")
    ok("年に切る列は EnDate（Date は無い）", "EnDate" in got.columns,
       list(got.columns))

    # from/to がどうやっても通らないときは、日付ループに落とさず止める
    calls.clear()

    def always_fail(path, params=None, raise_on_error=True):
        calls.append(dict(params or {}))
        raise RuntimeError("400 なにか")

    J._request = always_fail
    try:
        J.fetch_simple_range("investor_type", root, "2020-01-01", "2020-12-31",
                             sleep=0, verbose=False)
        ok("from/to が通らなければ止まる", False, "日付ループに落ちた")
    except RuntimeError as exc:
        ok("from/to が通らなければ止まる", "日付ループに落とせません" in str(exc))
        ok("営業日ぶん叩いていない", len(calls) <= 2, f"{len(calls)} 回")

    ok("日付ループの可否を表で持っている",
       J.ALLOW_DAILY_LOOP.get("investor_type") is False
       and J.ALLOW_DAILY_LOOP.get("margin_weekly") is True,
       J.ALLOW_DAILY_LOOP)

    # 1行も取れないのに正常終了しない
    calls.clear()

    def empty(path, params=None, raise_on_error=True):
        calls.append(1)
        return {"data": []}

    J._request = empty
    try:
        J.fetch_simple_range("margin_weekly", root, "2020-01-01", "2020-01-10",
                             sleep=0, verbose=False)
        ok("1行も取れなければ例外にする", False, "黙って正常終了した")
    except RuntimeError as exc:
        ok("1行も取れなければ例外にする", "1行も取れませんでした" in str(exc))
finally:
    J._request = _orig_request
    shutil.rmtree(root, ignore_errors=True)

# ═══════════════════════════════════════════════════════════════════════
# 12. 投資部門別情報。実物に当てて確かめる
#
#     ここは実データが手元にあるので、模擬ではなく本物で検査する。
#     無ければ飛ばす（取得前でも fetch-check は通したい）。
# ═══════════════════════════════════════════════════════════════════════
print("\n" + "─" * 62)
print("12. 投資部門別情報（実データ）")

import glob as _glob
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "python"))
_flow_files = sorted(_glob.glob("data/jquants/raw/investor_type/year=*/*.parquet"))

if not _flow_files:
    print("   raw/investor_type/ がまだ無いので飛ばします")
else:
    import demand_flow as D
    _raw = pd.concat([pd.read_parquet(f) for f in _flow_files], ignore_index=True)

    # -- 市場区分 --------------------------------------------------------
    _mkts = set(_raw["Section"].dropna().astype(str))
    ok("市場区分が複数あることを認識している", len(_mkts) > 1, f"{sorted(_mkts)}")
    ok("既定の市場が実在する", D.MARKET_ALL_JP in _mkts, f"{D.MARKET_ALL_JP}")

    # 既定の市場だけが通しで切れないこと。ここが崩れると、旧区分を
    # 既定にしてしまい 2022年以降ずっと買い推奨0件になる
    _span = _raw.groupby("Section")["EnDate"].agg(["min", "max"])
    _latest = _raw["EnDate"].max()
    _alive = set(_span[_span["max"] == _latest].index)
    ok("既定の市場は最新週まで続いている", D.MARKET_ALL_JP in _alive,
       f"最新 {_latest} まで残っているのは {sorted(_alive)}")
    _from_start = set(_span[_span["min"] == _raw["EnDate"].min()].index)
    ok("既定の市場は初週から通しである",
       D.MARKET_ALL_JP in (_alive & _from_start),
       f"通しで残るのは {sorted(_alive & _from_start)}")

    # -- market を渡さないなら例外 ---------------------------------------
    try:
        D.from_jquants_trading_flow(_raw)
        ok("市場が複数なら market 無しは例外", False, "黙って通した")
    except ValueError as exc:
        ok("市場が複数なら market 無しは例外", "市場名" in str(exc))

    _flow = D.from_jquants_trading_flow(_raw, market=D.MARKET_ALL_JP)

    # -- 3部門すべて拾えているか -----------------------------------------
    # Foreign だけ当たって他が落ちる形がいちばん危ない。
    # 「Foreign はある」ので素通りしてしまう
    ok("投資部門を3つとも拾えている",
       set(_flow[D.COL_SECTION]) == set(D.SECTIONS_ALLOWED),
       f"{sorted(set(_flow[D.COL_SECTION]))}")

    # -- Date は集計週であって公表日ではない -----------------------------
    _dates = set(_flow[D.COL_DATE].dt.strftime("%Y-%m-%d"))
    _pubs = set(pd.to_datetime(_raw["PubDate"]).dt.strftime("%Y-%m-%d"))
    _ends = set(pd.to_datetime(_raw["EnDate"]).dt.strftime("%Y-%m-%d"))
    ok("Date は集計週（EnDate）である", _dates <= _ends)
    ok("Date に公表日を入れていない", not (_dates <= _pubs) or _pubs == _ends)

    # -- 過誤訂正で同じ日にまとめて再公表された週が潰れていないか --------
    #    実測: 2024-09-10 に 08-23 週と 08-30 週が同時に出ている。
    #    公表日を Date にしていた頃は、ここで2週が1行になっていた
    _ded = (_raw[_raw["Section"] == D.MARKET_ALL_JP]
            .sort_values("PubDate")
            .drop_duplicates(subset=["Section", "StDate", "EnDate"], keep="last"))
    _shared = _ded["PubDate"].value_counts()
    _shared = _shared[_shared > 1]
    _fgn = _flow[_flow[D.COL_SECTION] == D.SECTION_FOREIGN]
    ok("集計週の数だけ行がある（公表日で潰れていない）",
       len(_fgn) == len(_ded),
       f"週 {len(_ded)} に対し {len(_fgn)} 行")
    if len(_shared):
        _n = int(_shared.sum())
        ok(f"同じ日にまとめて再公表された {_n} 週が別々に残っている",
           len(_fgn[_fgn[D.COL_AVAILABLE].isin(pd.to_datetime(_shared.index))]) == _n)
    else:
        print("   （まとめて再公表された週は今回のデータには無い）")

    # -- 公表日が抜けていないか ------------------------------------------
    ok("公表日がすべての行に入っている", _fgn[D.COL_AVAILABLE].notna().all())

    # -- 先読みしていないか ----------------------------------------------
    #    公表日は必ず週末より後。逆なら「出る前に読んだ」ことになる
    _lag = (_fgn[D.COL_AVAILABLE] - _fgn[D.COL_DATE]).dt.days
    ok("公表日は必ず集計週より後", bool((_lag > 0).all()),
       f"最小 {int(_lag.min())} 日")
    # 一律6日の見積もりでは足りない週がどれだけあるか（実測の裏取り）
    _late = int((_lag > 6).sum())
    ok("推定ラグ6日では足りない週があることを把握している", _late > 0,
       f"{_late}/{len(_lag)} 週は7日以上（最大 {int(_lag.max())} 日）")

    # -- ゲートが開きも閉じもすること ------------------------------------
    #    常に閉じっぱなし／開きっぱなしなら、ゲートとして働いていない
    _pos = (_fgn.sort_values(D.COL_DATE)[D.COL_NET_BUY] > 0).tolist()
    _run, _opens = 0, 0
    for _v in _pos:
        _run = _run + 1 if _v else 0
        if _run >= 3:
            _opens += 1
    ok("3週連続の買い越しが成立する週も、しない週もある",
       0 < _opens < len(_pos),
       f"{_opens}/{len(_pos)} 週で成立")

# ═══════════════════════════════════════════════════════════════════════
print("\n" + "═" * 62)
if BAD:
    print(f"❌ {BAD} 件が通らなかった")
    sys.exit(1)
print("✅ ネットワークを使わない部分はすべて通った")
print("   HTTP 層は実 API で確認済み ── 2026-08-20 に probe、")
print("   2026-08-27 に投資部門別情報を10年ぶん取得（2,380行）。")
print("   パス・本体キー・カラム名はここで突き合わせている。")
print("   PAGINATION_KEY も公式仕様が pagination_key と明記していて、")
print("   既定値と一致していた（長らく未確定としていた箇所）。")
