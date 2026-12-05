from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from gerbonara import GerberFile, graphic_primitives as gp
from gerbonara.utils import MM
from shapely.affinity import rotate as shp_rotate
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import polygonize, unary_union

from core.models import DrillFormat, DrillPrimitive, LayerRole, LoadedFile

# Разрешение аппроксимации окружностей и дуг (высокая точность для лазера)
CIRCLE_QUAD_SEGS = 32
ARC_MAX_ERROR_MM = 0.002

COPPER_EXTS = {
    ".gtl", ".gbl", ".g1", ".g2", ".g3", ".g4", ".gp1", ".gp2",
    ".gbr", ".ger", ".art", ".top", ".bot", ".cmp", ".sol",
}
OUTLINE_EXTS = {".gko", ".gm1", ".gm2", ".gm3", ".gml", ".dim", ".out", ".brk"}
DRILL_EXTS = {".txt", ".drl", ".xnc", ".exl", ".drd", ".exc", ".tap", ".ncd"}
IGNORE_EXTS = {
    ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp", ".gd1", ".gg1",
    ".gpt", ".gpb", ".apr", ".extrep", ".rep", ".rul", ".ldp", ".drr",
    ".csv", ".pdf", ".zip", ".json", ".svg", ".py", ".bat",
}


def guess_layer_role(path: Path) -> LayerRole:
    """Автоматическое определение роли файла по расширению, имени и заголовку."""
    ext = path.suffix.lower()
    stem_low = path.stem.lower()

    if ext in IGNORE_EXTS:
        return LayerRole.IGNORE

    # Проверка по содержимому первых строк (особенно полезно для .txt / .gbr)
    header_head = ""
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as f:
            header_head = "".join(f.readline() for _ in range(25))
    except OSError:
        pass

    upper_head = header_head.upper()
    if "M48" in upper_head or ";FILE_FORMAT=" in upper_head or re.search(r"^T0?\d+.*C[\d.]+", upper_head, re.M):
        return LayerRole.DRILL

    if "TF.FILEFUNCTION,PROFILE" in upper_head:
        return LayerRole.OUTLINE
    if "TF.FILEFUNCTION,COPPER" in upper_head:
        return LayerRole.COPPER
    if any(tag in upper_head for tag in ("TF.FILEFUNCTION,SOLDERMASK", "TF.FILEFUNCTION,LEGEND", "TF.FILEFUNCTION,PASTE")):
        return LayerRole.IGNORE

    if ext in DRILL_EXTS:
        if "%FS" in upper_head or "%MO" in upper_head:
            return LayerRole.COPPER
        return LayerRole.DRILL

    if ext in OUTLINE_EXTS or any(k in stem_low for k in ("outline", "edge_cuts", "boardoutline", "profile", "keepout", "kontur")):
        return LayerRole.OUTLINE

    if any(k in stem_low for k in ("drill", "npth", "pth")):
        return LayerRole.DRILL

    if any(k in stem_low for k in ("mask", "silk", "paste", "legend")):
        return LayerRole.IGNORE

    if ext in COPPER_EXTS:
        return LayerRole.COPPER

    # Если внутри есть признаки Gerber RS-274X
    if "%FS" in upper_head or "%ADD" in upper_head or "G04" in upper_head:
        return LayerRole.COPPER

    return LayerRole.IGNORE


def detect_excellon_format_hint(text: str) -> Optional[DrillFormat]:
    """Ищет подсказку формата 4:2 / 4:3 / 4:4 в комментариях заголовка Excellon."""
    m = re.search(r"FILE_FORMAT\s*=\s*(\d+\s*:\s*\d+)", text, re.IGNORECASE)
    if not m:
        m = re.search(r"FORMAT\s*=\s*\{\s*(\d+\s*:\s*\d+)", text, re.IGNORECASE)
    if m:
        fmt_str = re.sub(r"\s+", "", m.group(1))
        for df in DrillFormat:
            if df.value == fmt_str:
                return df
    return None


