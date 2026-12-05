# -*- coding: utf-8 -*-
"""Areas already fetched into the project's FOL folder, for the preview mesh.

DEM・DSM を選んでいないとき、取得したファイルを次の取得で使い回す取得元は、
その範囲を青（DEM）・緑（DSM）で示す（使い回せる範囲）。範囲は覚えておかず、
今のプロジェクトの出力先にあるファイルから毎回作るので、QGIS の再起動・
プラグインのリロード・プロジェクトの切り替えの後も、ファイルの有無と合う。

- VS・長野: タイル1枚ずつ使い回すので、残っているタイルの範囲を合わせたもの。
- 海外: 前のファイルが今の範囲を丸ごと含むときだけ使い回す。ファイルごとの範囲。

国土地理院タイル・Terrarium は毎回取り直すので含めない。ローカルファイルは
取得ではないので含めない。
"""

import glob
import os

# 取得元（DEM/DSM 欄のセンチネル） → (出力先からのファイルの型, 座標系 EPSG)。
# 置き場所の決まりは cache_layout を参照（タイルは tiles/、海外は analysis_dem/）。
# 座標系の付いていない古いタイルもあり得るので、ファイルの座標系ではなく
# 取得元の座標系を使う。
DEM_FILES = {
    "__VS_LP_GRID__": (os.path.join("tiles", "vs_dem", "grid_*", "*.tif"), 6676),
    "__NAGANO_SABO_DEM__": (os.path.join("tiles", "nagano_sabo_dem", "*.tif"), 6676),
    "__NAGANO_RINMU_DEM__": (os.path.join("tiles", "nagano_rinmu_dem", "*.tif"), 6676),
    "__AHN_DTM__": (os.path.join("analysis_dem", "netherlands", "ahn_dtm_*.tif"), 28992),
    "__IGN_LIDARHD_MNT__": (os.path.join("analysis_dem", "france", "ign_lidarhd_mnt_*.tif"), 2154),
    "__LINZ_DEM_1M__": (os.path.join("analysis_dem", "new_zealand", "linz_dem_*.tif"), 2193),
}
# VS の DSM は LAS を使い回し、取得のたびに前回使わなかった LAS・DSM を消す
# ので、残っている <code>_dsm.tif が使い回せる範囲。長野の DSM は DCHM タイル。
DSM_FILES = {
    "__VS_LP_GROUND__": (os.path.join("vs_lp_ground", "*_dsm.tif"), 6676),
    "__NAGANO_SABO_DSM__": (os.path.join("tiles", "nagano_dchm", "*.tif"), 6676),
    "__AHN_DSM__": (os.path.join("analysis_dem", "netherlands", "ahn_dsm_*.tif"), 28992),
    "__IGN_LIDARHD_MNS__": (os.path.join("analysis_dem", "france", "ign_lidarhd_mns_*.tif"), 2154),
}
# DEM の取得元 → 組になる DSM の取得元（DEM だけ選んでいるときに緑で示す）
DSM_FOR_DEM = {
    "__VS_LP_GRID__": "__VS_LP_GROUND__",
    "__NAGANO_SABO_DEM__": "__NAGANO_SABO_DSM__",
    "__AHN_DTM__": "__AHN_DSM__",
    "__IGN_LIDARHD_MNT__": "__IGN_LIDARHD_MNS__",
}

_bbox_cache = {}


def _file_bbox(path):
    """GeoTIFF の範囲 (x0, y0, x1, y1)。読めなければ None。

    先頭の情報（大きさと位置）だけを読む。同じファイルは更新されるまで覚えておく。
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_mtime_ns, stat.st_size)
    if key in _bbox_cache:
        return _bbox_cache[key]
    bbox = None
    try:
        from osgeo import gdal
        dataset = gdal.Open(path)
        if dataset is not None:
            gt = dataset.GetGeoTransform()
            columns, rows = dataset.RasterXSize, dataset.RasterYSize
            dataset = None
            if gt and columns > 0 and rows > 0:
                xs = [gt[0] + c * gt[1] + r * gt[2]
                      for c, r in ((0, 0), (columns, 0), (columns, rows), (0, rows))]
                ys = [gt[3] + c * gt[4] + r * gt[5]
                      for c, r in ((0, 0), (columns, 0), (columns, rows), (0, rows))]
                if min(xs) < max(xs) and min(ys) < max(ys):
                    bbox = (min(xs), min(ys), max(xs), max(ys))
    except Exception:  # nosec B110  読めないファイルは範囲に入れない
        bbox = None
    _bbox_cache[key] = bbox
    return bbox


def fetched_boxes(out_dir, which, sources=None):
    """出力先にある使い回せるファイルの範囲を {EPSG: [(x0, y0, x1, y1), ...]} で。

    which は "dem" か "dsm"。sources を渡すと、その取得元（センチネル）だけ。
    """
    if not out_dir or not os.path.isdir(out_dir):
        return {}
    files = DEM_FILES if which == "dem" else DSM_FILES
    boxes = {}
    for sentinel, (pattern, epsg) in files.items():
        if sources is not None and sentinel not in sources:
            continue
        for path in sorted(glob.glob(os.path.join(out_dir, pattern))):
            if not os.path.isfile(path):
                continue
            bbox = _file_bbox(path)
            if bbox is not None:
                boxes.setdefault(epsg, []).append(bbox)
    return boxes


def fetched_pieces(out_dir, which, sources=None):
    """fetched_boxes を座標系ごとに合わせた [(QgsGeometry, QgsCoordinateReferenceSystem)]。"""
    from qgis.core import QgsCoordinateReferenceSystem, QgsGeometry, QgsRectangle
    pieces = []
    for epsg, boxes in sorted(fetched_boxes(out_dir, which, sources).items()):
        crs = QgsCoordinateReferenceSystem(f"EPSG:{epsg}")
        if not crs.isValid():
            continue
        geometry = QgsGeometry.unaryUnion(
            [QgsGeometry.fromRect(QgsRectangle(*box)) for box in boxes])
        if geometry is not None and not geometry.isEmpty():
            pieces.append((geometry, crs))
    return pieces


def fetched_groups(out_dir, which, sources=None):
    """取得元ごとの使い回せる範囲。[[(QgsGeometry, CRS)], ...]（取得元ごとに一組）。

    取得元ごとに分けて描くので、重なった所（長野の砂防と林務部など）は濃く出て、
    どちらの枠線も消えない。
    """
    files = DEM_FILES if which == "dem" else DSM_FILES
    groups = []
    for sentinel in files:
        if sources is not None and sentinel not in sources:
            continue
        pieces = fetched_pieces(out_dir, which, (sentinel,))
        if pieces:
            groups.append(pieces)
    return groups


def coverage_sources(which, dem_source, dsm_source):
    """いま示す使い回せる範囲の取得元。None はすべて、() は示さない。

    使い回せる範囲は、選んだ取得元についてだけ意味がある。
    - 何も選んでいない: すべての取得元。
    - DEM 側: 選んだ取得元だけ（GSI・Terrarium・ローカルは使い回さないので無し）。
    - DSM 側: DSM を選んでいればその取得元、DEM だけなら組になる DSM の取得元。
    """
    if not dem_source and not dsm_source:
        return None
    if which == "dem":
        return (dem_source,) if dem_source in DEM_FILES else ()
    if dsm_source:
        return (dsm_source,) if dsm_source in DSM_FILES else ()
    paired = DSM_FOR_DEM.get(dem_source)
    return (paired,) if paired else ()
