"""Project-local settings of the last successful analysis, independent of Clear/close."""
import json
import math
import os
import tempfile

from qgis.PyQt.QtCore import QSignalBlocker

from .terrain.dem_loader import DEMLoader


FOLDER = "last_analysis"
SPINS = (
    "spinPhiDeg", "spinCKpa", "spinZm", "spinMSat", "spinFsThresh",
    "spinTwiThresh", "spinMinArea", "spinRainfall", "spinRunoff",
    "spinTotalRainfall", "spinDuration", "spinVelocityCoef",
)
CHECKS = ("chkStability", "chkValley", "chkFlow", "chkGenHillshade", "chkGenElevRelief")


def _stored_path(path, out_dir):
    if not path:
        return ""
    path = os.path.abspath(path)
    # プロジェクトのフォルダ内だけ相対パスにする（別 PC へ移動できる）。
    home = os.path.dirname(os.path.abspath(out_dir))
    try:
        if os.path.commonpath((home, path)) == home:
            return os.path.relpath(path, out_dir).replace(os.sep, "/")
    except ValueError:
        pass  # Windows の別ドライブなどは絶対パスで記録する
    return path


def _resolved_path(path, out_dir):
    if not isinstance(path, str) or not path:
        return ""
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(out_dir, path))


def _record_path(out_dir, project_path):
    return os.path.join(out_dir, FOLDER, os.path.basename(project_path) + ".json")


def capture(widget, out_dir, project_path):
    """実行開始時に写し取る。ここではディスクに保存しない。"""
    if not project_path:
        return None

    def terrain(which):
        loader = getattr(widget, "_terrain_loader" if which == "dem" else "_dsm_loader", None)
        path = getattr(loader, "path", "") or ""
        if not path:
            return {}
        selection = getattr(widget, "_dem_path" if which == "dem" else "_dsm_path", "")
        label = widget.txtDemPath if which == "dem" else widget.txtDsmPath
        return {"path": _stored_path(path, out_dir),
                "source": selection if selection.startswith("__") else "",
                "label": label.text()}

    return {
        "version": 1, "project": os.path.basename(project_path),
        "dem": terrain("dem"), "dsm": terrain("dsm"),
        "spins": {name: getattr(widget, name).value() for name in SPINS},
        "checks": {name: getattr(widget, name).isChecked() for name in CHECKS},
        "flow_method": ("mfd" if widget.chkFlowMFD.isChecked()
                        else "dinf" if widget.chkFlowDinf.isChecked() else "d8"),
        "area_limit": widget.cmbAreaLimit.currentIndex(),
        "vs_dem_codes": list(widget._vs_dem_codes),
        "vs_dsm_codes": list(widget._vs_dsm_codes),
        "vs_bbox": widget._vs_fetch_bbox,
        "las_paths": [_stored_path(p, out_dir) for p in widget._vs_las_paths],
        "las_urls": dict(widget._vs_las_urls),
    }


def save(out_dir, snapshot, analysis_number):
    """成功した解析の確定後にだけ呼ぶ。失敗した書き込みで前回の記録を壊さない。"""
    if not snapshot or not snapshot.get("dem", {}).get("path"):
        return
    record = dict(snapshot, analysis_number=analysis_number)
    dest = _record_path(out_dir, record["project"])
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".pending_", dir=os.path.dirname(dest))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2, allow_nan=False)
        os.replace(temp, dest)
    finally:
        if os.path.exists(temp):
            os.remove(temp)


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            record = json.load(f)
        if not (isinstance(record, dict) and record.get("version") == 1
                and isinstance(record.get("project"), str)
                and all(isinstance(record.get(k), dict)
                        for k in ("dem", "dsm", "spins", "checks", "las_urls"))):
            return None
        for key in ("dem", "dsm"):
            if any(not isinstance(record[key].get(field, ""), str)
                   for field in ("path", "source", "label")):
                return None
        for key in ("vs_dem_codes", "vs_dsm_codes", "las_paths"):
            values = record.get(key, [])
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                return None
        bbox = record.get("vs_bbox")
        if bbox is not None and not (isinstance(bbox, list) and len(bbox) == 4
                and all(isinstance(v, (int, float)) and math.isfinite(v) for v in bbox)):
            return None
        if record.get("flow_method") not in ("d8", "mfd", "dinf"):
            return None
        return record
    except (OSError, ValueError):
        pass
    return None


