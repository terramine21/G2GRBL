from __future__ import annotations

from pathlib import Path
from typing import Iterable, List

import svgwrite
from shapely.geometry import (
    GeometryCollection,
    LinearRing,
    LineString,
    MultiLineString,
    MultiPolygon,
    Polygon,
)
from shapely.geometry.base import BaseGeometry
from shapely.geometry.polygon import orient

from core.models import JobSettings, ProcessedJob, ProcessMode

# Точные цвета стандартной палитры слоёв LightBurn
LB_COLOR_C00_FILL = "#000000"     # C00 (Чёрный) — выжигание краски (Fill)
LB_COLOR_C01_ISO = "#0000FF"      # C01 (Синий) — векторная изоляция контуров (Line)
LB_COLOR_C02_CUT = "#FF0000"      # C02 (Красный) — контур платы (Line / Cut)
LB_COLOR_C03_HOLES = "#00E000"    # C03 (Зелёный) — отдельный слой отверстий
LB_COLOR_T1_TOOL = "#F36926"      # T1 (Оранжевый) — служебная рамка прицеливания LightBurn


def _iter_polygons(geom: BaseGeometry) -> Iterable[Polygon]:
    if geom is None or geom.is_empty:
        return
    if isinstance(geom, Polygon):
        if not geom.is_empty:
            yield geom
    elif isinstance(geom, MultiPolygon):
        for g in geom.geoms:
            if not g.is_empty:
                yield g
    elif isinstance(geom, GeometryCollection):
        for g in geom.geoms:
            yield from _iter_polygons(g)


def _iter_linestrings(geom: BaseGeometry) -> Iterable[LineString]:
    if geom is None or geom.is_empty:
        return
    if isinstance(geom, (LineString, LinearRing)):
        if len(geom.coords) >= 2:
            yield geom
    elif isinstance(geom, MultiLineString):
        for g in geom.geoms:
            if len(g.coords) >= 2:
                yield g
    elif isinstance(geom, Polygon):
        yield geom.exterior
        for ring in geom.interiors:
            yield ring
    elif isinstance(geom, (MultiPolygon, GeometryCollection)):
        for g in geom.geoms:
            yield from _iter_linestrings(g)


def _ring_to_svg_subpath(coords, height_mm: float, close: bool = True) -> str:
    """
    Переводит координаты из системы CAD (+Y вверх, 0..H) в систему SVG (+Y вниз, 0..H)
    без зеркалирования: y_svg = height_mm - y_cad.
    """
    pts = list(coords)
    if len(pts) < 2:
        return ""
    if close and pts[0] == pts[-1] and len(pts) > 2:
        pts = pts[:-1]

    parts = [f"M {pts[0][0]:.4f} {height_mm - pts[0][1]:.4f}"]
    for x, y in pts[1:]:
        parts.append(f"L {x:.4f} {height_mm - y:.4f}")
    if close:
        parts.append("Z")
    return " ".join(parts)


def polygons_to_compound_path_d(geom: BaseGeometry, height_mm: float) -> str:
    """
    Собирает полигоны (включая вложенные вырезы и отверстия внутри пятачков) в единый
    составной SVG path d="...". Кольца ориентируются единообразно (CCW внешний / CW внутренний),
    поэтому в LightBurn и любых векторных редакторах корректно работают и evenodd, и nonzero.
    """
    subpaths: List[str] = []
    for poly in _iter_polygons(geom):
        oriented = orient(poly, sign=1.0)
        ext_d = _ring_to_svg_subpath(oriented.exterior.coords, height_mm, close=True)
        if ext_d:
            subpaths.append(ext_d)
        for hole_ring in oriented.interiors:
            int_d = _ring_to_svg_subpath(hole_ring.coords, height_mm, close=True)
            if int_d:
                subpaths.append(int_d)
    return " ".join(subpaths)


def lines_to_path_d(geoms: Iterable[BaseGeometry], height_mm: float) -> str:
    """Собирает замкнутые и разомкнутые полилинии в единый векторный SVG path."""
    subpaths: List[str] = []
    for geom in geoms:
        for ls in _iter_linestrings(geom):
            coords = list(ls.coords)
            if len(coords) < 2:
                continue
            is_closed = ls.is_ring or (
                len(coords) >= 4
                and abs(coords[0][0] - coords[-1][0]) < 1e-6
                and abs(coords[0][1] - coords[-1][1]) < 1e-6
            )
            sp = _ring_to_svg_subpath(coords, height_mm, close=is_closed)
            if sp:
                subpaths.append(sp)
    return " ".join(subpaths)


