from __future__ import annotations

from typing import Iterable, List, Tuple

from shapely.affinity import scale as shp_scale, translate as shp_translate
from shapely.geometry import (
    GeometryCollection,
    LinearRing,
    LineString,
    MultiLineString,
    MultiPolygon,
    Point,
    Polygon,
)
from shapely.geometry.base import BaseGeometry
from shapely.ops import linemerge, unary_union

from core.loader import CIRCLE_QUAD_SEGS
from core.models import (
    DrillPrimitive,
    HoleMode,
    JobSettings,
    LayerRole,
    LoadedFile,
    ProcessedJob,
    ProcessMode,
    SpotShape,
)

# Допуск упрощения полилиний 0.0015 мм (1.5 мкм — на порядок точнее шага механики лазера,
# убирает десятки тысяч субмикронных вершин после повторных буферизаций дуг).
GEOM_SIMPLIFY_TOL_MM = 0.0015


def _clean_geom(geom: BaseGeometry, simplify_tol: float = 0.0) -> BaseGeometry:
    if geom is None or geom.is_empty:
        return Polygon()
    if not geom.is_valid:
        geom = geom.buffer(0)
    if simplify_tol > 0 and not geom.is_empty:
        geom = geom.simplify(simplify_tol, preserve_topology=True)
        if not geom.is_valid:
            geom = geom.buffer(0)
    return geom


def _clean_lines(geom: BaseGeometry) -> BaseGeometry:
    """Сшивает разрозненные микросегменты контура в единые гладкие полилинии и убирает лишние узлы."""
    if geom is None or geom.is_empty:
        return LineString()
    if isinstance(geom, (MultiLineString, GeometryCollection)):
        lines = [
            g for g in (geom.geoms if hasattr(geom, "geoms") else [])
            if isinstance(g, (LineString, LinearRing)) and not g.is_empty
        ]
        if not lines:
            return LineString()
        merged = linemerge(lines)
    else:
        merged = geom
    if not merged.is_empty:
        merged = merged.simplify(GEOM_SIMPLIFY_TOL_MM, preserve_topology=False)
    return merged


def _iter_line_coords(geom: BaseGeometry) -> Iterable[List[Tuple[float, float]]]:
    if geom is None or geom.is_empty:
        return
    if isinstance(geom, (LineString, LinearRing)):
        pts = list(geom.coords)
        if len(pts) >= 2:
            yield pts
    elif isinstance(geom, MultiLineString):
        for sub in geom.geoms:
            yield from _iter_line_coords(sub)
    elif isinstance(geom, Polygon):
        yield list(geom.exterior.coords)
        for ring in geom.interiors:
            yield list(ring.coords)
    elif isinstance(geom, (MultiPolygon, GeometryCollection)):
        for sub in geom.geoms:
            yield from _iter_line_coords(sub)


def _swept_rect_polygon(
    x1: float, y1: float, x2: float, y2: float, rx: float, ry: float
) -> Polygon:
    """
    Точная сумма Минковского отрезка [(x1, y1), (x2, y2)] и прямоугольника [-rx, rx] × [-ry, ry].
    """
    if x1 > x2:
        x1, y1, x2, y2 = x2, y2, x1, y1

    dx = x2 - x1
    dy = y2 - y1

    if dx < 1e-9 and abs(dy) < 1e-9:
        pts = [
            (x1 - rx, y1 - ry),
            (x1 + rx, y1 - ry),
            (x1 + rx, y1 + ry),
            (x1 - rx, y1 + ry),
        ]
    elif dx < 1e-9:
        ylo, yhi = (y1, y2) if y1 <= y2 else (y2, y1)
        pts = [
            (x1 - rx, ylo - ry),
            (x1 + rx, ylo - ry),
            (x1 + rx, yhi + ry),
            (x1 - rx, yhi + ry),
        ]
    elif abs(dy) < 1e-9:
        pts = [
            (x1 - rx, y1 - ry),
            (x2 + rx, y1 - ry),
            (x2 + rx, y1 + ry),
            (x1 - rx, y1 + ry),
        ]
    elif dy > 0:
        pts = [
            (x1 - rx, y1 - ry),
            (x1 + rx, y1 - ry),
            (x2 + rx, y2 - ry),
            (x2 + rx, y2 + ry),
            (x2 - rx, y2 + ry),
            (x1 - rx, y1 + ry),
        ]
    else:
        pts = [
            (x1 - rx, y1 + ry),
            (x1 - rx, y1 - ry),
            (x2 - rx, y2 - ry),
            (x2 + rx, y2 - ry),
            (x2 + rx, y2 + ry),
            (x1 + rx, y1 + ry),
        ]

    dedup: List[Tuple[float, float]] = []
    for p in pts:
        if not dedup or abs(dedup[-1][0] - p[0]) > 1e-10 or abs(dedup[-1][1] - p[1]) > 1e-10:
            dedup.append(p)
    if len(dedup) < 3:
        return Polygon()
    poly = Polygon(dedup)
    return poly if poly.area > 0 else Polygon()


