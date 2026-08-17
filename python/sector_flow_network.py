"""
セクター間「資金遷移」の有向ネットワーク推定
==============================================

Diebold-Yilmaz (2012, 2014) の一般化予測誤差分散分解 (GFEVD) と
Pesaran-Shin (1998) の一般化インパルス応答 (GIRF) を組み合わせ、
業種別売買代金の変動から「どの業種がどの業種を先導し、
その関係が共変動か資金の代替（ローテーション）か」を推定する。

設計上の要点
------------
1. GFEVD は二乗量なので **符号が落ちる**。「AからBへ資金が移った」を
   言うには GIRF の累積符号を併用する必要がある。本実装は両方を返す。

2. ペアワイズ純連結度 net_ij = θ_ij - θ_ji は、同時点成分
   (h=0 の θ_ij = σ_ij^2/(σ_ii σ_jj)、これは対称) が相殺されるため、
   **リードラグ構造のみで識別される**。矢印の向きは動学から来る。

3. 「先導方向」と「資金の流れの方向」は別物。
   j が先導し i が負に追随する (sign < 0) 場合、代替関係のもとでは
   資金は i → j に向かうと解釈するが、先導の矢印は j → i である。
   本実装は両方をエッジ属性として保持する。

4. 構成データ (シェア) の CLR 変換は定義上 Σy_i = 0 となり
   共分散行列が特異になるため、VAR の OLS が破綻する。
   本実装は代わりに **市場共通成分をβ調整で除去した対数売買代金変化**
   を用いる（記事のレジデュアルリターンに対応する処理）。

参考文献
--------
- Diebold & Yilmaz (2012), Int. J. Forecasting 28(1), 57-66.
- Diebold & Yilmaz (2014), Journal of Econometrics 182(1), 119-134.
- Pesaran & Shin (1998), Economics Letters 58(1), 17-29.
"""

from __future__ import annotations

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# 1. 変数構築
# ---------------------------------------------------------------------------

def build_flow_series(
    turnover: pd.DataFrame,
    remove_intraday_seasonality: bool = False,
    residualize: bool = True,
    beta_window: int | None = None,
) -> pd.DataFrame:
    """業種別売買代金 -> VAR に投入するフロー変数へ変換する。

    Parameters
    ----------
    turnover : DataFrame
        index = 時刻, columns = 業種, values = 売買代金 (円)。
    remove_intraday_seasonality : bool
        True の場合、時刻 (time-of-day) 平均を差し引く。分足では必須。
        日中の U 字型出来高パターンを除去しないと、全業種が同時に
        膨らむ見せかけの連結度が支配的になる。
    residualize : bool
        True の場合、市場全体の対数売買代金変化に対する回帰残差を返す。
        単純な横断面デミーン (= シェアの CLR 変換) は共分散行列を
        特異にするため使わず、業種ごとに異なる β を推定して除去する。
    beta_window : int | None
        None なら全期間で β を推定。整数ならローリング窓で時変 β。

    Returns
    -------
    DataFrame
        index = 時刻, columns = 業種, values = 異常フロー (定常系列)。
    """
    if (turnover <= 0).any().any():
        turnover = turnover.replace(0, np.nan)

    x = np.log(turnover).diff()

    if remove_intraday_seasonality:
        if not isinstance(x.index, pd.DatetimeIndex):
            raise TypeError("日中季節性の除去には DatetimeIndex が必要です。")
        tod = x.index.time
        x = x - x.groupby(tod).transform("mean")

    x = x.dropna(how="all")

    if not residualize:
        return x.dropna()

    market = np.log(turnover.sum(axis=1)).diff().reindex(x.index)
    resid = pd.DataFrame(index=x.index, columns=x.columns, dtype=float)

    for col in x.columns:
        y = x[col]
        ok = y.notna() & market.notna()
        if beta_window is None:
            beta = np.polyfit(market[ok], y[ok], 1)[0]
            resid[col] = y - beta * market
        else:
            cov = y.rolling(beta_window).cov(market)
            var = market.rolling(beta_window).var()
            beta = cov / var
            resid[col] = y - beta * market

    return resid.dropna()


# ---------------------------------------------------------------------------
# 2. VAR 推定
# ---------------------------------------------------------------------------