def referenced_paths(out_dir):
    """Clear 後も、最後の成功時に使った DEM/DSM は自動整理で消さない。"""
    folder = os.path.join(out_dir, FOLDER)
    try:
        names = os.listdir(folder)
    except OSError:
        return set()
    paths = set()
    for name in names:
        record = _read(os.path.join(folder, name)) if name.endswith(".json") else None
        if record:
            for value in ([record[key].get("path") for key in ("dem", "dsm")]
                          + record.get("las_paths", [])):
                path = _resolved_path(value, out_dir)
                if path:
                    paths.add(path)
    return paths


def restore(widget, out_dir, project_path):
    """ローカルファイルだけで復元。取得処理や解析を自動実行しない。"""
    record = _read(_record_path(out_dir, project_path)) if project_path else None
    if not record or record.get("project") != os.path.basename(project_path):
        return False
    from .forestry_operations_lite_dockwidget import DemBrowserDialog as Browser

    # 別のプロジェクトや終了時の未設定状態を引き継がない。
    widget._clear_dem_selection(clear_dsm=True)
    widget._vs_fetch_bbox = None
    widget._vs_las_paths = []
    widget._vs_las_urls = {}
    for which in ("dem", "dsm"):
        entry = record[which]
        path = _resolved_path(entry.get("path"), out_dir)
        if not path:
            continue
        info = widget.lblDemInfo if which == "dem" else widget.lblDsmInfo
        try:
            loader = DEMLoader().open_metadata(path)
        except Exception:
            info.setText(f"Previous {which.upper()} is missing or unreadable. Select it again.")
            info.setToolTip(path)
            continue
        selection = entry.get("source") or path
        label = widget.txtDemPath if which == "dem" else widget.txtDsmPath
        button = widget.btnBrowseDem if which == "dem" else widget.btnBrowseDsm
        if which == "dem":
            widget._dem_path = selection
            widget._dem_actual_path = path
            widget._cs_map_dem_path = path
            widget._terrain_loader = loader
        else:
            widget._dsm_path = selection
            widget._dsm_loader = loader
        label.setText(entry.get("label") or os.path.basename(path))
        label.setToolTip(path)
        info.setText(loader.info_text() + "\nRestored from analysis "
                     + str(record.get("analysis_number", "")))
        info.setToolTip(path)
        button.setText("Clear")

    if widget._dem_path == Browser.VS_LP_GRID_SENTINEL:
        widget._vs_dem_codes = list(record.get("vs_dem_codes", []))
        widget._vs_fetch_bbox = record.get("vs_bbox")
    if widget._dsm_path == Browser.VS_LP_GROUND_SENTINEL:
        widget._vs_dsm_codes = list(record.get("vs_dsm_codes", []))
        widget._vs_las_paths = [p for value in record.get("las_paths", [])
                               if (p := _resolved_path(value, out_dir)) and os.path.isfile(p)]
        widget._vs_las_urls = dict(record["las_urls"])
    linked_dsm = widget._dem_path in (
        Browser.VS_LP_GRID_SENTINEL, Browser.NAGANO_SABO_DEM_SENTINEL,
        Browser.NAGANO_RINMU_DEM_SENTINEL,
    )
    widget.btnBrowseDsm.setEnabled(not linked_dsm)
    if widget._dem_path == Browser.NAGANO_RINMU_DEM_SENTINEL:
        widget.lblDsmInfo.setText("Not available (Nagano DEM has no DSM)")

    # 雨量3項目の連動によって、復元途中の値が丸められないよう一緒に戻す。
    from contextlib import ExitStack
    with ExitStack() as stack:
        for name in SPINS + CHECKS:
            stack.enter_context(QSignalBlocker(getattr(widget, name)))
        widget.spinRainfall.setRange(1, 500)
        widget.spinTotalRainfall.setRange(1, 2000)
        widget.spinDuration.setRange(0.5, 72)
        for name in SPINS:
            value = record["spins"].get(name)
            if isinstance(value, (int, float)) and math.isfinite(value):
                getattr(widget, name).setValue(value)
        for name in CHECKS:
            value = record["checks"].get(name)
            if isinstance(value, bool):
                getattr(widget, name).setChecked(value)
    method = {"mfd": widget.chkFlowMFD, "dinf": widget.chkFlowDinf}.get(
        record.get("flow_method"), widget.chkFlowD8)
    method.setChecked(True)
    area = record.get("area_limit")
    if isinstance(area, int) and 0 <= area < widget.cmbAreaLimit.count():
        widget.cmbAreaLimit.setCurrentIndex(area)
    widget._sync_rain_bounds("")
    widget._partial_outside_warned = False
    widget._update_flow_coef_state()
    widget._update_resample_indicator()
    widget._update_vs_export_buttons()
    widget._update_cs_map_export_state()
    widget._set_coverage_suppressed(False)
    return True
