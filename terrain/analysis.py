"""
地形解析アルゴリズム群
  compute_slope_deg  : Horn法で傾斜角[度]を計算
  compute_hillshade  : 陰影起伏（0-255）を計算
  compute_curvature  : 平均曲率（ラプラシアン）を計算
  compute_shc        : SHC = 曲率の局所標準偏差（FOP用）
  fill_depressions   : 閉じた窪地・平らな並びを埋める（沢地形の集水用）
  d8_flow_direction  : D8流向コードを返す
  flow_accumulation  : 上流集水セル数を累積（D8）
  mfd_proportions    : MFD（多方向）の分配率 (rows,cols,8) を返す
  dinf_proportions   : D∞（Tarboton）の分配率 (rows,cols,8) を返す
  multi_flow_accumulation : 分配率から上流集水を累積（MFD/D∞ 共通）
  compute_twi        : TWI = ln(A / tan(β))
  stability_fs       : 無限斜面安定解析（FS）
  rational_flow      : 合理式による流量推測 [m³/s]
  cum_travel_time_to_outlet : 各セル→出口の累積移動時間（時間‐面積法の基準）
  triangular_hyetograph     : 三角形の設計ハイエトグラフ
  time_area_flow_metrics    : 時間‐面積法/Clark 単位図法による負荷3指標
"""
import numpy as np

# セルごとの Python ループで progress_cb を呼ぶ間隔（セル数）。
# 一番重い MFD の累積（約8µs/セル）でも 0.15秒ほどに1回になる。
_PROGRESS_EVERY = 16384

FLOW_MODEL_VERSION = "time-area-clark-d8-canopy-3"
FLOW_ROUTING_OPTIONS = {"clark_k": 0.75, "n_time": 24}
# 流量負荷の前に DEM の高さの刻み（例：0.1 m 刻み）でできた同じ高さの平らな並びを
# ほどく丸め。元の高さから ±half_band_m を超えないようにならすので、地形は実質
# 変えない（閉じた窪地は残る）。
FLOW_DEM_SMOOTHING = {"half_band_m": 0.0001, "sigma": 1.0, "iterations": 40}


def smooth_quantization(dem, half_band_m=0.0001, sigma=1.0, iterations=40):
    """DEM を元の高さ ±half_band_m の範囲だけでならす（流量負荷用）。

    ガウスでならしては元の高さ ±half_band_m に収める、を iterations 回くり返す。
    同じ高さが並んだ平らな所に、隣との微小な高さの差ができ、D8 の流れが途切れ
    にくくなる。NaN（NoData）はそのまま。scipy が無ければ None を返す（呼び出し
    側は元の DEM を使う）。
    """
    try:
        from scipy import ndimage
    except ImportError:
        return None
    valid = np.isfinite(dem)
    lo, hi = dem - half_band_m, dem + half_band_m
    weight = ndimage.gaussian_filter(valid.astype("f8"), sigma, mode="nearest")
    z = np.asarray(dem, dtype="f8").copy()
    with np.errstate(invalid="ignore", divide="ignore"):
        for _ in range(iterations):
            num = ndimage.gaussian_filter(np.where(valid, z, 0.0), sigma, mode="nearest")
            z = np.clip(num / weight, lo, hi)
    z[~valid] = np.nan
    return z.astype(dem.dtype, copy=False)


FLOW_CANOPY_COEFFICIENTS = {
    "c_forest": 0.15, "c_bare": 0.55,
    "v_forest": 0.30, "v_bare": 0.60,
    "cs_forest": 10.0, "cs_bare": 3.0,
}


def _sub_progress(progress_cb, lo, hi):
    """progress_cb の 0..1 を lo..hi に割り当てた callback を返す（None は None）。"""
    if progress_cb is None:
        return None
    return lambda frac: progress_cb(lo + (hi - lo) * frac)


def compute_slope_deg(dem, cell_size):
    """Horn法で傾斜角（度）を計算"""
    pad = np.pad(dem, 1, mode="edge")
    dzdx = (pad[1:-1, 2:] - pad[1:-1, :-2]) / (2.0 * cell_size)
    dzdy = (pad[2:, 1:-1] - pad[:-2, 1:-1]) / (2.0 * cell_size)
    slope_rad = np.arctan(np.sqrt(dzdx ** 2 + dzdy ** 2))
    result = np.degrees(slope_rad)
    result[np.isnan(dem)] = np.nan
    return result


def compute_hillshade(dem, cell_size, azimuth=315.0, altitude=45.0):
    """
    陰影起伏（Hillshade）を計算する。0-255の輝度値を返す。

    背景地形の表示用（terrain背景レイヤ）。既定は光源方位315°・高度45°
    （地図表現で一般的な左上光源）。行方向（軸0）は南向きに増加する
    ラスタ配列を前提とする（QGIS/GDALの標準的な読み込み順）。
    """
    x, y = np.gradient(dem, cell_size)
    slope = np.pi / 2.0 - np.arctan(np.sqrt(x ** 2 + y ** 2))
    aspect = np.arctan2(-x, y)
    az_rad = np.radians(360.0 - azimuth)
    alt_rad = np.radians(altitude)
    shaded = (
        np.sin(alt_rad) * np.sin(slope)
        + np.cos(alt_rad) * np.cos(slope) * np.cos((az_rad - np.pi / 2.0) - aspect)
    )
    result = np.clip((shaded + 1.0) / 2.0, 0.0, 1.0) * 255.0
    result[np.isnan(dem)] = np.nan
    return result.astype(np.float32)