def _boundary_rect_sweep(geom: BaseGeometry, rx: float, ry: float) -> BaseGeometry:
    """Строит точную полосу ∂geom ⊕ Rect([-rx, rx] × [-ry, ry])."""
    if geom is None or geom.is_empty or (rx <= 0 and ry <= 0):
        return Polygon()

    # Упрощаем микрограни дуг перед развёрткой прямоугольника для высокой скорости расчёта
    src = geom.simplify(GEOM_SIMPLIFY_TOL_MM, preserve_topology=True)
    swept_parts: List[Polygon] = []
    for coords in _iter_line_coords(src.boundary):
        for i in range(len(coords) - 1):
            x1, y1 = coords[i]
            x2, y2 = coords[i + 1]
            p = _swept_rect_polygon(x1, y1, x2, y2, rx, ry)
            if not p.is_empty:
                swept_parts.append(p)

    if not swept_parts:
        return Polygon()
    return _clean_geom(unary_union(swept_parts))


def dilate_by_spot(geom: BaseGeometry, settings: JobSettings, scale_mult: float = 1.0) -> BaseGeometry:
    """Расширяет геометрию наружу на половину пятна лазера (круг или квадрат/прямоугольник)."""
    if geom is None or geom.is_empty:
        return Polygon()

    if settings.spot_shape == SpotShape.SQUARE:
        rx = max(settings.spot_width_mm / 2.0, 0.0) * scale_mult
        ry = max(settings.spot_height_mm / 2.0, 0.0) * scale_mult
        if rx <= 0 and ry <= 0:
            return geom
        sweep = _boundary_rect_sweep(geom, rx, ry)
        res = geom.union(sweep) if not sweep.is_empty else geom
        return _clean_geom(res, simplify_tol=GEOM_SIMPLIFY_TOL_MM)

    r = max(settings.spot_diameter_mm / 2.0, 0.0) * scale_mult
    if r <= 0:
        return geom
    return _clean_geom(geom.buffer(r, quad_segs=16), simplify_tol=GEOM_SIMPLIFY_TOL_MM)


def erode_by_spot(geom: BaseGeometry, settings: JobSettings, scale_mult: float = 1.0) -> BaseGeometry:
    """Ужимает геометрию внутрь на половину пятна лазера (круг или квадрат/прямоугольник)."""
    if geom is None or geom.is_empty:
        return Polygon()

    if settings.spot_shape == SpotShape.SQUARE:
        rx = max(settings.spot_width_mm / 2.0, 0.0) * scale_mult
        ry = max(settings.spot_height_mm / 2.0, 0.0) * scale_mult
        if rx <= 0 and ry <= 0:
            return geom
        sweep = _boundary_rect_sweep(geom, rx, ry)
        res = geom.difference(sweep) if not sweep.is_empty else geom
        return _clean_geom(res, simplify_tol=GEOM_SIMPLIFY_TOL_MM)

    r = max(settings.spot_diameter_mm / 2.0, 0.0) * scale_mult
    if r <= 0:
        return geom
    return _clean_geom(geom.buffer(-r, quad_segs=16), simplify_tol=GEOM_SIMPLIFY_TOL_MM)