def fit_var(
    X: np.ndarray,
    p: int,
    ridge_alpha: float | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """VAR(p) を推定し、係数行列とイノベーション共分散を返す。

    ridge_alpha を指定すると縮小推定になる。N が大きく窓が短い場合
    (33業種 x 250 営業日など) は必須。

    Returns
    -------
    Phi : ndarray, shape (p, N, N)
    Sigma : ndarray, shape (N, N)
    """
    T, N = X.shape
    Z = np.column_stack([X[p - k - 1: T - k - 1] for k in range(p)])  # (T-p, N*p)
    Y = X[p:]
    Z = np.column_stack([np.ones(len(Z)), Z])

    if ridge_alpha is None:
        B, *_ = np.linalg.lstsq(Z, Y, rcond=None)
    else:
        G = Z.T @ Z + ridge_alpha * np.eye(Z.shape[1])
        G[0, 0] -= ridge_alpha  # 定数項は罰則しない
        B = np.linalg.solve(G, Z.T @ Y)

    U = Y - Z @ B
    dof = max(len(Y) - Z.shape[1], 1)
    Sigma = (U.T @ U) / dof

    coefs = B[1:].T.reshape(N, p, N)          # (N_eq, lag, N_var)
    Phi = np.transpose(coefs, (1, 0, 2))      # (lag, N_eq, N_var)
    return Phi, Sigma


def ma_representation(Phi: np.ndarray, H: int) -> np.ndarray:
    """VAR 係数から MA(inf) 係数 A_0..A_{H-1} を再帰的に求める。"""
    p, N, _ = Phi.shape
    A = np.zeros((H, N, N))
    A[0] = np.eye(N)
    for h in range(1, H):
        for k in range(1, min(h, p) + 1):
            A[h] += Phi[k - 1] @ A[h - k]
    return A


# ---------------------------------------------------------------------------
# 3. GFEVD と GIRF
# ---------------------------------------------------------------------------

def gfevd(A: np.ndarray, Sigma: np.ndarray, H: int, normalize: bool = True) -> np.ndarray:
    """一般化予測誤差分散分解。

    theta[i, j] = 変数 j のショックが変数 i の H 期先予測誤差分散に
    占める割合。行方向に正規化すると各行の和が 1 になる。
    変数の並び順に依存しない (Cholesky 分解を使わない) 点が重要。
    """
    sig_jj = np.diag(Sigma)
    num = np.zeros_like(Sigma)
    den = np.zeros(Sigma.shape[0])
    for h in range(H):
        AS = A[h] @ Sigma
        num += AS ** 2
        den += np.diag(AS @ A[h].T)
    theta = (num / sig_jj[None, :]) / den[:, None]
    if normalize:
        theta = theta / theta.sum(axis=1, keepdims=True)
    return theta


def girf_cumulative(A: np.ndarray, Sigma: np.ndarray, H: int) -> np.ndarray:
    """累積一般化インパルス応答。

    psi[i, j] = 変数 j への 1標準偏差ショックに対する変数 i の
    H 期累積応答。**符号がここに入っている**。
    負なら代替（ローテーション）、正なら共変動。
    """
    sd = np.sqrt(np.diag(Sigma))
    psi = np.zeros_like(Sigma)
    for h in range(H):
        psi += (A[h] @ Sigma) / sd[None, :]
    return psi


def connectedness_table(theta: np.ndarray, names: list[str]) -> pd.DataFrame:
    """Diebold-Yilmaz の connectedness table を DataFrame で返す。"""
    N = len(names)
    df = pd.DataFrame(theta * 100, index=names, columns=names)
    off = theta - np.diag(np.diag(theta))
    df["FROM"] = off.sum(axis=1) * 100          # 他業種から受け取る量
    to = off.sum(axis=0) * 100                  # 他業種へ与える量
    df.loc["TO"] = list(to) + [np.nan]
    df.loc["NET"] = list(to - off.sum(axis=1) * 100) + [off.sum() / N * 100]
    return df


# ---------------------------------------------------------------------------
# 4. 有向グラフの構築
# ---------------------------------------------------------------------------

def directed_edges(
    theta: np.ndarray,
    psi: np.ndarray,
    names: list[str],
    top_k: int | None = None,
    min_net: float = 0.0,
) -> pd.DataFrame:
    """ペアワイズ純連結度から有向エッジのリストを作る。

    各ペア (a, b) について net = theta[b, a] - theta[a, b] を計算し、
    正なら a が b を先導していると判定する。

    返す列
    ------
    driver / follower : 先導・追随の関係 (リードラグから識別)
    net               : ペアワイズ純連結度 (%)。エッジの太さに使う
    sign              : 累積 GIRF の符号。負 = 代替、正 = 共変動
    flow_from/flow_to : 代替関係のときの推定資金移動方向
                        (先導側に資金が入り、追随側から抜ける)
    relation          : 'rotation' (代替) または 'comovement' (共変動)
    """
    N = len(names)
    rows = []
    for a in range(N):
        for b in range(a + 1, N):
            net = theta[b, a] - theta[a, b]
            if abs(net) <= min_net:
                continue
            if net > 0:
                driver, follower, resp = a, b, psi[b, a]
            else:
                driver, follower, resp = b, a, psi[a, b]
                net = -net
            rotation = resp < 0
            rows.append(
                dict(
                    driver=names[driver],
                    follower=names[follower],
                    net=net * 100,
                    sign=np.sign(resp),
                    girf=resp,
                    relation="rotation" if rotation else "comovement",
                    flow_from=names[follower] if rotation else None,
                    flow_to=names[driver] if rotation else None,
                )
            )
    out = pd.DataFrame(rows).sort_values("net", ascending=False).reset_index(drop=True)
    if top_k is not None:
        out = out.head(top_k)
    return out


def to_networkx(edges: pd.DataFrame, node_size: pd.Series | None = None,
                rotation_only: bool = True):
    """エッジ表を networkx.DiGraph に変換する。

    rotation_only=True なら「資金遷移」と解釈できる代替関係のみを
    資金の流れの向き (flow_from -> flow_to) で描く。
    False なら先導方向 (driver -> follower) で共変動も含めて描く。
    """
    import networkx as nx

    G = nx.DiGraph()
    if node_size is not None:
        for n, v in node_size.items():
            G.add_node(n, size=float(v))

    for _, r in edges.iterrows():
        if rotation_only:
            if r["relation"] != "rotation":
                continue
            u, v = r["flow_from"], r["flow_to"]
        else:
            u, v = r["driver"], r["follower"]
        G.add_edge(u, v, weight=float(r["net"]), sign=float(r["sign"]),
                   relation=r["relation"])
    return G


# ---------------------------------------------------------------------------
# 5. 有意性検定（ブロックブートストラップ）
# ---------------------------------------------------------------------------

def bootstrap_net(
    X: np.ndarray,
    p: int,
    H: int,
    n_boot: int = 200,
    block: int = 20,
    ridge_alpha: float | None = None,
    seed: int = 0,
) -> np.ndarray:
    """VAR 残差のムービングブロックブートストラップで
    ペアワイズ純連結度の帰無分布ではなく標本分布を作る。

    返り値 shape = (n_boot, N, N)。パーセンタイル区間が 0 を跨ぐ
    エッジは矢印を描かない、という運用にする。
    N=33 なら 1056 本の検定になるため FDR 補正も併用すること。
    """
    rng = np.random.default_rng(seed)
    T, N = X.shape
    Phi, Sigma = fit_var(X, p, ridge_alpha)

    Z = np.column_stack([X[p - k - 1: T - k - 1] for k in range(p)])
    Z = np.column_stack([np.ones(len(Z)), Z])
    B = np.linalg.lstsq(Z, X[p:], rcond=None)[0]
    U = X[p:] - Z @ B
    n_res = len(U)
    n_blocks = int(np.ceil(n_res / block))

    out = np.zeros((n_boot, N, N))
    for b in range(n_boot):
        starts = rng.integers(0, n_res - block, size=n_blocks)
        Ub = np.vstack([U[s: s + block] for s in starts])[:n_res]

        Xb = np.zeros((T, N))
        Xb[:p] = X[:p]
        for t in range(p, T):
            v = np.zeros(N)
            for k in range(1, p + 1):
                v += Phi[k - 1] @ Xb[t - k]
            Xb[t] = v + Ub[t - p]

        Phib, Sigmab = fit_var(Xb, p, ridge_alpha)
        Ab = ma_representation(Phib, H)
        th = gfevd(Ab, Sigmab, H)
        out[b] = th.T - th          # out[b][a, b'] = theta[b', a] - theta[a, b']
    return out


# ---------------------------------------------------------------------------
# 6. ローリング推定
# ---------------------------------------------------------------------------

def rolling_net_directional(
    X: pd.DataFrame,
    window: int,
    p: int = 2,
    H: int = 10,
    step: int = 1,
    ridge_alpha: float | None = None,
) -> pd.DataFrame:
    """ローリング窓で各業種の NET 方向連結度 (TO - FROM) を追跡する。

    正の業種 = 資金フローの発信源、負の業種 = 受け手。
    景気サイクルの転換点でこの符号が反転するかどうかが見どころ。
    """
    names = list(X.columns)
    vals = X.to_numpy()
    idx, recs = [], []
    for end in range(window, len(vals) + 1, step):
        sub = vals[end - window: end]
        Phi, Sigma = fit_var(sub, p, ridge_alpha)
        A = ma_representation(Phi, H)
        th = gfevd(A, Sigma, H)
        off = th - np.diag(np.diag(th))
        recs.append((off.sum(axis=0) - off.sum(axis=1)) * 100)
        idx.append(X.index[end - 1])
    return pd.DataFrame(recs, index=idx, columns=names)
