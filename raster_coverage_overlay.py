# -*- coding: utf-8 -*-
"""Lightweight DEM/DSM coverage hatching for the FOL preview canvas.

DEM and DSM use opposite single-line directions.  Each remains easy to see
on its own; where both rasters overlap, the two directions form a grid.  The
lines are generated only around the visible canvas extent so large rasters do
not create a large persistent vector layer.
"""

import math

from qgis.core import (
    Qgis,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsGeometry,
    QgsLineSymbol,
    QgsPointXY,
    QgsProject,
    QgsSimpleLineSymbolLayer,
)
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtGui import QColor


# Wider than QLAE's source-coverage mesh so the map behind it remains legible.
SPACING_PX = 20
LINE_PX = 0.8
OUTLINE_PX = 1.0
COVERAGE_HALO_PX = 0.08
COVERAGE_HALO_COLOR = "#e6e6e6"


def _line_symbol(color, width):
    layer = QgsSimpleLineSymbolLayer(color, width)
    layer.setWidthUnit(Qgis.RenderUnit.Pixels)
    return QgsLineSymbol([layer])


def loader_footprint(loader):
    """Return ``(polygon, CRS)`` for a DEMLoader-like object, else ``None``."""
    if loader is None:
        return None
    gt = getattr(loader, "gt", None)
    crs_wkt = getattr(loader, "crs_wkt", None)
    if gt is None or len(gt) != 6 or not crs_wkt:
        return None

    dataset = getattr(loader, "_ds", None)
    data = getattr(loader, "data", None)
    if dataset is not None:
        columns = int(dataset.RasterXSize)
        rows = int(dataset.RasterYSize)
    elif data is not None and getattr(data, "ndim", 0) == 2:
        rows, columns = map(int, data.shape)
    else:
        return None
    if rows <= 0 or columns <= 0:
        return None

    def point(column, row):
        x = gt[0] + column * gt[1] + row * gt[2]
        y = gt[3] + column * gt[4] + row * gt[5]
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("Non-finite raster footprint")
        return QgsPointXY(x, y)

    try:
        ring = [point(0, 0), point(columns, 0), point(columns, rows),
                point(0, rows)]
    except (TypeError, ValueError):
        return None
    ring.append(QgsPointXY(ring[0]))

    crs = QgsCoordinateReferenceSystem()
    crs.createFromWkt(crs_wkt)
    if not crs.isValid():
        return None
    return QgsGeometry.fromPolygonXY([ring]), crs