def compute_curvature(dem, cell_size):
    """
    平均曲率（ラプラシアン近似）を計算する。
    正値=凸地形（尾根）、負値=凹地形（谷）。
    """
    pad = np.pad(dem, 1, mode="edge")
    r = (pad[1:-1, 2:] - 2.0 * dem + pad[1:-1, :-2]) / (cell_size ** 2)  # d²z/dx²
    t = (pad[2:, 1:-1] - 2.0 * dem + pad[:-2, 1:-1]) / (cell_size ** 2)  # d²z/dy²
    curv = -(r + t)
    curv[np.isnan(dem)] = np.nan
    return curv


def compute_shc(dem, cell_size, window=5):
    """
    SHC（Surface Height Complexity）: 曲率の局所標準偏差。

    もりぞんの災害リスク軸「地形の複雑さ」に相当する指標。
    FOLでは可視化レイヤとしては使用せず、FOP のゾーニング計算用に
    ラスタとして出力する。

    window : 標準偏差を計算するウィンドウサイズ（奇数推奨）。デフォルト=5

    ウィンドウ内の有効セル数・和・二乗和を uniform_filter で求め、
    std = sqrt(E[x²] − E[x]²) で計算する。以前の generic_filter（セルごとに
    Python 関数を呼ぶ）と同じ値になり（有効セルが1以下なら 0、端は nearest）、
    桁違いに速い（100万セルで 8秒 → 0.05秒）。
    """
    from scipy.ndimage import uniform_filter

    curv = compute_curvature(dem, cell_size)
    valid = ~np.isnan(curv)
    z = np.where(valid, curv, 0.0)
    k = float(window * window)
    cnt = uniform_filter(valid.astype(np.float64), size=window, mode="nearest") * k
    s1 = uniform_filter(z, size=window, mode="nearest") * k
    s2 = uniform_filter(z * z, size=window, mode="nearest") * k
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = s1 / cnt
        var = np.maximum(s2 / cnt - mean * mean, 0.0)
    shc = np.where(cnt > 1.5, np.sqrt(var), 0.0)
    shc[np.isnan(dem)] = np.nan
    return shc.astype(np.float32)


# 窪地を埋めたところ・平らな並びに付ける、わずかな上り（m）。水が流れ続けるように。
FILL_FLAT_RISE = 1e-4


def fill_depressions(dem, progress_cb=None):
    """閉じた窪地と平らな並びを埋めた DEM を返す（沢地形の集水用。NaN は NaN のまま）。

    Quick Landscape Analysis Explorer の terrain/valley_flow.py（同じ作者）と同じ
    方法：データの縁から内へ、低いセルから順に取り（priority flood、Barnes et al.
    2014）、周りより低い・同じ高さのセルは FILL_FLAT_RISE だけ高くして埋める。
    どのセルからも縁まで下りが続くので、D8 でも流れが途中で止まらない。
    計算は float64（float32 では 1e-4 m の差が高い標高で消えるため）。
    """
    import heapq
    rows, cols = dem.shape
    z = np.where(np.isfinite(dem), dem, np.nan).astype(np.float64)
    filled = z.ravel().copy()
    valid = np.isfinite(filled)
    done = ~valid
    # データの縁：グリッドの端と、NaN の隣のセル
    pad = np.pad(~valid.reshape(rows, cols), 1, constant_values=True)
    edge = valid.reshape(rows, cols) & (
        pad[:-2, 1:-1] | pad[2:, 1:-1] | pad[1:-1, :-2] | pad[1:-1, 2:]
        | pad[:-2, :-2] | pad[:-2, 2:] | pad[2:, :-2] | pad[2:, 2:]
    )
    start = np.flatnonzero(edge.ravel())
    heap = list(zip(filled[start].tolist(), start.tolist()))
    heapq.heapify(heap)
    done[start] = True
    offsets = (-cols - 1, -cols, -cols + 1, -1, 1, cols - 1, cols, cols + 1)
    col_steps = (-1, 0, 1, -1, 1, -1, 0, 1)
    pop, push = heapq.heappop, heapq.heappush
    values = filled.tolist()
    done_list = done.tolist()
    total = len(values)
    n_valid = int(valid.sum()) or 1
    count = 0
    while heap:
        level, cell = pop(heap)
        count += 1
        if progress_cb is not None and not count % _PROGRESS_EVERY:
            progress_cb(count / n_valid)
        column = cell % cols
        for offset, step in zip(offsets, col_steps):
            other = cell + offset
            if other < 0 or other >= total:
                continue
            if not 0 <= column + step < cols:
                continue
            if done_list[other]:
                continue
            done_list[other] = True
            height = values[other]
            if height <= level:
                height = level + FILL_FLAT_RISE
                values[other] = height
            push(heap, (height, other))
    out = np.array(values, dtype=np.float64).reshape(rows, cols)
    out[~valid.reshape(rows, cols)] = np.nan
    if progress_cb is not None:
        progress_cb(1.0)
    return out


def d8_flow_direction(dem):
    """
    D8流向: E=1,SE=2,S=4,SW=8,W=16,NW=32,N=64,NE=128
    最急降下方向を返す。平坦/ピット/NoData=0。
    """
    rows, cols = dem.shape
    # (dr, dc, code, 距離係数)
    NEIGHBORS = [
        (-1, -1, 32, 1.4142), (-1, 0, 64, 1.0), (-1, 1, 128, 1.4142),
        (0, -1, 16, 1.0),                          (0, 1,   1, 1.0),
        (1, -1,   8, 1.4142),  (1, 0,  4, 1.0),  (1, 1,   2, 1.4142),
    ]
    flow_dir = np.zeros((rows, cols), dtype=np.int16)
    max_slope = np.full((rows, cols), -np.inf)
    pad = np.pad(dem, 1, constant_values=np.nan)
    center = pad[1:-1, 1:-1]
    valid = ~np.isnan(center)

    for dr, dc, code, dist in NEIGHBORS:
        nb = pad[1 + dr: rows + 1 + dr, 1 + dc: cols + 1 + dc]
        slope = (center - nb) / dist
        nb_valid = ~np.isnan(nb)
        mask = valid & nb_valid & (slope > max_slope)
        flow_dir[mask] = code
        max_slope[mask] = slope[mask]

    # 平坦（max_slope==0）またはピット（max_slope<0）は流向なし=0
    flow_dir[valid & (max_slope <= 0)] = 0

    return flow_dir


