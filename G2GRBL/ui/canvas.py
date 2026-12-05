from __future__ import annotations

import math
from enum import Enum
from typing import Iterable, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QGraphicsEllipseItem,
    QGraphicsLineItem,
    QGraphicsPathItem,
    QGraphicsScene,
    QGraphicsView,
)
from shapely.geometry import (
    GeometryCollection,
    LinearRing,
    LineString,
    MultiLineString,
    MultiPolygon,
    Polygon,
)
from shapely.geometry.base import BaseGeometry

from core.models import JobSettings, ProcessedJob, ProcessMode

# Чистые непрозрачные цвета предпросмотра (совпадают 1:1 с кружками легенды)
COLOR_LB_COPPER = "#c47335"        # Остаётся (дорожки)
COLOR_LB_BURN_DARK = "#26362d"     # Выжигается (тёмная тема)
COLOR_LB_BURN_LIGHT = "#334155"    # Выжигается (светлая тема)
COLOR_LB_ISO = "#0284c7"           # Изоляция C01
COLOR_LB_ISO_DARK = "#38bdf8"      # Изоляция C01 (тёмная тема)
COLOR_LB_HOLES_C03 = "#16a34a"     # Отверстия C03 (светлая)
COLOR_LB_HOLES_C03_DARK = "#00e000"
COLOR_LB_CUT_C02 = "#ef4444"       # Контур C02
COLOR_LB_FRAME_T1 = "#f36926"      # Рамка T1

COLOR_RAW_COPPER = "#d97736"       # Медь
COLOR_RAW_DRILL = "#0ea5e9"        # Отверстия
COLOR_SPOT_COMP = "#1e88a8"        # Расширение меди (+пятно/2)
COLOR_SPOT_DRILL = "#eab308"       # Сверло (исходный диаметр)
COLOR_SPOT_DRILL_DARK = "#facc15"
COLOR_SPOT_BURN_HOLE = "#22c55e"   # Отверстие (-пятно/2)

MILS_PER_MM = 1000.0 / 25.4


def mm_to_mil(mm_val: float) -> float:
    return mm_val * MILS_PER_MM


class PreviewMode(str, Enum):
    RAW_COPPER_DRILL = "raw_copper_drill"   # Оригинал
    LIGHTBURN_RESULT = "lightburn_result"   # Результат
    SPOT_COMPARISON = "spot_comparison"     # До/После


def shapely_polygons_to_qpath(geom: BaseGeometry) -> QPainterPath:
    """
    Конвертирует Polygon / MultiPolygon в QPainterPath.
    Ось Y инвертируется (y_scene = -y_cad), чтобы ось +Y платы смотрела вверх на экране.
    """
    path = QPainterPath()
    path.setFillRule(Qt.FillRule.OddEvenFill)
    if geom is None or geom.is_empty:
        return path

    def _add_poly(poly: Polygon) -> None:
        if poly.is_empty:
            return
        ext = [QPointF(x, -y) for x, y in poly.exterior.coords]
        if len(ext) >= 3:
            path.addPolygon(QPolygonF(ext))
            path.closeSubpath()
        for ring in poly.interiors:
            pts = [QPointF(x, -y) for x, y in ring.coords]
            if len(pts) >= 3:
                path.addPolygon(QPolygonF(pts))
                path.closeSubpath()

    if isinstance(geom, Polygon):
        _add_poly(geom)
    elif isinstance(geom, MultiPolygon):
        for p in geom.geoms:
            _add_poly(p)
    elif isinstance(geom, GeometryCollection):
        for g in geom.geoms:
            if isinstance(g, (Polygon, MultiPolygon)):
                path.addPath(shapely_polygons_to_qpath(g))
    return path


def shapely_lines_to_qpath(geoms: Iterable[BaseGeometry]) -> QPainterPath:
    """Конвертирует набор линий/колец Shapely в QPainterPath (y_scene = -y_cad)."""
    path = QPainterPath()

    def _add_geom(g: BaseGeometry) -> None:
        if g is None or g.is_empty:
            return
        if isinstance(g, (LineString, LinearRing)):
            coords = list(g.coords)
            if len(coords) < 2:
                return
            path.moveTo(coords[0][0], -coords[0][1])
            for x, y in coords[1:]:
                path.lineTo(x, -y)
        elif isinstance(g, MultiLineString):
            for sub in g.geoms:
                _add_geom(sub)
        elif isinstance(g, Polygon):
            _add_geom(g.exterior)
            for r in g.interiors:
                _add_geom(r)
        elif isinstance(g, (MultiPolygon, GeometryCollection)):
            for sub in g.geoms:
                _add_geom(sub)

    for item in geoms:
        _add_geom(item)
    return path