class RasterCoverageOverlay:
    """Draw diagonal coverage lines and an outline over a geometry.

    DEM/DSM callers use one direction and a raster loader.  The pre-fetch
    availability guide uses both directions and a provider coverage geometry.
    """

    def __init__(self, canvas, color, direction=None, spacing_px=SPACING_PX,
                 directions=None, line_halo_color=None, line_halo_px=0.0):
        if directions is None:
            directions = (direction,)
        directions = tuple(directions)
        if not directions or any(value not in (-1, 1) for value in directions):
            raise ValueError("directions must contain only -1 and 1")
        self._canvas = canvas
        self._directions = directions
        self._direction = directions[0]  # compatibility for existing callers/tests
        self._spacing_px = spacing_px
        # 描く範囲。取得元ごとの組（group）に分け、組の中は
        # (QgsGeometry, QgsCoordinateReferenceSystem) を並べて持つ（座標系の
        # 違う範囲を一度に描くため）。組ごとに別々に描くので、重なった所は
        # 線が二重になって濃く、重ならない所は薄く出る。枠線も組ごとに描き、
        # 合わせて一つにしないので、どの組の枠線も消えない。
        self._groups = []
        # 組ごとの線の向き（None はこの網目の向き）。長野の砂防課・林務部の
        # ように種類の重なる取得元は一方向ずつにし、重なった所だけ網目になる。
        self._group_directions = []
        self._exclusions = ()
        # 解析を見ている間は描かない。範囲の更新は受け付けて覚えておき、
        # 戻したときに最新の範囲で描く。
        self._suppressed = False

        line_color = QColor(color)
        line_color.setAlpha(145)
        outline_color = QColor(color)
        outline_color.setAlpha(205)
        self._line_halo = None
        if line_halo_color is not None and line_halo_px > 0:
            halo_color = QColor(line_halo_color)
            self._line_halo = QgsRubberBand(canvas, Qgis.GeometryType.Line)
            self._line_halo.setSymbol(
                _line_symbol(halo_color, LINE_PX + 2.0 * line_halo_px))
        self._lines = QgsRubberBand(canvas, Qgis.GeometryType.Line)
        self._lines.setSymbol(_line_symbol(line_color, LINE_PX))
        self._outline = QgsRubberBand(canvas, Qgis.GeometryType.Line)
        self._outline.setSymbol(_line_symbol(outline_color, OUTLINE_PX))

        self._timer = QTimer(canvas)
        self._timer.setSingleShot(True)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.redraw)
        canvas.extentsChanged.connect(self._timer.start)

    def set_loader(self, loader):
        footprint = loader_footprint(loader)
        if footprint is None:
            self.reset()
            return
        self.set_geometry(*footprint)

    def set_geometry(self, geometry, crs):
        """Set an arbitrary coverage shape and its CRS."""
        self.set_pieces(((geometry, crs),))

    def set_pieces(self, pieces):
        """Set one coverage area made of shapes, each with its own CRS."""
        self.set_groups((pieces,))

    def set_groups(self, groups, directions=None):
        """Set coverage areas drawn separately (one per source).

        Each group is a list of (geometry, CRS) pairs.  Where groups overlap
        the lines are drawn twice and look darker; every group keeps its
        own outline.  ``directions`` gives each group its own line
        directions (a tuple of -1/1, or None for this overlay's).
        """
        groups = list(groups)
        if directions is None:
            directions = [None] * len(groups)
        kept = []
        kept_directions = []
        for pieces, group_directions in zip(groups, directions):
            pieces = [(QgsGeometry(geometry), crs) for geometry, crs in pieces
                      if geometry is not None and not geometry.isEmpty()
                      and crs is not None and crs.isValid()]
            if pieces:
                kept.append(pieces)
                kept_directions.append(tuple(group_directions) if group_directions else None)
        if not kept:
            self.reset()
            return
        self._groups = kept
        self._group_directions = kept_directions
        self.redraw()

    def set_exclusion_loaders(self, loaders, pieces=()):
        """Hide this guide beneath already fetched raster footprints.

        ``pieces`` adds fetched areas given as (geometry, CRS) pairs.
        """
        exclusions = [loader_footprint(loader) for loader in loaders if loader is not None]
        exclusions.extend(pieces)
        self._exclusions = tuple(piece for piece in exclusions if piece is not None)
        self.redraw()

    def set_suppressed(self, suppressed):
        """Hide the mesh without forgetting its shape (True), or draw it again."""
        suppressed = bool(suppressed)
        if suppressed == self._suppressed:
            return
        self._suppressed = suppressed
        self.redraw()

    def reset(self):
        self._groups = []
        self._group_directions = []
        if self._line_halo is not None:
            self._line_halo.reset(Qgis.GeometryType.Line)
        self._lines.reset(Qgis.GeometryType.Line)
        self._outline.reset(Qgis.GeometryType.Line)

    def redraw(self):
        if self._line_halo is not None:
            self._line_halo.reset(Qgis.GeometryType.Line)
        self._lines.reset(Qgis.GeometryType.Line)
        self._outline.reset(Qgis.GeometryType.Line)
        if self._suppressed or not self._groups:
            return

        extent = self._canvas.extent()
        map_units_per_pixel = self._canvas.mapUnitsPerPixel()
        if extent.isEmpty() or map_units_per_pixel <= 0:
            return
        canvas_crs = self._canvas.mapSettings().destinationCrs()
        view = extent.buffered(map_units_per_pixel * self._spacing_px * 2)
        spacing = map_units_per_pixel * self._spacing_px
        grids = {}

        def grid_for(directions):
            if directions not in grids:
                polylines = []
                for direction in directions:
                    polylines.extend(
                        self._diagonal_lines(view, spacing, direction).asMultiPolyline())
                grids[directions] = QgsGeometry.fromMultiPolylineXY(polylines)
            return grids[directions]

        # The yellow pre-fetch mesh remains only where data has not already
        # been fetched.  Blue DEM and green DSM footprints therefore stay
        # legible instead of forming a three-colour grid.
        excluded = (self._union_in(self._exclusions, canvas_crs)
                    if self._exclusions else None)

        outlines = []
        lines = []
        directions_list = self._group_directions or [None] * len(self._groups)
        for pieces, group_directions in zip(self._groups, directions_list):
            grid = grid_for(group_directions or self._directions)
            area = self._union_in(pieces, canvas_crs)
            if area is None or area.isEmpty():
                continue
            if excluded is not None and not excluded.isEmpty():
                area = area.difference(excluded)
                if area.isEmpty():
                    continue
            visible_area = area.clipped(view)
            if visible_area.isEmpty():
                continue
            boundary = visible_area.constGet().boundary()
            if boundary is not None:
                outlines.append(QgsGeometry(boundary))
            clipped = grid.intersection(visible_area)
            if not clipped.isEmpty():
                lines.append(clipped)
        if not outlines and not lines:
            return
        # 組ごとの線・枠線は合わせず、部分として並べる（重なりは二重に描く）
        if outlines:
            self._outline.setToGeometry(QgsGeometry.collectGeometry(outlines))
        if lines:
            collected = QgsGeometry.collectGeometry(lines)
            if self._line_halo is not None:
                self._line_halo.setToGeometry(collected)
            self._lines.setToGeometry(collected)

    @staticmethod
    def _union_in(pieces, canvas_crs):
        """Union of (geometry, CRS) pieces in the canvas CRS; None if none."""
        parts = []
        for geometry, crs in pieces:
            part = QgsGeometry(geometry)
            try:
                if crs.isValid() and canvas_crs.isValid() and crs != canvas_crs:
                    part.transform(QgsCoordinateTransform(
                        crs, canvas_crs, QgsProject.instance().transformContext()))
            except QgsCsException:
                continue
            if not part.isEmpty():
                parts.append(part)
        if not parts:
            return None
        return parts[0] if len(parts) == 1 else QgsGeometry.unaryUnion(parts)

    @staticmethod
    def _diagonal_lines(box, spacing, direction):
        """Return fixed-grid parallel lines across ``box``."""
        offset_spacing = spacing * math.sqrt(2.0)
        corners = [
            box.yMinimum() - direction * box.xMinimum(),
            box.yMaximum() - direction * box.xMinimum(),
            box.yMinimum() - direction * box.xMaximum(),
            box.yMaximum() - direction * box.xMaximum(),
        ]
        first = math.floor(min(corners) / offset_spacing)
        last = math.ceil(max(corners) / offset_spacing)
        lines = []
        for index in range(first, last + 1):
            intercept = index * offset_spacing
            lines.append([
                QgsPointXY(box.xMinimum(), direction * box.xMinimum() + intercept),
                QgsPointXY(box.xMaximum(), direction * box.xMaximum() + intercept),
            ])
        return QgsGeometry.fromMultiPolylineXY(lines)