def _parse_coord_token(raw: str, fmt: DrillFormat, zero_mode: str, unit_scale: float) -> float:
    """
    Преобразует строковое значение координаты Excellon (например '14210', '-2500', '14.21') в мм.
    В Altium Designer запись 'METRIC,TZ' означает Keep Trailing Zeros (подавление ведущих нулей):
    X14210 при формате 4:3 = 14210 / 10^3 = 14.210 мм.
    В режиме 'LZ_OMIT_TRAILING' (ведущие нули сохранены, хвостовые отброшены):
    X001421 при 4:3 дополняется справа до 7 цифр -> 0014210 -> 14.210 мм.
    """
    raw = raw.strip()
    if not raw:
        return 0.0
    if "." in raw:
        return float(raw) * unit_scale

    sign = -1.0 if raw.startswith("-") else 1.0
    digits = raw.lstrip("+-")
    if not digits.isdigit():
        return 0.0

    total_width = fmt.int_digits + fmt.dec_digits
    if zero_mode == "LZ_OMIT_TRAILING":
        padded = digits.ljust(total_width, "0")
        val = int(padded) / (10 ** fmt.dec_digits)
    else:
        val = int(digits) / (10 ** fmt.dec_digits)

    return sign * val * unit_scale


def parse_excellon_file(path: Path, drill_format: DrillFormat) -> Tuple[List[DrillPrimitive], Optional[DrillFormat]]:
    """
    Точный парсер NC Drill (Excellon) с явным управлением форматом 4:2 / 4:3 / 4:4,
    поддержкой модальных координат X/Y, дюймов/миллиметров и пазов G85 / G01.
    """
    text = path.read_text(encoding="utf-8", errors="ignore")
    detected_fmt = detect_excellon_format_hint(text)

    unit_scale = 1.0  # По умолчанию METRIC (мм)
    zero_mode = "KEEP_TRAILING"  # Стандарт Altium (METRIC,TZ или подавление ведущих нулей)

    tools: Dict[int, float] = {}
    plated_default = True
    in_header = False
    current_tool: Optional[int] = None
    cur_x: float = 0.0
    cur_y: float = 0.0
    routed_down = False

    drills: List[DrillPrimitive] = []

    coord_re = re.compile(r"([XY])([+-]?\d+(?:\.\d+)?)")
    tool_def_re = re.compile(r"^T(\d+).*?C([\d.]+)", re.IGNORECASE)
    tool_sel_re = re.compile(r"^T(\d+)\s*$", re.IGNORECASE)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        upper = line.upper()
        if upper.startswith(";"):
            if "NON_PLATED" in upper or "NPTH" in upper:
                plated_default = False
            elif "PLATED" in upper:
                plated_default = True
            continue

        if upper == "M48":
            in_header = True
            continue
        if upper in ("%", "M95"):
            in_header = False
            continue
        if upper in ("M30", "M00"):
            break

        # Определение единиц измерения и режима нулей
        if upper.startswith("INCH") or upper == "M72":
            unit_scale = 25.4
            if ",LZ" in upper and ";FILE_FORMAT" not in text.upper():
                # В сторонних CAD 'INCH,LZ' иногда означает сохранение ведущих нулей
                pass
            continue
        if upper.startswith("METRIC") or upper == "M71":
            unit_scale = 1.0
            continue

        # Определение инструмента T01...C0.800 (в заголовке или теле файла)
        m_tdef = tool_def_re.match(upper)
        if m_tdef:
            t_num = int(m_tdef.group(1))
            t_dia = float(m_tdef.group(2)) * unit_scale
            tools[t_num] = t_dia
            if not in_header:
                current_tool = t_num
            continue

        if in_header:
            continue

        # Выбор инструмента T01 / T02
        m_tsel = tool_sel_re.match(upper)
        if m_tsel:
            t_num = int(m_tsel.group(1))
            if t_num == 0:
                current_tool = None
            else:
                current_tool = t_num
            continue

        if upper == "M15":
            routed_down = True
            continue
        if upper in ("M16", "M17"):
            routed_down = False
            continue

        # Паз G85: X1000Y1000G85X2000Y1000
        if "G85" in upper:
            parts = upper.split("G85", 1)
            c1 = dict(coord_re.findall(parts[0]))
            c2 = dict(coord_re.findall(parts[1]))
            x1 = _parse_coord_token(c1["X"], drill_format, zero_mode, unit_scale) if "X" in c1 else cur_x
            y1 = _parse_coord_token(c1["Y"], drill_format, zero_mode, unit_scale) if "Y" in c1 else cur_y
            x2 = _parse_coord_token(c2["X"], drill_format, zero_mode, unit_scale) if "X" in c2 else x1
            y2 = _parse_coord_token(c2["Y"], drill_format, zero_mode, unit_scale) if "Y" in c2 else y1
            cur_x, cur_y = x2, y2
            dia = tools.get(current_tool or 0, 0.8)
            drills.append(DrillPrimitive(x1=x1, y1=y1, x2=x2, y2=y2, diameter_mm=dia, tool_id=current_tool or 0, plated=plated_default))
            continue

        # Фрезерные перемещения G00 / G01 (при опущенном шпинделе M15)
        if upper.startswith("G00") or upper.startswith("G01") or routed_down:
            is_move_only = upper.startswith("G00")
            coords = dict(coord_re.findall(upper))
            if coords:
                nx = _parse_coord_token(coords["X"], drill_format, zero_mode, unit_scale) if "X" in coords else cur_x
                ny = _parse_coord_token(coords["Y"], drill_format, zero_mode, unit_scale) if "Y" in coords else cur_y
                if routed_down and not is_move_only:
                    dia = tools.get(current_tool or 0, 0.8)
                    drills.append(DrillPrimitive(x1=cur_x, y1=cur_y, x2=nx, y2=ny, diameter_mm=dia, tool_id=current_tool or 0, plated=plated_default))
                cur_x, cur_y = nx, ny
            continue

        # Обычный удар сверла с модальными координатами (X...Y..., только X..., только Y...)
        if "X" in upper or "Y" in upper:
            # Отсекаем служебные G05 / G90 в начале строки
            cleaned = re.sub(r"G\d{2}", "", upper)
            coords = dict(coord_re.findall(cleaned))
            if coords:
                nx = _parse_coord_token(coords["X"], drill_format, zero_mode, unit_scale) if "X" in coords else cur_x
                ny = _parse_coord_token(coords["Y"], drill_format, zero_mode, unit_scale) if "Y" in coords else cur_y
                cur_x, cur_y = nx, ny
                dia = tools.get(current_tool or 0, 0.8)
                drills.append(DrillPrimitive(x1=nx, y1=ny, x2=nx, y2=ny, diameter_mm=dia, tool_id=current_tool or 0, plated=plated_default))

    return drills, detected_fmt