def _build_drill_geometries(
    drills: List[DrillPrimitive],
    settings: JobSettings,
) -> Tuple[BaseGeometry, BaseGeometry]:
    if not drills:
        return Polygon(), Polygon()

    min_burn_r = max(settings.min_hole_burn_mm / 2.0, 0.015)
    raw_shapes: List[BaseGeometry] = []
    burn_shapes: List[BaseGeometry] = []

    for d in drills:
        r_raw = max(d.diameter_mm / 2.0, 0.01)
        if d.is_slot:
            base = LineString([(d.x1, d.y1), (d.x2, d.y2)])
            raw_poly = base.buffer(r_raw, quad_segs=24, cap_style="round")
        else:
            base = Point(d.x1, d.y1)
            raw_poly = base.buffer(r_raw, quad_segs=24)
        raw_shapes.append(raw_poly)

        if settings.hole_mode == HoleMode.PILOT_CENTER:
            target_r = max(settings.pilot_diameter_mm / 2.0, 0.02)
            target_poly = (
                base.buffer(target_r, quad_segs=24, cap_style="round")
                if d.is_slot
                else base.buffer(target_r, quad_segs=24)
            )
            eroded = erode_by_spot(target_poly, settings)
            if eroded.is_empty:
                fb_r = max(min(target_r * 0.65, min_burn_r), 0.01)
                eroded = (
                    base.buffer(fb_r, quad_segs=16, cap_style="round")
                    if d.is_slot
                    else base.buffer(fb_r, quad_segs=16)
                )
            burn_shapes.append(eroded)
        else:
            eroded = erode_by_spot(raw_poly, settings)
            if eroded.is_empty:
                fb_r = max(min(r_raw * 0.65, min_burn_r), 0.01)
                eroded = (
                    base.buffer(fb_r, quad_segs=16, cap_style="round")
                    if d.is_slot
                    else base.buffer(fb_r, quad_segs=16)
                )
            burn_shapes.append(eroded)

    return (
        _clean_geom(unary_union(raw_shapes), simplify_tol=GEOM_SIMPLIFY_TOL_MM),
        _clean_geom(unary_union(burn_shapes), simplify_tol=GEOM_SIMPLIFY_TOL_MM),
    )


def _resolve_board_polygon(
    outline_layers: List[BaseGeometry],
    raw_copper: BaseGeometry,
    raw_holes: BaseGeometry,
    margin_mm: float,
) -> BaseGeometry:
    if outline_layers:
        merged_outline = _clean_geom(unary_union(outline_layers))
        if not merged_outline.is_empty:
            if margin_mm > 0:
                merged_outline = merged_outline.buffer(margin_mm, join_style="mitre")
            return _clean_geom(merged_outline)

    ref_geom = raw_copper if not raw_copper.is_empty else raw_holes
    if ref_geom.is_empty:
        return Polygon()

    minx, miny, maxx, maxy = ref_geom.bounds
    m = max(margin_mm, 0.0)
    return Polygon([
        (minx - m, miny - m),
        (maxx + m, miny - m),
        (maxx + m, maxy + m),
        (minx - m, maxy + m),
    ])


def _has_nonzero_spot(settings: JobSettings) -> bool:
    if settings.spot_shape == SpotShape.SQUARE:
        return settings.spot_width_mm > 1e-6 or settings.spot_height_mm > 1e-6
    return settings.spot_diameter_mm > 1e-6


