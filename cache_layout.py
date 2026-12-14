# -*- coding: utf-8 -*-
"""Where fetched DEM/DSM data is kept in the project's FOL folder, and the
rule for removing it.

出力先（プロジェクトフォルダ/forestry_operations_lite）の取得データは、残す
決まりの違う二つに分けて置く::

    analysis_dem/   解析に使う結合した DEM・DSM（VS・長野DEMは同じ元タイルなら再利用）
        gsi/ terrarium/ vs/ nagano/ netherlands/ france/ new_zealand/
                    … 解析データを削除すると削除する（読み込み中は残す）
    tiles/          使い回すタイル（次の取得でそのまま使う単位）
        vs_dem/<年>/ nagano_sabo_dem/ nagano_rinmu_dem/ nagano_dchm/
                    … 取得するたびに、前回の取得分より古いタイルを削除する
                      （record_fetch。解析データには依存しない）
    vs_lp_ground/   VS の LAS と DSM タイル。書き出した ZIP（WebODM 用）が
                    相対パスで LAS を指すので動かさない。取得のたびに今回
                    使わなかった LAS・DSM を消す（取得側の決まり、ここでは扱わない）

前の版のフォルダ（dem/、vs_lp_grid/、remote_dem/、nagano_*/）は
migrate_legacy_layout で移し、解析の params.json の記録も書き換える。
"""

import json
import os
import shutil

ANALYSIS_DEM = "analysis_dem"
TILES = "tiles"

# 解析に使う DEM・DSM の置き場所（analysis_dem/ の下）
GSI = "gsi"
TERRARIUM = "terrarium"
VS = "vs"
NAGANO = "nagano"
REMOTE_COUNTRY = {
    "ahn": "netherlands",
    "ign_lidarhd": "france",
    "linz": "new_zealand",
}
# 使い回すタイルの置き場所（tiles/ の下）
VS_DEM_TILES = "vs_dem"
NAGANO_SABO_TILES = "nagano_sabo_dem"
NAGANO_RINMU_TILES = "nagano_rinmu_dem"
NAGANO_DCHM_TILES = "nagano_dchm"

# タイルのフォルダごとの取得の記録（今回と前回の2回分）
FETCH_RECORD = ".fetches.json"
_KEPT_FETCHES = 2
MERGE_RECORD_SUFFIX = ".merge.json"

# タイルに付いて一緒に消す・移すファイル
_SIDECAR_SUFFIXES = (".aux.xml", ".sources.json")


def analysis_dem_dir(out_dir, kind):
    return os.path.join(out_dir, ANALYSIS_DEM, kind)


def tiles_dir(out_dir, kind):
    return os.path.join(out_dir, TILES, kind)


def remote_dir(out_dir, prefix):
    """海外の取得元（ファイル名の先頭 ahn_dtm 等）の置き場所。"""
    for start, country in REMOTE_COUNTRY.items():
        if prefix.startswith(start):
            return analysis_dem_dir(out_dir, country)
    return analysis_dem_dir(out_dir, prefix)


# ── 前の版のフォルダからの引っ越し ─────────────────────────────────

def _legacy_moves(out_dir):
    """[(前の場所, 新しい場所)]。前の版のフォルダに残っているものだけ。"""
    moves = []

    def files(folder):
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            return []
        return [(name, os.path.join(folder, name)) for name in names]

    for name, path in files(os.path.join(out_dir, "dem")):
        if os.path.isfile(path):
            kind = TERRARIUM if name.startswith("terrarium") else GSI
            moves.append((path, os.path.join(analysis_dem_dir(out_dir, kind), name)))
    for name, path in files(os.path.join(out_dir, "vs_lp_grid")):
        if os.path.isfile(path):
            moves.append((path, os.path.join(analysis_dem_dir(out_dir, VS), name)))
        elif os.path.isdir(path):
            for tile, tile_path in files(path):
                if os.path.isfile(tile_path):
                    moves.append((tile_path,
                                  os.path.join(tiles_dir(out_dir, VS_DEM_TILES), name, tile)))
    for legacy, kind, merged in (("nagano_sabo_dem", NAGANO_SABO_TILES, "nagano_sabo_"),
                                 ("nagano_rinmu_dem", NAGANO_RINMU_TILES, "nagano_rinmu_"),
                                 ("nagano_dchm", NAGANO_DCHM_TILES, "dchm_")):
        for name, path in files(os.path.join(out_dir, legacy)):
            if not os.path.isfile(path) or name.startswith("."):
                continue
            if name.startswith(merged):
                target = os.path.join(analysis_dem_dir(out_dir, NAGANO), name)
            else:
                target = os.path.join(tiles_dir(out_dir, kind), name)
            moves.append((path, target))
    for name, path in files(os.path.join(out_dir, "nagano_dsm")):
        if os.path.isfile(path):
            moves.append((path, os.path.join(analysis_dem_dir(out_dir, NAGANO), name)))
    for name, path in files(os.path.join(out_dir, "remote_dem")):
        if os.path.isfile(path):
            prefix = name.rsplit("_", 2)[0] if name.count("_") >= 2 else name
            moves.append((path, os.path.join(remote_dir(out_dir, prefix), name)))
    return moves


_LEGACY_DIRS = ("dem", "vs_lp_grid", "nagano_sabo_dem", "nagano_rinmu_dem",
                "nagano_dchm", "nagano_dsm", "remote_dem")


def params_files(out_dir):
    """解析（番号のフォルダ・Named Export）の params.json。"""
    found = []
    for base in (out_dir, os.path.join(out_dir, "archive")):
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            path = os.path.join(base, name, "params.json")
            if os.path.isfile(path):
                found.append(path)
    return found


