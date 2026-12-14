# -*- coding: utf-8 -*-
"""Finds the WebODM Importer ZIP already made from the current DTM/DSM.

同じ内容の ZIP を何度も作らないための照合。二つの方法を使い分ける。

- 記録（zip/.exports.json）: 書き出しに使った DTM・DSM のファイルと ZIP の対応。
  プロジェクトを開き直した後、ファイルを読まずにすぐ分かる。
- 中身: ZIP に入っている DTM・DSM の大きさと CRC を比べる。VS の DSM のように
  取得のたびに別の名前で作り直されるものや、記録の無い前の版の ZIP も分かる。
  ファイルを読むのでワーカーで行う。

記録は管理用なので ZIP の中には入れない。
"""

import json
import os
import re
import tempfile
import zipfile
import zlib

RECORD = ".exports.json"
DTM_ENTRY = "odm_dem/dtm.tif"
DSM_ENTRY = "odm_dem/dsm.tif"
LAS_ENTRY = "las_sources.json"
_CHUNK = 4 * 1024 * 1024


def reserve_zip_path(zip_dir, today):
    """FOL_<today>[_n]-all.zip の書き出し先を作って (path, name) を返す。

    番号は今ある最大の次。空のファイルを先に作って場所を取るので、途中の ZIP が
    消されていても、別の QGIS が同時に書き出しても、ある ZIP には書き込まない。
    """
    os.makedirs(zip_dir, exist_ok=True)
    pattern = re.compile(rf"FOL_{today}(?:_(\d+))?-all\.zip", re.IGNORECASE)
    used = [int(m.group(1) or 1) for m in map(pattern.fullmatch, os.listdir(zip_dir)) if m]
    seq = max(used, default=0) + 1
    while True:
        name = f"FOL_{today}-all.zip" if seq == 1 else f"FOL_{today}_{seq}-all.zip"
        path = os.path.join(zip_dir, name)
        try:
            with open(path, "xb"):
                return path, name
        except FileExistsError:
            seq += 1


def _identity(path):
    """ファイルの名前・大きさ・更新時刻（秒）。無ければ None。"""
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return [os.path.basename(path), stat.st_size, int(stat.st_mtime)]


def _inputs(dtm_path, dsm_path, las_names):
    return {"dtm": _identity(dtm_path), "dsm": _identity(dsm_path), "las": sorted(las_names)}


def _read(zip_dir):
    try:
        with open(os.path.join(zip_dir, RECORD), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: entry for name, entry in data.items() if isinstance(entry, dict)}


def _valid(zip_dir, records):
    """ZIP が残っていて、書き出した後に別のファイルへ替わっていない記録だけ。"""
    return {name: entry for name, entry in records.items()
            if os.path.basename(name) == name
            and entry.get("zip") == _identity(os.path.join(zip_dir, name))}


def save(zip_path, dtm_path, dsm_path, las_names, ortho_missing=0):
    """書き出しの成功後に記録する。消えた ZIP の記録はここで除く。"""
    zip_dir, name = os.path.split(zip_path)
    records = _valid(zip_dir, _read(zip_dir))
    records[name] = {"zip": _identity(zip_path), "ortho_missing": int(ortho_missing or 0),
                     "inputs": _inputs(dtm_path, dsm_path, las_names)}
    fd, temp = tempfile.mkstemp(prefix=".exports_", dir=zip_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
        os.replace(temp, os.path.join(zip_dir, RECORD))
    finally:
        if os.path.exists(temp):
            os.remove(temp)


def find_recorded(zip_dir, dtm_path, dsm_path, las_names):
    """今の DTM/DSM から作った、欠けの無い ZIP のパス。無ければ ""。"""
    records = _read(zip_dir)
    if not records:
        return ""
    inputs = _inputs(dtm_path, dsm_path, las_names)
    if inputs["dtm"] is None:
        return ""
    names = [name for name, entry in _valid(zip_dir, records).items()
             if entry.get("inputs") == inputs and not entry.get("ortho_missing")]
    return _newest(zip_dir, names)


def _newest(zip_dir, names):
    paths = [os.path.join(zip_dir, name) for name in names]
    return max(paths, key=os.path.getmtime, default="")


def _crc(path, check):
    value = 0
    with open(path, "rb") as f:
        while chunk := f.read(_CHUNK):
            check()
            value = zlib.crc32(chunk, value)
    return value


def find_same_content(zip_dir, dtm_path, dsm_path, las_names, check=lambda: None):
    """DTM・DSM・LAS の参照が今のものと同じ ZIP のパス。無ければ ""。

    オルソが欠けていると記録にある ZIP は、作り直せるように対象にしない。
    check は中止のとき例外を投げる関数。大きさが同じときだけ中身を読む。
    """
    try:
        names = [n for n in os.listdir(zip_dir)
                 if n.startswith("FOL_") and n.endswith("-all.zip")]
    except OSError:
        return ""
    records = _valid(zip_dir, _read(zip_dir))
    wanted = {DTM_ENTRY: dtm_path}
    if dsm_path:
        wanted[DSM_ENTRY] = dsm_path
    crcs, same = {}, []
    for name in names:
        check()
        if records.get(name, {}).get("ortho_missing"):
            continue
        try:
            with zipfile.ZipFile(os.path.join(zip_dir, name)) as zf:
                entries = {i.filename: i for i in zf.infolist()}
                if (DSM_ENTRY in entries) != bool(dsm_path):
                    continue
                if any(entry not in entries or entries[entry].file_size != os.path.getsize(path)
                       for entry, path in wanted.items()):
                    continue
                las = json.loads(zf.read(LAS_ENTRY)).get("las", [])
                if sorted(item["filename"] for item in las) != sorted(las_names):
                    continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile):
            continue  # 読めない・途中の ZIP は比べない
        for entry, path in wanted.items():
            if entry not in crcs:
                crcs[entry] = _crc(path, check)
        if all(entries[entry].CRC == crcs[entry] for entry in wanted):
            same.append(name)
    return _newest(zip_dir, same)