def _primitive_to_shapely(prim: gp.GraphicPrimitive) -> Optional[BaseGeometry]:
    """Конвертирует примитив gerbonara (в мм) в объект Shapely."""
    if isinstance(prim, gp.Circle):
        if prim.r <= 0:
            return None
        return Point(prim.x, prim.y).buffer(prim.r, quad_segs=CIRCLE_QUAD_SEGS)

    if isinstance(prim, gp.Rectangle):
        if prim.w <= 0 or prim.h <= 0:
            return None
        hw, hh = prim.w / 2.0, prim.h / 2.0
        rect = Polygon([
            (prim.x - hw, prim.y - hh),
            (prim.x + hw, prim.y - hh),
            (prim.x + hw, prim.y + hh),
            (prim.x - hw, prim.y + hh),
        ])
        if abs(prim.rotation) > 1e-9:
            # В gerbonara prim.rotation задаётся в радианах!
            rect = shp_rotate(rect, prim.rotation, origin=(prim.x, prim.y), use_radians=True)
        return rect

    if isinstance(prim, gp.Line):
        r = max(prim.width / 2.0, 0.0)
        if abs(prim.x1 - prim.x2) < 1e-9 and abs(prim.y1 - prim.y2) < 1e-9:
            return Point(prim.x1, prim.y1).buffer(r, quad_segs=CIRCLE_QUAD_SEGS) if r > 0 else None
        ls = LineString([(prim.x1, prim.y1), (prim.x2, prim.y2)])
        return ls.buffer(r, quad_segs=CIRCLE_QUAD_SEGS, cap_style="round") if r > 0 else ls

    if isinstance(prim, gp.Arc):
        pts = gp.approximate_arc(
            prim.cx, prim.cy, prim.x1, prim.y1, prim.x2, prim.y2,
            prim.clockwise, max_error=ARC_MAX_ERROR_MM
        )
        if len(pts) < 2:
            return None
        ls = LineString(pts)
        r = max(prim.width / 2.0, 0.0)
        return ls.buffer(r, quad_segs=CIRCLE_QUAD_SEGS, cap_style="round") if r > 0 else ls

    if isinstance(prim, gp.ArcPoly):
        approx = prim.approximate_arcs(max_error=ARC_MAX_ERROR_MM)
        pts = list(approx.outline)
        if len(pts) < 3:
            return None
        if pts[0] != pts[-1]:
            pts.append(pts[0])
        if len(pts) < 4:
            return None
        poly = Polygon(pts)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return poly if not poly.is_empty else None

    return None


