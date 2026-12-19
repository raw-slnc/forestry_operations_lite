import os
import shutil
import sys

import numpy as np
from qgis.PyQt import QtWidgets, uic
from qgis.PyQt.QtCore import QEvent, QSettings, QSignalBlocker, Qt, QTimer, QUrl, pyqtSignal
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon, QKeySequence
from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsLayerTreeGroup,
    QgsPointXY,
    QgsProject,
    QgsRasterLayer,
    QgsRectangle,
    QgsVectorLayer,
)
from qgis.gui import QgsMapCanvas, QgsMapTool, QgsMapToolPan

from .job_busy_text import BusyText
from .ui_fonts import use_plugin_font

FORM_CLASS, _ = uic.loadUiType(
    os.path.join(os.path.dirname(__file__), "forestry_operations_lite_dockwidget_base.ui")
)


_SCIPY_PRELOAD_STARTED = False


def _preload_scipy_ndimage():
    """scipy.ndimage を裏で先に読み込む（1回だけ）。

    解析の最初の段階で初めて読み込むと、Windows では起動後1回目に約2秒
    止まって見えたため。読み込めなくても何もしない（解析側で扱う）。
    """
    global _SCIPY_PRELOAD_STARTED
    if _SCIPY_PRELOAD_STARTED or "scipy.ndimage" in sys.modules:
        return
    _SCIPY_PRELOAD_STARTED = True
    import threading

    def _load():
        try:
            import scipy.ndimage  # noqa: F401
        except Exception:  # nosec B110  無ければ解析側の扱いに任せる
            pass
    threading.Thread(target=_load, name="FOL scipy preload", daemon=True).start()


class _DsmPreparationCancelled(Exception):
    """The user cancelled DSM preparation before analysis starts."""


# 解析の各段階の重み（100万セルでの実測秒、Linux 開発機、2026-10-31。
# ポリゴン化にマスクを渡す版で測り直し）。ポリゴン化（stability / valley /
# integrate の大半）は対象域の形で大きく変わるので目安。残り時間は実行中の
# 経過から推定し直す。
_ANALYSIS_STAGE_WEIGHTS = {
    "prep":         0.25,  # 斜度・SHC・陰影・標高の計算と保存
    "cs":           0.6,   # CS Map / CS Valley（チェックしたときだけ）
    "routing":      0.05,  # D8 流向（Flow だけのとき）
    "routing_valley": 1.8,  # 上に沢地形用の窪地埋め（集水の約1.6倍、実測）・D8 集水を足したもの
    "routing_fill": 1.15,  # MFD/D∞ のとき：窪地埋めだけ（集水は valley_multi）
    "stability":    2.3,   # FS ＋ 不安定域のポリゴン化
    "valley":       0.5,   # TWI ＋ 沢地形のポリゴン化（D8）
    "valley_multi": 9.0,   # 上に MFD/D∞ の分配率・集水を足したもの
    "flow":         5.7,   # Tc ＋ 時間‐面積法 ＋ 保存
    "integrate":    2.3,   # 統合リスク指標 ＋ High Risk Areas のポリゴン化
}


def _format_remaining(seconds):
    """残り秒数を "about 1 min 20 s left" の形にする（粗めに丸める）。"""
    s = max(0.0, float(seconds))
    if s < 10:
        return "a few seconds left"
    if s < 60:
        return f"about {int(round(s / 5.0) * 5)} s left"
    if s < 3600:
        m, r = divmod(int(round(s / 10.0) * 10), 60)
        return f"about {m} min {r} s left" if r else f"about {m} min left"
    h, r = divmod(int(round(s / 60.0)), 60)
    return f"about {h} h {r} min left"


class _ButtonProgress:
    """実行ボタンを、同じ場所・同じ高さの QProgressBar と入れ替える。

    バーは標準の QProgressBar なので、色や % の文字の出し方は QGIS の
    スタイルに従う。段階名・残り時間はその下のラベルに出す。
    finish() でボタンに戻す。setValue(0..100) は QProgressBar と同じ呼び方。
    """

    def __init__(self, button, bar):
        self._btn = button
        self._bar = bar
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setFixedHeight(button.height())
        button.setVisible(False)
        bar.setVisible(True)

    def setValue(self, pct):
        self._bar.setValue(int(pct))

    def finish(self):
        self._bar.setVisible(False)
        self._btn.setVisible(True)


class _AnalysisProgress:
    """地形解析の進捗表示（段階名・重み付きの%・残り時間）。

    bar: setValue(0..100) を持つもの（実行ボタンを使う _ButtonProgress）。
    stages: [(key, title, weight)]。stage(key) で段階に入り、update(frac) で
    段階内の 0..1 を伝える（解析ではワーカーの stage / progress signal に
    つなぐ）。どちらも最後に pump() を呼ぶ（計算をメインスレッドで回す
    場合に processEvents＋中止の確認を差し込むためのもの。不要なら何もしない
    関数を渡す）。
    estimate_s: 前回の実績から見積もった全体の秒数（無ければ None）。
    """

    _PAINT_INTERVAL = 0.2  # 秒。表示の書き換えはこれより頻繁にしない

    def __init__(self, bar, label, stages, pump, estimate_s=None):
        import time as _time
        self._now = _time.monotonic
        self._bar = bar
        self._label = label
        self._pump = pump
        self._estimate_s = estimate_s
        total = float(sum(w for _, _, w in stages)) or 1.0
        self._order = [k for k, _, _ in stages]
        self._titles = {k: t for k, t, _ in stages}
        self._start = {}
        self._span = {}
        acc = 0.0
        for k, _, w in stages:
            self._start[k] = acc / total
            self._span[k] = w / total
            acc += w
        self._cur = None
        self._frac = 0.0
        self._t0 = self._now()
        self._last_paint = -1.0

    def elapsed(self):
        return self._now() - self._t0

    def stage(self, key):
        self._cur = key
        self._set(self._start[key], force=True)

    def update(self, frac):
        if self._cur is None:
            return
        f = min(max(float(frac), 0.0), 1.0)
        self._set(self._start[self._cur] + self._span[self._cur] * f)

    def _set(self, overall, force=False):
        self._frac = max(self._frac, min(overall, 1.0))
        now = self._now()
        if force or now - self._last_paint >= self._PAINT_INTERVAL:
            self._last_paint = now
            self._paint()
        self._pump()

    def _remaining_text(self):
        elapsed = self.elapsed()
        # 出だしは推定がぶれるので、前回の実績があればそちらを使う
        if self._frac >= 0.05 and elapsed >= 3.0:
            return _format_remaining(elapsed * (1.0 - self._frac) / self._frac)
        if self._estimate_s:
            return _format_remaining(self._estimate_s - elapsed)
        return "estimating time…"

    def _paint(self):
        self._bar.setValue(int(self._frac * 100))
        i = self._order.index(self._cur) + 1
        self._label.setText(
            f"Step {i}/{len(self._order)}: {self._titles[self._cur]} "
            f"— {self._remaining_text()}"
        )


_RESAMPLE_THRESHOLD = 0.2   # これより細かい解像度（m）は自動リサンプル対象
_RESAMPLE_TARGET    = 0.5   # リサンプル後の解像度（m）
# CS Map / CS Valley は解析のときに作り、解析フォルダに入る。プロジェクトには
# 入れず、プラグインが持つレイヤーとしてプレビューのベースマップにだけ使う。
# Layer Settings の選択肢ではこの前置き＋種類で表し、選んでいる解析のものを
# 指す（解析を切り替えると、その解析のものに入れ替わる）。
_CS_MAP_CHOICE_PREFIX = "fol_csmap:"
# 種類 → (解析フォルダのファイル名, 選択肢・レイヤーの名前)
_CS_PRODUCTS = {
    "cs_map": ("cs_map.tif", "CS Map"),
    "cs_valley": ("cs_valley.tif", "CS Valley"),
}


def _resample_dem(src, target_cell_size=_RESAMPLE_TARGET):
    """Resample with GDAL, keeping the array and its affine grid consistent."""
    return src.prepare_for_analysis(target_cell_size=target_cell_size)


class _ElidedPathLabel(QtWidgets.QLabel):
    """パスを省略表示し、クリックでファイルマネージャーを開くラベル。

    - 幅に収まらない場合は左側を ... で省略（パス末尾を優先表示）
    - ツールチップにフルパスを表示
    - 左クリックでシステムのファイルマネージャーを開く
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._path = ""
        self._prefix = ""
        # Ignored にすることで sizeHint がレイアウト幅を超えないようにする
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Ignored,
            QtWidgets.QSizePolicy.Policy.Preferred,
        )

    def setPath(self, prefix, path):
        """表示を更新する。prefix='出力先: ' など固定テキスト、path=実パス文字列。"""
        self._prefix = prefix
        self._path = path
        self.setToolTip(path if path else "")
        self.setCursor(Qt.CursorShape.PointingHandCursor if path else Qt.CursorShape.ArrowCursor)
        self._update_elided()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self):
        fm = self.fontMetrics()
        prefix_w = fm.horizontalAdvance(self._prefix)
        avail = max(self.width() - prefix_w - 70, 20)
        elided = fm.elidedText(self._path, Qt.TextElideMode.ElideLeft, avail) if self._path else self._path
        super().setText(self._prefix + elided)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._path and os.path.isdir(self._path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._path))
        super().mousePressEvent(event)


class PreviewLegend(QtWidgets.QWidget):
    """Design Preview の見出し行の右端に重ねる凡例（1行）。

    items は左から順に描く。種類:
      ("ramp",    名前, [(0..1 の位置, QColor)], [(0..1 の位置, 目盛り文字)], 不透明度)
      ("classes", 名前, [(文字, QColor)], 不透明度)
      ("swatch",  名前, QColor, 不透明度)
    部品の並びには入れず、親（見出しのある枠）の上に重ねるので、窓の大きさは変わらない。
    """

    _RAMP_W = 128
    _GAP = 14

    def __init__(self, parent):
        super().__init__(parent)
        self.setStyleSheet("font-size: 8pt;")  # 注記と同じ大きさ（窓の 9pt より優先）
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._items = []
        self.hide()

    def set_items(self, items, tooltip=""):
        self._items = list(items)
        self.setToolTip(tooltip)
        self.setVisible(bool(self._items))
        self.ensurePolished()
        self.resize(self.sizeHint())
        self.update()

    @staticmethod
    def _half(fm):
        # 「半角」1文字分の余白＝数字1文字の幅（スペース文字の幅は狭すぎて見えない）
        return fm.horizontalAdvance("0")

    def _box_w(self, fm, text=None):
        """四角の幅。凡例の四角はすべて同じ幅（一番長い文字＋両側に半角1文字分）。"""
        texts = [t for item in self._items if item[0] == "classes" for t, _c in item[2]]
        widest = max((fm.horizontalAdvance(t) for t in texts), default=0)
        return widest + 2 * self._half(fm)

    def sizeHint(self):
        from qgis.PyQt.QtCore import QSize
        fm = self.fontMetrics()
        w = 0
        for n, item in enumerate(self._items):
            kind, name = item[0], item[1]
            w += (self._GAP if n else 0) + fm.horizontalAdvance(name) + 5
            if kind == "ramp":
                w += self._RAMP_W
            elif kind == "classes":
                w += sum(self._box_w(fm, t) + 1 for t, _c in item[2])
            else:
                w += fm.height()
        return QSize(max(w, 1), fm.height() + 2)

    @staticmethod
    def _blend(color, opacity):
        c = QColor(color)
        c.setAlphaF(max(0.0, min(1.0, c.alphaF() * opacity)))
        return c

    @staticmethod
    def _text_on(color, opacity):
        # 白地に重ねたときの明るさで、上に書く数字の色を決める
        a = color.alphaF() * opacity
        lum = sum(w * (ch * a + 255 * (1 - a)) for w, ch in
                  ((0.299, color.red()), (0.587, color.green()), (0.114, color.blue())))
        return QColor(255, 255, 255) if lum < 140 else QColor(40, 40, 40)

    @staticmethod
    def _draw_number(p, fm, rect, text):
        """数字を四角の中に置く。行の高さ（下の余白を含む）でなく、数字の形の上端〜
        下端を四角の上下の中央にそろえる（行の高さで中央にすると少し上に寄って見える）。"""
        from qgis.PyQt.QtCore import QPointF
        glyph = fm.tightBoundingRect("0123456789")  # 上端は負（ベースラインより上）
        baseline = rect.center().y() - (glyph.top() + glyph.bottom()) / 2
        x = rect.center().x() - fm.horizontalAdvance(text) / 2
        p.drawText(QPointF(x, baseline), text)

    def paintEvent(self, event):
        from qgis.PyQt.QtGui import QPainter, QLinearGradient
        from qgis.PyQt.QtCore import QRectF
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        fm = self.fontMetrics()
        h = fm.height()
        y = (self.height() - h) / 2
        x = 0.0
        frame = QColor(150, 150, 150)
        name_col = QColor(70, 70, 70)
        for n, item in enumerate(self._items):
            kind, name = item[0], item[1]
            if n:
                x += self._GAP
            p.setPen(name_col)
            nw = fm.horizontalAdvance(name)
            p.drawText(QRectF(x, y, nw, h), Qt.AlignmentFlag.AlignVCenter, name)
            x += nw + 5
            if kind == "ramp":
                stops, ticks, opacity = item[2], item[3], item[4]
                rect = QRectF(x, y, self._RAMP_W, h)
                # 端の数字（0 と 4+）も、値の位置を中心に両側へ半角スペース分あくよう、
                # 値の範囲を帯の内側に置く。外側は端の色をそのまま伸ばす
                space = self._half(fm)
                pad_l = space + fm.horizontalAdvance(ticks[0][1]) / 2 if ticks else 0
                pad_r = space + fm.horizontalAdvance(ticks[-1][1]) / 2 if ticks else 0
                inner_l, inner_w = rect.left() + pad_l, rect.width() - pad_l - pad_r
                grad = QLinearGradient(rect.left(), 0, rect.right(), 0)
                grad.setColorAt(0.0, self._blend(stops[0][1], opacity))
                grad.setColorAt(1.0, self._blend(stops[-1][1], opacity))
                for pos, color in stops:
                    grad.setColorAt((pad_l + pos * inner_w) / rect.width(), self._blend(color, opacity))
                p.fillRect(rect, grad)
                p.setPen(frame)
                p.drawRect(rect)
                for pos, text in ticks:
                    tw = fm.horizontalAdvance(text)
                    tx = inner_l + pos * inner_w - tw / 2
                    under = min(stops, key=lambda s: abs(s[0] - pos))[1]
                    p.setPen(self._text_on(under, opacity))
                    self._draw_number(p, fm, QRectF(tx, y, tw, h), text)
                x += self._RAMP_W
            elif kind == "classes":
                classes, opacity = item[2], item[3]
                for text, color in classes:
                    bw = self._box_w(fm, text)
                    rect = QRectF(x, y, bw, h)
                    p.fillRect(rect, self._blend(color, opacity))
                    p.setPen(frame)
                    p.drawRect(rect)
                    p.setPen(self._text_on(color, opacity))
                    self._draw_number(p, fm, rect, text)
                    x += bw + 1
            else:
                color, opacity = item[2], item[3]
                rect = QRectF(x, y, h, h)
                p.fillRect(rect, self._blend(color, opacity))
                p.setPen(frame)
                p.drawRect(rect)
                x += h
        p.end()


class CrosshairOverlay(QtWidgets.QWidget):
    """プレビューキャンバス中央に十字線を描画する透明オーバーレイ。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setGeometry(parent.rect())
        parent.installEventFilter(self)

    def eventFilter(self, obj, event):
        if obj is self.parent() and event.type() == QEvent.Type.Resize:
            self.setGeometry(self.parent().rect())
        return False

    def paintEvent(self, event):
        from qgis.PyQt.QtGui import QPainter, QPen, QColor
        painter = QPainter(self)
        w, h = self.width(), self.height()
        cx, cy = w // 2, h // 2
        x1, x2 = w // 5, w * 4 // 5
        # 影
        pen_shadow = QPen(QColor(0, 0, 0, 80), 1)
        painter.setPen(pen_shadow)
        painter.drawLine(cx + 1, 0, cx + 1, h)
        painter.drawLine(0, cy + 1, w, cy + 1)
        # 本線（白）
        pen = QPen(QColor(255, 255, 255, 180), 1)
        painter.setPen(pen)
        painter.drawLine(cx, 0, cx, h)
        painter.drawLine(0, cy, w, cy)
        # 縦分割線（黄色、1/5・4/5）
        pen_y = QPen(QColor(255, 220, 0, 180), 1)
        painter.setPen(pen_y)
        painter.drawLine(x1, 0, x1, h)
        painter.drawLine(x2, 0, x2, h)
        painter.end()


class PreviewPanTool(QgsMapToolPan):
    """プレビューキャンバス用デフォルトツール。
    ドラッグでパン、スクロールホイールでズーム（QgsMapToolPan の標準機能）に加え、
    矢印キーでのパンをサポートする。
    """

    _PAN_FRACTION = 0.20  # キー1押しで現在の表示幅/高さの20%移動

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            ext = self.canvas().extent()
            dx = ext.width() * self._PAN_FRACTION
            dy = ext.height() * self._PAN_FRACTION
            c = self.canvas().center()
            if key == Qt.Key.Key_Left:
                self.canvas().setCenter(QgsPointXY(c.x() - dx, c.y()))
            elif key == Qt.Key.Key_Right:
                self.canvas().setCenter(QgsPointXY(c.x() + dx, c.y()))
            elif key == Qt.Key.Key_Up:
                self.canvas().setCenter(QgsPointXY(c.x(), c.y() + dy))
            else:  # Key_Down
                self.canvas().setCenter(QgsPointXY(c.x(), c.y() - dy))
            self.canvas().refresh()
            event.accept()
        else:
            super().keyPressEvent(event)


class DemBrowserDialog(QtWidgets.QDialog):
    """DEM ファイル選択ダイアログ。
    プレビューキャンバスの領域でファイルをフィルタする機能付き。
    """

    _SK = "ForestryOperationsLite/dem_browse_dir"

    def __init__(self, preview_canvas, initial_dir="", parent=None, mode="dem"):
        super().__init__(parent)
        use_plugin_font(self)
        self._mode = mode
        self.setWindowTitle("Select DEM File" if mode == "dem" else "Select DSM File")
        self.setMinimumSize(540, 440)
        self._canvas = preview_canvas
        self._selected_path = None
        # 前回のディレクトリを復元
        saved_dir = QSettings().value(self._SK, "")
        self._current_dir = initial_dir or saved_dir or ""
        self._build_ui()
        if self._current_dir and os.path.isdir(self._current_dir):
            self._txt_dir.setText(self._current_dir)
        self._scan()

    # ── UI 構築 ─────────────────────────────────────────────────

    def _build_ui(self):
        layout = QtWidgets.QVBoxLayout(self)

        # ディレクトリ選択行
        dir_row = QtWidgets.QHBoxLayout()
        self._txt_dir = QtWidgets.QLineEdit()
        self._txt_dir.setPlaceholderText("Enter folder path or browse...")
        self._txt_dir.editingFinished.connect(self._on_dir_edited)
        btn_dir = QtWidgets.QPushButton("Browse...")
        btn_dir.clicked.connect(self._browse_dir)
        dir_row.addWidget(QtWidgets.QLabel("Folder:"))
        dir_row.addWidget(self._txt_dir, 1)
        dir_row.addWidget(btn_dir)
        layout.addLayout(dir_row)

        # フィルタチェック
        self._chk_filter = QtWidgets.QCheckBox("Show files overlapping project area only")
        self._chk_filter.setToolTip("List only files overlapping the preview canvas extent")
        # キャンバスのエクステントが空の場合はチェックボックスを無効化
        if self._canvas is None or self._canvas.extent().isEmpty():
            self._chk_filter.setEnabled(False)
            self._chk_filter.setToolTip("Filter unavailable: no extent set on preview canvas")
        self._chk_filter.toggled.connect(self._scan)
        layout.addWidget(self._chk_filter)

        # ファイルリスト
        self._list = QtWidgets.QListWidget()
        self._list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self._list.itemSelectionChanged.connect(self._on_selection_changed)
        self._list.itemDoubleClicked.connect(self._on_accept)
        layout.addWidget(self._list, 1)

        # ファイル情報ラベル
        self._lbl_info = QtWidgets.QLabel("Select a file")
        self._lbl_info.setStyleSheet("color:#555;font-size:9pt;")
        self._lbl_info.setWordWrap(True)
        self._lbl_info.setMinimumHeight(36)
        layout.addWidget(self._lbl_info)

        # 外部リンクを開くボタン（VIRTUAL SHIZUOKA 選択時のみ表示）
        self._btn_open_url = QtWidgets.QPushButton("🔗 Open download page in browser")
        self._btn_open_url.setVisible(False)
        self._btn_open_url.clicked.connect(self._open_selected_url)
        layout.addWidget(self._btn_open_url)
        self._selected_url = None

        # OK / Cancel
        btns = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self._on_accept)
        btns.rejected.connect(self.reject)
        self._btn_ok = btns.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)
        self._btn_ok.setEnabled(False)
        layout.addWidget(btns)

    # ── ディレクトリ操作 ─────────────────────────────────────────

    def _browse_dir(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Select Folder", self._current_dir or ""
        )
        if d:
            self._txt_dir.setText(d)
            self._current_dir = d
            self._scan()

    def _on_dir_edited(self):
        d = self._txt_dir.text().strip()
        if os.path.isdir(d):
            self._current_dir = d
            self._scan()

    # ── エクステント判定 ─────────────────────────────────────────

    @staticmethod
    def _read_dem_extent(path):
        """GeoTIFF のエクステントと CRS を (xmin,ymin,xmax,ymax,wkt) で返す。失敗時 None。"""
        try:
            from osgeo import gdal
            ds = gdal.Open(path, gdal.GA_ReadOnly)
            if ds is None:
                return None
            gt = ds.GetGeoTransform()
            cols, rows = ds.RasterXSize, ds.RasterYSize
            wkt = ds.GetProjection()
            ds = None
            xmin = gt[0]
            xmax = gt[0] + cols * gt[1]
            ymax = gt[3]
            ymin = gt[3] + rows * gt[5]
            if ymin > ymax:
                ymin, ymax = ymax, ymin
            return xmin, ymin, xmax, ymax, wkt
        except Exception:
            return None

    def _canvas_rect_in_dem_crs(self, dem_wkt):
        """プレビューキャンバスのエクステントを DEM の CRS に変換した QgsRectangle を返す。"""
        if self._canvas is None:
            return None
        try:
            dem_crs = QgsCoordinateReferenceSystem()
            dem_crs.createFromWkt(dem_wkt)
            if not dem_crs.isValid():
                return None
            canvas_crs = self._canvas.mapSettings().destinationCrs()
            xform = QgsCoordinateTransform(canvas_crs, dem_crs, QgsProject.instance())
            return xform.transformBoundingBox(self._canvas.extent())
        except Exception:
            return None

    def _overlaps_canvas(self, path):
        """ファイルのエクステントがプレビューキャンバスと重なるか確認。"""
        info = self._read_dem_extent(path)
        if info is None:
            return True  # 読み取れない場合は表示する
        xmin, ymin, xmax, ymax, wkt = info
        canvas_rect = self._canvas_rect_in_dem_crs(wkt)
        if canvas_rect is None or canvas_rect.isEmpty():
            return True
        return not (
            canvas_rect.xMaximum() < xmin
            or canvas_rect.xMinimum() > xmax
            or canvas_rect.yMaximum() < ymin
            or canvas_rect.yMinimum() > ymax
        )

    def _webodm_importer_dem_items(self, filter_on=False):
        """Return WebODM Importer-managed DTM/DSM files for the current project."""
        project_dir = self._project_home_path()
        if not project_dir:
            return []

        base = os.path.join(project_dir, "webodm_importer_data")
        if not os.path.isdir(base):
            return []

        rel = self._webodm_dem_relpath()
        kind = "DSM" if self._mode == "dsm" else "DTM"
        items = []
        for dataset in sorted(os.listdir(base)):
            folder = os.path.join(base, dataset)
            if not os.path.isdir(folder):
                continue
            if self._is_fol_webodm_import(folder, project_dir):
                continue
            path = os.path.join(folder, rel)
            if not os.path.isfile(path):
                continue
            if filter_on and not self._overlaps_canvas(path):
                continue
            items.append((dataset, kind, path))
        return items

    def _webodm_dem_relpath(self):
        return "odm_dem/dsm.tif" if self._mode == "dsm" else "odm_dem/dtm.tif"

    @staticmethod
    def _project_home_path():
        project = QgsProject.instance()
        return project.homePath() or project.absolutePath()

    def _select_zip_tif_name(self, names):
        """Return the DEM/DSM TIFF entry to use from a ZIP."""
        entry_map = {n.replace("\\", "/"): n for n in names}
        preferred = self._webodm_dem_relpath()
        if preferred in entry_map:
            return entry_map[preferred]

        webodm_like = any(
            n.startswith(("odm_dem/", "odm_orthophoto/", "entwine_pointcloud/"))
            for n in entry_map
        )
        if webodm_like:
            return None

        tif_names = [n for n in names if n.lower().endswith((".tif", ".tiff"))]
        return tif_names[0] if tif_names else None

    @staticmethod
    def _read_webodm_import_meta(folder):
        meta_path = os.path.join(folder, ".import_meta.json")
        if not os.path.isfile(meta_path):
            return {}
        try:
            import json as _json
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = _json.load(f)
            return meta if isinstance(meta, dict) else {}
        except (OSError, ValueError):
            return {}

    def _is_fol_webodm_import(self, folder, project_dir):
        """True when a WebODM Importer folder was created from this plugin's export ZIP."""
        folder_name = os.path.basename(os.path.normpath(folder))
        if folder_name.startswith("FOL_"):
            return True

        meta = self._read_webodm_import_meta(folder)
        source = str(meta.get("source") or "")
        if not source:
            return False

        return self._is_fol_source_path(source, project_dir)

    @staticmethod
    def _is_fol_source_path(path, project_dir=None):
        source_path = os.path.normpath(str(path))
        if project_dir and not os.path.isabs(source_path):
            source_path = os.path.join(project_dir, source_path)
        source_path = os.path.abspath(source_path)
        if project_dir:
            fol_dir = os.path.abspath(os.path.join(project_dir, "forestry_operations_lite"))
            try:
                if os.path.commonpath([source_path, fol_dir]) == fol_dir:
                    return True
            except ValueError:
                pass

        name = os.path.basename(source_path)
        return name.startswith("FOL_") and name.endswith("-all.zip")

    # GSI タイルソースを示すセンチネル値
    GSI_DEM1A_SENTINEL  = "__GSI_DEM1A__"
    GSI_DEM5A_SENTINEL  = "__GSI_DEM5A__"
    GSI_DEM10B_SENTINEL = "__GSI_DEM10B__"

    # VIRTUAL SHIZUOKA LP/Grid 自動取得センチネル値
    VS_LP_GRID_SENTINEL = "__VS_LP_GRID__"

    # VIRTUAL SHIZUOKA LP/Ground DSM 自動取得センチネル値（全年度・全エリア）
    VS_LP_GROUND_SENTINEL = "__VS_LP_GROUND__"

    # 長野県 DEM 自動取得センチネル値
    NAGANO_SABO_DEM_SENTINEL  = "__NAGANO_SABO_DEM__"
    # 長野県 DSM（DEM+DCHM合成）を示すセンチネル値。DEM取得時に自動生成されるため
    # DemBrowserDialogのdsmモード一覧には出さない（手動選択の対象ではない）。
    NAGANO_SABO_DSM_SENTINEL = "__NAGANO_SABO_DSM__"
    NAGANO_RINMU_DEM_SENTINEL = "__NAGANO_RINMU_DEM__"

    # QSettingsに保存しないセンチネル値（VS Shizuoka・長野県 いずれもS3/HTTP Range取得で
    # キャンバス範囲に紐づくセッション固有のソースのため）。GSI/Terrarium系は逆に、
    # ラベル復元＋解析時再取得という特別扱いがあるため保存対象（_load_settingsの
    # _tile_labels参照）。_save_settings/_load_settingsの両方で参照する。
    SESSION_ONLY_SENTINELS = (
        VS_LP_GRID_SENTINEL,
        VS_LP_GROUND_SENTINEL,
        NAGANO_SABO_DEM_SENTINEL,
        NAGANO_SABO_DSM_SENTINEL,
        NAGANO_RINMU_DEM_SENTINEL,
    )

    # Copernicus GLO-30 センチネル値
    COPERNICUS_GLO30_SENTINEL = "__COPERNICUS_GLO30__"

    # AWS Terrarium タイルソースを示すセンチネル値（全球）
    TERRARIUM_FINE_SENTINEL     = "__TERRARIUM_FINE__"
    TERRARIUM_STANDARD_SENTINEL = "__TERRARIUM_STD__"
    TERRARIUM_WIDE_SENTINEL     = "__TERRARIUM_WIDE__"

    # 海外の公開 DEM / DSM（ログイン不要・キャンバス範囲で自動取得）。
    # 取得の仕様（URL・座標系・解像度）は dem_worker.REMOTE_SOURCES と同じ文字列で引く。
    AHN_DTM_SENTINEL         = "__AHN_DTM__"
    AHN_DSM_SENTINEL         = "__AHN_DSM__"
    IGN_LIDARHD_MNT_SENTINEL = "__IGN_LIDARHD_MNT__"
    IGN_LIDARHD_MNS_SENTINEL = "__IGN_LIDARHD_MNS__"
    LINZ_DEM_SENTINEL        = "__LINZ_DEM_1M__"
    REMOTE_DEM_SENTINELS = (AHN_DTM_SENTINEL, IGN_LIDARHD_MNT_SENTINEL, LINZ_DEM_SENTINEL)
    REMOTE_DSM_SENTINELS = (AHN_DSM_SENTINEL, IGN_LIDARHD_MNS_SENTINEL)
    # 同じ測量から作られた DEM → DSM。DEM を取ったら続けて DEM の範囲で DSM も取る
    REMOTE_DSM_PAIR = {AHN_DTM_SENTINEL: AHN_DSM_SENTINEL,
                       IGN_LIDARHD_MNT_SENTINEL: IGN_LIDARHD_MNS_SENTINEL}
    # センチネル → DEM/DSM 欄に出す短い名前
    REMOTE_SHORT_NAMES = {
        AHN_DTM_SENTINEL:         "AHN4 DTM (0.5m)",
        AHN_DSM_SENTINEL:         "AHN4 DSM (0.5m)",
        IGN_LIDARHD_MNT_SENTINEL: "IGN LiDAR HD MNT (0.5m)",
        IGN_LIDARHD_MNS_SENTINEL: "IGN LiDAR HD MNS (0.5m)",
        LINZ_DEM_SENTINEL:        "LINZ DEM (1m)",
    }
    # キャンバス範囲に紐づくセッション固有のソースなので QSettings に保存しない
    SESSION_ONLY_SENTINELS = SESSION_ONLY_SENTINELS + REMOTE_DEM_SENTINELS + REMOTE_DSM_SENTINELS

    _NOTE_AHN = (
        "⚠ The PDOK WCS can be slow (about 15 s per 0.36 km²), and some tools report that "
        "WCS access may be retired in the future.")
    _NOTE_IGN = (
        "⚠ LiDAR HD does not yet cover all of France, and no data is published in restricted "
        "zones (ZICAD). The distribution platform moved to the Géoplateforme in 2025, so "
        "service details may change.")
    _NOTE_LINZ = (
        "⚠ The dataset is still being updated, and the copy on AWS may not always match the "
        "latest LINZ release.")
    # (見出し, WGS84 bbox, 色, DEM 項目, DSM 項目)  項目 = (sentinel, 表示名, 情報テキスト)
    _REMOTE_REGIONS = [
        ("── Netherlands open data (AHN4, auto-fetch) ──", (3.2, 50.7, 7.3, 53.6), "#8a4a00",
         [(AHN_DTM_SENTINEL, "🌐  AHN4 DTM  0.5m  (Netherlands, auto-fetch)",
           "AHN4 (Actueel Hoogtebestand Nederland) 0.5m DTM — EPSG:28992, CC0.\n"
           "Fetched from the PDOK WCS for the current canvas extent.\n" + _NOTE_AHN)],
         [(AHN_DSM_SENTINEL, "🌐  AHN4 DSM  0.5m  (Netherlands, auto-fetch)",
           "AHN4 (Actueel Hoogtebestand Nederland) 0.5m DSM — EPSG:28992, CC0.\n"
           "Fetched from the PDOK WCS for the current canvas extent.\n" + _NOTE_AHN)]),
        ("── France open data (IGN LiDAR HD, auto-fetch) ──", (-5.5, 41.2, 9.8, 51.2), "#1a3a8a",
         [(IGN_LIDARHD_MNT_SENTINEL, "🌐  IGN LiDAR HD MNT  0.5m  (France, auto-fetch)",
           "IGN LiDAR HD MNT (terrain) 0.5m — EPSG:2154, Licence Ouverte Etalab 2.0.\n"
           "Fetched from the Géoplateforme WMS-R for the current canvas extent.\n" + _NOTE_IGN)],
         [(IGN_LIDARHD_MNS_SENTINEL, "🌐  IGN LiDAR HD MNS  0.5m  (France, auto-fetch)",
           "IGN LiDAR HD MNS (surface) 0.5m — EPSG:2154, Licence Ouverte Etalab 2.0.\n"
           "Fetched from the Géoplateforme WMS-R for the current canvas extent.\n" + _NOTE_IGN)]),
        ("── New Zealand open data (LINZ, auto-fetch) ──", (166.0, -47.5, 179.0, -34.0), "#1a6b6b",
         [(LINZ_DEM_SENTINEL, "🌐  LINZ DEM  1m  (New Zealand, auto-fetch)",
           "LINZ New Zealand 1m DEM — EPSG:2193, CC BY 4.0 (attribution: Toitū Te Whenua "
           "Land Information New Zealand and the survey licensors).\n"
           "Read from Cloud Optimised GeoTIFFs on AWS (nz-elevation) for the current canvas extent.\n"
           + _NOTE_LINZ)],
         []),
    ]

    # (sentinel, リスト表示名, ダウンロードURL, 情報テキスト)
    _COPERNICUS_ITEMS = [
        ("__COPERNICUS_GLO30__",
         "🌍  Copernicus GLO-30  30m  (global, regional overview)",
         "https://portal.opentopography.org/raster?opentopoID=OTSDEM.032021.4326.3",
         "Copernicus DEM GLO-30 — 30m global coverage. Free, attribution required (© DLR/ESA).\n"
         "⚠ 30m resolution: suitable for regional overview only. Not recommended for detailed slope / flow analysis.\n"
         "Download GeoTIFF → reproject to UTM → load as local file."),
    ]

    # (sentinel, リスト表示名, 情報テキスト)
    _TERRARIUM_ITEMS = [
        ("__TERRARIUM_FINE__",
         "🌐  Terrarium  ~2m grid  (fine, slow for large areas)",
         "AWS Terrain Tiles (Mapzen Terrarium) ~2m — Global coverage. Free, no registration.\n"
         "Suitable for small areas. Extent will be automatically fetched from the preview canvas."),
        ("__TERRARIUM_STD__",
         "🌐  Terrarium  ~5m grid  (standard)",
         "AWS Terrain Tiles (Mapzen Terrarium) ~5m — Global coverage. Free, no registration.\n"
         "Extent will be automatically fetched from the preview canvas."),
        ("__TERRARIUM_WIDE__",
         "🌐  Terrarium  ~10m grid  (wide area)",
         "AWS Terrain Tiles (Mapzen Terrarium) ~10m — Global coverage. Free, no registration.\n"
         "Suitable for large-area analysis. Extent will be automatically fetched from the preview canvas."),
    ]

    # (sentinel, リスト表示名, 情報テキスト)
    _GSI_ITEMS = [
        ("__GSI_DEM1A__",
         "🌐  DEM1A  1m grid  (laser survey areas only)",
         "DEM1A 1m — Airborne laser survey. Surveyed areas only (Izu Pen., mountains, forests)."),
        ("__GSI_DEM5A__",
         "🌐  DEM5A  5m grid  (standard)",
         "DEM5A 5m — Standard resolution. Available nationwide."),
        ("__GSI_DEM10B__",
         "🌐  DEM10B  10m grid  (wide area)",
         "DEM10B 10m — Wide-area analysis. Available nationwide."),
    ]

    # VIRTUAL SHIZUOKA データソース（静岡県、WGS84 bbox）
    # 日本全域 bbox（WGS84）
    _JAPAN_BBOX_WGS84 = (122.0, 20.0, 154.0, 46.0)

    _VS_BBOX_WGS84 = (137.47410694, 34.57213583, 139.17655861, 35.64595651)
    _VS_ITEMS = [
        ("__VS_2019__",
         "📦  VIRTUAL SHIZUOKA 2019 — SE Fuji / E Izu",
         "https://www.geospatial.jp/ckan/dataset/shizuoka-2019-pointcloud/resource/723e3289-f0da-425d-b669-de71479f1946",
         "LAS point cloud / 0.5m DTM grid (CC BY 4.0)\nDownload by tile → use as local DEM"),
        ("__VS_2020__",
         "📦  VIRTUAL SHIZUOKA 2020 — W Izu",
         "https://www.geospatial.jp/ckan/dataset/shizuoka-2020-pointcloud/resource/d2b735ba-7689-4f27-8657-dceeb645e5f4",
         "LAS point cloud / 0.5m DTM grid (CC BY 4.0)\nDownload by tile → use as local DEM"),
        ("__VS_2021__",
         "📦  VIRTUAL SHIZUOKA 2021 — Fuji / E Shizuoka",
         "https://www.geospatial.jp/ckan/dataset/shizuoka-2021-pointcloud/resource/b1d6f7db-3097-4b91-87f9-61f50043bd8f",
         "LAS point cloud / 0.5m DTM grid (CC BY 4.0)\nDownload by tile → use as local DEM"),
        ("__VS_MW__",
         "📦  VIRTUAL SHIZUOKA — Central / West (incl. MMS)",
         "https://www.geospatial.jp/ckan/dataset/virtual-shizuoka-mw/resource/7e8cac4d-6ab8-4ec9-b730-41123c6ae0b2",
         "LAS / MMS point cloud / 0.5m DTM grid (CC BY 4.0)\nDownload by tile → use as local DEM"),
        ("__VS_1920__",
         "📦  VIRTUAL SHIZUOKA 2019+2020 merged — SE Fuji / all Izu",
         "https://www.geospatial.jp/ckan/dataset/shizuoka-19-20-pointcloud/resource/aa5e1c19-cab2-4852-8a46-8499f360aa23",
         "2019+2020 merged. LP/ALB/MMS point cloud (CC BY 4.0)\nDownload by tile → use as local DEM"),
        ("__VS_2022__",
         "📦  VIRTUAL SHIZUOKA 2022 — N (Southern Alps)",
         "https://www.geospatial.jp/ckan/dataset/shizuoka-2022-pointcloud/resource/346d480c-1709-4db4-87f6-f864c3f9b680",
         "LAS point cloud / 0.5m DTM grid (CC BY 4.0)\nDownload by tile → use as local DEM"),
        ("__VS_2025__",
         "📦  VIRTUAL SHIZUOKA 2025 — NW Shizuoka",
         "https://www.geospatial.jp/ckan/dataset/shizuoka-2025-pointcloud/resource/0abed3d9-1b89-4577-bba5-709953bfc611",
         "LAS point cloud / 0.5m DTM grid (CC BY 4.0)\nDownload by tile → use as local DEM"),
    ]

    # 長野県 DEM データソース（長野県、WGS84 bbox）
    _NAGANO_BBOX_WGS84 = (137.30, 35.15, 138.90, 37.05)
    _NAGANO_ITEMS = [
        ("__NAGANO_SABO_DEM__",
         "⛰️  長野県 砂防課 R3-4  0.5m DEM  (2021-2025, auto-fetch)",
         "https://www.geospatial.jp/ckan/dataset/r3-4-50cmdem",
         "長野県建設部砂防課 航空レーザ測量成果 0.5mメッシュDEM（令和3〜7年度計測）。\n"
         "GeoTIFF, EPSG:6676, NoData=-9999.\n"
         "Distributed as per-municipality zip files (~3km×2.5km per tile), fetched partially via HTTP Range.\n"
         "DSM is auto-generated from the same-year DCHM (canopy height) when this DEM is selected."),
        ("__NAGANO_RINMU_DEM__",
         "🌲  長野県 林務部 0.5mメッシュDEM  (2013-2014, auto-fetch)",
         "https://www.geospatial.jp/ckan/dataset/nagano-dem",
         "長野県林務部 航空レーザ測量成果 0.5mメッシュDEM（2013〜2014年度計測）。\n"
         "GeoTIFF, EPSG:6676, NoData=-9999. No DSM-equivalent data available.\n"
         "Distributed as regional zip files (12 zips, prefecture-wide, ~1km×0.75km per tile), fetched partially via HTTP Range."),
    ]

    # ── スキャン ─────────────────────────────────────────────────

    def _scan(self):
        self._list.clear()
        self._btn_ok.setEnabled(False)

        from qgis.PyQt.QtGui import QColor, QFont
        filter_on = self._chk_filter.isChecked()
        # GSI・Terrarium・Copernicus は DEM（地表面）の取得元で、DSM 側には取得の処理が
        # 無い。DSM から開いたときは出さない（選ぶと項目名がファイルのパス扱いになる）。
        dem_mode = self._mode == "dem"

        # ── GSI タイル（日本域のみ）──
        if dem_mode and self._canvas_overlaps_japan():
            sec = QtWidgets.QListWidgetItem("── GSI Elevation Tiles (Japan) ──────")
            sec.setFlags(Qt.ItemFlag.NoItemFlags)
            sec.setForeground(QColor("#1a5276"))
            f2 = QFont(); f2.setBold(True)
            sec.setFont(f2)
            self._list.addItem(sec)
        for sentinel, label, _ in (self._GSI_ITEMS
                                   if dem_mode and self._canvas_overlaps_japan() else []):
            item = QtWidgets.QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, sentinel)
            f = QFont(); f.setBold(True)
            item.setFont(f)
            item.setForeground(QColor("#1a5276"))
            self._list.addItem(item)

        # ── AWS Terrarium タイル（全球・DEMモードでは常時表示）──
        if dem_mode:
            sec_ter = QtWidgets.QListWidgetItem("── Global DEM Tiles (AWS Terrarium) ──")
            sec_ter.setFlags(Qt.ItemFlag.NoItemFlags)
            sec_ter.setForeground(QColor("#1a5276"))
            f5 = QFont(); f5.setBold(True)
            sec_ter.setFont(f5)
            self._list.addItem(sec_ter)
        for sentinel, label, _ in (self._TERRARIUM_ITEMS if dem_mode else []):
            item = QtWidgets.QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, sentinel)
            f = QFont(); f.setBold(True)
            item.setFont(f)
            item.setForeground(QColor("#1a5276"))
            self._list.addItem(item)

        # ── 海外の公開 DEM / DSM（地図がその国に掛かっているときだけ）──
        for _title, _bbox, _color, _dem_items, _dsm_items in self._REMOTE_REGIONS:
            _items = _dem_items if self._mode == "dem" else _dsm_items
            if not _items:
                continue
            from .remote_coverage import available_shape_for_sentinel
            _coverage_state = available_shape_for_sentinel(
                _items[0][0], self._canvas, margin_tiles=1) is not None
            # The country bbox is retained only for the no-data notice.  A
            # published tile always wins, so the choice and yellow mesh cannot
            # disagree near an approximate country-bbox edge.
            if not _coverage_state and not self._canvas_overlaps_bbox(_bbox):
                continue
            sec_r = QtWidgets.QListWidgetItem(_title)
            sec_r.setFlags(Qt.ItemFlag.NoItemFlags)
            sec_r.setForeground(QColor(_color))
            f_r = QFont(); f_r.setBold(True)
            sec_r.setFont(f_r)
            self._list.addItem(sec_r)
            if not _coverage_state:
                unavailable = QtWidgets.QListWidgetItem(
                    "⚠  No published elevation tile in the current preview")
                unavailable.setFlags(Qt.ItemFlag.NoItemFlags)
                unavailable.setForeground(QColor("#9a6a00"))
                self._list.addItem(unavailable)
                continue
            for sentinel, label, _info in _items:
                item = QtWidgets.QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, sentinel)
                f = QFont(); f.setBold(True)
                item.setFont(f)
                item.setForeground(QColor(_color))
                self._list.addItem(item)

        sep = QtWidgets.QListWidgetItem("── Local Files ──────────────────────")
        sep.setFlags(Qt.ItemFlag.NoItemFlags)
        sep.setForeground(QColor("#999"))
        self._list.addItem(sep)

        d = self._txt_dir.text().strip()
        if not os.path.isdir(d):
            self._lbl_info.setText("Select a folder to browse local files")
        else:
            self._current_dir = d

            self._lbl_info.setText("Scanning...")
            QtWidgets.QApplication.processEvents()

            try:
                project_dir = self._project_home_path()
                files = sorted(
                    f for f in os.listdir(d)
                    if f.lower().endswith((".tif", ".tiff", ".zip"))
                )
                added = 0
                for fname in files:
                    fpath = os.path.join(d, fname)
                    if self._is_fol_source_path(fpath, project_dir):
                        continue
                    if filter_on and fname.lower().endswith((".tif", ".tiff")) \
                            and not self._overlaps_canvas(fpath):
                        continue
                    item = QtWidgets.QListWidgetItem(fname)
                    item.setData(Qt.ItemDataRole.UserRole, fpath)
                    self._list.addItem(item)
                    added += 1
                if added == 0:
                    msg = "No files found in project area" if filter_on else "No GeoTIFF files found"
                    self._lbl_info.setText(msg)
                else:
                    self._lbl_info.setText(f"{added} file(s)")

                # ZIP入りサブフォルダを結合候補として表示
                try:
                    project_dir = self._project_home_path()
                    subdirs = sorted(
                        sd for sd in os.listdir(d)
                        if os.path.isdir(os.path.join(d, sd))
                        and not self._is_fol_source_path(os.path.join(d, sd), project_dir)
                        and any(
                            f.lower().endswith(".zip")
                            and not self._is_fol_source_path(
                                os.path.join(d, sd, f), project_dir)
                            for f in os.listdir(os.path.join(d, sd))
                        )
                    )
                    if subdirs:
                        sec_dir = QtWidgets.QListWidgetItem("── ZIP merge folders ────────────────")
                        sec_dir.setFlags(Qt.ItemFlag.NoItemFlags)
                        sec_dir.setForeground(QColor("#999"))
                        self._list.addItem(sec_dir)
                        for sname in subdirs:
                            spath = os.path.join(d, sname)
                            n = sum(
                                1 for f in os.listdir(spath)
                                if f.lower().endswith(".zip")
                                and not self._is_fol_source_path(os.path.join(spath, f), project_dir)
                            )
                            item = QtWidgets.QListWidgetItem(f"📁 {sname}  ({n} files)")
                            item.setData(Qt.ItemDataRole.UserRole, spath)
                            self._list.addItem(item)
                except OSError:
                    pass

            except OSError:
                self._lbl_info.setText("Cannot read folder")

        # ── Copernicus GLO-30（全球：DEMモードでは常に表示）──
        if dem_mode:
            sec_cop = QtWidgets.QListWidgetItem("── Copernicus DEM (Global) ───────────")
            sec_cop.setFlags(Qt.ItemFlag.NoItemFlags)
            sec_cop.setForeground(QColor("#7b4f00"))
            f4 = QFont(); f4.setBold(True)
            sec_cop.setFont(f4)
            self._list.addItem(sec_cop)
        for sentinel, label, _url, _info in (self._COPERNICUS_ITEMS if dem_mode else []):
            item = QtWidgets.QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, sentinel)
            f = QFont(); f.setBold(True)
            item.setFont(f)
            item.setForeground(QColor("#7b4f00"))
            self._list.addItem(item)

        # ── VIRTUAL SHIZUOKA（静岡県専用：フィルター状態に関わらず地理判定）──
        if self._canvas_overlaps_shizuoka():

            def _vs_section(label):
                sec = QtWidgets.QListWidgetItem(label)
                sec.setFlags(Qt.ItemFlag.NoItemFlags)
                sec.setForeground(QColor("#1a6b1a"))
                f = QFont(); f.setBold(True)
                sec.setFont(f)
                self._list.addItem(sec)

            def _vs_subsection(label):
                sec = QtWidgets.QListWidgetItem(label)
                sec.setFlags(Qt.ItemFlag.NoItemFlags)
                sec.setForeground(QColor("#4a8c4a"))
                self._list.addItem(sec)

            def _vs_item(label, sentinel):
                item = QtWidgets.QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, sentinel)
                f = QFont(); f.setBold(True)
                item.setFont(f)
                item.setForeground(QColor("#1a6b1a"))
                self._list.addItem(item)

            if self._mode == "dem":
                _vs_section("── VIRTUAL SHIZUOKA DTM (Shizuoka) ──")
                _vs_item("🌿  VS LP/Grid  0.5m DTM  (Shizuoka, auto-fetch)", self.VS_LP_GRID_SENTINEL)

            else:  # dsm
                _vs_section("── VIRTUAL SHIZUOKA DSM (Shizuoka) ──")
                _vs_item("🌿  VS LP → DSM  0.5m  (Shizuoka, auto-fetch)", self.VS_LP_GROUND_SENTINEL)

        # ── 長野県 DEM（DEMモードのみ。砂防課はDCHMからDSM自動生成、林務部はDSMなし）──
        # 選ぶとすぐ取得が始まるので、プレビューの下にその取得元のタイルがある
        # ものだけを出す（黄色の網目と同じ範囲の判定。海外の公開 DEM と同じ）。
        nagano_items = []
        if self._mode == "dem" and self._canvas_overlaps_nagano():
            from .remote_coverage import available_shape_for_sentinel
            nagano_items = [
                entry for entry in self._NAGANO_ITEMS
                if available_shape_for_sentinel(entry[0], self._canvas, margin_tiles=0)
                is not None
            ]
        if nagano_items:
            sec_nagano = QtWidgets.QListWidgetItem("── Nagano Prefecture open-data DEM (Nagano) ──")
            sec_nagano.setFlags(Qt.ItemFlag.NoItemFlags)
            sec_nagano.setForeground(QColor("#7a4a1a"))
            f_nagano = QFont(); f_nagano.setBold(True)
            sec_nagano.setFont(f_nagano)
            self._list.addItem(sec_nagano)
            for sentinel, label, _url, _info in nagano_items:
                item = QtWidgets.QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, sentinel)
                f = QFont(); f.setBold(True)
                item.setFont(f)
                item.setForeground(QColor("#7a4a1a"))
                self._list.addItem(item)

        # ── WebODM Importer 管理データ（プロジェクトフォルダ内）──
        webodm_items = self._webodm_importer_dem_items(filter_on=filter_on)
        if webodm_items:
            section_kind = "DSM" if self._mode == "dsm" else "DTM"
            sec_webodm = QtWidgets.QListWidgetItem(f"── WebODM Importer {section_kind} ─────────────")
            sec_webodm.setFlags(Qt.ItemFlag.NoItemFlags)
            sec_webodm.setForeground(QColor("#4a4a8a"))
            f_webodm = QFont(); f_webodm.setBold(True)
            sec_webodm.setFont(f_webodm)
            self._list.addItem(sec_webodm)
            for dataset, kind, path in webodm_items:
                item = QtWidgets.QListWidgetItem(f"📁 {dataset} / {kind}")
                item.setData(Qt.ItemDataRole.UserRole, path)
                item.setToolTip(path)
                self._list.addItem(item)

    # ── アイテム選択 ─────────────────────────────────────────────

    def _on_selection_changed(self):
        items = self._list.selectedItems()
        if not items:
            self._btn_ok.setEnabled(False)
            self._btn_open_url.setVisible(False)
            self._selected_url = None
            self._lbl_info.setText("Select a file")
            return
        self._handle_single_item(items[0])

    def _handle_single_item(self, current):
        path = current.data(Qt.ItemDataRole.UserRole)
        # VS LP/Grid 自動取得
        if path == self.VS_LP_GRID_SENTINEL:
            self._lbl_info.setText(
                "Virtual Shizuoka LP/Grid 0.5m DTM — EPSG:6676, CC BY 4.0.\n"
                "Tiles will be automatically fetched from S3 for the current canvas extent.\n"
                "Coverage: Shizuoka prefecture (2019–2025)."
            )
            self._btn_ok.setEnabled(True)
            self._btn_open_url.setVisible(False)
            self._selected_url = None
            return
        # VS LP 自動取得 → DSM 変換
        if path == self.VS_LP_GROUND_SENTINEL:
            self._lbl_info.setText(
                "Virtual Shizuoka LP → DSM 0.5m — EPSG:6676, CC BY 4.0.\n"
                "LAS tiles (all-return) fetched from S3 and converted to DSM.\n"
                "Uses LP/Original where available (2021 中西部・2025), LP/Ground elsewhere (all-return).\n"
                "Coverage: Shizuoka prefecture (2019–2025)."
            )
            self._btn_ok.setEnabled(True)
            self._btn_open_url.setVisible(False)
            self._selected_url = None
            return

        # 長野県 DEM（選択可・キャンバス範囲から自動取得）
        for sentinel, _label, url, info_text in self._NAGANO_ITEMS:
            if path == sentinel:
                self._lbl_info.setText(info_text + f"\nSource: {url}")
                self._btn_ok.setEnabled(True)
                self._btn_open_url.setVisible(False)
                self._selected_url = None
                return

        # 海外の公開 DEM / DSM
        for _title, _bbox, _color, _dem_items, _dsm_items in self._REMOTE_REGIONS:
            for sentinel, _label, info_text in _dem_items + _dsm_items:
                if path == sentinel:
                    if sentinel == self.LINZ_DEM_SENTINEL:
                        from .dem_worker import LERC_MISSING_MESSAGE, gdal_has_lerc
                        if not gdal_has_lerc():
                            info_text += "\n" + LERC_MISSING_MESSAGE
                    self._lbl_info.setText(info_text)
                    self._btn_ok.setEnabled(True)
                    self._btn_open_url.setVisible(False)
                    self._selected_url = None
                    return

        # GSI タイルソース
        for sentinel, _label, info_text in self._GSI_ITEMS:
            if path == sentinel:
                self._lbl_info.setText(info_text + "  Extent will be automatically fetched from the preview canvas.")
                self._btn_ok.setEnabled(True)
                self._btn_open_url.setVisible(False)
                self._selected_url = None
                return
        # AWS Terrarium タイルソース
        for sentinel, _label, info_text in self._TERRARIUM_ITEMS:
            if path == sentinel:
                self._lbl_info.setText(info_text)
                self._btn_ok.setEnabled(True)
                self._btn_open_url.setVisible(False)
                self._selected_url = None
                return
        # Copernicus GLO-30 リンクアイテム
        for sentinel, _label, url, info_text in self._COPERNICUS_ITEMS:
            if path == sentinel:
                self._lbl_info.setText(info_text)
                self._btn_ok.setEnabled(False)
                self._selected_url = url
                self._btn_open_url.setVisible(True)
                return
        self._btn_open_url.setVisible(False)
        self._selected_url = None

        if os.path.isdir(path):
            self._inspect_dir_item(path)
            return

        if path.lower().endswith(".zip"):
            self._inspect_zip_item(path)
            return

        info = self._read_dem_extent(path)
        if info:
            xmin, ymin, xmax, ymax, wkt = info
            try:
                from osgeo import osr
                srs = osr.SpatialReference(wkt=wkt)
                auth = srs.GetAuthorityCode(None)
                crs_str = f"EPSG:{auth}" if auth else "Unknown CRS"
            except Exception:
                crs_str = "Unknown CRS"
            w = round(xmax - xmin, 1)
            h = round(ymax - ymin, 1)
            self._lbl_info.setText(
                f"Extent: X {xmin:.1f}–{xmax:.1f}  /  Y {ymin:.1f}–{ymax:.1f}"
                f"  ({w} × {h})  |  {crs_str}"
            )
        else:
            self._lbl_info.setText(os.path.basename(path))
        self._btn_ok.setEnabled(True)

    # ── ZIP 内容確認 ─────────────────────────────────────────────

    def _inspect_dir_item(self, dir_path):
        """ZIP結合フォルダ選択時の情報表示。"""
        project_dir = self._project_home_path()
        zips = sorted(
            f for f in os.listdir(dir_path)
            if f.lower().endswith(".zip")
            and not self._is_fol_source_path(os.path.join(dir_path, f), project_dir)
        )
        if not zips:
            self._lbl_info.setText("No ZIP files found")
            self._btn_ok.setEnabled(False)
            return
        dir_name = os.path.basename(dir_path)
        merged_name = f"merged_{dir_name}.tif"
        out_path = os.path.join(os.path.dirname(dir_path), merged_name)
        if os.path.exists(out_path):
            status = f"(already merged: will overwrite {merged_name})"
        else:
            status = f"→ will generate {merged_name}"
        self._lbl_info.setText(
            f"{len(zips)} ZIPs to merge  {status}\n"
            "⚠ Non-adjacent data may reduce analysis accuracy"
        )
        self._btn_ok.setEnabled(True)

    def _inspect_zip_item(self, zip_path):
        """ZIP選択時に中身を確認してinfo表示・OKボタン有効化を制御する。"""
        import zipfile as _zf
        try:
            with _zf.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
        except Exception as e:
            self._lbl_info.setText(f"Cannot open ZIP: {e}")
            self._btn_ok.setEnabled(False)
            return

        tif_name = self._select_zip_tif_name(names)
        txt_names = [n for n in names if n.lower().endswith("_dem.txt")]

        if tif_name:
            vsipath = f"/vsizip/{zip_path}/{tif_name}"
            info = self._read_dem_extent(vsipath)
            if info:
                xmin, ymin, xmax, ymax, wkt = info
                try:
                    from osgeo import osr
                    srs = osr.SpatialReference(wkt=wkt)
                    auth = srs.GetAuthorityCode(None)
                    crs_str = f"EPSG:{auth}" if auth else "Unknown CRS"
                except Exception:
                    crs_str = "Unknown CRS"
                w = round(xmax - xmin, 1)
                h = round(ymax - ymin, 1)
                self._lbl_info.setText(
                    f"[ZIP TIF] {tif_name}\n"
                    f"Extent: X {xmin:.1f}–{xmax:.1f}  /  Y {ymin:.1f}–{ymax:.1f}"
                    f"  ({w} × {h})  |  {crs_str}"
                )
            else:
                self._lbl_info.setText(f"[ZIP TIF] {tif_name}")
            self._btn_ok.setEnabled(True)

        elif txt_names:
            txt_name = txt_names[0]
            tif_name = os.path.splitext(txt_name)[0] + ".tif"
            tif_path = os.path.join(os.path.dirname(zip_path), tif_name)
            if os.path.exists(tif_path):
                info = self._read_dem_extent(tif_path)
                if info:
                    xmin, ymin, xmax, ymax, _ = info
                    w = round(xmax - xmin, 1)
                    h = round(ymax - ymin, 1)
                    self._lbl_info.setText(
                        f"[Converted] {tif_name}\n"
                        f"Extent: X {xmin:.1f}–{xmax:.1f}  /  Y {ymin:.1f}–{ymax:.1f}"
                        f"  ({w} × {h})  |  EPSG:6676"
                    )
                else:
                    self._lbl_info.setText(f"[Converted] {tif_name}")
            else:
                self._lbl_info.setText(
                    f"[XYZ DEM / EPSG:6676] {txt_name}\n"
                    f"→ will convert to {tif_name} on confirm"
                )
            self._btn_ok.setEnabled(True)

        else:
            expected = self._webodm_dem_relpath()
            self._lbl_info.setText(f"Unsupported ZIP format (no {expected} or _DEM.txt found)")
            self._btn_ok.setEnabled(False)

    # ── エクステント判定（VIRTUAL SHIZUOKA）────────────────────────

    def _canvas_overlaps_japan(self):
        """プレビューキャンバスの範囲が日本域と重なるか確認。"""
        if self._canvas is None or self._canvas.extent().isEmpty():
            return True
        try:
            wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
            canvas_crs = self._canvas.mapSettings().destinationCrs()
            xform = QgsCoordinateTransform(canvas_crs, wgs84, QgsProject.instance())
            ext84 = xform.transformBoundingBox(self._canvas.extent())
            lon_min, lat_min, lon_max, lat_max = self._JAPAN_BBOX_WGS84
            return not (
                ext84.xMaximum() < lon_min or ext84.xMinimum() > lon_max
                or ext84.yMaximum() < lat_min or ext84.yMinimum() > lat_max
            )
        except Exception:
            return True

    def _canvas_overlaps_bbox(self, bbox_wgs84):
        """プレビューキャンバスの範囲が WGS84 の bbox（lon_min, lat_min, lon_max, lat_max）と重なるか。"""
        if self._canvas is None or self._canvas.extent().isEmpty():
            return False
        try:
            wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
            canvas_crs = self._canvas.mapSettings().destinationCrs()
            xform = QgsCoordinateTransform(canvas_crs, wgs84, QgsProject.instance())
            ext84 = xform.transformBoundingBox(self._canvas.extent())
            lon_min, lat_min, lon_max, lat_max = bbox_wgs84
            return not (
                ext84.xMaximum() < lon_min or ext84.xMinimum() > lon_max
                or ext84.yMaximum() < lat_min or ext84.yMinimum() > lat_max
            )
        except Exception:
            return False

    def _canvas_overlaps_shizuoka(self):
        """プレビューキャンバスの範囲が VIRTUAL SHIZUOKA エリア（静岡県）と重なるか確認。"""
        if self._canvas is None or self._canvas.extent().isEmpty():
            return True  # 範囲不明の場合は表示する
        try:
            wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
            canvas_crs = self._canvas.mapSettings().destinationCrs()
            xform = QgsCoordinateTransform(canvas_crs, wgs84, QgsProject.instance())
            ext84 = xform.transformBoundingBox(self._canvas.extent())
            lon_min, lat_min, lon_max, lat_max = self._VS_BBOX_WGS84
            if (ext84.xMaximum() < lon_min or ext84.xMinimum() > lon_max
                    or ext84.yMaximum() < lat_min or ext84.yMinimum() > lat_max):
                return False
        except Exception:
            return True
        # 外接長方形の中でも、隣の県（長野・山梨・愛知・神奈川）だけを見ている
        # ことがある。選ぶとすぐ取得が始まるので、静岡県の県境で確かめる
        # （QLAE と同じ県境）。判定できないときは従来どおり表示する。
        from .remote_coverage import canvas_overlaps_region
        overlaps = canvas_overlaps_region("vs_lp", self._canvas)
        return True if overlaps is None else overlaps

    def _canvas_overlaps_nagano(self):
        """プレビューキャンバスの範囲が長野県DEMエリアと重なるか確認。"""
        if self._canvas is None or self._canvas.extent().isEmpty():
            return True  # 範囲不明の場合は表示する
        try:
            wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
            canvas_crs = self._canvas.mapSettings().destinationCrs()
            xform = QgsCoordinateTransform(canvas_crs, wgs84, QgsProject.instance())
            ext84 = xform.transformBoundingBox(self._canvas.extent())
            lon_min, lat_min, lon_max, lat_max = self._NAGANO_BBOX_WGS84
            return not (
                ext84.xMaximum() < lon_min or ext84.xMinimum() > lon_max
                or ext84.yMaximum() < lat_min or ext84.yMinimum() > lat_max
            )
        except Exception:
            return True

    # ── 決定 ─────────────────────────────────────────────────────

    def _on_accept(self, *_):
        items = self._list.selectedItems()
        if not items:
            return
        paths = [i.data(Qt.ItemDataRole.UserRole) for i in items if i.data(Qt.ItemDataRole.UserRole)]
        if not paths:
            return

        path = paths[0]

        # フォルダ選択 → 内部ZIP全件を結合
        if os.path.isdir(path):
            project_dir = self._project_home_path()
            zip_paths = sorted(
                os.path.join(path, f)
                for f in os.listdir(path)
                if f.lower().endswith(".zip")
                and not self._is_fol_source_path(os.path.join(path, f), project_dir)
            )
            if not zip_paths:
                return
            resolved = self._resolve_zip_paths(zip_paths, dir_path=path)
            if resolved is None:
                return
            self._selected_path = resolved

        # 単体ZIP
        elif path.lower().endswith(".zip"):
            resolved = self._zip_to_tif(path)
            if resolved is None:
                return
            self._selected_path = resolved

        else:
            self._selected_path = path

        QSettings().setValue(self._SK, self._current_dir)
        self.accept()

    def _resolve_zip_paths(self, zip_paths, dir_path=None):
        """複数ZIPを変換・結合して1枚のTIFパスを返す。失敗時None。
        dir_path: ZIPが入っているフォルダ（出力名・削除対象の決定に使用）
        """
        tif_paths = []
        for i, zp in enumerate(zip_paths):
            self._lbl_info.setText(f"Converting... ({i + 1}/{len(zip_paths)}) {os.path.basename(zp)}")
            QtWidgets.QApplication.processEvents()
            tif = self._zip_to_tif(zp)
            if tif is None:
                return None
            if not tif.startswith("/vsizip/") and not os.path.exists(tif):
                self._lbl_info.setText(f"Converted file not found: {os.path.basename(tif)}")
                return None
            tif_paths.append(tif)

        if len(tif_paths) == 1:
            return tif_paths[0]

        # 結合
        self._lbl_info.setText(f"{len(tif_paths)} files merging...")
        QtWidgets.QApplication.processEvents()
        folder = dir_path or os.path.dirname(zip_paths[0])
        dir_name = os.path.basename(folder)
        out_dir = os.path.dirname(folder)
        out_path = os.path.join(out_dir, f"merged_{dir_name}.tif")
        try:
            from osgeo import gdal
            gdal.UseExceptions()
            ds = gdal.Warp(out_path, tif_paths, format="GTiff")
            if ds is None:
                self._lbl_info.setText(f"Merge failed: {gdal.GetLastErrorMsg()}")
                return None
            ds = None
        except Exception as e:
            self._lbl_info.setText(f"Merge error: {e}")
            return None

        # フォルダ内の個別TIFを削除（/vsizipパスは物理ファイルなし）
        for p in tif_paths:
            if not p.startswith("/vsizip/") and os.path.isfile(p):
                try:
                    os.remove(p)
                except Exception:  # nosec B110
                    pass

        return out_path

    def _zip_to_tif(self, zip_path):
        """ZIPからDEMパスを解決する。TIF→vsizipパス、_DEM.txt→変換してTIFパスを返す。失敗時None。"""
        import zipfile as _zf
        try:
            with _zf.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                tif_name = self._select_zip_tif_name(names)
                txt_names = [n for n in names if n.lower().endswith("_dem.txt")]

                if tif_name:
                    return f"/vsizip/{zip_path}/{tif_name}"

                if txt_names:
                    txt_name = txt_names[0]
                    tif_name = os.path.splitext(txt_name)[0] + ".tif"
                    tif_path = os.path.join(os.path.dirname(zip_path), tif_name)
                    if os.path.exists(tif_path):
                        return tif_path
                    # 変換実行
                    self._lbl_info.setText("Converting... please wait")
                    QtWidgets.QApplication.processEvents()
                    import tempfile
                    with tempfile.TemporaryDirectory() as tmpdir:
                        zf.extract(txt_name, tmpdir)
                        txt_path = os.path.join(tmpdir, txt_name)
                        from osgeo import gdal
                        ds = gdal.Translate(
                            tif_path, txt_path,
                            outputSRS="EPSG:6676",
                            format="GTiff",
                        )
                        if ds is None:
                            self._lbl_info.setText("Conversion failed")
                            return None
                        ds = None
                    return tif_path

        except Exception as e:
            self._lbl_info.setText(f"ZIP error: {e}")
        return None

    def _open_selected_url(self):
        """選択中の VIRTUAL SHIZUOKA アイテムの URL をブラウザで開く。"""
        if self._selected_url:
            from qgis.PyQt.QtCore import QUrl
            from qgis.PyQt.QtGui import QDesktopServices
            QDesktopServices.openUrl(QUrl(self._selected_url))

    def selected_path(self):
        return self._selected_path

    def filter_active(self):
        return self._chk_filter.isChecked()


class LockedMapTool(QgsMapTool):
    """地図ロック中のマップツール。パン・ズームをすべて不可にする。"""

    def __init__(self, canvas):
        super().__init__(canvas)
        from qgis.PyQt.QtGui import QCursor
        self.setCursor(QCursor(Qt.CursorShape.ArrowCursor))
        # イベントフィルターでホイールイベントを消費（キャンバスのズームを阻止）
        canvas.viewport().installEventFilter(self)

    def removeFromCanvas(self):
        try:
            self.canvas().viewport().removeEventFilter(self)
        except Exception:  # nosec B110
            pass
        super().deactivate()

    def deactivate(self):
        try:
            self.canvas().viewport().removeEventFilter(self)
        except Exception:  # nosec B110
            pass
        super().deactivate()

    def eventFilter(self, obj, event):
        from qgis.PyQt.QtCore import QEvent
        if event.type() == QEvent.Type.Wheel:
            return True  # ホイールイベントを消費してズームを阻止
        return False

    def canvasPressEvent(self, event):
        pass  # パン開始を阻止

    def canvasMoveEvent(self, event):
        pass

    def canvasReleaseEvent(self, event):
        pass

    def wheelEvent(self, event):
        pass  # ズーム阻止


class ForestryOperationsLiteWindow(QtWidgets.QMainWindow):
    """コンテンツウィジェットをホストするだけの薄いトップレベルウィンドウ。
    QMainWindow は生成した時点で自動的にトップレベル化されるため、QWidgetを
    毎回Windowフラグ・HWNDオーナー関係の解除で矯正し続ける必要がない
    （kozu_xml_integrator の KozuMainWindow と同じ方式）。"""

    _STARTUP_ASPECT_RATIO = 1.842
    _STARTUP_WIDTH_PADDING = 1.03

    def __init__(self, content, parent=None):
        super().__init__(parent)
        use_plugin_font(self)
        if sys.platform == "darwin":
            # macOS: Qt は普通の窓を全画面の「主」窓（NSWindowCollectionBehavior
            # FullScreenPrimary）にするため、QGIS が全画面のとき FOL が別の全画面
            # スペースに出る。CustomizeWindowHint を付けると「補助」窓になり、
            # 全画面の QGIS と同じスペースに出る（緑のボタンは全画面でなく拡大）。
            # CustomizeWindowHint を付けるとタイトルバーとボタンの指定が要る。
            # 既定のフラグに足すと WindowFullscreenButtonHint（全画面ボタン）が
            # 残り「主」窓のままになるので、QLAE と同じく一から組み立てる。
            self.setWindowFlags(
                Qt.WindowType.Window
                | Qt.WindowType.CustomizeWindowHint
                | Qt.WindowType.WindowTitleHint
                | Qt.WindowType.WindowSystemMenuHint
                | Qt.WindowType.WindowMinMaxButtonsHint
                | Qt.WindowType.WindowCloseButtonHint
            )
        self.content = content
        self.setCentralWidget(content)
        self.setWindowTitle(content.windowTitle())
        # 未設定だとQGIS本体のアイコンがタイトルバー/タスクバーに出てしまうため、
        # プラグイン自身のicon.pngを明示的に設定する（shinrinbo_code_converter の
        # ShinrinboDialog と同じ方式）。
        self.setWindowIcon(QIcon(os.path.join(os.path.dirname(__file__), "icon.png")))
        content_min_width = max(
            content.minimumWidth(),
            content.minimumSizeHint().width(),
        )
        startup_width = round(max(1200, content_min_width) * self._STARTUP_WIDTH_PADDING)
        startup_height = max(600, round(startup_width / self._STARTUP_ASPECT_RATIO))
        self.setMinimumSize(max(900, content_min_width), 600)
        self.resize(startup_width, startup_height)
        # キー操作：Esc は全画面（最大化）をやめて元の大きさに戻すだけ（閉じない。
        # 解析・取得の最中に押しても止まらないように）。閉じるのは Ctrl+W（macOS
        # では Qt が Cmd+W に読み替える）で、× と同じ閉じ方。標準キーの Close は
        # 一つ目の割り当てしか使われず、Windows ではそれが Ctrl+F4 になるため
        # Ctrl+W を直接指定する。
        # どちらも FOL の窓が前面のときだけ効き、FOL が開くメッセージ等の中の
        # Esc はそちらを閉じる。
        self._esc_shortcut = QtWidgets.QShortcut(
            QKeySequence(Qt.Key.Key_Escape), self)
        self._esc_shortcut.activated.connect(self._leave_fullscreen)
        self._close_shortcut = QtWidgets.QShortcut(
            QKeySequence("Ctrl+W"), self)
        self._close_shortcut.activated.connect(self.close)

    def _leave_fullscreen(self):
        if self.isFullScreen() or self.isMaximized():
            self.showNormal()

    def changeEvent(self, event):
        """ネイティブの最大化/復元（タイトルバーの最大化ボタン・ダブルクリック）
        が起きたら、コンテンツ側の Fullscreen チェックボックスを実状態へ追従させる。
        WindowStateChange はトップレベルであるこのウィンドウ側で受け取る。"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            # 後ろに回った: 移った先が決まってから見る（FOL の中の窓なら何もしない）
            QTimer.singleShot(0, self._on_left_behind)
        if event.type() == QEvent.Type.WindowStateChange and self.isMinimized():
            self.content._expand_run_group_in_panel()
        if event.type() == QEvent.Type.WindowStateChange:
            cb = getattr(self.content, "chkFullscreen", None)
            if cb is not None:
                with QSignalBlocker(cb):
                    cb.setChecked(self.isMaximized())

    def _on_left_behind(self):
        """FOL の窓から別の窓（QGIS 本体・ほかのアプリ）へ移ったら、Run のグループを開く。"""
        if self.isActiveWindow():
            return
        active = QtWidgets.QApplication.activeWindow()
        widget = active
        while widget is not None:
            if widget is self:
                return  # FOL の中の確認の窓など
            widget = widget.parentWidget()
        self.content._expand_run_group_in_panel()

    def closeEvent(self, event):
        # コンテンツ側の後片付け（設定保存・シグナル切断等）をそのまま再利用する。
        # content は埋め込み済みでトップレベルではないため、ネイティブのクローズ
        # イベントは自動では content に届かない。
        self.content.closeEvent(event)
        if not event.isAccepted():
            return
        super().closeEvent(event)


class ForestryOperationsLiteDockWidget(QtWidgets.QWidget, FORM_CLASS):
    closingPlugin = pyqtSignal()

    @property
    def _terrain_loader(self):
        return getattr(self, "_terrain_loader_value", None)

    @_terrain_loader.setter
    def _terrain_loader(self, loader):
        self._terrain_loader_value = loader
        self._show_dem_dsm_coverage("dem")
        self._sync_dem_ready_state()
        self._set_coverage_suppressed(loader is None)
        self._update_snap_state()

    @property
    def _dsm_loader(self):
        return getattr(self, "_dsm_loader_value", None)

    @_dsm_loader.setter
    def _dsm_loader(self, loader):
        self._dsm_loader_value = loader
        self._show_dem_dsm_coverage("dsm")

    # 取得元の選択（センチネルかファイルのパス）。表示は読み込み済みの DEM/DSM に従う。
    @property
    def _dem_path(self):
        return getattr(self, "_dem_path_value", "")

    @_dem_path.setter
    def _dem_path(self, path):
        changed = path != getattr(self, "_dem_path_value", "")
        self._dem_path_value = path
        if changed:
            self._refresh_chosen_coverage()
            self._update_preview_title()

    # 選んでいる解析（番号か archive/<名前>）。変わったら、Layer Settings の
    # CS Map / CS Valley をその解析のものにする（切り替えの処理が終わってから）。
    @property
    def _active_analysis_key(self):
        return getattr(self, "_active_analysis_key_value", None)

    @_active_analysis_key.setter
    def _active_analysis_key(self, key):
        changed = key != getattr(self, "_active_analysis_key_value", None)
        self._active_analysis_key_value = key
        self._update_close_run_state()
        if not changed:
            return
        timer = getattr(self, "_cs_choices_timer", None)
        if timer is None:
            timer = self._cs_choices_timer = QTimer(self)
            timer.setSingleShot(True)
            timer.setInterval(0)
            timer.timeout.connect(self._sync_cs_choices)
        timer.start()

    def _sync_cs_choices(self):
        # 選択肢が前の解析のままのとき、または CS Map / CS Valley を選んでいる
        # （覚えている）ときは、選択肢を作り直して描き直す（描くファイルが変わる）
        selected = any((c.currentData() or "").startswith(_CS_MAP_CHOICE_PREFIX)
                       for c in (self.cmbBackgroundLayer, self.cmbTileLayer))
        if (selected or self._cs_wanted
                or getattr(self, "_cs_choices_key", None) != self._active_analysis_key):
            self._refresh_layer_combos()

    @property
    def _dsm_path(self):
        return getattr(self, "_dsm_path_value", "")

    @_dsm_path.setter
    def _dsm_path(self, path):
        changed = path != getattr(self, "_dsm_path_value", "")
        self._dsm_path_value = path
        if changed:
            self._refresh_chosen_coverage()

    def _refresh_chosen_coverage(self):
        if getattr(self, "_dem_coverage_overlay", None) is None:
            return
        self._show_dem_dsm_coverage("dem")
        self._show_dem_dsm_coverage("dsm")

    def _refresh_fetched_coverage(self):
        """保存済みタイルだけでは表示せず、設定中の DEM/DSM の範囲を示す。"""
        self._refresh_chosen_coverage()

    def _on_application_state_changed(self, state):
        """QGIS に戻ったとき（アプリが前面になったとき）、手で消したファイルに合わせる。

        - 解析（番号のフォルダ・Named Export）が増えた・減ったときは、一覧を
          作り直して整理する（選んでいる解析はそのまま）。
        - 選んでいる解析の CS Map / CS Valley を手で消したときは、Layer Settings の
          選択肢を作り直す。
        - 範囲表示は設定中の DEM/DSM に合わせる。
        取得・解析・書き出しの途中は、作りかけのファイルを消さないよう何もしない。
        """
        if state != Qt.ApplicationState.ApplicationActive:
            return
        if getattr(self, "_dem_coverage_overlay", None) is None:
            return
        if (self._analysis_worker is not None or self._dem_worker is not None
                or self._side_jobs):
            return
        try:
            on_disk = (list(reversed(self._scan_analysis_numbers())),
                       [self._archive_key(name) for name in self._scan_archives()])
        except Exception:  # nosec B110  読めないときは一覧に触らない
            on_disk = None
        # 解析の CS Map / CS Valley を手で消したときは、Layer Settings の選択肢を作り直す
        if self._cs_map_choices_changed():
            self._refresh_layer_combos()
        if on_disk is not None and on_disk != self._analysis_combo_entries():
            self._refresh_analysis_combo(select_latest=False)
            return  # 範囲の読み直しも済んでいる
        self._refresh_fetched_coverage()

    def _analysis_combo_entries(self):
        """解析番号コンボにいま並んでいる（番号, Named Export のキー）。"""
        numbers, archives = [], []
        in_archives = False
        for i in range(1, self.cmbAnalysisNumber.count()):
            data = self.cmbAnalysisNumber.itemData(i)
            if data is None:
                in_archives = True
                continue
            (archives if in_archives else numbers).append(data)
        return numbers, archives

    def _show_dem_dsm_coverage(self, which):
        """解析用に読み込んだデータだけを範囲表示する。"""
        if which == "dem":
            loader = getattr(self, "_terrain_loader_value", None)
            overlay = getattr(self, "_dem_coverage_overlay", None)
        else:
            loader = getattr(self, "_dsm_loader_value", None)
            overlay = getattr(self, "_dsm_coverage_overlay", None)
        if overlay is not None:
            if loader is not None:
                overlay.set_loader(loader)
            else:
                overlay.set_loader(None)
        self._sync_remote_coverage_exclusions()
        self._schedule_remote_coverage_update()

    def _open_output_folder(self):
        """今のプロジェクトの出力先（forestry_operations_lite フォルダ）を開く。"""
        if not QgsProject.instance().homePath():
            return
        try:
            folder = self._terrain_output_dir()
        except OSError as e:
            QtWidgets.QMessageBox.warning(self, "Open folder", f"Could not open the folder:\n{e}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _set_coverage_suppressed(self, suppressed):
        """取得範囲の網目（黄・青・緑）をまとめて隠す／戻す。

        解析を見ている間（解析の完了・解析番号の選択）は隠す。戻すのは Data Area
        ボタン。DEM・DSM の Clear でも隠す。解析レイヤーの
        ボタンを全部オフにしても戻さない。状態は保存しない（DEM を復元できれば開き直したときに表示）。
        Data Area ボタンの ON/OFF は網目の表示と常にそろえる。"""
        suppressed = bool(suppressed or self._terrain_loader is None)
        button = getattr(self, "btnDataArea", None)
        if button is not None and button.isChecked() == bool(suppressed):
            with QSignalBlocker(button):
                button.setChecked(not suppressed)
        for name in ("_remote_coverage_overlay", "_dem_coverage_overlay",
                     "_dsm_coverage_overlay"):
            overlay = getattr(self, name, None)
            if overlay is not None:
                overlay.set_suppressed(suppressed)
        self._coverage_shown = not suppressed
        self._update_preview_title()

    def _sync_dem_ready_state(self):
        """DEM 未設定時は、範囲の再表示と解析の開始を無効にする。"""
        ready = self._terrain_loader is not None
        button = getattr(self, "btnDataArea", None)
        if button is not None:
            button.setEnabled(ready)
        button = getattr(self, "btnRunAnalysis", None)
        if button is not None:
            busy = (getattr(self, "_dem_loading", False)
                    or getattr(self, "_dsm_loading", False)
                    or getattr(self, "_analysis_worker", None) is not None
                    or getattr(self, "_vs_exporting", False))
            button.setEnabled(ready and not busy)

    def _sync_remote_coverage_exclusions(self):
        overlay = getattr(self, "_remote_coverage_overlay", None)
        if overlay is not None:
            # 黄色の網目は、選んでいる DEM・DSM の範囲
            # では出さない
            overlay.set_exclusion_loaders(
                (getattr(self, "_terrain_loader_value", None),
                 getattr(self, "_dsm_loader_value", None)),
                ())

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.setupUi(self)
        # QGIS のフォントサイズ設定に関係なく一つの大きさで表示する（ui_fonts）。
        # 部品の大きさを測る _build_extended_ui より先に付ける。
        use_plugin_font(self)

        self.preview_canvas = None
        self._host_window = None  # ForestryOperationsLiteWindow（表示用のトップレベルホスト）
        self._added_to_main_window = False
        self._analysis_worker = None  # 実行中の TerrainAnalysisWorker
        self._analysis_ctx = None     # その実行の後処理に要る値（dict）
        self._dem_worker = None       # 実行中の DemJobWorker（DEM 取得）
        self._dem_job_ctx = None      # その取得の後処理に要る値（dict）
        self._side_jobs = {}          # 書き出し等のワーカー {name: ctx}（CS Map / VS / 背景地形）

        self._initializing = True     # 起動時の表示が整うまで True
        self._elev_tile_cache = {}    # {(url_template, zoom, x, y): QImage}
        self._map_locked = False          # 地図ロック状態
        self._lock_analysis_extent = None # ロック時の解析範囲（QgsRectangle）
        self._analysis_combo_change = None  # コンボの操作 (前の解析, 切り替わったか)
        self._locked_tool = None          # LockedMapTool インスタンス
        self._pending_apply_layer_display = False
        self._post_init_scheduled = False
        self._terrain_project_update_depth = 0
        self._apply_japanese_base_labels()
        self._build_extended_ui()
        self._connect_extended_signals()
        self._refresh_layer_combos()
        # プロジェクトの開く・保存・クリア（closeEvent で外し、開き直すときに
        # initialize_window_mode でつなぎ直す）
        self._project_signals_connected = False
        self._connect_project_signals()
        self._load_settings()
        self._restore_last_analysis_settings()
        self._restore_layer_combos_from_project()  # プロジェクト組み込み設定を優先適用
        # 前から残っている Run のグループは、開くか聞くまで片付けない
        self._hold_previous_run_groups()
        # 起動時点で既存の解析結果を選択可能にする（呼ばないと解析番号コンボが
        # 空のままで、読込ボタンもグレーアウトしたまま = 起動直後は選択できない）
        self._refresh_analysis_combo(select_latest=False)
        # Named Export から解析番号へ戻るときの、解析番号の表示の設定（初めは開いたときのもの）
        self._run_display_snapshot = self._run_display_snapshot_data()
        self._update_cs_products_state()

    def changeEvent(self, event):
        """ネイティブの最大化/復元（タイトルバーの最大化ボタン・ダブルクリック）
        が起きたら、本体の Fullscreen チェックボックスを実状態へ追従させる。
        3つの入口（最大化ボタン・タイトルバーのダブルクリック・チェックボックス）
        が同じ1つのウィンドウ状態を指すようにする。"""
        if event.type() == QEvent.Type.WindowStateChange:
            cb = getattr(self, "chkFullscreen", None)
            if cb is not None:
                with QSignalBlocker(cb):
                    cb.setChecked(self.isMaximized())
        super().changeEvent(event)

    def _show_as_window(self):
        """kozu_xml_integrator と同じ方式：QMainWindow でホストして自動的に
        トップレベル化する。QWidget自身をWindowフラグ・HWNDオーナー解除で
        毎回矯正する必要がない（parent無しならそもそもオーナー関係が発生しない）。"""
        first_time = self._host_window is None
        if first_time:
            import sys
            parent = None if sys.platform.startswith('win') else self.iface.mainWindow()
            self._host_window = ForestryOperationsLiteWindow(self, parent=parent)
        win = self._host_window
        if win.isMinimized():
            # Remove only the minimized bit so a window minimized from a
            # maximized state returns maximized instead of becoming normal.
            state = win.windowState()
            win.setWindowState(
                (state & ~Qt.WindowState.WindowMinimized)
                | Qt.WindowState.WindowActive)
        win.show()
        win.raise_()
        win.activateWindow()

    def _ensure_alt_tab_visible(self):
        """フロート時のウィンドウ種別はデフォルトで Qt::Tool になり、
        Windowsの仕様上Alt+Tabの対象から除外される。通常のWindowに変更し、
        Qtがメインウィンドウにセットするオーナー関係も解除してAlt+Tab対象にする。
        再表示時にQt/OS側で属性が戻ることがあるため、表示のたびに再適用する。"""
        geometry = self.geometry()
        self.setWindowFlag(Qt.WindowType.Tool, False)
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.show()
        if geometry.isValid():
            self.setGeometry(geometry)
        self._detach_native_window_owner()

    def _detach_native_window_owner(self):
        """QtがメインウィンドウをオーナーにセットするHWNDを解除する
        （Windowsはowned windowをAlt+Tabから除外するため）。"""
        import sys
        if not sys.platform.startswith("win"):
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            set_long_ptr = getattr(
                user32, "SetWindowLongPtrW", user32.SetWindowLongW
            )
            get_long_ptr = getattr(
                user32, "GetWindowLongPtrW", user32.GetWindowLongW
            )
            hwnd = int(self.winId())
            gwlp_hwndparent = -8
            gwl_exstyle = -20
            ws_ex_appwindow = 0x00040000
            ws_ex_toolwindow = 0x00000080
            # NOSIZE|NOMOVE|NOZORDER|FRAMECHANGED
            swp_flags = 0x0001 | 0x0002 | 0x0004 | 0x0020

            set_long_ptr(hwnd, gwlp_hwndparent, 0)
            ex_style = get_long_ptr(hwnd, gwl_exstyle)
            ex_style = (ex_style | ws_ex_appwindow) & ~ws_ex_toolwindow
            set_long_ptr(hwnd, gwl_exstyle, ex_style)
            user32.SetWindowPos(hwnd, None, 0, 0, 0, 0, swp_flags)
        except (OSError, AttributeError, ValueError):
            pass

    def _toggle_floating_fullscreen(self, checked):
        """独立ウィンドウをネイティブの最大化/通常状態で切り替える。
        タイトルバーの最大化ボタン・ダブルクリックと同じ1状態を操作する。
        ホストウィンドウは QMainWindow で parent無し（Windows）のため、
        Qtがオーナーを再設定してAlt+Tabから外れる問題自体が起きず、
        HWNDオーナーの再解除は不要。"""
        win = self._host_window
        if win is None or not win.isVisible():
            return
        if checked and not win.isMaximized():
            win.showMaximized()
        elif not checked and win.isMaximized():
            win.showNormal()

    def _apply_japanese_base_labels(self):
        self.setWindowTitle("Forestry Operations Lite")
        self.grpTerrain.setTitle("Terrain Source")
        self.lblStatus.setText("Ready")

    def _build_extended_ui(self):
        while self.verticalLayout.count():
            item = self.verticalLayout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)

        # ── 解析データ表示管理ウィジェットを先行作成 ──────────────────
        # （_build_terrain_tab より前に作る必要があるため）
        self.btnTerrainToggle = QtWidgets.QPushButton("Analysis Data")
        self.btnTerrainToggle.setCheckable(True)
        self.btnTerrainToggle.setChecked(True)
        self.btnTerrainToggle.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnTerrainToggle.setToolTip("Toggle all analysis layers (preserves individual state)")

        self.chkLoadStability  = QtWidgets.QPushButton("Slope Stability")
        self.chkLoadValley     = QtWidgets.QPushButton("Valley Terrain")
        self.chkLoadWetland    = QtWidgets.QPushButton("Wetland Terrain")
        self.chkLoadFlow       = QtWidgets.QPushButton("Flow Estimation")
        self.chkLoadIntegrated = QtWidgets.QPushButton("Risk Off")
        for _b in (self.chkLoadStability, self.chkLoadValley,
                   self.chkLoadWetland, self.chkLoadFlow, self.chkLoadIntegrated):
            _b.setCheckable(True)
            _b.setEnabled(False)   # 解析データが存在するまでグレーアウト
            _b.setStyleSheet(self._BTN_STYLE_NORMAL)
            _b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chkLoadIntegrated.setToolTip(
            "Cycle: Risk Off → Overall Risk → High Risk")
        # 幅は最長ラベルで固定する（Analysis Layer Display に置いた後で測る）。
        self.btnTerrainToggle.setStyleSheet(
            "QPushButton{padding:2px 10px;}"
            "QPushButton:checked{background:#f0ff1a;color:#222;"
            "border:1px solid #b8a010;border-radius:3px;}"
        )

        def _make_opacity_spin(default=70):
            sp = QtWidgets.QSpinBox()
            sp.setRange(0, 100)
            sp.setValue(default)
            sp.setSuffix("%")
            sp.setFixedWidth(54)
            sp.setToolTip("Opacity (0=opaque, 100=transparent)")
            return sp
        self.spinOpacityStability  = _make_opacity_spin()
        self.spinOpacityValley     = _make_opacity_spin()
        self.spinOpacityWetland    = _make_opacity_spin()
        self.spinOpacityFlow       = _make_opacity_spin()
        self.spinOpacityIntegrated = _make_opacity_spin()

        # 背景地形（Hillshade / Elevation color relief）。Terrain Data タブの
        # チェックで表示/非表示を切り替えるため既定では非表示にしておく。
        self.chkLoadHillshade  = QtWidgets.QPushButton("Hillshade (DTM)")
        self.chkLoadElevRelief = QtWidgets.QPushButton("Elevation Background")
        for _b in (self.chkLoadHillshade, self.chkLoadElevRelief):
            _b.setCheckable(True)
            _b.setEnabled(False)   # 解析データが存在するまでグレーアウト
            _b.setStyleSheet(self._BTN_STYLE_NORMAL)
            _b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            _b.setVisible(False)
        self.spinOpacityHillshade  = _make_opacity_spin(default=60)
        self.spinOpacityElevRelief = _make_opacity_spin(default=60)
        for _sp in (self.spinOpacityHillshade, self.spinOpacityElevRelief):
            _sp.setVisible(False)

        def _make_filter_btn():
            b = QtWidgets.QPushButton("off")
            b.setFixedWidth(32)
            b.setCheckable(False)
            b.setToolTip("low: fade low values / mid: transparent below median / off: no filter")
            b.setStyleSheet("font-size:8pt; padding:1px 2px;")
            return b
        self.btnFilterWetland = _make_filter_btn()
        self.btnFilterFlow    = _make_filter_btn()
        self.btnFlowBuffer = QtWidgets.QPushButton("Buffer: Off")
        self.btnFlowBuffer.setToolTip("Apply blur to flow layer: Off→Low→High")
        self.btnFlowBuffer.setStyleSheet("font-size:8pt; padding:1px 2px;")
        # 幅は最長ラベルで固定する（Analysis Layer Display に置いた後で測る）。

        self.lblLoadStatus = QtWidgets.QLabel("")
        self.lblLoadStatus.setStyleSheet("color:#555;font-size:8pt;")
        # 1行目の空きいっぱいを使い、長い文は端を切る（文の長さで行＝右パネルの
        # 最小幅を広げない）。全文はツールチップで見られるようにする。
        self.lblLoadStatus.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored,
                                         QtWidgets.QSizePolicy.Policy.Preferred)

        # 解析番号セレクタ（解析データの表示管理 Row1）
        self.cmbAnalysisNumber = QtWidgets.QComboBox()
        self.cmbAnalysisNumber.addItem("Select Run", None)
        self.cmbAnalysisNumber.setFixedWidth(180)
        self.cmbAnalysisNumber.setToolTip("Select analysis run to display")
        self.btnRefreshAnalysis = QtWidgets.QPushButton("↺")
        self.btnRefreshAnalysis.setFixedWidth(28)
        self.btnRefreshAnalysis.setToolTip("Refresh analysis list")

        self.mainSplitter = QtWidgets.QSplitter(Qt.Orientation.Horizontal, self)
        self.leftPane = QtWidgets.QWidget(self.mainSplitter)
        self.rightPane = QtWidgets.QWidget(self.mainSplitter)
        self.leftPane.setMinimumWidth(480)
        self.leftPane.setMaximumWidth(480)
        left_layout = QtWidgets.QVBoxLayout(self.leftPane)
        right_layout = QtWidgets.QVBoxLayout(self.rightPane)

        self.grpPreviewCanvas = QtWidgets.QGroupBox(self._PREVIEW_TITLE)
        preview_layout = QtWidgets.QVBoxLayout(self.grpPreviewCanvas)
        self.preview_canvas = QgsMapCanvas(self)
        self.preview_canvas.setCanvasColor(Qt.GlobalColor.white)
        # 並列描画とレイヤー画像の使い回し（QgsMapCanvas の既定はどちらもオフ）。
        # 使い回すので、レイヤーの見た目を変えたら triggerRepaint() が要る。
        self.preview_canvas.setParallelRenderingEnabled(True)
        self.preview_canvas.setCachingEnabled(True)
        self.preview_canvas.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding
        )
        # キーボードフォーカスを有効化（矢印キーパンのため）
        self.preview_canvas.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        preview_layout.addWidget(self.preview_canvas)
        # 凡例（Slope Stability / Overall Risk / High Risk）：見出し行の右端に重ねる。
        # 表示レイヤーが入れ替わったとき（layersChanged）と透過率の変更で作り直す。
        self._preview_legend = PreviewLegend(self.grpPreviewCanvas)
        self._legend_value_cache = {}
        self.grpPreviewCanvas.installEventFilter(self)
        self.preview_canvas.layersChanged.connect(self._update_preview_legend)

        # デフォルトツール: ドラッグ・スクロール・矢印キーでのパン/ズーム
        self._pan_tool = PreviewPanTool(self.preview_canvas)
        self.preview_canvas.setMapTool(self._pan_tool)

        # 中心十字線オーバーレイ
        self._crosshair = CrosshairOverlay(self.preview_canvas)
        self._crosshair.raise_()

        # 海外公開DEMと長野県DEMの取得可能範囲。取得前は黄色で示す（海外は粗い網目、長野は種類ごとに一方向の斜線）。読み込み後は
        # その部分を除き、下の青DEM・緑DSMの実取得範囲を優先する。
        from .raster_coverage_overlay import (
            COVERAGE_HALO_COLOR,
            COVERAGE_HALO_PX,
            RasterCoverageOverlay,
        )
        self._remote_coverage_overlay = RasterCoverageOverlay(
            self.preview_canvas, QColor(224, 174, 0), directions=(1, -1),
            line_halo_color=QColor(COVERAGE_HALO_COLOR),
            line_halo_px=COVERAGE_HALO_PX)
        self._remote_coverage_timer = QTimer(self)
        self._remote_coverage_timer.setSingleShot(True)
        self._remote_coverage_timer.setInterval(180)
        self._remote_coverage_timer.timeout.connect(self._update_remote_coverage_overlay)
        self.preview_canvas.extentsChanged.connect(self._remote_coverage_timer.start)

        # 読み込み済みDEM/DSMの範囲。単独では一方向の細い斜線、重なる場所だけ
        # 青と緑の線が網目になる。背景地図を隠さないよう20px間隔で描く。
        self._dem_coverage_overlay = RasterCoverageOverlay(
            self.preview_canvas, QColor(36, 116, 216), direction=1,
            line_halo_color=QColor(COVERAGE_HALO_COLOR),
            line_halo_px=COVERAGE_HALO_PX)
        self._dsm_coverage_overlay = RasterCoverageOverlay(
            self.preview_canvas, QColor(22, 134, 78), direction=-1,
            line_halo_color=QColor(COVERAGE_HALO_COLOR),
            line_halo_px=COVERAGE_HALO_PX)

        _ps = "QLabel{border:1px solid palette(mid);padding:0 4px;font-size:9pt;}"
        _ts = "QLabel{font-size:9pt;}"
        self.lblPreviewStatus = QtWidgets.QLabel("---")
        self.lblPreviewStatusScale = QtWidgets.QLabel("---")
        self.lblPreviewStatusCrs = QtWidgets.QLabel("---")
        self.lblPreviewStatusArea = QtWidgets.QLabel("---")
        for _l in (self.lblPreviewStatus, self.lblPreviewStatusScale,
                   self.lblPreviewStatusCrs, self.lblPreviewStatusArea):
            _l.setStyleSheet(_ps)
            _l.setFixedHeight(20)
        # ステータスバー
        _sb = QtWidgets.QWidget()
        _sb.setFixedHeight(22)
        _sbl = QtWidgets.QHBoxLayout(_sb)
        _sbl.setContentsMargins(0, 1, 0, 1)
        _sbl.setSpacing(4)
        self._lbl_center_prefix = QtWidgets.QLabel("Center:")
        self._lbl_scale_prefix  = QtWidgets.QLabel("Scale:")
        self._lbl_crs_prefix    = QtWidgets.QLabel("CRS:")
        self._lbl_area_prefix   = QtWidgets.QLabel("Area:")
        for _prefix_lbl, _val in (
            (self._lbl_center_prefix, self.lblPreviewStatus),
            (self._lbl_scale_prefix,  self.lblPreviewStatusScale),
            (self._lbl_area_prefix,   self.lblPreviewStatusArea),
            (self._lbl_crs_prefix,    self.lblPreviewStatusCrs),
        ):
            _prefix_lbl.setStyleSheet(_ts)
            _prefix_lbl.setFixedHeight(20)
            _sbl.addWidget(_prefix_lbl)
            _sbl.addWidget(_val)
            _sbl.addSpacing(8)
        _sbl.addStretch(1)
        self.lblPluginCredit = QtWidgets.QLabel("Developed by Avid Tree Work")
        self.lblPluginCredit.setStyleSheet("color: #888; font-size: 8pt;")
        self.lblPluginCredit.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        _sbl.addWidget(self.lblPluginCredit)
        preview_layout.addWidget(_sb)

        self.chkStandaloneWindow = QtWidgets.QCheckBox("Open in standalone window")
        self.chkStandaloneWindow.setChecked(True)
        self.chkStandaloneWindow.hide()

        self.grpLayers = QtWidgets.QGroupBox("Layer Settings")
        layer_layout = QtWidgets.QGridLayout(self.grpLayers)
        self.cmbBackgroundLayer = QtWidgets.QComboBox()
        self.cmbTileLayer = QtWidgets.QComboBox()
        self.cmbGpkgLayer = QtWidgets.QComboBox()
        for _cmb in (self.cmbBackgroundLayer, self.cmbTileLayer, self.cmbGpkgLayer):
            _cmb.setMaximumWidth(200)
        self.btnRefreshLayerList = QtWidgets.QPushButton("Refresh Layers")

        # 解析データの表示管理 Row2 で使うレイヤー表示管理ウィジェット（ここで先行作成）
        self.btnGpkgLayerVis = QtWidgets.QPushButton("GPKG")
        self.btnTileLayerVis = QtWidgets.QPushButton("Tile")
        self.btnBgLayerVis   = QtWidgets.QPushButton("Background")
        for _b in (self.btnGpkgLayerVis, self.btnTileLayerVis, self.btnBgLayerVis):
            _b.setCheckable(True)
            _b.setChecked(True)
            _b.setStyleSheet(self._BTN_STYLE_LAYER)
            _b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.spinGpkgOpacity = QtWidgets.QSpinBox()
        self.spinGpkgOpacity.setRange(0, 100)
        self.spinGpkgOpacity.setValue(100)
        self.spinGpkgOpacity.setSuffix("%")
        self.spinGpkgOpacity.setFixedWidth(54)
        self.spinGpkgOpacity.setToolTip("GPKG layer opacity")
        self.spinTileOpacity = QtWidgets.QSpinBox()
        self.spinTileOpacity.setRange(0, 100)
        self.spinTileOpacity.setValue(60)
        self.spinTileOpacity.setSuffix("%")
        self.spinTileOpacity.setFixedWidth(54)
        self.spinTileOpacity.setToolTip("Tile layer opacity")
        self.spinBgOpacity = QtWidgets.QSpinBox()
        self.spinBgOpacity.setRange(0, 100)
        self.spinBgOpacity.setValue(100)
        self.spinBgOpacity.setSuffix("%")
        self.spinBgOpacity.setFixedWidth(54)
        self.spinBgOpacity.setToolTip("Background map opacity")

        # Row 0: GPKGレイヤ | combo
        layer_layout.addWidget(QtWidgets.QLabel("GPKG Layer"),  0, 0)
        layer_layout.addWidget(self.cmbGpkgLayer,               0, 1)
        # Row 1: タイルレイヤ | combo
        layer_layout.addWidget(QtWidgets.QLabel("Tile Layer"), 1, 0)
        layer_layout.addWidget(self.cmbTileLayer,               1, 1)
        # Row 2: 背景地図 | combo
        layer_layout.addWidget(QtWidgets.QLabel("Background Map"),    2, 0)
        layer_layout.addWidget(self.cmbBackgroundLayer,         2, 1)
        # Row 3: 更新ボタン（span 2）
        layer_layout.addWidget(self.btnRefreshLayerList,        3, 0, 1, 2)
        layer_layout.setColumnStretch(1, 1)

        # ── CS Map / CS Valley（解析のときに作る。解析フォルダに入る）────────
        self.grpCsProducts = QtWidgets.QGroupBox("CS Map Products")
        # 余白・並べ方は Background Terrain Products と同じにして、チェックの位置を揃える
        cs_lay = QtWidgets.QVBoxLayout(self.grpCsProducts)
        self.chkCsMap = QtWidgets.QCheckBox("CS Map")
        self.chkCsMap.setToolTip(
            "Create a CS-style terrain map on Run Analysis, from the analysis DEM. "
            "It is kept with the analysis run.")
        self.chkCsValley = QtWidgets.QCheckBox("CS Valley")
        self.chkCsValley.setToolTip(
            "Create the CS Map with only its valleys kept (the rest stays faint) "
            "on Run Analysis. It is kept with the analysis run.")
        cs_row1 = QtWidgets.QHBoxLayout()
        cs_row1.addWidget(self.chkCsMap)
        cs_row1.addWidget(self.chkCsValley)
        cs_lay.addLayout(cs_row1)
        self.chkCsMapAddTile = QtWidgets.QCheckBox("Set As Layer")
        self.chkCsMapAddTile.setChecked(True)
        self.chkCsMapAddTile.setToolTip(
            "After Run Analysis, set the new CS Map or CS Valley as Layer Settings > Tile Layer.\n"
            "It does not turn the Tile Layer display on: it is drawn in the preview when that is on.\n"
            "It also appears in the CS group inside the run's Run group in the Layers panel.")
        self.chkCsPreferValley = QtWidgets.QCheckBox("Prefer CS Valley")
        self.chkCsPreferValley.setToolTip(
            "When both are created, Set As Layer uses CS Valley instead of CS Map.")
        cs_row2 = QtWidgets.QHBoxLayout()
        cs_row2.addWidget(self.chkCsMapAddTile)
        cs_row2.addWidget(self.chkCsPreferValley)
        cs_lay.addLayout(cs_row2)
        self.lblCsProductsNote = QtWidgets.QLabel(
            "Created on Run Analysis only when checked, and kept with the run. "
            "Choose them in Layer Settings; they follow the selected analysis. "
            "Not available for 5 m or coarser DEMs."
        )
        self.lblCsProductsNote.setWordWrap(True)
        self.lblCsProductsNote.setStyleSheet("color:#888;font-size:8pt;")
        # 説明文は Data Setup / Tips と同じ開閉式（毎回閉じた状態で始める）。
        # about のリンクは閉じていても見えるよう、外に置く。
        self.btnCsNotes = QtWidgets.QPushButton("▶  Notes")
        self.btnCsNotes.setCheckable(True)
        self.btnCsNotes.setChecked(False)
        self.btnCsNotes.setStyleSheet(
            "QPushButton { text-align:left; padding:4px 6px; font-size:8pt; "
            "background:#e8e8e8; border:1px solid #ccc; border-radius:3px; }"
            "QPushButton:checked { background:#d0d8e8; }"
        )
        cs_lay.addWidget(self.btnCsNotes)
        self._csNotesBody = QtWidgets.QWidget()
        cs_notes_lay = QtWidgets.QVBoxLayout(self._csNotesBody)
        cs_notes_lay.setContentsMargins(0, 0, 0, 0)
        cs_notes_lay.addWidget(self.lblCsProductsNote)
        self.lblCsMapDataNote = QtWidgets.QLabel(
            "Assumes a LiDAR-grade DEM. Photogrammetric (WebODM) DTM has low "
            "ground-surface accuracy, especially under canopy — prefer "
            "open-terrain or leaf-off captures."
        )
        self.lblCsMapDataNote.setWordWrap(True)
        self.lblCsMapDataNote.setStyleSheet("color:#8a6d00;font-size:8pt;")
        cs_notes_lay.addWidget(self.lblCsMapDataNote)
        self._csNotesBody.setVisible(False)
        cs_lay.addWidget(self._csNotesBody)

        def _toggle_cs_notes(checked):
            self.btnCsNotes.setText(("▼" if checked else "▶") + "  Notes")
            self._csNotesBody.setVisible(checked)
        self.btnCsNotes.toggled.connect(_toggle_cs_notes)
        self.lblCsMapAbout = QtWidgets.QLabel(
            '<a href="cs_style_about">about CS-style terrain visualization</a>'
        )
        self.lblCsMapAbout.setStyleSheet("font-size:8pt;")
        self.lblCsMapAbout.setTextInteractionFlags(
            Qt.TextInteractionFlag.LinksAccessibleByMouse
        )
        self.lblCsMapAbout.setOpenExternalLinks(False)
        self.lblCsMapAbout.setAlignment(Qt.AlignmentFlag.AlignRight)
        cs_lay.addWidget(self.lblCsMapAbout)

        # ── 地表データ（tabDataSettings へ）──────────────────────────────
        self.grpDem = QtWidgets.QGroupBox("Terrain Data")
        dem_lay = QtWidgets.QGridLayout(self.grpDem)
        dem_lay.addWidget(QtWidgets.QLabel("DEM Data"),   0, 0)
        self.txtDemPath = QtWidgets.QLineEdit()
        self.txtDemPath.setReadOnly(True)
        self.txtDemPath.setPlaceholderText("Select file...")
        self.txtDemPath.setMaximumWidth(200)
        self.btnBrowseDem = QtWidgets.QPushButton("Browse")
        dem_lay.addWidget(self.txtDemPath,   0, 1)
        dem_lay.addWidget(self.btnBrowseDem, 0, 2)
        self.lblDemInfo = QtWidgets.QLabel("Not set")
        self.lblDemInfo.setWordWrap(True)
        dem_lay.addWidget(self.lblDemInfo,   1, 0, 1, 3)
        dem_lay.addWidget(QtWidgets.QLabel("DSM Data"), 2, 0)
        self.txtDsmPath = QtWidgets.QLineEdit()
        self.txtDsmPath.setReadOnly(True)
        self.txtDsmPath.setPlaceholderText("Select file... (optional)")
        self.txtDsmPath.setMaximumWidth(200)
        self.btnBrowseDsm = QtWidgets.QPushButton("Browse")
        dem_lay.addWidget(self.txtDsmPath,   2, 1)
        dem_lay.addWidget(self.btnBrowseDsm, 2, 2)
        self.lblDsmInfo = QtWidgets.QLabel("Not set")
        self.lblDsmInfo.setWordWrap(True)
        dem_lay.addWidget(self.lblDsmInfo,   3, 0, 1, 3)

        # ── 背景地形プロダクト（Hillshade / Elevation color relief）──────
        self.grpTerrainBg = QtWidgets.QGroupBox("Background Terrain Products")
        _bg_lay = QtWidgets.QVBoxLayout(self.grpTerrainBg)
        self.chkGenHillshade = QtWidgets.QCheckBox("Hillshade (DTM)")
        self.chkGenElevRelief = QtWidgets.QCheckBox("Elevation Background")
        _bg_row = QtWidgets.QHBoxLayout()
        _bg_row.addWidget(self.chkGenHillshade)
        _bg_row.addWidget(self.chkGenElevRelief)
        _bg_lay.addLayout(_bg_row)
        _bg_note = QtWidgets.QLabel(
            "Always computed on Run Analysis. Checking here shows a "
            "dedicated on/off + opacity control in the Analysis Layer "
            "Display bar, next to Background."
        )
        _bg_note.setWordWrap(True)
        _bg_note.setStyleSheet("color:#888;font-size:8pt;")
        _bg_lay.addWidget(_bg_note)

        self._dem_path = ""
        self._dem_actual_path = ""
        self._cs_map_dem_path = ""
        self._dsm_path = ""
        self._partial_outside_warned = False   # reset when DEM changes
        self._dem_loading = False   # DEM をワーカーで取得中（Browse が Cancel）
        self._dsm_loading = False   # DSM をワーカーで取得中（DSM の Browse が Cancel）
        self._vs_export_dir = ""
        self._vs_exporting = False
        # ZIP を書き出したときの (DTM, DSM) のファイル。今の DTM/DSM と同じ間だけ
        # その ZIP を有効とみなす（取り直しでファイルが変わったら書き出し直し）。
        self._vs_export_sig = None
        self._vs_export_incomplete = False  # 取れなかった Ortho のタイルがある ZIP
        self._vs_export_pending_sig = None
        self._vs_dem_codes = []   # VS LP/Grid 読込時のタイルコード（Ortho 範囲合わせ用）
        self._vs_fetch_bbox = None  # VS LP/Grid を取得したときの範囲（EPSG:6676、Ortho の年度の判定用）
        self._vs_dsm_codes = []   # VS LP/Ground 読込時のタイルコード（同上）
        # Export for WebODM Importer は Virtual Shizuoka と、オルソが取れる海外の公開データ
        # （オランダ AHN4・フランス IGN LiDAR HD・ニュージーランド LINZ）。DSM はどれも任意。長野対応は 2026-09-24 に
        # データの不整合・配布形式の複雑さから廃止した。
        self._EXPORTABLE_DEM_SENTINELS = (
            DemBrowserDialog.VS_LP_GRID_SENTINEL,
            DemBrowserDialog.AHN_DTM_SENTINEL,
            DemBrowserDialog.IGN_LIDARHD_MNT_SENTINEL,
            DemBrowserDialog.LINZ_DEM_SENTINEL,
        )

        # ── VS Export グループ ──────────────────────────────────────────────
        self.grpVsExport = QtWidgets.QGroupBox("Export for WebODM Importer")
        _vs_outer = QtWidgets.QVBoxLayout(self.grpVsExport)
        _vs_outer.setContentsMargins(8, 4, 8, 6)
        _vs_outer.setSpacing(2)
        _vs_lay = QtWidgets.QHBoxLayout()
        _vs_lay.setSpacing(6)
        self.btnVsExport = QtWidgets.QPushButton("Export")
        self.btnVsExport.setToolTip("Load DEM/DSM to enable export")
        self.btnVsExport.setEnabled(False)
        self.btnOpenWodmi = QtWidgets.QPushButton("Open in WODMI")
        self.btnOpenWodmi.setEnabled(False)
        self.lblVsExportStatus = QtWidgets.QLabel("—")
        self.lblVsExportStatus.setStyleSheet("color: #888; font-size: 8pt;")
        self.lblVsExportStatus.setWordWrap(True)
        self.btnVsCancel = QtWidgets.QPushButton("Cancel")
        self.btnVsCancel.setEnabled(False)
        _vs_lay.addWidget(self.btnVsExport)
        _vs_lay.addWidget(self.btnOpenWodmi)
        _vs_lay.addWidget(self.btnVsCancel)
        _vs_lay.addStretch(1)
        _vs_outer.addLayout(_vs_lay)
        # ステータス表示はボタン列とは別行にして、長い進捗テキスト（Ortho取得中の
        # タイルコード/市町村名/MB数等）でパネル幅を超えて横スクロールが発生する
        # のを防ぐ（word-wrapで下方向に流す。省略すると長野タイル取得時の
        # 進捗詳細が読めなくなるため、ここは省略でなく折り返しを選ぶ）。
        _vs_outer.addWidget(self.lblVsExportStatus)
        _note_lay = QtWidgets.QHBoxLayout()
        _note_lay.setSpacing(4)
        _lbl_vs_note = QtWidgets.QLabel("Available for auto-fetch DEM sources")
        # word-wrapを切り、隣のリンクに押されて途中で折り返すのを防ぐ（一行のまま）。
        _lbl_vs_note.setWordWrap(False)
        _lbl_vs_note.setStyleSheet("color:#888;font-size:8pt;")
        self.lnkVsExportSources = QtWidgets.QLabel('<a href="#">Supported Sources</a>')
        self.lnkVsExportSources.setStyleSheet("font-size:8pt;")
        self.lnkVsExportSources.setOpenExternalLinks(False)
        _note_lay.addWidget(_lbl_vs_note)
        _note_lay.addWidget(self.lnkVsExportSources)
        _note_lay.addStretch(1)
        _vs_outer.addLayout(_note_lay)

        # .ui 由来の旧テキストフィールドを非表示
        for _w in (self.lblTileUrl, self.txtTileUrl, self.btnLoadTerrain):
            _w.hide()

        self.leftTabs = QtWidgets.QTabWidget(self.leftPane)

        # ── 地形データ設定タブ ───────────────────────────────────────────
        self.tabDataSettings = QtWidgets.QWidget(self.leftTabs)
        _ds_scroll = QtWidgets.QScrollArea(self.tabDataSettings)
        _ds_scroll.setWidgetResizable(True)
        _ds_scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        _ds_outer = QtWidgets.QVBoxLayout(self.tabDataSettings)
        _ds_outer.setContentsMargins(0, 0, 0, 0)
        _ds_outer.addWidget(_ds_scroll)
        _ds_inner = QtWidgets.QWidget()
        _ds_scroll.setWidget(_ds_inner)
        ds_layout = QtWidgets.QVBoxLayout(_ds_inner)
        ds_layout.addWidget(self.grpDem)
        ds_layout.addWidget(self.grpVsExport)
        ds_layout.addWidget(self.grpTerrainBg)
        ds_layout.addWidget(self.grpCsProducts)
        ds_layout.addWidget(self.grpLayers)

        self.grpScipy = QtWidgets.QGroupBox(
            "scipy required (Flow Buffer / SHC)"
        )
        scipy_lay = QtWidgets.QVBoxLayout(self.grpScipy)
        scipy_lay.setSpacing(4)
        for text, style in (
            ("- Without scipy, Flow Buffer display and SHC computation do not work. "
             "DEM reprojection and resampling use GDAL.", "font-size: 8pt; color: #cc6600;"),
            ("- Windows (standard installer): scipy is normally already "
             "included. If it's genuinely missing, close QGIS and run in "
             "Command Prompt from your QGIS install's bin folder:",
             "font-size: 8pt; color: #555;"),
            ("      python-qgis-ltr.bat -m pip install --user scipy",
             "font-size: 8pt; color: #333; font-family: monospace;"),
            ("  (filename may be python-qgis.bat depending on your "
             "install; adjust the path to match your QGIS version.)",
             "font-size: 8pt; color: #555;"),
            ("- Linux: close QGIS and run in a terminal:",
             "font-size: 8pt; color: #555;"),
            ("      sudo apt install python3-scipy",
             "font-size: 8pt; color: #333; font-family: monospace;"),
            ("- To check what's actually loaded after installing, in "
             "QGIS's Python Console run:", "font-size: 8pt; color: #555;"),
            ("      import numpy, scipy",
             "font-size: 8pt; color: #333; font-family: monospace;"),
            ("      print(numpy.__file__, numpy.__version__)",
             "font-size: 8pt; color: #333; font-family: monospace;"),
            ("      print(scipy.__file__, scipy.__version__)",
             "font-size: 8pt; color: #333; font-family: monospace;"),
        ):
            lbl = QtWidgets.QLabel(text)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(style)
            lbl.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
            scipy_lay.addWidget(lbl)
        try:
            import scipy  # noqa: F401
            self.grpScipy.setVisible(False)
        except ImportError:
            pass
        ds_layout.addWidget(self.grpScipy)

        _btn_data_setup = QtWidgets.QPushButton("▶  Data Setup")
        _btn_data_setup.setCheckable(True)
        _btn_data_setup.setChecked(False)
        _btn_data_setup.setStyleSheet(
            "QPushButton { text-align:left; padding:4px 6px; font-size:8pt; "
            "background:#e8e8e8; border:1px solid #ccc; border-radius:3px; }"
            "QPushButton:checked { background:#d0d8e8; }"
        )
        ds_layout.addWidget(_btn_data_setup)

        grpHint = QtWidgets.QGroupBox()
        hint_lay = QtWidgets.QVBoxLayout(grpHint)
        hint_lay.setSpacing(4)
        _warn = QtWidgets.QLabel(
            "DEM is automatically prepared on a square, metre-based analysis grid.\n"
            "DSM is aligned to that grid. Source CRS must be defined; heights must share the same datum."
        )
        _warn.setWordWrap(True)
        _warn.setStyleSheet("color: #cc0000; font-size: 8pt;")
        hint_lay.addWidget(_warn)
        for text in (
            "- Select a general-purpose DEM or one covering the analysis area.",
            "- Select a DSM/DTM that covers the same area as the DEM.",
            "- The elevation source should match the DEM extent.",
            "",
            "[TIF / ZIP Layout]",
            "- Single TIF: select the file directly.",
            "- Single ZIP (containing a TIF): select the ZIP directly.",
            "- Multiple ZIPs (same region): place all ZIPs in one folder and select that folder.\n"
            "  A merged_<folder>.tif is auto-generated in the parent folder.",
            "- Reuse merged TIF: select the generated merged_*.tif to skip re-merging.",
        ):
            lbl = QtWidgets.QLabel(text)
            lbl.setWordWrap(True)
            hint_lay.addWidget(lbl)
        grpHint.setVisible(False)
        ds_layout.addWidget(grpHint)

        def _toggle_data_setup(checked):
            _btn_data_setup.setText(("▼" if checked else "▶") + "  Data Setup")
            grpHint.setVisible(checked)
        _btn_data_setup.toggled.connect(_toggle_data_setup)

        # ── Tips アコーディオン ──────────────────────────────────
        _btn_tips = QtWidgets.QPushButton("▶  Tips")
        _btn_tips.setCheckable(True)
        _btn_tips.setChecked(False)
        _btn_tips.setStyleSheet(
            "QPushButton { text-align:left; padding:4px 6px; font-size:8pt; "
            "background:#e8e8e8; border:1px solid #ccc; border-radius:3px; }"
            "QPushButton:checked { background:#d0d8e8; }"
        )
        ds_layout.addWidget(_btn_tips)

        _tips_body = QtWidgets.QWidget()
        _tips_lay = QtWidgets.QVBoxLayout(_tips_body)
        _tips_lay.setContentsMargins(8, 4, 8, 4)
        _tips_lay.setSpacing(3)
        for _t in (
            "DEM source selection",
            "  • GSI tiles (Japan): auto-fetched from canvas extent. No download needed.",
            "  • Local file: geographic/Web Mercator DEMs are converted to local UTM for analysis.",
            "  • Copernicus GLO-30: free account required at OpenTopography to download.",
            "",
            "Reproject in QGIS (if needed)",
            "  1. Raster → Projections → Warp (Reproject)",
            "  2. Target CRS — UTM zone for your area:",
            "     lon 126–132° → EPSG:32652",
            "     lon 132–138° → EPSG:32653",
            "     lon 138–144° → EPSG:32654",
            "  3. Resampling: Bilinear  →  Save & use the output file",
            "",
            "Multiple ZIPs (same region)",
            "  • Place all ZIPs in one folder → select that folder.",
            "  • merged_<folder>.tif is auto-generated in the parent folder.",
            "  • To reuse: select the generated merged_*.tif directly.",
            "",
            "Global analysis — CRS recommendations",
            "  • Analysis uses the prepared DEM CRS, independently of the project display CRS.",
            "  • UTM is defined up to ±84° latitude. Beyond ±70° accuracy degrades.",
            "  • Areas above ±70° (Arctic/Antarctic) are outside the intended use range.",
            "  • South America example: EPSG:32718 (Zone 18S) or EPSG:32719 (Zone 19S).",
            "  • AWS Terrarium tiles work worldwide but resolution is ~30 m equivalent.",
        ):
            _tl = QtWidgets.QLabel(_t)
            _tl.setWordWrap(True)
            _tl.setStyleSheet("font-size:8pt;" + ("color:#555;" if _t.startswith("  ") else "font-weight:bold; color:#333;") if _t else "")
            _tips_lay.addWidget(_tl)
        _tips_body.setVisible(False)
        ds_layout.addWidget(_tips_body)

        def _toggle_tips(checked):
            _btn_tips.setText(("▼" if checked else "▶") + "  Tips")
            _tips_body.setVisible(checked)
        _btn_tips.toggled.connect(_toggle_tips)
        ds_layout.addStretch(1)

        # 親を付けてから組み立てる。窓の外で作ると、中で測る大きさ（Area Limit の
        # 高さ）が FOL の文字の大きさでなく QGIS の設定の大きさになる（ui_fonts）。
        self.tabTerrain = QtWidgets.QWidget(self.leftTabs)
        self._build_terrain_tab(self.tabTerrain)
        # タブ順: 地形データ設定 → 地形解析
        self.leftTabs.addTab(self.tabDataSettings, "Terrain Data")
        self.leftTabs.addTab(self.tabTerrain,      "Analysis")

        import pathlib
        _fol_uri = pathlib.Path(os.path.dirname(__file__), "data", "FOL.html").as_uri()
        _corner_lnk = QtWidgets.QLabel(f'<a href="{_fol_uri}">Manual</a>')
        _corner_lnk.setOpenExternalLinks(True)
        _corner_lnk.setToolTip("Open FOL documentation")
        _corner_lnk.setContentsMargins(0, 0, 4, 0)
        self.leftTabs.setCornerWidget(_corner_lnk, Qt.Corner.TopRightCorner)

        left_layout.addWidget(self.leftTabs)

        # ── 解析データの表示管理（プレビュー上部・2行）────────────────
        # 親（rightPane）を付けて作る。下でボタンの幅を測るとき、窓の外だと
        # FOL の文字の大きさでなく QGIS の設定の大きさで測られる（ui_fonts）。
        grpDisplayMgmt = QtWidgets.QGroupBox("Analysis Layer Display", self.rightPane)
        self._grpDisplayMgmt = grpDisplayMgmt  # 解析中は操作を止める
        dm_vlay = QtWidgets.QVBoxLayout(grpDisplayMgmt)
        dm_vlay.setContentsMargins(6, 2, 6, 4)
        dm_vlay.setSpacing(2)
        # Row1: 解析番号セレクタ
        dm_row1 = QtWidgets.QHBoxLayout()
        dm_row1.setSpacing(4)
        dm_row1.addWidget(self.cmbAnalysisNumber)
        dm_row1.addWidget(self.btnRefreshAnalysis)
        # 選んだ解析のレイヤーを片付けるボタン（ファイルは消さない）。Export to Project の左
        self.btnCloseRun = QtWidgets.QPushButton("Close Run")
        self.btnCloseRun.setToolTip(
            "Remove the selected run's layers from the project and go back to Select Run.\n"
            "The run's files are kept; choose it again to show it.")
        self.btnCloseRun.setEnabled(False)
        self.btnCloseRun.clicked.connect(self._close_run)
        dm_row1.addWidget(self.btnCloseRun)
        # 選んだ解析をプロジェクトへ書き出すボタンは、選択欄・更新ボタンのすぐ右
        dm_row1.addWidget(self.btnExport)
        # 本体地図との位置合わせ（押したときだけ）。アイコンは QGIS の印刷
        # レイアウトの「地図アイテムと本体地図を合わせる」ボタンと同じ組。
        self.btnPreviewFromMain = QtWidgets.QToolButton()
        self.btnPreviewFromMain.setIcon(
            QgsApplication.getThemeIcon("/mActionSetToCanvasExtent.svg"))
        self.btnPreviewFromMain.setToolTip(
            "Set the preview to the QGIS main map's centre and scale.\n"
            "Not available while Lock Map is on.")
        self.btnMainFromPreview = QtWidgets.QToolButton()
        self.btnMainFromPreview.setIcon(
            QgsApplication.getThemeIcon("/mActionViewExtentInCanvas.svg"))
        self.btnMainFromPreview.setToolTip(
            "Set the QGIS main map to the preview's centre and scale.")
        for _btn in (self.btnPreviewFromMain, self.btnMainFromPreview):
            _btn.setAutoRaise(True)
            _btn.setFixedHeight(self.btnExport.sizeHint().height())
            _btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            dm_row1.addWidget(_btn)
        dm_row1.addSpacing(20)
        dm_row1.addWidget(self.lblLoadStatus, 1)
        dm_vlay.addLayout(dm_row1)
        # Row2: 種別トグルボタン + 透過率
        dm_row2 = QtWidgets.QHBoxLayout()
        dm_row2.setSpacing(2)
        dm_row2.addWidget(self.btnTerrainToggle)
        dm_row2.addSpacing(6)
        for _b, _sp, _fb, _fb2 in (
            (self.chkLoadValley,     self.spinOpacityValley,     None,                   None),
            (self.chkLoadWetland,    self.spinOpacityWetland,    self.btnFilterWetland,  None),
            (self.chkLoadFlow,       self.spinOpacityFlow,       self.btnFilterFlow,     self.btnFlowBuffer),
            (self.chkLoadIntegrated, self.spinOpacityIntegrated, None,                   None),
        ):
            dm_row2.addWidget(_b)
            if _fb2 is not None:
                dm_row2.addWidget(_fb2)
            dm_row2.addWidget(_sp)
            if _fb is not None:
                dm_row2.addWidget(_fb)
            dm_row2.addSpacing(4)
        dm_row2.addStretch(1)
        self.chkMapLock = QtWidgets.QCheckBox("Lock Map")
        dm_row2.addWidget(self.chkMapLock)
        self.chkFullscreen = QtWidgets.QCheckBox("Fullscreen")
        self.chkFullscreen.setToolTip(
            "Toggle between fullscreen and the previous window size"
        )
        dm_row2.addWidget(self.chkFullscreen)
        dm_vlay.addLayout(dm_row2)
        # ここからの幅は、ボタンが窓の中（grpDisplayMgmt）に入った後で、仕上げ
        # （ensurePolished）を済ませてから測る。窓の外や仕上げ前に測ると FOL の
        # 文字の大きさでなく QGIS の設定の大きさになる（ui_fonts）。
        # ラベルが状態（Risk Off / Overall Risk / High Risk、Buffer: Off/Low/High）
        # で変わる 2 つは、最長ラベル表示時の sizeHint 幅で固定し、切替時に幅が
        # 動かないようにする（sizeHint はボタンの padding/border も含むので、
        # fontMetrics + 手動余白より確実）。下の setMinimumWidth ループの対象から
        # は除外している（除外しないと最小幅が上書きされてしまう）。
        for _btn, _longest, _pad in ((self.chkLoadIntegrated, "Overall Risk", 6),
                                     (self.btnFlowBuffer, "Buffer: High", 4)):
            _btn.ensurePolished()
            _prev = _btn.text()
            _btn.setText(_longest)
            _btn.setFixedWidth(_btn.sizeHint().width() + _pad)
            _btn.setText(_prev)
        for _control in (
            self.btnTerrainToggle,
            self.chkLoadValley,
            self.chkLoadWetland,
            self.chkLoadFlow,
            # btnFlowBuffer / chkLoadIntegrated は上で最長ラベル幅に固定済みなので対象外
            self.chkMapLock,
            self.chkFullscreen,
        ):
            _control.ensurePolished()
            _control.setMinimumWidth(_control.sizeHint().width())
        # Row3: レイヤー表示 ON/OFF + 透過率（GPKG / Tile / Background）
        dm_row3 = QtWidgets.QHBoxLayout()
        dm_row3.setSpacing(2)
        for _b, _sp in (
            (self.btnGpkgLayerVis, self.spinGpkgOpacity),
            (self.btnTileLayerVis, self.spinTileOpacity),
            (self.btnBgLayerVis,   self.spinBgOpacity),
            (self.chkLoadStability,  self.spinOpacityStability),
            (self.chkLoadHillshade,  self.spinOpacityHillshade),
            (self.chkLoadElevRelief, self.spinOpacityElevRelief),
        ):
            dm_row3.addWidget(_b)
            dm_row3.addWidget(_sp)
            dm_row3.addSpacing(2)
        dm_row3.addStretch(1)
        # 取得範囲の網目（黄・青・緑）の表示。Fullscreen の下・右寄せ。
        # DEM 設定時だけ有効。解析の表示・DEM/DSM の Clear で OFF。
        self.btnDataArea = QtWidgets.QPushButton("Data Area")
        self.btnDataArea.setCheckable(True)
        self.btnDataArea.setChecked(True)
        self.btnDataArea.setStyleSheet(self._BTN_STYLE_LAYER)
        self.btnDataArea.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnDataArea.setToolTip(
            "Show the data areas on the preview:\n"
            "yellow = published coverage, blue = selected DEM, green = selected DSM.\n"
            "Available only when a DEM is set.\n"
            "Turned off when an analysis is shown or DEM/DSM is cleared.")
        self.btnDataArea.toggled.connect(
            lambda checked: self._set_coverage_suppressed(not checked))
        dm_row3.addWidget(self.btnDataArea)
        # 今のプロジェクトの出力先（解析・取得したデータのフォルダ）を開く。
        # 使い回せる範囲（青・緑）のファイルもここにある。プロジェクトを保存して
        # いないときは押せない（_update_out_dir_label が切り替える）。
        self.btnOpenFolder = QtWidgets.QPushButton("Open folder")
        self.btnOpenFolder.setStyleSheet(self._BTN_STYLE_NORMAL)
        self.btnOpenFolder.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btnOpenFolder.clicked.connect(self._open_output_folder)
        dm_row3.addWidget(self.btnOpenFolder)
        dm_vlay.addLayout(dm_row3)

        right_layout.addWidget(grpDisplayMgmt)
        right_layout.addWidget(self.grpPreviewCanvas, stretch=1)

        right_min_width = max(
            720,
            grpDisplayMgmt.minimumSizeHint().width(),
            grpDisplayMgmt.sizeHint().width(),
        )
        grpDisplayMgmt.setMinimumWidth(right_min_width)
        self.rightPane.setMinimumWidth(right_min_width)
        # QSplitterは既定でchildrenCollapsible=Trueのため、ハンドルをドラッグ
        # すると各ペインのminimumWidth()を無視して中身の最小幅より狭く圧縮できて
        # しまう（Analysis Layer Display行のボタン同士が重なって見える原因）。
        # falseにして、各ペインの最小幅を下回れないようにする。
        self.mainSplitter.setChildrenCollapsible(False)
        content_min_width = (
            self.leftPane.minimumWidth()
            + self.mainSplitter.handleWidth()
            + right_min_width
        )
        self.mainSplitter.setMinimumWidth(content_min_width)
        self.setMinimumWidth(content_min_width)
        self.mainSplitter.setStretchFactor(0, 1)
        self.mainSplitter.setStretchFactor(1, 1)
        self.mainSplitter.setSizes([480, right_min_width])
        self.verticalLayout.addWidget(self.mainSplitter)

    def _build_terrain_tab(self, parent):
        scroll = QtWidgets.QScrollArea(parent)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        outer = QtWidgets.QVBoxLayout(parent)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        inner = QtWidgets.QWidget()
        scroll.setWidget(inner)
        lay = QtWidgets.QVBoxLayout(inner)
        lay.setSpacing(6)

        # 地表データグループは _build_extended_ui で作成済み（tabDataSettings に配置）

        # 解析読込セクションはプレビュー上部の「解析データの表示管理」バーに移動済み。
        # chkLoad* / spinOpacity* / lblLoadStatus は _build_extended_ui で先行作成。
        self._loaded_terrain_layers = {}   # key → [layer_id, ...]（表示中のもの）
        # Run のグループに入れた解析のレイヤー（表示していないものも）: パス → (layer_id, key)
        self._run_layers = {}
        self._terrain_cycle_state = {}     # key → int (-1=非表示, 0..N-1=表示中ファイル番号)
        self._skip_dissolve_high_risk_runs = set()
        self._filter_state = {"wetland": "off", "flow": "off"}  # off/low/mid
        self._flow_buffer_state = "off"  # off/weak/strong
        self._filter_state_tc = "off"  # Time load (tc) 専用 off/low/mid
        self._flow_buffer_state_tc = "off"  # Time load (tc) 専用 off/weak/strong
        self._flow_buffer_layer_ids = []  # バッファ滲みレイヤーのID管理
        self._flow_buffer_mem_paths = []  # vsimem パス（解放用）
        self._loaded_terrain_basenames = {}  # key → base_name（フィルタ再適用用）
        self._terrain_layer_group = None   # QgsLayerTreeGroup or None
        self._editing_named_export = False
        self._named_export_key = None
        self._named_export_layers = {}
        self._active_analysis_key = None
        self._orig_base_opacity = {}       # layer_id → 元 opacity（Layer Settings 選択レイヤーの復元用）
        self._cs_map_layers = {}           # パス → プロジェクトに入れない CS Map / CS Valley のレイヤー
        self._cs_wanted = {}               # 今の解析に無い、選んでいた CS Map / CS Valley
        self._cs_group_layer_ids = {}      # パス → Run のグループに出した CS の写し（プロジェクトのレイヤー）
        self._cs_suspended = 0             # >0 の間は CS のファイルを開かない（フォルダを消す・移すとき）
        self._held_run_groups = []         # 前から残っている Run のグループ（開くか聞くまで残す）

        # --- 解析種別 ---
        grpTypes = QtWidgets.QGroupBox("Analysis Types")
        self._grpAnalysisTypes = grpTypes  # 解析中は操作を止める
        types_lay = QtWidgets.QHBoxLayout(grpTypes)
        types_lay.setContentsMargins(6, 6, 6, 6)
        self.chkStability = QtWidgets.QCheckBox("Slope Stability")
        self.chkValley    = QtWidgets.QCheckBox("Valley Terrain")
        self.chkFlow      = QtWidgets.QCheckBox("Flow Estimation")
        self.chkStability.setChecked(True)
        self.chkValley.setChecked(True)
        for chk in (self.chkStability, self.chkValley, self.chkFlow):
            types_lay.addWidget(chk)
        lay.addWidget(grpTypes)

        # --- 斜面安定 パラメータ ---
        self.grpParamStability = QtWidgets.QGroupBox("Slope Stability Parameters")
        ps_lay = QtWidgets.QGridLayout(self.grpParamStability)
        ps_lay.setVerticalSpacing(2)
        ps_lay.setColumnStretch(0, 1)
        self.spinPhiDeg = QtWidgets.QDoubleSpinBox()
        self.spinPhiDeg.setRange(0, 60); self.spinPhiDeg.setValue(30); self.spinPhiDeg.setSuffix("°")
        self.spinCKpa   = QtWidgets.QDoubleSpinBox()
        self.spinCKpa.setRange(0, 200);  self.spinCKpa.setValue(3);  self.spinCKpa.setSuffix(" kPa")
        self.spinZm     = QtWidgets.QDoubleSpinBox()
        self.spinZm.setRange(0.1, 10);   self.spinZm.setValue(0.5); self.spinZm.setSuffix(" m")
        self.spinMSat   = QtWidgets.QDoubleSpinBox()
        self.spinMSat.setRange(0, 1);    self.spinMSat.setValue(0.5); self.spinMSat.setSingleStep(0.1)
        self.spinFsThresh = QtWidgets.QDoubleSpinBox()
        self.spinFsThresh.setRange(1.0, 3.0); self.spinFsThresh.setValue(1.2); self.spinFsThresh.setSingleStep(0.1)
        _ps_defs = [
            ("内部摩擦角 φ'",       "Friction angle φ'",  self.spinPhiDeg,   "Loam: 30–35°, gravel mix: 38°+"),
            ("粘着力 c'",            "Cohesion c'",         self.spinCKpa,     "Sandy young forest: 0, gravelly loam: 5 kPa"),
            ("土壌深度 z",           "Soil depth z",        self.spinZm,       "Depth to hard layer (change in color/hardness/grain size)"),
            ("飽和率 m",             "Saturation m",        self.spinMSat,     "0–1  (0=dry, 0.5=half-saturated, 1=fully saturated)"),
            ("FS 閾値（要注意以下）", "FS threshold",        self.spinFsThresh, "1.0–3.0  (caution ≤1.5, danger ≤1.0)"),
        ]
        for i, (ja, en, w, hint) in enumerate(_ps_defs):
            row = i * 2
            ql = QtWidgets.QLabel(en)
            ps_lay.addWidget(ql, row, 0)
            ps_lay.addWidget(w, row, 1)
            _hl = QtWidgets.QLabel(hint)
            _hl.setStyleSheet("color:#888;font-size:8pt;margin-bottom:10px;")
            # 折り返しを付けて、幅に合わせた高さで測られるようにする（付けないと
            # Slope を開いているときだけ、タブ全体が他のタブより高く見積もられる）
            _hl.setWordWrap(True)
            ps_lay.addWidget(_hl, row + 1, 0, 1, 2)
        ps_lay.setRowStretch(len(_ps_defs) * 2, 1)

        # --- 沢地形 パラメータ ---
        self.grpParamValley = QtWidgets.QGroupBox("Valley Terrain (TWI) Parameters")
        pv_lay = QtWidgets.QGridLayout(self.grpParamValley)
        pv_lay.setVerticalSpacing(2)
        pv_lay.setColumnStretch(0, 1)

        # --- Flow direction method (mutually exclusive) ---
        pv_lay.addWidget(QtWidgets.QLabel("Flow Direction Method (Valley/TWI only)"), 0, 0, 1, 2)
        _fm_col = QtWidgets.QVBoxLayout()
        _fm_col.setSpacing(1)
        self.chkFlowMFD  = QtWidgets.QCheckBox("")
        self.chkFlowDinf = QtWidgets.QCheckBox("")
        self.chkFlowD8   = QtWidgets.QCheckBox("")
        self._grpFlowMethod = QtWidgets.QButtonGroup(self)
        self._grpFlowMethod.setExclusive(True)
        _fm_defs = [
            (self.chkFlowMFD,  "MFD", "Multi-direction · smoothest wetness surface, but valleys look fuzzy"),
            (self.chkFlowDinf, "D∞",  "Balanced · no striping, valleys stay fairly sharp"),
            (self.chkFlowD8,   "D8",  "Single steepest · crisp single-line channels, but wetness shows stripes"),
        ]
        for _chk, _name, _desc in _fm_defs:
            self._grpFlowMethod.addButton(_chk)
            _chk.setToolTip(_desc)
            _row = QtWidgets.QHBoxLayout()
            _nl = QtWidgets.QLabel(_name)           # name (left-aligned)
            _nl.setToolTip(_desc)
            _row.addWidget(_nl)
            _row.addStretch(1)
            _row.addWidget(_chk)                    # checkbox (right-aligned)
            _fm_col.addLayout(_row)
            _dl = QtWidgets.QLabel(_desc)           # description (next line)
            _dl.setWordWrap(True)
            _dl.setStyleSheet("color:#888;font-size:8pt;margin-bottom:4px;")
            _fm_col.addWidget(_dl)
        self.chkFlowD8.setChecked(True)   # default = current behaviour
        pv_lay.addLayout(_fm_col, 1, 0, 1, 2)

        self.spinTwiThresh = QtWidgets.QDoubleSpinBox()
        self.spinTwiThresh.setRange(1, 20); self.spinTwiThresh.setValue(8.0); self.spinTwiThresh.setSingleStep(0.5)
        self.spinMinArea = QtWidgets.QDoubleSpinBox()
        self.spinMinArea.setRange(100, 100000); self.spinMinArea.setValue(1000); self.spinMinArea.setSuffix(" m²"); self.spinMinArea.setSingleStep(500)
        _pv_defs = [
            ("TWI Threshold",       self.spinTwiThresh, "1–20  (higher = more wetland areas captured)"),
            ("Min. Catchment Area", self.spinMinArea,   "100–100000 m²  (smaller = finer stream network)"),
        ]
        for i, (en, w, hint) in enumerate(_pv_defs):
            row = 2 + i * 2                     # rows 0–1 used by flow-method selector
            ql = QtWidgets.QLabel(en)
            pv_lay.addWidget(ql, row, 0)
            pv_lay.addWidget(w, row, 1)
            _hl = QtWidgets.QLabel(hint)
            _hl.setStyleSheet("color:#888;font-size:8pt;margin-bottom:10px;")
            pv_lay.addWidget(_hl, row + 1, 0, 1, 2)
        pv_lay.setRowStretch(2 + len(_pv_defs) * 2, 1)

        # --- 流量 パラメータ ---
        self.grpParamFlow = QtWidgets.QGroupBox("Flow (Rational Method) Parameters")
        pf_lay = QtWidgets.QGridLayout(self.grpParamFlow)
        pf_lay.setVerticalSpacing(2)
        pf_lay.setColumnStretch(0, 1)
        self.spinRainfall = QtWidgets.QDoubleSpinBox()
        self.spinRainfall.setRange(1, 500); self.spinRainfall.setValue(50); self.spinRainfall.setSuffix(" mm/h")
        self.spinRainfall.setToolTip(
            "Peak rainfall intensity i_peak [mm/h] for the design storm.\n"
            "Must be >= total / duration (mean intensity); lower values are clamped.\n"
            "The storm is a triangle that holds the total within the duration, so a value\n"
            "below twice the mean intensity is computed as twice the mean intensity.")
        self.spinRunoff   = QtWidgets.QDoubleSpinBox()
        self.spinRunoff.setRange(0.1, 1.0); self.spinRunoff.setValue(0.8); self.spinRunoff.setSingleStep(0.05)
        self.spinRunoff.setToolTip("Runoff coefficient C")
        self.spinTotalRainfall = QtWidgets.QDoubleSpinBox()
        self.spinTotalRainfall.setRange(1, 2000); self.spinTotalRainfall.setValue(100); self.spinTotalRainfall.setSuffix(" mm")
        self.spinTotalRainfall.setToolTip(
            "Total rainfall depth for the event [mm]. Sets the design storm volume\n"
            "(Mean load, and internal Total volume).")
        self.spinDuration = QtWidgets.QDoubleSpinBox()
        self.spinDuration.setRange(0.5, 72); self.spinDuration.setValue(6.0); self.spinDuration.setSuffix(" h"); self.spinDuration.setSingleStep(0.5)
        self.spinDuration.setToolTip(
            "Storm duration [h]. Drives the design hyetograph and the time-area\n"
            "convolution (Clark unit hydrograph).")
        # 3値の受付範囲を相互整合で動的更新（peak >= total / duration）
        self.spinRainfall.valueChanged.connect(
            lambda _v: self._sync_rain_bounds("peak"))
        self.spinTotalRainfall.valueChanged.connect(
            lambda _v: self._sync_rain_bounds("total"))
        self.spinDuration.valueChanged.connect(
            lambda _v: self._sync_rain_bounds("duration"))
        self.spinVelocityCoef = QtWidgets.QDoubleSpinBox()
        self.spinVelocityCoef.setRange(0.01, 5.0); self.spinVelocityCoef.setValue(0.3)
        self.spinVelocityCoef.setSingleStep(0.05); self.spinVelocityCoef.setDecimals(2)
        self.spinVelocityCoef.setToolTip("Flow velocity coef. v_coef [m/s]  velocity = v_coef × tan(slope)^0.5\nForest: 0.3, grass: 0.6, pavement: 1.5")
        self._lbl_vel_coef = QtWidgets.QLabel("Flow velocity coef.")
        self._lbl_runoff_coef = QtWidgets.QLabel("Runoff coef. C")
        from .terrain import analysis as _ta
        _k = _ta.FLOW_CANOPY_COEFFICIENTS
        _runoff_hint = ("0.1–1.0  (forest 0.3, grass 0.6, bare soil 0.9;  "
                        f"DSM: {_k['c_forest']:g}–{_k['c_bare']:g})")
        _pf_defs = [
            ("i_peak",              self.spinRainfall,      "Peak rainfall intensity  1–500 mm/h"),
            (self._lbl_runoff_coef, self.spinRunoff,        _runoff_hint),
            ("Total rainfall",      self.spinTotalRainfall, "Total precipitation for the period  1–2000 mm"),
            ("Duration T",          self.spinDuration,      "Rainfall duration vs. Tc  0.5–72 h"),
            (self._lbl_vel_coef,    self.spinVelocityCoef,  "Forest 0.3, grass 0.6, pavement 1.5  (0.01–5.0 m/s)"),
        ]
        self._rain_hint = {}   # spinbox -> 動的更新するグレーの注記ラベル
        self._flow_coef_hints = {}
        for i, (en, w, hint) in enumerate(_pf_defs):
            row = i * 2
            ql = en if isinstance(en, QtWidgets.QLabel) else QtWidgets.QLabel(en)
            pf_lay.addWidget(ql, row, 0)
            pf_lay.addWidget(w, row, 1)
            _hl = QtWidgets.QLabel(hint)
            _hl.setStyleSheet("color:#888;font-size:8pt;margin-bottom:10px;")
            pf_lay.addWidget(_hl, row + 1, 0, 1, 2)
            if w in (self.spinRainfall, self.spinTotalRainfall, self.spinDuration):
                self._rain_hint[w] = _hl
            if w in (self.spinRunoff, self.spinVelocityCoef):
                _hl.setWordWrap(True)
                self._flow_coef_hints[w] = (_hl, hint)
        self._sync_rain_bounds("peak")   # 初期の受付範囲・注記を反映
        pf_lay.setRowStretch(len(_pf_defs) * 2, 1)

        # --- パラメータ タブ ---
        self.tabParams = QtWidgets.QTabWidget()
        self.tabParams.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Minimum)
        self.grpParamPlaceholder = QtWidgets.QGroupBox("Parameters")
        _ph_lay = QtWidgets.QVBoxLayout(self.grpParamPlaceholder)
        _ph_lbl = QtWidgets.QLabel("Select analysis types above")
        _ph_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        _ph_lbl.setStyleSheet("color:#888;font-size:9pt;padding:12px 0;")
        _ph_lay.addWidget(_ph_lbl)
        lay.addWidget(self.tabParams)
        lay.addWidget(self.grpParamPlaceholder)

        # --- 解析条件 ---
        self.grpAnalysisCondition = QtWidgets.QGroupBox("Analysis Conditions")
        self.grpAnalysisCondition.setStyleSheet(
            "QGroupBox{border:1px solid #ccc;border-radius:3px;margin-top:6px;padding:4px;}"
            "QGroupBox::title{subcontrol-origin:margin;left:6px;}"
        )
        _ac_lay = QtWidgets.QVBoxLayout(self.grpAnalysisCondition)
        _ac_lay.setContentsMargins(4, 2, 4, 4)
        self.lblAnalysisCondition = QtWidgets.QLabel("Select a run to view conditions")
        self.lblAnalysisCondition.setWordWrap(True)
        self.lblAnalysisCondition.setStyleSheet("color:#555;font-size:8pt;")
        _ac_lay.addWidget(self.lblAnalysisCondition)
        lay.addWidget(self.grpAnalysisCondition)

        # --- 解析制限 ---
        # 下で高さを測るため、枠と Stop ボタンは親を付けて作る（窓の外で測ると
        # FOL の文字の大きさでなく QGIS の設定の大きさになる、ui_fonts）。
        grpAreaLimit = QtWidgets.QGroupBox("Area Limit", inner)
        grpAreaLimit.setStyleSheet(
            "QGroupBox{border:1px solid #ccc;border-radius:3px;margin-top:6px;padding:4px;}"
            "QGroupBox::title{subcontrol-origin:margin;left:6px;}"
        )
        _al_lay = QtWidgets.QHBoxLayout(grpAreaLimit)
        _al_lay.setContentsMargins(4, 2, 4, 4)
        _al_lay.setSpacing(4)
        # 左カラム
        _al_left = QtWidgets.QWidget()
        self._areaLimitControls = _al_left  # 解析中は操作を止める（Stop は別）
        _al_left_lay = QtWidgets.QHBoxLayout(_al_left)
        _al_left_lay.setContentsMargins(0, 0, 0, 0)
        _al_left_lay.setSpacing(4)
        _al_left_lay.addWidget(QtWidgets.QLabel("Warn above"))
        self.cmbAreaLimit = QtWidgets.QComboBox()
        for _ha_val, _ha_lbl in [(30, "30"), (50, "50"), (150, "150"), (300, "300"),
                                 (800, "800"), (1500, "1500"), (2000, "2000"),
                                 (0, "No Limit")]:
            self.cmbAreaLimit.addItem(_ha_lbl, _ha_val)
        self.cmbAreaLimit.setCurrentIndex(1)  # デフォルト: 50ha
        _al_left_lay.addWidget(self.cmbAreaLimit)
        _al_left_lay.addWidget(QtWidgets.QLabel("ha"))
        _al_left.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Preferred)
        _al_lay.addWidget(_al_left, 2)
        # Resample インジケーター（解像度 < 0.2m のとき表示）
        self.lblResample = QtWidgets.QLabel("Resample")
        self.lblResample.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lblResample.setStyleSheet(
            "QLabel{background:#27ae60;color:white;border-radius:3px;"
            "padding:2px 5px;font-size:8pt;}"
        )
        self.lblResample.setVisible(False)
        self.lblResample.setToolTip(
            f"Resolution is finer than {_RESAMPLE_THRESHOLD}m, "
            f"so it will be auto-resampled to {_RESAMPLE_TARGET}m before analysis."
        )
        # 右カラム（Stop ボタン）
        self.btnStopAnalysis = QtWidgets.QPushButton("Stop", grpAreaLimit)
        self.btnStopAnalysis.setEnabled(False)
        self.btnStopAnalysis.setStyleSheet(
            "QPushButton:enabled{background:#c0392b;color:white;border-radius:3px;}"
            "QPushButton:disabled{color:#aaa;}"
        )
        # スタイルシートの付いた窓の中の部品は、仕上げ（polish）までは QGIS の
        # 文字の大きさのまま。コンボは sizeHint で自分を仕上げないので先に済ませる。
        self.cmbAreaLimit.ensurePolished()
        self.btnStopAnalysis.ensurePolished()
        _control_height = max(
            self.cmbAreaLimit.sizeHint().height(),
            self.btnStopAnalysis.sizeHint().height(),
        )
        self.lblResample.setFixedHeight(_control_height)
        self.lblResample.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred,
            QtWidgets.QSizePolicy.Policy.Fixed,
        )
        self.btnStopAnalysis.setFixedHeight(_control_height)
        _al_lay.addWidget(self.lblResample)
        _al_lay.addWidget(self.btnStopAnalysis, 1)
        lay.addWidget(grpAreaLimit)

        # --- 出力 ---
        grpOut = QtWidgets.QGroupBox("Output")
        out_lay = QtWidgets.QVBoxLayout(grpOut)
        self.lblOutDir = _ElidedPathLabel()
        self.lblOutDir.setStyleSheet("color:#555;font-size:8pt;text-decoration:underline;")
        self._update_out_dir_label()
        out_lay.addWidget(self.lblOutDir)
        self.chkOverwrite = QtWidgets.QCheckBox("Overwrite existing files")
        self.chkOverwrite.setChecked(True)
        # 上書きする解析と同じ DEM のときだけ出す。オンにすると前回の計算範囲で
        # 計算し、変わらない結果は計算し直さずに使う（毎回オフで始める）。
        self.chkSnapLastRun = QtWidgets.QCheckBox("Snap to Last Run")
        # 長い1行は画面からはみ出すので、短い行に分ける（HTML の部分は折り返される）
        self.chkSnapLastRun.setToolTip(
            "<p><b>Analyse the same area as the run being overwritten.</b></p>"
            "<p>Shown only when that run used the same DEM.<br>"
            "Ticking it shows that area and turns Lock Map off.<br>"
            "Resizing the window keeps the area;<br>"
            "moving or zooming the preview unticks it.<br>"
            "Results whose settings have not changed<br>"
            "are reused instead of calculated again.</p>")
        self.chkSnapLastRun.setVisible(False)
        _ow_row = QtWidgets.QHBoxLayout()
        _ow_row.addWidget(self.chkOverwrite)
        _ow_row.addWidget(self.chkSnapLastRun)
        _ow_row.addStretch(1)
        out_lay.addLayout(_ow_row)
        # 高さは他のボタン（Export 等）と同じ標準の高さにする
        self.btnRunAnalysis = QtWidgets.QPushButton("Run Analysis")
        out_lay.addWidget(self.btnRunAnalysis)
        # 解析中だけ btnRunAnalysis と入れ替えて出す（_ButtonProgress）
        self.progressAnalysis = QtWidgets.QProgressBar()
        self.progressAnalysis.setRange(0, 100)
        self.progressAnalysis.setVisible(False)
        out_lay.addWidget(self.progressAnalysis)
        self.lblAnalysisStatus = QtWidgets.QLabel("Ready")
        self.lblAnalysisStatus.setWordWrap(True)
        out_lay.addWidget(self.lblAnalysisStatus)
        lay.addWidget(grpOut)

        # --- エクスポート（選んだ解析のレイヤーをプロジェクトへ書き出す）---
        # ボタンは右パネル上部（Analysis Layer Display）の1行目、選択欄・更新ボタンの右に置く
        # （_build_extended_ui で配置）。ここでは作るだけ。
        self.btnExport = QtWidgets.QPushButton("Export to Project")
        self.btnExport.setToolTip(
            "Name the selected run and add its real output layers to the project.\n"
            "The current display is the starting state; later FOL edits apply\n"
            "directly to the named layers.")
        lay.addStretch(1)

        # チェックボックス連動でパラメータタブを更新
        for _chk in (self.chkStability, self.chkValley, self.chkFlow):
            _chk.toggled.connect(self._sync_param_tabs)
        # タブバー空白 + パラメータ表示領域の背景クリックで次タブへ
        self.tabParams.tabBar().installEventFilter(self)
        for _grp in (self.grpParamStability, self.grpParamValley,
                     self.grpParamFlow):
            _grp.installEventFilter(self)
        # ヒントセクション連動

        self._sync_param_tabs()


    def eventFilter(self, obj, event):
        """タブバー空白 / パラメータ表示領域背景クリックで次タブへ切り替える。
        Design Preview の枠の大きさが変わったら凡例の位置を合わせる。"""
        if (obj is getattr(self, "grpPreviewCanvas", None)
                and event.type() in (QEvent.Type.Resize, QEvent.Type.Show)):
            self._position_preview_legend()
        if event.type() == QEvent.Type.MouseButtonPress and self.tabParams.count() > 0:
            nxt = (self.tabParams.currentIndex() + 1) % self.tabParams.count()
            # タブバーの空白部分
            if obj is self.tabParams.tabBar():
                if self.tabParams.tabBar().tabAt(event.pos()) == -1:
                    self.tabParams.setCurrentIndex(nxt)
                    return True
            # パラメータグループの背景部分（子ウィジェット上のクリックは通過）
            elif obj in (self.grpParamStability, self.grpParamValley,
                         self.grpParamFlow):
                self.tabParams.setCurrentIndex(nxt)
                return True
        return super().eventFilter(obj, event)


    def _sync_param_tabs(self):
        """解析種別チェックに応じてパラメータタブを更新する。"""
        ITEMS = [
            (self.chkStability, self.grpParamStability, "Slope Stability"),
            (self.chkValley,    self.grpParamValley,    "Valley Terrain"),
            (self.chkFlow,      self.grpParamFlow,      "Flow"),
        ]
        # 現在のタブ構成を一旦クリア（ウィジェットは破棄しない）
        while self.tabParams.count() > 0:
            self.tabParams.removeTab(0)
        for chk, widget, label in ITEMS:
            if chk.isChecked():
                self.tabParams.addTab(widget, label)
        has_tabs = self.tabParams.count() > 0
        self.tabParams.setVisible(has_tabs)
        self.grpParamPlaceholder.setVisible(not has_tabs)

    def _connect_extended_signals(self):
        self.btnRefreshLayerList.clicked.connect(self._refresh_layer_combos)
        self._setup_canvas_sync()
        self.chkStandaloneWindow.toggled.connect(self._apply_window_mode)
        self.chkFullscreen.toggled.connect(self._toggle_floating_fullscreen)
        self.chkMapLock.toggled.connect(self._on_map_lock_toggled)
        self.btnBrowseDem.clicked.connect(self._on_browse_dem)
        self.btnBrowseDsm.clicked.connect(self._on_browse_dsm)
        self.btnVsExport.clicked.connect(self._on_vs_export)
        self.lnkVsExportSources.linkActivated.connect(self._on_show_export_sources)
        self.btnOpenWodmi.clicked.connect(self._on_open_wodmi)
        self.btnVsCancel.clicked.connect(self._on_vs_cancel)
        self.btnRunAnalysis.clicked.connect(self._run_terrain_analysis)
        self.lblCsMapAbout.linkActivated.connect(self._show_cs_map_about)
        self.btnExport.clicked.connect(self._on_export_clicked)
        self.btnStopAnalysis.clicked.connect(self._on_stop_analysis)
        self.chkLoadStability.clicked.connect(lambda: self._cycle_terrain_layer("stability"))
        self.chkLoadValley.clicked.connect(lambda: self._cycle_terrain_layer("valley"))
        self.chkLoadWetland.clicked.connect(lambda: self._cycle_terrain_layer("wetland"))
        self.chkLoadFlow.clicked.connect(lambda: self._cycle_terrain_layer("flow"))
        self.chkLoadIntegrated.clicked.connect(lambda: self._cycle_terrain_layer("integrated"))
        self.chkLoadHillshade.clicked.connect(lambda: self._cycle_terrain_layer("hillshade"))
        self.chkLoadElevRelief.clicked.connect(lambda: self._cycle_terrain_layer("elev_relief"))
        for _key, _sp in (
            ("stability",  self.spinOpacityStability),
            ("valley",     self.spinOpacityValley),
            ("wetland",    self.spinOpacityWetland),
            ("flow",       self.spinOpacityFlow),
            ("integrated", self.spinOpacityIntegrated),
            ("hillshade",   self.spinOpacityHillshade),
            ("elev_relief", self.spinOpacityElevRelief),
        ):
            _sp.valueChanged.connect(
                lambda val, k=_key: self._on_key_opacity_changed(k, val)
            )
        self.cmbAnalysisNumber.currentIndexChanged.connect(self._on_analysis_combo_changed)
        self.cmbAnalysisNumber.activated.connect(self._on_analysis_combo_activated)
        self.chkOverwrite.toggled.connect(self._update_snap_state)
        self.chkSnapLastRun.toggled.connect(self._on_snap_toggled)
        # 利用者が選び直したら、今の解析に無くて覚えていた CS Map / CS Valley は忘れる
        self.cmbBackgroundLayer.activated.connect(
            lambda *_: self._cs_wanted.pop("bg_layer_id", None))
        self.cmbTileLayer.activated.connect(
            lambda *_: self._cs_wanted.pop("tile_layer_id", None))
        self.btnRefreshAnalysis.clicked.connect(self._refresh_analysis_combo)
        self.btnFilterWetland.clicked.connect(lambda: self._toggle_filter("wetland"))
        self.btnFilterFlow.clicked.connect(lambda: self._toggle_filter("flow"))
        self.btnFlowBuffer.clicked.connect(self._cycle_flow_buffer)
        self.btnTerrainToggle.toggled.connect(self._on_terrain_toggle)
        self.chkGenHillshade.toggled.connect(self._on_bg_control_toggled)
        self.chkGenElevRelief.toggled.connect(self._on_bg_control_toggled)

    def _connect_interactive_signals(self):
        """Connect signals for user interactions after initial setup is complete."""
        self.cmbBackgroundLayer.currentIndexChanged.connect(
            lambda *_: self.apply_layer_display()
        )
        self.cmbTileLayer.currentIndexChanged.connect(lambda *_: self.apply_layer_display())
        self.cmbGpkgLayer.currentIndexChanged.connect(lambda *_: self.apply_layer_display())

        self.spinTileOpacity.valueChanged.connect(lambda *_: self.apply_layer_display())
        self.spinGpkgOpacity.valueChanged.connect(lambda *_: self.apply_layer_display())
        self.spinBgOpacity.valueChanged.connect(lambda *_: self.apply_layer_display())
        self.btnGpkgLayerVis.toggled.connect(lambda *_: self.apply_layer_display())
        self.btnTileLayerVis.toggled.connect(lambda *_: self.apply_layer_display())
        self.btnBgLayerVis.toggled.connect(lambda *_: self.apply_layer_display())

    def _refresh_layer_combos(self, *args):
        del args
        self._update_layer_combo_items()
        # ここでは保存済み設定への復元はしない（今のレイヤーツリーをそのまま反映する
        # だけにする）。復元まで行うと、選択直後にRefreshを押した際、保存タイミング
        # 次第で無関係な過去の保存値に戻ることがあり紛らわしい（ユーザー指摘）。
        # プロジェクトを開いた直後の復元は _on_project_read 側で別途明示的に行う。
        if getattr(self, "_terrain_project_update_depth", 0) > 0:
            self._preview_debug_log(
                "refresh_layer_combos.defer_apply",
                depth=self._terrain_project_update_depth,
            )
            return
        if self.preview_canvas is not None:
            if self.preview_canvas.width() == 0 or self.preview_canvas.height() == 0:
                self._pending_apply_layer_display = True
            else:
                self.apply_layer_display()

    def _update_layer_combo_items(self):
        """Layer Settings の選択肢を今のレイヤーツリー（と選んでいる解析の CS Map /
        CS Valley）に合わせる。描き直しはしない。"""
        bg_data = [("None", "")]
        tile_data = [("None", "")]
        gpkg_data = [("None", "")]
        terrain_ids = {
            lid
            for ids in getattr(self, "_loaded_terrain_layers", {}).values()
            for lid in ids
        }
        terrain_ids.update(getattr(self, "_flow_buffer_layer_ids", []))
        # Run のグループのレイヤー（CS の写し・前に開いていた解析の残り）も出さない
        terrain_ids.update(getattr(self, "_cs_group_layer_ids", {}).values())
        for _grp in self._run_groups_in_project():
            terrain_ids.update(n.layerId() for n in _grp.findLayers())
        # mapLayers().values() はプロジェクトへの登録順であり、レイヤーパネル
        # の見た目の並びとは一致しないため、レイヤーツリーを辿った順序を使う。
        for node in QgsProject.instance().layerTreeRoot().findLayers():
            layer = node.layer()
            if layer is None or layer.id() in terrain_ids:
                continue
            if layer.type() == layer.RasterLayer:
                bg_data.append((layer.name(), layer.id()))
                tile_data.append((layer.name(), layer.id()))
            elif layer.type() == layer.VectorLayer:
                gpkg_data.append((layer.name(), layer.id()))
        # 選んでいる解析の CS Map / CS Valley は、プロジェクトのレイヤーにせず
        # 選択肢として後ろに並べる
        cs_products = self._cs_map_choices()
        bg_data.extend(cs_products)
        tile_data.extend(cs_products)
        self._cs_choices_key = getattr(self, "_active_analysis_key", None)
        wanted = getattr(self, "_cs_wanted", None)
        if wanted is None:
            wanted = self._cs_wanted = {}
        for combo, key, data in ((self.cmbBackgroundLayer, "bg_layer_id", bg_data),
                                 (self.cmbTileLayer, "tile_layer_id", tile_data)):
            current = combo.currentData() or ""
            values = [v for _t, v in data]
            # 選んでいた CS Map / CS Valley が今の解析に無いときは覚えておき、
            # それがある解析に戻ったら選び直す（利用者が他を選んだら忘れる）
            if current.startswith(_CS_MAP_CHOICE_PREFIX) and current not in values:
                wanted[key] = current
            self._set_combo_data(combo, data)
            if not combo.currentData() and wanted.get(key) in values:
                with QSignalBlocker(combo):
                    combo.setCurrentIndex(values.index(wanted[key]))
        self._set_combo_data(self.cmbGpkgLayer, gpkg_data)

    @staticmethod
    def _set_combo_data(combo, data):
        current = combo.currentData()
        with QSignalBlocker(combo):
            combo.clear()
            for text, value in data:
                combo.addItem(text, value)
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)

    def _update_preview_status(self):
        if self.preview_canvas is None:
            return
        center = self.preview_canvas.center()
        scale = self.preview_canvas.scale()
        crs = self.preview_canvas.mapSettings().destinationCrs()
        crs_text = crs.authid() if crs.isValid() else "Unknown CRS"
        self.lblPreviewStatus.setText("{:.2f}, {:.2f}".format(center.x(), center.y()))
        self.lblPreviewStatusScale.setText("1 : {:,}".format(int(round(scale))))
        self.lblPreviewStatusCrs.setText(crs_text)
        # 面積（独立表示）
        try:
            import math as _math
            ext = self.preview_canvas.extent()
            w, h = ext.width(), ext.height()
            if crs.isValid() and crs.isGeographic():
                cy = (ext.yMinimum() + ext.yMaximum()) / 2.0
                mx = 111320.0 * _math.cos(_math.radians(abs(cy)))
                area_m2 = (w * mx) * (h * 111320.0)
            else:
                area_m2 = w * h
            area_ha = area_m2 / 1e4
            if area_ha >= 100:
                area_text = "{:.0f} ha".format(area_ha)
            elif area_ha >= 1:
                area_text = "{:.1f} ha".format(area_ha)
            else:
                area_text = "{:.2f} ha".format(area_ha)
        except Exception:
            area_text = "---"
        self.lblPreviewStatusArea.setText(area_text)

    def _schedule_remote_coverage_update(self):
        timer = getattr(self, "_remote_coverage_timer", None)
        if timer is not None:
            timer.start()

    def _update_remote_coverage_overlay(self):
        """Show fetchable DEM tiles in yellow before acquisition.

        Overseas sources and Nagano Prefecture (Sabo and Rinmu tiles together).
        GSI, VIRTUAL SHIZUOKA and global Terrarium are deliberately excluded.
        The source below the current preview is detected with exactly the same
        coverage rule used for the DEM/DSM browser choices.
        """
        overlay = getattr(self, "_remote_coverage_overlay", None)
        canvas = getattr(self, "preview_canvas", None)
        if overlay is None or canvas is None or canvas.extent().isEmpty():
            return

        from .remote_coverage import available_shapes

        # 取得元ごとに別々に描く（どの枠線も消えない）。長野は砂防課と林務部の
        # 2種類が重なるので、網目でなく一方向ずつの斜線にする（砂防課は右上がり、
        # 林務部は右下がり）。1種類の所は斜線、2種類が重なる所だけ網目になる。
        found = available_shapes(canvas)

        if not found:
            overlay.reset()
            return
        nagano_directions = {"nagano_sabo": (1,), "nagano_rinmu": (-1,)}
        overlay.set_groups(
            [[(geometry, crs)] for _key, (geometry, crs) in found],
            [nagano_directions.get(key) for key, _shape in found])
        self._sync_remote_coverage_exclusions()

    def _setup_canvas_sync(self):
        """本体地図との位置合わせをつなぐ。

        範囲は常時は連動させない（動かすたびに地図を 2 枚描いて重くなる）。
        ボタンを押したときだけ合わせる。座標系だけは本体地図に追従する。
        """
        if self.iface is not None:
            self.iface.mapCanvas().destinationCrsChanged.connect(self._on_main_crs_changed)
        self.preview_canvas.extentsChanged.connect(self._update_preview_status)
        self.preview_canvas.extentsChanged.connect(self._on_preview_extent_for_snap)
        self.btnPreviewFromMain.clicked.connect(self._on_preview_from_main_clicked)
        self.btnMainFromPreview.clicked.connect(self._sync_preview_to_main)
        self._sync_main_to_preview()

    def _on_preview_from_main_clicked(self):
        self._sync_main_to_preview()

    def _sync_main_to_preview(self, force=False):
        """プレビューを本体地図の座標系・中心・縮尺に合わせる（1 回だけ）。"""
        if self.preview_canvas is None or self.iface is None:
            return
        if self._map_locked and not force:
            return  # ロック中はプレビューを動かさない
        if self.preview_canvas.width() == 0 or self.preview_canvas.height() == 0:
            return  # 0px キャンバスへの zoom 操作は内部状態を壊すためスキップ
        main = self.iface.mapCanvas()
        self.preview_canvas.setDestinationCrs(main.mapSettings().destinationCrs())
        current = self.preview_canvas.extent()
        if current.isEmpty() or not current.isFinite():
            # 範囲が未設定のままの setCenter()+zoomScale() は NaN になるので、
            # 先に範囲を直接入れる
            self.preview_canvas.setExtent(main.extent())
        self.preview_canvas.setCenter(main.center())
        self.preview_canvas.zoomScale(main.scale())
        self.preview_canvas.refresh()
        self._update_preview_status()

    def _sync_preview_to_main(self):
        """本体地図をプレビューの中心・縮尺に合わせる（1 回だけ）。"""
        if self.preview_canvas is None or self.iface is None:
            return
        if self.preview_canvas.extent().isEmpty():
            return  # 空範囲は本体地図へ渡さない（1:1 への巻き込み防止）
        center = self.preview_canvas.center()
        if center.x() != center.x() or center.y() != center.y():
            return  # NaN 座標は渡さない（NaN != NaN が True になる性質を利用）
        main = self.iface.mapCanvas()
        main.setCenter(center)
        main.zoomScale(self.preview_canvas.scale())
        main.refresh()

    def _on_main_crs_changed(self):
        """本体地図の座標系が変わったら、見ている場所のままプレビューも変える。"""
        if self.preview_canvas is None or self.iface is None:
            return
        crs = self.iface.mapCanvas().mapSettings().destinationCrs()
        if not crs.isValid() or crs == self.preview_canvas.mapSettings().destinationCrs():
            return
        self.preview_canvas.setDestinationCrs(crs)  # 範囲は QGIS が変換する
        if self._map_locked and self._lock_analysis_extent is not None:
            self._lock_analysis_extent = self._get_analysis_extent()
        self.preview_canvas.refresh()
        self._update_preview_status()

    def _get_analysis_extent(self, analysis_number=None):
        """解析（省略時は選択中）のファイルの範囲をキャンバス座標系で返す。なければ None。"""
        if analysis_number is None:
            analysis_number = self.cmbAnalysisNumber.currentData()
        if not analysis_number:
            return None
        out_dir = self._terrain_output_dir()
        from osgeo import gdal, ogr
        from qgis.core import QgsRectangle, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
        ext = None
        an_dir = os.path.join(out_dir, analysis_number)
        if not os.path.isdir(an_dir):
            return None
        canvas_crs = (self.preview_canvas.mapSettings().destinationCrs()
                      if self.preview_canvas is not None else None)
        for fname in os.listdir(an_dir):
            fpath = os.path.join(an_dir, fname)
            if fname.endswith(".tif"):
                ds = gdal.Open(fpath)
                if ds is None:
                    continue
                gt = ds.GetGeoTransform()
                w, h = ds.RasterXSize, ds.RasterYSize
                xmin = gt[0]
                xmax = gt[0] + gt[1] * w
                ymax = gt[3]
                ymin = gt[3] + gt[5] * h
                r = QgsRectangle(xmin, ymin, xmax, ymax)
                try:
                    src_crs = QgsCoordinateReferenceSystem()
                    src_crs.createFromWkt(ds.GetProjectionRef())
                    if (canvas_crs is not None and src_crs.isValid()
                            and canvas_crs.isValid() and src_crs != canvas_crs):
                        xf = QgsCoordinateTransform(src_crs, canvas_crs, QgsProject.instance())
                        r = xf.transformBoundingBox(r)
                except Exception:  # nosec B110
                    pass
                ds = None
                if r.isEmpty():
                    continue
                # combineExtentWith は自分を広げるだけで何も返さない（None）
                if ext is None:
                    ext = QgsRectangle(r)
                else:
                    ext.combineExtentWith(r)
            elif fname.endswith(".gpkg"):
                ds = ogr.Open(fpath)
                if ds is None:
                    continue
                for i in range(ds.GetLayerCount()):
                    lyr = ds.GetLayerByIndex(i)
                    env = lyr.GetExtent()  # (xmin, xmax, ymin, ymax)
                    r = QgsRectangle(env[0], env[2], env[1], env[3])
                    try:
                        srs = lyr.GetSpatialRef()
                        if srs is not None:
                            src_crs = QgsCoordinateReferenceSystem()
                            src_crs.createFromWkt(srs.ExportToWkt())
                            if (canvas_crs is not None and src_crs.isValid()
                                    and canvas_crs.isValid() and src_crs != canvas_crs):
                                xf = QgsCoordinateTransform(src_crs, canvas_crs, QgsProject.instance())
                                r = xf.transformBoundingBox(r)
                    except Exception:  # nosec B110
                        pass
                    if not r.isEmpty():
                        # combineExtentWith は自分を広げるだけで何も返さない（None）
                        if ext is None:
                            ext = QgsRectangle(r)
                        else:
                            ext.combineExtentWith(r)
                ds = None
        return ext

    def _enforce_lock_extent(self):
        """ロック中に解析範囲へズームする（解析番号切り替え時等に使用）。"""
        if self.preview_canvas is None or self._lock_analysis_extent is None:
            return
        self.preview_canvas.setExtent(self._lock_analysis_extent)
        self.preview_canvas.refresh()

    def _apply_map_lock(self, locked):
        """地図ロックを適用/解除する内部メソッド。"""
        if self.preview_canvas is None:
            return
        if locked:
            self._lock_analysis_extent = self._get_analysis_extent()
            self._locked_tool = LockedMapTool(self.preview_canvas)
            self.preview_canvas.setMapTool(self._locked_tool)
            # 解析範囲があればそこへズーム
            if self._lock_analysis_extent is not None:
                self.preview_canvas.setExtent(self._lock_analysis_extent)
                self.preview_canvas.refresh()
        else:
            self._lock_analysis_extent = None
            self._locked_tool = None
            self.preview_canvas.setMapTool(self._pan_tool)

    def _on_map_lock_toggled(self, checked):
        """地図ロックチェックボックスの切り替えハンドラ。"""
        self._map_locked = checked
        self.btnPreviewFromMain.setEnabled(not checked)
        self._apply_map_lock(checked)

    def _finish_init(self):
        """showMaximized()後にキャンバスサイズが確定してから呼ばれる。
        プレビューを本体地図の範囲に一度合わせ、レイヤーを表示する。"""
        if self.preview_canvas is None:
            return
        if self.preview_canvas.width() == 0 or self.preview_canvas.height() == 0:
            QTimer.singleShot(50, self._finish_init)
            return

        main = self.iface.mapCanvas() if self.iface is not None else None

        # ─── Step 1: メインの現在 extent を setExtent() でプレビューへ直接適用 ───
        # setCenter()+zoomScale() は未初期化キャンバスで NaN になる。
        # _zoom_preview_to_layer_if_needed() が動く理由と同じ：setExtent() は
        # 現在の canvas 状態に依存せず直接セットできる。
        # メインは触らない（触るほど壊れる）。
        self.preview_canvas.blockSignals(True)
        try:
            if main is not None:
                crs = main.mapSettings().destinationCrs()
                if crs.isValid():
                    self.preview_canvas.setDestinationCrs(crs)
                main_ext = main.extent()
                if not main_ext.isNull() and main_ext.width() > 0:
                    self.preview_canvas.setExtent(main_ext)
        finally:
            self.preview_canvas.blockSignals(False)

        # ─── Step 2: レイヤーをプレビューに適用 ───
        self._restore_layer_combos_if_unset()
        self._refresh_preview_canvas()
        self._pending_apply_layer_display = False

        # ─── Step 3: 初期化完了 ───
        self._initializing = False
        self._connect_interactive_signals()
        _preload_scipy_ndimage()  # 解析の1回目に読み込みで止まらないように

        self.preview_canvas.refresh()
        self._update_preview_status()
        self._schedule_remote_coverage_update()
        self._schedule_post_init_apply()
        QTimer.singleShot(0, self._offer_previous_run)  # 前の解析のレイヤーが残っていれば聞く

    def _schedule_post_init_apply(self):
        if self._post_init_scheduled:
            return
        self._post_init_scheduled = True
        from qgis.PyQt.QtCore import QTimer
        QTimer.singleShot(0, self._post_init_apply)

    def _post_init_apply(self):
        self._post_init_scheduled = False
        if self.preview_canvas is None:
            return
        if self.preview_canvas.width() == 0 or self.preview_canvas.height() == 0:
            self._schedule_post_init_apply()
            return
        self._restore_layer_combos_if_unset()
        self.apply_layer_display()
        self._pending_apply_layer_display = False
        self._sync_main_to_preview(force=True)

    def _connect_project_signals(self, include_main_canvas=False):
        """プロジェクトの signal（と本体地図の座標系）をつなぐ。つないだら True。

        closeEvent でこれらを外すので、パネルを閉じて開き直したときは
        つなぎ直さないとプロジェクトの切り替え等に反応しなくなる（解析中の
        プロジェクト切り替えで中止されない、など）。二重につながないよう、
        つないだかどうかを _project_signals_connected で覚えておく。
        本体地図の destinationCrsChanged は起動時は _setup_canvas_sync がつなぐので、
        開き直したときだけ include_main_canvas=True で一緒につなぐ。
        """
        if self._project_signals_connected:
            return False
        proj = QgsProject.instance()
        # レイヤーの追加・削除で Layer Settings の選択肢を合わせる（閉じている間は
        # 受けない：閉じた画面が描き直して CS のファイルをつかんだままにしないよう）
        proj.layersAdded.connect(self._refresh_layer_combos)
        proj.layersRemoved.connect(self._refresh_layer_combos)
        # プロジェクトを開いた後にもレイヤー選択を復元する
        proj.readProject.connect(self._on_project_read)
        # プロジェクト保存時に出力先ラベル更新 + レイヤー設定をプロジェクトへ書込
        proj.projectSaved.connect(self._update_out_dir_label)
        proj.projectSaved.connect(self._save_layer_settings_to_project)
        # プロジェクトクリア時に地形グループ参照をリセット（解析中なら中止）
        proj.cleared.connect(self._on_project_cleared)
        # 他のアプリ（ファイルマネージャー等）から QGIS に戻ったとき、使い回せる
        # 範囲を出力先のファイルから読み直す（手で消したファイルを表示から外す）
        QtWidgets.QApplication.instance().applicationStateChanged.connect(
            self._on_application_state_changed)
        if include_main_canvas and self.iface is not None:
            self.iface.mapCanvas().destinationCrsChanged.connect(self._on_main_crs_changed)
        self._project_signals_connected = True
        return True

    def initialize_window_mode(self):
        # パネルを閉じた後に開き直したとき: closeEvent で外した signal を
        # つなぎ直し、閉じている間に開かれたかもしれないプロジェクトに合わせる
        # （プロジェクトを開いたときと同じ処理）。起動直後はつないであるので何もしない。
        if self._connect_project_signals(include_main_canvas=True):
            self._on_project_read()
            self._reapply_run_display()
        standalone = True
        QSettings().setValue("forestry_operations_lite/standalone_window", True)
        with QSignalBlocker(self.chkStandaloneWindow):
            self.chkStandaloneWindow.setChecked(standalone)
        self._apply_window_mode(standalone)

    def _apply_window_mode(self, checked):
        from qgis.PyQt.QtCore import QTimer
        QSettings().setValue("forestry_operations_lite/standalone_window", True)
        if getattr(self, '_initializing', False) and self.iface is not None:
            mc = self.iface.mapCanvas()
            self._saved_main_center = mc.center()
            self._saved_main_scale  = mc.scale()
            self._saved_main_extent = mc.extent()   # extent を直接保存（setExtent で確実に復元できる）
        self._show_as_window()
        QTimer.singleShot(300, self._finish_init)

    def _preview_debug_log_path(self):
        """Preview rendering diagnostics log path."""
        try:
            return os.path.join(self._terrain_output_dir(), "preview_debug.log")
        except Exception:  # nosec B110
            return os.path.join(
                os.path.expanduser("~"),
                ".qgis",
                "forestry_operations_lite",
                "preview_debug.log",
            )

    def _preview_debug_rect(self, rect):
        if rect is None:
            return None
        try:
            return {
                "xmin": rect.xMinimum(),
                "ymin": rect.yMinimum(),
                "xmax": rect.xMaximum(),
                "ymax": rect.yMaximum(),
                "empty": rect.isEmpty(),
            }
        except Exception as exc:  # nosec B110
            return {"error": repr(exc)}

    def _preview_debug_point(self, pt):
        if pt is None:
            return None
        try:
            return {"x": pt.x(), "y": pt.y()}
        except Exception as exc:  # nosec B110
            return {"error": repr(exc)}

    def _preview_debug_crs(self, crs):
        if crs is None:
            return None
        try:
            return {
                "authid": crs.authid(),
                "description": crs.description(),
                "valid": crs.isValid(),
            }
        except Exception as exc:  # nosec B110
            return {"error": repr(exc)}

    def _preview_debug_layer_info(self, lyr):
        if lyr is None:
            return None
        info = {}
        for key, getter in (
            ("id", lambda: lyr.id()),
            ("name", lambda: lyr.name()),
            ("type", lambda: int(lyr.type())),
            ("valid", lambda: lyr.isValid()),
            ("crs", lambda: self._preview_debug_crs(lyr.crs())),
            ("extent", lambda: self._preview_debug_rect(lyr.extent())),
            ("opacity", lambda: lyr.opacity()),
            ("source", lambda: lyr.source()),
        ):
            try:
                info[key] = getter()
            except Exception as exc:  # nosec B110
                info[key] = {"error": repr(exc)}
        try:
            provider = lyr.dataProvider()
            info["provider"] = provider.name() if provider is not None else None
        except Exception as exc:  # nosec B110
            info["provider"] = {"error": repr(exc)}
        try:
            renderer = lyr.renderer()
            info["renderer"] = renderer.type() if renderer is not None else None
        except Exception as exc:  # nosec B110
            info["renderer"] = {"error": repr(exc)}
        return info

    def _preview_debug_canvas_state(self, canvas=None):
        canvas = canvas or self.preview_canvas
        if canvas is None:
            return None
        state = {}
        for key, getter in (
            ("width", lambda: canvas.width()),
            ("height", lambda: canvas.height()),
            ("scale", lambda: canvas.scale()),
            ("center", lambda: self._preview_debug_point(canvas.center())),
            ("extent", lambda: self._preview_debug_rect(canvas.extent())),
            ("destination_crs", lambda: self._preview_debug_crs(canvas.mapSettings().destinationCrs())),
            ("is_frozen", lambda: canvas.isFrozen()),
            ("render_flag", lambda: canvas.renderFlag()),
            ("current_layer_ids", lambda: [lyr.id() for lyr in canvas.layers()]),
        ):
            try:
                state[key] = getter()
            except Exception as exc:  # nosec B110
                state[key] = {"error": repr(exc)}
        return state

    def _preview_debug_state(self):
        try:
            analysis_number = self.cmbAnalysisNumber.currentData()
        except Exception:  # nosec B110
            analysis_number = None
        return {
            "analysis_number": analysis_number,
            "loaded_terrain_layers": dict(getattr(self, "_loaded_terrain_layers", {})),
            "loaded_terrain_basenames": dict(getattr(self, "_loaded_terrain_basenames", {})),
            "terrain_cycle_state": dict(getattr(self, "_terrain_cycle_state", {})),
            "flow_buffer_layer_ids": list(getattr(self, "_flow_buffer_layer_ids", [])),
            "flow_buffer_mem_paths": list(getattr(self, "_flow_buffer_mem_paths", [])),
            "filter_state": dict(getattr(self, "_filter_state", {})),
            "flow_buffer_state": getattr(self, "_flow_buffer_state", None),
            "filter_state_tc": getattr(self, "_filter_state_tc", None),
            "flow_buffer_state_tc": getattr(self, "_flow_buffer_state_tc", None),
            "terrain_layers_visible": getattr(self, "_terrain_layers_visible", None),
            "map_locked": getattr(self, "_map_locked", None),
            "pending_apply_layer_display": getattr(self, "_pending_apply_layer_display", None),
            "terrain_project_update_depth": getattr(self, "_terrain_project_update_depth", None),
        }

    # 診断ログは止めている（1.2.0〜1.3.0 では出力フォルダへ上限なく書き足していた）。
    _PREVIEW_DEBUG_LOG_ENABLED = False

    def _remove_preview_debug_logs(self):
        """以前の版が出力フォルダに残した preview_debug.log を消す（そのとき開いている
        プロジェクトの出力フォルダと、未保存時に使うフォルダ）。

        QGIS を開いたまま更新すると、QGIS を閉じるまで古い版のパネルが書き続ける
        ことがある。消したら済みにせず、ログが無いと確かめられたときだけ済みにする。"""
        settings = QSettings()
        flag = "ForestryOperationsLite/preview_debug_log_removed"
        if settings.value(flag, False, type=bool):
            return
        found = False
        folders = [os.path.join(os.path.expanduser("~"), ".qgis",
                                "forestry_operations_lite")]
        home = QgsProject.instance().homePath()
        if home:
            folders.append(os.path.join(home, "forestry_operations_lite"))
        for folder in folders:
            path = os.path.join(folder, "preview_debug.log")
            if not os.path.isfile(path):
                continue
            found = True
            try:
                os.remove(path)
            except OSError:  # nosec B110
                pass
        if found:
            # この起動中は古いパネルがまだ書くかもしれないので、済みにしない
            type(self)._preview_debug_log_removed_this_session = True
        elif home and not type(self)._preview_debug_log_removed_this_session:
            # 消したのとは別の起動で、プロジェクトのフォルダにも無いと確かめられた
            settings.setValue(flag, True)

    _preview_debug_log_removed_this_session = False

    def _preview_debug_log(self, event, **payload):
        """Append preview diagnostics as JSONL; diagnostics must never affect UI."""
        if not self._PREVIEW_DEBUG_LOG_ENABLED:
            return
        try:
            import json
            from datetime import datetime

            path = self._preview_debug_log_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            row = {
                "ts": datetime.now().isoformat(timespec="milliseconds"),
                "event": event,
                "payload": payload,
                "state": self._preview_debug_state(),
            }
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        except Exception:  # nosec B110
            pass

    def _begin_terrain_project_update(self, reason):
        self._terrain_project_update_depth = (
            getattr(self, "_terrain_project_update_depth", 0) + 1
        )
        self._preview_debug_log(
            "terrain_project_update.begin",
            reason=reason,
            depth=self._terrain_project_update_depth,
        )

    def _end_terrain_project_update(self, reason):
        self._terrain_project_update_depth = max(
            0, getattr(self, "_terrain_project_update_depth", 0) - 1
        )
        self._preview_debug_log(
            "terrain_project_update.end",
            reason=reason,
            depth=self._terrain_project_update_depth,
        )

    def _refresh_preview_canvas(self):
        if self.preview_canvas is None:
            self._preview_debug_log("refresh_preview_canvas.skip", reason="no_canvas")
            return
        if self.preview_canvas.width() == 0 or self.preview_canvas.height() == 0:
            self._pending_apply_layer_display = True
            self._preview_debug_log(
                "refresh_preview_canvas.skip",
                reason="zero_size",
                canvas=self._preview_debug_canvas_state(),
            )
            return
        # 解析を切り替えたら、CS Map / CS Valley の選択肢をその解析のものにする
        if getattr(self, "_cs_choices_key", None) != getattr(self, "_active_analysis_key", None):
            self._update_layer_combo_items()
        bg   = self._get_selected_layer(self.cmbBackgroundLayer)
        tile = self._get_selected_layer(self.cmbTileLayer)
        gpkg = self._get_selected_layer(self.cmbGpkgLayer)
        # レイヤー表示 ON/OFF ボタンの状態を反映
        if not getattr(self, "btnGpkgLayerVis", None) or not self.btnGpkgLayerVis.isChecked():
            gpkg = None
        if not getattr(self, "btnTileLayerVis", None) or not self.btnTileLayerVis.isChecked():
            tile = None
        if not getattr(self, "btnBgLayerVis", None) or not self.btnBgLayerVis.isChecked():
            bg = None
        # CS Map / CS Valley は解析を切り替えると別のレイヤーになるので、ここでも
        # Layer Settings の不透明度を合わせる（プロジェクトのレイヤーは apply_layer_display）
        _own = set(getattr(self, "_cs_map_layers", {}).values())
        for _lyr, _spin in ((bg, self.spinBgOpacity), (tile, self.spinTileOpacity)):
            if _lyr in _own and abs(_lyr.opacity() - _spin.value() / 100.0) > 1e-9:
                _lyr.setOpacity(_spin.value() / 100.0)
                _lyr.triggerRepaint()
        # 地形解析ラスターを収集（ONになっているもののみ）
        proj = QgsProject.instance()
        terrain_lyrs = []
        if getattr(self, "_terrain_layers_visible", True):
            flow_lids = set(getattr(self, "_loaded_terrain_layers", {}).get("flow", []))
            flow_buf_added = False
            _loaded = getattr(self, "_loaded_terrain_layers", {})
            # dict の挿入順（＝ボタンをクリックした順）ではなく _KEY_RANK
            # （ランクが高い＝上）に従って積み順を決める。
            for key in sorted(_loaded.keys(),
                               key=lambda k: self._KEY_RANK.get(k, 0),
                               reverse=True):
                ids = _loaded[key]
                for lid in ids:
                    lyr = proj.mapLayer(lid)
                    if lyr is not None and lyr.isValid():
                        terrain_lyrs.append(lyr)
                    # flowレイヤーの直後にバッファ滲みレイヤーを挿入
                    if lid in flow_lids and not flow_buf_added:
                        for blid in getattr(self, "_flow_buffer_layer_ids", []):
                            blyr = proj.mapLayer(blid)
                            if blyr is not None and blyr.isValid():
                                terrain_lyrs.append(blyr)
                        flow_buf_added = True
        # Top -> bottom order: terrain raster > gpkg > tile > bg
        layer_stack = []
        for lyr in terrain_lyrs + [gpkg, tile, bg]:
            if lyr is not None and lyr.isValid():
                layer_stack.append(lyr)
        self._preview_debug_log(
            "refresh_preview_canvas.before",
            selected_layers={
                "gpkg": self._preview_debug_layer_info(gpkg),
                "tile": self._preview_debug_layer_info(tile),
                "background": self._preview_debug_layer_info(bg),
            },
            terrain_layer_stack=[self._preview_debug_layer_info(lyr) for lyr in terrain_lyrs],
            layer_stack=[self._preview_debug_layer_info(lyr) for lyr in layer_stack],
            canvas_before=self._preview_debug_canvas_state(),
        )
        # キャンバス自体への blockSignals はやめる（QgsMapCanvas はレイヤ/範囲変更→
        # 再描画の内部シグナル連鎖で動くため、止めると環境によって再描画がキック
        # されず真っ白のまま残ることがある）。
        # 範囲は動かさない（表示の切り替えで、見ている場所を変えない）。
        try:
            if self.iface is not None:
                main = self.iface.mapCanvas()
                dest_crs = main.mapSettings().destinationCrs()
                if dest_crs.isValid():
                    # CRS が変わったときだけ更新（毎回 set すると内部リセットが走る）
                    if self.preview_canvas.mapSettings().destinationCrs() != dest_crs:
                        self.preview_canvas.setDestinationCrs(dest_crs)
            self.preview_canvas.setLayers(layer_stack)
        except Exception as exc:
            self._preview_debug_log(
                "refresh_preview_canvas.error",
                error=repr(exc),
                canvas=self._preview_debug_canvas_state(),
            )
            raise
        self._preview_debug_log(
            "refresh_preview_canvas.after_set_layers",
            layer_stack_ids=[lyr.id() for lyr in layer_stack],
            canvas_after=self._preview_debug_canvas_state(),
        )
        # 選ばれなくなった CS Map / CS Valley はファイルを閉じる（描き替えた後なので外せる）
        self._release_cs_map_layers(keep=self._selected_cs_map_paths())
        # プレビューに描いている CS Map / CS Valley は、Run のグループにも出す
        self._sync_cs_group_layers([lyr for lyr in (bg, tile) if lyr is not None])
        # 並びが前と同じだと layersChanged が来ない（レイヤーを消したときはキャンバスが
        # 先に外していることがある）ので、凡例はここで必ず作り直す
        self._update_preview_legend()
        self.preview_canvas.refresh()
        self._preview_debug_log(
            "refresh_preview_canvas.refresh_requested",
            canvas=self._preview_debug_canvas_state(),
        )
        # 範囲変更（_zoom_preview_to_* 等）が一連で走ったあと、イベントループが
        # 一周してから最終の再描画を1回確実にキックする（真っ白対策）。
        from qgis.PyQt.QtCore import QTimer
        QTimer.singleShot(0, self._final_preview_refresh)
        self._update_preview_status()

    def _final_preview_refresh(self):
        from qgis.PyQt import sip
        canvas = self.preview_canvas
        if canvas is None:
            self._preview_debug_log("final_preview_refresh.skip", reason="no_canvas")
            return
        if sip.isdeleted(canvas):
            self._preview_debug_log("final_preview_refresh.skip", reason="deleted_canvas")
            return
        self._preview_debug_log(
            "final_preview_refresh.before",
            canvas=self._preview_debug_canvas_state(canvas),
        )
        canvas.refresh()
        self._preview_debug_log(
            "final_preview_refresh.after",
            canvas=self._preview_debug_canvas_state(canvas),
        )

    def _zoom_preview_to_layer_if_needed(self, lyr):
        """レイヤ範囲がプレビューキャンバスと重ならない場合のみズーム。
        レイヤ CRS → キャンバス CRS へ変換してから比較する。"""
        if self.preview_canvas is None or lyr is None or not lyr.isValid():
            return
        try:
            lyr_ext = lyr.extent()
            if lyr_ext.isEmpty():
                return
            canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
            lyr_crs = lyr.crs()
            if lyr_crs.isValid() and canvas_crs.isValid() and lyr_crs != canvas_crs:
                from qgis.core import QgsCoordinateTransform as _CT
                xf = _CT(lyr_crs, canvas_crs, QgsProject.instance())
                lyr_ext = xf.transformBoundingBox(lyr_ext)
            if lyr_ext.isEmpty():
                return
            if not self.preview_canvas.extent().intersects(lyr_ext):
                self.preview_canvas.setExtent(lyr_ext)
                self.preview_canvas.refresh()
        except Exception:  # nosec B110
            pass

    def _zoom_preview_to_base_layers_if_needed(self, bg, tile, gpkg):
        if self.preview_canvas is None:
            return
        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        combined = None
        for lyr in (bg, tile, gpkg):
            if lyr is None or not lyr.isValid():
                continue
            ext = lyr.extent()
            if ext.isEmpty():
                continue
            try:
                lyr_crs = lyr.crs()
                if lyr_crs.isValid() and canvas_crs.isValid() and lyr_crs != canvas_crs:
                    from qgis.core import QgsCoordinateTransform as _CT
                    xf = _CT(lyr_crs, canvas_crs, QgsProject.instance())
                    ext = xf.transformBoundingBox(ext)
            except Exception:  # nosec B110
                pass
            if ext.isEmpty():
                continue
            # combineExtentWith は自分を広げるだけで何も返さない（None）
            if combined is None:
                combined = QgsRectangle(ext)
            else:
                combined.combineExtentWith(ext)
        if combined is None or combined.isEmpty():
            return
        if self.preview_canvas.extent().isEmpty() or not self.preview_canvas.extent().intersects(combined):
            self.preview_canvas.setExtent(combined)
            self.preview_canvas.refresh()

    def _get_selected_layer(self, combo):
        layer_id = combo.currentData()
        if not layer_id:
            return None
        if layer_id.startswith(_CS_MAP_CHOICE_PREFIX):
            if getattr(self, "_cs_suspended", 0):
                return None  # フォルダを消している間はファイルを開かない
            path = self._cs_product_path(layer_id[len(_CS_MAP_CHOICE_PREFIX):])
            return self._cs_map_layer(path) if path else None
        return QgsProject.instance().mapLayer(layer_id)

    # ------------------------------------------------------------------ #
    #  CS Map / CS Valley（解析の一部。プロジェクトに入れないベースマップ）  #
    # ------------------------------------------------------------------ #

    def _cs_product_path(self, kind):
        """選んでいる解析の CS Map / CS Valley のファイル。無ければ None。"""
        key = getattr(self, "_active_analysis_key", None)
        if not key or kind not in _CS_PRODUCTS:
            return None
        try:
            path = os.path.join(self._terrain_output_dir(), key, _CS_PRODUCTS[kind][0])
        except Exception:  # nosec B110
            return None
        return path if os.path.isfile(path) else None

    def _cs_map_choices(self):
        """Layer Settings に出す、選んでいる解析の CS Map / CS Valley。"""
        return [(name, _CS_MAP_CHOICE_PREFIX + kind)
                for kind, (_file, name) in _CS_PRODUCTS.items()
                if self._cs_product_path(kind)]

    def _cs_map_layer(self, path):
        """path のレイヤー（プロジェクトには入れない）。読めなければ None。

        読み込んだものは選ばれている間だけ持っておく（使わなくなったら
        _release_cs_map_layers で手放し、ファイルを閉じる）。
        """
        layers = getattr(self, "_cs_map_layers", None)
        if layers is None:
            layers = self._cs_map_layers = {}
        lyr = layers.get(path)
        if lyr is not None:
            return lyr
        name = next((n for f, n in _CS_PRODUCTS.values()
                     if f == os.path.basename(path)), os.path.basename(path))
        lyr = QgsRasterLayer(path, name)
        if not lyr.isValid():
            return None
        self._apply_cs_map_style(lyr)
        layers[path] = lyr
        return lyr

    def _release_cs_map_layers(self, keep=(), *, force=False):
        """持っている CS Map / CS Valley のレイヤーのうち、keep（パス）以外を手放す。

        プレビューに描いている間は手放さない（force=True のときはプレビューから
        外してから手放す：解析フォルダを消す・移す前、プロジェクト切替、終了のとき。
        Windows ではファイルがつかまれていると消せない）。
        """
        layers = getattr(self, "_cs_map_layers", None)
        if not layers:
            return
        canvas = getattr(self, "preview_canvas", None)
        drawn = set()
        if canvas is not None:
            drawn = {lyr.id() for lyr in canvas.layers()}
        drop = [p for p, lyr in layers.items()
                if p not in keep and (force or lyr.id() not in drawn)]
        if not drop:
            return
        drop_ids = {layers[p].id() for p in drop}
        if canvas is not None and drawn & drop_ids:
            canvas.stopRendering()
            canvas.setLayers([lyr for lyr in canvas.layers() if lyr.id() not in drop_ids])
        for p in drop:
            del layers[p]

    def _sync_cs_group_layers(self, shown):
        """プレビューに描いている CS Map / CS Valley を、Run のグループにも出す。

        グループに入れるのは写し（同じファイルの別のレイヤー）。プレビューの
        レイヤーとは別なので、レイヤーパネルで消されてもプレビューは困らない。
        グループは解析を選んだときに作られるので、ここでは作らない（無ければ出さない）。
        Named Export は自分のグループに CS を持っているので対象外。
        """
        if getattr(self, "_cs_group_syncing", False):
            return
        self._cs_group_syncing = True
        try:
            proj = QgsProject.instance()
            ids = getattr(self, "_cs_group_layer_ids", None)
            if ids is None:
                ids = self._cs_group_layer_ids = {}
            for path, lid in list(ids.items()):
                if proj.mapLayer(lid) is None:  # グループごと外された・手で消された
                    del ids[path]
            group = self._terrain_layer_group
            key = getattr(self, "_active_analysis_key", None)
            want = []
            if (key and self._archive_name(key) is None
                    and not getattr(self, "_cs_suspended", 0) and group is not None):
                try:
                    group_ok = (group.customProperty(self._GROUP_PROP) == "1"
                                and group.customProperty(self._RUN_KEY_PROP) in (key, None, ""))
                except RuntimeError:
                    group_ok = False
                if group_ok:
                    # 解析の CS は全部入れ、プレビューに描いているものだけチェックする
                    by_layer = {id(lyr): p for p, lyr in getattr(self, "_cs_map_layers", {}).items()}
                    shown_paths = {by_layer.get(id(lyr)) for lyr in shown} - {None}
                    for kind, (_file, name) in _CS_PRODUCTS.items():
                        path = self._cs_product_path(kind)
                        if path:
                            want.append((path, name, path in shown_paths))
            wanted_paths = {p for p, _n, _c in want}
            for path in [p for p in ids if p not in wanted_paths]:
                lid = ids.pop(path)
                if proj.mapLayer(lid) is not None:
                    proj.removeMapLayer(lid)
            default_opacity = self.spinTileOpacity.value() / 100.0
            for path, name, checked in want:
                opacity = default_opacity
                lyr = proj.mapLayer(ids.get(path, ""))
                if lyr is None:
                    lyr = QgsRasterLayer(path, name)
                    if not lyr.isValid():
                        continue
                    self._apply_cs_map_style(lyr)
                    proj.addMapLayer(lyr, False)
                    node = self._subgroup(group, "cs").addLayer(lyr)  # 下地なので一番下
                    if node is not None:
                        node.setExpanded(False)
                        node.setItemVisibilityChecked(False)
                    ids[path] = lyr.id()
                if checked:
                    src = next((s for s in shown
                                if getattr(self, "_cs_map_layers", {}).get(path) is s), None)
                    if src is not None:
                        opacity = src.opacity()
                if abs(lyr.opacity() - opacity) > 1e-9:
                    lyr.setOpacity(opacity)
                    lyr.triggerRepaint()
                self._set_run_layer_checked(lyr.id(), checked)
        finally:
            self._cs_group_syncing = False

    def _selected_cs_map_paths(self):
        paths = []
        for combo in (self.cmbBackgroundLayer, self.cmbTileLayer):
            data = combo.currentData() or ""
            if data.startswith(_CS_MAP_CHOICE_PREFIX):
                path = self._cs_product_path(data[len(_CS_MAP_CHOICE_PREFIX):])
                if path:
                    paths.append(path)
        return paths

    def _cs_map_choices_changed(self):
        """選んでいる解析の CS Map / CS Valley が、選択肢と違っていれば True。"""
        listed = [self.cmbTileLayer.itemData(i) for i in range(self.cmbTileLayer.count())]
        listed = [d for d in listed if d and d.startswith(_CS_MAP_CHOICE_PREFIX)]
        return listed != [v for _t, v in self._cs_map_choices()]

    def _set_cs_product_as_layer(self, kinds):
        """解析で作った CS Map / CS Valley（kinds）を Tile Layer にする（Set As Layer）。"""
        if not kinds or not self.chkCsMapAddTile.isChecked():
            return
        prefer = "cs_valley" if self.chkCsPreferValley.isChecked() else "cs_map"
        kind = prefer if prefer in kinds else kinds[0]
        self._refresh_layer_combos()
        index = self.cmbTileLayer.findData(_CS_MAP_CHOICE_PREFIX + kind)
        if index < 0:
            return
        self._cs_wanted.pop("tile_layer_id", None)
        self.cmbTileLayer.setCurrentIndex(index)
        # 描画のオン・オフ（Tile Layer の表示ボタン）は変えない
        self._save_layer_settings_to_project()
        self.apply_layer_display()

    def apply_layer_display(self):
        # Layer Settings で選んだレイヤーの不透明度:
        #   割り当て時にレイヤー自身の元の不透明度を退避するのみ
        #   （プラグイン終了時 / 選択解除時に復元する）。スピンの値は常に
        #   プラグイン側の設定を使う（レイヤー自身の不透明度をスピンへ
        #   読み込むことはしない——読み込むと保存済みのプラグイン設定が
        #   レイヤーの現在値で上書きされてしまうため）。
        proj = QgsProject.instance()
        bg   = self._get_selected_layer(self.cmbBackgroundLayer)
        tile = self._get_selected_layer(self.cmbTileLayer)
        gpkg = self._get_selected_layer(self.cmbGpkgLayer)
        has_base_layers = any(
            lyr is not None and lyr.isValid() for lyr in (bg, tile, gpkg)
        )
        _cur_ids = {lyr.id() for lyr in (bg, tile, gpkg) if lyr is not None}
        for _lid in list(self._orig_base_opacity):
            if _lid in _cur_ids:
                continue
            _l = proj.mapLayer(_lid)
            if _l is not None:
                _l.setOpacity(self._orig_base_opacity[_lid])
                _l.triggerRepaint()
            del self._orig_base_opacity[_lid]
        for _l, _spin in ((bg, self.spinBgOpacity),
                          (tile, self.spinTileOpacity),
                          (gpkg, self.spinGpkgOpacity)):
            if _l is None:
                continue
            if _l.id() not in self._orig_base_opacity:
                self._orig_base_opacity[_l.id()] = _l.opacity()
            _l.setOpacity(_spin.value() / 100.0)
            _l.triggerRepaint()

        if self.preview_canvas is None:
            self._pending_apply_layer_display = True
            return
        if self.preview_canvas.width() == 0 or self.preview_canvas.height() == 0:
            self._pending_apply_layer_display = True
            return

        # _finish_init 完了後（キャンバスサイズ確定後）に、
        # 初めて有効なレイヤーが設定された場合（＝起動時にレイヤー設定がなかった場合）、
        # ここで一度だけ本体地図の位置に合わせる。
        if self._initializing and self.preview_canvas.width() > 0:
            if has_base_layers:
                force = self._lock_analysis_extent is None
                self._sync_main_to_preview(force=force) # main -> preview を一度実行
                self._initializing = False

        self._refresh_preview_canvas()

    def _restore_base_layer_opacity(self):
        """Layer Settings で触った実レイヤーの不透明度を元値へ戻す。"""
        proj = QgsProject.instance()
        for _lid, _op in list(self._orig_base_opacity.items()):
            _l = proj.mapLayer(_lid)
            if _l is not None:
                _l.setOpacity(_op)
                _l.triggerRepaint()
        self._orig_base_opacity.clear()

    # ------------------------------------------------------------------ #
    #  地形解析                                                            #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _apply_vector_style(lyr, base_name):
        """base_name ごとにベクターレイヤーの色を設定"""
        from qgis.PyQt.QtGui import QColor
        from qgis.core import QgsSimpleFillSymbolLayer, QgsUnitTypes
        from qgis.PyQt.QtCore import Qt

        renderer = lyr.renderer()
        if renderer is None:
            return
        symbol = renderer.symbol()
        if symbol is None:
            return

        if base_name == "valley_zones":
            # Layer 0: 青半透明塗り + 暗アウトライン
            sl0 = symbol.symbolLayer(0)
            if sl0:
                sl0.setColor(QColor(30, 80, 220, 120))
                sl0.setStrokeColor(QColor(35, 35, 35, 255))
                sl0.setStrokeWidth(0.26)
            # Layer 1: 外周グロー（塗りなし、青半透明の太いアウトライン）
            sl1 = QgsSimpleFillSymbolLayer()
            sl1.setBrushStyle(Qt.BrushStyle.NoBrush)
            sl1.setStrokeColor(QColor(30, 80, 220, 52))
            sl1.setStrokeWidth(6)
            sl1.setStrokeWidthUnit(QgsUnitTypes.RenderUnit.RenderPixels)
            symbol.appendSymbolLayer(sl1)
        elif base_name == "unstable_zones":
            symbol.setColor(QColor(220, 0, 0, 140))
        elif base_name == "integrated_high_risk":
            symbol.setColor(QColor(200, 0, 0, 160))
        lyr.triggerRepaint()

    # 低値透過フィルタ対象キー（twi, 流量系）
    _FILTER_KEYS = {"twi", "flow_peak", "flow_mean", "tc"}

    @staticmethod
    def _raster_band_stat_flags(*names):
        try:
            from qgis.core import Qgis
            stat_enum = Qgis.RasterBandStatistic
        except (ImportError, AttributeError):
            stat_enum = None
        if stat_enum is not None:
            try:
                flag = getattr(stat_enum, names[0])
                for name in names[1:]:
                    flag |= getattr(stat_enum, name)
                return flag
            except AttributeError:
                pass

        from qgis.core import QgsRasterBandStats
        flag = getattr(QgsRasterBandStats.Stats, names[0])
        for name in names[1:]:
            flag |= getattr(QgsRasterBandStats.Stats, name)
        return flag

    @staticmethod
    def _apply_hillshade_style(lyr):
        """Hillshadeをグレースケール＋乗算(Multiply)ブレンドで描画する。
        乗算なら明部は下のElevation Backgroundの色を保ったまま陰影だけが
        乗るため、単純な半透明合成（不透明度のみの重ね合わせ）より
        カートグラフィー的に正しい見え方になる。不透明度はレイヤー側
        （呼び出し元の lyr.renderer().setOpacity）で別途設定される。"""
        from qgis.PyQt.QtGui import QPainter
        from qgis.core import QgsSingleBandGrayRenderer, QgsContrastEnhancement

        renderer = QgsSingleBandGrayRenderer(lyr.dataProvider(), 1)
        enhancement = QgsContrastEnhancement(lyr.dataProvider().dataType(1))
        enhancement.setMinimumValue(0.0)
        enhancement.setMaximumValue(255.0)
        try:
            stretch_algo = QgsContrastEnhancement.ContrastEnhancementAlgorithm.StretchToMinimumMaximum
        except AttributeError:
            stretch_algo = getattr(QgsContrastEnhancement, "StretchToMinimumMaximum")
        enhancement.setContrastEnhancementAlgorithm(stretch_algo)
        renderer.setContrastEnhancement(enhancement)
        lyr.setRenderer(renderer)
        try:
            multiply_mode = QPainter.CompositionMode.CompositionMode_Multiply
        except AttributeError:
            multiply_mode = getattr(QPainter, "CompositionMode_Multiply")
        lyr.setBlendMode(multiply_mode)

    @staticmethod
    def _apply_cs_map_style(lyr):
        """CS MAPのRGBバンドをそのままカラー表示する。
        4帯目（alpha）があれば透過帯として指定し、データ外を透明にする
        （解析ラスタの SetNoDataValue と同じ役割）。"""
        from qgis.core import QgsContrastEnhancement, QgsMultiBandColorRenderer

        renderer = QgsMultiBandColorRenderer(lyr.dataProvider(), 1, 2, 3)
        if lyr.bandCount() >= 4:
            renderer.setAlphaBand(4)
        for band, setter_name in (
            (1, "setRedContrastEnhancement"),
            (2, "setGreenContrastEnhancement"),
            (3, "setBlueContrastEnhancement"),
        ):
            setter = getattr(renderer, setter_name, None)
            if setter is None:
                continue
            enhancement = QgsContrastEnhancement(lyr.dataProvider().dataType(band))
            enhancement.setMinimumValue(0.0)
            enhancement.setMaximumValue(255.0)
            try:
                algo = QgsContrastEnhancement.ContrastEnhancementAlgorithm.NoEnhancement
            except AttributeError:
                algo = getattr(QgsContrastEnhancement, "NoEnhancement", None)
            if algo is not None:
                enhancement.setContrastEnhancementAlgorithm(algo)
            setter(enhancement)
        lyr.setRenderer(renderer)

    @staticmethod
    def _apply_raster_color(lyr, base_name, filter_mode="off"):
        """base_name ごとに目的別カラーランプを設定。
        固定値型: FS・統合リスクなど物理的意味のある値を使用。
        動的型: 実データの min/max に合わせてスケール（流量は対数スケール）。
        filter_mode: 'off'=フラット, 'low'=低値透明線形, 'mid'=下半透明→上半線形"""
        import math
        from qgis.PyQt.QtGui import QColor
        from qgis.core import (
            QgsColorRampShader, QgsRasterShader,
            QgsSingleBandPseudoColorRenderer,
        )

        # 固定値型: (value, QColor, label) のリスト。値はそのまま使用。
        FIXED = {
            # 他のレイヤーと重ねて見るため、淡い色合いのままにする（ユーザー判断）
            "stability_fs": [
                (0.0, QColor(165,   0,  38), "0"),
                (1.0, QColor(245, 251, 182), "1"),
                (2.0, QColor(206, 234, 144), "2"),
                (3.0, QColor(166, 217, 106), "3"),
                (4.0, QColor( 26, 150,  65), "4"),
            ],
            # 点数（0〜6 の整数）ごとの色。よく出る 0・2・3 は従来の色のまま、
            # 1・4・5・6 を見分けられる色にする（段階の色＝Exact で描く）
            "integrated_risk_index": [
                (0.0, QColor( 60, 180,  60), "0"),
                (1.0, QColor(150, 215, 110), "1"),
                (2.0, QColor(255, 220,   0), "2"),
                (3.0, QColor(255, 130,   0), "3"),
                (4.0, QColor(235,  60,  30), "4"),
                (5.0, QColor(190,   0,  30), "5"),
                (6.0, QColor(110,   0,  90), "6"),
            ],
            "integrated_high_risk_mask": [
                (0.0, QColor(200,   0,   0,   0), ""),
                (1.0, QColor(200,   0,   0, 160), "High Risk Areas"),
            ],
        }

        # 動的型: (QColor, label) のみ。値は実データ range に合わせて自動生成。
        # log=True のものは対数スケール（流量など分布が裾の長いデータ向け）。
        DYNAMIC = {
            # Time load (Tc): 源頭≈0・幹川で立ち上がり出口で最大の右に裾長い場。
            # 対数 + 小 floor で低い側を開き、外れ値は mean+3σ で頭打ち(robust)。
            "tc": {
                "log": True,
                "floor": 0.02,
                "robust": True,
                "colors": [
                    (QColor(255, 255, 220), "Short (headwater)"),
                    (QColor(150, 200, 130), "Mid"),
                    (QColor( 30, 100,  40), "Long (basin outlet)"),
                ],
            },
            "twi": {
                "log": False,
                "colors": [
                    (QColor(255, 255, 200), "Low"),
                    (QColor( 70, 130, 230), "Mid"),
                    (QColor(  0,  50, 180), "High"),
                ],
            },
            "flow_peak": {
                "log": True,
                "colors": [
                    (QColor(255, 235, 230), "Low"),
                    (QColor(220,  70,  40), "Mid"),
                    (QColor(150,   0,   0), "High"),
                ],
            },
            "flow_mean": {
                "log": True,
                "colors": [
                    (QColor(255, 240, 220), "Low"),
                    (QColor(235, 120,  30), "Mid"),
                    (QColor(170,  50,   0), "High"),
                ],
            },
            # 背景地形（basemap 用）。他の解析レイヤーと違い、意味の主張を
            # 持たない参照情報として、彩度を抑えた配色にする。
            # hillshade は _apply_hillshade_style（グレースケール＋乗算
            # ブレンド）で描画するため、ここには含めない。
            "elev_relief": {
                # 国土地理院の段彩に準じた低地=緑〜高標高=茶。最高点のみ
                # 「雪」ではなく岩肌を示す灰にとどめ、積雪を連想させない。
                # 茶を1段追加で保持させ、灰への遷移を最後の区間だけに狭めている。
                "log": False,
                "colors": [
                    (QColor( 92, 140,  97), "Low"),
                    (QColor(170, 179, 110), ""),
                    (QColor(214, 176, 110), ""),
                    (QColor(196, 148, 112), ""),
                    (QColor(196, 148, 112), ""),
                    (QColor(178, 178, 175), "High (exposed rock)"),
                ],
            },
        }

        # サンプル数を制限して高速化（全ピクセルスキャンは大規模ラスターで数秒かかる）
        stats = lyr.dataProvider().bandStatistics(
            1,
            ForestryOperationsLiteDockWidget._raster_band_stat_flags(
                "Min", "Max", "Mean", "StdDev"
            ),
            lyr.extent(),
            250_000,
        )
        vmin, vmax = stats.minimumValue, stats.maximumValue
        vmean, vstd = stats.mean, stats.stdDev
        if vmin >= vmax and base_name not in FIXED:
            return

        # Peak/Mean 負荷: 同フォルダの相方ラスターと min/max を共有し、
        # 同一スケールで塗る（絶対値比較を保ちつつ実データ範囲に合わせる）。
        if base_name in ("flow_peak", "flow_mean"):
            lo, hi = vmin, vmax
            _src = lyr.source().split("|")[0]
            _sib = os.path.join(
                os.path.dirname(_src),
                "flow_mean.tif" if base_name == "flow_peak" else "flow_peak.tif")
            if os.path.exists(_sib):
                from qgis.core import QgsRasterLayer as _QRL
                _sl = _QRL(_sib, "sib")
                try:
                    if _sl.isValid():
                        _ss = _sl.dataProvider().bandStatistics(
                            1,
                            ForestryOperationsLiteDockWidget._raster_band_stat_flags(
                                "Min", "Max"
                            ),
                            _sl.extent(), 250_000)
                        lo = min(lo, _ss.minimumValue)
                        hi = max(hi, _ss.maximumValue)
                finally:
                    _sl = None
                    del _sl
            DYNAMIC[base_name]["range"] = (max(lo, 1e-6), hi)

        if base_name in FIXED:
            items = [
                QgsColorRampShader.ColorRampItem(v, c, l)
                for v, c, l in FIXED[base_name]
            ]
        elif base_name in DYNAMIC:
            cfg = DYNAMIC[base_name]
            colors = cfg["colors"]
            n = len(colors)
            # "range" 指定があれば絶対値スケール、無ければ実データ min/max
            rng = cfg.get("range")
            smin, smax = (rng if rng else (vmin, vmax))
            if cfg.get("floor") is not None:
                smin = max(smin, cfg["floor"])
            if cfg.get("robust") and vstd > 0:
                smax = max(min(smax, vmean + 3.0 * vstd), smin * 1.0001)
            if cfg["log"] and smin > 0:
                log_min = math.log10(smin)
                log_max = math.log10(smax)
                values = [10 ** (log_min + (log_max - log_min) * i / (n - 1))
                          for i in range(n)]
            else:
                values = [smin + (smax - smin) * i / (n - 1) for i in range(n)]
            items = [
                QgsColorRampShader.ColorRampItem(v, c, l)
                for v, (c, l) in zip(values, colors)
            ]

            # 低値透過フィルタ適用（対象キーのみ）
            if base_name in {"twi", "flow_peak", "flow_mean", "tc"} and filter_mode in ("low", "mid"):
                n = len(items)
                # Wetland Terrain(twi)のみ、mid側は従来通りとしつつlow側の効きを
                # 調整（ユーザー指示、2026-09-24）。flow系は従来値のまま。
                mid_hidden_frac = 0.35 if base_name == "twi" else 0.5
                if filter_mode == "low":
                    if base_name == "twi":
                        # 平坦なプラトーではなく、低い値ほど強く減衰する滑らかな
                        # 曲線（指数power>1で低域を線形より押し下げる）にする。
                        power = 1.6
                        alphas = [int(255 * ((i / (n - 1)) ** power)) for i in range(n)]
                    else:
                        # 中間ストップを上限の85%に固定（low は弱めのフィルタ）
                        alphas = [0] + [int(255 * 0.85)] * (n - 2) + [255]
                else:  # mid: 下側 mid_hidden_frac=0, 残りは線形
                    mid = int(n * mid_hidden_frac)
                    upper = n - mid
                    alphas = ([0] * mid +
                              [int(255 * i / (upper - 1)) for i in range(upper)])
                new_items = []
                for item, a in zip(items, alphas):
                    c2 = QColor(item.color.red(), item.color.green(),
                                item.color.blue(), a)
                    new_items.append(
                        QgsColorRampShader.ColorRampItem(item.value, c2, item.label))
                items = new_items
        else:
            return

        ramp_min = items[0].value
        ramp_max = items[-1].value

        # Overall Risk は整数の点数なので、値ごとの色（Exact）で描く
        stepped = base_name == "integrated_risk_index"
        shader_func = QgsColorRampShader()
        shader_func.setColorRampType(
            QgsColorRampShader.Type.Exact if stepped else QgsColorRampShader.Type.Interpolated)
        shader_func.setColorRampItemList(items)
        shader_func.setMinimumValue(ramp_min)
        shader_func.setMaximumValue(ramp_max)

        # sourceColorRamp を明示しないと、シンポロジパネル側は「未分類」と
        # みなし、開いた際にQGIS既定のランプ・等間隔クラスで上書きしてしまう
        # （実機で確認済み）。ここで items と同じ色を持つグラデーションランプ
        # を由来として明示的に持たせ、UIが正しい設定として認識するようにする。
        from qgis.core import QgsGradientColorRamp, QgsGradientStop
        span = ramp_max - ramp_min
        stops = [
            QgsGradientStop(
                (it.value - ramp_min) / span if span else 0.0, it.color
            )
            for it in items[1:-1]
        ]
        source_ramp = QgsGradientColorRamp(
            items[0].color, items[-1].color, stepped, stops
        )
        shader_func.setSourceColorRamp(source_ramp)
        try:
            shader_func.setClassificationMode(
                QgsColorRampShader.ClassificationMode.Continuous
            )
        except AttributeError:
            shader_func.setClassificationMode(getattr(QgsColorRampShader, "Continuous"))

        raster_shader = QgsRasterShader()
        raster_shader.setRasterShaderFunction(shader_func)

        renderer = QgsSingleBandPseudoColorRenderer(lyr.dataProvider(), 1, raster_shader)
        # QGIS のプロパティダイアログは renderer 側の classificationMin/Max
        # も参照する。ここが NaN のままだと、見た目は正しく描けていても
        # プロパティを開いた時に未分類に近い状態として扱われ、通常操作で
        # ランプや透明度が崩れることがある。
        renderer.setClassificationMin(ramp_min)
        renderer.setClassificationMax(ramp_max)
        lyr.setRenderer(renderer)
        # 全面を塗るレイヤーは乗算で描き、下の Hillshade (DTM) の陰影が透けて見えるように
        # する（普通の合成では不透明度の残りの分しか陰影が見えない）
        if base_name in ("stability_fs", "integrated_risk_index"):
            from qgis.PyQt.QtGui import QPainter
            try:
                multiply_mode = QPainter.CompositionMode.CompositionMode_Multiply
            except AttributeError:
                multiply_mode = getattr(QPainter, "CompositionMode_Multiply")
            lyr.setBlendMode(multiply_mode)
        # triggerRepaint は呼び出し元が管理する（レイヤ追加前に呼ぶと無駄な描画になるため）

    def _on_key_opacity_changed(self, key, value):
        opacity = value / 100.0
        proj = QgsProject.instance()
        changed_ids = []
        for lid in self._loaded_terrain_layers.get(key, []):
            lyr = proj.mapLayer(lid)
            if lyr is None:
                continue
            if lyr.type() == lyr.RasterLayer:
                lyr.renderer().setOpacity(opacity)
                lyr.setOpacity(opacity)
            else:
                lyr.setOpacity(opacity)
            lyr.triggerRepaint()
            changed_ids.append(lid)
        self._save_named_export_styles(changed_ids)
        self._persist_named_export_display_state()
        if self.preview_canvas is not None:
            self.preview_canvas.refresh()
        if key in ("stability", "integrated"):
            self._update_preview_legend()

    # ── プレビューの凡例 ─────────────────────────────────────
    _LEGEND_FALLBACK_HIGH_RISK = QColor(200, 0, 0, 160)

    def _position_preview_legend(self):
        """凡例を Design Preview の見出し行の右端に置く。"""
        legend = getattr(self, "_preview_legend", None)
        grp = getattr(self, "grpPreviewCanvas", None)
        if legend is None or grp is None or not legend.isVisible():
            return
        # 見出しの文字の位置は OS のスタイルで違うので、スタイルに聞いて上下の中心をそろえる
        try:
            opt = QtWidgets.QStyleOptionGroupBox()
            grp.initStyleOption(opt)
            label = grp.style().subControlRect(
                QtWidgets.QStyle.ComplexControl.CC_GroupBox, opt,
                QtWidgets.QStyle.SubControl.SC_GroupBoxLabel, grp)
            centre_y, label_right = label.center().y(), label.right()
        except Exception:  # nosec B110
            centre_y = grp.fontMetrics().height() / 2
            label_right = grp.fontMetrics().horizontalAdvance(grp.title()) + 8
        y = max(0, round(centre_y - legend.height() / 2))
        x = max(label_right + 16, grp.width() - legend.width() - 8)
        legend.move(x, y)
        legend.raise_()

    @staticmethod
    def _legend_layer_file(lyr):
        return lyr.source().split("|")[0]

    def _legend_present_values(self, path):
        """Overall Risk のラスターに実際にある点数（整数）の一覧。ファイルが同じなら再計算しない。"""
        try:
            stat = os.stat(path)
        except OSError:
            return []
        key = (path, stat.st_mtime, stat.st_size)
        cached = self._legend_value_cache.get(key)
        if cached is not None:
            return cached
        values = []
        try:
            from osgeo import gdal as _gdal
            ds = _gdal.Open(path)
            arr = ds.GetRasterBand(1).ReadAsArray()
            nodata = ds.GetRasterBand(1).GetNoDataValue()
            ds = None
            finite = arr[np.isfinite(arr)]
            if nodata is not None:
                finite = finite[finite != nodata]
            values = sorted({int(round(v)) for v in np.unique(finite)})
        except Exception:  # nosec B110
            values = []
        self._legend_value_cache = {key: values}
        return values

    @staticmethod
    def _legend_shader_items(lyr):
        try:
            return lyr.renderer().shader().rasterShaderFunction().colorRampItemList()
        except Exception:  # nosec B110
            return []

    @staticmethod
    def _legend_color_at(items, value):
        """レイヤーの色の付け方（連続・段階）に沿って value の色を求める。"""
        if not items:
            return QColor(128, 128, 128)
        for it in items:
            if abs(it.value - value) < 1e-9:
                return QColor(it.color)
        if value <= items[0].value:
            return QColor(items[0].color)
        for a, b in zip(items, items[1:]):
            if a.value <= value <= b.value:
                t = (value - a.value) / ((b.value - a.value) or 1.0)
                ca, cb = a.color, b.color
                return QColor(round(ca.red() + (cb.red() - ca.red()) * t),
                              round(ca.green() + (cb.green() - ca.green()) * t),
                              round(ca.blue() + (cb.blue() - ca.blue()) * t),
                              round(ca.alpha() + (cb.alpha() - ca.alpha()) * t))
        return QColor(items[-1].color)

    def _legend_params(self, lyr):
        """レイヤーの解析の params.json（無ければ {}）。"""
        folder = os.path.dirname(self._legend_layer_file(lyr))
        try:
            import json
            with open(os.path.join(folder, "params.json"), encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:  # nosec B110
            return {}

    @staticmethod
    def _legend_fs_angles(params, fs_values):
        """FS の値を、その解析の土質の設定での傾斜角（度）に置き換える。

        FS は傾斜角だけで決まる（土質の値は解析全体で一つ）ので、解析と同じ式で
        0〜89.9° を細かく計算し、緩い側から最初にその FS を下回る角度を求める。
        戻り値: ([(FS, 角度)], (最小FS, その角度))。設定が無ければ None。
        """
        keys = ("phi_deg", "c_kpa", "z_m", "m_sat")
        if not all(isinstance(params.get(k), (int, float)) for k in keys):
            return None
        from .terrain import analysis as _ta
        deg = np.linspace(0.1, 89.9, 8981)
        fs = _ta.stability_fs(deg, phi_deg=params["phi_deg"], c_kpa=params["c_kpa"],
                              z_m=params["z_m"], m=params["m_sat"])
        i_min = int(np.nanargmin(fs))
        pairs = []
        for target in fs_values:
            below = np.nonzero(fs[:i_min + 1] <= target)[0]
            if below.size:
                pairs.append((target, float(deg[below[0]])))
        return pairs, (float(fs[i_min]), float(deg[i_min]))

    def _update_preview_legend(self, *_args):
        """表示中の Slope Stability / Overall Risk / High Risk の凡例を作り直す。"""
        legend = getattr(self, "_preview_legend", None)
        if legend is None:
            return
        proj = QgsProject.instance()
        items, tips = [], []
        # プレビューに今描いているレイヤーだけを凡例にする（解析データ表示をオフにした
        # とき・ボタンでレイヤーを外したときに凡例が残らないように）
        canvas = getattr(self, "preview_canvas", None)
        shown = {lyr.id() for lyr in canvas.layers()} if canvas is not None else set()
        loaded = getattr(self, "_loaded_terrain_layers", {})
        for key in ("stability", "integrated"):
            for lid in loaded.get(key, []):
                if lid not in shown:
                    continue
                lyr = proj.mapLayer(lid)
                if lyr is None:
                    continue
                stem = os.path.splitext(os.path.basename(self._legend_layer_file(lyr)))[0]
                opacity = lyr.opacity()
                if stem.endswith("stability_fs"):
                    ramp = self._legend_shader_items(lyr)
                    if len(ramp) < 2:
                        continue
                    params = self._legend_params(lyr)
                    # 名前の付いた色の点だけ凡例にする（色の区切り用の点は出さない）
                    angles = self._legend_fs_angles(
                        params, sorted({it.value for it in ramp if it.value > 0 and it.label},
                                       reverse=True))
                    if angles:
                        # 傾斜角で表す：FS の目盛り（4・3・2・1）の角度と、FS が最も小さい
                        # （最も赤い）角度を、緩い順（緑→赤）に並べる
                        pairs, (fs_min, deg_min) = angles
                        classes = [(f"{d:.0f}°", self._legend_color_at(ramp, v)) for v, d in pairs]
                        # FS が最小になる角度は、最後の目盛り（最も赤い色）と近ければ出さない
                        if not pairs or deg_min - pairs[-1][1] > 5:
                            classes.append((f"{deg_min:.0f}°", self._legend_color_at(ramp, fs_min)))
                        items.append(("classes", "Slope Stability (slope)", classes, opacity))
                        fs1 = next((d for v, d in pairs if abs(v - 1.0) < 1e-9), None)
                        tips.append(
                            "Slope Stability: colour by slope angle for this run's soil settings "
                            f"(friction angle {params['phi_deg']:g}°, cohesion {params['c_kpa']:g} kPa, "
                            f"soil depth {params['z_m']:g} m, saturation {params['m_sat']:g}). "
                            + (f"FS 1 (unstable) at about {fs1:.0f}°. " if fs1 is not None else "")
                            + f"FS is lowest at about {deg_min:.0f}° and rises again on steeper slopes.")
                    else:
                        lo, hi = ramp[0].value, ramp[-1].value
                        span = (hi - lo) or 1.0
                        stops = [((it.value - lo) / span, QColor(it.color)) for it in ramp]
                        ticks = [((it.value - lo) / span, f"{it.value:g}") for it in ramp if it.label]
                        ticks[-1] = (ticks[-1][0], ticks[-1][1] + "+")
                        items.append(("ramp", "Slope Stability (FS)", stops, ticks, opacity))
                        tips.append("Slope Stability: factor of safety (FS). Below 1 is unstable; "
                                    "higher is more stable.")
                elif stem.endswith("integrated_risk_index"):
                    ramp = self._legend_shader_items(lyr)
                    values = self._legend_present_values(self._legend_layer_file(lyr))
                    if not values:
                        continue
                    classes = [(str(v), self._legend_color_at(ramp, v)) for v in values]
                    items.append(("classes", "Overall Risk", classes, opacity))
                    tips.append("Overall Risk: sum of scores (0-6). Only scores present in this "
                                "run are listed.")
                elif stem.endswith("integrated_high_risk") or stem.endswith("integrated_high_risk_mask"):
                    color = self._LEGEND_FALLBACK_HIGH_RISK
                    try:
                        if lyr.type() == lyr.VectorLayer:
                            color = QColor(lyr.renderer().symbol().color())
                        else:
                            color = self._legend_color_at(self._legend_shader_items(lyr), 1.0)
                    except Exception:  # nosec B110
                        pass
                    items.append(("swatch", "High Risk", color, opacity))
                    params = self._legend_params(lyr)
                    thr = params.get("fs_thresh")
                    cond = f"FS below {thr:g}" if isinstance(thr, (int, float)) else "FS below the threshold"
                    angles = (self._legend_fs_angles(params, [thr])
                              if isinstance(thr, (int, float)) else None)
                    if angles and angles[0]:
                        cond += f" (slope steeper than about {angles[0][0][1]:.0f}°)"
                    tips.append(f"High Risk: Overall Risk 3 or more, or {cond}.")
        legend.set_items(items, "\n".join(tips))
        self._position_preview_legend()

    # ── プレビューの見出し（データの種類） ─────────────────────────
    _PREVIEW_TITLE = "Design Preview"
    _PREVIEW_SOURCE_MAX = 32  # 手元のファイル名が長いとき、凡例の場所を残す

    def _preview_source_text(self):
        """見出しの右に出すデータの種類。示すものが無ければ ""。

        網目を出しているときは設定中の DEM、網目が無く解析結果を選んでいる
        ときは、その解析に使った DEM（解析の params.json の記録）。レイヤーの
        ボタンのオン・オフには依らない。"""
        from .dem_source_names import dem_source_name
        if getattr(self, "_coverage_shown", False) and self._terrain_loader is not None:
            prefix, name = "DEM: ", dem_source_name(self._dem_path)
        else:
            japanese = QgsApplication.locale().startswith("ja")
            prefix, name = "解析元: " if japanese else "Analysis DEM: ", ""
            combo = getattr(self, "cmbAnalysisNumber", None)
            key = combo.currentData() if combo is not None else None
            if key:
                import json
                path = os.path.join(self._terrain_output_dir(), key, "params.json")
                try:
                    with open(path, encoding="utf-8") as f:
                        name = dem_source_name(json.load(f).get("dem_path"))
                except (OSError, ValueError, AttributeError):
                    pass  # 記録の無い古い解析は見出しだけにする
        if not name:
            return ""
        if len(name) > self._PREVIEW_SOURCE_MAX:
            half = (self._PREVIEW_SOURCE_MAX - 1) // 2
            name = name[:half] + "…" + name[-half:]
        return prefix + name

    def _update_preview_title(self):
        grp = getattr(self, "grpPreviewCanvas", None)
        if grp is None:
            return
        source = self._preview_source_text()
        # & は見出しではショートカットの印になるので、二つ重ねて文字として出す
        title = self._PREVIEW_TITLE + ("\u3000" + source.replace("&", "&&") if source else "")
        if title != grp.title():
            grp.setTitle(title)
            self._position_preview_legend()

    def _flow_filter_state(self, base_name=None):
        if base_name == "tc":
            return getattr(self, "_filter_state_tc", "off")
        return self._filter_state.get("flow", "off")

    def _set_flow_filter_state(self, base_name, value):
        if base_name == "tc":
            self._filter_state_tc = value
        else:
            self._filter_state["flow"] = value

    def _flow_buffer_state_for_base(self, base_name=None):
        if base_name == "tc":
            return getattr(self, "_flow_buffer_state_tc", "off")
        return self._flow_buffer_state

    def _set_flow_buffer_state_for_base(self, base_name, value):
        if base_name == "tc":
            self._flow_buffer_state_tc = value
        else:
            self._flow_buffer_state = value

    def _set_flow_buffer_button_state(self, state):
        labels = {
            "off":    "Buffer: Off",
            "weak":   "Buffer: Low",
            "strong": "Buffer: High",
        }
        self.btnFlowBuffer.setText(labels.get(state, labels["off"]))
        active = state != "off"
        self.btnFlowBuffer.setStyleSheet(
            ("font-size:8pt; padding:1px 2px;"
             "background:#e07050; color:white; border-radius:2px;")
            if active else
            "font-size:8pt; padding:1px 2px;"
        )

    def _sync_flow_aux_controls(self):
        base_name = self._loaded_terrain_basenames.get("flow")
        self.btnFilterFlow.setText(self._flow_filter_state(base_name))
        self._set_flow_buffer_button_state(
            self._flow_buffer_state_for_base(base_name)
        )

    def _toggle_filter(self, key):
        """湿潤地形/流量推測の低値透過フィルタを off→low→mid→off と循環する。"""
        states = ["off", "low", "mid"]
        base_name = self._loaded_terrain_basenames.get(key)
        if key == "flow":
            current = self._flow_filter_state(base_name)
        else:
            current = self._filter_state.get(key, "off")
        next_state = states[(states.index(current) + 1) % len(states)]
        self._preview_debug_log(
            "toggle_filter.start",
            key=key,
            base_name=base_name,
            current=current,
            next_state=next_state,
            loaded_ids=list(self._loaded_terrain_layers.get(key, [])),
        )
        if key == "flow":
            self._set_flow_filter_state(base_name, next_state)
        else:
            self._filter_state[key] = next_state
        if self._editing_named_export and self._terrain_layer_group is not None:
            prop = ("fop_filter_tc" if key == "flow" and base_name == "tc"
                    else "fop_filter_flow" if key == "flow"
                    else "fop_filter_wetland")
            self._terrain_layer_group.setCustomProperty(prop, next_state)

        btn = self.btnFilterWetland if key == "wetland" else self.btnFilterFlow
        btn.setText(next_state)

        # 表示中のラスタレイヤへ即時再適用
        if base_name is None:
            self._preview_debug_log(
                "toggle_filter.skip",
                key=key,
                reason="no_base_name",
            )
            return
        proj = QgsProject.instance()
        reapplied = []
        for lid in self._loaded_terrain_layers.get(key, []):
            lyr = proj.mapLayer(lid)
            if lyr is None or lyr.type() != lyr.RasterLayer:
                self._preview_debug_log(
                    "toggle_filter.layer_skip",
                    key=key,
                    layer_id=lid,
                    reason="missing_or_not_raster",
                )
                continue
            opacity = lyr.opacity()
            self._apply_raster_color(lyr, base_name, next_state)
            lyr.renderer().setOpacity(opacity)
            lyr.setOpacity(opacity)
            lyr.triggerRepaint()
            reapplied.append(self._preview_debug_layer_info(lyr))
        self._save_named_export_styles(
            self._loaded_terrain_layers.get(key, []))
        if key == "flow" and self._flow_buffer_state_for_base(base_name) != "off":
            self._apply_flow_buffer()
        self._persist_named_export_display_state()
        if self.preview_canvas is not None:
            self.preview_canvas.refresh()
        self._preview_debug_log(
            "toggle_filter.finish",
            key=key,
            base_name=base_name,
            next_state=next_state,
            reapplied_layers=reapplied,
            canvas=self._preview_debug_canvas_state(),
        )

    # バッファ強度ごとのブラー半径（ピクセル）
    _FLOW_BUFFER_SIGMA  = {"weak": 1.5, "strong": 2.5}   # Gaussian sigma（ピクセル）
    _FLOW_BUFFER_OPACITY = {"weak": 0.30, "strong": 0.33}  # 滲みレイヤーの不透明度

    @classmethod
    def _flow_buffer_sigma(cls, base_name, state):
        return cls._FLOW_BUFFER_SIGMA[state]

    @staticmethod
    def _write_flow_buffer_raster(src_path, dst_path, sigma):
        """Flow バッファ用のぼかし済み GeoTIFF を作成する。"""
        import numpy as np
        from scipy.ndimage import gaussian_filter
        from osgeo import gdal

        ds = gdal.Open(src_path)
        if ds is None:
            return False

        data = ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
        gt = ds.GetGeoTransform()
        wkt = ds.GetProjection()
        nodata = ds.GetRasterBand(1).GetNoDataValue()
        ds = None

        mask = np.isnan(data)
        if nodata is not None:
            mask |= (data == nodata)
        filled = np.where(mask, 0.0, data)
        blurred = gaussian_filter(
            filled.astype(np.float64), sigma=sigma
        ).astype(np.float32)
        blurred[mask] = nodata if nodata is not None else np.nan

        out_dir = os.path.dirname(dst_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        drv = gdal.GetDriverByName("GTiff")
        if os.path.exists(dst_path):
            try:
                drv.Delete(dst_path)
            except Exception:  # nosec B110
                pass
        out = drv.Create(dst_path, data.shape[1], data.shape[0], 1, gdal.GDT_Float32)
        if out is None:
            return False
        out.SetGeoTransform(gt)
        out.SetProjection(wkt)
        band = out.GetRasterBand(1)
        band.WriteArray(blurred)
        if nodata is not None:
            band.SetNoDataValue(nodata)
        band.FlushCache()
        out.FlushCache()
        out = None
        return True

    def _on_terrain_toggle(self, checked: bool):
        """解析データ表示トグル: ON=表示・OFF=非表示（個別設定は保持）。"""
        self._terrain_layers_visible = checked
        self._refresh_preview_canvas()

    def _on_bg_control_toggled(self, _checked=None):
        """Terrain Data タブの Hillshade/Elevation color relief チェック:
        Analysis Layer Display 側のボタンの表示/非表示を切り替える。
        OFF にしたときに表示中であれば、そのレイヤーも隠す。"""
        for key, chk, btn, sp in (
            ("hillshade",   self.chkGenHillshade,  self.chkLoadHillshade,  self.spinOpacityHillshade),
            ("elev_relief", self.chkGenElevRelief, self.chkLoadElevRelief, self.spinOpacityElevRelief),
        ):
            visible = chk.isChecked()
            btn.setVisible(visible)
            sp.setVisible(visible)
            if not visible and self._terrain_cycle_state.get(key, -1) >= 0:
                self._cycle_terrain_layer(key)

    def _cycle_flow_buffer(self):
        """流量レイヤーのバッファ（滲み）表現を off→弱→強→off と循環する。"""
        states = ["off", "weak", "strong"]
        base_name = self._loaded_terrain_basenames.get("flow")
        cur = self._flow_buffer_state_for_base(base_name)
        nxt = states[(states.index(cur) + 1) % len(states)]
        self._preview_debug_log(
            "cycle_flow_buffer",
            base_name=base_name,
            current=cur,
            next_state=nxt,
        )
        self._set_flow_buffer_state_for_base(base_name, nxt)
        self._set_flow_buffer_button_state(nxt)
        self._apply_flow_buffer()

    def _apply_named_export_flow_buffer(self):
        """Named Export内の永続Flow Bufferを直接追加・更新・非表示化する。"""
        group = self._terrain_layer_group
        base_name = self._loaded_terrain_basenames.get("flow")
        if group is None or base_name is None:
            return
        state = self._flow_buffer_state_for_base(base_name)
        target_bases = ["tc"] if base_name == "tc" else ["flow_peak", "flow_mean"]
        project = QgsProject.instance()

        remove_ids = []
        for node in group.findLayers():
            layer = node.layer()
            if layer is None:
                continue
            buffer_base, _old_state, is_buffer = self._named_export_base_name(layer)
            if is_buffer and buffer_base in target_bases:
                remove_ids.append(layer.id())
        if remove_ids:
            project.removeMapLayers(remove_ids)

        self._flow_buffer_layer_ids = []
        created_ids = []
        errors = []
        if state != "off":
            for target_base in target_bases:
                layer_id = self._named_export_layers.get(target_base)
                source_layer = project.mapLayer(layer_id) if layer_id else None
                if source_layer is None or not source_layer.isValid():
                    continue
                source_path = str(source_layer.source() or "").split("|", 1)[0]
                buffer_path = os.path.join(
                    os.path.dirname(source_path),
                    f"{target_base}_buffer_{state}.tif",
                )
                try:
                    ok = self._write_flow_buffer_raster(
                        source_path, buffer_path,
                        self._flow_buffer_sigma(target_base, state))
                except Exception as exc:
                    ok = False
                    errors.append(f"{source_layer.name()}: {exc}")
                if not ok:
                    if not errors or not errors[-1].startswith(source_layer.name()):
                        errors.append(source_layer.name())
                    continue
                buffer_layer = QgsRasterLayer(
                    buffer_path, f"{source_layer.name()} buffer")
                if not buffer_layer.isValid():
                    errors.append(f"{source_layer.name()}: invalid buffer")
                    continue
                self._apply_raster_color(
                    buffer_layer, target_base,
                    self._flow_filter_state(target_base))
                opacity = self._FLOW_BUFFER_OPACITY[state]
                buffer_layer.renderer().setOpacity(opacity)
                buffer_layer.setOpacity(opacity)
                buffer_layer.triggerRepaint()
                project.addMapLayer(buffer_layer, False)
                source_node = group.findLayer(source_layer.id())
                parent = source_node.parent() if source_node is not None else group
                if not isinstance(parent, QgsLayerTreeGroup):
                    parent = group
                buffer_node = parent.addLayer(buffer_layer)
                if buffer_node is not None:
                    buffer_node.setExpanded(False)
                    buffer_node.setItemVisibilityChecked(
                        source_node is not None
                        and self._tree_node_effectively_visible(source_node, group)
                    )
                buffer_layer.saveNamedStyle(
                    os.path.splitext(buffer_path)[0] + ".qml")
                created_ids.append(buffer_layer.id())
                if target_base == base_name:
                    self._flow_buffer_layer_ids.append(buffer_layer.id())

        if base_name == "tc":
            group.setCustomProperty("fop_buffer_tc", state)
        else:
            group.setCustomProperty("fop_buffer_flow", state)
        self._persist_named_export_display_state()
        project.setDirty(True)
        self._refresh_preview_canvas()
        if self.iface is not None:
            self.iface.mapCanvas().refresh()

    def _apply_flow_buffer(self):
        """Gaussian blur した滲みレイヤーを /vsimem/ 経由で追加/削除する。
        ラスターレイヤーは setPaintEffect 非対応のため、scipy でデータを直接ぼかす。"""
        if self._editing_named_export:
            self._apply_named_export_flow_buffer()
            return
        import numpy as np
        from scipy.ndimage import gaussian_filter
        from osgeo import gdal
        from qgis.core import QgsLayerTreeLayer

        proj = QgsProject.instance()
        self._preview_debug_log(
            "apply_flow_buffer.start",
            existing_buffer_layer_ids=list(self._flow_buffer_layer_ids),
            existing_mem_paths=list(self._flow_buffer_mem_paths),
        )

        # 既存バッファレイヤーを削除
        removed_ids = []
        self._begin_terrain_project_update("apply_flow_buffer.remove_old")
        try:
            for lid in self._flow_buffer_layer_ids:
                if proj.mapLayer(lid):
                    proj.removeMapLayer(lid)
                    removed_ids.append(lid)
        finally:
            self._end_terrain_project_update("apply_flow_buffer.remove_old")
        self._flow_buffer_layer_ids = []
        from osgeo import gdal as _gdal
        unlinked_paths = []
        for mp in self._flow_buffer_mem_paths:
            _gdal.Unlink(mp)
            unlinked_paths.append(mp)
        self._flow_buffer_mem_paths = []

        base_name = self._loaded_terrain_basenames.get("flow")
        state = self._flow_buffer_state_for_base(base_name)
        self._preview_debug_log(
            "apply_flow_buffer.after_clear",
            base_name=base_name,
            state=state,
            removed_ids=removed_ids,
            unlinked_paths=unlinked_paths,
        )
        if state == "off":
            self._normalize_terrain_group_order()
            self._refresh_preview_canvas()
            self._preview_debug_log(
                "apply_flow_buffer.finish",
                base_name=base_name,
                state=state,
                reason="off",
                created_layers=[],
            )
            return

        opacity = self._FLOW_BUFFER_OPACITY[state]
        created_layers = []

        for lid in self._loaded_terrain_layers.get("flow", []):
            lyr = proj.mapLayer(lid)
            if lyr is None or lyr.type() != lyr.RasterLayer:
                self._preview_debug_log(
                    "apply_flow_buffer.layer_skip",
                    layer_id=lid,
                    reason="missing_or_not_raster",
                )
                continue
            sigma = self._flow_buffer_sigma(base_name, state)
            src_path = lyr.source()
            ds = gdal.Open(src_path)
            if ds is None:
                self._preview_debug_log(
                    "apply_flow_buffer.layer_skip",
                    layer=self._preview_debug_layer_info(lyr),
                    reason="gdal_open_failed",
                    src_path=src_path,
                    sigma=sigma,
                )
                continue

            data     = ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
            gt       = ds.GetGeoTransform()
            wkt      = ds.GetProjection()
            nodata   = ds.GetRasterBand(1).GetNoDataValue()
            ds = None

            mask = np.isnan(data)
            if nodata is not None:
                mask |= (data == nodata)
            filled  = np.where(mask, 0.0, data)
            blurred = gaussian_filter(filled.astype(np.float64), sigma=sigma).astype(np.float32)
            blurred[mask] = nodata if nodata is not None else np.nan

            mem_path = f"/vsimem/flow_buf_{id(lyr)}_{state}.tif"
            drv = gdal.GetDriverByName("GTiff")
            out = drv.Create(mem_path, data.shape[1], data.shape[0], 1, gdal.GDT_Float32)
            if out is None:
                self._preview_debug_log(
                    "apply_flow_buffer.layer_skip",
                    layer=self._preview_debug_layer_info(lyr),
                    reason="gdal_create_failed",
                    mem_path=mem_path,
                    sigma=sigma,
                    shape=list(data.shape),
                )
                continue
            # Create 成功直後に登録 — 以降の例外でも Unlink が保証される
            self._flow_buffer_mem_paths.append(mem_path)
            out.SetGeoTransform(gt)
            out.SetProjection(wkt)
            band = out.GetRasterBand(1)
            band.WriteArray(blurred)
            if nodata is not None:
                band.SetNoDataValue(nodata)
            band.FlushCache()
            out.FlushCache()
            out = None

            blur_lyr = QgsRasterLayer(mem_path, f"{lyr.name()} blur")
            if not blur_lyr.isValid():
                self._preview_debug_log(
                    "apply_flow_buffer.layer_skip",
                    layer=self._preview_debug_layer_info(lyr),
                    reason="blur_layer_invalid",
                    mem_path=mem_path,
                    sigma=sigma,
                    shape=list(data.shape),
                )
                continue

            if base_name:
                self._apply_raster_color(blur_lyr, base_name,
                                         self._flow_filter_state(base_name))
            blur_lyr.renderer().setOpacity(opacity)
            blur_lyr.setOpacity(opacity)
            self._begin_terrain_project_update("apply_flow_buffer.add_blur")
            try:
                proj.addMapLayer(blur_lyr, False)
            finally:
                self._end_terrain_project_update("apply_flow_buffer.add_blur")

            # flow レイヤーの直下に挿入（1種類ずつのグループがあればその中）
            group = self._terrain_layer_group
            source_node = group.findLayer(lid) if group is not None else None
            holder = source_node.parent() if source_node is not None else None
            if (isinstance(holder, QgsLayerTreeGroup)
                    and holder.customProperty(self._SUBGROUP_PROP) == self._LAYER_HOLDER):
                node = holder.addLayer(blur_lyr)
                if node is not None:
                    node.setExpanded(False)
                    node.setItemVisibilityChecked(True)
            elif group is not None:
                children = group.children()
                pos = 0
                for i, child in enumerate(children):
                    if hasattr(child, 'layerId') and child.layerId() == lid:
                        pos = i + 1  # 元レイヤーの直下
                        break
                group.insertChildNode(pos, QgsLayerTreeLayer(blur_lyr))
                node = group.findLayer(blur_lyr.id())
                if node:
                    node.setExpanded(False)

            self._flow_buffer_layer_ids.append(blur_lyr.id())
            created_layers.append(self._preview_debug_layer_info(blur_lyr))

        self._normalize_terrain_group_order()
        self._refresh_preview_canvas()
        self._preview_debug_log(
            "apply_flow_buffer.finish",
            base_name=base_name,
            state=state,
            created_layers=created_layers,
            canvas=self._preview_debug_canvas_state(),
        )

    # (base_name, label, kind, ext)  ← 解析番号プレフィクスは _toggle_terrain_layer で付加
    _TERRAIN_PATTERNS = {
        "stability": [
            ("stability_fs",  "Slope Stability FS", "raster", ".tif"),
        ],
        "valley": [
            ("valley_zones",  "Valley Terrain", "vector", ".gpkg"),
        ],
        "wetland": [
            ("twi",  "Wetland Terrain", "raster", ".tif"),
        ],
        "flow": [
            ("flow_peak", "Peak load: Qp[m³/s]", "raster", ".tif"),
            ("flow_mean", "Mean load: Qm[m³/s]", "raster", ".tif"),
            ("tc",        "Time load: Tc[h]",    "raster", ".tif"),
        ],
        "integrated": [
            ("integrated_risk_index", "Overall Risk Index", "raster", ".tif"),
            ("integrated_high_risk",  "High Risk Areas",    "vector", ".gpkg"),
        ],
        # 背景地形。解析対象チェックに関わらず _run_terrain_analysis で
        # 常に生成される（Terrain Data タブのチェックはこのボタン自体の
        # 表示/非表示だけを切り替える）。
        "hillshade": [
            ("hillshade", "Hillshade (DTM)", "raster", ".tif"),
        ],
        "elev_relief": [
            ("elev_relief", "Elevation Background", "raster", ".tif"),
        ],
    }

    _BTN_LABELS = {
        "stability": ("Slope Stability",  None),
        "valley":    ("Valley Terrain",   None),
        "wetland":   ("Wetland Terrain",  None),
        "flow":      ("Flow Estimation",  None),
        "integrated":("Overall Risk",     None),
        "hillshade": ("Hillshade (DTM)",   None),
        "elev_relief":("Elevation Background", None),
    }

    # 解析結果グループ内の順序: 値が大きいほど上（描画前面）
    # 下から: elev_relief → hillshade → Slope Stability → Overall Risk
    #        → Valley → Wetland → Flow（最前面）
    # 背景地形（elev_relief/hillshade）は同じグループの中で常に最下位＝背景。
    _KEY_RANK = {
        "elev_relief": -2, "hillshade": -1,
        "stability": 0, "integrated": 1, "valley": 2, "wetland": 3, "flow": 4,
    }

    def _btn(self, key):
        return {
            "stability":  self.chkLoadStability,
            "valley":     self.chkLoadValley,
            "wetland":    self.chkLoadWetland,
            "flow":       self.chkLoadFlow,
            "integrated": self.chkLoadIntegrated,
            "hillshade":  self.chkLoadHillshade,
            "elev_relief":self.chkLoadElevRelief,
        }[key]

    def _opacity_spinbox(self, key):
        return {
            "stability":  self.spinOpacityStability,
            "valley":     self.spinOpacityValley,
            "wetland":    self.spinOpacityWetland,
            "flow":       self.spinOpacityFlow,
            "integrated": self.spinOpacityIntegrated,
            "hillshade":  self.spinOpacityHillshade,
            "elev_relief":self.spinOpacityElevRelief,
        }[key]

    def _flash_widget(self, w):
        """入力欄の背景を短く点滅させて「制約で丸められた」ことを知らせる。"""
        from qgis.PyQt.QtCore import QTimer
        base = getattr(w, "_flash_base_ss", None)
        if base is None:
            base = w.styleSheet()
            w._flash_base_ss = base
        seq = ["background:#ffcf5c;", "background:#fff0c4;",
               "background:#ffcf5c;", base]
        for i, ss in enumerate(seq):
            QTimer.singleShot(i * 190, lambda s=ss: w.setStyleSheet(s))

    def _sync_rain_bounds(self, which):
        """i_peak / total / duration の受付範囲を相互整合で動的更新する（モデル II）。

        物理制約: i_peak >= total / duration。これを 3 欄それぞれの min/max
        （他2値から算出）に落とし込む。範囲外の入力は Qt 側で最も近い有効値へ
        丸められる。編集した欄が制約由来の限界に張り付いたら背景を点滅させ、
        各欄下の注記に現在の有効範囲をライブ表示する。他の2欄は動かさない。
        """
        if getattr(self, "_rain_bounds_busy", False):
            return
        self._rain_bounds_busy = True
        try:
            IP, TOT, DUR = (1.0, 500.0), (1.0, 2000.0), (0.5, 72.0)
            ip = self.spinRainfall.value()
            tot = self.spinTotalRainfall.value()
            dur = self.spinDuration.value()

            specs = [
                (self.spinRainfall, "peak", IP,
                 min(max(IP[0], tot / max(dur, DUR[0])), IP[1]), IP[1],
                 ">= total/duration", "mm/h"),
                (self.spinTotalRainfall, "total", TOT,
                 TOT[0], max(min(TOT[1], ip * max(dur, DUR[0])), TOT[0]),
                 "<= i_peak x duration", "mm"),
                (self.spinDuration, "duration", DUR,
                 min(max(DUR[0], tot / max(ip, IP[0])), DUR[1]), DUR[1],
                 ">= total/i_peak", "h"),
            ]
            for sb, key, hard, lo, hi, rule, unit in specs:
                with QSignalBlocker(sb):
                    sb.setRange(lo, hi)
                hl = self._rain_hint.get(sb)
                if hl is not None:
                    hl.setText(
                        '<span style="color:#888;">{}</span>&nbsp;&nbsp;'
                        '<span style="color:#d9822b;">{:g}-{:g} {}</span>'.format(
                            rule, sb.minimum(), sb.maximum(), unit))
                if key == which and not getattr(self, "_initializing", False):
                    v = sb.value()
                    at_dyn_min = (sb.minimum() > hard[0] + 1e-9
                                  and abs(v - sb.minimum()) < 1e-6)
                    at_dyn_max = (sb.maximum() < hard[1] - 1e-9
                                  and abs(v - sb.maximum()) < 1e-6)
                    if at_dyn_min or at_dyn_max:
                        self._flash_widget(sb)
        finally:
            self._rain_bounds_busy = False

    def _normalize_terrain_group_order(self):
        """ログ用に順序差分を確認する。

        QGIS 4/Windows では layer tree node の clone/remove/insert が
        QgsProject 側の layer id を stale 化することがあるため、ここでは
        破壊的な並べ替えをしない。プレビュー順は _refresh_preview_canvas()
        の layer_stack で確定し、メイン側は追加時の挿入位置で整える。
        """
        group = self._terrain_layer_group
        if group is None:
            self._preview_debug_log(
                "normalize_terrain_group_order.skip",
                reason="no_group",
            )
            return
        try:
            group.name()  # 削除済みなら RuntimeError
        except RuntimeError:
            self._preview_debug_log(
                "normalize_terrain_group_order.skip",
                reason="deleted_group",
            )
            return
        proj = QgsProject.instance()
        desired_ids = []
        for _k in sorted(self._loaded_terrain_layers,
                         key=lambda x: self._KEY_RANK.get(x, 0), reverse=True):
            for _lid in self._loaded_terrain_layers.get(_k, []):
                if proj.mapLayer(_lid) is not None:
                    desired_ids.append(_lid)
            if _k == "flow":
                for _lid in self._flow_buffer_layer_ids:
                    if proj.mapLayer(_lid) is not None:
                        desired_ids.append(_lid)
        if not desired_ids:
            self._preview_debug_log(
                "normalize_terrain_group_order.skip",
                reason="no_desired_ids",
            )
            return
        current = [n.layerId() for n in group.findLayers()]
        if current == desired_ids:
            self._preview_debug_log(
                "normalize_terrain_group_order.skip",
                reason="already_ordered",
                current=current,
                desired_ids=desired_ids,
            )
            return
        self._preview_debug_log(
            "normalize_terrain_group_order.skip",
            reason="skip_node_reorder_qgis4_windows",
            current=current,
            desired_ids=desired_ids,
            canvas=self._preview_debug_canvas_state(),
        )
        return

    def _insert_terrain_layer_ordered(self, key, lyr):
        """_KEY_RANK に従いグループ内の正しい位置にレイヤを挿入する。
        ランクが高いキー（上位）が既にあればその下、なければ先頭に挿入する。

        hillshade/elev_relief も解析データなので他のキーと同様に解析結果
        グループの中に入れる（root直下には出さない）。これにより解析の
        切り替え・プラグイン終了時のグループ削除（_unload_terrain_group 等の
        findLayers() によるクリア）に他のレイヤーと同じく含まれる。
        """
        from qgis.core import QgsLayerTreeLayer
        rank = self._KEY_RANK.get(key, 0)
        group = self._terrain_layer_group
        children = group.children()

        # ランク > rank の既存レイヤ数 = そのぶん下に挿入位置をずらす
        insert_pos = 0
        for child in children:
            if isinstance(child, QgsLayerTreeGroup):
                sub_key = child.customProperty(self._SUBGROUP_PROP)
                sub_rank = self._KEY_RANK.get(sub_key, -3)  # CS は一番下
                if sub_key == key:
                    break
                if sub_rank > rank:
                    insert_pos += 1
                continue
            if not hasattr(child, 'layerId'):
                continue
            child_lid = child.layerId()
            if child_lid in self._flow_buffer_layer_ids:
                if self._KEY_RANK.get("flow", 0) > rank:
                    insert_pos += 1
                continue
            child_key = next((k for lid, k in getattr(self, "_run_layers", {}).values()
                              if lid == child_lid), None)
            if child_key is None:
                child_key = next((k for k, lids in self._loaded_terrain_layers.items()
                                  if child_lid in lids), None)
            if child_key is not None and self._KEY_RANK.get(child_key, 0) > rank:
                insert_pos += 1
        if key in ("flow", "integrated"):
            self._add_result_layer(group, key, lyr, insert_pos)
            return
        group.insertChildNode(insert_pos, QgsLayerTreeLayer(lyr))
        node = group.findLayer(lyr.id())
        if node:
            node.setExpanded(False)

    # 表示ボタンの通常スタイル（青ON）
    _BTN_STYLE_NORMAL = (
        "QPushButton{padding:2px 10px;}"
        "QPushButton:checked{background:#3a7fd5;color:white;"
        "border:1px solid #2563b0;border-radius:3px;}"
        "QPushButton:disabled{color:#aaa;background:#f2f2f2;"
        "border:1px solid #ddd;border-radius:3px;}"
    )
    # レイヤー表示ボタン（緑ON）— padding・border-radius は NORMAL と共通
    _BTN_STYLE_LAYER = (
        "QPushButton{padding:2px 10px;}"
        "QPushButton:checked{background:#27ae60;color:white;"
        "border:1px solid #1e8449;border-radius:3px;}"
    )

    def _hide_key(self, key):
        """キーのレイヤをプロジェクトから削除し、ボタンをOFF状態にする。
        cycle state は -1 にリセットする（状態保存は呼び出し側が行う）。"""
        proj = QgsProject.instance()
        if key == "flow":
            for lid in self._flow_buffer_layer_ids:
                if proj.mapLayer(lid):
                    proj.removeMapLayer(lid)
            self._flow_buffer_layer_ids = []
            from osgeo import gdal as _gdal
            for mp in self._flow_buffer_mem_paths:
                _gdal.Unlink(mp)
            self._flow_buffer_mem_paths = []
        for lid in self._loaded_terrain_layers.pop(key, []):
            if proj.mapLayer(lid):
                proj.removeMapLayer(lid)
        self._terrain_cycle_state[key] = -1
        btn = self._btn(key)
        with QSignalBlocker(btn):
            btn.setChecked(False)
            btn.setText(self._terrain_button_label(key))
            btn.setStyleSheet(self._BTN_STYLE_NORMAL)

    def _reset_load_buttons(self):
        """すべての読込ボタンを非表示状態にリセットする。"""
        self._terrain_cycle_state.clear()
        for key in self._BTN_LABELS:
            btn = self._btn(key)
            with QSignalBlocker(btn):
                btn.setChecked(False)
                btn.setText(self._terrain_button_label(key))

    def _terrain_button_label(self, key):
        if key == "integrated":
            st = self._terrain_cycle_state.get("integrated", -1)
            return ("Overall Risk" if st == 0
                    else "High Risk" if st == 1 else "Risk Off")
        return self._BTN_LABELS[key][0]

    def _terrain_display_patterns(self, key, out_dir, analysis_number,
                                  integrated_state=None):
        """表示用の出力候補を返す。

        integrated の2段目は軽量なラスタマスクを優先し、未生成の既存解析では
        dissolved GPKG へフォールバックする。
        """
        if key != "integrated":
            return self._TERRAIN_PATTERNS[key]

        if integrated_state is None:
            return self._TERRAIN_PATTERNS[key]

        if integrated_state == 0:
            return [
                ("integrated_risk_index", "Overall Risk Index", "raster", ".tif"),
            ]

        high_mask_path = os.path.join(
            out_dir, analysis_number, "integrated_high_risk_mask.tif")
        if os.path.exists(high_mask_path):
            high_risk_pattern = (
                "integrated_high_risk_mask", "High Risk Areas", "raster", ".tif")
        else:
            high_risk_base = self._ensure_dissolved_high_risk(out_dir, analysis_number)
            high_risk_pattern = (
                "integrated_high_risk", "High Risk Areas", "vector", ".gpkg",
                high_risk_base)
        return [high_risk_pattern]

    def _confirm_high_risk_dissolve(self, run_key):
        """既存 High Risk Areas の表示軽量化変換を実行するか確認する。"""
        dialog = use_plugin_font(QtWidgets.QDialog(self))
        dialog.setWindowTitle("High Risk Areas")
        dialog.setModal(True)

        layout = QtWidgets.QVBoxLayout(dialog)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        title = QtWidgets.QLabel("Convert for faster display")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)

        message = QtWidgets.QLabel(
            "Existing High Risk Areas will be converted to a dissolved GPKG "
            "before display."
        )
        message.setWordWrap(True)
        layout.addWidget(message)

        action = {"convert": False, "skip": False}
        yes_btn = QtWidgets.QPushButton("Convert and Show")
        no_btn = QtWidgets.QPushButton("Skip This Time")
        remember_chk = QtWidgets.QCheckBox("Do not ask again this session")

        def accept_convert():
            action["convert"] = True
            dialog.accept()

        def reject_skip():
            action["skip"] = True
            dialog.reject()

        yes_btn.clicked.connect(accept_convert)
        no_btn.clicked.connect(reject_skip)

        buttons = QtWidgets.QHBoxLayout()
        buttons.addWidget(yes_btn)
        buttons.addWidget(no_btn)
        buttons.addStretch(1)
        buttons.addWidget(remember_chk)
        layout.addLayout(buttons)

        yes_btn.setDefault(True)
        dialog.exec()

        if action["convert"]:
            return True
        if action["skip"] and remember_chk.isChecked():
            self._skip_dissolve_high_risk_runs.add(run_key)
        return False

    def _ensure_dissolved_high_risk(self, out_dir, analysis_number):
        """既存 High Risk Areas の表示用 dissolved GPKG 名を返す。"""
        run_dir = os.path.join(out_dir, analysis_number)
        run_key = os.path.normcase(os.path.abspath(run_dir))
        src = os.path.join(run_dir, "integrated_high_risk.gpkg")
        dst = os.path.join(run_dir, "integrated_high_risk_dissolved.gpkg")
        if not os.path.exists(src):
            return "integrated_high_risk"
        try:
            if (os.path.exists(dst) and
                    os.path.getmtime(dst) >= os.path.getmtime(src)):
                return "integrated_high_risk_dissolved"
            if run_key in self._skip_dissolve_high_risk_runs:
                return "integrated_high_risk"
            self._zoom_preview_to_analysis_extent_if_available()
            QtWidgets.QApplication.processEvents()
            if not self._confirm_high_risk_dissolve(run_key):
                return "integrated_high_risk"
            self._set_load_status("Preparing High Risk Areas...")
            QtWidgets.QApplication.processEvents()
            from .terrain import result_writer as rw
            dissolved = rw.dissolve_gpkg(
                src, run_dir, "integrated_high_risk_dissolved", overwrite=True)
            if dissolved and os.path.exists(dissolved):
                return "integrated_high_risk_dissolved"
        except Exception as exc:
            self._set_load_status(
                f"High Risk dissolve failed; showing original: {exc}")
        return "integrated_high_risk"

    def _named_export_candidates(self, key):
        """編集中Named Exportにあるkeyのベースレイヤーをパターン順で返す。"""
        group = self._terrain_layer_group
        if not self._editing_named_export or group is None:
            return []
        by_base = {}
        for node in group.findLayers():
            layer = node.layer()
            if layer is None:
                continue
            base_name, _state, is_buffer = self._named_export_base_name(layer)
            if not is_buffer:
                by_base[base_name] = (node, layer)
        result = []
        for state_index, pattern in enumerate(self._TERRAIN_PATTERNS[key]):
            base_name = pattern[0]
            if base_name in by_base:
                node, layer = by_base[base_name]
                result.append((state_index, base_name, node, layer))
        return result

    def _set_named_export_node_visible(self, node, visible):
        """Named Exportのレイヤーを出す・消す（親の小グループも合わせる）。

        前の版で書き出した、Buffer のある流量だけを小グループに入れた形にも使える。
        """
        group = self._terrain_layer_group
        parent = node.parent()
        if (isinstance(parent, QgsLayerTreeGroup) and parent is not group
                and parent.customProperty(self._SUBGROUP_PROP) is None):
            # 前の版の形: レイヤーと、その直近のグループを同じにする
            node.setItemVisibilityChecked(bool(visible))
            parent.setItemVisibilityChecked(bool(visible))
            if visible and group is not None:
                group.setItemVisibilityChecked(True)
            return
        self._set_tree_layer_visible(node, visible, group)

    def _set_named_export_base_visible(self, base_name, node, visible):
        """ベースレイヤーと対応する永続バッファを同じ表示状態にする。"""
        self._set_named_export_node_visible(node, visible)
        group = self._terrain_layer_group
        if group is None:
            return
        for candidate in group.findLayers():
            layer = candidate.layer()
            if layer is None:
                continue
            buffer_base, _buffer_state, is_buffer = \
                self._named_export_base_name(layer)
            if is_buffer and buffer_base == base_name:
                self._set_named_export_node_visible(candidate, visible)

    def _cycle_named_export_layer(self, key, desired_state=None):
        """実レイヤーを削除せず、Named Export内の表示対象だけを切り替える。"""
        candidates = self._named_export_candidates(key)
        button = self._btn(key)
        if not candidates:
            self._set_load_status("No file")
            with QSignalBlocker(button):
                button.setChecked(False)
            return False

        states = [item[0] for item in candidates]
        current = self._terrain_cycle_state.get(key, -1)
        if desired_state is not None:
            next_state = desired_state if desired_state in states else -1
        elif current not in states:
            next_state = states[0]
        else:
            position = states.index(current) + 1
            next_state = states[position] if position < len(states) else -1

        for _state, base_name, node, _layer in candidates:
            self._set_named_export_base_visible(base_name, node, False)

        self._loaded_terrain_layers.pop(key, None)
        self._loaded_terrain_basenames.pop(key, None)
        self._terrain_cycle_state[key] = next_state
        selected = next((item for item in candidates if item[0] == next_state), None)
        if selected is not None:
            _state, base_name, node, layer = selected
            self._set_named_export_base_visible(base_name, node, True)
            self._loaded_terrain_layers[key] = [layer.id()]
            self._loaded_terrain_basenames[key] = base_name
            with QSignalBlocker(self._opacity_spinbox(key)):
                self._opacity_spinbox(key).setValue(round(layer.opacity() * 100))

        if key == "flow":
            self._flow_buffer_layer_ids = []
            if selected is not None:
                base_name = selected[1]
                for node in self._terrain_layer_group.findLayers():
                    layer = node.layer()
                    if layer is None:
                        continue
                    buffer_base, _buffer_state, is_buffer = \
                        self._named_export_base_name(layer)
                    if (is_buffer and buffer_base == base_name
                            and self._tree_node_effectively_visible(
                                node, self._terrain_layer_group)):
                        self._flow_buffer_layer_ids.append(layer.id())
            self._sync_flow_aux_controls()

        with QSignalBlocker(button):
            button.setChecked(next_state >= 0)
            button.setText(self._terrain_button_label(key))
            button.setStyleSheet(self._BTN_STYLE_NORMAL)
        QgsProject.instance().setDirty(True)
        self._persist_named_export_display_state()
        self._refresh_preview_canvas()
        if self.iface is not None:
            self.iface.mapCanvas().refresh()
        if selected is None:
            self._set_load_status("")
        else:
            label = selected[3].name()
            count = len(candidates)
            position = states.index(next_state) + 1
            status = (f"Showing {label} ({position}/{count})."
                      if count > 1 else f"Showing {label}.")
            self._set_load_status(status)
        return True

    def _cycle_terrain_layer(self, key, desired_state=None):
        """クリック毎に 非表示→ファイル1→ファイル2→...→非表示 と循環する。"""
        if self._editing_named_export:
            return self._cycle_named_export_layer(key, desired_state)
        analysis_number = self.cmbAnalysisNumber.currentData()
        btn = self._btn(key)
        base_label = self._terrain_button_label(key)
        current = self._terrain_cycle_state.get(key, -1)
        self._preview_debug_log(
            "cycle_terrain_layer.start",
            key=key,
            desired_state=desired_state,
            analysis_number=analysis_number,
            current=current,
        )

        if not analysis_number:
            self._set_load_status("Select an analysis run")
            with QSignalBlocker(btn):
                btn.setChecked(False)
            self._preview_debug_log(
                "cycle_terrain_layer.skip",
                key=key,
                reason="no_analysis_number",
            )
            return False

        out_dir = self._terrain_output_dir()
        if key == "integrated":
            # 3状態サイクル: -1(Risk Off) → 0(Overall Risk) → 1(High Risk) → -1
            n = len(self._TERRAIN_PATTERNS[key])
            next_state = (
                desired_state if desired_state is not None
                else current + 1 if current + 1 < n else -1
            )
            patterns = (
                [] if next_state == -1 else
                self._terrain_display_patterns(
                    key, out_dir, analysis_number, next_state)
            )
        else:
            if key in self._BACKGROUND_BASES:
                def resume(_key=key, _state=desired_state, _run=analysis_number):
                    if (not self._editing_named_export
                            and self.cmbAnalysisNumber.currentData() == _run):
                        self._cycle_terrain_layer(_key, _state)

                if not self._ensure_background_terrain(
                        os.path.join(out_dir, analysis_number), resume):
                    with QSignalBlocker(btn):
                        btn.setChecked(False)
                    return False
            patterns = self._terrain_display_patterns(key, out_dir, analysis_number)
            next_state = None

        available = []
        for pat in patterns:
            color_name, label, kind, ext = pat[0], pat[1], pat[2], pat[3]
            file_base = pat[4] if len(pat) > 4 else color_name
            path = os.path.join(out_dir, analysis_number, f"{file_base}{ext}")
            if os.path.exists(path):
                available.append((color_name, label, kind, path))

        if key == "integrated":
            # High Risk 側のファイルが無い解析では state 1 を飛ばして OFF へ
            if next_state != -1 and not available:
                next_state = -1
        else:
            if not available:
                self._set_load_status("No file")
                with QSignalBlocker(btn):
                    btn.setChecked(False)
                self._preview_debug_log(
                    "cycle_terrain_layer.skip",
                    key=key,
                    reason="no_file",
                    patterns=patterns,
                    out_dir=out_dir,
                    analysis_number=analysis_number,
                )
                return False
            # 次の状態へ (-1=非表示, 0..N-1=ファイルインデックス)
            n = len(available)
            next_state = (
                desired_state if desired_state is not None
                else current + 1 if current + 1 < n else -1
            )

        self._preview_debug_log(
            "cycle_terrain_layer.available",
            key=key,
            current=current,
            next_state=next_state,
            available=available,
        )
        if next_state >= n or (next_state != -1 and not available):
            self._set_load_status("No file")
            with QSignalBlocker(btn):
                btn.setChecked(current != -1)
            self._preview_debug_log(
                "cycle_terrain_layer.skip",
                key=key,
                reason="next_state_out_of_range",
                current=current,
                next_state=next_state,
                available=available,
            )
            return False
        self._terrain_cycle_state[key] = next_state
        base_label = self._terrain_button_label(key)   # 状態更新後のラベル

        # 現在表示中のレイヤを削除
        proj = QgsProject.instance()
        old_ids = list(self._loaded_terrain_layers.get(key, []))
        removed_ids = []
        self._begin_terrain_project_update(f"cycle_terrain_layer.remove_old.{key}")
        try:
            for lid in self._loaded_terrain_layers.pop(key, []):
                if self._hide_run_layer(lid):
                    continue  # グループに残してチェックを外すだけ
                if proj.mapLayer(lid):
                    proj.removeMapLayer(lid)
                    removed_ids.append(lid)
        finally:
            self._end_terrain_project_update(f"cycle_terrain_layer.remove_old.{key}")
        self._preview_debug_log(
            "cycle_terrain_layer.after_remove_old",
            key=key,
            old_ids=old_ids,
            removed_ids=removed_ids,
        )

        if next_state == -1:
            # 非表示状態に戻る
            with QSignalBlocker(btn):
                btn.setChecked(False)
                btn.setText(base_label)
                btn.setStyleSheet(self._BTN_STYLE_NORMAL)
            self._set_load_status("")
            # 流量 OFF 時はバッファ層も非表示（state は保持）
            if key == "flow":
                removed_buffer_ids = []
                self._begin_terrain_project_update("cycle_terrain_layer.flow_off_remove_buffer")
                try:
                    for lid in self._flow_buffer_layer_ids:
                        if proj.mapLayer(lid):
                            proj.removeMapLayer(lid)
                            removed_buffer_ids.append(lid)
                finally:
                    self._end_terrain_project_update("cycle_terrain_layer.flow_off_remove_buffer")
                self._flow_buffer_layer_ids = []
                from osgeo import gdal as _gdal
                unlinked_paths = []
                for mp in self._flow_buffer_mem_paths:
                    _gdal.Unlink(mp)
                    unlinked_paths.append(mp)
                self._flow_buffer_mem_paths = []
                self._preview_debug_log(
                    "cycle_terrain_layer.flow_off_clear_buffer",
                    removed_buffer_ids=removed_buffer_ids,
                    unlinked_paths=unlinked_paths,
                )
            self._refresh_preview_canvas()
            # レイヤ削除後にメインキャンバスを明示的にリフレッシュ
            if self.iface is not None:
                self.iface.mapCanvas().refresh()
            self._preview_debug_log(
                "cycle_terrain_layer.finish",
                key=key,
                next_state=next_state,
                reason="off",
                canvas=self._preview_debug_canvas_state(),
            )
            return True

        # ファイルを読み込んで表示
        self._ensure_terrain_group(analysis_number)

        load_index = 0 if key == "integrated" else next_state
        base_name, label, kind, path = available[load_index]
        lyr = self._run_layer(path)  # グループに入れてあるもの
        reused = lyr is not None
        if not reused:
            lyr = (QgsRasterLayer(path, label) if kind == "raster"
                   else QgsVectorLayer(path, label, "ogr"))
        if lyr.isValid():
            self._style_terrain_layer(key, base_name, kind, lyr)
            if kind == "raster":
                self._loaded_terrain_basenames[key] = base_name
            if reused:
                self._set_run_layer_checked(lyr.id(), True)
            else:
                self._begin_terrain_project_update(f"cycle_terrain_layer.add.{key}")
                try:
                    proj.addMapLayer(lyr, False)
                finally:
                    self._end_terrain_project_update(f"cycle_terrain_layer.add.{key}")
                self._insert_terrain_layer_ordered(key, lyr)
                self._run_layers[path] = (lyr.id(), key)
                self._set_run_layer_checked(lyr.id(), True)
            self._loaded_terrain_layers[key] = [lyr.id()]
            self._preview_debug_log(
                "cycle_terrain_layer.after_add_layer",
                key=key,
                next_state=next_state,
                layer=self._preview_debug_layer_info(lyr),
                loaded_ids=list(self._loaded_terrain_layers.get(key, [])),
            )
            self._refresh_preview_canvas()
            # プレビュー表示域にレイヤが含まれない場合はレイヤ範囲へズーム（CRS変換あり）
            if self.preview_canvas is not None:
                self._zoom_preview_to_layer_if_needed(lyr)
            self._zoom_preview_to_analysis_extent_if_available()
            status = f"Showing {label} ({next_state + 1}/{n})." if n > 1 else f"Showing {label}."
            self._set_load_status(status)
            # 流量レイヤー切替後にバッファ状態を引き継ぐ
            if key == "flow":
                self._sync_flow_aux_controls()
                self._apply_flow_buffer()
        else:
            self._set_load_status(f"Load error: {label}")
            self._terrain_cycle_state[key] = current  # 状態を戻す
            self._preview_debug_log(
                "cycle_terrain_layer.error",
                key=key,
                reason="layer_invalid",
                label=label,
                kind=kind,
                path=path,
            )
            return False

        with QSignalBlocker(btn):
            btn.setChecked(True)
            btn.setText(base_label)
            btn.setStyleSheet(self._BTN_STYLE_NORMAL)

        # flow 経路は _apply_flow_buffer() 内で正規化済みなので二重に呼ばない。
        # 背景地形（hillshade/elev_relief）は _insert_terrain_layer_ordered が
        # 常に最下位へ正しく挿入するため正規化不要。
        if key not in ("flow", "hillshade", "elev_relief"):
            self._normalize_terrain_group_order()
        self._preview_debug_log(
            "cycle_terrain_layer.finish",
            key=key,
            next_state=next_state,
            layer_id=lyr.id(),
            canvas=self._preview_debug_canvas_state(),
        )
        return True

    def _toggle_terrain_layer(self, key, checked):
        """チェックON→選択解析番号のファイルを読込、OFF→該当レイヤを削除"""
        if checked:
            analysis_number = self.cmbAnalysisNumber.currentData()
            if not analysis_number:
                self._set_load_status("Select an analysis run")
                btn_map = {
                    "stability":  self.chkLoadStability,
                    "valley":     self.chkLoadValley,
                    "wetland":    self.chkLoadWetland,
                    "flow":       self.chkLoadFlow,
                    "integrated": self.chkLoadIntegrated,
                }
                btn = btn_map.get(key)
                if btn:
                    with QSignalBlocker(btn):
                        btn.setChecked(False)
                return
            out_dir = self._terrain_output_dir()
            # グループがなければ作成
            self._ensure_terrain_group(analysis_number)
            added = []
            ids = []
            for pat in self._terrain_display_patterns(key, out_dir, analysis_number):
                color_name, label, kind, ext = pat[0], pat[1], pat[2], pat[3]
                file_base = pat[4] if len(pat) > 4 else color_name
                path = os.path.join(out_dir, analysis_number, f"{file_base}{ext}")
                if not os.path.exists(path):
                    continue
                lyr = (QgsRasterLayer(path, label) if kind == "raster"
                       else QgsVectorLayer(path, label, "ogr"))
                if lyr.isValid():
                    opacity = self._opacity_spinbox(key).value() / 100.0
                    if kind == "raster":
                        try:
                            if color_name == "hillshade":
                                self._apply_hillshade_style(lyr)
                            else:
                                filter_mode = (
                                    self._flow_filter_state(color_name)
                                    if key == "flow" else self._filter_state.get(key, "off")
                                )
                                self._apply_raster_color(lyr, color_name, filter_mode)
                        except Exception:  # nosec B110
                            pass
                        lyr.renderer().setOpacity(opacity)
                        lyr.setOpacity(opacity)
                    else:
                        try:
                            self._apply_vector_style(lyr, color_name)
                        except Exception:  # nosec B110
                            pass
                        lyr.setOpacity(opacity)
                    ids.append(lyr.id())
                    QgsProject.instance().addMapLayer(lyr, False)
                    self._insert_terrain_layer_ordered(key, lyr)
                    added.append(label)
            self._loaded_terrain_layers[key] = ids
            self._refresh_preview_canvas()
            self._zoom_preview_to_analysis_extent_if_available()
            if added:
                names = ", ".join(added)
                n_added = len(added)
                n_total = len(self._TERRAIN_PATTERNS[key])
                if n_added > 1 or n_total > 1:
                    status = f"Showing {names} ({n_added}/{n_total})."
                else:
                    status = f"Showing {names}."
                self._set_load_status(status)
            else:
                self._set_load_status("No file")
        else:
            ids = self._loaded_terrain_layers.pop(key, [])
            proj = QgsProject.instance()
            for lid in ids:
                if proj.mapLayer(lid):
                    proj.removeMapLayer(lid)
            self._refresh_preview_canvas()
            self._set_load_status("")
            self._zoom_preview_to_analysis_extent_if_available()

    def _clear_dem_selection(self, clear_dsm=False, dem_info="Not set"):
        self._dem_path = ""
        self._dem_actual_path = ""
        self._cs_map_dem_path = ""
        self._terrain_loader = None
        self._vs_dem_codes = []
        self._vs_fetch_bbox = None
        self._partial_outside_warned = False
        self.txtDemPath.clear()
        self.txtDemPath.setToolTip("")
        self.lblDemInfo.setText(dem_info)
        self.lblDemInfo.setToolTip("")
        self.btnBrowseDem.setText("Browse")
        self._update_resample_indicator()
        if clear_dsm:
            self._dsm_path = ""
            self._dsm_loader = None
            self._vs_dsm_codes = []
            self._vs_las_paths = []
            self._vs_las_urls = {}
            self.txtDsmPath.clear()
            self.txtDsmPath.setToolTip("")
            self.lblDsmInfo.setText("Not set")
            self.lblDsmInfo.setToolTip("")
            self._update_flow_coef_state()
        self.btnBrowseDsm.setEnabled(True)
        self.btnBrowseDsm.setText("Browse" if not self._dsm_path else "Clear")
        self._reset_vs_export_state()
        self._update_vs_export_buttons()
        self._update_cs_products_state()

    def _on_browse_dem(self):
        if self._dem_loading:
            # 取得中は Cancel ボタン: ワーカーを止める
            self._cancel_dem_job()
            return
        if self._dem_path:
            # クリア
            _clear_dsm = self._dem_path in (
                DemBrowserDialog.VS_LP_GRID_SENTINEL,
                DemBrowserDialog.NAGANO_SABO_DEM_SENTINEL,
                DemBrowserDialog.NAGANO_RINMU_DEM_SENTINEL,
            ) or (self._dsm_path
                  and self._dsm_path == DemBrowserDialog.REMOTE_DSM_PAIR.get(self._dem_path))
            # VS LP/Grid・長野砂防DEMはDEM取得に紐づくDSMを連動クリアする。
            # 長野林務部DEMはDSMなしでDSM Browseを無効化しているため状態を戻す。
            self._clear_dem_selection(clear_dsm=_clear_dsm)
            # DEM 未設定では範囲も隠し、Data Area での再表示も無効にする。
            self._set_coverage_suppressed(True)
            return
        initial_dir = ""
        dlg = DemBrowserDialog(self.preview_canvas, initial_dir=initial_dir, parent=self)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            path = dlg.selected_path()
            if not path:
                return
            self._reset_vs_export_state()
            _tile_labels = {
                DemBrowserDialog.GSI_DEM1A_SENTINEL:       ("GSI DEM1A (1m)",      "Fetch DEM1A 1m tiles for canvas extent"),
                DemBrowserDialog.GSI_DEM5A_SENTINEL:       ("GSI DEM5A (5m)",      "Fetch DEM5A 5m tiles for canvas extent"),
                DemBrowserDialog.GSI_DEM10B_SENTINEL:      ("GSI DEM10B (10m)",    "Fetch DEM10B 10m tiles for canvas extent"),
                DemBrowserDialog.TERRARIUM_FINE_SENTINEL:     ("Terrarium (~2m)",   "Fetch Terrarium ~2m tiles for canvas extent"),
                DemBrowserDialog.TERRARIUM_STANDARD_SENTINEL: ("Terrarium (~5m)",   "Fetch Terrarium ~5m tiles for canvas extent"),
                DemBrowserDialog.TERRARIUM_WIDE_SENTINEL:     ("Terrarium (~10m)",  "Fetch Terrarium ~10m tiles for canvas extent"),
            }
            if path == DemBrowserDialog.VS_LP_GRID_SENTINEL:
                # VS LP/Grid: DSM は自動設定 → btnBrowseDsm を無効化
                self._dem_path = path
                self.txtDemPath.setText("VS LP/Grid (0.5m)")
                self.txtDemPath.setToolTip("Virtual Shizuoka LP/Grid — auto-fetch from S3 for canvas extent")
                self.btnBrowseDem.setText("Clear")
                self.btnBrowseDsm.setEnabled(False)
                self.lblDsmInfo.setText("Auto: VS LP → DSM (fetching after DEM…)")
                # ワーカーで取得（auto_dsm=True: DEM の後に DSM も）。すぐ戻る。
                self._load_vs_lp_grid(on_done=self._on_browse_dem_fetch_done)
            elif path == DemBrowserDialog.NAGANO_SABO_DEM_SENTINEL:
                # 長野県 砂防課 R3-4 DEM: 部分取得(HTTP Range)でタイルを取得する（nagano_sabo.py参照）。
                # DSMはDCHM（樹冠高）をDEMに加算して自動生成する（nagano_dchm.py参照）ため
                # btnBrowseDsmは無効化（VS LP/Gridと同様、手動ブラウズの対象ではない）。
                self._dem_path = path
                self.txtDemPath.setText("Nagano Sabo R3-4 (0.5m)")
                self.txtDemPath.setToolTip("Nagano DEM (Sabo Division) — auto-fetch via HTTP Range")
                self.btnBrowseDem.setText("Clear")
                self.btnBrowseDsm.setEnabled(False)
                self.lblDsmInfo.setText("Auto: DEM+DCHM → DSM (fetching after DEM…)")
                # ワーカーで取得（auto_dsm=True: DEM の後に DCHM → DSM も）。すぐ戻る。
                self._load_nagano_sabo_dem(on_done=self._on_browse_dem_fetch_done)
            elif path == DemBrowserDialog.NAGANO_RINMU_DEM_SENTINEL:
                # 長野県 林務部 DEM: DSM/DCHM相当のデータが無いため btnBrowseDsm を無効化。
                # 部分取得(HTTP Range)で実際にタイルを取得する（nagano_rinmu.py参照）。
                self._dem_path = path
                self.txtDemPath.setText("Nagano Forestry Dept (0.5m)")
                self.txtDemPath.setToolTip("Nagano DEM (Forestry Dept) — auto-fetch via HTTP Range")
                self.btnBrowseDem.setText("Clear")
                self.btnBrowseDsm.setEnabled(False)
                self.lblDsmInfo.setText("Not available (Nagano DEM has no DSM)")
                # ワーカーで取得。すぐ戻る。
                self._load_nagano_rinmu_dem(on_done=self._on_browse_dem_fetch_done)
            elif path in DemBrowserDialog.REMOTE_DEM_SENTINELS:
                # 海外の公開 DEM（キャンバス範囲でワーカー取得）。DSM は別に選べるので、
                # 取れなかったときも DSM の選択は消さない。
                self._dem_path = path
                self.txtDemPath.setText(DemBrowserDialog.REMOTE_SHORT_NAMES[path])
                self.txtDemPath.setToolTip("Auto-fetch for the current canvas extent")
                self.btnBrowseDem.setText("Clear")
                self.btnBrowseDsm.setEnabled(True)

                _pair_dsm = DemBrowserDialog.REMOTE_DSM_PAIR.get(path)

                def _after_remote_dsm(_ok):
                    self._update_vs_export_buttons()
                    self._update_cs_products_state()

                def _after_remote_dem(ok):
                    if not ok:
                        self._clear_dem_selection(clear_dsm=False, dem_info=self.lblDemInfo.text())
                    elif _pair_dsm:
                        # 同じ測量の DSM を DEM の範囲で続けて取る（VS と同じ流れ）。
                        # DSM の欄は使えるままなので、中止・Clear・取り直しは DSM だけでできる。
                        self._dsm_path = _pair_dsm
                        self.txtDsmPath.setText(DemBrowserDialog.REMOTE_SHORT_NAMES[_pair_dsm])
                        self.txtDsmPath.setToolTip("Auto-fetch within the DEM extent")
                        self.btnBrowseDsm.setText("Clear")
                        self._load_remote_raster(_pair_dsm, target="dsm", on_done=_after_remote_dsm)
                        return
                    self._update_vs_export_buttons()
                    self._update_cs_products_state()

                self._load_remote_raster(path, target="dem", on_done=_after_remote_dem)
            elif path in _tile_labels:
                display, tooltip = _tile_labels[path]
                self._dem_path = path
                self.txtDemPath.setText(display)
                self.txtDemPath.setToolTip(f"Elevation tile ({tooltip})")
                self.btnBrowseDem.setText("Clear")
                self.btnBrowseDsm.setEnabled(True)
                self._load_gsi_dem(path)
            else:
                # ローカルファイル（従来処理）
                self._dem_path = path
                self._dem_actual_path = path  # 実パスと一致
                self._cs_map_dem_path = path
                self.txtDemPath.setText(os.path.basename(path))
                self.txtDemPath.setToolTip(path)
                self.btnBrowseDsm.setEnabled(True)
                if not dlg.filter_active():
                    self._move_preview_to_dem_extent(path)
                self._load_dem_info()
        self._update_vs_export_buttons()
        self._update_cs_products_state()

    def _on_browse_dem_fetch_done(self, ok):
        """DEM の欄から選んだ自動取得系ソース（VS・長野）の取得が終わったとき。
        取れなかったら選択を取り消す（理由は lblDemInfo に残す）。"""
        if not ok:
            self._clear_dem_selection(
                clear_dsm=True,
                dem_info=self.lblDemInfo.text(),
            )
        self._update_vs_export_buttons()
        self._update_cs_products_state()

    @staticmethod
    def _reproject_to_utm(src_path, centre_lon, centre_lat):
        """EPSG:4326 の GeoTIFF をキャンバス中心座標から自動判定した UTM に変換して返す。
        失敗時は元パスをそのまま返す。"""
        try:
            from osgeo import gdal
            utm_zone = int((centre_lon + 180) / 6) + 1
            epsg = 32600 + utm_zone if centre_lat >= 0 else 32700 + utm_zone
            base, ext = os.path.splitext(src_path)
            dst_path = f"{base}_utm{utm_zone}{ext}"
            result = gdal.Warp(
                dst_path, src_path,
                dstSRS=f"EPSG:{epsg}",
                resampleAlg=gdal.GRA_Bilinear,
                multithread=True,
            )
            if result is None:
                return src_path
            result = None  # GDALデータセットをフラッシュ・クローズ
            return dst_path
        except Exception:
            return src_path

    def _load_remote_raster(self, sentinel, target="dem", update_cs_map_source=True,
                            on_done=None, mirror_label=None):
        """海外の公開 DEM / DSM（AHN・IGN LiDAR HD・LINZ）をキャンバス範囲で取得する。

        target="dem" なら _terrain_loader、"dsm" なら _dsm_loader を差し替える。
        取得はワーカースレッドで行うので、この関数はすぐ戻る。終わったら on_done(ok)。
        取得を始めずに戻る場合（プレビューに範囲が無い）も on_done(False)。
        """
        from .dem_worker import REMOTE_SOURCES, fetch_remote_raster
        spec = REMOTE_SOURCES[sentinel]
        label = self.lblDsmInfo if target == "dsm" else self.lblDemInfo

        def _done(ok):
            if on_done is not None:
                on_done(ok)

        src_crs = QgsCoordinateReferenceSystem(f"EPSG:{spec['epsg']}")
        # DSM は DEM と同じ範囲で取る（地図を動かしていてもずれない）
        bbox = self._dem_extent_in(src_crs) if target == "dsm" else None
        if bbox is None:
            if self.preview_canvas is None or self.preview_canvas.extent().isEmpty():
                label.setText("⚠ No extent on preview canvas. Display a map and try again.")
                _done(False)
                return
            canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
            ext = QgsCoordinateTransform(canvas_crs, src_crs, QgsProject.instance()) \
                .transformBoundingBox(self.preview_canvas.extent())
            bbox = (ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum())
        from .cache_layout import remote_dir
        out_dir = remote_dir(self._terrain_output_dir(), spec["prefix"])
        label.setText(f"Fetching {spec['label']}...")

        def _job(ctx):
            return fetch_remote_raster(ctx, sentinel, bbox, out_dir)

        def _finish(result, cancelled, error):
            ok = self._finish_remote_raster(result, cancelled, error, spec, target,
                                            update_cs_map_source)
            _done(ok)

        self._start_dem_job(_job, _finish, mirror_label=mirror_label,
                            button="dsm" if target == "dsm" else "dem", label=label)

    def _dem_extent_in(self, crs):
        """読み込み済み DEM の範囲を crs で (x0, y0, x1, y1)。DEM が無ければ None。"""
        loader = getattr(self, "_terrain_loader", None)
        path = getattr(loader, "path", None) if loader is not None else None
        if not path or not os.path.isfile(path) or not getattr(loader, "crs_wkt", None):
            return None
        try:
            from .dem_worker import _raster_bbox
            x0, y0, x1, y1 = _raster_bbox(path)
            dem_crs = QgsCoordinateReferenceSystem()
            dem_crs.createFromWkt(loader.crs_wkt)
            rect = QgsRectangle(x0, y0, x1, y1)
            if dem_crs.isValid() and dem_crs != crs:
                rect = QgsCoordinateTransform(dem_crs, crs, QgsProject.instance()).transformBoundingBox(rect)
            return (rect.xMinimum(), rect.yMinimum(), rect.xMaximum(), rect.yMaximum())
        except Exception:  # 範囲が分からなければキャンバス範囲で取る
            return None

    def _finish_remote_raster(self, result, cancelled, error, spec, target, update_cs_map_source):
        """海外の公開 DEM / DSM の取得結果を画面へ反映する（メインスレッド）。成功なら True。"""
        label = self.lblDsmInfo if target == "dsm" else self.lblDemInfo
        if cancelled:
            label.setText("Cancelled")
            return False
        if error:
            label.setText(error)
            return False
        loader = result["loader"]
        tif_path = result["tif_path"]
        if target == "dsm":
            self._dsm_loader = loader
            self.txtDsmPath.setToolTip(tif_path)
            self.lblDsmInfo.setText(f"{loader.info_text()}  [{spec['label']}]")
            self._update_flow_coef_state()
            return True
        self._terrain_loader = loader
        self._dem_actual_path = tif_path  # 実ファイルパス（params.json 用）
        if update_cs_map_source:
            self._cs_map_dem_path = tif_path
        self._vs_dem_codes = []  # 非 VS ソース: コードなし
        self._partial_outside_warned = False
        self.txtDemPath.setToolTip(tif_path)
        self.lblDemInfo.setText(f"{loader.info_text()}  [{spec['label']}]")
        self._update_resample_indicator()
        return True

    def _load_gsi_dem(self, sentinel=None, update_cs_map_source=True, on_done=None,
                      mirror_label=None):
        """国土地理院タイルをキャンバス範囲で取得し GeoTIFF に保存後 DEMLoader で読み込む。
        sentinel で DEM1A/DEM5A/DEM10B を選択（省略時は _dem_path から判定）。

        取得はワーカースレッドで行うので、この関数はすぐ戻る。終わったら
        on_done(ok) を呼ぶ（ok=取得できて _terrain_loader を差し替えたか）。
        取得を始めずに戻る場合（プレビューに範囲が無い）も on_done(False) を呼ぶ。
        mirror_label: 状況の文言を lblDemInfo に加えて出すラベル（解析タブ等）。
        """
        from qgis.core import (QgsCoordinateReferenceSystem,
                               QgsCoordinateTransform, QgsProject)

        if sentinel is None:
            sentinel = getattr(self, "_dem_path", DemBrowserDialog.GSI_DEM5A_SENTINEL)

        # sentinel → (sources リスト, ファイル名プレフィクス)
        _S = DemBrowserDialog
        _TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
        _SOURCE_MAP = {
            _S.GSI_DEM1A_SENTINEL:  (
                [("https://cyberjapandata.gsi.go.jp/xyz/dem1a_png/{z}/{x}/{y}.png", 17, "DEM1A 1m",   "gsi")],
                "gsi_dem1a"),
            _S.GSI_DEM5A_SENTINEL:  (
                [("https://cyberjapandata.gsi.go.jp/xyz/dem5a_png/{z}/{x}/{y}.png", 15, "DEM5A 5m",   "gsi")],
                "gsi_dem5a"),
            _S.GSI_DEM10B_SENTINEL: (
                [("https://cyberjapandata.gsi.go.jp/xyz/dem_png/{z}/{x}/{y}.png",   14, "DEM10B 10m", "gsi")],
                "gsi_dem10b"),
            _S.TERRARIUM_FINE_SENTINEL:     (
                [(_TERRARIUM_URL, 14, "Terrarium ~2m",  "terrarium")],
                "terrarium_fine"),
            _S.TERRARIUM_STANDARD_SENTINEL: (
                [(_TERRARIUM_URL, 13, "Terrarium ~5m",  "terrarium")],
                "terrarium_std"),
            _S.TERRARIUM_WIDE_SENTINEL:     (
                [(_TERRARIUM_URL, 12, "Terrarium ~10m", "terrarium")],
                "terrarium_wide"),
        }
        sources, fname_prefix = _SOURCE_MAP.get(sentinel, _SOURCE_MAP[_S.GSI_DEM5A_SENTINEL])

        if self.preview_canvas is None or self.preview_canvas.extent().isEmpty():
            self.lblDemInfo.setText("⚠ No extent on preview canvas. Display a map and try again.")
            if on_done is not None:
                on_done(False)
            return

        canvas_ext = self.preview_canvas.extent()
        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        xform = QgsCoordinateTransform(canvas_crs, wgs84, QgsProject.instance())
        ext84 = xform.transformBoundingBox(canvas_ext)

        _is_terrarium = sentinel in (
            DemBrowserDialog.TERRARIUM_FINE_SENTINEL,
            DemBrowserDialog.TERRARIUM_STANDARD_SENTINEL,
            DemBrowserDialog.TERRARIUM_WIDE_SENTINEL,
        )
        _fetch_msg = "Fetching Terrarium elevation tiles..." if _is_terrarium else "Fetching GSI elevation tiles..."
        self.lblDemInfo.setText(_fetch_msg)

        # 取得・GeoTIFF 化・UTM への投影はワーカーで行い、終わったら
        # _finish_gsi_dem（メインスレッド）で画面へ反映して on_done を呼ぶ。
        from .dem_worker import fetch_tile_dem
        from .cache_layout import GSI, TERRARIUM, analysis_dem_dir
        out_dir = analysis_dem_dir(self._terrain_output_dir(),
                                   TERRARIUM if _is_terrarium else GSI)
        _ext84 = (ext84.xMinimum(), ext84.yMinimum(), ext84.xMaximum(), ext84.yMaximum())
        _reproject = self._reproject_to_utm

        def _job(ctx):
            return fetch_tile_dem(ctx, sources, _ext84, out_dir, fname_prefix,
                                  _fetch_msg, _reproject)

        def _finish(result, cancelled, error):
            ok = self._finish_gsi_dem(result, cancelled, error, update_cs_map_source)
            if on_done is not None:
                on_done(ok)

        self._start_dem_job(_job, _finish, mirror_label=mirror_label)

    def _finish_gsi_dem(self, result, cancelled, error, update_cs_map_source):
        """タイル取得の結果を画面へ反映する（メインスレッド）。成功なら True。"""
        if cancelled:
            self.lblDemInfo.setText("Cancelled")
            return False
        if error:
            self.lblDemInfo.setText(error)
            return False
        dem_loader = result["loader"]
        tif_path = result["tif_path"]
        self._terrain_loader = dem_loader
        self._dem_actual_path = tif_path  # 実ファイルパス（params.json 用）
        if update_cs_map_source:
            self._cs_map_dem_path = tif_path
        # _dem_path は sentinel のまま維持（GSI ソースを追跡するため）
        self._vs_dem_codes = []  # 非 VS ソース: コードなし
        self._partial_outside_warned = False

        self.txtDemPath.setToolTip(tif_path)
        self.lblDemInfo.setText(dem_loader.info_text())
        self._update_resample_indicator()
        return True

    def _load_vs_lp_grid(self, auto_dsm=True, update_cs_map_source=True, confirm=True,
                         on_done=None, mirror_label=None):
        """Virtual Shizuoka LP/Grid タイルをキャンバス範囲で S3 取得し DEM としてロード。
        auto_dsm=True のとき、DEM 成功後に LP/Ground DSM を自動取得する（初回選択時）。
        解析時の再取得など DSM 不要の場合は auto_dsm=False を指定する。

        取得はワーカースレッドで行うので、この関数はすぐ戻る。終わったら
        （auto_dsm のときは DSM まで終わったら）on_done(ok) を呼ぶ。
        ok は DEM を取得できて _terrain_loader を差し替えたか（DSM の成否は含まない）。
        取得を始めずに戻る場合（範囲が無い・タイルが無い・確認で No）も on_done(False)。
        mirror_label: 状況の文言を lblDemInfo に加えて出すラベル（解析タブ等）。
        """
        from .vs_lp import tiles_for_extent
        from qgis.core import (QgsCoordinateReferenceSystem,
                               QgsCoordinateTransform, QgsProject)

        def _done(ok):
            if on_done is not None:
                on_done(ok)

        if self.preview_canvas is None or self.preview_canvas.extent().isEmpty():
            self.lblDemInfo.setText("⚠ No extent on preview canvas.")
            _done(False)
            return

        canvas_ext = self.preview_canvas.extent()
        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        crs_6676 = QgsCoordinateReferenceSystem("EPSG:6676")
        xform = QgsCoordinateTransform(canvas_crs, crs_6676, QgsProject.instance())
        ext6 = xform.transformBoundingBox(canvas_ext)

        codes = tiles_for_extent(
            ext6.xMinimum(), ext6.yMinimum(),
            ext6.xMaximum(), ext6.yMaximum(),
        )
        if not codes:
            self.lblDemInfo.setText("⚠ No VS LP tiles for this area.")
            _done(False)
            return

        if confirm:
            reply = QtWidgets.QMessageBox.question(
                self,
                "Virtual Shizuoka DEM Fetch",
                f"This will fetch {len(codes)} VS LP/Grid tile(s) over the network.\n"
                "DSM creation can also fetch large point-cloud data after DEM loading.\n\n"
                "Continue?",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.Yes,
            )
            if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                self.lblDemInfo.setText("Cancelled")
                _done(False)
                return

        self.lblDemInfo.setText(f"Resolving {len(codes)} tile(s)...")
        from .dem_worker import fetch_vs_grid
        from .cache_layout import VS, VS_DEM_TILES, analysis_dem_dir, tiles_dir
        out_dir = tiles_dir(self._terrain_output_dir(), VS_DEM_TILES)
        merged_dir = analysis_dem_dir(self._terrain_output_dir(), VS)

        # 年度ごとのタイルの方式で範囲と重なるかを確かめるため、表示範囲も渡す（Ortho の書き出しでも使う）
        bbox = (ext6.xMinimum(), ext6.yMinimum(), ext6.xMaximum(), ext6.yMaximum())
        self._vs_fetch_bbox = bbox

        protect = self._loaded_data_paths()

        def _job(ctx):
            return fetch_vs_grid(ctx, codes, out_dir, bbox=bbox, merged_dir=merged_dir,
                                 protect=protect)

        def _finish(result, cancelled, error):
            ok = self._finish_vs_lp_grid(result, cancelled, error, update_cs_map_source)
            # ── 自動 DSM（VS LP/Ground）──────────────────────────────
            if ok and auto_dsm:
                self._dsm_path = DemBrowserDialog.VS_LP_GROUND_SENTINEL
                self.txtDsmPath.setText("VS LP → DSM (0.5m)")
                self.txtDsmPath.setToolTip(
                    "Virtual Shizuoka LP → DSM — LP/Original (2021中西部・2025) or LP/Ground all-return (others)"
                )
                self.btnBrowseDsm.setText("")

                def _after_dsm(_dsm_ok):
                    # 取得失敗・キャンセル時は DSM パスをクリア
                    if not getattr(self, "_dsm_loader", None):
                        self._dsm_path = ""
                        self.txtDsmPath.clear()
                        self.txtDsmPath.setToolTip("")
                    self._update_vs_export_buttons()
                    _done(True)

                self._load_vs_lp_ground(auto_mode=True, on_done=_after_dsm,
                                        mirror_label=mirror_label)
                return
            if ok:
                self._update_vs_export_buttons()
            _done(ok)

        self._start_dem_job(_job, _finish, mirror_label=mirror_label)

    def _finish_vs_lp_grid(self, result, cancelled, error, update_cs_map_source):
        """VS LP/Grid の取得結果を画面へ反映する（メインスレッド）。成功なら True。"""
        if cancelled:
            self.lblDemInfo.setText("Cancelled")
            return False
        if error:
            self.lblDemInfo.setText(error)
            return False
        dem_loader = result["loader"]
        tif_path = result["tif_path"]
        resolved = result["resolved"]
        self._terrain_loader = dem_loader
        self._dem_actual_path = tif_path
        if update_cs_map_source:
            self._cs_map_dem_path = tif_path
        self.txtDemPath.setToolTip(tif_path)
        # 表示範囲のうち VS の値が無い所（海・整備範囲の外など。NoData のまま）の割合も出す
        missing = result.get("missing_ratio", 0.0)
        missing_text = f", no VS data: {missing * 100:.1f}% of view" if missing >= 0.001 else ""
        self.lblDemInfo.setText(
            f"{dem_loader.info_text()}  [{len(resolved)} tile(s), "
            f"year(s): {', '.join(str(y) for y in sorted(set(resolved.values())))}{missing_text}]"
        )
        self._vs_dem_codes = list(resolved.keys())
        self._partial_outside_warned = False
        self._update_resample_indicator()
        return True

    # ── DEM 取得のワーカー（dem_worker.DemJobWorker）──────────────────────
    # 取得中は DEM（または DSM）の Browse ボタンが Cancel になる（今までどおり）。
    # 結果とぶつかる操作（もう一方の Browse・CS Map / VS の書き出し・
    # Run Analysis）は止める。

    def _start_dem_job(self, job, on_finish, mirror_label=None, button="dem", label=None):
        """job をワーカーで始める。終わったら on_finish(result, cancelled, error)
        をメインスレッドで呼ぶ。中止・エラー時は job が作ったファイルを消す。

        button: Cancel にするボタン（"dem"=btnBrowseDem / "dsm"=btnBrowseDsm）
        label : 状況の文言を出すラベル（省略時は button 側の Info ラベル）
        """
        from .dem_worker import DemJobWorker
        if label is None:
            label = self.lblDsmInfo if button == "dsm" else self.lblDemInfo
        worker = DemJobWorker(job, parent=self)
        self._dem_worker = worker
        self._dem_job_ctx = {
            "on_finish": on_finish,
            "button": button,
            "label": label,
            "busy_text": BusyText([label, mirror_label], self),
            "project_changed": False,
        }
        if button == "dsm":
            self._dsm_loading = True
        else:
            self._dem_loading = True
        self._set_dem_busy(True, button)
        worker.busy.connect(self._dem_job_ctx["busy_text"].set_busy)
        worker.message.connect(self._on_dem_job_message)
        worker.done.connect(self._on_dem_job_done)
        worker.start()

    def _set_dem_busy(self, busy, button="dem"):
        """取得中の画面の状態。button 側の Browse を Cancel にし、もう一方は止める。"""
        cancel_btn = self.btnBrowseDsm if button == "dsm" else self.btnBrowseDem
        other_btn = self.btnBrowseDem if button == "dsm" else self.btnBrowseDsm
        if busy:
            self._other_browse_enabled_before = other_btn.isEnabled()
            other_btn.setEnabled(False)
            cancel_btn.setText("Cancel")
            cancel_btn.setEnabled(True)
        else:
            other_btn.setEnabled(getattr(self, "_other_browse_enabled_before", True))
            cancel_btn.setEnabled(True)
            if button == "dsm":
                cancel_btn.setText("Clear" if self._dsm_path else "Browse")
            else:
                cancel_btn.setText("Clear" if self._dem_path else "Browse")
        if self._analysis_worker is None:
            self.btnRunAnalysis.setEnabled(not busy and self._terrain_loader is not None)
        self._update_cs_products_state()
        self._update_vs_export_buttons()

    def _on_dem_job_message(self, text):
        ctx = self._dem_job_ctx
        if ctx is None:
            return
        ctx["busy_text"].show(text)

    def _on_dem_job_done(self, result, cancelled, error):
        worker = self._dem_worker
        ctx = self._dem_job_ctx
        self._dem_worker = None
        self._dem_job_ctx = None
        files = []
        if worker is not None:
            files = worker.new_files()
            worker.wait()  # done は run() の最後に届く。終わりきる前に破棄すると QGIS が落ちる
            worker.deleteLater()
        if ctx is None:
            return
        ctx["busy_text"].stop()
        ctx["busy_text"].deleteLater()
        if ctx["project_changed"]:
            # 取得中にプロジェクトが切り替わった: 中止として扱い、結果は使わない
            result, cancelled, error = None, True, ""
        if cancelled or error:
            for f in files:
                try:
                    os.remove(f)
                except OSError:
                    pass
        if ctx["button"] == "dsm":
            self._dsm_loading = False
        else:
            self._dem_loading = False
        self._set_dem_busy(False, ctx["button"])
        ctx["on_finish"](result, cancelled, error)
        self._update_vs_export_buttons()
        self._update_cs_products_state()

    def _cancel_dem_job(self):
        worker = self._dem_worker
        ctx = self._dem_job_ctx
        if worker is not None and worker.isRunning() and ctx is not None:
            worker.cancel()
            (self.btnBrowseDsm if ctx["button"] == "dsm" else self.btnBrowseDem).setEnabled(False)
            ctx["label"].setText("Cancelling…")
            return True
        return False

    def _shutdown_dem_job(self):
        """パネルを閉じる・プラグインを外すとき: DEM 取得を中止して終わるのを待つ。"""
        worker = self._dem_worker
        ctx = self._dem_job_ctx
        if worker is None:
            return
        try:
            worker.done.disconnect(self._on_dem_job_done)
        except (TypeError, RuntimeError):
            pass
        worker.cancel()
        if worker.isRunning():
            worker.wait(30000)
        for f in worker.new_files():
            try:
                os.remove(f)
            except OSError:
                pass
        self._dem_worker = None
        self._dem_job_ctx = None
        self._dem_loading = False
        self._dsm_loading = False
        # 取得中に止めた部品を戻す（開き直したときに押せないまま残らないように）
        button = ctx["button"] if ctx is not None else "dem"
        if ctx is not None:
            ctx["busy_text"].stop()
            ctx["busy_text"].deleteLater()
            ctx["label"].setText("Cancelled")
        self._set_dem_busy(False, button)

    # ── 書き出し（CS Map / VS）のワーカー ───────────────────────────────
    # DEM 取得（_dem_worker）とは別に、name ごとに1つずつ動かす。

    def _start_side_job(self, name, job, on_message, on_finish, on_abort=None, label=None):
        """job をワーカーで始める。終わったら on_finish(result, cancelled, error)。
        中止・エラー時は job が作ったファイルを消す。on_abort はパネルを閉じる
        ときに画面の状態を戻すために呼ぶ（on_finish は呼ばない）。
        label を渡すと（on_message は None）、文言をそこに出し、数字の出ない段階で
        ブロックを流す。"""
        from .dem_worker import DemJobWorker
        worker = DemJobWorker(job, parent=self)
        busy_text = None
        if label is not None:
            busy_text = BusyText([label], self)
            worker.busy.connect(busy_text.set_busy)
            on_message = busy_text.show
        self._side_jobs[name] = {
            "worker": worker,
            "on_finish": on_finish,
            "on_abort": on_abort,
            "busy_text": busy_text,
            "project_changed": False,
        }
        worker.message.connect(on_message)
        worker.done.connect(
            lambda r, c, e, _n=name: self._on_side_job_done(_n, r, c, e))
        worker.start()

    def _on_side_job_done(self, name, result, cancelled, error):
        ctx = self._side_jobs.pop(name, None)
        if ctx is None:
            return  # パネルを閉じるときに片付け済み
        if ctx["busy_text"] is not None:
            ctx["busy_text"].stop()
            ctx["busy_text"].deleteLater()
        worker = ctx["worker"]
        files = worker.new_files()
        worker.wait()  # done は run() の最後に届く。終わりきる前に破棄すると QGIS が落ちる
        worker.deleteLater()
        if ctx["project_changed"]:
            # 書き出し中にプロジェクトが切り替わった: 中止として扱う
            result, cancelled, error = None, True, ""
        if cancelled or error:
            for f in files:
                try:
                    os.remove(f)
                except OSError:
                    pass
        ctx["on_finish"](result, cancelled, error)

    def _cancel_side_job(self, name):
        ctx = self._side_jobs.get(name)
        if ctx is not None and ctx["worker"].isRunning():
            ctx["worker"].cancel()
            return True
        return False

    def _shutdown_side_jobs(self):
        """パネルを閉じる・プラグインを外すとき: 書き出しを中止して終わるのを待つ。"""
        for name in list(self._side_jobs):
            ctx = self._side_jobs.pop(name)
            worker = ctx["worker"]
            worker.cancel()
            if worker.isRunning():
                worker.wait(30000)
            for f in worker.new_files():
                try:
                    os.remove(f)
                except OSError:
                    pass
            if ctx["busy_text"] is not None:
                ctx["busy_text"].stop()
                ctx["busy_text"].deleteLater()
            if ctx["on_abort"] is not None:
                ctx["on_abort"]()

    def _nagano_codes_for_canvas(self, tiles_for_extent):
        """プレビュー範囲（EPSG:6676 に変換）に掛かる長野のタイルコード。範囲が無ければ None。"""
        from qgis.core import (QgsCoordinateReferenceSystem,
                               QgsCoordinateTransform, QgsProject)
        if self.preview_canvas is None or self.preview_canvas.extent().isEmpty():
            return None
        canvas_ext = self.preview_canvas.extent()
        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        crs_6676 = QgsCoordinateReferenceSystem("EPSG:6676")
        xform = QgsCoordinateTransform(canvas_crs, crs_6676, QgsProject.instance())
        ext6 = xform.transformBoundingBox(canvas_ext)
        return tiles_for_extent(
            ext6.xMinimum(), ext6.yMinimum(),
            ext6.xMaximum(), ext6.yMaximum(),
        )

    def _finish_nagano_dem(self, result, cancelled, error, update_cs_map_source):
        """長野 DEM（砂防課・林務部）の取得結果を画面へ反映する。成功なら True。"""
        if cancelled:
            self.lblDemInfo.setText("Cancelled")
            return False
        if error:
            self.lblDemInfo.setText(error)
            return False
        dem_loader = result["loader"]
        tif_path = result["tif_path"]
        missing = result["missing"]
        self._terrain_loader = dem_loader
        self._dem_actual_path = tif_path
        if update_cs_map_source:
            self._cs_map_dem_path = tif_path
        self.txtDemPath.setToolTip(tif_path)
        info = f"{dem_loader.info_text()}  [{result['n_tiles']} tile(s)]"
        if missing:
            info += f"  ⚠ {len(missing)} tile(s) not found: {', '.join(missing[:5])}"
        self.lblDemInfo.setText(info)
        self._partial_outside_warned = False
        self._update_resample_indicator()
        return True

    def _load_nagano_sabo_dem(self, update_cs_map_source=True, auto_dsm=True, confirm=True,
                              on_done=None, mirror_label=None):
        """長野県砂防課 R3-4 0.5mメッシュDEMをキャンバス範囲で取得し DEM としてロード。
        タイルは市町村単位のzipから HTTP Range で部分取得する（zip全体は落とさない）。
        auto_dsm=True のとき、DEM取得後に DCHM（樹冠高）を同じタイル範囲で取得し
        DSM = DEM + DCHM として自動生成する。
        confirm=True のとき、範囲によって時間がかかる旨の確認ダイアログを出す
        （解析実行時の再取得(confirm=False)では毎回は出さない）。

        取得はワーカースレッドで行うので、この関数はすぐ戻る。終わったら
        （auto_dsm のときは DSM まで終わったら）on_done(ok) を呼ぶ。
        ok は DEM を取得できて _terrain_loader を差し替えたか。DCHM の段階で
        Cancel された場合は、今までどおり DEM の選択ごと取り消して ok=False。
        取得を始めずに戻る場合（範囲・タイルが無い・確認で No）も on_done(False)。
        """
        from .nagano_sabo import tiles_for_extent, download_tile_tif

        def _done(ok):
            if on_done is not None:
                on_done(ok)

        codes = self._nagano_codes_for_canvas(tiles_for_extent)
        if codes is None:
            self.lblDemInfo.setText("⚠ No extent on preview canvas.")
            _done(False)
            return
        if not codes:
            self.lblDemInfo.setText("⚠ No Nagano DEM tiles for this area.")
            _done(False)
            return

        if confirm:
            reply = QtWidgets.QMessageBox.question(
                self,
                "Nagano DEM Fetch",
                f"This will fetch {len(codes)} tile(s) (~120MB each) over the network.\n"
                "Depending on the area size, this may take a while.\n\n"
                "Continue?",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.Yes,
            )
            if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                self.lblDemInfo.setText("Cancelled")
                _done(False)
                return

        from .dem_worker import fetch_nagano_tiles
        from .cache_layout import NAGANO, NAGANO_SABO_TILES, analysis_dem_dir, tiles_dir
        out_dir = tiles_dir(self._terrain_output_dir(), NAGANO_SABO_TILES)
        merged_dir = analysis_dem_dir(self._terrain_output_dir(), NAGANO)

        protect = self._loaded_data_paths()

        def _job(ctx):
            return fetch_nagano_tiles(ctx, codes, out_dir, download_tile_tif, "nagano_sabo",
                                      merged_dir=merged_dir, protect=protect)

        def _finish(result, cancelled, error):
            ok = self._finish_nagano_dem(result, cancelled, error, update_cs_map_source)
            # ── 自動 DSM（DCHM を DEM に加算）──────────────────────────
            if ok and auto_dsm:
                self._dsm_path = DemBrowserDialog.NAGANO_SABO_DSM_SENTINEL
                self.txtDsmPath.setText("Nagano DEM+DCHM → DSM")
                self.txtDsmPath.setToolTip("DSM = DEM + DCHM (canopy height, includes buildings etc.)")
                self.btnBrowseDsm.setText("")

                def _after_dsm(status):
                    if status == "cancel":
                        self._clear_dem_selection(clear_dsm=True, dem_info="Cancelled")
                        self._update_vs_export_buttons()
                        _done(False)
                        return
                    if not getattr(self, "_dsm_loader", None):
                        self._dsm_path = ""
                        self.txtDsmPath.clear()
                        self.txtDsmPath.setToolTip("")
                    self._update_vs_export_buttons()
                    _done(True)

                self._compute_nagano_sabo_dsm(codes, result["tif_path"], on_done=_after_dsm,
                                              mirror_label=mirror_label)
                return
            if ok:
                self._update_vs_export_buttons()
            _done(ok)

        self._start_dem_job(_job, _finish, mirror_label=mirror_label)

    def _compute_nagano_sabo_dsm(self, codes, dem_tif_path, on_done, mirror_label=None):
        """DCHM（樹冠高）タイルを取得し、DEMに加算してDSMを生成する。
        DEMと同じタイルコード群を使い、DCHMがDEM範囲を覆う場合のみDSMを作る。

        取得・計算はワーカーで行い、終わったら on_done(status) を呼ぶ。
        status: "ok" / "skip"（DSM なしで続ける）/ "cancel"（取り消し）
        """
        # ── DSM 作成確認ダイアログ（VS LP/Ground と同じ考え方）─────────────
        reply = QtWidgets.QMessageBox.question(
            self,
            "DSM Creation",
            f"This will fetch {len(codes)} DCHM tile(s) (~120MB each) over the network.\n"
            "Basic analysis is possible without DSM (DEM only).\n\n"
            "Do you want to continue DSM creation?",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if reply != QtWidgets.QMessageBox.StandardButton.Yes:
            self.lblDsmInfo.setText("Skipped — no DSM")
            self._dsm_loader = None
            on_done("skip")
            return
        self.lblDsmInfo.setText("Fetching DCHM tiles...")
        self._run_nagano_dchm_job(codes, dem_tif_path, on_done, mirror_label)

    def _run_nagano_dchm_job(self, codes, dem_tif_path, on_done, mirror_label):
        """DCHM の取得・DSM 計算のワーカーを始める（Retry のときはここから再実行）。"""
        from .dem_worker import fetch_nagano_dchm_dsm
        from .cache_layout import NAGANO, NAGANO_DCHM_TILES, analysis_dem_dir, tiles_dir
        dchm_out_dir = tiles_dir(self._terrain_output_dir(), NAGANO_DCHM_TILES)
        dsm_out_dir = analysis_dem_dir(self._terrain_output_dir(), NAGANO)

        protect = self._loaded_data_paths() | {dem_tif_path}

        def _job(ctx):
            return fetch_nagano_dchm_dsm(ctx, codes, dchm_out_dir, dsm_out_dir, dem_tif_path,
                                         protect=protect)

        def _finish(result, cancelled, error):
            if cancelled:
                self.lblDsmInfo.setText("Cancelled")
                on_done("cancel")
                return
            if error:
                self.lblDsmInfo.setText(error)
                self._dsm_loader = None
                on_done("skip")
                return
            status = result["status"]
            if status == "incomplete":
                detail_lines = []
                missing = result["missing"]
                invalid = result["invalid"]
                if missing:
                    detail_lines.append(
                        "Missing DCHM tiles: " + ", ".join(missing[:20])
                        + (" ..." if len(missing) > 20 else "")
                    )
                if invalid:
                    detail_lines.append(
                        "Incomplete or invalid DCHM tiles: " + "; ".join(invalid[:20])
                        + (" ..." if len(invalid) > 20 else "")
                    )
                action = self._show_dchm_problem_dialog("\n".join(detail_lines))
                if action == "retry":
                    for path in result["invalid_paths"]:
                        try:
                            os.remove(path)
                        except OSError:
                            pass
                    self.lblDsmInfo.setText("Retrying DCHM download...")
                    self._run_nagano_dchm_job(codes, dem_tif_path, on_done, mirror_label)
                    return
                if action == "continue":
                    self.lblDsmInfo.setText("Skipped — no DSM")
                    self._dsm_loader = None
                    on_done("skip")
                    return
                self.lblDsmInfo.setText("Cancelled")
                self._dsm_loader = None
                on_done("cancel")
                return
            if status == "failed":
                self.lblDsmInfo.setText(result["error"])
                self._dsm_loader = None
                on_done("skip")
                return
            dsm_loader = result["loader"]
            self._dsm_loader = dsm_loader
            self.lblDsmInfo.setText(
                f"{dsm_loader.info_text()}  [DEM + DCHM, {result['n_dchm']} DCHM tile(s)]")
            self._update_flow_coef_state()
            on_done("ok")

        self._start_dem_job(_job, _finish, mirror_label=mirror_label,
                            button="dem", label=self.lblDsmInfo)

    def _show_dchm_problem_dialog(self, details):
        msg = use_plugin_font(QtWidgets.QMessageBox(self))
        icon_enum = getattr(QtWidgets.QMessageBox, "Icon", QtWidgets.QMessageBox)
        msg.setIcon(icon_enum.Warning)
        msg.setWindowTitle("DCHM Download Problem")
        msg.setText("Some DCHM tiles could not be downloaded or appear to be incomplete.")
        msg.setInformativeText(
            "DSM cannot be created reliably for the selected DEM extent.\n"
            "Please try downloading again, or check the source server directly "
            "to confirm that the required tiles are available."
        )
        if details:
            msg.setDetailedText(details)
        button_role = getattr(QtWidgets.QMessageBox, "ButtonRole", QtWidgets.QMessageBox)
        retry_btn = msg.addButton("Retry", button_role.AcceptRole)
        continue_btn = msg.addButton("Continue without DSM", button_role.DestructiveRole)
        cancel_btn = msg.addButton("Cancel", button_role.RejectRole)
        msg.setDefaultButton(retry_btn)
        msg.exec()
        clicked = msg.clickedButton()
        if clicked is retry_btn:
            return "retry"
        if clicked is continue_btn:
            return "continue"
        if clicked is cancel_btn:
            return "cancel"
        return "cancel"

    def _load_nagano_rinmu_dem(self, update_cs_map_source=True, confirm=True,
                               on_done=None, mirror_label=None):
        """長野県林務部 0.5mメッシュDEM(2013-2014)をキャンバス範囲で取得しDEMとしてロード。
        市町村単位の索引が無いため、12地域zipを順にcentral directory確認しながら
        タイルを探す（nagano_rinmu.py参照）。DSM/DCHM相当のデータは無い。
        confirm=True のとき、範囲によって時間がかかる旨の確認ダイアログを出す
        （解析実行時の再取得(confirm=False)では毎回は出さない）。

        取得はワーカースレッドで行うので、この関数はすぐ戻る。終わったら
        on_done(ok) を呼ぶ（ok=取得できて _terrain_loader を差し替えたか）。
        取得を始めずに戻る場合（範囲・タイルが無い・確認で No）も on_done(False)。
        """
        from .nagano_rinmu import tiles_for_extent, download_tile_tif

        def _done(ok):
            if on_done is not None:
                on_done(ok)

        codes = self._nagano_codes_for_canvas(tiles_for_extent)
        if codes is None:
            self.lblDemInfo.setText("⚠ No extent on preview canvas.")
            _done(False)
            return
        if not codes:
            self.lblDemInfo.setText("⚠ No Nagano DEM (Forestry Dept) tiles for this area.")
            _done(False)
            return

        if confirm:
            reply = QtWidgets.QMessageBox.question(
                self,
                "Nagano DEM (Forestry Dept) Fetch",
                f"This will fetch {len(codes)} tile(s) (~12MB each) over the network.\n"
                "Each tile may require checking up to 12 regional archives "
                "(no per-tile index for this source).\n\n"
                "Continue?",
                QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
                QtWidgets.QMessageBox.StandardButton.Yes,
            )
            if reply != QtWidgets.QMessageBox.StandardButton.Yes:
                self.lblDemInfo.setText("Cancelled")
                _done(False)
                return

        from .dem_worker import fetch_nagano_tiles
        from .cache_layout import NAGANO, NAGANO_RINMU_TILES, analysis_dem_dir, tiles_dir
        out_dir = tiles_dir(self._terrain_output_dir(), NAGANO_RINMU_TILES)
        merged_dir = analysis_dem_dir(self._terrain_output_dir(), NAGANO)

        protect = self._loaded_data_paths()

        def _job(ctx):
            return fetch_nagano_tiles(ctx, codes, out_dir, download_tile_tif, "nagano_rinmu",
                                      merged_dir=merged_dir, protect=protect)

        def _finish(result, cancelled, error):
            ok = self._finish_nagano_dem(result, cancelled, error, update_cs_map_source)
            if ok:
                self._update_vs_export_buttons()
            _done(ok)

        self._start_dem_job(_job, _finish, mirror_label=mirror_label)

    def _load_vs_lp_ground(self, auto_mode=False, on_done=None, mirror_label=None):
        """Virtual Shizuoka LP タイルをキャンバス範囲で S3 取得し LAS→DSM 変換して DSM としてロード。

        取得優先順位:
            1. LP/Original（全リターン）が存在する場合はそれを使用 → 2021中西部・2025
            2. 存在しない場合は LP/Ground を使用 → 2019/2020/2021富士山東部/2022 は全リターン
        いずれも全リターンデータのため DSM 計算に有効。

        auto_mode=True のとき DEM ロードの続きとして呼ばれ、DEM の Browse ボタンが
        Cancel になる（単独で呼ぶときは DSM の Browse ボタン）。

        取得・LAS→DSM 変換はワーカースレッドで行うので、この関数はすぐ戻る。
        終わったら on_done(ok) を呼ぶ（ok=DSM を取得できて _dsm_loader を差し替えたか）。
        取得を始めずに戻る場合（範囲・タイルが無い・確認で No）も on_done(False)。
        """
        from .vs_lp import tiles_for_extent
        from qgis.core import (QgsCoordinateReferenceSystem,
                               QgsCoordinateTransform, QgsProject)

        def _done(ok):
            if on_done is not None:
                on_done(ok)

        if self.preview_canvas is None or self.preview_canvas.extent().isEmpty():
            self.lblDsmInfo.setText("⚠ No canvas extent.")
            _done(False)
            return

        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        crs6676 = QgsCoordinateReferenceSystem("EPSG:6676")
        xform = QgsCoordinateTransform(canvas_crs, crs6676, QgsProject.instance())
        ext6 = xform.transformBoundingBox(self.preview_canvas.extent())
        codes = tiles_for_extent(
            ext6.xMinimum(), ext6.yMinimum(),
            ext6.xMaximum(), ext6.yMaximum(),
        )
        if not codes:
            self.lblDsmInfo.setText("⚠ No VS LP tiles for this area.")
            _done(False)
            return

        # ── DSM 作成確認ダイアログ ───────────────────────────────────────────
        reply = QtWidgets.QMessageBox.question(
            self,
            "DSM Creation",
            "DSM creation may require a large amount of data.\n"
            "Basic analysis is possible without LAS.\n\n"
            "Do you want to continue DSM creation?",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if reply != QtWidgets.QMessageBox.StandardButton.Yes:
            self.lblDsmInfo.setText("Skipped — no LAS")
            self._update_vs_export_buttons()
            _done(False)
            return

        self.lblDsmInfo.setText(f"Resolving {len(codes)} tile(s)...")
        from .dem_worker import fetch_vs_dsm
        out_dir = os.path.join(self._terrain_output_dir(), "vs_lp_ground")

        bbox = (ext6.xMinimum(), ext6.yMinimum(), ext6.xMaximum(), ext6.yMaximum())

        def _job(ctx):
            return fetch_vs_dsm(ctx, codes, out_dir, bbox=bbox)

        def _finish(result, cancelled, error):
            ok = self._finish_vs_lp_ground(result, cancelled, error, auto_mode)
            _done(ok)

        self._start_dem_job(_job, _finish, mirror_label=mirror_label,
                            button="dem" if auto_mode else "dsm",
                            label=self.lblDsmInfo)

    def _finish_vs_lp_ground(self, result, cancelled, error, auto_mode):
        """VS LP → DSM の取得結果を画面へ反映する（メインスレッド）。成功なら True。

        LAS の一覧（VS の書き出しで使う）は、成功したときだけ差し替える
        （中止・エラーでは前の DSM と一覧のまま）。
        """
        if cancelled:
            self.lblDsmInfo.setText("Cancelled")
            return False
        if error:
            self.lblDsmInfo.setText(error)
            return False
        dsm_loader = result["loader"]
        tif_path = result["tif_path"]
        resolved = result["resolved"]
        self._vs_las_paths = result["las_paths"]
        self._vs_las_urls = result["las_urls"]
        self._dsm_loader = dsm_loader
        self.txtDsmPath.setToolTip(tif_path)
        self.lblDsmInfo.setText(
            f"{dsm_loader.info_text()}  [{len(resolved)} tile(s), "
            f"year(s): {', '.join(str(y) for y in sorted(set(resolved.values())))}]"
        )
        self._vs_dsm_codes = list(resolved.keys())
        self._update_flow_coef_state()
        if not auto_mode:
            self._update_vs_export_buttons()
        return True

    def _zoom_preview_to_analysis_extent_if_available(self):
        if self.preview_canvas is None:
            return
        ext = self._analysis_layers_extent_in_canvas_crs()
        if ext is None or ext.isEmpty():
            ext = self._get_analysis_extent()
        if ext is None or ext.isEmpty():
            return
        # 解析範囲がすでにプレビュー内に見えている場合はズームしない
        if self.preview_canvas.extent().intersects(ext):
            return
        self.preview_canvas.setExtent(ext)
        self.preview_canvas.refresh()

    def _analysis_layers_extent_in_canvas_crs(self):
        if self.preview_canvas is None:
            return None
        proj = QgsProject.instance()
        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        combined = None
        for ids in getattr(self, "_loaded_terrain_layers", {}).values():
            for lid in ids:
                lyr = proj.mapLayer(lid)
                if lyr is None or not lyr.isValid():
                    continue
                ext = lyr.extent()
                if ext.isEmpty():
                    continue
                try:
                    lyr_crs = lyr.crs()
                    if lyr_crs.isValid() and canvas_crs.isValid() and lyr_crs != canvas_crs:
                        from qgis.core import QgsCoordinateTransform as _CT
                        xf = _CT(lyr_crs, canvas_crs, QgsProject.instance())
                        ext = xf.transformBoundingBox(ext)
                except Exception:  # nosec B110
                    pass
                if ext.isEmpty():
                    continue
                # combineExtentWith は自分を広げるだけで何も返さない（None）
                if combined is None:
                    combined = QgsRectangle(ext)
                else:
                    combined.combineExtentWith(ext)
        return combined

    def _move_preview_to_dem_extent(self, path):
        """DEM のエクステントにプレビューキャンバスを移動して再描画する。"""
        if self.preview_canvas is None:
            return
        info = DemBrowserDialog._read_dem_extent(path)
        if info is None:
            return
        xmin, ymin, xmax, ymax, wkt = info
        try:
            dem_crs = QgsCoordinateReferenceSystem()
            dem_crs.createFromWkt(wkt)
            dem_rect = QgsRectangle(xmin, ymin, xmax, ymax)
            canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
            if dem_crs.isValid() and canvas_crs.isValid() and dem_crs != canvas_crs:
                xform = QgsCoordinateTransform(dem_crs, canvas_crs, QgsProject.instance())
                dem_rect = xform.transformBoundingBox(dem_rect)
            self.preview_canvas.setExtent(dem_rect)
            self.preview_canvas.refresh()
        except Exception:  # nosec B110
            pass

    def _update_out_dir_label(self):
        """出力セクションのパス表示ラベルと Open folder ボタンを更新する。"""
        self._remove_preview_debug_logs()
        home = QgsProject.instance().homePath()
        # 出力先はプロジェクトのフォルダで決まるので、保存前は開くフォルダが無い
        button = getattr(self, "btnOpenFolder", None)
        if button is not None:
            button.setEnabled(bool(home))
            button.setToolTip(
                "Open the plugin folder of this project\n"
                "(analyses and fetched DEM/DSM data)." if home
                else "Save the project first.")
        if not hasattr(self, "lblOutDir"):
            return
        if home:
            out = os.path.join(home, "forestry_operations_lite")
            self.lblOutDir.setPath("Output: ", out)
        else:
            self.lblOutDir.setPath("Output: (save project first)", "")

    def _terrain_output_dir(self):
        """プロジェクトフォルダ/forestry_operations_lite を返す。未保存時はフォールバック。"""
        home = QgsProject.instance().homePath()
        if home:
            out = os.path.join(home, "forestry_operations_lite")
        else:
            out = os.path.join(os.path.expanduser("~"), ".qgis", "forestry_operations_lite")
        os.makedirs(out, exist_ok=True)
        return out

    # ── 解析番号ユーティリティ ──────────────────────────────────────

    _MOVED_MARK = ".fol_moved_to_archive"

    def _remove_moved_run_folder(self, analysis_number, key):
        """Named Export へコピーし終えた元の解析番号のフォルダを消す。

        消せなければ（Windows でファイルが掴まれているなど）印を付けて一覧から外し、
        次に一覧を更新したときにもう一度消す（待たない）。
        """
        folder = os.path.join(self._terrain_output_dir(), analysis_number)
        self._release_cs_map_layers(force=True)  # CS Map / CS Valley のファイルを閉じる
        self._cs_suspended += 1
        try:
            shutil.rmtree(folder)
        except OSError:
            try:
                with open(os.path.join(folder, self._MOVED_MARK), "w", encoding="utf-8") as f:
                    f.write(key)
            except OSError:
                pass
        finally:
            self._cs_suspended -= 1
        # 一覧から元の解析番号を外す（選択は書き出した Named Export のまま）
        idx = self.cmbAnalysisNumber.findData(analysis_number)
        if idx >= 0:
            with QSignalBlocker(self.cmbAnalysisNumber):
                self.cmbAnalysisNumber.removeItem(idx)

    def _purge_moved_run_folders(self):
        """印の付いた（Named Export へコピー済みの）解析番号のフォルダを、もう一度消してみる。"""
        out_dir = self._terrain_output_dir()
        if not os.path.isdir(out_dir):
            return
        for name in os.listdir(out_dir):
            folder = os.path.join(out_dir, name)
            if os.path.isfile(os.path.join(folder, self._MOVED_MARK)):
                shutil.rmtree(folder, ignore_errors=True)

    def _scan_analysis_numbers(self, include_moved=False):
        """出力ディレクトリから解析番号サブフォルダの一覧を返す。

        Named Export へコピー済みで消しきれていないフォルダ（印付き）は、
        include_moved=True のときだけ含める（新しい番号が重ならないようにするため）。
        """
        import re as _re
        out_dir = self._terrain_output_dir()
        if not os.path.isdir(out_dir):
            return []
        numbers = [
            name for name in os.listdir(out_dir)
            if os.path.isdir(os.path.join(out_dir, name))
            and _re.fullmatch(r'\d{4}(\+\d+)?', name)
            and (include_moved
                 or not os.path.isfile(os.path.join(out_dir, name, self._MOVED_MARK)))
        ]
        return sorted(numbers, key=self._analysis_number_sort_key)

    @staticmethod
    def _analysis_number_sort_key(n: str):
        """解析番号のソートキー (seq, n_files) を返す"""
        if '+' in n:
            base, extra = n.split('+', 1)
            return (int(base[:3]), 10 + int(extra))
        return (int(n[:3]), int(n[3]))

    @staticmethod
    def _format_analysis_number(seq: str, n_files: int) -> str:
        """解析番号文字列を生成 (例: "0013", "0010+0", "0010+2")"""
        if n_files <= 9:
            return f"{seq}{n_files}"
        return f"{seq}0+{n_files - 10}"

    def _next_seq(self, overwrite: bool) -> str:
        """
        次の解析シーケンス番号(3桁)を返す。
        overwrite=True の場合は最新シーケンス番号を返す。
        既存フォルダの削除は解析実行前に行う。
        """
        numbers = self._scan_analysis_numbers()
        if overwrite and numbers:
            return f"{max(int(n[:3]) for n in numbers):03d}"
        # 新しい番号は、消しきれていないコピー済みのフォルダとも重ならないようにする
        all_numbers = self._scan_analysis_numbers(include_moved=True)
        if not all_numbers:
            return "001"
        max_seq = max(int(n[:3]) for n in all_numbers)
        if overwrite:
            return f"{max_seq:03d}"
        return f"{max_seq + 1:03d}"

    # ------------------------------------------------------------------ #
    #  Snap to Last Run（上書きする解析と同じ範囲で計算し、結果を使い回す）  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _file_signature(path):
        """ファイルが同じかを見分ける記録（場所・大きさ・更新時刻）。読めなければ None。"""
        try:
            st = os.stat(path)
        except (OSError, TypeError, ValueError):
            return None
        return {"path": os.path.normcase(os.path.abspath(path)),
                "size": st.st_size, "mtime_ns": st.st_mtime_ns}

    @staticmethod
    def _loader_bounds(loader):
        """DEM の範囲 [xmin, ymin, xmax, ymax]（DEM の座標系）。分からなければ None。"""
        gt = getattr(loader, "gt", None)
        if gt is None:
            return None
        if getattr(loader, "data", None) is not None:
            rows, cols = loader.data.shape
        elif getattr(loader, "_ds", None) is not None:
            cols, rows = loader._ds.RasterXSize, loader._ds.RasterYSize
        else:
            return None
        xs = (gt[0], gt[0] + cols * gt[1])
        ys = (gt[3], gt[3] + rows * gt[5])
        return [min(xs), min(ys), max(xs), max(ys)]

    def _snap_target(self):
        """Snap to Last Run の相手：上書きする解析（最新の番号）の記録。

        上書きのとき、その解析が今と同じ DEM（同じファイル）から作られ、
        計算範囲が今の DEM に収まるときだけ返す。それ以外は None。
        """
        chk = getattr(self, "chkOverwrite", None)
        if chk is None or not chk.isChecked():
            return None
        loader = getattr(self, "_terrain_loader", None)
        signature = self._file_signature(getattr(loader, "path", None))
        if signature is None:
            return None
        try:
            numbers = self._scan_analysis_numbers()
            if not numbers:
                return None
            seq = max(int(n[:3]) for n in numbers)
            names = [n for n in numbers if int(n[:3]) == seq]
            if len(names) != 1:
                return None
            folder = os.path.join(self._terrain_output_dir(), names[0])
            import json as _json
            with open(os.path.join(folder, "params.json"), encoding="utf-8") as f:
                params = _json.load(f)
        except (OSError, ValueError):
            return None
        window = params.get("analysis_window") if isinstance(params, dict) else None
        if not isinstance(window, dict) or params.get("dem_signature") != signature:
            return None
        bounds = window.get("bounds")
        dem_bounds = self._loader_bounds(loader)
        if (not isinstance(bounds, list) or len(bounds) != 4 or dem_bounds is None
                or not all(isinstance(v, (int, float)) for v in bounds)):
            return None
        tol = abs(loader.gt[1]) * 0.5
        if (bounds[0] < dem_bounds[0] - tol or bounds[1] < dem_bounds[1] - tol
                or bounds[2] > dem_bounds[2] + tol or bounds[3] > dem_bounds[3] + tol):
            return None
        return {"name": names[0], "folder": folder, "params": params,
                "bounds": bounds, "crs_wkt": loader.crs_wkt}

    def _update_snap_state(self, *_args):
        """Snap to Last Run は使えるときだけ出す（使えなくなったらオフにする）。"""
        chk = getattr(self, "chkSnapLastRun", None)
        if chk is None:
            return
        available = self._snap_target() is not None
        chk.setVisible(available)
        if not available and chk.isChecked():
            chk.setChecked(False)

    def _on_snap_toggled(self, checked):
        """オンにしたら前回の計算範囲をプレビューに出し、Lock Map を外す。"""
        self._snap_rect = None
        if not checked:
            return
        target = self._snap_target()
        if target is None:
            self.chkSnapLastRun.setChecked(False)
            return
        if self.chkMapLock.isChecked():
            self.chkMapLock.setChecked(False)
        canvas = self.preview_canvas
        if canvas is None:
            return
        rect = QgsRectangle(*target["bounds"])
        try:
            src = QgsCoordinateReferenceSystem()
            src.createFromWkt(target["crs_wkt"])
            dst = canvas.mapSettings().destinationCrs()
            if src.isValid() and dst.isValid() and src != dst:
                rect = QgsCoordinateTransform(
                    src, dst, QgsProject.instance()).transformBoundingBox(rect)
        except Exception:  # nosec B110  変換できなければそのままの座標で
            pass
        if not rect.isEmpty():
            self._snap_rect = QgsRectangle(rect)
            canvas.setExtent(rect)
            canvas.refresh()

    def _on_preview_extent_for_snap(self):
        """スナップした後にプレビューを動かしたら（移動・拡大縮小）、チェックを外す。

        窓の大きさを変えただけなら外さない：そのときプレビューは同じ範囲を
        収め直す（中心はそのまま、範囲が縦か横いっぱいになる縮尺）ので、
        その形から1画素・1割未満のずれは動かしていないとみなす。
        """
        chk = getattr(self, "chkSnapLastRun", None)
        rect = getattr(self, "_snap_rect", None)
        canvas = self.preview_canvas
        if chk is None or rect is None or canvas is None or not chk.isChecked():
            return
        size = canvas.mapSettings().outputSize()
        w, h = size.width(), size.height()
        if w <= 0 or h <= 0:
            return
        mupp = canvas.mapUnitsPerPixel()
        fit = max(rect.width() / w, rect.height() / h)
        center = canvas.extent().center()
        moved = (
            abs(center.x() - rect.center().x()) > mupp
            or abs(center.y() - rect.center().y()) > mupp
            or abs(mupp - fit) > fit * 0.01
        )
        if moved:
            chk.setChecked(False)

    def _reusable_groups(self, target, p, dsm_signature):
        """前回の結果のうち、今回の条件で計算しても変わらないもの（種類の一覧）。"""
        from .analysis_worker import REUSE_GROUPS
        prev = target["params"]
        # 版が違えば計算の仕方が変わっているかもしれないので使い回さない
        if prev.get("plugin_version") != p.get("plugin_version"):
            return []
        # 解析用の DEM（座標系・グリッド・リサンプル）が違えば使い回さない
        import json as _json
        try:
            prep = _json.loads(_json.dumps(p.get("dem_preparation", {})))
        except (TypeError, ValueError):
            return []
        if prev.get("dem_preparation") != prep:
            return []
        reuse = []
        for key, (fields, files) in REUSE_GROUPS.items():
            if not p.get(key):
                continue
            if key in ("cs_map", "cs_valley"):
                if key not in prev.get("cs_products", []):
                    continue
            else:
                if key not in prev.get("analyses", []):
                    continue
                if any(prev.get(f) != p.get(f) for f in fields):
                    continue
                if key == "flow" and (prev.get("dsm_signature") != dsm_signature
                                      or not prev.get("flow_coefficients")):
                    continue
            if os.path.isfile(os.path.join(target["folder"], files[0][1])):
                reuse.append(key)
        return reuse

    def _refresh_analysis_combo(self, select_latest=True, gc_cache=True,
                                select_data=None):
        """解析番号コンボを出力ディレクトリの内容で更新する。
        select_latest=True（デフォルト）: 最新番号を自動選択して表示待機状態にする。
        select_latest=False: 現在の選択を維持する（解析完了後の更新など）。
        gc_cache=False: DEM キャッシュの掃除をしない（プロジェクト切り替えの途中など）。
        select_data: 更新後に選ぶ項目（archive へ移した直後など）。
        解析番号の下に「── archive ──」の区切りを入れ、archive を作った順に並べる。
        長い名前は途中を省略して表示し、ツールチップに全体を出す。
        """
        try:
            migrated, migration_errors = self._reconnect_moved_exports()
        except Exception:  # 移行で思わぬエラーが出ても、一覧とパネルは開く
            import traceback as _tb
            from qgis.core import Qgis, QgsMessageLog
            QgsMessageLog.logMessage(
                "Named Exports reconnect failed:\n" + _tb.format_exc(),
                "Forestry Operations Lite", Qgis.MessageLevel.Warning)
            migrated, migration_errors = [], ["see Log Messages (Forestry Operations Lite)"]
        self._purge_moved_run_folders()
        current = self.cmbAnalysisNumber.currentData()
        if select_data is not None:
            current = select_data
        archive_keys_in_project = self._archive_keys_in_project()
        with QSignalBlocker(self.cmbAnalysisNumber):
            self.cmbAnalysisNumber.clear()
            self.cmbAnalysisNumber.addItem("Select Run", None)
            numbers = self._scan_analysis_numbers()
            for num in reversed(numbers):
                self.cmbAnalysisNumber.addItem(num, num)
            archives = self._scan_archives()
            if archives:
                self.cmbAnalysisNumber.addItem("── Named Exports ──", None)
                separator = self.cmbAnalysisNumber.model().item(
                    self.cmbAnalysisNumber.count() - 1)
                if separator is not None:
                    separator.setEnabled(False)
                font_metrics = self.cmbAnalysisNumber.fontMetrics()
                width = max(60, self.cmbAnalysisNumber.width() - 40)
                for name in archives:
                    archive_key = self._archive_key(name)
                    self.cmbAnalysisNumber.addItem(
                        font_metrics.elidedText(
                            name, Qt.TextElideMode.ElideMiddle, width),
                        archive_key,
                    )
                    item_index = self.cmbAnalysisNumber.count() - 1
                    tooltip = name
                    if archive_key in archive_keys_in_project:
                        tooltip += "\nLoaded in the project; select to edit"
                    self.cmbAnalysisNumber.setItemData(
                        item_index, tooltip, Qt.ItemDataRole.ToolTipRole)
            if select_latest and numbers:
                # 最新番号（降順先頭 = インデックス1）を選択して表示待機状態にする
                self.cmbAnalysisNumber.setCurrentIndex(1)
            else:
                # 以前の選択を復元
                idx = self.cmbAnalysisNumber.findData(current)
                item = self.cmbAnalysisNumber.model().item(idx) if idx >= 0 else None
                self.cmbAnalysisNumber.setCurrentIndex(
                    idx if item is not None and item.isEnabled() else 0)
        # 選択変更を手動で通知（QSignalBlocker スコープ内に setCurrentIndex したため）
        self._on_analysis_number_changed(self.cmbAnalysisNumber.currentIndex())
        # トグルボタンの有効/無効を更新
        has_data = self.cmbAnalysisNumber.count() > 1
        for _b in (self.chkLoadStability, self.chkLoadValley,
                   self.chkLoadWetland, self.chkLoadFlow, self.chkLoadIntegrated,
                   self.chkLoadHillshade, self.chkLoadElevRelief):
            _b.setEnabled(has_data)
        # 解析番号に紐づかない DEM キャッシュを削除
        if gc_cache:
            self._gc_dem_cache()
        # 使い回せる範囲を、今の出力先（プロジェクトの切り替え・整理の後）に合わせる
        self._refresh_fetched_coverage()
        # 上書きする解析が変わったかもしれないので、Snap to Last Run を出すか決め直す
        self._update_snap_state()
        if migrated:
            self._set_load_status(
                f"Reconnected {len(migrated)} earlier export(s) to Named Exports. "
                "Save the project to keep the new locations.")
        if migrated or migration_errors:
            # パネルを作っている途中（描く前）に窓を出すとパネルが白いまま止まるので、
            # 表示して描き終わってから知らせる
            from qgis.PyQt.QtCore import QTimer as _QTimer
            _QTimer.singleShot(
                500, lambda: self._notify_legacy_export_migration(migrated, migration_errors))

    def _archive_dems_not_yet_copied(self, out_dir):
        """elev_relief.tif がまだ無い Named Export の params.json の DEM（正規化したパス）。"""
        import json as _json

        paths = set()
        base = os.path.join(out_dir, self._ARCHIVE_DIR)
        try:
            names = os.listdir(base)
        except OSError:
            return paths
        for name in names:
            folder = os.path.join(base, name)
            if (not os.path.isdir(folder)
                    or os.path.exists(os.path.join(folder, "elev_relief.tif"))):
                continue
            try:
                with open(os.path.join(folder, "params.json"), encoding="utf-8") as f:
                    dem_path = _json.load(f).get("dem_path", "")
            except (OSError, ValueError, AttributeError):
                continue
            if dem_path:
                paths.add(os.path.normpath(dem_path))
        return paths

    def _gc_dem_cache(self):
        """取得データを決まりどおりに整理する（cache_layout.collect_garbage）。

        残すのは、いずれかの解析の params.json に DEM/DSM として記録されている
        もの、Named Export がまだ写していない DEM、今読み込んでいる DEM/DSM。
        - analysis_dem/ … それ以外のファイルを削除する。
        - tiles/ … ここでは扱わない（取得のたびに cache_layout.record_fetch が
          前回の取得分より古いタイルを削除する）。
        前の版のフォルダに残っているものは、先に新しい置き場所へ移す。
        """
        import json as _json
        from .cache_layout import collect_garbage, migrate_legacy_layout
        out_dir = self._terrain_output_dir()
        moved = migrate_legacy_layout(out_dir)
        # 読み込み中の DEM/DSM が移ったときは、新しい場所を指すようにする
        for name in ("_dem_actual_path", "_cs_map_dem_path"):
            cur = getattr(self, name, None)
            if cur and os.path.normpath(cur) in moved:
                setattr(self, name, moved[os.path.normpath(cur)])
        for loader in (getattr(self, "_terrain_loader", None), getattr(self, "_dsm_loader", None)):
            cur = getattr(loader, "path", None) if loader is not None else None
            if cur and os.path.normpath(cur) in moved:
                try:
                    loader.path = moved[os.path.normpath(cur)]
                except AttributeError:
                    pass

        # 参照されている dem_path を収集
        referenced = set()
        for num in self._scan_analysis_numbers():
            params_path = os.path.join(out_dir, num, "params.json")
            try:
                with open(params_path, "r", encoding="utf-8") as f:
                    p = _json.load(f)
                dp = p.get("dem_path", "")
                if dp:
                    referenced.add(os.path.normpath(dp))
                flow_conditions = p.get("flow_coefficients", {})
                dsm = (flow_conditions.get("dsm", {})
                       if isinstance(flow_conditions, dict) else {})
                dsm_path = dsm.get("path", "") if isinstance(dsm, dict) else ""
                if dsm_path:
                    referenced.add(os.path.normpath(dsm_path))
            except Exception:  # nosec B110
                pass
        # Named Export は自分の DEM（elev_relief.tif）を持つ。まだ写していない
        # （3.x で解析したものの書き出し直後など）間は、元の DEM を消さない。
        referenced.update(self._archive_dems_not_yet_copied(out_dir))

        # 現在ロード中のファイルも保持
        referenced.update(self._loaded_data_paths())

        collect_garbage(out_dir, referenced)

    def _loaded_data_paths(self):
        """いま読み込んでいる DEM・DSM のパス（削除しない）。"""
        paths = set()
        for cur in (getattr(self, "_dem_actual_path", None),
                    getattr(self, "_cs_map_dem_path", None)):
            if cur:
                paths.add(os.path.normpath(cur))
        for loader in (getattr(self, "_terrain_loader", None), getattr(self, "_dsm_loader", None)):
            cur = getattr(loader, "path", None) if loader is not None else None
            if cur:
                paths.add(os.path.normpath(cur))
        return paths

    _GROUP_PROP = "fop_managed"  # プラグイン管理グループ識別用プロパティ
    _RUN_KEY_PROP = "fop_run_key"  # その Run のグループが示す解析番号（開き直したときに使う）

    # ── archive（Export to Project で名前を付けて移した解析）─────────────
    # 出力フォルダの archive/<名前>/ に解析番号のフォルダを移したもの。一覧での
    # キーは "archive/<名前>"（os.path.join(out_dir, key) でそのままフォルダになる）。
    # 上書き解析・DEM キャッシュの掃除の対象にはしない（解析番号として数えない）。
    _ARCHIVE_DIR = "archive"
    _ARCHIVE_INFO = "fol_archive.json"
    _ARCHIVE_GROUP_PROP = "fop_archive_key"
    _INVALID_NAME_CHARS = '\\/:*?"<>|'

    @classmethod
    def _archive_key(cls, name):
        return f"{cls._ARCHIVE_DIR}/{name}"

    @classmethod
    def _archive_name(cls, key):
        """archive のキーなら名前、解析番号なら None。"""
        prefix = cls._ARCHIVE_DIR + "/"
        if key and str(key).startswith(prefix):
            return str(key)[len(prefix):]
        return None

    def _run_label(self, key):
        name = self._archive_name(key)
        return name if name is not None else key

    @staticmethod
    def _source_path(source):
        """QGIS のデータソース文字列からローカルファイル部分を返す。"""
        path = str(source or "").split("|", 1)[0]
        return os.path.normcase(os.path.abspath(path)) if path else ""

    @classmethod
    def _source_relative_to(cls, source, folder):
        """source が folder 内なら相対パス、そうでなければ None。"""
        path = cls._source_path(source)
        root = os.path.normcase(os.path.abspath(folder))
        if not path:
            return None
        try:
            if os.path.commonpath((path, root)) != root:
                return None
        except ValueError:
            return None
        return os.path.relpath(path, root)

    def _project_export_groups(self):
        """プラグインの一時表示グループを除く、プロジェクト内の全グループ。"""
        root = QgsProject.instance().layerTreeRoot()
        groups = []
        for group in root.findGroups(True):
            node = group
            managed = False
            while node is not None:
                if (hasattr(node, "customProperty")
                        and node.customProperty(self._GROUP_PROP) == "1"):
                    managed = True
                    break
                node = node.parent()
            if not managed:
                groups.append(group)
        return groups

    def _archive_key_from_group_sources(self, group):
        """グループ内レイヤーが archive を参照していればそのキーを返す。"""
        archive_root = os.path.join(self._terrain_output_dir(), self._ARCHIVE_DIR)
        for layer_node in group.findLayers():
            layer = layer_node.layer()
            if layer is None:
                continue
            relative = self._source_relative_to(layer.source(), archive_root)
            if relative is None:
                continue
            parts = relative.split(os.sep, 1)
            if len(parts) == 2 and parts[0]:
                return self._archive_key(parts[0])
        return None

    def _archive_keys_in_project(self):
        """既にレイヤーツリーへ書き出されている archive キーの集合。"""
        keys = set()
        for group in self._project_export_groups():
            key = str(group.customProperty(self._ARCHIVE_GROUP_PROP, "") or "")
            if not self._archive_name(key):
                key = self._archive_key_from_group_sources(group) or ""
                if key:
                    group.setCustomProperty(self._ARCHIVE_GROUP_PROP, key)
            if self._archive_name(key):
                keys.add(key)
        return keys

    def _named_export_group(self, key):
        """key に対応する命名済み書き出しグループを返す。"""
        name = self._archive_name(key)
        fallback = None
        for group in self._project_export_groups():
            stored = str(group.customProperty(self._ARCHIVE_GROUP_PROP, "") or "")
            if stored == key:
                if group.name() == name:
                    return group
                fallback = fallback or group
            elif not stored and self._archive_key_from_group_sources(group) == key:
                group.setCustomProperty(self._ARCHIVE_GROUP_PROP, key)
                if group.name() == name:
                    return group
                fallback = fallback or group
        return fallback

    def _confirm_named_export_load(self, name):
        """レイヤーパネルから削除済みのNamed Exportを再読込するか確認する。"""
        reply = QtWidgets.QMessageBox.question(
            self,
            "Load Named Export",
            f"'{name}' is not currently in the Layers panel.\n\n"
            "Load it permanently into Layers?",
            (QtWidgets.QMessageBox.StandardButton.Yes
             | QtWidgets.QMessageBox.StandardButton.No),
            QtWidgets.QMessageBox.StandardButton.No,
        )
        return reply == QtWidgets.QMessageBox.StandardButton.Yes

    def _named_export_info(self, key):
        """Named Export の保存情報を読む。旧形式や欠損時は空dict。"""
        import json as _json

        path = os.path.join(
            self._terrain_output_dir(), key, self._ARCHIVE_INFO)
        try:
            with open(path, "r", encoding="utf-8") as file_obj:
                value = _json.load(file_obj)
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def _update_named_export_info(self, key, **updates):
        """既存の保存情報を保ったままNamed Exportの状態を書き込む。"""
        import json as _json

        path = os.path.join(
            self._terrain_output_dir(), key, self._ARCHIVE_INFO)
        info = self._named_export_info(key)
        info.update(updates)
        try:
            with open(path, "w", encoding="utf-8") as file_obj:
                _json.dump(info, file_obj, ensure_ascii=False, indent=2)
            return True
        except OSError:
            return False

    @staticmethod
    def _tree_node_effectively_visible(node, stop_group=None):
        """node自身と親グループのチェック状態を確認する。"""
        current = node
        while current is not None and current is not stop_group:
            if (hasattr(current, "itemVisibilityChecked")
                    and not current.itemVisibilityChecked()):
                return False
            current = current.parent()
        return True

    @staticmethod
    def _named_export_base_name(layer):
        """書き出しレイヤーのファイル名からFOLのbase_nameを得る。"""
        import re as _re

        source = str(layer.source() or "").split("|", 1)[0]
        stem = os.path.splitext(os.path.basename(source))[0]
        match = _re.fullmatch(r"(.+)_buffer_(weak|strong)", stem)
        if match:
            return match.group(1), match.group(2), True
        aliases = {
            "integrated_high_risk_dissolved": "integrated_high_risk",
            "integrated_high_risk_mask": "integrated_high_risk",
        }
        return aliases.get(stem, stem), None, False

    def _save_named_export_styles(self, layer_ids):
        """編集した命名レイヤーの現在スタイルを隣接QMLへ保存する。"""
        if not self._editing_named_export:
            return
        project = QgsProject.instance()
        for layer_id in layer_ids:
            layer = project.mapLayer(layer_id)
            if layer is None:
                continue
            source = str(layer.source() or "").split("|", 1)[0]
            if not source:
                continue
            try:
                layer.saveNamedStyle(os.path.splitext(source)[0] + ".qml")
            except Exception:  # nosec B110
                pass
        QgsProject.instance().setDirty(True)

    def _persist_named_export_display_state(self):
        """FOLで編集したNamed Exportの表示状態を再読込用に保存する。"""
        if not self._editing_named_export or not self._named_export_key:
            return
        display = self._current_display_state_data()
        group = self._terrain_layer_group
        if group is not None:
            group.setCustomProperty("fop_filter_wetland", display["filter_wetland"])
            group.setCustomProperty("fop_filter_flow", display["filter_flow"])
            group.setCustomProperty("fop_filter_tc", display["filter_tc"])
            group.setCustomProperty("fop_buffer_flow", display["buffer_flow"])
            group.setCustomProperty("fop_buffer_tc", display["buffer_tc"])
        self._update_named_export_info(
            self._named_export_key, display=display)

    def _current_display_state_data(self):
        """現在のFOL表示コントロールを保存可能なdictにする。"""
        return {
            "filter_wetland": self._filter_state.get("wetland", "off"),
            "filter_flow": self._filter_state.get("flow", "off"),
            "filter_tc": getattr(self, "_filter_state_tc", "off"),
            "buffer_flow": self._flow_buffer_state,
            "buffer_tc": self._flow_buffer_state_tc,
            "cycle_state": dict(self._terrain_cycle_state),
            "opacity": {
                key: self._opacity_spinbox(key).value()
                for key in self._BTN_LABELS
            },
        }

    _BACKGROUND_BASES = ("hillshade", "elev_relief")

    def _analysis_dem_path(self, folder):
        """解析フォルダの params.json に残る DEM を探す。別のPCへ移したデータでも、
        出力フォルダ内の DEM（取得したタイル等）なら今の出力フォルダから探す。"""
        import json

        try:
            with open(os.path.join(folder, "params.json"), encoding="utf-8") as f:
                dem_path = str(json.load(f).get("dem_path") or "")
        except (OSError, ValueError, AttributeError):
            return None
        if not dem_path:
            return None
        if os.path.isfile(dem_path):
            return dem_path
        parts = dem_path.replace("\\", "/").split("/")
        if "forestry_operations_lite" in parts:
            tail = parts[len(parts) - parts[::-1].index("forestry_operations_lite"):]
            candidate = os.path.join(self._terrain_output_dir(), *tail)
            if os.path.isfile(candidate):
                return candidate
        return None

    @staticmethod
    def _analysis_grid_reference(folder):
        """解析のグリッドを持つ出力（3.x でも必ず作る slope.tif を優先）。"""
        for base in ("slope", "shc", "stability_fs", "twi", "flow_peak",
                     "tc", "integrated_risk_index"):
            path = os.path.join(folder, f"{base}.tif")
            if os.path.exists(path):
                return path
        return None

    def _ensure_background_terrain(self, folder, on_ready):
        """3.x の解析には背景地形（Hillshade / Elevation Background）が無いので、
        ワーカーで作り直す。

        Elevation Background（elev_relief.tif）は解析のグリッドの DEM そのもの。
        フォルダにあればヒルシェードはそこから作り、外の DEM は見ない（Named Export は
        自分の DEM を持ち、元の解析や DEM キャッシュが消えても使える）。無いときだけ
        params.json の DEM を解析のグリッドに合わせて読む。

        揃っていれば True。作り始めたら False を返し、作り終えたら on_ready() を
        メインスレッドで呼ぶ（呼ばれた側で、まだ同じ対象を開いているか確かめる）。"""
        missing = [base for base in self._BACKGROUND_BASES
                   if not os.path.exists(os.path.join(folder, f"{base}.tif"))]
        if not missing:
            return True
        waiters = getattr(self, "_background_waiters", None)
        if waiters is None:
            waiters = self._background_waiters = []
        if "background" in self._side_jobs:
            # 作っている途中: 終わったら呼ぶ（別の解析なら呼ばれた側で作り直す）
            waiters.append(on_ready)
            self._set_load_status("Creating Hillshade / Elevation Background…")
            return False
        own_dem = os.path.join(folder, "elev_relief.tif")
        if os.path.exists(own_dem):
            reference_path = dem_path = own_dem
        else:
            reference_path = self._analysis_grid_reference(folder)
            dem_path = self._analysis_dem_path(folder)
        if reference_path is None or dem_path is None:
            self._set_load_status(
                "Hillshade / Elevation Background could not be created: "
                "the DEM used for this analysis was not found.")
            return False
        from .dem_worker import create_background_terrain

        waiters.append(on_ready)

        def finish(_result, cancelled, error):
            callbacks = list(self._background_waiters)
            self._background_waiters.clear()
            if cancelled:
                self._set_load_status("")
                return
            if error:
                self._set_load_status(error)
                return
            self._set_load_status("")
            for callback in callbacks:
                callback()

        self._set_load_status("Creating Hillshade / Elevation Background…")
        self._start_side_job(
            "background",
            lambda ctx: create_background_terrain(
                ctx, folder, reference_path, dem_path, missing),
            self._set_load_status,
            finish,
            on_abort=lambda: self._background_waiters.clear())
        return False

    def _style_background_layer(self, layer, base_name, opacity_percent):
        """背景地形に FOL の配色・不透明度を付け、隣の QML へ保存する。"""
        if base_name == "hillshade":
            self._apply_hillshade_style(layer)
        else:
            self._apply_raster_color(layer, base_name, "off")
        opacity = opacity_percent / 100.0
        layer.renderer().setOpacity(opacity)
        layer.setOpacity(opacity)
        source = str(layer.source() or "").split("|", 1)[0]
        try:
            layer.saveNamedStyle(os.path.splitext(source)[0] + ".qml")
        except Exception:  # nosec B110
            pass
        layer.triggerRepaint()
        layer.emitStyleChanged()

    def _ensure_named_export_background(self, key, group):
        """3.x で書き出した Named Export の背景地形を作り直してグループへ入れる。
        3.x はこの2層を扱わないので、ファイルか QML が無ければ 3.x 由来とみなす。"""
        folder = os.path.join(self._terrain_output_dir(), key)

        def resume():
            # 作り終えたとき、まだ同じ Named Export を開いていればグループへ入れる
            if self._editing_named_export and self._named_export_key == key:
                group_now = self._terrain_layer_group
                if group_now is not None:
                    self._ensure_named_export_background(key, group_now)
                    self._refresh_preview_canvas()

        if not self._ensure_background_terrain(folder, resume):
            return
        # 不透明度は Named Export 自身の保存値（解析番号の設定は引き継がない）。
        # 無ければ FOL の既定値。
        info = self._named_export_info(key)
        display = info.get("display") if isinstance(info.get("display"), dict) else {}
        saved_opacity = (display.get("opacity")
                         if isinstance(display.get("opacity"), dict) else {})
        project = QgsProject.instance()
        nodes = {}
        for node in group.findLayers():
            layer = node.layer()
            if layer is None:
                continue
            base_name, _state, is_buffer = self._named_export_base_name(layer)
            if is_buffer or base_name not in self._BACKGROUND_BASES:
                continue
            if not layer.isValid():
                # ファイルが無くなっていた層などは外して、作り直したファイルで入れ直す
                node.parent().removeChildNode(node)
                project.removeMapLayer(layer.id())
                continue
            nodes[base_name] = node
        changed = False
        for base_name in self._BACKGROUND_BASES:
            path = os.path.join(folder, f"{base_name}.tif")
            has_qml = os.path.exists(os.path.splitext(path)[0] + ".qml")
            try:
                opacity_percent = int(saved_opacity.get(base_name, 60))
            except (TypeError, ValueError):
                opacity_percent = 60
            node = nodes.get(base_name)
            if node is not None:
                if not has_qml:
                    self._style_background_layer(node.layer(), base_name, opacity_percent)
                    changed = True
                continue
            label = self._TERRAIN_PATTERNS[base_name][0][1]
            layer = QgsRasterLayer(path, label)
            if not layer.isValid():
                continue
            self._style_background_layer(layer, base_name, opacity_percent)
            QgsProject.instance().addMapLayer(layer, False)
            # 背景地形はグループの一番下（Elevation Background が最下位）
            index = len(group.children())
            for position, child in enumerate(group.children()):
                if (isinstance(child, QgsLayerTreeGroup)
                        and child.customProperty(self._SUBGROUP_PROP) == "cs"):
                    index = position  # CS の小グループより上
                    break
            relief = nodes.get("elev_relief")
            if (base_name == "hillshade" and relief is not None
                    and relief.parent() is group):
                index = group.children().index(relief)
            node = group.insertLayer(index, layer)
            node.setExpanded(False)
            node.setItemVisibilityChecked(False)
            nodes[base_name] = node
            changed = True
        if changed:
            QgsProject.instance().setDirty(True)

    def _bind_named_export_group(self, key, group):
        """既存の命名グループをFOL表示編集コントロールへ接続する。"""
        self._ensure_named_export_background(key, group)
        self._editing_named_export = True
        self._named_export_key = key
        self._active_analysis_key = key
        self._terrain_layer_group = group
        self._named_export_layers = {}
        self._loaded_terrain_layers = {}
        self._loaded_terrain_basenames = {}
        self._flow_buffer_layer_ids = []
        self._terrain_cycle_state.clear()

        nodes_by_base = {}
        buffer_nodes = {}
        for node in group.findLayers():
            layer = node.layer()
            if layer is None:
                continue
            base_name, buffer_state, is_buffer = self._named_export_base_name(layer)
            if is_buffer:
                buffer_nodes.setdefault(base_name, []).append(
                    (buffer_state, node, layer))
            else:
                nodes_by_base[base_name] = (node, layer)
                self._named_export_layers[base_name] = layer.id()

        info = self._named_export_info(key)
        display = info.get("display", {}) if isinstance(info.get("display"), dict) else {}
        group_filter_flow = str(group.customProperty(
            "fop_filter_flow", display.get("filter_flow", "off")) or "off")
        group_filter_tc = str(group.customProperty(
            "fop_filter_tc", display.get("filter_tc", "off")) or "off")
        group_filter_wetland = str(group.customProperty(
            "fop_filter_wetland", display.get("filter_wetland", "off")) or "off")
        if group_filter_flow in ("off", "low", "mid"):
            self._filter_state["flow"] = group_filter_flow
        if group_filter_tc in ("off", "low", "mid"):
            self._filter_state_tc = group_filter_tc
        if group_filter_wetland in ("off", "low", "mid"):
            self._filter_state["wetland"] = group_filter_wetland

        for terrain_key, patterns in self._TERRAIN_PATTERNS.items():
            available = []
            for index, pattern in enumerate(patterns):
                base_name = pattern[0]
                item = nodes_by_base.get(base_name)
                if item is not None:
                    available.append((index, base_name, item[0], item[1]))
            visible = [item for item in available
                       if self._tree_node_effectively_visible(item[2], group)]
            active = visible[0] if visible else None
            if active is None:
                self._terrain_cycle_state[terrain_key] = -1
                continue
            state_index, base_name, _node, layer = active
            self._terrain_cycle_state[terrain_key] = state_index
            self._loaded_terrain_layers[terrain_key] = [layer.id()]
            self._loaded_terrain_basenames[terrain_key] = base_name
            spin = self._opacity_spinbox(terrain_key)
            with QSignalBlocker(spin):
                spin.setValue(round(layer.opacity() * 100))

        flow_base = self._loaded_terrain_basenames.get("flow")
        active_buffers = buffer_nodes.get(flow_base, []) if flow_base else []
        visible_buffers = [item for item in active_buffers
                           if self._tree_node_effectively_visible(item[1], group)]
        self._flow_buffer_layer_ids = [item[2].id() for item in visible_buffers]
        inferred = visible_buffers[0][0] if visible_buffers else "off"
        saved_flow = str(group.customProperty(
            "fop_buffer_flow",
            display.get("buffer_flow", inferred if flow_base != "tc" else "off")) or "off")
        saved_tc = str(group.customProperty(
            "fop_buffer_tc",
            display.get("buffer_tc", inferred if flow_base == "tc" else "off")) or "off")
        self._flow_buffer_state = (
            saved_flow if saved_flow in ("off", "weak", "strong") else "off")
        self._flow_buffer_state_tc = (
            saved_tc if saved_tc in ("off", "weak", "strong") else "off")

        for terrain_key in self._BTN_LABELS:
            button = self._btn(terrain_key)
            state = self._terrain_cycle_state.get(terrain_key, -1)
            with QSignalBlocker(button):
                button.setChecked(state >= 0)
                button.setText(self._terrain_button_label(terrain_key))
                button.setStyleSheet(self._BTN_STYLE_NORMAL)
        self._sync_flow_aux_controls()
        self.btnExport.setEnabled(False)
        self.btnExport.setToolTip(
            "Named Export is edited directly; no second export is needed")
        self._refresh_preview_canvas()
        self._zoom_preview_to_analysis_extent_if_available()

    def _update_archive_combo_availability(self, clear_current=False):
        """Named Export の読込状態を表示する（項目は常に選択可能）。"""
        del clear_current
        existing = self._archive_keys_in_project()
        for index in range(self.cmbAnalysisNumber.count()):
            key = self.cmbAnalysisNumber.itemData(index)
            name = self._archive_name(key)
            if name is None:
                continue
            loaded = key in existing
            item = self.cmbAnalysisNumber.model().item(index)
            if item is not None:
                item.setEnabled(True)
            tooltip = name + ("\nLoaded in the project; select to edit" if loaded
                              else "\nSelect to load and edit")
            self.cmbAnalysisNumber.setItemData(
                index, tooltip, Qt.ItemDataRole.ToolTipRole)

    def _legacy_export_groups(self):
        """旧方式の書き出しグループを解析番号ごとに返す。"""
        import re as _re

        out_dir = self._terrain_output_dir()
        result = {}
        pattern = _re.compile(r"Forestry Operations Lite - (\d{4}(?:\+\d+)?)$")
        for group in self._project_export_groups():
            if group.customProperty(self._ARCHIVE_GROUP_PROP, ""):
                continue
            match = pattern.fullmatch(group.name())
            if match is None:
                continue
            analysis_number = match.group(1)
            run_dir = os.path.join(out_dir, analysis_number)
            if not os.path.isdir(run_dir):
                continue
            if any(
                node.layer() is not None
                and self._source_relative_to(node.layer().source(), run_dir) is not None
                for node in group.findLayers()
            ):
                result.setdefault(analysis_number, []).append(group)
        return result

    def _broken_legacy_export_groups(self):
        """移したあと保存されずに閉じたため、無くなった解析番号のフォルダを見ている
        以前の書き出しのグループ {解析番号: ([グループ], archive のキー)}。

        元の解析番号が fol_archive.json の source_run に記録された Named Export が
        あるときだけ対象にする（同じ名前のものを優先、無ければ1件だけのとき）。
        """
        import json as _json
        import re as _re
        out_dir = self._terrain_output_dir()
        by_run = {}
        for archive_name in self._scan_archives():
            try:
                with open(os.path.join(out_dir, self._ARCHIVE_DIR, archive_name, self._ARCHIVE_INFO),
                          "r", encoding="utf-8") as f:
                    run = str(_json.load(f).get("source_run", "") or "")
            except (OSError, ValueError, AttributeError):
                continue
            if run:
                by_run.setdefault(run, []).append(archive_name)
        pattern = _re.compile(r"Forestry Operations Lite - (\d{4}(?:\+\d+)?)$")
        result = {}
        for group in self._project_export_groups():
            if group.customProperty(self._ARCHIVE_GROUP_PROP, ""):
                continue
            match = pattern.fullmatch(group.name())
            if match is None:
                continue
            run = match.group(1)
            run_dir = os.path.normcase(os.path.abspath(os.path.join(out_dir, run)))
            if os.path.isdir(run_dir) and not os.path.isfile(os.path.join(run_dir, self._MOVED_MARK)):
                continue  # まだ書き出していない以前の書き出し（そのまま使える）
            names = by_run.get(run, [])
            chosen = group.name() if group.name() in names else (names[0] if len(names) == 1 else None)
            if chosen is None:
                continue
            pointing = False
            for lnode in group.findLayers():
                lyr = lnode.layer()
                if lyr is None:
                    continue
                path = os.path.normcase(os.path.abspath(str(lyr.source() or "").split("|", 1)[0]))
                try:
                    pointing = os.path.commonpath((path, run_dir)) == run_dir
                except ValueError:
                    pointing = False
                if pointing:
                    break
            if pointing:
                entry = result.setdefault(run, ([], self._archive_key(chosen)))
                entry[0].append(group)
        return result

    def _repair_legacy_export_run(self, analysis_number, groups, key):
        """以前の書き出しのレイヤーを、移し済みの Named Export（archive）へ付け直す。

        フォルダは移さない（もう archive にある）。見つからないレイヤーもスタイルを
        保っているので、参照先だけ切り替える。
        """
        out_dir = self._terrain_output_dir()
        src_abs = os.path.abspath(os.path.join(out_dir, analysis_number))
        src_norm = os.path.normcase(src_abs)
        dst = os.path.join(out_dir, key)
        invalid = []
        changed = 0
        for group in groups:
            for lnode in group.findLayers():
                lyr = lnode.layer()
                if lyr is None:
                    continue
                path, sep, suffix = str(lyr.source() or "").partition("|")
                norm = os.path.normcase(os.path.abspath(path))
                try:
                    if os.path.commonpath((norm, src_norm)) != src_norm:
                        continue
                except ValueError:
                    continue
                new_path = os.path.join(dst, os.path.relpath(os.path.abspath(path), src_abs))
                if not os.path.exists(new_path):
                    invalid.append(lyr.name())
                    continue
                name = lyr.name()
                lyr.setDataSource(new_path + (sep + suffix if sep else ""), name,
                                  lyr.providerType(), False)
                lyr.setName(name)
                changed += 1
                if not lyr.isValid():
                    invalid.append(name)
        if invalid:
            return False, "could not reconnect: " + ", ".join(invalid)
        if not changed:
            return False, "no matching exported layers were found"
        for group in groups:
            group.setCustomProperty(self._ARCHIVE_GROUP_PROP, key)
        QgsProject.instance().setDirty(True)
        return True, ""

    def _reconnect_moved_exports(self):
        """移したあと保存せずに閉じたプロジェクトで、以前の書き出しのグループを
        archive へ付け直す（フォルダは動かさない）。(付け直した名前の一覧, エラーの一覧)"""
        fixed, errors = [], []
        for run, (groups, key) in self._broken_legacy_export_groups().items():
            name = groups[0].name()
            try:
                ok, detail = self._repair_legacy_export_run(run, groups, key)
            except Exception as exc:  # 思わぬエラーでもパネルを止めず、知らせる
                ok, detail = False, f"{type(exc).__name__}: {exc}"
            if ok:
                fixed.append(name)
            else:
                errors.append(f"{name}: {detail}")
        return fixed, errors

    def _notify_legacy_export_migration(self, moved, errors):
        """旧方式の書き出しを Named Export へ移したことを知らせる（保存を促す）。"""
        if not moved and not errors:
            return
        lines = []
        if moved:
            lines.append("Earlier exports in this project were reconnected to Named Exports:\n\n"
                         + "\n".join(f"• {name}" for name in moved)
                         + "\n\nTheir run folders had already been moved to the archive "
                           "folder, so the layers now point there. Save the project to keep "
                           "the new locations.")
        if errors:
            lines.append("These earlier exports could not be reconnected:\n\n"
                         + "\n".join(f"• {error}" for error in errors))
        QtWidgets.QMessageBox.information(self, "Named Exports", "\n\n".join(lines))

    def _remove_legacy_export_groups(self, analysis_number):
        """解析番号を見ている以前の書き出しのグループを、レイヤーごと外す。

        戻り値: 戻すための記録 [(記録, 親, 位置)]。編集中のレイヤーがあれば None（外さない）。
        """
        groups = self._legacy_export_groups().get(analysis_number, [])
        for group in groups:
            for lnode in group.findLayers():
                lyr = lnode.layer()
                if isinstance(lyr, QgsVectorLayer) and lyr.isEditable():
                    return None
        removed = []
        for group in groups:
            parent = group.parent()
            removed.append((self._snapshot_tree_node(group), parent, parent.children().index(group)))
        project = QgsProject.instance()
        for group in groups:
            ids = [n.layerId() for n in group.findLayers()]
            group.parent().removeChildNode(group)
            project.removeMapLayers(ids)
        return removed

    def _restore_legacy_export_groups(self, removed):
        """_remove_legacy_export_groups で外したグループを、元の場所・並び・スタイルで戻す。"""
        invalid = []
        for snap, parent, index in sorted(removed or [], key=lambda r: r[2]):
            self._rebuild_tree_node(snap, parent, index, None, invalid)

    def _snapshot_tree_node(self, node):
        """レイヤーツリーのグループ（中のサブグループ・レイヤーごと）を記録する。"""
        from qgis.core import QgsLayerTreeGroup, QgsMapLayerStyle
        if isinstance(node, QgsLayerTreeGroup):
            return {
                "kind": "group", "name": node.name(),
                "visible": node.itemVisibilityChecked(), "expanded": node.isExpanded(),
                "exclusive": node.isMutuallyExclusive(),
                "props": {k: node.customProperty(k) for k in node.customProperties()},
                "children": [c for c in (self._snapshot_tree_node(ch) for ch in node.children())
                             if c is not None],
            }
        lyr = node.layer() if hasattr(node, "layer") else None
        if lyr is None:
            return None
        style = QgsMapLayerStyle()
        style.readFromLayer(lyr)
        return {
            "kind": "raster" if isinstance(lyr, QgsRasterLayer) else "vector",
            "name": lyr.name(), "provider": lyr.providerType(), "source": lyr.source(),
            "style": style, "visible": node.itemVisibilityChecked(), "expanded": node.isExpanded(),
        }

    def _rebuild_tree_node(self, snap, parent, index, map_source, invalid):
        """_snapshot_tree_node の記録から開き直す。map_source(旧ソース) が新ソース（None なら旧のまま）。"""
        project = QgsProject.instance()
        if snap["kind"] == "group":
            group = parent.insertGroup(index, snap["name"])
            for key, value in snap["props"].items():
                group.setCustomProperty(key, value)
            for child in snap["children"]:
                self._rebuild_tree_node(child, group, len(group.children()), map_source, invalid)
            if snap.get("exclusive"):
                group.setIsMutuallyExclusive(True)
            group.setItemVisibilityChecked(snap["visible"])
            group.setExpanded(snap["expanded"])
            return group
        source = snap["source"]
        if map_source is not None:
            source = map_source(source) or source
        cls = QgsRasterLayer if snap["kind"] == "raster" else QgsVectorLayer
        lyr = cls(source, snap["name"], snap["provider"])
        snap["style"].writeToLayer(lyr)
        lyr.setName(snap["name"])
        if not lyr.isValid():
            invalid.append(snap["name"])
        project.addMapLayer(lyr, False)
        node = parent.insertLayer(index, lyr)
        if node is not None:
            node.setItemVisibilityChecked(snap["visible"])
            node.setExpanded(snap["expanded"])
        return node

    def _scan_archives(self):
        """archive の名前の一覧（作った順）。"""
        import datetime as _dt
        import json as _json

        base = os.path.join(self._terrain_output_dir(), self._ARCHIVE_DIR)
        if not os.path.isdir(base):
            return []
        items = []
        for name in os.listdir(base):
            folder = os.path.join(base, name)
            if not os.path.isdir(folder) or name.startswith("."):
                continue
            created = ""
            try:
                with open(os.path.join(folder, self._ARCHIVE_INFO),
                          "r", encoding="utf-8") as file_obj:
                    created = str(_json.load(file_obj).get("archived_at", ""))
            except (OSError, ValueError):
                pass
            if not created:
                try:
                    created = _dt.datetime.fromtimestamp(
                        os.path.getmtime(folder)).isoformat()
                except OSError:
                    created = ""
            items.append((created, name))
        return [name for _created, name in sorted(items)]

    def _archive_name_problem(self, name):
        """名前が使えなければ理由、使えれば空文字列を返す。"""
        if not name:
            return "Enter a name."
        if any(char in self._INVALID_NAME_CHARS for char in name) or name.endswith("."):
            return ("The name contains characters that cannot be used in a folder name "
                    "(\\ / : * ? \" < > |, or a trailing period).")
        folder = os.path.join(self._terrain_output_dir(), self._ARCHIVE_DIR, name)
        if os.path.exists(folder):
            return "A Named Export with this name already exists. Choose another name."
        return ""

    def _ask_archive_name(self, default, legacy_names=None):
        """書き出す名前（レイヤーグループ名・archive フォルダ名）を尋ねる。"""
        dialog = use_plugin_font(QtWidgets.QDialog(self))
        dialog.setWindowTitle("Export to Project")
        layout = QtWidgets.QVBoxLayout(dialog)
        message = QtWidgets.QLabel(
            "Name this export. Its real QGIS layers remain editable from FOL "
            "under this name:"
        )
        message.setWordWrap(True)
        layout.addWidget(message)
        if legacy_names:
            # 以前の書き出しは外して置き換えるので、前もって知らせる
            legacy_label = QtWidgets.QLabel(
                "This run has an earlier export in the project (" + ", ".join(legacy_names)
                + "). It will be removed from the project and replaced by this export.")
            legacy_label.setWordWrap(True)
            legacy_label.setStyleSheet("color:#b05a00;")
            layout.addWidget(legacy_label)
        edit = QtWidgets.QLineEdit(default)
        edit.selectAll()
        layout.addWidget(edit)
        warning = QtWidgets.QLabel("")
        warning.setStyleSheet("color:#c0392b;")
        warning.setWordWrap(True)
        layout.addWidget(warning)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok
            | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        ok_button = buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)

        def _check(_text=None):
            problem = self._archive_name_problem(edit.text().strip())
            warning.setText(problem)
            ok_button.setEnabled(not problem)

        edit.textChanged.connect(_check)
        _check()
        dialog.setMinimumWidth(420)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return None
        name = edit.text().strip()
        return name if not self._archive_name_problem(name) else None

    def _archive_run(self, analysis_number, name):
        """解析番号フォルダを archive/<name>/ へコピーし、一覧で選択する。

        元のフォルダは、書き出しのレイヤーを作ったあとで消す（_remove_moved_run_folder）。
        """
        import datetime as _dt
        import gc as _gc
        import json as _json
        from qgis.PyQt.QtCore import QCoreApplication as _QCA

        out_dir = self._terrain_output_dir()
        src = os.path.join(out_dir, analysis_number)
        base = os.path.join(out_dir, self._ARCHIVE_DIR)
        dst = os.path.join(base, name)
        if not os.path.isdir(src) or os.path.exists(dst):
            return False
        os.makedirs(base, exist_ok=True)
        # この解析番号を見ている以前の書き出し（0.3.0 / 1.3.0 より前の Export to Project）の
        # グループは、レイヤーごとプロジェクトから外してからコピーする（名前を付けたグループに
        # 置き換わる）。コピーできなかったときは元に戻す。
        removed = self._remove_legacy_export_groups(analysis_number)
        if removed is None:
            QtWidgets.QMessageBox.warning(
                self, "Export to Project",
                f"Could not create the Named Export from {analysis_number} because a layer "
                "of an earlier export of this run is being edited. Stop editing and try again.")
            return False
        # 表示中のプラグイン管理レイヤーを外し、Windows のファイルロックを解放する。
        # 利用者が自分で追加したレイヤーは触らない。
        self._unload_terrain_group(reset_controls=False)
        _gc.collect()
        _QCA.processEvents()
        # 1. レイヤーを外した → 2. ファイルをコピーする（元のフォルダは、書き出しの
        # レイヤーを作ったあとで消す: _remove_moved_run_folder）。コピーは、Windows で
        # ファイルが掴まれていてもできる。
        try:
            shutil.copytree(src, dst)
            error = None
        except (OSError, shutil.Error) as exc:
            error = exc
            shutil.rmtree(dst, ignore_errors=True)
        if error is not None:
            self._restore_legacy_export_groups(removed)
            QtWidgets.QMessageBox.warning(
                self, "Export to Project",
                f"Could not create the Named Export from {analysis_number} because the run "
                f"could not be copied to the archive folder.\n\n{error}")
            self._on_analysis_number_changed(self.cmbAnalysisNumber.currentIndex())
            return False
        try:
            with open(os.path.join(dst, self._ARCHIVE_INFO),
                      "w", encoding="utf-8") as file_obj:
                _json.dump(
                    {
                        "name": name,
                        "source_run": analysis_number,
                        "archived_at": _dt.datetime.now().isoformat(
                            timespec="seconds"),
                    },
                    file_obj,
                    ensure_ascii=False,
                    indent=2,
                )
        except OSError:
            pass
        self._creating_named_export = True
        try:
            self._refresh_analysis_combo(
                select_data=self._archive_key(name))
        finally:
            self._creating_named_export = False
        return True

    def _run_groups_in_project(self):
        """プロジェクトにある Run のグループ（プラグインが表示に使うもの）。"""
        from qgis.PyQt import sip
        groups = []
        try:
            root = QgsProject.instance().layerTreeRoot()
            for child in root.children():
                if (not sip.isdeleted(child) and hasattr(child, "customProperty")
                        and child.customProperty(self._GROUP_PROP) == "1"):
                    groups.append(child)
        except Exception:  # nosec B110
            pass
        return groups

    def _update_close_run_state(self):
        button = getattr(self, "btnCloseRun", None)
        if button is not None:
            key = getattr(self, "_active_analysis_key", None)
            button.setEnabled(bool(key) and self._archive_name(key) is None)

    def _close_run(self):
        """Close Run: 選んでいる解析のレイヤーを片付けて Select Run に戻す（ファイルは残す）。"""
        if self._analysis_worker is not None:
            return
        self._release_run_display()
        self._set_load_status("Run closed. Its files are kept.")

    def _release_run_display(self):
        """解析を選んでいない状態にして、Run のグループを片付ける。"""
        with QSignalBlocker(self.cmbAnalysisNumber):
            self.cmbAnalysisNumber.setCurrentIndex(0)
        # 先に選択を外す（グループを外した後の描き直しで、CS をグループに戻さない）
        self._active_analysis_key = None
        self._unload_terrain_group(reset_controls=True)
        self.btnExport.setToolTip("Select an analysis run to export")
        self._update_analysis_condition_label(None)
        self._update_close_run_state()
        self._clear_analysis_status()

    def _offer_previous_run(self):
        """前に開いていた解析のグループがプロジェクトにあれば、開くか聞く（QLAE と同じ）。

        開く: その解析を選び、表示はプラグインの設定で作り直す（閉じている間に
        メインの地図で変えた不透明度などは戻る。状態を残すのは Named Export）。
        新しく解析を始める: グループを片付ける（ファイルは残る）。
        元の解析フォルダが見つからないときは何もしない。
        """
        if (getattr(self, "_offering_previous_run", False)
                or self._analysis_worker is not None or self._dem_worker is not None):
            return
        held, self._held_run_groups = getattr(self, "_held_run_groups", []), []
        current = self._terrain_layer_group
        leftovers = [g for g in self._run_groups_in_project()
                     if any(g is h for h in held) and g is not current]
        if not leftovers:
            return
        proj = QgsProject.instance()
        saved_run, _ok = proj.readEntry("ForestryOperationsLite", "display_run", "")
        key = str(leftovers[0].customProperty(self._RUN_KEY_PROP, "") or saved_run or "")
        try:
            out_dir = self._terrain_output_dir()
        except Exception:  # nosec B110
            return
        if not key or not os.path.isdir(os.path.join(out_dir, key)):
            return
        import json as _json
        state = {}
        if saved_run == key:
            raw, _ok = proj.readEntry("ForestryOperationsLite", "display_state", "{}")
            try:
                state = {k: int(v) for k, v in dict(_json.loads(raw or "{}")).items()}
            except (TypeError, ValueError):
                state = {}
        self._offering_previous_run = True
        try:
            open_it = self._ask_open_previous_run(key)
        finally:
            self._offering_previous_run = False
        if open_it:
            self._open_previous_run(key, state)
        else:
            self._release_run_display()

    def _hold_previous_run_groups(self):
        """今プロジェクトにある Run のグループ（いま選んでいる解析のもの以外）を、
        _offer_previous_run で開くか聞くまで片付けないよう控える。"""
        current = self._terrain_layer_group
        try:
            if current is not None:
                current.name()
        except RuntimeError:
            current = None
        self._held_run_groups = [g for g in self._run_groups_in_project() if g is not current]

    def _ask_open_previous_run(self, key):
        """「開く」なら True、「新しく解析を始める」（Esc を含む）なら False。"""
        box = QtWidgets.QMessageBox(self)
        use_plugin_font(box)
        box.setIcon(QtWidgets.QMessageBox.Icon.Question)
        box.setWindowTitle("Previous run")
        box.setText(f"The layers of Run {key} are in the project. Open it?")
        open_button = box.addButton("Open", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        new_button = box.addButton(
            "Start a new analysis", QtWidgets.QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(open_button)
        box.setEscapeButton(new_button)
        box.exec()
        return box.clickedButton() is open_button

    def _reapply_run_display(self):
        """同じ QGIS で開き直したとき、残してあった Run の表示をプラグインの設定で作り直す
        （閉じている間にメインの地図で変えた不透明度などは戻す）。"""
        key = getattr(self, "_active_analysis_key", None)
        group = self._terrain_layer_group
        if not key or self._archive_name(key) is not None or group is None:
            return
        try:
            group.name()
        except RuntimeError:  # プロジェクトが変わってグループが無くなった
            return
        self._open_previous_run(key, self._capture_terrain_display_state())

    def _open_previous_run(self, key, state):
        """前の解析を選び直し、表示ボタンの状態をプラグインの設定で作り直す。"""
        self._unload_terrain_group(reset_controls=True)  # 残っていたグループを外す
        index = self.cmbAnalysisNumber.findData(key)
        if index < 0:
            return
        with QSignalBlocker(self.cmbAnalysisNumber):
            self.cmbAnalysisNumber.setCurrentIndex(index)
        self._active_analysis_key = None  # 選び直しとして扱う
        self._on_analysis_number_changed(index)
        self._restore_terrain_display_state(state)
        self._update_close_run_state()
        self._refresh_preview_canvas()

    def _ensure_terrain_group(self, analysis_number: str):
        """グループが None またはC++オブジェクト削除済みであれば再作成する。"""
        try:
            if self._terrain_layer_group is not None:
                self._terrain_layer_group.name()  # 削除済みなら RuntimeError
                return  # 有効
        except RuntimeError:
            self._terrain_layer_group = None
        self._create_terrain_group(analysis_number)

    def _create_terrain_group(self, analysis_number: str):
        """QGIS レイヤパネルに解析グループを作成する（折り畳み状態）"""
        root = QgsProject.instance().layerTreeRoot()
        group = root.insertGroup(0, f"Run {self._run_label(analysis_number)}")
        group.setExpanded(False)
        group.setCustomProperty(self._GROUP_PROP, "1")
        group.setCustomProperty(self._RUN_KEY_PROP, analysis_number)
        self._terrain_layer_group = group
        self._run_layers = {}
        self._populate_run_group(analysis_number)
        return group

    def _populate_run_group(self, analysis_number):
        """解析の結果を全部 Run のグループに入れる（チェックは外しておく）。

        FOL の表示ボタンはチェックを切り替えるだけ。FOL を閉じた後も、
        メインの地図で結果を切り替えられる。Buffer（メモリ上で作るもの）と、
        High Risk Areas の表示用に変換が要るものは、表示したときに入れる。
        """
        if self._archive_name(analysis_number) is not None:
            return
        try:
            folder = os.path.join(self._terrain_output_dir(), analysis_number)
        except Exception:  # nosec B110
            return
        proj = QgsProject.instance()
        group = self._terrain_layer_group
        keys = sorted(self._TERRAIN_PATTERNS,
                      key=lambda k: self._KEY_RANK.get(k, 0), reverse=True)
        self._begin_terrain_project_update("populate_run_group")
        try:
            for key in keys:
                patterns = list(self._TERRAIN_PATTERNS[key])
                if key == "integrated":
                    patterns = [
                        ("integrated_risk_index", "Overall Risk Index", "raster", ".tif"),
                        ("integrated_high_risk_mask", "High Risk Areas", "raster", ".tif"),
                    ]
                for pat in patterns:
                    base_name, label, kind, ext = pat[0], pat[1], pat[2], pat[3]
                    path = os.path.join(folder, f"{base_name}{ext}")
                    if not os.path.isfile(path) or path in self._run_layers:
                        continue
                    lyr = (QgsRasterLayer(path, label) if kind == "raster"
                           else QgsVectorLayer(path, label, "ogr"))
                    if not lyr.isValid():
                        continue
                    try:
                        self._style_terrain_layer(key, base_name, kind, lyr)
                    except Exception:  # nosec B110
                        pass
                    proj.addMapLayer(lyr, False)
                    self._add_result_layer(group, key, lyr)
                    self._run_layers[path] = (lyr.id(), key)
        finally:
            self._end_terrain_project_update("populate_run_group")

    def _style_terrain_layer(self, key, base_name, kind, lyr):
        """表示ボタンのレイヤーの色・不透明度を、今の FOL の設定にする。"""
        opacity = self._opacity_spinbox(key).value() / 100.0
        if kind == "raster":
            if base_name == "hillshade":
                self._apply_hillshade_style(lyr)
            else:
                filter_mode = (
                    self._flow_filter_state(base_name)
                    if key == "flow" else self._filter_state.get(key, "off")
                )
                self._apply_raster_color(lyr, base_name, filter_mode)
            lyr.renderer().setOpacity(opacity)
            lyr.setOpacity(opacity)
        else:
            self._apply_vector_style(lyr, base_name)
            lyr.setOpacity(opacity)

    def _run_layer(self, path):
        """Run のグループに入れてある path のレイヤー（無ければ None）。"""
        entry = getattr(self, "_run_layers", {}).get(path)
        if entry is None or self._editing_named_export:
            return None
        lyr = QgsProject.instance().mapLayer(entry[0])
        if lyr is None or not lyr.isValid():
            self._run_layers.pop(path, None)  # レイヤーパネルで消された
            return None
        return lyr

    def _remove_run_flow_buffers(self):
        """Run の流量の Buffer をグループから外し、メモリ上のファイルを消す。

        Buffer の表示状態（ボタン）はそのまま残す。Named Export の Buffer は
        ファイルなので対象外。
        """
        if self._editing_named_export:
            return
        proj = QgsProject.instance()
        ids = [lid for lid in getattr(self, "_flow_buffer_layer_ids", [])
               if proj.mapLayer(lid) is not None]
        self._flow_buffer_layer_ids = []
        if ids:
            self._begin_terrain_project_update("remove_run_flow_buffers")
            try:
                proj.removeMapLayers(ids)
            finally:
                self._end_terrain_project_update("remove_run_flow_buffers")
        from osgeo import gdal as _gdal
        for mem_path in getattr(self, "_flow_buffer_mem_paths", []):
            _gdal.Unlink(mem_path)
        self._flow_buffer_mem_paths = []

    # 解析のグループの中の小グループ（Run と Named Export で同じ形）
    _SUBGROUP_PROP = "fop_subgroup"
    _SUBGROUPS = {
        # key: (名前, 排他（どれか1つだけ表示）)
        "flow": ("Flow Estimation", True),
        "integrated": ("Overall Risk", True),
        "cs": ("CS", False),
    }
    _LAYER_HOLDER = "layer"  # 流量の1種類ずつのグループ（中に Buffer も入る）

    def _subgroup(self, parent, key, index=None):
        """parent の中の小グループ key。無ければ作る（index の位置、None なら一番下）。"""
        for child in parent.children():
            if (isinstance(child, QgsLayerTreeGroup)
                    and child.customProperty(self._SUBGROUP_PROP) == key):
                return child
        name, exclusive = self._SUBGROUPS[key]
        group = parent.addGroup(name) if index is None else parent.insertGroup(index, name)
        group.setCustomProperty(self._SUBGROUP_PROP, key)
        group.setExpanded(False)
        group.setItemVisibilityChecked(False)
        if exclusive:
            group.setIsMutuallyExclusive(True)
        return group

    def _layer_holder(self, parent, name):
        """流量の1種類のグループ（中のレイヤーと Buffer はチェックしたまま、
        このグループのチェックで出し入れする）。"""
        holder = parent.addGroup(name)
        holder.setCustomProperty(self._SUBGROUP_PROP, self._LAYER_HOLDER)
        holder.setExpanded(False)
        holder.setItemVisibilityChecked(False)
        return holder

    def _add_result_layer(self, top, key, lyr, index=None):
        """解析の結果のレイヤーを top（解析のグループ）の決まった場所に入れる（チェック無し）。"""
        if key in ("flow", "integrated"):
            sub = self._subgroup(top, key, index)
            if key == "flow" and isinstance(lyr, QgsRasterLayer):
                holder = self._layer_holder(sub, lyr.name())
                node = holder.addLayer(lyr)
                if node is not None:
                    node.setItemVisibilityChecked(True)
            else:
                node = sub.addLayer(lyr)
                if node is not None:
                    node.setItemVisibilityChecked(False)
        else:
            node = top.addLayer(lyr) if index is None else top.insertLayer(index, lyr)
            if node is not None:
                node.setItemVisibilityChecked(False)
        if node is not None:
            node.setExpanded(False)
        return node

    def _set_tree_layer_visible(self, node, visible, top):
        """解析のグループの中のレイヤーを出す・消す（チェックだけ）。

        出すとき: レイヤーから top（解析のグループ）まで、親のチェックを全部付ける
        （レイヤーパネルで外されていても FOL の表示に戻す）。
        消すとき: 親の小グループは、中に出ているものが無ければ外す（top は触らない）。
        流量の1種類ずつのグループでは、そのグループのチェックで出し入れする。
        """
        if node is None:
            return
        parent = node.parent()
        holder = (parent if isinstance(parent, QgsLayerTreeGroup) and parent is not top
                  and parent.customProperty(self._SUBGROUP_PROP) == self._LAYER_HOLDER
                  else None)
        if holder is not None:
            layers = [ch for ch in holder.children() if not isinstance(ch, QgsLayerTreeGroup)]
            if layers and layers[0] is not node:
                node.setItemVisibilityChecked(bool(visible))  # Buffer: 自分だけ
                return
            node.setItemVisibilityChecked(True)
            target = holder
        else:
            target = node
        target.setItemVisibilityChecked(bool(visible))
        current = target.parent()
        while isinstance(current, QgsLayerTreeGroup):
            if visible:
                current.setItemVisibilityChecked(True)
            elif current is not top:
                current.setItemVisibilityChecked(
                    any(ch.itemVisibilityChecked() for ch in current.children()))
            if current is top:
                break
            current = current.parent()

    def _expand_run_group_in_panel(self):
        """レイヤーパネルで Run のグループと、中の小グループ（Flow Estimation・
        Overall Risk・CS）を開く。FOL が後ろに回った・最小化・閉じたときに呼ぶ。
        流量の1種類ずつのグループは開かない（中は同じ名前のレイヤーと Buffer だけ）。"""
        group = self._terrain_layer_group
        if group is None or self._editing_named_export:
            return
        try:
            if group.customProperty(self._GROUP_PROP) != "1":
                return
            group.setExpanded(True)
            for child in group.children():
                if (isinstance(child, QgsLayerTreeGroup)
                        and child.customProperty(self._SUBGROUP_PROP) in self._SUBGROUPS):
                    child.setExpanded(True)
        except RuntimeError:  # プロジェクトが変わってグループが無くなった
            pass

    def _run_layer_node(self, layer_id):
        try:
            return QgsProject.instance().layerTreeRoot().findLayer(layer_id)
        except RuntimeError:
            return None

    def _set_run_layer_checked(self, layer_id, checked):
        node = self._run_layer_node(layer_id)
        if node is not None:
            self._set_tree_layer_visible(node, checked, self._terrain_layer_group)

    def _hide_run_layer(self, layer_id):
        """Run のグループのレイヤーなら、チェックを外して True（外さない）。"""
        if self._editing_named_export:
            return False
        if not any(lid == layer_id for lid, _k in getattr(self, "_run_layers", {}).values()):
            return False
        if QgsProject.instance().mapLayer(layer_id) is None:
            return False
        self._set_run_layer_checked(layer_id, False)
        return True

    def _capture_terrain_display_state(self):
        """現在表示中の地形レイヤ状態を、解析切替後に復元できる形で保持する。"""
        return {
            key: self._terrain_cycle_state.get(key, -1)
            for key in self._BTN_LABELS
            if self._terrain_cycle_state.get(key, -1) >= 0
        }

    def _restore_terrain_display_state(self, state):
        """保存済みの地形レイヤ表示状態を現在の解析番号へ再適用する。"""
        analysis_number = self.cmbAnalysisNumber.currentData()
        if not analysis_number:
            return
        for key in self._BTN_LABELS:
            desired_state = state.get(key, -1)
            if desired_state < 0:
                continue
            # _cycle_terrain_layer() は現在 state から次状態へ進めるため、
            # 目標の1つ手前を仕込んでから1回進めて復元する。
            self._terrain_cycle_state[key] = desired_state - 1
            self._cycle_terrain_layer(key)

    def _unload_terrain_group(self, reset_controls=True):
        """プラグイン管理グループをカスタムプロパティで検索して削除する。
        Python参照（_terrain_layer_group）が stale でも確実に除去できる。"""
        from qgis.PyQt import sip
        layer_ids = []
        try:
            root = QgsProject.instance().layerTreeRoot()
            if not sip.isdeleted(root):
                for child in list(root.children()):
                    if sip.isdeleted(child):
                        continue
                    if (hasattr(child, "customProperty") and
                            child.customProperty(self._GROUP_PROP) == "1"):
                        if any(child is g for g in getattr(self, "_held_run_groups", ())):
                            continue  # 開くか聞くまで残す
                        try:
                            layer_ids += [
                                n.layerId() for n in child.findLayers()
                            ]
                            root.removeChildNode(child)
                        except Exception:  # nosec B110
                            pass
        except Exception:  # nosec B110
            pass
        self._terrain_layer_group = None
        self._run_layers = {}
        self._editing_named_export = False
        self._named_export_key = None
        self._named_export_layers = {}
        # 解析の CS Map / CS Valley も閉じる（フォルダを消す・移す前に呼ばれる）
        self._release_cs_map_layers(force=True)
        proj = QgsProject.instance()
        # まとめて1回で外す（1つずつだと、そのたびに Layer Settings の一覧と
        # プレビューを直すので、レイヤーの多いプロジェクトで重い）
        try:
            proj.removeMapLayers([lid for lid in layer_ids if proj.mapLayer(lid)])
        except Exception:  # nosec B110
            pass
        self._loaded_terrain_layers = {}
        self._loaded_terrain_basenames = {}
        self._flow_buffer_layer_ids = []
        self._cs_group_layer_ids = {}  # グループと一緒に外れた
        try:
            from osgeo import gdal as _gdal
            for _mp in self._flow_buffer_mem_paths:
                _gdal.Unlink(_mp)
        except Exception:  # nosec B110
            pass
        self._flow_buffer_mem_paths = []
        if reset_controls:
            self._reset_load_buttons()
        try:
            self._refresh_preview_canvas()
        except Exception:  # nosec B110
            pass
        if self.iface is not None:
            try:
                self.iface.mapCanvas().refresh()
            except Exception:  # nosec B110
                pass

    def _on_project_cleared(self):
        """プロジェクトクリア時: QGISが既にレイヤを削除済みなので参照だけリセット"""
        # 解析中にプロジェクトが切り替わった（閉じた・新規・開いた）ときは、
        # ユーザーが中止を望んだものとして扱う。計算を止め、途中のデータは
        # 残さない（片付けは _on_analysis_done）。
        worker = self._analysis_worker
        if worker is not None and worker.isRunning() and self._analysis_ctx is not None:
            self._analysis_ctx["project_changed"] = True
            worker.cancel()
            self.btnStopAnalysis.setEnabled(False)
            self.lblAnalysisStatus.setText("Cancelling (the project was changed)…")
        # DEM の取得中も同じく中止として扱い、取得したファイルは残さない
        # （保存先が前のプロジェクトのフォルダのため）。
        if self._dem_worker is not None and self._dem_job_ctx is not None:
            self._dem_job_ctx["project_changed"] = True
            self._cancel_dem_job()
        # 書き出し（CS Map / VS）の途中も同じく中止として扱う
        for _ctx in self._side_jobs.values():
            _ctx["project_changed"] = True
            _ctx["worker"].cancel()
        self._terrain_layer_group = None
        self._run_layers = {}
        self._editing_named_export = False
        self._named_export_key = None
        self._named_export_layers = {}
        self._active_analysis_key = None
        self._loaded_terrain_layers = {}
        self._orig_base_opacity.clear()
        # CS Map / CS Valley は前のプロジェクトの解析のもの。ファイルを閉じ、
        # 選択肢は作り直す（開く途中なら読み込み後に）
        self._release_cs_map_layers(force=True)
        QTimer.singleShot(0, self._refresh_layer_combos)
        self._reset_load_buttons()
        self._clear_dem_selection(clear_dsm=True)
        self._vs_fetch_bbox = None
        self._vs_las_paths = []
        self._vs_las_urls = {}
        try:
            self._refresh_preview_canvas()
        except Exception:  # nosec B110
            pass
        # 出力先はプロジェクトのフォルダで決まるので、出力先の表示と解析番号の
        # 一覧を今の保存先に合わせる（新規プロジェクトで前のフォルダが表示された
        # ままにならないように）。前のプロジェクトで選んでいた番号は持ち越さない。
        # プロジェクトを開く場合はこのあと _on_project_read で合わせ直すので、
        # 途中の仮の保存先で DEM キャッシュを消さないよう掃除はしない。
        self._update_out_dir_label()
        with QSignalBlocker(self.cmbAnalysisNumber):
            self.cmbAnalysisNumber.setCurrentIndex(0)
        self._refresh_analysis_combo(select_latest=False, gc_cache=False)

    def _on_analysis_combo_changed(self, index):
        """コンボの操作で選択が変わったとき（プログラムからの変更は通知を止めている）。

        直後に activated が届くので、何から切り替えたかを控えておく。
        """
        key = self.cmbAnalysisNumber.itemData(index)
        previous = getattr(self, "_active_analysis_key", None)
        self._on_analysis_number_changed(index)
        # 読み込みの確認で「いいえ」なら、選択は前の解析に戻っている
        self._analysis_combo_change = (
            previous, self.cmbAnalysisNumber.currentData() == key)
        if self.cmbAnalysisNumber.currentData() != previous:
            self._clear_analysis_status()

    def _clear_analysis_status(self):
        """前の解析の完了・失敗の文を消す（別の解析に切り替えた後まで残さない）。"""
        if self._analysis_worker is not None:
            return  # 解析中の進み具合は消さない
        self.lblAnalysisStatus.clear()
        self.lblAnalysisStatus.setVisible(False)

    def _on_analysis_combo_activated(self, index):
        """利用者がコンボで選んだとき（選び直しを含む）: その解析の範囲を見せる。

        同じNamed Exportを再選択した場合も、削除済みなら再読込を確認する。
        """
        del index
        previous, switched = self._analysis_combo_change or (None, True)
        self._analysis_combo_change = None
        key = self.cmbAnalysisNumber.currentData()
        if (self._archive_name(key) is not None
                and not getattr(self, "_creating_named_export", False)
                and self._named_export_group(key) is None):
            self._on_analysis_number_changed(
                self.cmbAnalysisNumber.currentIndex())
            if self._named_export_group(key) is None:
                return  # 読み込まなかった
        if switched and key and key == getattr(self, "_active_analysis_key", None):
            self._zoom_preview_to_selected_analysis(key, previous)

    def _zoom_preview_to_selected_analysis(self, key, previous):
        """プレビューを解析 key の範囲の全体に合わせる（本体地図は動かさない）。

        切り替える前の解析 previous とほぼ同じ範囲なら、見比べられるように今の
        位置を保つ。選び直し（previous が None か key と同じ）なら必ず合わせる。
        """
        if self.preview_canvas is None:
            return
        ext = self._get_analysis_extent(key)
        if ext is None or ext.isEmpty():
            return
        if previous and previous != key and self.preview_canvas.extent().intersects(ext):
            before = self._get_analysis_extent(previous)
            if before is not None and self._is_similar_extent(before, ext):
                return
        self.preview_canvas.setExtent(ext)
        self.preview_canvas.refresh()

    @staticmethod
    def _is_similar_extent(a, b, tolerance=0.05):
        """四辺のずれがどれも、大きい方の幅・高さの tolerance 以内か。"""
        dx = max(a.width(), b.width()) * tolerance
        dy = max(a.height(), b.height()) * tolerance
        return (abs(a.xMinimum() - b.xMinimum()) <= dx
                and abs(a.xMaximum() - b.xMaximum()) <= dx
                and abs(a.yMinimum() - b.yMinimum()) <= dy
                and abs(a.yMaximum() - b.yMaximum()) <= dy)

    def _run_display_snapshot_data(self):
        """解析番号を見ているときの表示の設定（Named Export へ切り替える前に控える）。"""
        return {
            "filter_wetland": self._filter_state.get("wetland", "off"),
            "filter_flow": self._filter_state.get("flow", "off"),
            "filter_tc": getattr(self, "_filter_state_tc", "off"),
            "buffer_flow": self._flow_buffer_state,
            "buffer_tc": self._flow_buffer_state_tc,
            "cycle_state": self._capture_terrain_display_state(),
            "opacity": {key: self._opacity_spinbox(key).value() for key in self._BTN_LABELS},
        }

    def _apply_display_controls(self, data):
        """表示の設定（Filter・Buffer・不透明度）をボタンに戻し、表示するファイルの状態を返す。"""
        data = data or {}
        for key in ("wetland", "flow"):
            value = data.get(f"filter_{key}")
            if value in ("off", "low", "mid"):
                self._filter_state[key] = value
        if data.get("filter_tc") in ("off", "low", "mid"):
            self._filter_state_tc = data["filter_tc"]
        if data.get("buffer_flow") in ("off", "weak", "strong"):
            self._flow_buffer_state = data["buffer_flow"]
        if data.get("buffer_tc") in ("off", "weak", "strong"):
            self._flow_buffer_state_tc = data["buffer_tc"]
        for key, value in (data.get("opacity") or {}).items():
            if key in self._BTN_LABELS:
                spin = self._opacity_spinbox(key)
                with QSignalBlocker(spin):
                    spin.setValue(int(value))
        self.btnFilterWetland.setText(self._filter_state.get("wetland", "off"))
        self._sync_flow_aux_controls()
        state = {}
        for key, value in (data.get("cycle_state") or {}).items():
            try:
                if key in self._BTN_LABELS and int(value) >= 0:
                    state[key] = int(value)
            except (TypeError, ValueError):
                continue
        return state

    def _on_analysis_number_changed(self, _index):
        """解析RunまたはNamed Exportへ表示・編集対象を切り替える。"""
        analysis_number = self.cmbAnalysisNumber.currentData()
        export_name = self._archive_name(analysis_number)
        group = None
        if (export_name is not None
                and not getattr(self, "_creating_named_export", False)):
            group = self._named_export_group(analysis_number)
            if group is None and not self._confirm_named_export_load(export_name):
                previous = getattr(self, "_active_analysis_key", None)
                with QSignalBlocker(self.cmbAnalysisNumber):
                    previous_index = self.cmbAnalysisNumber.findData(previous)
                    self.cmbAnalysisNumber.setCurrentIndex(
                        previous_index if previous_index >= 0 else 0)
                return

        if analysis_number:
            # 解析（Run・Named Export）を見ているので取得範囲の網目は隠す
            self._set_coverage_suppressed(True)

        # Named Export は自分の設定だけで見せ、解析番号の設定を引き継がない・引き継がせない。
        # 解析番号から Named Export へ移る前に、解析番号の設定を控えておく。
        previous = getattr(self, "_active_analysis_key", None)
        previous_named = self._archive_name(previous) is not None
        display_state = self._capture_terrain_display_state()
        if previous and not previous_named and export_name is not None:
            self._run_display_snapshot = self._run_display_snapshot_data()
        self._unload_terrain_group(reset_controls=False)
        if export_name is not None:
            if getattr(self, "_creating_named_export", False):
                self._reset_load_buttons()
                return
            if group is None:
                group = self._export_run_group(
                    analysis_number, export_name, write_styles=False)
            if group is not None:
                self._bind_named_export_group(analysis_number, group)
            else:
                self._reset_load_buttons()
                self._active_analysis_key = None
                QtWidgets.QMessageBox.warning(
                    self,
                    "Load Named Export",
                    f"Could not load '{export_name}' into Layers.",
                )
        elif analysis_number:
            self.btnExport.setEnabled(True)
            self.btnExport.setToolTip(
                "Move this run to a named export and add it to the project")
            if previous_named:
                # Named Export から戻った: Named Export を選ぶ前の解析番号の設定に戻す。
                # Named Export のボタンのオン・オフを残さないよう、いったん全部切る
                self._reset_load_buttons()
                display_state = self._apply_display_controls(
                    getattr(self, "_run_display_snapshot", None))
            self._create_terrain_group(analysis_number)
            self._restore_terrain_display_state(display_state)
            self._active_analysis_key = analysis_number
        else:
            self.btnExport.setEnabled(True)
            self.btnExport.setToolTip("Select an analysis run to export")
            self._reset_load_buttons()
            self._active_analysis_key = None
        self._update_analysis_condition_label(analysis_number)
        self._update_close_run_state()
        # ロック中は新しい解析範囲へ更新し、現在の表示が範囲外なら移動
        if self._map_locked:
            new_ext = self._get_analysis_extent()
            self._lock_analysis_extent = new_ext
            if new_ext is not None and self.preview_canvas is not None:
                if not self.preview_canvas.extent().intersects(new_ext):
                    self.preview_canvas.setExtent(new_ext)
                    self.preview_canvas.refresh()

    def _update_analysis_condition_label(self, analysis_number):
        self._update_preview_title()  # 解析の選択が変わったときに必ず通る
        lbl = getattr(self, "lblAnalysisCondition", None)
        if lbl is None:
            return
        lbl.setToolTip("")
        if not analysis_number:
            lbl.setText("Select a run to view conditions")
            return
        out_dir = self._terrain_output_dir()
        params_path = os.path.join(out_dir, analysis_number, "params.json")
        if not os.path.exists(params_path):
            lbl.setText("No condition data (legacy run)")
            return
        try:
            import json as _json
            with open(params_path, "r", encoding="utf-8") as f:
                p = _json.load(f)
        except Exception:
            lbl.setText("Error reading condition file")
            return
        parts = []
        analyses = p.get("analyses", [])
        if "stability" in analyses:
            parts.append((
                "Stability",
                f"φ{p.get('phi_deg','-')}° · "
                f"C={p.get('c_kpa','-')}kPa · "
                f"z={p.get('z_m','-')}m · "
                f"m={p.get('m_sat','-')} · "
                f"FS≤{p.get('fs_thresh','-')}"))
        if "valley" in analyses:
            _flow_method_label = {
                "mfd": "MFD",
                "dinf": "D∞",
                "d8": "D8",
            }.get(str(p.get("flow_method", "d8")).lower(), "D8")
            parts.append((
                "Valley",
                f"{_flow_method_label} · "
                f"TWI≥{p.get('twi_thresh','-')} · "
                f"min area {p.get('min_area','-')} m²"))
        if "flow" in analyses:
            parts.append((
                "Flow",
                f"{p.get('duration_h','-')}h · "
                f"{p.get('rainfall_mmh','-')}mm/h · "
                f"total {p.get('total_mm','-')}mm"))
            applied = p.get("flow_coefficients")
            if not isinstance(applied, dict) or applied.get("mode") not in ("manual", "dsm", "mixed"):
                parts.append(("DSM usage", "not recorded (legacy run)"))
            else:
                dsm_info = applied.get("dsm", {})
                if applied["mode"] == "manual":
                    reason = {
                        "not_selected": "no DSM",
                        "no_valid_cells": "DSM has no valid coverage",
                        "unavailable": "DSM unavailable",
                    }.get(dsm_info.get("status"), "no valid DSM")
                    dsm_row = ("DSM usage", f"manual coefficients ({reason})")
                else:
                    coverage = applied["dsm_coverage"] * 100
                    dsm_row = ("DSM auto",
                               f"{coverage:.1f}% / Manual fallback: {100 - coverage:.1f}%")
                if applied["fallback_cells"]:
                    fallback = applied["fallback"]
                    prefix = "Manual" if applied["mode"] == "manual" else "Fallback"
                    parts.append((prefix, f"C={fallback['runoff_coef']:g} · "
                                          f"velocity coef.={fallback['velocity_coef']:g}"))
                parts.append(dsm_row)  # DSM の行は一番下
                lbl.setToolTip(
                    f"DSM: {dsm_info.get('path') or 'Not used'}\n"
                    f"Model: {applied.get('model_version', '-')}\n"
                    f"DSM cells: {applied['dsm_valid_cells']} / {applied['dem_valid_cells']}")
        if not parts:
            lbl.setText("No conditions")
            return
        # 項目名・コロン・内容の列に分けて、コロンと内容の書き出しをそろえる
        # （内容は長ければ列の中で折り返す）
        import html as _html
        rows = "".join(
            f"<tr><td style='white-space:nowrap;'>{_html.escape(name)}</td>"
            f"<td style='padding:0 4px;'>:</td>"
            f"<td>{_html.escape(detail)}</td></tr>"
            for name, detail in parts)
        lbl.setText(f"<table cellspacing='0' cellpadding='0'>{rows}</table>")

    def _load_dem_info(self):
        path = self._dem_path
        if not path:
            self.lblDemInfo.setText("Not set")
            self.btnBrowseDem.setText("Browse")
            self._update_cs_products_state()
            return
        try:
            from .terrain.dem_loader import DEMLoader
            loader = DEMLoader()
            loader.open_metadata(path)
            self.lblDemInfo.setText(loader.info_text())
            self._terrain_loader = loader
        except Exception as e:
            self.lblDemInfo.setText(f"Error: {e}")
            self._terrain_loader = None
        self._partial_outside_warned = False
        self.btnBrowseDem.setText("Clear")
        self._update_resample_indicator()
        self._update_cs_products_state()

    def _on_browse_dsm(self):
        if self._dsm_loading:
            # 取得中は Cancel ボタン: ワーカーを止める
            self._cancel_dem_job()
            return
        if self._dsm_path:
            # 設定を解除し、範囲もいったん隠す。
            self._dsm_path = ""
            self._dsm_loader = None
            self._vs_dsm_codes = []
            self._vs_las_paths = []
            self._vs_las_urls = {}
            self.txtDsmPath.clear()
            self.txtDsmPath.setToolTip("")
            self.lblDsmInfo.setText("Not set")
            self.lblDsmInfo.setToolTip("")
            self.btnBrowseDsm.setText("Browse")
            self._update_flow_coef_state()
            self._reset_vs_export_state()
            self._update_vs_export_buttons()
            self._set_coverage_suppressed(True)
            return
        dlg = DemBrowserDialog(self.preview_canvas, "", self, mode="dsm")
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            path = dlg.selected_path()
            self._reset_vs_export_state()
            _orig_labels = {
                DemBrowserDialog.VS_LP_GROUND_SENTINEL: ("VS LP → DSM (0.5m)", "LP/Original (2021中西部・2025) or LP/Ground all-return (others)"),
            }
            if path in _orig_labels:
                txt, tip = _orig_labels[path]
                self._dsm_path = path
                self.txtDsmPath.setText(txt)
                self.txtDsmPath.setToolTip(
                    f"Virtual Shizuoka LP → DSM — {tip}"
                )
                self.btnBrowseDsm.setText("Clear")
                self._load_vs_lp_ground()
            elif path in DemBrowserDialog.REMOTE_DSM_SENTINELS:
                # 海外の公開 DSM（DEM があれば DEM の範囲、無ければキャンバス範囲でワーカー取得）
                self._dsm_path = path
                self.txtDsmPath.setText(DemBrowserDialog.REMOTE_SHORT_NAMES[path])
                self.txtDsmPath.setToolTip("Auto-fetch within the DEM extent")
                self.btnBrowseDsm.setText("Clear")
                self._load_remote_raster(path, target="dsm")
            elif path:
                self._dsm_path = path
                self.txtDsmPath.setText(os.path.basename(path))
                self.txtDsmPath.setToolTip(path)
                self._load_dsm_info()

    def _load_dsm_info(self):
        path = self._dsm_path
        if not path:
            self.lblDsmInfo.setText("Not set")
            self.lblDsmInfo.setToolTip("")
            self._dsm_loader = None
            self.btnBrowseDsm.setText("Browse")
            self._update_flow_coef_state()
            return
        try:
            from .terrain.dem_loader import DEMLoader
            loader = DEMLoader()
            loader.open_metadata(path)
            self.lblDsmInfo.setText(loader.info_text())
            self._dsm_loader = loader
        except Exception as e:
            self.lblDsmInfo.setText(f"Error: {e}")
            self._dsm_loader = None
        self._vs_dsm_codes = []  # 非 VS ソース: コードなし
        self.btnBrowseDsm.setText("Clear")
        self._update_flow_coef_state()
        self._update_vs_export_buttons()

    def _update_flow_coef_state(self):
        """Keep manual coefficients editable as the fallback for DSM gaps."""
        has_dsm = bool(self._dsm_path)
        self._lbl_runoff_coef.setText("Fallback runoff coef. C" if has_dsm else "Runoff coef. C")
        self._lbl_vel_coef.setText("Fallback flow velocity coef." if has_dsm else "Flow velocity coef.")
        from .terrain import analysis as _ta
        k = _ta.FLOW_CANOPY_COEFFICIENTS
        for w, tooltip, bare, forest in (
            (self.spinRunoff, "Runoff coefficient C", k["c_bare"], k["c_forest"]),
            (self.spinVelocityCoef,
             "Flow velocity coef. [m/s]: velocity = coef. x tan(slope)^0.5",
             k["v_bare"], k["v_forest"]),
        ):
            w.setEnabled(True)
            w.setToolTip(
                "Used for missing DSM cells. Valid DSM cells take it from canopy height\n"
                f"(DSM - DEM): {k['cs_bare']:g} m or lower {bare:g} (bare ground), "
                f"{k['cs_forest']:g} m or higher {forest:g} (forest),\n"
                "in a straight line between. Canopy height does not tell the ground:\n"
                "a road under trees is taken as forest."
                if has_dsm else tooltip)
            hint_label, manual_hint = self._flow_coef_hints[w]
            hint_label.setText("DSM gaps only. " + manual_hint if has_dsm else manual_hint)

    def _update_resample_indicator(self):
        """terrain_loader の解像度に応じて Resample インジケーターを更新する。"""
        loader = getattr(self, "_terrain_loader", None)
        if loader is not None and getattr(loader, "cell_size", None) is not None \
                and loader.cell_size < _RESAMPLE_THRESHOLD:
            self.lblResample.setText(
                f"Resample → {_RESAMPLE_TARGET}m"
            )
            self.lblResample.setVisible(True)
        else:
            self.lblResample.setVisible(False)

    # ── VS Export / WODMI 連携 ──────────────────────────────────────────────

    def _reset_vs_export_state(self):
        """DEM/DSM 変更時に export 状態をリセットする。"""
        self._vs_export_dir = ""
        self._vs_export_sig = None
        self._vs_export_incomplete = False

    def _export_las_names(self):
        """ZIP が参照する LAS のファイル名（LAS を持つのは VS だけ）。"""
        if self._dem_path != DemBrowserDialog.VS_LP_GRID_SENTINEL:
            return ()
        return tuple(sorted(os.path.basename(p) for p in getattr(self, "_vs_las_paths", [])
                            if os.path.isfile(p)))

    def _adopt_recorded_export(self):
        """前に今の DTM/DSM から書き出した ZIP が残っていれば、書き出し済みにする
        （プロジェクトを開き直した後も、同じ ZIP をもう一つ作らないように）。"""
        from .export_record import find_recorded
        sig = self._current_export_sig()
        try:
            path = find_recorded(os.path.join(self._terrain_output_dir(), "zip"), *sig)
        except OSError:
            return
        if path:
            self._vs_export_dir = path
            self._vs_export_sig = sig
            self._vs_export_incomplete = False

    def _record_export(self, ortho_missing=0):
        from .export_record import save
        try:
            save(self._vs_export_dir, *self._vs_export_sig, ortho_missing=ortho_missing)
        except OSError:  # nosec B110  記録できなくても ZIP は使える（次に中身で照合する）
            pass

    def _current_export_sig(self):
        """書き出しの条件 = 今の DTM / DSM のファイルと、参照する LAS。"""
        dtm = getattr(self, "_terrain_loader", None)
        dsm = getattr(self, "_dsm_loader", None)
        dtm_path = getattr(dtm, "path", None) if dtm is not None else None
        dsm_path = getattr(dsm, "path", None) if dsm is not None else None
        return (dtm_path or None,
                dsm_path if dsm_path and os.path.isfile(dsm_path) else None,
                self._export_las_names())

    def _canvas_outside_loader(self, loader):
        """現在のキャンバス範囲が loader の地理的範囲外を含む場合 True を返す。"""
        if loader is None or loader.gt is None or loader.crs_wkt is None:
            return False
        gt = loader.gt
        if loader.data is not None:
            rows, cols = loader.data.shape
        elif getattr(loader, "_ds", None) is not None:
            cols = loader._ds.RasterXSize
            rows = loader._ds.RasterYSize
        else:
            return False
        # loader の地理的範囲（loader CRS 座標系）
        xmin = gt[0]
        xmax = gt[0] + cols * gt[1]
        ymax = gt[3]
        ymin = gt[3] + rows * gt[5]  # gt[5] は負
        if xmin > xmax:
            xmin, xmax = xmax, xmin
        if ymin > ymax:
            ymin, ymax = ymax, ymin
        if self.preview_canvas is None:
            return False
        canvas_ext = self.preview_canvas.extent()
        canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
        from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsProject
        loader_crs = QgsCoordinateReferenceSystem()
        loader_crs.createFromWkt(loader.crs_wkt)
        if loader_crs.isValid() and canvas_crs.isValid() and canvas_crs != loader_crs:
            xform = QgsCoordinateTransform(canvas_crs, loader_crs, QgsProject.instance())
            canvas_ext = xform.transformBoundingBox(canvas_ext)
        tol = abs(gt[1]) * 2  # 2ピクセル分の余裕（浮動小数点誤差対策）
        return (canvas_ext.xMinimum() < xmin - tol or
                canvas_ext.xMaximum() > xmax + tol or
                canvas_ext.yMinimum() < ymin - tol or
                canvas_ext.yMaximum() > ymax + tol)

    def _update_vs_export_buttons(self):
        """Export・Open in WODMI ボタンの有効/無効を状態に応じて更新する。

        状態遷移:
          初期/条件が揃わない  → 全off
          書き出せる DEM セット → Export on / Open off / Cancel off（DSM は任意）
          エクスポート処理中    → Export off / Open off / Cancel on
          エクスポート完了      → Export off / Open on / Cancel off
                                  （Open を押しても変わらない。DTM/DSM のファイルが
                                   変わるか ZIP が消えたら、書き出し前に戻る。
                                   Ortho が欠けた ZIP のときは Export も on）
        """
        import qgis.utils
        has_wodmi = any("webodm_importer" in k for k in qgis.utils.plugins)

        # WODMIプラグインがない場合はすべて無効
        if not has_wodmi:
            self.btnVsExport.setEnabled(False)
            self.btnVsExport.setToolTip("webodm_importer plugin is not installed")
            self.btnOpenWodmi.setEnabled(False)
            self.btnOpenWodmi.setToolTip("webodm_importer plugin is not installed")
            self.btnVsCancel.setEnabled(False)
            self.lblVsExportStatus.setText("—")
            return

        _dem = getattr(self, "_terrain_loader", None)
        has_dem = bool(_dem and getattr(_dem, "path", None) and os.path.isfile(_dem.path))
        # Export は自動取得系DEMソースのみ対応（DSMは任意、Orthoはソース依存）。
        # 対応ソース一覧は _EXPORTABLE_DEM_SENTINELS / _on_show_export_sources 参照。
        is_exportable_source = self._dem_path in self._EXPORTABLE_DEM_SENTINELS
        # DSM はどのソースも任意（海外ソースは DEM と組の DSM を自動で取るので普段は入る）
        can_export = is_exportable_source and has_dem
        # 書き出した ZIP が残っていて、書き出したときから DTM/DSM が変わっていない

        def _has_export():
            return bool(self._vs_export_dir and os.path.isfile(self._vs_export_dir)
                        and self._vs_export_sig == self._current_export_sig())

        has_export = _has_export()
        if (not has_export and can_export and not self._vs_exporting
                and getattr(self, "_dem_worker", None) is None):
            self._adopt_recorded_export()
            has_export = _has_export()

        if getattr(self, "_dem_worker", None) is not None and not self._vs_exporting:
            # DEM をワーカーで取得中: 終わるまで書き出し・送信は使わない
            # （終わったら _on_dem_job_done から呼び直す）
            self.btnVsExport.setEnabled(False)
            self.btnOpenWodmi.setEnabled(False)
            self.btnVsCancel.setEnabled(False)
            return

        if self._vs_exporting:
            # 処理中: Cancel のみ on
            self.btnVsExport.setEnabled(False)
            self.btnOpenWodmi.setEnabled(False)
            self.btnVsCancel.setEnabled(True)

        elif has_export:
            # 書き出し済み: 条件（DTM/DSM）が変わるまで Export は止め、Open in WODMI は
            # 何度でも押せる。ZIP が消えたら書き出し前に戻る。
            self.btnVsExport.setEnabled(self._vs_export_incomplete and can_export)
            self.btnVsExport.setToolTip(
                "Some orthophoto tiles are missing from the exported ZIP.\n"
                "Export again to retry them in a new ZIP."
                if self._vs_export_incomplete else
                "Already exported for the current DTM/DSM.\n"
                "Change the DEM or DSM, or delete the ZIP, to export again.")
            self.btnOpenWodmi.setEnabled(True)
            self.btnOpenWodmi.setToolTip("Open webodm_importer with exported ZIP")
            self.btnVsCancel.setEnabled(False)
            self.lblVsExportStatus.setText(os.path.basename(self._vs_export_dir))
            self.lblVsExportStatus.setToolTip(self._vs_export_dir)

        elif can_export:
            # 書き出せる DEM がセット済み: Export が使える（DSM は任意）
            self.btnVsExport.setEnabled(True)
            if self._dem_path == DemBrowserDialog.VS_LP_GRID_SENTINEL:
                self.btnVsExport.setToolTip(
                    "Exports Virtual Shizuoka LP/Grid (DTM) to a WODMI ZIP.\n"
                    "DSM (LAS) is included as well if loaded."
                )
            else:
                self.btnVsExport.setToolTip(
                    "Exports the DTM, the DSM (if set) and an orthophoto to a WODMI ZIP,\n"
                    "with DATA_SOURCES.txt (acquisition dates, sources, licences)."
                )
            self.btnOpenWodmi.setEnabled(False)
            self.btnOpenWodmi.setToolTip("Export first to enable")
            self.btnVsCancel.setEnabled(False)
            self.lblVsExportStatus.setText("Ready")

        else:
            # VS ソース未設定 / terrain 未設定: 全 off
            self.btnVsExport.setEnabled(False)
            self.btnVsExport.setToolTip(
                "Available once a supported DEM source is selected\n"
                "(Virtual Shizuoka LP/Grid, AHN4 DTM, IGN LiDAR HD MNT, LINZ DEM)"
            )
            self.btnOpenWodmi.setEnabled(False)
            self.btnOpenWodmi.setToolTip("Export first to enable")
            self.btnVsCancel.setEnabled(False)
            self.lblVsExportStatus.setText("—")

    # これより粗い DEM（5m・10m 級）では CS Map / CS Valley を作らない
    _CS_PRODUCTS_MAX_CELL_M = 4.5

    def _cs_products_allowed(self):
        """CS Map / CS Valley を作れる細かさの DEM か（元の DEM で判断する）。"""
        S = DemBrowserDialog
        coarse = {S.GSI_DEM5A_SENTINEL, S.GSI_DEM10B_SENTINEL,
                  S.TERRARIUM_STANDARD_SENTINEL, S.TERRARIUM_WIDE_SENTINEL,
                  S.COPERNICUS_GLO30_SENTINEL}
        if getattr(self, "_dem_path", "") in coarse:
            return False
        loader = getattr(self, "_terrain_loader", None)
        cell = getattr(loader, "cell_size", None) if loader is not None else None
        return not (cell and cell >= self._CS_PRODUCTS_MAX_CELL_M)

    def _update_cs_products_state(self):
        """DEM が粗いときは CS Map Products のチェックをグレーにする（値は残す）。"""
        allowed = self._cs_products_allowed()
        for chk in (self.chkCsMap, self.chkCsValley,
                    self.chkCsMapAddTile, self.chkCsPreferValley):
            chk.setEnabled(allowed)
        self.grpCsProducts.setToolTip(
            "" if allowed else "Not available for 5 m or coarser DEMs.")

    def _show_cs_map_about(self, _link=""):
        QtWidgets.QMessageBox.information(
            self,
            "About CS-style terrain visualization",
            "CS topographic visualization was proposed by the Nagano Prefecture\n"
            "Forestry Research Center.\n\n"
            "This feature is an independent FOL implementation inspired by\n"
            "that concept.",
        )

    def _on_show_export_sources(self, _href=None):
        """「Supported Sources」リンククリック時、対応DEMソースと内訳をモーダルで示す。"""
        QtWidgets.QMessageBox.information(
            self, "Export for WebODM Importer — Supported Sources",
            "Export supports these DEM sources:\n\n"
            "• Virtual Shizuoka LP/Grid — DTM, DSM (optional), Ortho (area-dependent), "
            "LAS reference\n"
            "• AHN4 DTM (Netherlands) — DTM, DSM (optional, fetched with the DTM), "
            "Ortho (PDOK Luchtfoto)\n"
            "• IGN LiDAR HD MNT (France) — DTM, DSM (optional, fetched with the DTM), "
            "Ortho (IGN BD ORTHO, "
            "the year closest to the LiDAR survey)\n"
            "• LINZ DEM 1m (New Zealand) — DTM, DSM (optional), Ortho (LINZ aerial imagery, "
            "the survey closest to the DEM survey)\n\n"
            "For the Netherlands, France and New Zealand, the ZIP also contains DATA_SOURCES.txt "
            "(data list, acquisition dates, sources and licences). Point clouds are not "
            "included.\n\n"
            "Other DEM sources are not supported for Export.",
        )

    def _set_vs_export_lock(self, locked):
        """VS の書き出し中は DEM/DSM の選択と Run Analysis を止める（ZIP に入れる
        DTM・DSM のファイルが、取り直しやキャッシュの掃除で途中で消えないように）。"""
        if locked:
            self._vs_lock_dsm_enabled_before = self.btnBrowseDsm.isEnabled()
            self.btnBrowseDem.setEnabled(False)
            self.btnBrowseDsm.setEnabled(False)
            self.btnRunAnalysis.setEnabled(False)
        else:
            self.btnBrowseDem.setEnabled(True)
            self.btnBrowseDsm.setEnabled(getattr(self, "_vs_lock_dsm_enabled_before", True))
            if self._analysis_worker is None and self._dem_worker is None:
                self.btnRunAnalysis.setEnabled(self._terrain_loader is not None)

    def _on_vs_export(self):
        """設定済みDTM/DSMを使い、LP/Ortho を S3 から取得して WODMI ZIP に書き出す。

        Ortho の有無の確認と、Ortho の取得・ZIP の作成はワーカーで行う（間で
        確認の窓を出す）。この関数はすぐ戻る。
        """
        if "vs_export" in self._side_jobs or self._vs_exporting:
            return

        # ── DTM チェック ─────────────────────────────────────────────
        dtm_loader = getattr(self, "_terrain_loader", None)
        if dtm_loader is None or not dtm_loader.path or not os.path.isfile(dtm_loader.path):
            QtWidgets.QMessageBox.warning(self, "VS Export",
                                          "DEM data is not set. Load a DEM first.")
            return

        dsm_loader = getattr(self, "_dsm_loader", None)
        has_dsm = bool(dsm_loader is not None
                       and dsm_loader.path
                       and os.path.isfile(dsm_loader.path))

        # ── 同じ DTM/DSM の ZIP がもうあるか（ファイルを読むのでワーカーで）──────
        sig = self._current_export_sig()
        zip_dir = os.path.join(self._terrain_output_dir(), "zip")
        self._vs_exporting = True
        self._update_vs_export_buttons()
        self._set_vs_export_lock(True)
        self.lblVsExportStatus.setText("Checking existing ZIPs…")

        from .export_record import find_same_content

        def _job(ctx):
            return find_same_content(zip_dir, *sig, check=ctx.check)

        def _finish(zip_path, cancelled, error):
            self._end_vs_export()
            if cancelled or error:
                self.lblVsExportStatus.setText(error if error else "Cancelled")
            elif not (zip_path and self._use_existing_export(zip_path, sig)):
                self._start_vs_export(dtm_loader, dsm_loader, has_dsm)

        self._start_side_job("vs_export", _job, None,
                             _finish, on_abort=self._end_vs_export,
                             label=self.lblVsExportStatus)

    def _use_existing_export(self, zip_path, sig):
        """同じ DTM/DSM の ZIP があるとき、それを使うか尋ねる。新しく作るなら False。"""
        Button = QtWidgets.QMessageBox.StandardButton
        answer = QtWidgets.QMessageBox.question(
                self, "Export for WebODM Importer",
                "A ZIP with the same DTM/DSM already exists:\n"
                f"{os.path.basename(zip_path)}\n\n"
                "Use this ZIP instead of creating another one?",
                Button.Yes | Button.No | Button.Cancel, Button.Yes)
        if answer == Button.No:
            return False
        if answer != Button.Yes:
            return True  # 何もしない（窓を閉じたときも新しい ZIP は作らない）
        self._vs_export_dir = zip_path
        self._vs_export_sig = sig
        self._vs_export_incomplete = False
        self._record_export()
        self._update_vs_export_buttons()
        return True

    def _start_vs_export(self, dtm_loader, dsm_loader, has_dsm):
        """書き出しを始める（同じ ZIP が無いか、新しく作ると選んだとき）。"""
        from .vs_lp import tiles_for_extent
        from qgis.core import (QgsCoordinateReferenceSystem,
                               QgsCoordinateTransform, QgsProject)
        from .dem_worker import REMOTE_EXPORT_SOURCES
        if self._dem_path in REMOTE_EXPORT_SOURCES:
            self._start_remote_export(dtm_loader.path, dsm_loader.path if has_dsm else None)
            return

        # ── キャンバス範囲 → EPSG:6676 → タイルコード（Ortho用）────
        # ── Ortho タイルコード（DEM/DSM 読込時の範囲に合わせる）────────
        # VS LP ソースで読み込んだ場合は保存済みコードを使う。
        # 非 VS ソースの場合はキャンバス範囲にフォールバック。
        dem_codes = getattr(self, "_vs_dem_codes", [])
        dsm_codes = getattr(self, "_vs_dsm_codes", [])
        # Ortho の年度を調べるときも、DEM を取得したときの範囲で年度ごとの方式に合うタイルだけを数える
        ortho_bbox = getattr(self, "_vs_fetch_bbox", None)
        if dem_codes or dsm_codes:
            codes = set(dem_codes) | set(dsm_codes)
        else:
            if self.preview_canvas is None or self.preview_canvas.extent().isEmpty():
                QtWidgets.QMessageBox.warning(self, "VS Export",
                                              "No canvas extent. Display a map first.")
                return
            canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
            crs_6676 = QgsCoordinateReferenceSystem("EPSG:6676")
            xform = QgsCoordinateTransform(canvas_crs, crs_6676, QgsProject.instance())
            ext6 = xform.transformBoundingBox(self.preview_canvas.extent())
            codes = tiles_for_extent(
                ext6.xMinimum(), ext6.yMinimum(),
                ext6.xMaximum(), ext6.yMaximum(),
            )
            ortho_bbox = (ext6.xMinimum(), ext6.yMinimum(), ext6.xMaximum(), ext6.yMaximum())

        # 書き出しに使う値は、ここで写し取っておく（途中で DEM 等が変わっても使わない）
        ctx_vals = {
            "dtm_path": dtm_loader.path,
            "dsm_path": dsm_loader.path if has_dsm else None,
            "las_paths": [p for p in getattr(self, "_vs_las_paths", []) if os.path.isfile(p)],
            "las_urls": dict(getattr(self, "_vs_las_urls", {})),
            # LAS(点群)はVirtual Shizuokaソースのみが持つ。ソース自体に点群データが
            # 無い場合（長野DEM等）と、VSソースだがDSM未読込でLASが無い場合を区別する。
            "las_capable": (self._dem_path == DemBrowserDialog.VS_LP_GRID_SENTINEL),
        }

        self._vs_export_pending_sig = self._current_export_sig()
        self._vs_exporting = True
        self._update_vs_export_buttons()
        self.btnVsCancel.setEnabled(False)  # Ortho の確認の間は中止しない（すぐ終わる）
        self._set_vs_export_lock(True)
        self.lblVsExportStatus.setText("Checking Ortho…")

        from .dem_worker import vs_resolve_ortho

        def _job(ctx):
            return vs_resolve_ortho(ctx, codes, bbox=ortho_bbox)

        def _finish(resolved_ortho, cancelled, error):
            self._on_vs_ortho_resolved(resolved_ortho, cancelled, error, ctx_vals)

        self._start_side_job("vs_export", _job, None,
                             _finish, on_abort=self._end_vs_export,
                             label=self.lblVsExportStatus)

    def _end_vs_export(self, tmp_dir=None):
        if tmp_dir:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        self._vs_exporting = False
        self._set_vs_export_lock(False)
        self._update_vs_export_buttons()

    def _on_vs_ortho_resolved(self, resolved_ortho, cancelled, error, vals):
        """Ortho の有無が分かったとき: 確認の窓を出し、書き出しをワーカーで始める。"""
        if cancelled or error:
            self._end_vs_export()
            self.lblVsExportStatus.setText(error if error else "Cancelled")
            return
        resolved_ortho = resolved_ortho or {}
        has_ortho = bool(resolved_ortho)
        dsm_path = vals["dsm_path"]
        msg = (f"• DTM: {os.path.basename(vals['dtm_path'])}\n"
               f"• DSM: {'Set (' + os.path.basename(dsm_path) + ')' if dsm_path else 'Not set (skipped)'}\n"
               f"• Ortho: LP/Ortho  — {'included' if has_ortho else 'not available for this area'}\n\n"
               "Proceed?")
        if QtWidgets.QMessageBox.question(
            self, "VS Export", msg,
            QtWidgets.QMessageBox.StandardButton.Ok | QtWidgets.QMessageBox.StandardButton.Cancel
        ) != QtWidgets.QMessageBox.StandardButton.Ok:
            self._end_vs_export()
            self.lblVsExportStatus.setText("—")
            return

        # ── 作業ディレクトリ（Ortho用）───────────────────────────────
        # 呼び出しごとに一意な名前にする（以前、長時間の.7z取得中に別インスタンスの
        # 書き出しが並行して走り、片方の rmtree がもう片方の作業ファイルを消した
        # 事故があった。2026-09-24）。
        import uuid as _uuid
        tmp_dir = os.path.join(self._terrain_output_dir(), f".vs_export_tmp_{_uuid.uuid4().hex}")
        os.makedirs(tmp_dir)
        zip_dir = os.path.join(self._terrain_output_dir(), "zip")

        self._update_vs_export_buttons()  # 書き出し中: Cancel のみ on

        from .dem_worker import vs_export_zip

        def _job(ctx):
            return vs_export_zip(ctx, resolved_ortho, tmp_dir, zip_dir,
                                 vals["dtm_path"], dsm_path, vals["las_paths"],
                                 vals["las_urls"], vals["las_capable"])

        def _finish(result, cancelled2, error2):
            self._on_vs_export_done(result, cancelled2, error2, tmp_dir)

        self._start_side_job("vs_export", _job, None, _finish,
                             on_abort=lambda: self._end_vs_export(tmp_dir),
                             label=self.lblVsExportStatus)

    def _on_vs_export_done(self, result, cancelled, error, tmp_dir):
        """ZIP を書き出し終えたとき（メインスレッド）。"""
        if cancelled or error:
            # 片付け（ボタンの状態の更新）は表示も書き換えるので、先に済ませてから
            # 中止・エラーの表示を出す（でないと前回の ZIP 名などに戻ってしまう）
            self._end_vs_export(tmp_dir)
            if cancelled:
                self.lblVsExportStatus.setText("Cancelled")
            elif error.startswith("ZIP creation failed"):
                QtWidgets.QMessageBox.critical(self, "VS Export", error)
                self.lblVsExportStatus.setText("—")
            else:
                self.lblVsExportStatus.setText(error)
            return
        try:
            self._vs_export_dir = result["zip_path"]
            self._vs_export_sig = self._vs_export_pending_sig
            missing = result.get("ortho_missing", 0)
            self._vs_export_incomplete = bool(missing)
            self._record_export(missing)
            if result.get("summary"):
                QtWidgets.QMessageBox.information(
                    self, "Export for WebODM Importer",
                    f"Export complete.\n{result['zip_name']}\n\n"
                    + "\n".join(result["summary"])
                    + "\n\nThe data list, acquisition dates, sources and licences are saved "
                      "in DATA_SOURCES.txt in the ZIP.")
            else:
                parts = ["DTM included"]
                parts.append("DSM included" if result["has_dsm"] else "DSM not available for this area")
                parts.append("Ortho included" if result["has_ortho"] else "Ortho not available for this area")
                message = f"Export complete.\n{result['zip_name']}\n" + ", ".join(parts)
                if result.get("ortho_missing"):
                    # 取れなかった Ortho のタイルは画像に穴として残るので、数を知らせる
                    message += (f"\n\nOrtho: {result['ortho_missing']} of {result['ortho_total']} tiles "
                                "could not be downloaded (left blank in the image). "
                                "Export again to retry.")
                QtWidgets.QMessageBox.information(self, "VS Export", message)
        finally:
            self._end_vs_export(tmp_dir)

    def _start_remote_export(self, dtm_path, dsm_path):
        """海外ソース（AHN4・IGN LiDAR HD）の書き出し。撮影時期とオルソの年をワーカーで
        調べ、確認の窓を出してから、オルソの取得と ZIP の作成をワーカーで行う。"""
        vals = {"dem_sentinel": self._dem_path, "dsm_sentinel": self._dsm_path,
                "dtm_path": dtm_path, "dsm_path": dsm_path}
        self._vs_export_pending_sig = self._current_export_sig()
        self._vs_exporting = True
        self._update_vs_export_buttons()  # 調べるのに時間がかかるので Cancel は使える
        self._set_vs_export_lock(True)
        self.lblVsExportStatus.setText("Checking acquisition dates…")

        from .dem_worker import remote_export_plan

        def _job(ctx):
            return remote_export_plan(ctx, vals["dem_sentinel"], vals["dsm_sentinel"],
                                      dtm_path, dsm_path)

        def _finish(plan, cancelled, error):
            self._on_remote_export_planned(plan, cancelled, error, vals)

        self._start_side_job("vs_export", _job, None,
                             _finish, on_abort=self._end_vs_export,
                             label=self.lblVsExportStatus)

    def _on_remote_export_planned(self, plan, cancelled, error, vals):
        """書き出しの中身が決まったとき: 年・出典を示して確かめ、書き出しを始める。"""
        if cancelled or error:
            self._end_vs_export()
            self.lblVsExportStatus.setText(error if error else "Cancelled")
            return
        from .dem_worker import remote_export_summary, remote_export_zip
        msg = ("\n".join(remote_export_summary(plan))
               + "\n\nA data list with acquisition dates, sources and licences "
                 "(DATA_SOURCES.txt) will be saved in the ZIP.\n\nProceed?")
        if QtWidgets.QMessageBox.question(
            self, "Export for WebODM Importer", msg,
            QtWidgets.QMessageBox.StandardButton.Ok | QtWidgets.QMessageBox.StandardButton.Cancel
        ) != QtWidgets.QMessageBox.StandardButton.Ok:
            self._end_vs_export()
            self.lblVsExportStatus.setText("—")
            return
        import uuid as _uuid
        tmp_dir = os.path.join(self._terrain_output_dir(), f".vs_export_tmp_{_uuid.uuid4().hex}")
        os.makedirs(tmp_dir)
        zip_dir = os.path.join(self._terrain_output_dir(), "zip")
        self._update_vs_export_buttons()

        def _job(ctx):
            return remote_export_zip(ctx, plan, tmp_dir, zip_dir, vals["dtm_path"], vals["dsm_path"])

        def _finish(result, cancelled2, error2):
            self._on_vs_export_done(result, cancelled2, error2, tmp_dir)

        self._start_side_job("vs_export", _job, None, _finish,
                             on_abort=lambda: self._end_vs_export(tmp_dir),
                             label=self.lblVsExportStatus)

    def _on_vs_cancel(self):
        """書き出しのワーカーを止める。"""
        if self._cancel_side_job("vs_export"):
            self.btnVsCancel.setEnabled(False)
            self.lblVsExportStatus.setText("Cancelling…")

    def _on_open_wodmi(self):
        """エクスポート ZIP を展開して webodm_importer パネルを開く。"""
        import qgis.utils

        zip_path = self._vs_export_dir
        if not zip_path or not os.path.isfile(zip_path):
            self._update_vs_export_buttons()
            if self.btnVsExport.isEnabled():
                self.lblVsExportStatus.setText("ZIP not found. Export again.")
            return

        _wodmi_key = next((k for k in qgis.utils.plugins if "webodm_importer" in k), None)
        wodmi = qgis.utils.plugins.get(_wodmi_key) if _wodmi_key else None
        if not wodmi:
            return

        if wodmi.panel is None:
            show_panel = getattr(wodmi, "_show_panel", None) or getattr(wodmi, "_toggle_panel", None)
            if not callable(show_panel):
                QtWidgets.QMessageBox.warning(
                    self,
                    "WebODM Importer",
                    "Installed webodm_importer does not expose a panel opener.",
                )
                return
            show_panel()
        else:
            wodmi.panel.setVisible(True)
            wodmi.panel.raise_()

        if wodmi.panel and hasattr(wodmi.panel, "_src_edit"):
            wodmi.panel._source_path = zip_path
            wodmi.panel._is_zip = True
            wodmi.panel._src_edit.setText(zip_path)
            wodmi.panel._detect_assets()

        # 条件が変わるまでは同じ ZIP をもう一度渡せるよう、状態はそのまま
        self._update_vs_export_buttons()

    @staticmethod
    def _plugin_version():
        import configparser
        cfg = configparser.ConfigParser()
        cfg.read(os.path.join(os.path.dirname(__file__), "metadata.txt"))
        return cfg.get("general", "version", fallback="")

    def _on_export_clicked(self):
        """Export to Project。

        解析番号を選んでいるときは名前を付け、解析フォルダを
        archive/<名前>/ へ移してから、その名前のグループとして書き出す。
        archive を選んでいるときは移動せず、保存済みスタイルを変えずに
        同じグループをもう一度プロジェクトへ追加する。
        """
        key = self.cmbAnalysisNumber.currentData()
        if not key:
            self._set_load_status("Select an analysis run to export.")
            return
        name = self._archive_name(key)
        if name is None:
            _legacy_names = [g.name() for g in self._legacy_export_groups().get(key, [])]
            name = self._ask_archive_name(f"Forestry Operations Lite - {key}", _legacy_names)
            if not name:
                return
            self._pending_named_export_display = self._current_display_state_data()
            if not self._archive_run(key, name):
                self._pending_named_export_display = None
                return
            group = self._export_run_group(
                self._archive_key(name), name, write_styles=True)
            if group is not None:
                self._bind_named_export_group(self._archive_key(name), group)
            self._pending_named_export_display = None
            self._remove_moved_run_folder(key, self._archive_key(name))
            return
        return

    def _add_run_cs_products(self, group, analysis_number, write_styles):
        """解析フォルダの CS Map / CS Valley を、グループの一番下に加える。数を返す。

        メイン地図の他のレイヤーを隠さないよう、チェックは外しておく。
        """
        added = 0
        for file_name, label in _CS_PRODUCTS.values():
            path = os.path.join(self._terrain_output_dir(), analysis_number, file_name)
            if not os.path.isfile(path):
                continue
            lyr = QgsRasterLayer(path, label)
            if not lyr.isValid():
                continue
            if write_styles:
                self._apply_cs_map_style(lyr)
                try:
                    lyr.saveNamedStyle(os.path.splitext(path)[0] + ".qml")
                except Exception:  # nosec B110  色は QGIS の既定で読める
                    pass
            QgsProject.instance().addMapLayer(lyr, False)
            node = self._subgroup(group, "cs").addLayer(lyr)
            if node is not None:
                node.setExpanded(False)
                node.setItemVisibilityChecked(False)
            added += 1
        return added

    def _export_run_group(self, analysis_number, group_name, write_styles=True):
        """解析結果を、プラグイン管理外の永続グループとして書き出す。

        analysis_number は通常の解析番号または archive/<名前>。
        write_styles=False では archive 内の QML と既存バッファを変更しない。
        """
        out_dir = self._terrain_output_dir()
        proj = QgsProject.instance()
        root = proj.layerTreeRoot()
        info = self._named_export_info(analysis_number)
        saved_display = (info.get("display", {})
                         if isinstance(info.get("display"), dict) else {})
        display = (getattr(self, "_pending_named_export_display", None)
                   if write_styles else saved_display)
        if not isinstance(display, dict):
            display = self._current_display_state_data()
        # キーごとに現在表示中のレイヤー名を集めておき、エクスポート先の
        # 表示ON/OFFへ引き継ぐ（flow/integrated等、キー内に複数ファイルが
        # あるものは「今表示中の1件」だけがONの対象になる）。
        visible_labels = {}
        for key, ids in self._loaded_terrain_layers.items():
            for lid in ids:
                lyr0 = proj.mapLayer(lid)
                if lyr0 is not None:
                    visible_labels.setdefault(key, set()).add(lyr0.name())
        group = root.insertGroup(0, group_name)
        group.setExpanded(False)
        group.setCustomProperty(self._ARCHIVE_GROUP_PROP, analysis_number)
        group.setCustomProperty(
            "fop_filter_wetland", display.get("filter_wetland", "off"))
        group.setCustomProperty(
            "fop_filter_flow", display.get("filter_flow", "off"))
        group.setCustomProperty(
            "fop_filter_tc", display.get("filter_tc", "off"))
        group.setCustomProperty(
            "fop_buffer_flow", display.get("buffer_flow", "off"))
        group.setCustomProperty(
            "fop_buffer_tc", display.get("buffer_tc", "off"))
        added = 0
        style_fail = 0
        buffer_errors = []
        # プレビュー/ツリー/メインと同じ _KEY_RANK 降順で追加する。
        # addLayer/addGroup は末尾（＝下）に足すので、高ランクから順に
        # 追加すると上から Flow → … → Slope → 背景 の並びになる。
        for key in sorted(self._TERRAIN_PATTERNS,
                          key=lambda k: self._KEY_RANK.get(k, 0), reverse=True):
            patterns = self._TERRAIN_PATTERNS[key]
            for pattern_index, pat in enumerate(patterns):
                color_name, label, kind, ext = pat[0], pat[1], pat[2], pat[3]
                file_base = pat[4] if len(pat) > 4 else color_name
                path = os.path.join(out_dir, analysis_number, f"{file_base}{ext}")
                if not os.path.exists(path):
                    continue
                lyr = (QgsRasterLayer(path, label) if kind == "raster"
                       else QgsVectorLayer(path, label, "ogr"))
                if not lyr.isValid():
                    continue
                opacity = self._opacity_spinbox(key).value() / 100.0
                if not write_styles:
                    # archive の再追加では隣の QML を QGIS に読み込ませ、
                    # 利用者が保存したスタイルと不透明度をそのまま使う。
                    pass
                elif kind == "raster":
                    if color_name == "hillshade":
                        self._apply_hillshade_style(lyr)
                    else:
                        filter_mode = (
                            self._flow_filter_state(color_name)
                            if key == "flow" else self._filter_state.get(key, "off")
                        )
                        self._apply_raster_color(lyr, color_name, filter_mode)
                    lyr.renderer().setOpacity(opacity)
                    lyr.setOpacity(opacity)
                else:
                    self._apply_vector_style(lyr, color_name)
                    lyr.setOpacity(opacity)
                lyr.triggerRepaint()
                lyr.emitStyleChanged()
                # 適用済みスタイルを .qml サイドカーへ保存。プロジェクトを
                # またいでも（他PC・他ソフト）生ファイルに配色が付いてくる。
                if write_styles:
                    try:
                        qml_path = os.path.splitext(path)[0] + ".qml"
                        _message, ok = lyr.saveNamedStyle(qml_path)
                        if not ok:
                            style_fail += 1
                    except Exception:
                        style_fail += 1
                proj.addMapLayer(lyr, False)
                saved_cycle = display.get("cycle_state", {})
                is_visible = (
                    saved_cycle.get(key, -1) == pattern_index
                    if isinstance(saved_cycle, dict)
                    else label in visible_labels.get(key, set())
                )
                if key == "flow" and kind == "raster":
                    flow_buffer_state = (
                        display.get("buffer_tc", "off") if color_name == "tc"
                        else display.get("buffer_flow", "off")
                    )
                    if flow_buffer_state not in ("off", "weak", "strong"):
                        flow_buffer_state = "off"
                else:
                    flow_buffer_state = "off"
                node = self._add_result_layer(group, key, lyr)
                parent_group = node.parent() if node is not None else group
                if node is not None and is_visible:
                    self._set_tree_layer_visible(node, True, group)
                added += 1

                if key == "flow" and kind == "raster" and flow_buffer_state != "off":
                    buffer_state = flow_buffer_state
                    buffer_path = os.path.join(
                        out_dir,
                        analysis_number,
                        f"{file_base}_buffer_{buffer_state}.tif",
                    )
                    if write_styles:
                        try:
                            buffer_sigma = self._flow_buffer_sigma(
                                color_name, buffer_state)
                            ok = self._write_flow_buffer_raster(
                                path, buffer_path, buffer_sigma)
                        except Exception as exc:
                            ok = False
                            buffer_errors.append(f"{label}: {exc}")
                        if not ok:
                            if (not buffer_errors
                                    or not buffer_errors[-1].startswith(label)):
                                buffer_errors.append(label)
                            continue
                    elif not os.path.exists(buffer_path):
                        continue

                    buffer_lyr = QgsRasterLayer(buffer_path, f"{label} buffer")
                    if not buffer_lyr.isValid():
                        buffer_errors.append(f"{label}: invalid buffer layer")
                        continue
                    if write_styles:
                        self._apply_raster_color(
                            buffer_lyr,
                            color_name,
                            self._flow_filter_state(color_name),
                        )
                        buffer_opacity = self._FLOW_BUFFER_OPACITY[buffer_state]
                        buffer_lyr.renderer().setOpacity(buffer_opacity)
                        buffer_lyr.setOpacity(buffer_opacity)
                        buffer_lyr.triggerRepaint()
                        buffer_lyr.emitStyleChanged()
                        try:
                            buffer_qml = os.path.splitext(buffer_path)[0] + ".qml"
                            _message, ok = buffer_lyr.saveNamedStyle(buffer_qml)
                            if not ok:
                                style_fail += 1
                        except Exception:
                            style_fail += 1
                    proj.addMapLayer(buffer_lyr, False)
                    buffer_node = parent_group.addLayer(buffer_lyr)
                    if buffer_node:
                        buffer_node.setExpanded(False)
                        buffer_node.setItemVisibilityChecked(True)
                    added += 1
        if added:
            added += self._add_run_cs_products(group, analysis_number, write_styles)
        if added == 0:
            root.removeChildNode(group)
            if write_styles:
                self._set_load_status(
                    f"No output files found for {analysis_number}.")
            return None
        else:
            msg = f"Exported {added} layer(s) to '{group.name()}'."
            if buffer_errors:
                msg += f" Buffer skipped: {len(buffer_errors)}."
            if style_fail:
                msg += f" ({style_fail} style file(s) not written.)"
            if write_styles:
                self._set_load_status(msg)
            self._update_named_export_info(
                analysis_number, name=group_name, display=display)
            self._update_archive_combo_availability(clear_current=True)
            return group

    def _set_load_status(self, text):
        """1行目の状態の欄に出す（長い文は端が切れるので、全文はツールチップに）。"""
        self.lblLoadStatus.setText(text)
        self.lblLoadStatus.setToolTip(text)

    def _run_terrain_analysis(self):
        # 解析中（ワーカー実行中）は受け付けない。上書きロックの自動再実行
        # （QTimer）などで重ねて呼ばれても二重に起動しないように。
        if self._analysis_worker is not None or self._dem_worker is not None:
            return
        # DEM の取り直しが終わって始め直した回か（範囲の警告・取り直しの確認は
        # 答え済みなので聞き直さない）
        _refetched = getattr(self, "_analysis_after_refetch", False)
        self._analysis_after_refetch = False
        # ── 解析タイプ選択チェック ──
        if not any([
            self.chkStability.isChecked(),
            self.chkValley.isChecked(),
            self.chkFlow.isChecked(),
        ]):
            self.lblAnalysisStatus.setText("Select at least one analysis type.")
            return

        _is_overwrite = self.chkOverwrite.isChecked()
        _retrying = getattr(self, "_overwrite_retried", False)
        # 実行前に地形レイヤ表示状態を退避（上書きクリーンアップで消える前）。
        # 新規実行では完了後に新解析へ引き継ぎ、上書きでは使わずクリアする。
        # 上書きロックの自動再実行（再入）時は退避済みなので取り直さない。
        if not _retrying:
            self._pre_run_display_state = self._capture_terrain_display_state()
        _pre_run_display_state = getattr(self, "_pre_run_display_state", {})

        # ── Snap to Last Run: 上書きする解析と同じ範囲で計算する ──
        # 上書きの自動再実行では、最初に決めた相手と使い回しの準備をそのまま使う
        # （そのときには前回のフォルダが途中まで消えていることがある）。
        _snap = None
        if _retrying:
            _snap = getattr(self, "_snap_pending", None)
        else:
            self._snap_pending = None
        if _snap is None and _is_overwrite and self.chkSnapLastRun.isChecked():
            _snap = self._snap_target()
            if _snap is None:
                self._update_snap_state()
                self.lblAnalysisStatus.setVisible(True)
                self.lblAnalysisStatus.setText(
                    "Snap to Last Run is no longer available: the run to overwrite "
                    "was not made from the current DEM.")
                return

        # ── 解析面積チェック（プレビューキャンバス範囲） ──
        # スナップでは前回と同じ範囲なので聞かない
        _limit_ha = self.cmbAreaLimit.currentData()
        if (_limit_ha and _limit_ha > 0 and not _retrying and not _refetched
                and _snap is None):
            try:
                import math as _math
                _ext = self.preview_canvas.extent()
                _crs = self.preview_canvas.mapSettings().destinationCrs()
                _w, _h = _ext.width(), _ext.height()
                if _crs.isValid() and _crs.isGeographic():
                    _cy = (_ext.yMinimum() + _ext.yMaximum()) / 2.0
                    _mx = 111320.0 * _math.cos(_math.radians(abs(_cy)))
                    _area_ha = (_w * _mx) * (_h * 111320.0) / 1e4
                else:
                    _area_ha = _w * _h / 1e4
                if _area_ha > _limit_ha:
                    _reply = QtWidgets.QMessageBox.warning(
                        self, "Area Warning",
                        f"Analysis area is {_area_ha:.0f} ha, "
                        f"which exceeds the warning limit of {_limit_ha} ha.\n\nContinue?",
                        QtWidgets.QMessageBox.StandardButton.Ok | QtWidgets.QMessageBox.StandardButton.Cancel,
                    )
                    if _reply != QtWidgets.QMessageBox.StandardButton.Ok:
                        return
            except Exception:  # nosec B110
                pass

        # ── DEMタイルソース: 範囲外チェック→警告→OKなら再取得（DSMは連動）──
        # DEMが解析対象そのもの。範囲内なら既存データのまま解析続行し、範囲外の
        # 時だけ確認の上で再取得する。DSMは元々設定されていた場合のみ連動して
        # 一緒に再取得する（DSM単体では独立に範囲外チェックしない——DSMは常に
        # DEMと同じ範囲・同じタイミングで取得されるため、DEMが範囲内である限り
        # DSMも範囲内のはず）。
        # 実データ（WebODM 等の手動ファイル）は範囲外でもダイアログなし:
        #   clip_to_extent がデータ存在領域のみを返すため、そのまま解析を続行する。
        _TILE_SENTINELS = (
            DemBrowserDialog.GSI_DEM1A_SENTINEL,
            DemBrowserDialog.GSI_DEM5A_SENTINEL,
            DemBrowserDialog.GSI_DEM10B_SENTINEL,
            DemBrowserDialog.TERRARIUM_FINE_SENTINEL,
            DemBrowserDialog.TERRARIUM_STANDARD_SENTINEL,
            DemBrowserDialog.TERRARIUM_WIDE_SENTINEL,
            DemBrowserDialog.VS_LP_GRID_SENTINEL,
            DemBrowserDialog.NAGANO_SABO_DEM_SENTINEL,
            DemBrowserDialog.NAGANO_RINMU_DEM_SENTINEL,
        ) + DemBrowserDialog.REMOTE_DEM_SENTINELS
        _dem_path_cur = getattr(self, "_dem_path", "")

        # スナップでは前回の範囲が今の DEM に収まっている（_snap_target で確かめた）
        if _dem_path_cur in _TILE_SENTINELS and _snap is None:
            _dem_outside = (
                getattr(self, "_terrain_loader", None) is None
                or self._canvas_outside_loader(self._terrain_loader)
            )
            if _dem_outside:
                reply = QtWidgets.QMessageBox.question(
                    self, "Analysis Range Confirmation",
                    "The analysis range extends beyond the current DEM coverage.\nRe-fetch?",
                    QtWidgets.QMessageBox.StandardButton.Ok | QtWidgets.QMessageBox.StandardButton.No,
                )
                if reply != QtWidgets.QMessageBox.StandardButton.Ok:
                    return
                _dsm_path_cur = getattr(self, "_dsm_path", "")
                self._terrain_loader = None  # 古いデータをクリアしてから再取得
                self.lblAnalysisStatus.setText("Fetching elevation tiles...")
                QtWidgets.QApplication.processEvents()
                self._analysis_refetch_stopped = False
                if self._dem_path == DemBrowserDialog.VS_LP_GRID_SENTINEL:
                    # VS LP/Grid: ワーカーで取得し、DSM も使っていたら続けて取り直す。
                    # 取れたら解析を始め直す（ここではいったん戻る）。
                    _want_dsm = (_dsm_path_cur == DemBrowserDialog.VS_LP_GROUND_SENTINEL)
                    self.btnStopAnalysis.setEnabled(True)

                    def _after_vs_grid(ok):
                        if ok and _want_dsm and not self._analysis_refetch_stopped:
                            # DSM の成否に関わらず、DEM が取れていれば解析に進む
                            self._load_vs_lp_ground(
                                on_done=lambda _dsm_ok: self._on_analysis_refetch_done(True),
                                mirror_label=self.lblAnalysisStatus)
                            return
                        self._on_analysis_refetch_done(ok)

                    self._load_vs_lp_grid(auto_dsm=False, update_cs_map_source=True,
                                          confirm=False, on_done=_after_vs_grid,
                                          mirror_label=self.lblAnalysisStatus)
                    return
                elif self._dem_path == DemBrowserDialog.NAGANO_SABO_DEM_SENTINEL:
                    # 長野 砂防課: ワーカーで取得（DSM も使っていたら DCHM → DSM も）。
                    # 取れたら解析を始め直す（ここではいったん戻る）。
                    _want_dsm = (_dsm_path_cur == DemBrowserDialog.NAGANO_SABO_DSM_SENTINEL)
                    self.btnStopAnalysis.setEnabled(True)
                    self._load_nagano_sabo_dem(auto_dsm=_want_dsm, update_cs_map_source=True,
                                               confirm=False,
                                               on_done=self._on_analysis_refetch_done,
                                               mirror_label=self.lblAnalysisStatus)
                    return
                elif self._dem_path == DemBrowserDialog.NAGANO_RINMU_DEM_SENTINEL:
                    # 長野 林務部: ワーカーで取得し、取れたら解析を始め直す。
                    self.btnStopAnalysis.setEnabled(True)
                    self._load_nagano_rinmu_dem(update_cs_map_source=True, confirm=False,
                                                on_done=self._on_analysis_refetch_done,
                                                mirror_label=self.lblAnalysisStatus)
                    return
                elif self._dem_path in DemBrowserDialog.REMOTE_DEM_SENTINELS:
                    # 海外の公開 DEM: ワーカーで取得し、DSM も海外の公開 DSM なら
                    # 続けて取り直す。取れたら解析を始め直す（ここではいったん戻る）。
                    _want_dsm = _dsm_path_cur in DemBrowserDialog.REMOTE_DSM_SENTINELS
                    self.btnStopAnalysis.setEnabled(True)

                    def _after_remote_dem(ok):
                        if ok and _want_dsm and not self._analysis_refetch_stopped:
                            # DSM の成否に関わらず、DEM が取れていれば解析に進む
                            self._load_remote_raster(
                                _dsm_path_cur, target="dsm",
                                on_done=lambda _dsm_ok: self._on_analysis_refetch_done(True),
                                mirror_label=self.lblAnalysisStatus)
                            return
                        self._on_analysis_refetch_done(ok)

                    self._load_remote_raster(self._dem_path, target="dem",
                                             on_done=_after_remote_dem,
                                             mirror_label=self.lblAnalysisStatus)
                    return
                else:
                    # 国土地理院 / Terrarium: ワーカーで取得し、取れたら解析を
                    # 始め直す（ここではいったん戻る）。取得中は Stop で中止できる。
                    self.btnStopAnalysis.setEnabled(True)
                    self._load_gsi_dem(self._dem_path, update_cs_map_source=True,
                                       on_done=self._on_analysis_refetch_done,
                                       mirror_label=self.lblAnalysisStatus)
                    return

        loader = getattr(self, "_terrain_loader", None)
        if loader is None:
            self._load_dem_info()
            loader = getattr(self, "_terrain_loader", None)
        if loader is None:
            self.lblAnalysisStatus.setText("Specify a DEM file.")
            return

        out_dir = self._terrain_output_dir()

        def _release_folder_layers(_folder):
            self._release_cs_map_layers(force=True)  # CS Map / CS Valley のファイルも閉じる
            _proj = QgsProject.instance()
            _folder_norm = os.path.normcase(os.path.abspath(os.path.normpath(_folder)))
            _remove_ids = []
            _source_paths = set()

            def _norm_source_path(_path):
                if not _path:
                    return ""
                _path = str(_path).strip().strip('"').strip("'")
                if _path.lower().startswith("file:"):
                    try:
                        _path = QUrl(_path).toLocalFile() or _path
                    except Exception:  # nosec B110
                        pass
                if _path.lower().startswith("gpkg:"):
                    _path = _path[5:]
                return os.path.normcase(os.path.abspath(os.path.normpath(_path)))

            def _uri_paths(_lyr):
                import re as _re
                _uris = []
                for _getter in (
                    lambda: _lyr.source(),
                    lambda: _lyr.dataProvider().dataSourceUri(),
                ):
                    try:
                        _uri = _getter()
                    except Exception:  # nosec B112
                        continue
                    if _uri:
                        _uris.append(str(_uri))
                try:
                    from qgis.core import QgsProviderRegistry as _QPR
                    _provider_key = _lyr.providerType()
                    _metadata = _QPR.instance().providerMetadata(_provider_key)
                    for _uri in list(_uris):
                        try:
                            _decoded = _metadata.decodeUri(_uri)
                        except Exception:  # nosec B112
                            continue
                        if isinstance(_decoded, dict):
                            for _key in ("path", "filename", "database", "dbname"):
                                _val = _decoded.get(_key)
                                if _val:
                                    _uris.append(str(_val))
                except Exception:  # nosec B110
                    pass
                _paths = set()
                for _uri in _uris:
                    for _m in _re.finditer(
                            r"""(?:dbname|database)\s*=\s*'([^']+)'|(?:dbname|database)\s*=\s*"([^"]+)"|(?:dbname|database)\s*=\s*([^\s|]+)""",
                            _uri):
                        _paths.add(_norm_source_path(_m.group(1) or _m.group(2) or _m.group(3)))
                    _paths.add(_norm_source_path(_uri.split("|", 1)[0]))
                return {p for p in _paths if p}

            def _flush_provider_connections():
                # QgsProviderMetadata.invalidateConnections() は接続「名」を
                # 期待する（ファイルパスではない）。保存済み GeoPackage 接続の
                # うち対象ファイルを指すものを名前で特定して破棄する。解析
                # 出力は通常ブラウザ未登録なので該当なし＝何もしないことが多い。
                # 引数なしの全体 invalidation は QGIS + Windows で provider 側
                # access violation を誘発するため呼ばない。
                if not _source_paths:
                    return
                try:
                    from qgis.core import QgsProviderRegistry as _QPR
                    _registry = _QPR.instance()
                except Exception:  # nosec B110
                    return
                for _provider_key in ("ogr", "gdal"):
                    try:
                        _metadata = _registry.providerMetadata(_provider_key)
                    except Exception:  # nosec B112
                        continue
                    if _metadata is None:
                        continue
                    if not hasattr(_metadata, "connections") or \
                            not hasattr(_metadata, "invalidateConnections"):
                        continue
                    try:
                        _conns = _metadata.connections(False)
                    except Exception:  # nosec B112
                        continue
                    if not _conns:
                        continue
                    for _name, _conn in list(_conns.items()):
                        try:
                            _cn_uri = _norm_source_path(_conn.uri())
                        except Exception:  # nosec B110
                            _cn_uri = ""
                        if not _cn_uri or _cn_uri not in _source_paths:
                            continue
                        try:
                            _metadata.invalidateConnections(_name)
                        except Exception:  # nosec B110
                            pass

            try:
                for _root, _dirs, _files in os.walk(_folder):
                    for _fname in _files:
                        if _fname.lower().endswith((".gpkg", ".tif", ".tiff")):
                            _source_paths.add(
                                _norm_source_path(os.path.join(_root, _fname)))
            except OSError:
                pass

            for _lid, _lyr in list(_proj.mapLayers().items()):
                try:
                    _paths = _uri_paths(_lyr)
                    if any(_src_norm == _folder_norm or
                           _src_norm.startswith(_folder_norm + os.sep)
                           for _src_norm in _paths):
                        _remove_ids.append(_lid)
                        _source_paths.update(_paths)
                except Exception:  # nosec B110
                    pass
            if not _remove_ids:
                _flush_provider_connections()
                return
            _remove_id_set = set(_remove_ids)
            if getattr(self, "preview_canvas", None) is not None:
                try:
                    self.preview_canvas.setLayers([
                        _lyr for _lyr in self.preview_canvas.layers()
                        if _lyr.id() not in _remove_id_set
                    ])
                    self.preview_canvas.refresh()
                except Exception:  # nosec B110
                    pass
            _removed_keys = set()
            for _key in list(getattr(self, "_loaded_terrain_layers", {}).keys()):
                _kept = [
                    _lid for _lid in self._loaded_terrain_layers.get(_key, [])
                    if _lid not in _remove_id_set
                ]
                if _kept:
                    self._loaded_terrain_layers[_key] = _kept
                else:
                    self._loaded_terrain_layers.pop(_key, None)
                    self._loaded_terrain_basenames.pop(_key, None)
                    self._terrain_cycle_state[_key] = -1
                    _removed_keys.add(_key)
            _proj.removeMapLayers(_remove_ids)
            for _canvas in (
                getattr(self, "preview_canvas", None),
                self.iface.mapCanvas() if self.iface is not None else None,
            ):
                if _canvas is None:
                    continue
                try:
                    if hasattr(_canvas, "clearCache"):
                        _canvas.clearCache()
                    _canvas.refresh()
                except Exception:  # nosec B110
                    pass
            _flush_provider_connections()
            QtWidgets.QApplication.processEvents()

        try:
            loader._horizontal_srs(loader.crs_wkt)
        except Exception as e:
            self.lblAnalysisStatus.setVisible(True)
            self.lblAnalysisStatus.setText(f"DEM CRS error: {e}")
            return

        # プレビュー可視範囲でクリップ（キャンバスCRS → DEM CRS に変換してから渡す）。
        # スナップでは前回切り出した範囲（DEM の画素の境）をそのまま使う：
        # 1/4 画素だけ内側を渡すと、同じ画素の並びがちょうど切り出される。
        from qgis.core import QgsCoordinateReferenceSystem as _QgsCRS
        try:
            if _snap is not None:
                _q = abs(loader.gt[1]) * 0.25
                _b = _snap["bounds"]
                _partial_outside = False
                dem = loader.clip_to_extent(_b[0] + _q, _b[1] + _q, _b[2] - _q, _b[3] - _q)
            else:
                ext = self.preview_canvas.extent()
                canvas_crs = self.preview_canvas.mapSettings().destinationCrs()
                dem_crs = _QgsCRS()
                dem_crs.createFromWkt(loader.crs_wkt)
                if dem_crs.isValid() and canvas_crs.isValid() and canvas_crs != dem_crs:
                    from qgis.core import QgsCoordinateTransform as _QgsCT
                    _xf = _QgsCT(canvas_crs, dem_crs, QgsProject.instance())
                    ext = _xf.transformBoundingBox(ext)
                # 部分重なり検出（タイルソースは毎回再取得のためスキップ）
                _partial_outside = (
                    _dem_path_cur not in _TILE_SENTINELS
                    and self._canvas_outside_loader(loader)
                )
                dem = loader.clip_to_extent(ext.xMinimum(), ext.yMinimum(),
                                            ext.xMaximum(), ext.yMaximum())
        except ValueError as e:
            self.lblAnalysisStatus.setVisible(True)
            self.lblAnalysisStatus.setText(f"DEM preparation error: {e}")
            return
        except Exception as e:
            self.lblAnalysisStatus.setText(f"Clip failed: {e}")
            return

        # 部分重なり：初回のみ確認ダイアログ
        if _partial_outside and not self._partial_outside_warned:
            reply = QtWidgets.QMessageBox.question(
                self, "Analysis Range",
                "The analysis range extends beyond the DEM data.\n"
                "Proceed with the available data only?",
                QtWidgets.QMessageBox.StandardButton.Ok | QtWidgets.QMessageBox.StandardButton.Cancel,
            )
            if reply != QtWidgets.QMessageBox.StandardButton.Ok:
                return
            self._partial_outside_warned = True

        # 切り出した範囲（DEM の座標系、画素の境）を記録する。次に Snap to Last Run で
        # 同じ範囲を切り出すのに使う。
        _rows, _cols = dem.data.shape
        _xs = (dem.gt[0], dem.gt[0] + _cols * dem.gt[1])
        _ys = (dem.gt[3], dem.gt[3] + _rows * dem.gt[5])
        _window = {"crs_wkt": loader.crs_wkt,
                   "bounds": [min(_xs), min(_ys), max(_xs), max(_ys)]}
        _dem_signature = self._file_signature(getattr(loader, "path", None))

        # Finalise the DEM grid before aligning DSM or removing previous runs.
        self.lblAnalysisStatus.setVisible(True)
        self.lblAnalysisStatus.setText("Preparing DEM coordinate system and analysis grid...")
        QtWidgets.QApplication.processEvents()
        try:
            dem = dem.prepare_for_analysis()
            if dem.cell_size < _RESAMPLE_THRESHOLD:
                dem = _resample_dem(dem, _RESAMPLE_TARGET)
        except Exception as e:
            self.lblAnalysisStatus.setText(f"DEM preparation error: {e}")
            return
        _analysis_crs = _QgsCRS()
        _analysis_crs.createFromWkt(dem.crs_wkt)
        self.lblAnalysisStatus.setText(
            f"Analysis DEM: {_analysis_crs.authid()} / {dem.cell_size:.3f} m")

        # Resolve DSM errors before overwrite cleanup so Cancel preserves existing runs.
        _dsm_data, _dsm_info = None, {}
        if self.chkFlow.isChecked():
            try:
                _dsm_data, _dsm_info = self._clip_dsm_for_analysis(dem)
            except _DsmPreparationCancelled:
                self._overwrite_retried = False
                self.lblAnalysisStatus.setVisible(True)
                self.lblAnalysisStatus.setText("Analysis cancelled.")
                return
            except Exception as e:
                self._overwrite_retried = False
                self.lblAnalysisStatus.setVisible(True)
                self.lblAnalysisStatus.setText(f"DSM preparation error: {e}")
                return

        # ── 解析条件を写し取る ──
        # 計算はワーカースレッドで行い、ワーカーは画面に触らない。ここで
        # 写し取った値で計算し params.json も書くので、実行中に画面の値が
        # 変わっても結果と記録はそろう。
        if self.chkFlowMFD.isChecked():
            _flow_method = "mfd"
        elif self.chkFlowDinf.isChecked():
            _flow_method = "dinf"
        else:
            _flow_method = "d8"
        _p = {
            "stability":     self.chkStability.isChecked(),
            "valley":        self.chkValley.isChecked(),
            "flow":          self.chkFlow.isChecked(),
            "flow_method":   _flow_method,
            "phi_deg":       self.spinPhiDeg.value(),
            "c_kpa":         self.spinCKpa.value(),
            "z_m":           self.spinZm.value(),
            "m_sat":         self.spinMSat.value(),
            "fs_thresh":     self.spinFsThresh.value(),
            "twi_thresh":    self.spinTwiThresh.value(),
            "min_area":      self.spinMinArea.value(),
            # 沢地形の集水に使う DEM（窪地を埋める）。前の版の結果を使い回さないための印
            "valley_dem":    "filled",
            "duration_h":    self.spinDuration.value(),
            "rainfall_mmh":  self.spinRainfall.value(),
            "total_mm":      self.spinTotalRainfall.value(),
            "runoff":        self.spinRunoff.value(),
            "velocity_coef": self.spinVelocityCoef.value(),
            # CS Map / CS Valley は細かい DEM のときだけ（粗い DEM では作らない）
            "cs_map":        self.chkCsMap.isChecked() and self._cs_products_allowed(),
            "cs_valley":     self.chkCsValley.isChecked() and self._cs_products_allowed(),
            "plugin_version": self._plugin_version(),
            "dsm_info": _dsm_info,
            "dem_preparation": dem.preparation,
        }
        _dem_path_for_params = (
            getattr(self, "_dem_actual_path", None) or getattr(self, "_dem_path", ""))

        _dsm_signature = (self._file_signature(_dsm_info.get("path"))
                          if _dsm_info.get("status") == "aligned" else None)
        # スナップのとき、条件の変わらない結果は前回のものを使う
        if _snap is not None and "reuse" not in _snap:
            _snap["reuse"] = self._reusable_groups(_snap, _p, _dsm_signature)
        _reuse = list(_snap["reuse"]) if _snap is not None else []
        _p["reuse"] = _reuse
        if "flow" in _reuse:
            _p["reused_flow_conditions"] = _snap["params"].get("flow_coefficients")

        # 解析シーケンス番号を決定（ファイル保存前に確定）
        seq = self._next_seq(self.chkOverwrite.isChecked())

        # 上書き実行は「計算前」に旧フォルダを削除するため、対象が存在するときは
        # 削除前に確認する。キャンセルなら何もせず閉じる。自動再実行の再入時
        # （_retrying）は既に同意済みなので出さない。
        if _is_overwrite and not _retrying:
            import re as _re_ck
            _ov_targets = sorted(
                n for n in os.listdir(out_dir)
                if _re_ck.fullmatch(r'\d{4}(\+\d+)?', n) and n[:3] == seq
                and os.path.isdir(os.path.join(out_dir, n))
            )
            if _ov_targets:
                _reply = QtWidgets.QMessageBox.question(
                    self, "Overwrite analysis",
                    "The existing analysis "
                    f"({', '.join(_ov_targets)}) will be deleted before running.\n\n"
                    "Continue?",
                    QtWidgets.QMessageBox.StandardButton.Ok
                    | QtWidgets.QMessageBox.StandardButton.Cancel,
                    QtWidgets.QMessageBox.StandardButton.Cancel,
                )
                if _reply != QtWidgets.QMessageBox.StandardButton.Ok:
                    self.lblAnalysisStatus.setVisible(True)
                    self.lblAnalysisStatus.setText("Overwrite cancelled.")
                    return

        # 隠し一時フォルダ（解析完了後に1回だけリネーム → Thunar inotify を最小化）
        import shutil as _shutil
        import time as _time

        # 前回リネーム退避した .trash_* を掃除（GPKG 等のハンドルが解放されて
        # いれば消える。まだロック中なら次回に持ち越す）。
        try:
            for _t in os.listdir(out_dir):
                if _t.startswith(".trash_"):
                    _shutil.rmtree(os.path.join(out_dir, _t), ignore_errors=True)
        except OSError:
            pass

        _clear_busy = None
        if self.chkOverwrite.isChecked():
            import re as _re
            import gc as _gc
            from qgis.PyQt.QtCore import QCoreApplication as _QCA
            # 前の解析を片付ける間（進捗が動くまで）、文言の後ろでブロックを進める。
            # ここは画面の処理を止めて続けて動くので、区切りごとに1コマ進める。
            self.lblAnalysisStatus.setVisible(True)
            self.lblAnalysisStatus.setText("Clearing the previous run…")
            _clear_busy = BusyText([self.lblAnalysisStatus], self)
            _clear_busy.show("Clearing the previous run…")
            _clear_busy.advance()
            # 使い回す結果は、前回のフォルダを消す前に一時フォルダへ写しておく
            if _reuse and not _snap.get("prepared"):
                _tmp = os.path.join(out_dir, f".tmp_{seq}")
                try:
                    if os.path.exists(_tmp):
                        _shutil.rmtree(_tmp)
                    os.makedirs(_tmp)
                    from .analysis_worker import REUSE_GROUPS as _RG
                    for _key in _reuse:
                        for _label, _name, _kind in _RG[_key][1]:
                            _src = os.path.join(_snap["folder"], _name)
                            if os.path.exists(_src):
                                _shutil.copy2(_src, os.path.join(_tmp, _name))
                    _snap["prepared"] = True
                except OSError:
                    # 写せなければ全部計算し直す
                    _shutil.rmtree(_tmp, ignore_errors=True)
                    _reuse[:] = []
                    _snap["reuse"] = []
                    _p["reuse"] = _reuse
            self._snap_pending = _snap
            # Windows では表示中の GeoPackage がロックされるため、上書き削除に
            # 入る前に全表示ボタンを OFF にし管理レイヤを外す。消し終わるまで
            # CS Map / CS Valley を開き直さない（描き直しで開くとファイルがつかまれる）。
            self._cs_suspended += 1
            self._unload_terrain_group(reset_controls=True)
            _clear_busy.advance()
            _gc.collect()
            _QCA.processEvents()
            _clear_busy.advance()
            _lock_err = None
            for name in os.listdir(out_dir):
                if not (_re.fullmatch(r'\d{4}(\+\d+)?', name) and name[:3] == seq):
                    continue
                folder = os.path.join(out_dir, name)
                if not os.path.isdir(folder):
                    continue
                _release_folder_layers(folder)
                _clear_busy.advance()
                _gc.collect()
                _QCA.processEvents()
                _clear_busy.advance()
                # まず「リネームで退避」を試す。Windows は開いているファイルを
                # 含むフォルダの削除は失敗するが、フォルダ名のリネームは通ることが
                # 多い（SQLite/OGR は .gpkg を開くがフォルダは掴まない）。
                _trash = os.path.join(out_dir, f".trash_{name}_{int(_time.time())}")
                _cleared = False
                # 外した直後は、止めたプレビューの描画などがまだファイルを
                # 少しの間つかんでいることがある。削除は途中まで消してから
                # 失敗することがあるので、先に名前の変更を短い間隔で試し直す
                # （名前の変更は、全部変わるか全く変わらないかのどちらか）。
                _rename_err = None
                for _r in range(10):
                    try:
                        os.rename(folder, _trash)
                        _rename_err = None
                        break
                    except OSError as _re_err:
                        _rename_err = _re_err
                        _gc.collect()
                        _QCA.processEvents()
                        _time.sleep(0.2)
                        _clear_busy.advance()
                if _rename_err is None:
                    _shutil.rmtree(_trash, ignore_errors=True)  # 消えなければ残す
                    _cleared = True
                for _attempt in range(30):
                    if _cleared:
                        break
                    try:
                        _shutil.rmtree(folder)
                        _cleared = True
                        break
                    except (PermissionError, OSError) as _e:
                        _gc.collect()
                        _QCA.processEvents()
                        if _attempt < 29:
                            _time.sleep(0.5)
                            _clear_busy.advance()
                        else:
                            _lock_err = (name, str(_e))
                if _lock_err or not _cleared:
                    if _lock_err is None:
                        _lock_err = (name, "cleanup failed")
                    break

            self._cs_suspended -= 1
            _clear_busy.stop()  # 次の文言（失敗・Starting…）はブロックなしで出す
            _clear_busy.deleteLater()
            if _lock_err is not None:
                _lname, _lmsg = _lock_err
                _base_msg = f"Overwrite failed: {_lname} is still locked. {_lmsg}"
                # 1回目のロック失敗はメッセージを出したうえで解析を丸ごと再実行
                # する。再入側が "Resampling..." 等で lblAnalysisStatus を上書き
                # するので、それまで読める間（1.5秒）だけ遅らせる。
                if not _retrying:
                    self._overwrite_retried = True
                    self.lblAnalysisStatus.setVisible(True)
                    self.lblAnalysisStatus.setText(_base_msg + "\nRetrying…")
                    _gc.collect()
                    _QCA.processEvents()
                    from qgis.PyQt.QtCore import QTimer as _QTimer
                    _QTimer.singleShot(1500, self._run_terrain_analysis)
                    return
                # 2回目も駄目ならエラー表示して諦める
                self._overwrite_retried = False
                self._snap_pending = None
                self._pre_run_display_state = {}
                self.lblAnalysisStatus.setVisible(True)
                self.lblAnalysisStatus.setText(_base_msg)
                return
        tmp_folder = os.path.join(out_dir, f".tmp_{seq}")
        # 中断残骸をクリア（使い回す結果を写してあるときは残す）
        if os.path.exists(tmp_folder) and not (_reuse and _snap.get("prepared")):
            _shutil.rmtree(tmp_folder)
        os.makedirs(tmp_folder, exist_ok=True)
        self._snap_pending = None

        # ── 進捗の段階（チェックされた解析だけ）と、前回実績からの見積もり ──
        _multi_flow = _flow_method in ("mfd", "dinf")
        _W = _ANALYSIS_STAGE_WEIGHTS
        # 使い回すものは計算しないので段階に入れない
        _do = {k: _p.get(k) and k not in _reuse
               for k in ("stability", "valley", "flow", "cs_map", "cs_valley")}
        _stages = [
            ("prep", "Slope / hillshade", _W["prep"]),
        ]
        if _do["cs_map"] or _do["cs_valley"]:
            _stages.append(("cs", "CS Map / CS Valley", _W["cs"]))
        if _do["valley"] or _do["flow"]:
            _stages.append(("routing", "Flow direction / accumulation",
                            (_W["routing_fill"] if _multi_flow else _W["routing_valley"])
                            if _do["valley"] else _W["routing"]))
        if _do["stability"]:
            _stages.append(("stability", "Slope stability", _W["stability"]))
        if _do["valley"]:
            _stages.append((
                "valley",
                "Valley terrain (MFD)" if _flow_method == "mfd"
                else "Valley terrain (D∞)" if _flow_method == "dinf"
                else "Valley terrain",
                _W["valley_multi"] if _multi_flow else _W["valley"],
            ))
        if _do["flow"]:
            _stages.append(("flow", "Flow estimation", _W["flow"]))
        _stages.append(("integrate", "Overall risk index", _W["integrate"]))
        # 時間はほぼ有効セル数に比例する（NoData のセルはループに入らない）
        _n_cells = int(np.count_nonzero(~np.isnan(dem.data)))
        _rate_key = self._analysis_rate_key()
        _rate = self._load_analysis_rate(_rate_key)
        _estimate_s = _rate * _n_cells / 1e6 if _rate else None

        # ここまで来たら上書き前のロック処理は通過済み。自動リトライ時に
        # "still locked / Retrying..." を残すと、解析中もロック処理中に見える。
        # 解析中は段階名と残り時間の表示に使う。
        self.lblAnalysisStatus.clear()
        self.lblAnalysisStatus.setVisible(True)
        self.lblAnalysisStatus.setText("Starting…")
        # 実行ボタンを同じ場所の進捗バーと入れ替える（終わったら戻す）
        _btn_prog = _ButtonProgress(self.btnRunAnalysis, self.progressAnalysis)
        # ワーカーからの signal で表示するので、処理を回す pump は要らない
        prog = _AnalysisProgress(_btn_prog, self.lblAnalysisStatus,
                                 _stages, lambda: None, estimate_s=_estimate_s)
        self._set_analysis_running(True)

        from .analysis_worker import TerrainAnalysisWorker
        worker = TerrainAnalysisWorker(dem, _dsm_data, _p, tmp_folder, parent=self)
        self._analysis_ctx = {
            "seq": seq,
            "out_dir": out_dir,
            "tmp_folder": tmp_folder,
            "is_overwrite": _is_overwrite,
            "pre_run_display_state": _pre_run_display_state,
            "params": _p,
            "dem_path": _dem_path_for_params,
            "n_cells": _n_cells,
            "rate_key": _rate_key,
            "prog": prog,
            "btn_prog": _btn_prog,
            "release_folder_layers": _release_folder_layers,
            "project_changed": False,
            "analysis_window": _window,
            "dem_signature": _dem_signature,
            "dsm_signature": _dsm_signature,
            "reused": _reuse,
        }
        from .analysis_restore import capture
        self._analysis_ctx["restore_settings"] = capture(
            self, out_dir, QgsProject.instance().fileName())
        worker.stage.connect(prog.stage)
        worker.progress.connect(prog.update)
        worker.done.connect(self._on_analysis_done)
        self._analysis_worker = worker
        worker.start()

    def _clip_dsm_for_analysis(self, dem):
        """Read the DSM on the final DEM grid and retain the actual source record."""
        from .terrain.dem_loader import DEMLoader

        dsm_loader = getattr(self, "_dsm_loader", None)
        source = getattr(self, "_dsm_path", "")
        info = {
            "selected_source": source or None,
            "path": getattr(dsm_loader, "path", None),
            "status": "not_selected",
            "resampling": None,
        }
        if not source and dsm_loader is None:
            return None, info
        while True:
            try:
                if dsm_loader is None:
                    path = info["path"] or source
                    dsm_loader = DEMLoader().open_metadata(path)
                info["path"] = dsm_loader.path
                data, resampling = dsm_loader.read_aligned_to(dem)
                info.update({
                    "status": "aligned",
                    "resampling": resampling,
                    "target_grid": {
                        "geotransform": list(dem.gt),
                        "crs_wkt": dem.crs_wkt,
                        "shape": list(dem.data.shape),
                    },
                    "source_grid": {
                        "geotransform": list(dsm_loader.gt),
                        "crs_wkt": dsm_loader.crs_wkt,
                    },
                })
                self._dsm_loader = dsm_loader
                return data, info
            except Exception as exc:
                action = self._ask_dsm_alignment_recovery(str(exc))
                if action == "continue":
                    info.update({"status": "unavailable", "error": str(exc)})
                    return None, info
                if action != "retry":
                    raise _DsmPreparationCancelled() from exc
            finally:
                if dsm_loader is not None:
                    dsm_loader.data = None
            dsm_loader = None  # Retry reopens the file rather than reusing a failed handle.

    def _ask_dsm_alignment_recovery(self, details):
        msg = use_plugin_font(QtWidgets.QMessageBox(self))
        msg.setIcon(QtWidgets.QMessageBox.Icon.Warning)
        msg.setWindowTitle("DSM Preparation Problem")
        msg.setText("DSM could not be read or aligned to the analysis DEM.")
        msg.setInformativeText("Continue without DSM uses the specified runoff and velocity coefficients.")
        msg.setDetailedText(details)
        role = QtWidgets.QMessageBox.ButtonRole
        retry = msg.addButton("Retry", role.AcceptRole)
        proceed = msg.addButton("Continue without DSM", role.DestructiveRole)
        cancel = msg.addButton("Cancel", role.RejectRole)
        msg.setDefaultButton(retry)
        msg.setEscapeButton(cancel)
        msg.exec()
        clicked = msg.clickedButton()
        return "retry" if clicked is retry else "continue" if clicked is proceed else "cancel"

    def _analysis_lock_widgets(self):
        """解析中に操作を止める部品（結果やフォルダの扱いとぶつかるもの）。"""
        return [
            self.tabDataSettings,        # DEM/DSM の選択・CS Map Products・VS の書き出し
            self._grpAnalysisTypes,      # 解析の種類・流れ方向の方式
            self.tabParams,              # 解析パラメータ
            self._areaLimitControls,     # 面積の警告
            self.lblOutDir,              # 出力先
            self.chkOverwrite,
            self.chkSnapLastRun,
            self._grpDisplayMgmt,        # 解析番号の切り替え・地形レイヤーの表示・Export
        ]

    def _set_analysis_running(self, running):
        for w in self._analysis_lock_widgets():
            w.setEnabled(not running)
        self.btnRunAnalysis.setEnabled(not running and self._terrain_loader is not None)
        self.btnStopAnalysis.setEnabled(running)

    def _on_analysis_done(self, saved, cancelled, error, warning):
        """ワーカー終了時（メインスレッド）: 後片付けと、成功時の結果の確定・表示。"""
        ctx = self._analysis_ctx
        worker = self._analysis_worker
        self._analysis_ctx = None
        self._analysis_worker = None
        if worker is not None:
            if ctx is not None:
                ctx["flow_conditions"] = worker.flow_conditions
            worker.wait()  # done は run() の最後に届く。終わりきる前に破棄すると QGIS が落ちる
            worker.deleteLater()
        if ctx is None:
            return
        ctx["btn_prog"].finish()
        self._set_analysis_running(False)
        # 上書きロックの自動リトライ枠をリセット（この実行が cleanup を
        # 通過したので、次の実行はまた1回だけ黙って再試行できる）。
        self._overwrite_retried = False
        tmp_folder = ctx["tmp_folder"]
        is_overwrite = ctx["is_overwrite"]

        if cancelled or error or ctx.get("project_changed", False):
            # 中止（プロジェクトの切り替えを含む）・エラーでは途中のデータを残さない
            shutil.rmtree(tmp_folder, ignore_errors=True)
            self.lblAnalysisStatus.setVisible(True)
            if ctx["project_changed"]:
                self.lblAnalysisStatus.setText(
                    "Analysis cancelled because the project was changed.")
            elif cancelled:
                self.lblAnalysisStatus.setText("Analysis cancelled.")
            else:
                self.lblAnalysisStatus.setText(f"Analysis error: {error}")
            # 上書き時は事前クリーンアップで旧レイヤーを消しているので、
            # ボタン表示を現実（何も表示なし）に合わせる。プロジェクトが
            # 切り替わった後は、QGIS がレイヤーを消し参照もリセット済み。
            if is_overwrite and not ctx["project_changed"]:
                self._unload_terrain_group(reset_controls=True)
            return

        try:
            self._finish_analysis(ctx, saved, warning)
        except Exception as e:
            shutil.rmtree(tmp_folder, ignore_errors=True)
            self.lblAnalysisStatus.setVisible(True)
            self.lblAnalysisStatus.setText(f"Analysis error: {e}")

    def _finish_analysis(self, ctx, saved, warning):
        """計算が終わった一時フォルダを解析番号のフォルダに確定し、表示する。"""
        import json as _json
        import time as _time
        out_dir = ctx["out_dir"]
        tmp_folder = ctx["tmp_folder"]
        _p = ctx["params"]

        # 計算にかかった時間を次回の見積もり用に残す（同じ解析の組み合わせごと）
        _elapsed_s = ctx["prog"].elapsed()
        # 前回の結果を使い回した回は短く済むので、見積もりには使わない
        if ctx["n_cells"] > 0 and not ctx.get("reused"):
            self._save_analysis_rate(ctx["rate_key"], _elapsed_s * 1e6 / ctx["n_cells"])

        # ── ファイル数が確定したので解析番号を決定し tmp_folder を1回だけリネーム ──
        N = len(saved)
        analysis_number = self._format_analysis_number(ctx["seq"], N)
        folder = os.path.join(out_dir, analysis_number)

        # 解析条件を params.json に保存（リネーム前に tmp_folder へ書き込む）
        _params = {
            "dem_path": ctx["dem_path"],
            "analyses": [k for k in ("stability", "valley", "flow") if _p[k]],
            "dem_preparation": _p.get("dem_preparation", {}),
            # Snap to Last Run 用：計算した範囲・元の DEM/DSM・版
            "analysis_window": ctx.get("analysis_window"),
            "dem_signature": ctx.get("dem_signature"),
            "dsm_signature": ctx.get("dsm_signature"),
            "plugin_version": _p.get("plugin_version"),
        }
        _params = {k: v for k, v in _params.items() if v is not None}
        _cs = [k for k in ("cs_map", "cs_valley") if _p.get(k)]
        if _cs:
            _params["cs_products"] = _cs
        if _p["flow"]:
            _params.update({k: _p[k] for k in (
                "duration_h", "rainfall_mmh", "total_mm", "runoff", "velocity_coef")})
            _params["flow_coefficients"] = ctx["flow_conditions"]
        if _p["stability"]:
            _params.update({k: _p[k] for k in (
                "phi_deg", "c_kpa", "z_m", "m_sat", "fs_thresh")})
        if _p["valley"]:
            _params["flow_method"] = _p["flow_method"]
            _params.update({k: _p[k] for k in ("twi_thresh", "min_area", "valley_dem")})
        with open(os.path.join(tmp_folder, "params.json"), "w", encoding="utf-8") as _f:
            _json.dump(_params, _f, ensure_ascii=False, indent=2, allow_nan=False)

        # tmp_folder を最終フォルダ名に一括リネーム（inotify イベントを1回に集約）
        # 通常は上の事前クリーンアップで folder は存在しないが、番号衝突等の
        # 保険としてここでも「リネーム退避 → 無理なら rmtree」で退ける。
        if os.path.exists(folder):
            ctx["release_folder_layers"](folder)
            import gc as _gc
            from qgis.PyQt.QtCore import QCoreApplication as _QCA
            _gc.collect()
            _QCA.processEvents()
            _trash2 = os.path.join(
                out_dir, f".trash_{os.path.basename(folder)}_{int(_time.time())}")
            try:
                os.rename(folder, _trash2)
                shutil.rmtree(_trash2, ignore_errors=True)
            except OSError:
                for _attempt in range(10):
                    try:
                        shutil.rmtree(folder)
                        break
                    except (PermissionError, OSError):
                        if _attempt < 9:
                            _time.sleep(0.3)
                            _gc.collect()
                            _QCA.processEvents()
                        else:
                            raise
        os.rename(tmp_folder, folder)
        # 最後に成功した実行だけを記録。Clear・終了・失敗では更新しない。
        from .analysis_restore import save
        try:
            save(out_dir, ctx.get("restore_settings"), analysis_number)
        except (OSError, ValueError) as e:
            warning = (warning + "\n" if warning else "") + f"Could not save restore settings: {e}"
        # saved のパスを新フォルダに更新
        saved = [(label, os.path.join(folder, os.path.basename(p)), kind)
                 for label, p, kind in saved]
        # ── 解析完了後処理（コンボ更新・UI表示） ──
        # 解析番号コンボを更新して新番号を選択（解析完了後は最新が当該番号なのでそのまま）
        self._refresh_analysis_combo(select_latest=False)
        idx = self.cmbAnalysisNumber.findData(analysis_number)
        if idx >= 0:
            with QSignalBlocker(self.cmbAnalysisNumber):
                self.cmbAnalysisNumber.setCurrentIndex(idx)
            self._active_analysis_key = analysis_number
        # 解析の結果を見る段階に入ったので取得範囲の網目は隠す（上で選択の
        # 通知を止めているので _on_analysis_number_changed は通らない）
        self._set_coverage_suppressed(True)

        # 実行後、地形レイヤ表示を新解析の現実へ同期する。
        # 上書き: 表示は全部切る（ボタン・内部状態リセット）＝「消した」を明示。
        # 新規: 直前の表示状態を新解析へ引き継ぐ（セレクタ切替と同じ挙動）。
        # どちらも結果は全部グループに入れる（チェックは外したまま）。
        self._unload_terrain_group(reset_controls=True)
        self._create_terrain_group(analysis_number)
        if not ctx["is_overwrite"]:
            self._restore_terrain_display_state(ctx["pre_run_display_state"])
        # 作った CS Map / CS Valley を選択肢に出し、Set As Layer なら Tile Layer にする
        self._refresh_layer_combos()
        self._set_cs_product_as_layer(
            [k for k in ("cs_map", "cs_valley") if _p.get(k)])

        self._update_analysis_condition_label(analysis_number)
        names = ", ".join(n for n, _, _ in saved)
        self.lblAnalysisStatus.setVisible(True)
        _text = f"Done [{analysis_number}] in {self._format_duration(_elapsed_s)}: {names}"
        if ctx.get("reused"):
            _labels = {"stability": "Slope Stability", "valley": "Valley Terrain",
                       "flow": "Flow Estimation", "cs_map": "CS Map", "cs_valley": "CS Valley"}
            _text += "\nReused from the last run: " + ", ".join(
                _labels.get(k, k) for k in ctx["reused"])
        if warning:
            _text += f"\n{warning}"
        self.lblAnalysisStatus.setText(_text)
        if self.iface is not None:
            self.iface.mapCanvas().refresh()

    def _on_analysis_refetch_done(self, ok):
        """解析の前の DEM 取り直しが終わったとき: 取れていれば解析を始め直す。"""
        self.btnStopAnalysis.setEnabled(False)
        self.lblAnalysisStatus.setVisible(True)
        if getattr(self, "_analysis_refetch_stopped", False):
            # 取り直しの途中で Stop が押された（DEM の後の DSM の段階を含む）
            self._analysis_refetch_stopped = False
            self.lblAnalysisStatus.setText("Analysis cancelled.")
            return
        if ok and getattr(self, "_terrain_loader", None) is not None:
            self._analysis_after_refetch = True
            self._run_terrain_analysis()
            return
        # 取れなかった（中止・エラー）: 理由は DEM の欄と同じ文言を出す
        self.lblAnalysisStatus.setText(
            f"DEM fetch did not complete: {self.lblDemInfo.text()}")

    def _on_stop_analysis(self):
        # 解析の前の DEM 取り直し中なら、取得を止める（続く DSM の取得・解析もしない）
        if self._dem_worker is not None:
            self._analysis_refetch_stopped = True
            self._cancel_dem_job()
            self.btnStopAnalysis.setEnabled(False)
            self.lblAnalysisStatus.setText("Cancelling…")
            return
        worker = self._analysis_worker
        if worker is not None and worker.isRunning():
            worker.cancel()
            self.btnStopAnalysis.setEnabled(False)
            self.lblAnalysisStatus.setText("Cancelling…")

    def shutdown_analysis(self):
        """パネルを閉じる・プラグインを外すとき: 解析を中止して終わるのを待つ。

        スレッドを残したまま閉じると QGIS が落ちる原因になる。待ったあとの
        done は受け取らず（閉じた後の画面を触らないため）、ここで片付ける。
        """
        worker = self._analysis_worker
        ctx = self._analysis_ctx
        if worker is None:
            return
        try:
            worker.done.disconnect(self._on_analysis_done)
        except (TypeError, RuntimeError):
            pass
        worker.cancel()
        if worker.isRunning():
            worker.wait(30000)
        self._analysis_worker = None
        self._analysis_ctx = None
        if ctx is not None:
            shutil.rmtree(ctx["tmp_folder"], ignore_errors=True)
            ctx["btn_prog"].finish()
            self._set_analysis_running(False)

    def _confirm_close_during_analysis(self):
        """Ask before closing while analysis or its DEM refetch is active."""
        worker_active = self._analysis_worker is not None
        refetch_active = (
            self._dem_worker is not None
            and self.btnStopAnalysis.isEnabled()
        )
        if not worker_active and not refetch_active:
            return True

        message = (
            "Terrain analysis is still running.\n\n"
            "Closing Forestry Operations Lite will cancel the analysis "
            "and delete its incomplete results."
        )
        ctx = self._analysis_ctx
        if ctx is not None and ctx.get("is_overwrite"):
            message += (
                "\n\n[IMPORTANT] The previous analysis removed for this "
                "overwrite cannot be restored."
            )
        message += "\n\nClose and cancel the analysis?"

        parent = self._host_window or self
        answer = QtWidgets.QMessageBox.question(
            parent,
            "Analysis in progress",
            message,
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        return answer == QtWidgets.QMessageBox.StandardButton.Yes

    # ── 解析時間の見積もり（前回実績：100万セルあたりの秒数） ──
    # 時間は機械と解析の組み合わせで大きく違うので、固定値でなく前回の
    # 実測を QSettings に残して使う。DSM の有無は差が小さいので区別しない。

    def _analysis_rate_key(self):
        parts = []
        if self.chkStability.isChecked():
            parts.append("stability")
        if self.chkValley.isChecked():
            parts.append(
                "valley_mfd" if self.chkFlowMFD.isChecked()
                else "valley_dinf" if self.chkFlowDinf.isChecked()
                else "valley_d8")
        if self.chkFlow.isChecked():
            parts.append("flow")
        if self._cs_products_allowed() and (
                self.chkCsMap.isChecked() or self.chkCsValley.isChecked()):
            parts.append("cs")
        return "analysis_sec_per_mcell/" + "+".join(parts)

    def _load_analysis_rate(self, key):
        s = QSettings()
        s.beginGroup(self._SK)
        try:
            v = float(s.value(key, 0.0) or 0.0)
        except (TypeError, ValueError):
            v = 0.0
        s.endGroup()
        return v if v > 0 else None

    def _save_analysis_rate(self, key, sec_per_mcell):
        s = QSettings()
        s.beginGroup(self._SK)
        s.setValue(key, float(sec_per_mcell))
        s.endGroup()

    @staticmethod
    def _format_duration(seconds):
        s = int(round(max(0.0, seconds)))
        if s < 60:
            return f"{s} s"
        m, s = divmod(s, 60)
        if m < 60:
            return f"{m} min {s} s"
        h, m = divmod(m, 60)
        return f"{h} h {m} min"

    # ── 設定の保存・復元 ──────────────────────────────────────────

    _SK = "ForestryOperationsLite"  # QSettings グループキー

    def _restore_last_analysis_settings(self):
        """最後に成功した解析をプロジェクトごとに復元（終了時の Clear は無視）。"""
        from .analysis_restore import restore
        self._clear_dem_selection(clear_dsm=True)
        self._vs_fetch_bbox = None
        self._vs_las_paths = []
        self._vs_las_urls = {}
        self._set_coverage_suppressed(False)
        project_path = QgsProject.instance().fileName()
        if project_path:
            restore(self, self._terrain_output_dir(), project_path)

    def _on_project_read(self):
        """プロジェクトを開いた後にレイヤーコンボを再構築し、保存済み選択を復元する。"""
        self._refresh_layer_combos()
        self._load_settings()                          # QSettings フォールバック
        self._restore_last_analysis_settings()
        self._restore_layer_combos_from_project()      # プロジェクト設定を優先
        self._hold_previous_run_groups()  # 開くか聞くまで片付けない
        self._refresh_analysis_combo(select_latest=False)
        self._update_out_dir_label()
        self.apply_layer_display()
        # 開いたプロジェクトの場所へ一度だけ合わせる（ロックで解析範囲に
        # 固定しているときは動かさない）
        self._sync_main_to_preview(force=self._lock_analysis_extent is None)
        QTimer.singleShot(0, self._offer_previous_run)  # 前の解析のレイヤーが残っていれば聞く

    def _save_settings(self):
        """レイヤー設定・解析パラメータを QSettings に保存する。"""
        s = QSettings()
        s.beginGroup(self._SK)

        # DEM/DSM の復元記録は解析成功時だけ更新する。
        s.remove("dem_path")
        s.remove("dsm_path")
        s.setValue("flow_buffer_state", self._flow_buffer_state)
        s.setValue("flow_buffer_state_tc", self._flow_buffer_state_tc)

        # ── レイヤー設定（layer ID） ──
        s.setValue("bg_layer_id",   self.cmbBackgroundLayer.currentData() or "")
        s.setValue("tile_layer_id", self.cmbTileLayer.currentData() or "")
        s.setValue("gpkg_layer_id", self.cmbGpkgLayer.currentData() or "")
        s.setValue("bg_layer_name",   self.cmbBackgroundLayer.currentText() or "")
        s.setValue("tile_layer_name", self.cmbTileLayer.currentText() or "")
        s.setValue("gpkg_layer_name", self.cmbGpkgLayer.currentText() or "")
        s.setValue("tile_opacity",  self.spinTileOpacity.value())
        s.setValue("gpkg_opacity",  self.spinGpkgOpacity.value())
        s.setValue("bg_opacity",    self.spinBgOpacity.value())
        s.setValue("gpkg_vis",      self.btnGpkgLayerVis.isChecked())
        s.setValue("tile_vis",      self.btnTileLayerVis.isChecked())
        s.setValue("bg_vis",        self.btnBgLayerVis.isChecked())
        s.setValue("map_locked",    self.chkMapLock.isChecked())


        # ── 解析設定 ──
        s.setValue("opacity_stability",  self.spinOpacityStability.value())
        s.setValue("opacity_valley",     self.spinOpacityValley.value())
        s.setValue("opacity_wetland",    self.spinOpacityWetland.value())
        s.setValue("opacity_flow",       self.spinOpacityFlow.value())
        s.setValue("opacity_integrated", self.spinOpacityIntegrated.value())
        s.setValue("opacity_hillshade",   self.spinOpacityHillshade.value())
        s.setValue("opacity_elev_relief", self.spinOpacityElevRelief.value())
        s.setValue("filter_state_wetland", self._filter_state.get("wetland", "off"))
        s.setValue("filter_state_flow",    self._filter_state.get("flow", "off"))
        s.setValue("filter_state_flow_tc", self._filter_state_tc)
        s.setValue("chk_overwrite",       self.chkOverwrite.isChecked())
        s.setValue("chk_cs_map_add_tile", self.chkCsMapAddTile.isChecked())
        s.setValue("chk_cs_map",          self.chkCsMap.isChecked())
        s.setValue("chk_cs_valley",       self.chkCsValley.isChecked())
        s.setValue("chk_cs_prefer_valley", self.chkCsPreferValley.isChecked())
        s.setValue("chk_stability",       self.chkStability.isChecked())
        s.setValue("chk_valley",          self.chkValley.isChecked())
        s.setValue("chk_flow",            self.chkFlow.isChecked())
        s.setValue("chk_gen_hillshade",   self.chkGenHillshade.isChecked())
        s.setValue("chk_gen_elev_relief", self.chkGenElevRelief.isChecked())
        if self.chkFlowMFD.isChecked():
            s.setValue("flow_method", "mfd")
        elif self.chkFlowDinf.isChecked():
            s.setValue("flow_method", "dinf")
        else:
            s.setValue("flow_method", "d8")
        s.setValue("area_limit_idx",      self.cmbAreaLimit.currentIndex())

        # ── 解析パラメータ ──
        s.setValue("spin_phi_deg",     self.spinPhiDeg.value())
        s.setValue("spin_c_kpa",       self.spinCKpa.value())
        s.setValue("spin_zm",          self.spinZm.value())
        s.setValue("spin_m_sat",       self.spinMSat.value())
        s.setValue("spin_fs_thresh",   self.spinFsThresh.value())
        s.setValue("spin_twi_thresh",  self.spinTwiThresh.value())
        s.setValue("spin_min_area",    self.spinMinArea.value())
        s.setValue("spin_rainfall",    self.spinRainfall.value())
        s.setValue("spin_runoff",      self.spinRunoff.value())
        s.setValue("spin_total_rainfall",    self.spinTotalRainfall.value())
        s.setValue("spin_duration",          self.spinDuration.value())
        s.setValue("spin_velocity_coef",     self.spinVelocityCoef.value())

        s.endGroup()

    def _save_layer_settings_to_project(self):
        """レイヤーコンボの選択をQgsProjectプロパティに保存する（プロジェクト固有）。"""
        proj = QgsProject.instance()
        proj.writeEntry("ForestryOperationsLite", "bg_layer_id",
                        self.cmbBackgroundLayer.currentData() or "")
        proj.writeEntry("ForestryOperationsLite", "tile_layer_id",
                        self.cmbTileLayer.currentData() or "")
        proj.writeEntry("ForestryOperationsLite", "gpkg_layer_id",
                        self.cmbGpkgLayer.currentData() or "")
        proj.writeEntry("ForestryOperationsLite", "bg_layer_name",
                        self.cmbBackgroundLayer.currentText() or "")
        proj.writeEntry("ForestryOperationsLite", "tile_layer_name",
                        self.cmbTileLayer.currentText() or "")
        proj.writeEntry("ForestryOperationsLite", "gpkg_layer_name",
                        self.cmbGpkgLayer.currentText() or "")
        # 開き直して前の解析を「開く」ときに、表示ボタンの状態を戻すため
        import json as _json
        key = getattr(self, "_active_analysis_key", None)
        run = key if key and self._archive_name(key) is None else ""
        proj.writeEntry("ForestryOperationsLite", "display_run", run)
        proj.writeEntry("ForestryOperationsLite", "display_state",
                        _json.dumps(self._capture_terrain_display_state() if run else {}))

    def _find_layer_id_by_name(self, name, kind):
        if not name:
            return ""
        for layer in QgsProject.instance().mapLayers().values():
            if layer.name() != name:
                continue
            if kind == "raster" and layer.type() != layer.RasterLayer:
                continue
            if kind == "vector" and layer.type() != layer.VectorLayer:
                continue
            return layer.id()
        return ""

    def _restore_layer_combos_from_project(self):
        """QgsProjectプロパティからレイヤーコンボを復元する（QSettingsより優先）。"""
        proj = QgsProject.instance()
        for combo, key in [
            (self.cmbBackgroundLayer, "bg_layer_id"),
            (self.cmbTileLayer,       "tile_layer_id"),
            (self.cmbGpkgLayer,       "gpkg_layer_id"),
        ]:
            val, ok = proj.readEntry("ForestryOperationsLite", key, "")
            if ok and val:
                idx = combo.findData(val)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                    continue
                if val.startswith(_CS_MAP_CHOICE_PREFIX):
                    # 解析を選んでから出てくる。出てきたら選ぶ
                    self._cs_wanted[key] = val
                    continue
            # ID が見つからない場合は name で復元
            name_key = key.replace("_id", "_name")
            nval, okn = proj.readEntry("ForestryOperationsLite", name_key, "")
            if okn and nval:
                kind = "vector" if key.startswith("gpkg") else "raster"
                lid = self._find_layer_id_by_name(nval, kind)
                if lid:
                    idx = combo.findData(lid)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)

    def _restore_layer_combos_if_unset(self):
        """レイヤが後から読み込まれる場合に、未選択コンボだけ再復元する。"""
        proj = QgsProject.instance()
        s = QSettings()
        s.beginGroup(self._SK)
        try:
            for combo, key in [
                (self.cmbBackgroundLayer, "bg_layer_id"),
                (self.cmbTileLayer,       "tile_layer_id"),
                (self.cmbGpkgLayer,       "gpkg_layer_id"),
            ]:
                if combo.currentData():
                    continue
                val, ok = proj.readEntry("ForestryOperationsLite", key, "")
                if ok and val:
                    idx = combo.findData(val)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)
                        continue
                name_key = key.replace("_id", "_name")
                nval, okn = proj.readEntry("ForestryOperationsLite", name_key, "")
                if okn and nval:
                    kind = "vector" if key.startswith("gpkg") else "raster"
                    lid = self._find_layer_id_by_name(nval, kind)
                    if lid:
                        idx = combo.findData(lid)
                        if idx >= 0:
                            combo.setCurrentIndex(idx)
                            continue
                saved = s.value(key, "")
                if saved:
                    idx = combo.findData(saved)
                    if idx >= 0:
                        combo.setCurrentIndex(idx)
                        continue
                sname = s.value(name_key, "")
                if sname:
                    kind = "vector" if key.startswith("gpkg") else "raster"
                    lid = self._find_layer_id_by_name(sname, kind)
                    if lid:
                        idx = combo.findData(lid)
                        if idx >= 0:
                            combo.setCurrentIndex(idx)
        finally:
            s.endGroup()

    def _load_settings(self):
        """保存済み設定を復元する。コンボボックスはレイヤーが存在する場合のみ復元。"""
        s = QSettings()
        s.beginGroup(self._SK)

        def b(key, default=True):
            v = s.value(key, default)
            return v if isinstance(v, bool) else str(v).lower() not in ("false", "0", "")

        def f(key, default=0.0):
            try:
                return float(s.value(key, default))
            except (TypeError, ValueError):
                return default

        def i(key, default=0):
            try:
                return int(s.value(key, default))
            except (TypeError, ValueError):
                return default

        def restore_combo(combo, key):
            saved = s.value(key, "")
            if saved:
                idx = combo.findData(saved)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                elif saved.startswith(_CS_MAP_CHOICE_PREFIX):
                    self._cs_wanted[key] = saved  # 解析を選んでから出てくる

        # DEM/DSM は終了時の共通設定ではなく、プロジェクトの成功記録から復元する。
        _fb = s.value("flow_buffer_state", "off")
        if _fb in ("off", "weak", "strong"):
            self._flow_buffer_state = _fb
        _fb_v = s.value("flow_buffer_state_tc", "off")
        if _fb_v in ("off", "weak", "strong"):
            self._flow_buffer_state_tc = _fb_v
        self._sync_flow_aux_controls()

        # ── レイヤー設定 ──
        restore_combo(self.cmbBackgroundLayer, "bg_layer_id")
        restore_combo(self.cmbTileLayer,       "tile_layer_id")
        restore_combo(self.cmbGpkgLayer,       "gpkg_layer_id")
        self.spinTileOpacity.setValue(i("tile_opacity", 60))
        self.spinGpkgOpacity.setValue(i("gpkg_opacity", 100))
        self.spinBgOpacity.setValue(i("bg_opacity", 100))
        self.btnGpkgLayerVis.setChecked(b("gpkg_vis", True))
        self.btnTileLayerVis.setChecked(b("tile_vis", True))
        self.btnBgLayerVis.setChecked(b("bg_vis", True))
        self.chkMapLock.setChecked(b("map_locked", False))


        # ── 解析設定 ──
        self.spinOpacityStability.setValue( i("opacity_stability",  70))
        self.spinOpacityValley.setValue(    i("opacity_valley",     70))
        self.spinOpacityWetland.setValue(   i("opacity_wetland",    70))
        self.spinOpacityFlow.setValue(      i("opacity_flow",       70))
        self.spinOpacityIntegrated.setValue(i("opacity_integrated", 70))
        self.spinOpacityHillshade.setValue( i("opacity_hillshade",   60))
        self.spinOpacityElevRelief.setValue(i("opacity_elev_relief", 60))
        for _fkey, _fbtn in (("wetland", self.btnFilterWetland), ("flow", self.btnFilterFlow)):
            _fval = s.value(f"filter_state_{_fkey}", "off")
            if _fval in ("off", "low", "mid"):
                self._filter_state[_fkey] = _fval
                _fbtn.setText(_fval)
        _fv = s.value("filter_state_flow_tc", "off")
        if _fv in ("off", "low", "mid"):
            self._filter_state_tc = _fv
        self._sync_flow_aux_controls()
        self.chkOverwrite.setChecked(    b("chk_overwrite",   True))
        self.chkCsMapAddTile.setChecked(b("chk_cs_map_add_tile", True))
        self.chkCsMap.setChecked(b("chk_cs_map", False))
        self.chkCsValley.setChecked(b("chk_cs_valley", False))
        self.chkCsPreferValley.setChecked(b("chk_cs_prefer_valley", False))
        self.chkStability.setChecked(    b("chk_stability",   True))
        self.chkValley.setChecked(       b("chk_valley",      True))
        self.chkFlow.setChecked(         b("chk_flow",        False))
        self.chkGenHillshade.setChecked( b("chk_gen_hillshade",   False))
        self.chkGenElevRelief.setChecked(b("chk_gen_elev_relief", False))
        _flow_method = str(s.value("flow_method", "d8")).lower()
        if _flow_method == "mfd":
            self.chkFlowMFD.setChecked(True)
        elif _flow_method == "dinf":
            self.chkFlowDinf.setChecked(True)
        else:
            self.chkFlowD8.setChecked(True)
        self.cmbAreaLimit.setCurrentIndex(i("area_limit_idx", 1))

        # ── 解析パラメータ ──
        self.spinPhiDeg.setValue(    f("spin_phi_deg",     30.0))
        self.spinCKpa.setValue(      f("spin_c_kpa",        3.0))
        self.spinZm.setValue(        f("spin_zm",           0.5))
        self.spinMSat.setValue(      f("spin_m_sat",        0.5))
        self.spinFsThresh.setValue(  f("spin_fs_thresh",    1.2))
        self.spinTwiThresh.setValue( f("spin_twi_thresh",   8.0))
        self.spinMinArea.setValue(   f("spin_min_area",  1000.0))
        self.spinRainfall.setValue(       f("spin_rainfall",        50.0))
        self.spinRunoff.setValue(         f("spin_runoff",           0.8))
        self.spinTotalRainfall.setValue(  f("spin_total_rainfall",   100.0))
        self.spinDuration.setValue(       f("spin_duration",          6.0))
        self.spinVelocityCoef.setValue(   f("spin_velocity_coef",     0.3))

        s.endGroup()
        self._update_cs_products_state()

    def closeEvent(self, event):
        if not self._confirm_close_during_analysis():
            event.ignore()
            return
        # 解析中・DEM 取得中なら中止して終わるのを待つ（スレッドを残して閉じない）
        self.shutdown_analysis()
        self._shutdown_dem_job()
        self._shutdown_side_jobs()
        self._save_settings()
        self._save_layer_settings_to_project()  # レイヤー設定をプロジェクトにも保存
        # 解析のグループは残す（閉じた後もメインの地図で見られる）。片付けるのは
        # Close Run・新しく解析を始める・ほかの解析を選んだとき。
        # 流量の Buffer（メモリ上で作るもの）は FOL を開いている間だけなので外す
        # （開き直すとボタンの状態から作り直す）
        self._remove_run_flow_buffers()
        self._expand_run_group_in_panel()
        self._release_cs_map_layers(force=True)
        for signal in (QgsProject.instance().layersAdded, QgsProject.instance().layersRemoved):
            try:
                signal.disconnect(self._refresh_layer_combos)
            except Exception:  # nosec B110
                pass
        try:
            QgsProject.instance().readProject.disconnect(self._on_project_read)
        except Exception:  # nosec B110
            pass
        try:
            QgsProject.instance().projectSaved.disconnect(self._update_out_dir_label)
        except Exception:  # nosec B110
            pass
        try:
            QgsProject.instance().projectSaved.disconnect(self._save_layer_settings_to_project)
        except Exception:  # nosec B110
            pass
        try:
            QgsProject.instance().cleared.disconnect(self._on_project_cleared)
        except Exception:  # nosec B110
            pass
        try:
            QtWidgets.QApplication.instance().applicationStateChanged.disconnect(
                self._on_application_state_changed)
        except Exception:  # nosec B110
            pass
        if self.iface is not None:
            try:
                self.iface.mapCanvas().destinationCrsChanged.disconnect(self._on_main_crs_changed)
            except Exception:  # nosec B110
                pass
        # 開き直したときに initialize_window_mode でつなぎ直す
        self._project_signals_connected = False
        self._restore_base_layer_opacity()
        self.closingPlugin.emit()
        event.accept()