def flow_accumulation(dem, flow_dir, weight=None, progress_cb=None):
    """D8流向から上流集水セル数（または重み和）を累積（標高降順に処理）

    weight: None の場合は各セル=1（通常の集水セル数）。
            2D配列を渡すと各セルの値を重みとして上流側に累積する。
            上流加重平均 = flow_accumulation(weight) / flow_accumulation()
    progress_cb : callable(frac) 省略可。0..1 の進捗を返す。
    """
    rows, cols = dem.shape
    accum = (np.ones((rows, cols), dtype=np.float64)
             if weight is None
             else weight.astype(np.float64).copy())
    DIR_OFFSET = {
        1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
        16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1),
    }
    valid_mask = ~np.isnan(dem)
    r_arr, c_arr = np.where(valid_mask)
    elev_arr = dem[r_arr, c_arr]
    order = np.argsort(-elev_arr)  # 高い順
    n = order.size

    for i, idx in enumerate(order):
        if progress_cb is not None and not i % _PROGRESS_EVERY:
            progress_cb(i / n)
        r, c = int(r_arr[idx]), int(c_arr[idx])
        d = int(flow_dir[r, c])
        if d in DIR_OFFSET:
            dr, dc = DIR_OFFSET[d]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid_mask[nr, nc]:
                accum[nr, nc] += accum[r, c]

    if progress_cb is not None:
        progress_cb(1.0)
    return accum


# 8近傍の順序（multi-flow 分配率 prop の第3軸インデックス → (dr, dc)）
_NB8 = [(-1, -1), (-1, 0), (-1, 1),
        (0, -1),           (0, 1),
        (1, -1),  (1, 0),  (1, 1)]


def mfd_proportions(dem, cell_size, p=1.1):
    """MFD（Freeman/Holmgren 多方向流）の分配率を返す。

    各セルの流量を「下り勾配のすべての隣接セル」へ勾配の p 乗に比例して
    分配する。戻り値: shape (rows, cols, 8) の float32。第3軸は _NB8 の順。
    分配先が無い（周囲がすべて同高以上）セルは全成分 0（シンク）。

    p : 分配の集中度。Freeman(1991) は 1.1。大きいほど D8 に近づく。
    """
    rows, cols = dem.shape
    pad = np.pad(dem, 1, constant_values=np.nan)
    e0 = pad[1:-1, 1:-1]
    prop = np.zeros((rows, cols, 8), dtype=np.float64)
    for k, (dr, dc) in enumerate(_NB8):
        nb = pad[1 + dr: rows + 1 + dr, 1 + dc: cols + 1 + dc]
        dist = cell_size * (1.4142135623730951 if dr != 0 and dc != 0 else 1.0)
        s = (e0 - nb) / dist
        s = np.where(np.isnan(nb), 0.0, np.maximum(s, 0.0))
        prop[:, :, k] = s ** p
    total = prop.sum(axis=2)
    nz = total > 0
    prop[nz] /= total[nz][:, None]
    prop[np.isnan(e0)] = 0.0
    return prop.astype(np.float32)


def dinf_proportions(dem, cell_size):
    """D∞（Tarboton 1997）の分配率を返す。

    各セル周囲の8つの三角facetから最急流下方向（連続角）を求め、その角度を
    挟む隣接2セルへ角度比で分配する。戻り値: shape (rows, cols, 8) float32。
    第3軸は _NB8 の順。流下先が無いセルは全成分 0。
    """
    rows, cols = dem.shape
    pad = np.pad(dem, 1, constant_values=np.nan)
    e0 = pad[1:-1, 1:-1]
    diag = cell_size * 1.4142135623730951
    ang_f = np.pi / 4.0
    # facet = (cardinal 隣接オフセット, diagonal 隣接オフセット)
    FACETS = [
        ((0, 1), (-1, 1)),  ((-1, 0), (-1, 1)),  ((-1, 0), (-1, -1)), ((0, -1), (-1, -1)),
        ((0, -1), (1, -1)), ((1, 0), (1, -1)),   ((1, 0), (1, 1)),    ((0, 1), (1, 1)),
    ]
    idx_of = {off: i for i, off in enumerate(_NB8)}

    best_s = np.full((rows, cols), -np.inf)
    best_r = np.zeros((rows, cols))
    best_card = np.full((rows, cols), -1, dtype=np.int64)
    best_diag = np.full((rows, cols), -1, dtype=np.int64)

    for (cr, cc), (gr, gc) in FACETS:
        e1 = pad[1 + cr: rows + 1 + cr, 1 + cc: cols + 1 + cc]  # cardinal
        e2 = pad[1 + gr: rows + 1 + gr, 1 + gc: cols + 1 + gc]  # diagonal
        s1 = (e0 - e1) / cell_size
        s2 = (e1 - e2) / cell_size
        r = np.arctan2(s2, s1)
        s = np.hypot(s1, s2)
        # 角度を [0, π/4] に拘束（範囲外は端の純方向勾配に丸める）
        neg = r < 0
        r = np.where(neg, 0.0, r)
        s = np.where(neg, s1, s)
        big = r > ang_f
        r = np.where(big, ang_f, r)
        s = np.where(big, (e0 - e2) / diag, s)

        take = (~np.isnan(e1)) & (~np.isnan(e2)) & (s > 0) & (s > best_s)
        best_s = np.where(take, s, best_s)
        best_r = np.where(take, r, best_r)
        best_card = np.where(take, idx_of[(cr, cc)], best_card)
        best_diag = np.where(take, idx_of[(gr, gc)], best_diag)

    prop = np.zeros((rows, cols, 8), dtype=np.float64)
    has = best_card >= 0
    rr, ccc = np.where(has)
    frac_d = best_r[rr, ccc] / ang_f          # diagonal 側へ回す割合
    prop[rr, ccc, best_card[rr, ccc]] = 1.0 - frac_d
    prop[rr, ccc, best_diag[rr, ccc]] = frac_d
    prop[np.isnan(e0)] = 0.0
    return prop.astype(np.float32)