def export_lightburn_svg(
    job: ProcessedJob,
    settings: JobSettings,
    output_path: Path,
) -> Path:
    """
    Сохраняет результат расчёта в SVG масштаба 1:1 в миллиметрах (width/height в mm + совпадающий viewBox),
    разложенный по цветовым слоям LightBurn.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    w = max(job.width_mm, 0.001)
    h = max(job.height_mm, 0.001)

    dwg = svgwrite.Drawing(
        filename=str(output_path),
        size=(f"{w:.4f}mm", f"{h:.4f}mm"),
        viewBox=f"0 0 {w:.4f} {h:.4f}",
        profile="full",
    )

    root_group = dwg.g(id="G2GRBL_PCB")

    # 1. Основной слой негатива для выжигания краски (C00 Black — Fill в LightBurn)
    if settings.process_mode in (ProcessMode.NEGATIVE_FILL, ProcessMode.COMBINED):
        if not job.burn_fill_area.is_empty:
            burn_d = polygons_to_compound_path_d(job.burn_fill_area, h)
            if burn_d:
                g_fill = dwg.g(id="C00_Paint_Burn_Fill")
                g_fill.add(
                    dwg.path(
                        d=burn_d,
                        fill=LB_COLOR_C00_FILL,
                        stroke="none",
                        fill_rule="evenodd",
                    )
                )
                root_group.add(g_fill)

    # 3. Векторные контуры изоляции дорожек (C01 Blue — Line в LightBurn)
    if settings.process_mode in (ProcessMode.ISOLATION_LINE, ProcessMode.COMBINED):
        if job.isolation_paths:
            iso_d = lines_to_path_d(job.isolation_paths, h)
            if iso_d:
                g_iso = dwg.g(id="C01_Isolation_Lines")
                g_iso.add(
                    dwg.path(
                        d=iso_d,
                        fill="none",
                        stroke=LB_COLOR_C01_ISO,
                        stroke_width=0.04,
                        stroke_linejoin="round",
                        stroke_linecap="round",
                    )
                )
                root_group.add(g_iso)

    # 4. Отдельный слой отверстий (C03 Green), если включена опция
    if settings.separate_holes_layer and not job.burn_holes.is_empty:
        holes_d = lines_to_path_d([job.burn_holes.boundary], h)
        if holes_d:
            g_holes = dwg.g(id="C03_Drill_Holes")
            g_holes.add(
                dwg.path(
                    d=holes_d,
                    fill="none",
                    stroke=LB_COLOR_C03_HOLES,
                    stroke_width=0.04,
                )
            )
            root_group.add(g_holes)

    # 5. Контур платы (C02 Red — обрезка / габарит)
    if settings.export_board_outline and not job.board_poly.is_empty:
        outline_d = lines_to_path_d([job.board_poly.boundary], h)
        if outline_d:
            g_cut = dwg.g(id="C02_Board_Outline")
            g_cut.add(
                dwg.path(
                    d=outline_d,
                    fill="none",
                    stroke=LB_COLOR_C02_CUT,
                    stroke_width=0.05,
                )
            )
            root_group.add(g_cut)

    # 5. Служебная рамка прицеливания на слое T1 (#F36926 = rgb(243, 105, 38) в палитре LightBurn).
    # Важно: чтобы LightBurn при импорте SVG не переназначал T1 на слой 05, в настройках LightBurn
    # должна быть включена опция "Allow importing to Tool Layers" (Разрешить импорт на слои инструментов).
    if settings.export_alignment_frame and not job.board_poly.is_empty:
        t1_d = lines_to_path_d([job.board_poly.boundary], h)
        if t1_d:
            g_t1 = dwg.g(id="T1_Alignment_Frame")
            g_t1.add(
                dwg.path(
                    d=t1_d,
                    fill="none",
                    stroke=LB_COLOR_T1_TOOL,
                    stroke_width=0.05,
                )
            )
            root_group.add(g_t1)

    dwg.add(root_group)
    dwg.save(pretty=True)
    return output_path
