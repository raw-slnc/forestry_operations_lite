# -*- coding: utf-8 -*-
"""Short names of the DEM sources, shown beside the Design Preview heading.

取得したファイルは、名前の先頭（合わせた DEM）か置き場所（タイル1枚をそのまま
使った古い解析）で取得元が分かる。解析の params.json には DEM のパスが残って
いるので、記録の形を変えずに、前の版で作った解析の取得元も示せる。
"""

# (センチネル, ファイル名の先頭, 置き場所のフォルダ名, 表示名)
_SOURCES = (
    ("__VS_LP_GRID__", "vs_grid_", ("vs_dem", "vs_lp_grid"), "VS LP/Grid"),
    ("__NAGANO_SABO_DEM__", "nagano_sabo_", ("nagano_sabo_dem",), "長野県 砂防課"),
    ("__NAGANO_RINMU_DEM__", "nagano_rinmu_", ("nagano_rinmu_dem",), "長野県 林務部"),
    ("__GSI_DEM1A__", "gsi_dem1a_", (), "GSI DEM1A"),
    ("__GSI_DEM5A__", "gsi_dem5a_", (), "GSI DEM5A"),
    ("__GSI_DEM10B__", "gsi_dem10b_", (), "GSI DEM10B"),
    ("__TERRARIUM_FINE__", "terrarium_fine_", (), "Terrarium (~2m)"),
    ("__TERRARIUM_STD__", "terrarium_std_", (), "Terrarium (~5m)"),
    ("__TERRARIUM_WIDE__", "terrarium_wide_", (), "Terrarium (~10m)"),
    ("__AHN_DTM__", "ahn_dtm_", (), "AHN4 DTM"),
    ("__IGN_LIDARHD_MNT__", "ign_lidarhd_mnt_", (), "IGN LiDAR HD MNT"),
    ("__LINZ_DEM_1M__", "linz_dem_", (), "LINZ DEM"),
)
_FOL_FOLDER = "forestry_operations_lite"


def dem_source_name(value):
    """センチネルか DEM ファイルのパスから表示名を返す。分からなければ ""。

    手元のファイルは取得元が分からないので、DEM の欄と同じくファイル名を返す。
    """
    if not isinstance(value, str) or not value:
        return ""
    parts = value.replace("\\", "/").split("/")
    name = parts[-1]
    # プロジェクトのフォルダ名を取り違えないよう、出力先より下だけを見る
    folders = ()
    if _FOL_FOLDER in parts[:-1]:
        folders = parts[len(parts) - parts[::-1].index(_FOL_FOLDER):-1]
    for sentinel, prefix, places, label in _SOURCES:
        if (value == sentinel or name.startswith(prefix)
                or any(place in folders for place in places)):
            return label
    return "" if value.startswith("__") else name