def _rewrite_paths(value, moved):
    if isinstance(value, dict):
        return {k: _rewrite_paths(v, moved) for k, v in value.items()}
    if isinstance(value, list):
        return [_rewrite_paths(v, moved) for v in value]
    if isinstance(value, str) and value:
        return moved.get(os.path.normpath(value), value)
    return value


def migrate_legacy_layout(out_dir):
    """前の版のフォルダのファイルを新しい置き場所へ移し、params.json を合わせる。

    移せなかったファイル（使用中など）は前の場所に残し、次の機会に移す。
    戻り値: {前の場所（正規化）: 新しい場所}。
    """
    if not out_dir or not any(os.path.isdir(os.path.join(out_dir, d)) for d in _LEGACY_DIRS):
        return {}
    moved = {}
    for source, target in _legacy_moves(out_dir):
        if os.path.exists(target):
            continue
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.move(source, target)
        except OSError:
            continue
        moved[os.path.normpath(source)] = target
    if moved:
        for path in params_files(out_dir):
            try:
                with open(path, encoding="utf-8") as f:
                    params = json.load(f)
            except (OSError, ValueError):
                continue
            rewritten = _rewrite_paths(params, moved)
            if rewritten != params:
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump(rewritten, f, ensure_ascii=False, indent=2)
                except OSError:
                    pass
    # 空になった前のフォルダは消す（中身が残っていれば残す）
    for legacy in _LEGACY_DIRS:
        folder = os.path.join(out_dir, legacy)
        for root, _dirs, _files in sorted(os.walk(folder), reverse=True):
            try:
                os.rmdir(root)
            except OSError:
                pass
    return moved


# ── 削除の決まり ──────────────────────────────────────────────────

def _is_tile(name):
    return name.lower().endswith(".tif") and not name.startswith(".")


def _tile_files(folder):
    """folder の下のタイル（folder からの相対パス、/ 区切り）。"""
    found = set()
    for root, _dirs, names in os.walk(folder):
        for name in names:
            if _is_tile(name):
                rel = os.path.relpath(os.path.join(root, name), folder)
                found.add(rel.replace(os.sep, "/"))
    return found


def _referenced_paths(out_dir):
    """解析データ（params.json）に書かれているパス。前の版ではタイル1枚の取得で
    タイルそのものを解析の DEM にしていたので、そのタイルは削除しない。"""
    found = set()

    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, str) and value:
            found.add(os.path.normpath(value))

    for path in params_files(out_dir):
        try:
            with open(path, encoding="utf-8") as f:
                walk(json.load(f))
        except (OSError, ValueError):
            continue
    return found


def _remove_tile(path):
    removed = 0
    base = path[:-len(".tif")]
    for victim in [path, path + ".aux.xml"] + [base + s for s in _SIDECAR_SUFFIXES]:
        if os.path.exists(victim):
            try:
                os.remove(victim)
                removed += 1
            except OSError:
                pass
    return removed


def record_fetch(folder, used, protect=()):
    """取得1回分のタイルを記録し、前回の取得分より古いタイルを削除する。

    folder : tiles/ の下の取得元のフォルダ（tiles/vs_dem など）
    used   : この取得で使ったタイルのパス
    protect: 削除しないパス（読み込み中の DEM・DSM など）
    記録の無いフォルダ（前の版から移したタイル）は、今あるタイルを前回の取得分とみなす。
    戻り値: 削除したファイルの数。
    """
    if not folder or not os.path.isdir(folder):
        return 0
    record_path = os.path.join(folder, FETCH_RECORD)
    current = sorted({os.path.relpath(p, folder).replace(os.sep, "/") for p in used if p})
    fetches = None
    try:
        with open(record_path, encoding="utf-8") as f:
            fetches = json.load(f).get("fetches")
    except (OSError, ValueError, AttributeError):
        fetches = None
    if not isinstance(fetches, list):
        fetches = [sorted(_tile_files(folder) - set(current))]
    fetches = (fetches + [current])[-_KEPT_FETCHES:]
    try:
        with open(record_path, "w", encoding="utf-8") as f:
            json.dump({"fetches": fetches}, f, ensure_ascii=False, indent=1)
    except OSError:
        return 0  # 記録できなければ何も削除しない

    keep = {name for fetch in fetches for name in fetch}
    out_dir = os.path.dirname(os.path.dirname(os.path.normpath(folder)))
    protected = {os.path.normpath(p) for p in protect if p} | _referenced_paths(out_dir)
    removed = 0
    for name in _tile_files(folder) - keep:
        path = os.path.normpath(os.path.join(folder, name))
        if path not in protected:
            removed += _remove_tile(path)
    return removed


def collect_garbage(out_dir, keep):
    """analysis_dem/ の、keep に無いファイルを削除する。

    keep: 残す DEM・DSM のパス（解析データの記録・読み込み中・書き出し待ち）。
    tiles/ は扱わない（取得のたびに record_fetch で削除する）。
    戻り値: 削除したファイルの数。
    """
    from .analysis_restore import referenced_paths
    keep = {os.path.normpath(p) for p in keep if p} | referenced_paths(out_dir)
    removed = 0
    analysis_root = os.path.join(out_dir, ANALYSIS_DEM)
    for root, _dirs, names in os.walk(analysis_root):
        for name in names:
            path = os.path.normpath(os.path.join(root, name))
            if path in keep or name.startswith("."):
                continue
            # 残す DEM の補助情報と、再利用判定の記録も残す
            if any(name.endswith(suffix) and path[:-len(suffix)] in keep
                   for suffix in (".aux.xml", MERGE_RECORD_SUFFIX)):
                continue
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
    return removed
