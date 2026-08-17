"""既知の DGP で矢印の向きと符号が復元できるかを検証する。"""
import numpy as np
import pandas as pd
from sector_flow_network import (
    fit_var, ma_representation, gfevd, girf_cumulative,
    directed_edges, connectedness_table, build_flow_series,
)

rng = np.random.default_rng(42)
T, names = 4000, ["A", "B", "C", "D", "E"]
N = len(names)
e = rng.normal(size=(T, N)) * 0.01
X = np.zeros((T, N))

# A: 外生。 B は A に「負」で1期遅れて追随 -> ローテーション、Aが先導
# D: 外生。 C は D に「正」で1期遅れて追随 -> 共変動、Dが先導
# E: 独立
for t in range(1, T):
    X[t, 0] = 0.2 * X[t - 1, 0] + e[t, 0]
    X[t, 1] = -0.6 * X[t - 1, 0] + e[t, 1]
    X[t, 3] = 0.2 * X[t - 1, 3] + e[t, 3]
    X[t, 2] = 0.5 * X[t - 1, 3] + e[t, 2]
    X[t, 4] = e[t, 4]

Phi, Sigma = fit_var(X, p=2)
A = ma_representation(Phi, 12)
th = gfevd(A, Sigma, 12)
psi = girf_cumulative(A, Sigma, 12)

print("行和 (すべて 1.0 になるべき):", np.round(th.sum(axis=1), 6))
print()
print("connectedness table (%):")
print(connectedness_table(th, names).round(2).to_string())
print()

edges = directed_edges(th, psi, names, min_net=0.005)
print("有向エッジ:")
print(edges.round(4).to_string(index=False))
print()

top = edges.iloc[0]
assert top.driver == "A" and top.follower == "B", "A->B の先導関係を復元できていない"
assert top.relation == "rotation", "負の応答を代替と判定できていない"
assert top.flow_from == "B" and top.flow_to == "A", "資金の流れの向きが逆"

dc = edges[(edges.driver == "D") & (edges.follower == "C")]
assert len(dc) == 1 and dc.iloc[0].relation == "comovement", "D->C の共変動を復元できていない"
print("OK: 先導方向・符号・資金の流れの向きをすべて復元")

# --- 変数構築の検証: 市場共通成分が除去されているか ---
idx = pd.date_range("2024-01-04", periods=600, freq="B")
common = rng.normal(size=600) * 0.3
lv = np.exp(12 + np.cumsum(rng.normal(size=(600, N)) * 0.05, axis=0) + common[:, None])
tv = pd.DataFrame(lv, index=idx, columns=names)
raw = build_flow_series(tv, residualize=False)
res = build_flow_series(tv, residualize=True)
print("\n平均ペア相関  残差化前: %.3f  残差化後: %.3f"
      % (raw.corr().values[np.triu_indices(N, 1)].mean(),
         res.corr().values[np.triu_indices(N, 1)].mean()))
print("残差の共分散行列の条件数 (特異でないこと): %.1f"
      % np.linalg.cond(np.cov(res.to_numpy().T)))