class PcbPreviewCanvas(QGraphicsView):
    cursorMovedMm = Signal(float, float)
    # (p1_mm, p2_mm, is_finalized) — координаты в мм (x, y) или None при сбросе
    measurementUpdated = Signal(object, object, bool)
    measureToolExited = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)

        self.setRenderHints(
            QPainter.RenderHint.Antialiasing
            | QPainter.RenderHint.SmoothPixmapTransform
            | QPainter.RenderHint.TextAntialiasing
        )
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.FullViewportUpdate)
        self.setMouseTracking(True)

        self._light_theme: bool = False
        self._preview_mode: PreviewMode = PreviewMode.LIGHTBURN_RESULT
        self._show_grid: bool = True
        self._panning_aux: bool = False
        self._last_pan_pos = None
        self._has_fitted_once: bool = False
        self._current_job: Optional[ProcessedJob] = None
        self._current_settings: Optional[JobSettings] = None

        # Состояние инструмента «Измерить точка-точка»
        self._measure_active: bool = False
        self._measure_p1: Optional[Tuple[float, float]] = None
        self._measure_p2: Optional[Tuple[float, float]] = None
        self._measure_finalized: bool = False
        self._measure_items: list = []

        self._apply_canvas_bg()
        self.scale(25.0, 25.0)

    @property
    def is_light_theme(self) -> bool:
        return self._light_theme

    @property
    def is_measure_active(self) -> bool:
        return self._measure_active

    def get_theme_colors(self) -> dict:
        if self._light_theme:
            return {
                "lb_copper": COLOR_LB_COPPER,
                "lb_burn": COLOR_LB_BURN_LIGHT,
                "lb_iso": COLOR_LB_ISO,
                "lb_holes": COLOR_LB_HOLES_C03,
                "lb_cut": COLOR_LB_CUT_C02,
                "lb_t1": COLOR_LB_FRAME_T1,
                "raw_copper": COLOR_RAW_COPPER,
                "raw_drill": COLOR_RAW_DRILL,
                "spot_comp": COLOR_SPOT_COMP,
                "spot_drill": COLOR_SPOT_DRILL,
                "spot_hole": COLOR_SPOT_BURN_HOLE,
            }
        return {
            "lb_copper": COLOR_LB_COPPER,
            "lb_burn": COLOR_LB_BURN_DARK,
            "lb_iso": COLOR_LB_ISO_DARK,
            "lb_holes": COLOR_LB_HOLES_C03_DARK,
            "lb_cut": COLOR_LB_CUT_C02,
            "lb_t1": COLOR_LB_FRAME_T1,
            "raw_copper": COLOR_RAW_COPPER,
            "raw_drill": COLOR_RAW_DRILL,
            "spot_comp": COLOR_SPOT_COMP,
            "spot_drill": COLOR_SPOT_DRILL_DARK,
            "spot_hole": COLOR_SPOT_BURN_HOLE,
        }

    def set_light_theme(self, light: bool) -> None:
        if self._light_theme != light:
            self._light_theme = light
            self._apply_canvas_bg()
            self._rebuild_scene()
            self.viewport().update()

    def _apply_canvas_bg(self) -> None:
        bg = "#ffffff" if self._light_theme else "#141820"
        self.setBackgroundBrush(QBrush(QColor(bg)))

    def set_measure_mode(self, active: bool) -> None:
        self._measure_active = active
        if active:
            self.setDragMode(QGraphicsView.DragMode.NoDrag)
            self.setCursor(Qt.CursorShape.CrossCursor)
            self._measure_p1 = None
            self._measure_p2 = None
            self._measure_finalized = False
            self._update_measure_graphics()
            self.measurementUpdated.emit(None, None, False)
        else:
            self.clear_measurement()
            self.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
            self.unsetCursor()

    def clear_measurement(self) -> None:
        self._measure_p1 = None
        self._measure_p2 = None
        self._measure_finalized = False
        self._clear_measure_items()
        self.measurementUpdated.emit(None, None, False)

    def _clear_measure_items(self) -> None:
        for it in self._measure_items:
            if it.scene() is self._scene:
                self._scene.removeItem(it)
        self._measure_items.clear()

    def _update_measure_graphics(self) -> None:
        self._clear_measure_items()
        if self._measure_p1 is None:
            return

        x1, y1 = self._measure_p1
        x2, y2 = self._measure_p2 if self._measure_p2 is not None else (x1, y1)

        main_col = "#7c3aed" if self._light_theme else "#f472b6"
        comp_col = "#64748b" if self._light_theme else "#94a3b8"

        # Проекции ΔX и ΔY (пунктир прямоугольного треугольника)
        pen_proj = self._make_cosmetic_pen(comp_col, Qt.PenStyle.DashLine)
        lx = QGraphicsLineItem(x1, -y1, x2, -y1)
        lx.setPen(pen_proj)
        lx.setZValue(50)
        self._scene.addItem(lx)
        self._measure_items.append(lx)

        ly = QGraphicsLineItem(x2, -y1, x2, -y2)
        ly.setPen(pen_proj)
        ly.setZValue(50)
        self._scene.addItem(ly)
        self._measure_items.append(ly)

        # Прямая линия точка 1 -> точка 2
        pen_main = self._make_cosmetic_pen(main_col, Qt.PenStyle.SolidLine)
        lmain = QGraphicsLineItem(x1, -y1, x2, -y2)
        lmain.setPen(pen_main)
        lmain.setZValue(51)
        self._scene.addItem(lmain)
        self._measure_items.append(lmain)

        # Маркеры точек (масштабируются под текущий зум, чтобы всегда выглядеть аккуратно)
        lod = max(abs(self.transform().m11()), 1.0)
        r_world = 4.5 / lod
        for px, py in ((x1, y1), (x2, y2)):
            dot = QGraphicsEllipseItem(px - r_world, -py - r_world, r_world * 2, r_world * 2)
            dot.setPen(self._make_cosmetic_pen(main_col))
            dot.setBrush(QBrush(QColor(main_col)))
            dot.setZValue(52)
            self._scene.addItem(dot)
            self._measure_items.append(dot)

    def set_preview_mode(self, mode: PreviewMode) -> None:
        if self._preview_mode != mode:
            self._preview_mode = mode
            self._rebuild_scene()

    def set_show_grid(self, show: bool) -> None:
        self._show_grid = show
        self.viewport().update()

    def update_job(
        self,
        job: Optional[ProcessedJob],
        settings: Optional[JobSettings],
        auto_fit: bool = False,
    ) -> None:
        self._current_job = job
        self._current_settings = settings
        self._rebuild_scene()
        if auto_fit or (not self._has_fitted_once and job is not None and job.width_mm > 0):
            self.fit_board()
            self._has_fitted_once = True

    def fit_board(self) -> None:
        if self._current_job is None or self._current_job.board_poly.is_empty:
            return
        minx, miny, maxx, maxy = self._current_job.board_poly.bounds
        rect = QRectF(minx, -maxy, max(maxx - minx, 0.1), max(maxy - miny, 0.1))
        margin_x = max(rect.width() * 0.08, 1.0)
        margin_y = max(rect.height() * 0.08, 1.0)
        padded = rect.adjusted(-margin_x, -margin_y, margin_x, margin_y)
        self.fitInView(padded, Qt.AspectRatioMode.KeepAspectRatio)
        if self._measure_p1 is not None:
            self._update_measure_graphics()

    def drawBackground(self, painter: QPainter, rect: QRectF) -> None:
        super().drawBackground(painter, rect)
        if not self._show_grid:
            return

        lod = self.transform().m11()
        if lod >= 12.0:
            minor_step, major_step = 1.0, 5.0
        elif lod >= 3.0:
            minor_step, major_step = 5.0, 25.0
        else:
            minor_step, major_step = 10.0, 50.0

        left = int(rect.left() // minor_step) * minor_step
        right = rect.right()
        top = int(rect.top() // minor_step) * minor_step
        bottom = rect.bottom()

        if self._light_theme:
            pen_minor = QPen(QColor("#eef2f6"), 0)
            pen_major = QPen(QColor("#cbd5e1"), 0)
            pen_axis = QPen(QColor("#94a3b8"), 0)
        else:
            pen_minor = QPen(QColor("#1e2532"), 0)
            pen_major = QPen(QColor("#2b3548"), 0)
            pen_axis = QPen(QColor("#3d4f6d"), 0)

        x = left
        max_lines = 600
        count = 0
        while x <= right and count < max_lines:
            if abs(x) < 1e-6:
                painter.setPen(pen_axis)
            elif abs(round(x / major_step) * major_step - x) < 1e-5:
                painter.setPen(pen_major)
            else:
                painter.setPen(pen_minor)
            painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            x += minor_step
            count += 1

        y = top
        count = 0
        while y <= bottom and count < max_lines:
            if abs(y) < 1e-6:
                painter.setPen(pen_axis)
            elif abs(round(y / major_step) * major_step - y) < 1e-5:
                painter.setPen(pen_major)
            else:
                painter.setPen(pen_minor)
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            y += minor_step
            count += 1

    def _add_path_item(
        self,
        path: QPainterPath,
        fill: Optional[QColor] = None,
        pen: Optional[QPen] = None,
        z: float = 0.0,
    ) -> Optional[QGraphicsPathItem]:
        if path.isEmpty():
            return None
        item = QGraphicsPathItem(path)
        item.setBrush(QBrush(fill) if fill is not None else QBrush(Qt.BrushStyle.NoBrush))
        item.setPen(pen if pen is not None else QPen(Qt.PenStyle.NoPen))
        item.setZValue(z)
        self._scene.addItem(item)
        return item

    def _build_hole_crosshairs(self, raw_holes: BaseGeometry) -> QPainterPath:
        path = QPainterPath()
        if raw_holes is None or raw_holes.is_empty:
            return path
        polys = [raw_holes] if isinstance(raw_holes, Polygon) else (
            list(raw_holes.geoms) if isinstance(raw_holes, MultiPolygon) else []
        )
        for p in polys:
            c = p.centroid
            minx, miny, maxx, maxy = p.bounds
            arm = max(min(maxx - minx, maxy - miny) * 0.35, 0.10)
            cx, cy = c.x, -c.y
            path.moveTo(cx - arm, cy)
            path.lineTo(cx + arm, cy)
            path.moveTo(cx, cy - arm)
            path.lineTo(cx, cy + arm)
        return path

    def _rebuild_scene(self) -> None:
        self._measure_items.clear()
        self._scene.clear()
        job = self._current_job
        settings = self._current_settings
        if job is None or settings is None or job.board_poly.is_empty:
            return

        cpen = self._make_cosmetic_pen
        tc = self.get_theme_colors()
        substrate_bg = "#f1f5f9" if self._light_theme else "#182029"
        border_col = "#94a3b8" if self._light_theme else "#475569"

        if self._preview_mode == PreviewMode.LIGHTBURN_RESULT:
            board_path = shapely_polygons_to_qpath(job.board_poly)
            if settings.process_mode == ProcessMode.ISOLATION_LINE:
                self._add_path_item(board_path, fill=QColor(substrate_bg), z=1)
                disp_copper = (
                    job.raw_copper.difference(job.raw_holes)
                    if (settings.burn_holes_in_copper and not job.raw_holes.is_empty and not job.raw_copper.is_empty)
                    else job.raw_copper
                )
                copper_path = shapely_polygons_to_qpath(disp_copper)
                self._add_path_item(copper_path, fill=QColor(tc["lb_copper"]), z=2)
            else:
                self._add_path_item(board_path, fill=QColor(tc["lb_copper"]), z=1)
                burn_path = shapely_polygons_to_qpath(job.burn_fill_area)
                self._add_path_item(burn_path, fill=QColor(tc["lb_burn"]), z=3)

            if settings.process_mode in (ProcessMode.ISOLATION_LINE, ProcessMode.COMBINED) and job.isolation_paths:
                iso_path = shapely_lines_to_qpath(job.isolation_paths)
                self._add_path_item(iso_path, pen=cpen(tc["lb_iso"]), z=5)

            if settings.separate_holes_layer and not job.burn_holes.is_empty:
                holes_outline = shapely_lines_to_qpath([job.burn_holes.boundary])
                self._add_path_item(holes_outline, pen=cpen(tc["lb_holes"]), z=6)

            if settings.export_board_outline:
                cut_path = shapely_lines_to_qpath([job.board_poly.boundary])
                self._add_path_item(cut_path, pen=cpen(tc["lb_cut"]), z=8)

            if settings.export_alignment_frame:
                t1_path = shapely_lines_to_qpath([job.board_poly.boundary])
                self._add_path_item(t1_path, pen=cpen(tc["lb_t1"], Qt.PenStyle.DashLine), z=9)

        elif self._preview_mode == PreviewMode.RAW_COPPER_DRILL:
            board_path = shapely_polygons_to_qpath(job.board_poly)
            self._add_path_item(board_path, fill=QColor(substrate_bg), pen=cpen(border_col), z=1)

            copper_path = shapely_polygons_to_qpath(job.raw_copper)
            self._add_path_item(copper_path, fill=QColor(tc["raw_copper"]), z=2)

            if not job.raw_holes.is_empty:
                holes_path = shapely_polygons_to_qpath(job.raw_holes)
                self._add_path_item(holes_path, fill=QColor(tc["raw_drill"]), z=4)
                cross_path = self._build_hole_crosshairs(job.raw_holes)
                self._add_path_item(cross_path, pen=cpen("#ffffff"), z=5)

        elif self._preview_mode == PreviewMode.SPOT_COMPARISON:
            board_path = shapely_polygons_to_qpath(job.board_poly)
            self._add_path_item(board_path, fill=QColor(substrate_bg), pen=cpen(border_col), z=1)

            comp_path = shapely_polygons_to_qpath(job.compensated_copper)
            self._add_path_item(comp_path, fill=QColor(tc["spot_comp"]), z=2)

            raw_path = shapely_polygons_to_qpath(job.raw_copper)
            self._add_path_item(raw_path, fill=QColor(tc["raw_copper"]), z=3)

            if not job.burn_holes.is_empty:
                burn_h_path = shapely_polygons_to_qpath(job.burn_holes)
                self._add_path_item(burn_h_path, fill=QColor(tc["spot_hole"]), z=5)

            if not job.raw_holes.is_empty:
                raw_h_outline = shapely_lines_to_qpath([job.raw_holes.boundary])
                self._add_path_item(
                    raw_h_outline,
                    pen=cpen(tc["spot_drill"], Qt.PenStyle.DashLine),
                    z=6,
                )

        if self._measure_p1 is not None:
            self._update_measure_graphics()

    @staticmethod
    def _make_cosmetic_pen(
        color_hex: str,
        style: Qt.PenStyle = Qt.PenStyle.SolidLine,
    ) -> QPen:
        pen = QPen(QColor(color_hex), 0, style)
        pen.setCosmetic(True)
        return pen

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.22 if delta > 0 else (1.0 / 1.22)
        cur_scale = self.transform().m11()
        if (factor > 1.0 and cur_scale > 8000.0) or (factor < 1.0 and cur_scale < 0.5):
            return
        self.scale(factor, factor)
        if self._measure_p1 is not None:
            self._update_measure_graphics()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape and self._measure_active:
            if self._measure_p1 is not None and not self._measure_finalized:
                self.clear_measurement()
            else:
                self.set_measure_mode(False)
                self.measureToolExited.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() in (Qt.MouseButton.MiddleButton, Qt.MouseButton.RightButton):
            self._panning_aux = True
            self._last_pan_pos = event.position().toPoint()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return

        if self._measure_active and event.button() == Qt.MouseButton.LeftButton:
            scene_pt = self.mapToScene(event.position().toPoint())
            pt_mm = (scene_pt.x(), -scene_pt.y())
            if self._measure_p1 is None or self._measure_finalized:
                self._measure_p1 = pt_mm
                self._measure_p2 = pt_mm
                self._measure_finalized = False
            else:
                self._measure_p2 = pt_mm
                self._measure_finalized = True
            self._update_measure_graphics()
            self.measurementUpdated.emit(self._measure_p1, self._measure_p2, self._measure_finalized)
            event.accept()
            return

        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        scene_pt = self.mapToScene(event.position().toPoint())
        x_mm, y_mm = scene_pt.x(), -scene_pt.y()
        self.cursorMovedMm.emit(x_mm, y_mm)

        if self._panning_aux and self._last_pan_pos is not None:
            cur = event.position().toPoint()
            diff = cur - self._last_pan_pos
            self._last_pan_pos = cur
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - diff.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - diff.y())
            event.accept()
            return

        if self._measure_active and self._measure_p1 is not None and not self._measure_finalized:
            self._measure_p2 = (x_mm, y_mm)
            self._update_measure_graphics()
            self.measurementUpdated.emit(self._measure_p1, self._measure_p2, False)

        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() in (Qt.MouseButton.MiddleButton, Qt.MouseButton.RightButton) and self._panning_aux:
            self._panning_aux = False
            self._last_pan_pos = None
            self.setCursor(
                Qt.CursorShape.CrossCursor if self._measure_active else Qt.CursorShape.ArrowCursor
            )
            event.accept()
            return
        super().mouseReleaseEvent(event)