def multi_flow_accumulation(dem, prop, weight=None, progress_cb=None):
    """multi-flow 分配率 prop から上流集水を累積する（標高降順に処理）。

    prop   : mfd_proportions / dinf_proportions の戻り値 (rows,cols,8)。
    weight : None=各セル 1（集水セル数相当）。2D配列で重み付き累積。
             上流加重平均 = multi_flow_accumulation(weight) / multi_flow_accumulation()
    progress_cb : callable(frac) 省略可。0..1 の進捗を返す。
    """
    rows, cols = dem.shape
    accum = (np.ones((rows, cols), dtype=np.float64)
             if weight is None
             else weight.astype(np.float64).copy())
    valid = ~np.isnan(dem)
    r_arr, c_arr = np.where(valid)
    order = np.argsort(-dem[r_arr, c_arr])  # 高い順
    n = order.size
    for i, idx in enumerate(order):
        if progress_cb is not None and not i % _PROGRESS_EVERY:
            progress_cb(i / n)
        r, c = int(r_arr[idx]), int(c_arr[idx])
        base = accum[r, c]
        for k, (dr, dc) in enumerate(_NB8):
            pk = prop[r, c, k]
            if pk > 0.0:
                nr, nc = r + dr, c + dc
                if 0 <= nr < rows and 0 <= nc < cols and valid[nr, nc]:
                    accum[nr, nc] += base * pk
    if progress_cb is not None:
        progress_cb(1.0)
    return accum


def compute_twi(accum, slope_deg, cell_size):
    """
    TWI = ln(A / tan(β))
    A: 上流集水面積[m²], β: 傾斜[rad]
    """
    area = accum * cell_size * cell_size
    slope_rad = np.radians(np.maximum(slope_deg, 0.1))  # ゼロ除算防止
    twi = np.log(area / np.tan(slope_rad))
    twi[np.isnan(slope_deg)] = np.nan
    return twi


def stability_fs(slope_deg, phi_deg=30.0, c_kpa=3.0, z_m=0.5,
                 m=0.5, gamma_s=18.0, gamma_w=9.81):
    """
    無限斜面安定解析
    FS = (c' + (γs - m*γw)*z*cos²θ*tanφ') / (γs*z*sinθ*cosθ)

    slope_deg : 傾斜[度]
    phi_deg   : 内部摩擦角φ'[度]  default=30
    c_kpa     : 粘着力c'[kPa]     default=3
    z_m       : 土壌深度[m]        default=0.5
    m         : 飽和率(0-1)        default=0.5
    gamma_s   : 土壌単位重量[kN/m³] default=18.0
    gamma_w   : 水単位重量[kN/m³]   default=9.81
    戻り値     : FS ラスタ（FS<1.0=不安定, <1.5=要注意）
    """
    theta = np.radians(slope_deg)
    phi = np.radians(phi_deg)
    cos2 = np.cos(theta) ** 2
    sincos = np.sin(theta) * np.cos(theta)

    resistance = c_kpa + (gamma_s - m * gamma_w) * z_m * cos2 * np.tan(phi)
    driving = gamma_s * z_m * sincos

    # 平坦（driving≈0）は FS=10.0。0 で割るセルは計算しない（警告を出さない）
    fs = np.full_like(driving, 10.0)
    np.divide(resistance, driving, out=fs, where=driving > 1e-6)
    fs = np.where(np.isnan(slope_deg), np.nan, fs)
    return fs


def rational_flow(accum, cell_size, rainfall_mmh=50.0, runoff_coef=0.8):
    """
    合理式: Q = (1/360) * C * r * A  [m³/s]
    accum        : 上流集水セル数
    cell_size    : セルサイズ[m]
    rainfall_mmh : 降雨強度[mm/h]
    runoff_coef  : 流出係数C (0-1)
    """
    area_ha = (accum * cell_size * cell_size) / 10000.0
    Q = (1.0 / 360.0) * runoff_coef * rainfall_mmh * area_ha
    return Q


def rational_flow_3metrics(accum, cell_size,
                           i_peak_mmh=50.0, runoff_coef=0.8,
                           total_mm=100.0, duration_h=6.0):
    """
    合理式ベース流量の3指標

    Q_peak  [m³/s] = (1/360) * C * i_peak * A_ha
    Q_mean  [m³/s] = (1/360) * C * (total_mm / duration_h) * A_ha
    V_total [m³]   = Q_mean * duration_h * 3600

    i_peak_mmh  : 最大降雨強度 [mm/h]
    runoff_coef : 流出係数 C (0–1)
    total_mm    : 期間総降水量 [mm]
    duration_h  : 降雨継続時間 [h]

    戻り値: (Q_peak, Q_mean, V_total) の tuple（いずれも numpy 配列）
    """
    area_ha = (accum * cell_size * cell_size) / 10000.0
    Q_peak = (1.0 / 360.0) * runoff_coef * i_peak_mmh * area_ha
    i_mean_mmh = total_mm / max(duration_h, 0.1)
    Q_mean = (1.0 / 360.0) * runoff_coef * i_mean_mmh * area_ha
    V_total = Q_mean * duration_h * 3600.0
    return Q_peak, Q_mean, V_total