def parse_gerber_copper(path: Path) -> BaseGeometry:
    """
    Парсит медный слой Gerber RS-274X / X2 со строгим соблюдением порядка чередования
    полярности (%LPD*% Dark = объединение, %LPC*% Clear = вычитание).
    """
    gf = GerberFile.open(path)

    # Группируем последовательные примитивы одной полярности пачками для максимальной скорости unary_union
    batches: List[Tuple[bool, List[BaseGeometry]]] = []
    for obj in gf.objects:
        for prim in obj.to_primitives(MM):
            shp = _primitive_to_shapely(prim)
            if shp is None or shp.is_empty or shp.area <= 0:
                continue
            dark = bool(getattr(prim, "polarity_dark", True))
            if batches and batches[-1][0] == dark:
                batches[-1][1].append(shp)
            else:
                batches.append((dark, [shp]))

    result: BaseGeometry = Polygon()
    for dark, shapes in batches:
        merged = unary_union(shapes)
        if not merged.is_valid:
            merged = merged.buffer(0)
        if dark:
            result = merged if result.is_empty else result.union(merged)
        else:
            if not result.is_empty:
                result = result.difference(merged)
        if not result.is_valid:
            result = result.buffer(0)

    return result


def parse_gerber_outline(path: Path) -> BaseGeometry:
    """
    Извлекает замкнутый полигон контура платы из Gerber-файла контура (GKO / GM1 / Edge.Cuts).
    Корректно обрабатывает контур, нарисованный как линиями (D01), так и регионом (G36/G37).
    """
    gf = GerberFile.open(path)
    lines: List[LineString] = []
    regions: List[BaseGeometry] = []

    for obj in gf.objects:
        for prim in obj.to_primitives(MM):
            if isinstance(prim, gp.Line):
                if abs(prim.x1 - prim.x2) > 1e-8 or abs(prim.y1 - prim.y2) > 1e-8:
                    lines.append(LineString([(prim.x1, prim.y1), (prim.x2, prim.y2)]))
            elif isinstance(prim, gp.Arc):
                pts = gp.approximate_arc(
                    prim.cx, prim.cy, prim.x1, prim.y1, prim.x2, prim.y2,
                    prim.clockwise, max_error=ARC_MAX_ERROR_MM
                )
                if len(pts) >= 2:
                    lines.append(LineString(pts))
            elif isinstance(prim, gp.ArcPoly):
                shp = _primitive_to_shapely(prim)
                if shp is not None and not shp.is_empty:
                    regions.append(shp)

    candidates: List[Polygon] = []
    if lines:
        # Сшиваем сегменты контура (с допуском на микрозазоры в углах)
        merged_lines = unary_union(lines)
        polys = list(polygonize(merged_lines))
        if not polys and not merged_lines.is_empty:
            # Если есть микроскопический разрыв контура в пару микрон — замыкаем через тонкий буфер
            polys = list(polygonize(merged_lines.buffer(0.01).boundary))
        candidates.extend(polys)

    for reg in regions:
        if isinstance(reg, Polygon):
            candidates.append(reg)
        elif isinstance(reg, MultiPolygon):
            candidates.extend(reg.geoms)

    if not candidates:
        # Fallback: огибающий прямоугольник по объектам файла контура
        bb = gf.bounding_box(MM)
        if bb and bb[0][0] is not None:
            (x1, y1), (x2, y2) = bb
            return Polygon([(x1, y1), (x2, y1), (x2, y2), (x1, y2)])
        return Polygon()

    # Внешний контур платы — самый крупный полигон, внутренние вырезы (окна) вычитаются из него
    candidates.sort(key=lambda p: p.area, reverse=True)
    outer = Polygon(candidates[0].exterior)
    for inner in candidates[1:]:
        if outer.contains(inner.representative_point()) and inner.area < outer.area * 0.98:
            outer = outer.difference(Polygon(inner.exterior))
    return outer