def process_job(files: List[LoadedFile], settings: JobSettings) -> ProcessedJob:
    copper_list: List[BaseGeometry] = []
    outline_list: List[BaseGeometry] = []
    all_drills: List[DrillPrimitive] = []

    for lf in files:
        if not lf.enabled or lf.error:
            continue
        if lf.role == LayerRole.COPPER and lf.copper_geometry is not None and not lf.copper_geometry.is_empty:
            copper_list.append(lf.copper_geometry)
        elif lf.role == LayerRole.OUTLINE and lf.outline_geometry is not None and not lf.outline_geometry.is_empty:
            outline_list.append(lf.outline_geometry)
        elif lf.role == LayerRole.DRILL and lf.drills:
            all_drills.extend(lf.drills)

    raw_copper = (
        _clean_geom(unary_union(copper_list), simplify_tol=GEOM_SIMPLIFY_TOL_MM)
        if copper_list
        else Polygon()
    )
    raw_holes, burn_holes = _build_drill_geometries(all_drills, settings)

    board_poly = _resolve_board_polygon(outline_list, raw_copper, raw_holes, settings.board_margin_mm)
    if board_poly.is_empty:
        return ProcessedJob(
            width_mm=0.0,
            height_mm=0.0,
            board_poly=Polygon(),
            raw_copper=Polygon(),
            compensated_copper=Polygon(),
            raw_holes=Polygon(),
            burn_holes=Polygon(),
            burn_fill_area=Polygon(),
            isolation_paths=[],
            hole_count=0,
            slot_count=0,
        )

    b_minx, b_miny, b_maxx, b_maxy = board_poly.bounds
    width_mm = max(b_maxx - b_minx, 0.0)
    height_mm = max(b_maxy - b_miny, 0.0)

    dx, dy = -b_minx, -b_miny
    board_poly = shp_translate(board_poly, xoff=dx, yoff=dy)
    if not raw_copper.is_empty:
        raw_copper = shp_translate(raw_copper, xoff=dx, yoff=dy)
    if not raw_holes.is_empty:
        raw_holes = shp_translate(raw_holes, xoff=dx, yoff=dy)
    if not burn_holes.is_empty:
        burn_holes = shp_translate(burn_holes, xoff=dx, yoff=dy)

    if settings.mirror_horizontal and width_mm > 0:
        cx, cy = width_mm / 2.0, height_mm / 2.0
        board_poly = _clean_geom(shp_scale(board_poly, xfact=-1.0, yfact=1.0, origin=(cx, cy)))
        if not raw_copper.is_empty:
            raw_copper = _clean_geom(shp_scale(raw_copper, xfact=-1.0, yfact=1.0, origin=(cx, cy)))
        if not raw_holes.is_empty:
            raw_holes = _clean_geom(shp_scale(raw_holes, xfact=-1.0, yfact=1.0, origin=(cx, cy)))
        if not burn_holes.is_empty:
            burn_holes = _clean_geom(shp_scale(burn_holes, xfact=-1.0, yfact=1.0, origin=(cx, cy)))

    compensated_copper = dilate_by_spot(raw_copper, settings, scale_mult=1.0) if not raw_copper.is_empty else raw_copper

    n_passes = max(int(settings.isolation_passes), 1)
    overlap_ratio = min(max(settings.isolation_overlap_pct / 100.0, 0.0), 0.90)
    nonzero_spot = _has_nonzero_spot(settings)

    # 1. Расчёт векторных контуров изоляции (Line C01, 1..N проходов)
    isolation_paths: List[BaseGeometry] = []
    if settings.process_mode in (ProcessMode.ISOLATION_LINE, ProcessMode.COMBINED):
        for i in range(n_passes):
            mult = 1.0 + 2.0 * i * (1.0 - overlap_ratio)
            pass_lines: List[BaseGeometry] = []

            if not raw_copper.is_empty:
                if nonzero_spot:
                    expanded = compensated_copper if i == 0 else dilate_by_spot(raw_copper, settings, scale_mult=mult)
                else:
                    expanded = _clean_geom(
                        raw_copper.buffer(0.02 * (i + 1), quad_segs=16),
                        simplify_tol=GEOM_SIMPLIFY_TOL_MM,
                    )

                if settings.burn_holes_in_copper and not raw_holes.is_empty:
                    if settings.hole_mode == HoleMode.PILOT_CENTER:
                        eroded_h = burn_holes if i == 0 else Polygon()
                    elif nonzero_spot:
                        eroded_h = burn_holes if i == 0 else erode_by_spot(raw_holes, settings, scale_mult=mult)
                    else:
                        eroded_h = _clean_geom(raw_holes.buffer(-0.02 * i, quad_segs=16), simplify_tol=GEOM_SIMPLIFY_TOL_MM)

                    if not eroded_h.is_empty:
                        # Отверстия вне меди (например крепёжные NPTH в чистом текстолите) тоже получают контур на 1-м проходе
                        if i == 0:
                            standalone_holes = eroded_h.difference(expanded).intersection(board_poly)
                            if not standalone_holes.is_empty:
                                pass_lines.append(standalone_holes.boundary)
                        expanded = _clean_geom(expanded.difference(eroded_h), simplify_tol=GEOM_SIMPLIFY_TOL_MM)

                clipped_boundary = expanded.boundary.intersection(board_poly)
                if not clipped_boundary.is_empty:
                    pass_lines.append(clipped_boundary)

            elif settings.burn_holes_in_copper and not burn_holes.is_empty and i == 0:
                pass_lines.append(burn_holes.intersection(board_poly).boundary)

            if pass_lines:
                merged_pass = _clean_lines(unary_union(pass_lines))
                if not merged_pass.is_empty:
                    isolation_paths.append(merged_pass)

    # 2. Расчёт полигональной заливки негатива (Fill C00)
    burn_fill_area: BaseGeometry = Polygon()
    if settings.process_mode == ProcessMode.NEGATIVE_FILL:
        burn_fill_area = _clean_geom(
            board_poly.difference(compensated_copper), simplify_tol=GEOM_SIMPLIFY_TOL_MM
        )
        if settings.burn_holes_in_copper and not burn_holes.is_empty:
            clipped_holes = burn_holes.intersection(board_poly)
            if not clipped_holes.is_empty:
                burn_fill_area = _clean_geom(
                    burn_fill_area.union(clipped_holes), simplify_tol=GEOM_SIMPLIFY_TOL_MM
                )
    elif settings.process_mode == ProcessMode.COMBINED:
        # В комбинированном режиме зона заливки C00 отступает за внешний проход векторной изоляции C01
        # с заданным перекрытием, чтобы растр не выжигал повторно уже пройденные векторные канавки у дорожек.
        if nonzero_spot:
            fill_mult = 1.0 + 2.0 * n_passes * (1.0 - overlap_ratio)
            copper_guard = dilate_by_spot(raw_copper, settings, scale_mult=fill_mult) if not raw_copper.is_empty else Polygon()
        else:
            copper_guard = compensated_copper

        burn_fill_area = _clean_geom(
            board_poly.difference(copper_guard), simplify_tol=GEOM_SIMPLIFY_TOL_MM
        )
        if settings.burn_holes_in_copper and not raw_holes.is_empty:
            if settings.hole_mode == HoleMode.PILOT_CENTER:
                hole_core = burn_holes if not nonzero_spot else erode_by_spot(burn_holes, settings, scale_mult=2.0 * n_passes * (1.0 - overlap_ratio))
            elif nonzero_spot:
                hole_core = erode_by_spot(raw_holes, settings, scale_mult=fill_mult)
            else:
                hole_core = burn_holes
            if not hole_core.is_empty:
                clipped_core = hole_core.intersection(board_poly)
                if not clipped_core.is_empty:
                    burn_fill_area = _clean_geom(
                        burn_fill_area.union(clipped_core), simplify_tol=GEOM_SIMPLIFY_TOL_MM
                    )

    hole_count = sum(1 for d in all_drills if not d.is_slot)
    slot_count = sum(1 for d in all_drills if d.is_slot)

    return ProcessedJob(
        width_mm=width_mm,
        height_mm=height_mm,
        board_poly=board_poly,
        raw_copper=raw_copper,
        compensated_copper=compensated_copper,
        raw_holes=raw_holes,
        burn_holes=burn_holes,
        burn_fill_area=burn_fill_area,
        isolation_paths=isolation_paths,
        hole_count=hole_count,
        slot_count=slot_count,
    )