def compute_travel_time(dem, flow_dir, cell_size,
                        velocity_coef=0.3, slope_exp=0.5):
    """
    各セルの局所到達時間 local_tt [hours] を計算する。

    velocity = v_coef × max(tan(slope), 0.001)^slope_exp  [m/s]
    local_tt = 移動距離 / velocity / 3600               [h]
      移動距離: 斜め方向は cell_size×√2、直交方向は cell_size

    velocity_coef : 速度係数 [m/s]（林地標準≈0.3）
    slope_exp     : 傾斜の指数（0.5 が標準 Manning 則）
    """
    pad = np.pad(dem, 1, mode="edge")
    dzdx = (pad[1:-1, 2:] - pad[1:-1, :-2]) / (2.0 * cell_size)
    dzdy = (pad[2:, 1:-1] - pad[:-2, 1:-1]) / (2.0 * cell_size)
    tan_slope = np.maximum(np.sqrt(dzdx ** 2 + dzdy ** 2), 0.001)

    velocity = velocity_coef * tan_slope ** slope_exp  # m/s

    # 対角方向は √2 倍の距離
    DIAG = {2, 8, 32, 128}
    dist = np.where(np.isin(flow_dir, list(DIAG)),
                    cell_size * 1.4142, cell_size).astype(np.float64)

    local_tt = dist / velocity / 3600.0  # hours
    local_tt[np.isnan(dem)] = np.nan
    return local_tt


def compute_tc(dem, flow_dir, local_tt, progress_cb=None):
    """
    各セルの流達時間 Tc [hours] を計算する。

    Tc[C] = 最も遠い上流セルから C に到達するまでの最大移動時間。

    アルゴリズム:
      1. 出口から headwater への累積到達時間 cum_tt を計算
         （標高昇順 = 出口優先で処理し、 cum_tt[C] = local_tt[C] + cum_tt[下流]）
      2. 最大累積時間 max_cum_tt を headwater から出口方向に伝播
         （標高降順で max_cum_tt[下流] = max(max_cum_tt[下流], max_cum_tt[上流])）
      3. Tc[C] = max_cum_tt[C] - cum_tt[C]

    progress_cb : callable(frac) 省略可。0..1 の進捗を返す（Step 1・2 で半分ずつ）。
    """
    rows, cols = dem.shape
    DIR_OFFSET = {
        1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
        16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1),
    }
    valid = ~np.isnan(dem)
    r_arr, c_arr = np.where(valid)
    elev = dem[r_arr, c_arr]
    n = elev.size

    # --- Step 1: cum_tt_to_outlet（標高昇順 = 出口→ headwater） ---
    cum_tt = np.where(valid, local_tt, 0.0)
    for i, idx in enumerate(np.argsort(elev)):          # 低い順
        if progress_cb is not None and not i % _PROGRESS_EVERY:
            progress_cb(0.5 * i / n)
        r, c = int(r_arr[idx]), int(c_arr[idx])
        d = int(flow_dir[r, c])
        if d in DIR_OFFSET:
            dr, dc = DIR_OFFSET[d]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid[nr, nc]:
                cum_tt[r, c] = local_tt[r, c] + cum_tt[nr, nc]

    # --- Step 2: max_cum_tt（標高降順 = headwater→出口へ伝播） ---
    max_cum_tt = cum_tt.copy()
    for i, idx in enumerate(np.argsort(-elev)):         # 高い順
        if progress_cb is not None and not i % _PROGRESS_EVERY:
            progress_cb(0.5 + 0.5 * i / n)
        r, c = int(r_arr[idx]), int(c_arr[idx])
        d = int(flow_dir[r, c])
        if d in DIR_OFFSET:
            dr, dc = DIR_OFFSET[d]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid[nr, nc]:
                if max_cum_tt[r, c] > max_cum_tt[nr, nc]:
                    max_cum_tt[nr, nc] = max_cum_tt[r, c]

    # --- Step 3: Tc = max upstream cum_tt − own cum_tt ---
    tc = max_cum_tt - cum_tt
    tc[~valid] = np.nan
    if progress_cb is not None:
        progress_cb(1.0)
    return tc


def flow_routing_3metrics(accum, tc, cell_size, duration_h,
                          i_peak_mmh=50.0, runoff_coef=0.8,
                          total_mm=100.0):
    """
    [DEPRECATED] time_area_flow_metrics() に置換。回帰比較用に保持。

    到達時間（Tc）を用いた修正合理式による流量3指標。

    有効集水面積 A_eff = A_total × min(1, duration_h / Tc)
      ・Tc < duration_h の小流域: A_eff ≈ A_total（全域から寄与）
      ・Tc > duration_h の大流域: A_eff < A_total（遠方は未到達）

    Q_routed_peak [m³/s] = (1/360) × C × i_peak × A_eff_ha
    Q_routed_mean [m³/s] = (1/360) × C × i_mean × A_eff_ha
    V_routed_total [m³]  = Q_routed_mean × duration_h × 3600

    計算根拠: 修正合理式（modified rational method）
      参考: 土地改良事業設計指針「排水」ほか

    戻り値: (Q_peak, Q_mean, V_total, tc) の tuple
    """
    eps = 1e-6
    tc_safe = np.where(np.isnan(tc), eps, np.maximum(tc, eps))

    # 有効集水面積比（短時間降雨では遠方集水域の寄与を抑制）
    eff_ratio = np.minimum(1.0, duration_h / tc_safe)

    area_ha = (accum * cell_size * cell_size) / 10000.0
    area_eff_ha = area_ha * eff_ratio

    Q_peak = (1.0 / 360.0) * runoff_coef * i_peak_mmh * area_eff_ha
    i_mean = total_mm / max(duration_h, 0.1)
    Q_mean = (1.0 / 360.0) * runoff_coef * i_mean * area_eff_ha
    V_total = Q_mean * duration_h * 3600.0
    return Q_peak, Q_mean, V_total