def load_single_file(
    path: Path,
    drill_format: DrillFormat = DrillFormat.FMT_4_3,
    forced_role: Optional[LayerRole] = None,
) -> LoadedFile:
    """Загружает файл и заполняет геометрию согласно его роли."""
    role = forced_role if forced_role is not None else guess_layer_role(path)
    lf = LoadedFile(path=path, enabled=(role != LayerRole.IGNORE), role=role)
    parse_loaded_file(lf, drill_format)
    return lf


def parse_loaded_file(lf: LoadedFile, drill_format: DrillFormat) -> None:
    """Перепарсивает файл при смене роли или формата сверловки (4:2 / 4:3 / 4:4)."""
    lf.error = None
    lf.copper_geometry = None
    lf.outline_geometry = None
    lf.drills = []
    lf.bbox_mm = None

    try:
        if lf.role == LayerRole.IGNORE:
            lf.summary = "Пропущен"
            return

        if lf.role == LayerRole.DRILL:
            drills, detected = parse_excellon_file(lf.path, drill_format)
            lf.drills = drills
            lf.detected_drill_format = detected
            holes_n = sum(1 for d in drills if not d.is_slot)
            slots_n = sum(1 for d in drills if d.is_slot)
            if drills:
                xs = [x for d in drills for x in (d.x1, d.x2)]
                ys = [y for d in drills for y in (d.y1, d.y2)]
                lf.bbox_mm = (min(xs), min(ys), max(xs), max(ys))
            parts = [f"Отверстий: {holes_n}"]
            if slots_n:
                parts.append(f"пазов: {slots_n}")
            parts.append(f"формат {drill_format.value}")
            lf.summary = ", ".join(parts)
            return

        if lf.role == LayerRole.COPPER:
            geom = parse_gerber_copper(lf.path)
            lf.copper_geometry = geom
            if not geom.is_empty:
                minx, miny, maxx, maxy = geom.bounds
                lf.bbox_mm = (minx, miny, maxx, maxy)
                lf.summary = f"Медь: {maxx - minx:.2f} × {maxy - miny:.2f} мм"
            else:
                lf.summary = "Медь (пустой слой)"
            return

        if lf.role == LayerRole.OUTLINE:
            geom = parse_gerber_outline(lf.path)
            lf.outline_geometry = geom
            if not geom.is_empty:
                minx, miny, maxx, maxy = geom.bounds
                lf.bbox_mm = (minx, miny, maxx, maxy)
                lf.summary = f"Контур: {maxx - minx:.2f} × {maxy - miny:.2f} мм"
            else:
                lf.summary = "Контур (не найден)"
            return

    except Exception as exc:
        lf.error = str(exc)
        lf.summary = f"Ошибка: {exc}"