# ── 時間‐面積法（Clark 単位図法） ─────────────────────────────────────────
#   参考: Clark, C.O. (1945) Storage and the unit hydrograph. Trans. ASCE 110.
#         Chow, Maidment & Mays (1988) Applied Hydrology, §7–8.
#         USDA NRCS National Engineering Handbook, Part 630 (Hydrology).
#   適用範囲: 線形・時間不変系、地表流主体の小〜中流域（目安 〜数 km²）、
#             単一設計ハイエトグラフ、D8 単一流向。指針であって厳密解ではない。

def cum_travel_time_to_outlet(dem, flow_dir, local_tt, progress_cb=None):
    """各セルから下流の領域出口までの累積移動時間 [h]。

    compute_tc の Step 1 と同一。時間‐面積法の等到達時間（isochrone）基準
    に使う。点 p の上流セル x の p への到達時間は
    cum_tt[x] - cum_tt[p]（両者の差＝x→p 区間）で得られる。
    """
    rows, cols = dem.shape
    DIR_OFFSET = {
        1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
        16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1),
    }
    valid = ~np.isnan(dem)
    r_arr, c_arr = np.where(valid)
    elev = dem[r_arr, c_arr]
    cum_tt = np.where(valid, local_tt, 0.0).astype(np.float64)
    n = elev.size
    for i, idx in enumerate(np.argsort(elev)):          # 低い順（出口 → headwater）
        if progress_cb is not None and not i % _PROGRESS_EVERY:
            progress_cb(i / n)
        r, c = int(r_arr[idx]), int(c_arr[idx])
        d = int(flow_dir[r, c])
        if d in DIR_OFFSET:
            dr, dc = DIR_OFFSET[d]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid[nr, nc]:
                cum_tt[r, c] = local_tt[r, c] + cum_tt[nr, nc]
    cum_tt[~valid] = np.nan
    if progress_cb is not None:
        progress_cb(1.0)
    return cum_tt


def triangular_hyetograph(total_mm, duration_h, i_peak_mmh, peak_frac=0.4,
                          n_sub=60, tail_mmh=1.0):
    """三角形（＋下限裾）の設計ハイエトグラフ。

    高さ i_peak・面積 total_mm の三角形を作る（底辺 = 2·total/i_peak）。
    底辺が duration_h を超える場合（i_peak < 2·平均強度）は底辺 = duration_h
    に詰め、実効ピークを 2·total/duration に上げる（総量を継続時間内に収める
    ため。平均強度の2倍に満たない i_peak は指定どおりにならない）。
    山の位置は底辺の peak_frac（既定 0.4）。

    底辺が duration_h より短い（i_peak > 2·平均）ときは、三角形の後ろの
    区間 [base, duration_h] を 0 でなく tail_mmh [mm/h] で埋め、そのぶんの
    体積を三角形から差し引いて総量を total_mm に保つ。tail_mmh が平均強度
    以上になる軽い降雨では裾を付けず従来どおり 0。既定 1.0 は i_peak 入力
    の下限に一致（モデルが認める最小の降雨強度）。

    戻り値: (edges, intensity) — intensity[k] は [edges[k], edges[k+1]) の
            平均強度 [mm/h]。edges は [0, duration_h] を n_sub 分割。
    """
    dur = max(float(duration_h), 1e-3)
    tot = max(float(total_mm), 0.0)
    i_mean = tot / dur
    ipk = max(float(i_peak_mmh), 1e-6)
    base = min(dur, 2.0 * tot / ipk) if ipk > 0 else dur
    base = max(base, 1e-3)
    ipk_eff = 2.0 * tot / base                      # 面積 = tot を保証
    if ipk_eff < i_mean:                            # 念のため（数値誤差）
        ipk_eff = 2.0 * i_mean
        base = min(dur, 2.0 * tot / max(ipk_eff, 1e-9))

    # 三角形が duration の途中で終わるとき、末尾 [base, dur] を 0 でなく
    # 下限裾 i_tail で埋める。体積補正:
    #   0.5·base·ipk_eff + i_tail·(dur − base) = tot  を base について解く。
    # i_tail が平均強度以上（裾だけで総量超過）になる軽雨では裾なし。
    i_tail = 0.0
    tail_req = max(float(tail_mmh), 0.0)
    if base < dur - 1e-9 and 0.0 < tail_req < i_mean:
        denom = 0.5 * ipk_eff - tail_req
        if denom > 1e-9:
            base_t = (tot - tail_req * dur) / denom
            if 1e-3 < base_t < dur:
                base = base_t
                i_tail = tail_req

    tp = peak_frac * base
    edges = np.linspace(0.0, dur, n_sub + 1)
    ctr = 0.5 * (edges[:-1] + edges[1:])
    up = ipk_eff * (ctr / max(tp, 1e-9))
    down = ipk_eff * (1.0 - (ctr - tp) / max(base - tp, 1e-9))
    inten = np.where(ctr <= tp, up, down)
    inten = np.where(ctr <= base, inten, i_tail)
    inten = np.clip(inten, 0.0, None)
    return edges, inten.astype(np.float64)


def _downstream_order(dem):
    """標高降順のセル座標列（累積処理用）を1回だけ作る。"""
    valid = ~np.isnan(dem)
    r_arr, c_arr = np.where(valid)
    order = np.argsort(-dem[r_arr, c_arr])
    return r_arr[order], c_arr[order]


def _accumulate_downstream(rc_r, rc_c, flow_dir, weight, shape,
                           progress_cb=None):
    """事前ソート済み座標列で D8 下流累積（weight は 2D）。"""
    rows, cols = shape
    accum = weight.astype(np.float64).copy()
    DIR_OFFSET = {
        1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
        16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1),
    }
    n = rc_r.size
    for k in range(n):
        if progress_cb is not None and not k % _PROGRESS_EVERY:
            progress_cb(k / n)
        r, c = int(rc_r[k]), int(rc_c[k])
        d = int(flow_dir[r, c])
        if d in DIR_OFFSET:
            dr, dc = DIR_OFFSET[d]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and not np.isnan(accum[nr, nc]):
                accum[nr, nc] += accum[r, c]
    if progress_cb is not None:
        progress_cb(1.0)
    return accum


def _accumulate_downstream_multi(rc_r, rc_c, flow_dir, wstack, valid,
                                 progress_cb=None):
    """weight スタック (rows,cols,M) を D8 下流累積（1回のセルループで M 本分）。

    valid : 2D bool。無効セルへは伝播させない。
    """
    rows, cols, _ = wstack.shape
    accum = wstack.astype(np.float64).copy()
    DIR_OFFSET = {
        1: (0, 1), 2: (1, 1), 4: (1, 0), 8: (1, -1),
        16: (0, -1), 32: (-1, -1), 64: (-1, 0), 128: (-1, 1),
    }
    n = rc_r.size
    for k in range(n):
        if progress_cb is not None and not k % _PROGRESS_EVERY:
            progress_cb(k / n)
        r, c = int(rc_r[k]), int(rc_c[k])
        d = int(flow_dir[r, c])
        if d in DIR_OFFSET:
            dr, dc = DIR_OFFSET[d]
            nr, nc = r + dr, c + dc
            if 0 <= nr < rows and 0 <= nc < cols and valid[nr, nc]:
                accum[nr, nc, :] += accum[r, c, :]
    if progress_cb is not None:
        progress_cb(1.0)
    return accum


def time_area_flow_metrics(dem, flow_dir, local_tt, tc, cell_size,
                           c_grid=0.8, duration_h=6.0,
                           i_peak_mmh=50.0, total_mm=100.0,
                           clark_k=0.75, n_time=24, progress_cb=None):
    """時間‐面積法（Clark 単位図法）による負荷3指標。

    各セルを流出点とみなし、上流域の等到達時間分布に設計ハイエトグラフを
    畳み込んでハイドログラフ Q(p,t) を構成する。Clark 線形貯留
    R = clark_k·Tc で平滑化してから:
      Peak 負荷 = max_t Q(p,t)                         [m³/s]
      Mean 負荷 = V(p) / ((duration_h + Tc(p))·3600)   [m³/s]
      時間負荷  = Tc（入力をそのまま返す）             [h]
    V(p) は総流出体積 [m³]（C·P_total·A、時間分布に不感）で内部中間値。

    c_grid : スカラー流出係数 or 2D グリッド（DSM 由来）。
    progress_cb : callable(frac) 省略可。0..1 の進捗を返す。
                  内訳の割合は 100万セルでの実測時間に合わせている
                  （累積時間 19% / 重み 12% / 下流累積 31% / 貯留 11% / 体積 27%）。

    戻り値: (q_peak, q_mean, tc)  float32 2D / tc は入力そのまま。
    """
    valid = ~np.isnan(dem)
    cum_tt = cum_travel_time_to_outlet(
        dem, flow_dir, local_tt,
        progress_cb=_sub_progress(progress_cb, 0.0, 0.19))       # [h]
    # 到達時間チェーンで NaN になったセル（nodata 隣接など）は解析対象外。
    amask = (valid & np.isfinite(cum_tt) & np.isfinite(tc)
             & np.isfinite(local_tt))
    cum0 = np.where(amask, cum_tt, 0.0)
    tc_pos = np.where(amask, np.maximum(tc, 0.0), 0.0)

    edges, inten = triangular_hyetograph(total_mm, duration_h, i_peak_mmh)
    n_bins = inten.size
    storm_end = float(edges[-1])

    def intensity_at(hours):
        idx = np.searchsorted(edges, hours, side="right") - 1
        inb = (idx >= 0) & (idx < n_bins)
        return np.where(inb, inten[np.clip(idx, 0, n_bins - 1)], 0.0)

    # 評価時刻 u（cum_tt 基準）。点 p のハイドログラフは
    # u ∈ [cum_tt[p], cum_tt[p] + Tc[p] + storm_end] で非ゼロ。
    if amask.any():
        u_lo = float(cum0[amask].min())
        u_hi = float((cum0 + tc_pos)[amask].max()) + storm_end
        tc_med = float(np.median(tc_pos[amask]))
    else:
        u_lo, u_hi, tc_med = 0.0, storm_end, storm_end
    if u_hi <= u_lo:
        u_hi = u_lo + max(storm_end, 1.0)
    span = u_hi - u_lo
    # 分解能: 波形幅(storm_end)と中央値 Tc の小さい方を ~8 分割、n_time〜2*n_time
    du_target = max(min(storm_end, tc_med if tc_med > 0 else storm_end) / 8.0,
                    span / (2 * n_time), 1e-3)
    n_eval = int(np.clip(round(span / du_target) + 1, n_time, 2 * n_time))
    # 重みスタックのメモリ上限（〜240MB / float64）でステップ数を抑える
    n_cap = max(10, int(3.0e7 / max(dem.size, 1)))
    n_eval = int(min(n_eval, n_cap))
    u = np.linspace(u_lo, u_hi, n_eval)
    du = span / max(n_eval - 1, 1)                               # [h]

    cell_area_m2 = cell_size * cell_size
    mmh_to_ms = 1.0 / (1000.0 * 3600.0)                          # mm/h → m/s

    rc_r, rc_c = _downstream_order(dem)

    # 各 u の局所流出重み w(x, u_m) = C·面積·i(u_m − cum_tt[x])  [m³/s]
    wstack = np.zeros(dem.shape + (n_eval,), dtype=np.float64)
    cfac = c_grid * cell_area_m2 * mmh_to_ms
    for m in range(n_eval):
        i_u = intensity_at(u[m] - cum0)                          # [mm/h]
        wstack[:, :, m] = np.where(amask, cfac * i_u, 0.0)
        if progress_cb is not None:
            progress_cb(0.19 + 0.12 * (m + 1) / n_eval)
    g = _accumulate_downstream_multi(
        rc_r, rc_c, flow_dir, wstack, amask,
        progress_cb=_sub_progress(progress_cb, 0.31, 0.62))
    del wstack

    # Clark 線形貯留（u 軸の離散リザーバ）: R = k·Tc
    R = clark_k * tc_pos                                          # [h]
    alpha = du / (R + du)                                        # per-cell 0..1
    S = np.zeros(dem.shape, dtype=np.float64)
    q_peak = np.zeros(dem.shape, dtype=np.float64)
    for m in range(n_eval):
        S = S + alpha * (np.where(amask, g[:, :, m], 0.0) - S)
        np.maximum(q_peak, S, out=q_peak)
        if progress_cb is not None:
            progress_cb(0.62 + 0.11 * (m + 1) / n_eval)
    del g

    # 総体積 V [m³] = C · (total_mm/1000) · セル面積 を下流累積
    v_w = np.where(amask, c_grid * (total_mm / 1000.0) * cell_area_m2, np.nan)
    V = _accumulate_downstream(
        rc_r, rc_c, flow_dir, v_w, dem.shape,
        progress_cb=_sub_progress(progress_cb, 0.73, 1.0))
    V = np.where(amask, V, 0.0)

    t_base_s = (duration_h + tc_pos) * 3600.0
    q_mean = np.where(t_base_s > 0, V / t_base_s, 0.0)

    # ハイドログラフの最大は平均を必ず上回る（物理的下限）。
    # 離散評価の取りこぼしを埋めるため Mean で床を張る。
    q_peak = np.maximum(q_peak, q_mean)

    q_peak[~amask] = np.nan
    q_mean[~amask] = np.nan
    return q_peak.astype(np.float32), q_mean.astype(np.float32), tc


def cs_to_flow_coefficients(cs_grid,
                            c_forest=0.15, c_bare=0.55,
                            v_forest=0.30, v_bare=0.60,
                            cs_forest=10.0, cs_bare=3.0,
                            fallback_c=0.8, fallback_v=0.3):
    """樹冠高さ（CS = DSM − DEM）から流出係数・流速係数の空間グリッドを生成。

    cs_bare  以下: 伐採地・裸地 → C=c_bare,  v=v_bare
    cs_forest以上: 密林         → C=c_forest, v=v_forest
    中間: 線形補間
    欠損・非有限値: 指定した補完係数

    戻り値: (c_grid, v_grid) — いずれも float32 の 2D 配列
    """
    valid = np.isfinite(cs_grid)
    cs = np.where(valid, cs_grid, cs_bare)
    cs = np.clip(cs, cs_bare, cs_forest)
    t = (cs - cs_bare) / max(cs_forest - cs_bare, 1e-6)   # 0=裸地, 1=密林
    c_grid = (c_bare  + t * (c_forest - c_bare)).astype(np.float32)
    v_grid = (v_bare  + t * (v_forest - v_bare)).astype(np.float32)
    c_grid = np.where(valid, c_grid, fallback_c).astype(np.float32)
    v_grid = np.where(valid, v_grid, fallback_v).astype(np.float32)
    return c_grid, v_grid


def prepare_flow_coefficients(dem, dsm_data=None, runoff_coef=0.8,
                              velocity_coef=0.3):
    """Build the applied coefficients and their coverage record from the same mask."""
    dem_valid = np.isfinite(dem)
    dem_cells = int(np.count_nonzero(dem_valid))
    dsm_cells = 0
    c_local, v_local = float(runoff_coef), float(velocity_coef)
    if dsm_data is not None:
        if dsm_data.shape != dem.shape:
            raise ValueError("DSM must be aligned to the analysis DEM grid")
        cs = dsm_data - dem
        dsm_valid = dem_valid & np.isfinite(dsm_data) & np.isfinite(cs)
        dsm_cells = int(np.count_nonzero(dsm_valid))
        if dsm_cells:
            cs = np.where(dsm_valid, cs, np.nan)
            c_local, v_local = cs_to_flow_coefficients(
                cs, **FLOW_CANOPY_COEFFICIENTS,
                fallback_c=runoff_coef, fallback_v=velocity_coef)
    mode = "manual" if not dsm_cells else (
        "dsm" if dsm_cells == dem_cells else "mixed")
    conditions = {
        "schema_version": 1,
        "model_version": FLOW_MODEL_VERSION,
        "mode": mode,
        "dem_valid_cells": dem_cells,
        "dsm_valid_cells": dsm_cells,
        "fallback_cells": dem_cells - dsm_cells,
        "dsm_coverage": dsm_cells / dem_cells if dem_cells else 0.0,
        "fallback": {"runoff_coef": float(runoff_coef),
                     "velocity_coef": float(velocity_coef)},
        "canopy_coefficients": dict(FLOW_CANOPY_COEFFICIENTS),
        "routing": dict(FLOW_ROUTING_OPTIONS),
    }
    return c_local, v_local, conditions
