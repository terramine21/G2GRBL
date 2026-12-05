from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import List, Optional, Tuple
from shapely.geometry.base import BaseGeometry


class LayerRole(str, Enum):
    COPPER = "copper"       # Медный слой (GTL, GBL и др.)
    OUTLINE = "outline"     # Контур платы (GKO, GM1 и др.)
    DRILL = "drill"         # Файл сверловки Excellon (TXT, DRL и др.)
    IGNORE = "ignore"       # Не использовать


class DrillFormat(str, Enum):
    FMT_4_2 = "4:2"
    FMT_4_3 = "4:3"
    FMT_4_4 = "4:4"

    @property
    def int_digits(self) -> int:
        return int(self.value.split(":")[0])

    @property
    def dec_digits(self) -> int:
        return int(self.value.split(":")[1])


class SpotShape(str, Enum):
    CIRCLE = "circle"       # Круглое пятно (задаётся диаметром)
    SQUARE = "square"       # Квадратное / прямоугольное пятно (задаётся X × Y)


class ProcessMode(str, Enum):
    NEGATIVE_FILL = "negative_fill"       # Полное выжигание краски (негатив под Fill)
    ISOLATION_LINE = "isolation_line"     # Контурная изоляция дорожек (N проходов Line)
    COMBINED = "combined"                 # Контур Line + заливка негатива Fill


class HoleMode(str, Enum):
    REAL_SIZE = "real_size"               # Реальный диаметр отверстия (с учётом пятна)
    PILOT_CENTER = "pilot_center"         # Кернение фиксированным диаметром по центру


@dataclass
class DrillPrimitive:
    """Круглое отверстие (x1==x2, y1==y2) или фрезерованный паз/слот (G85/G01)."""
    x1: float
    y1: float
    x2: float
    y2: float
    diameter_mm: float
    tool_id: int = 0
    plated: bool = True

    @property
    def is_slot(self) -> bool:
        return abs(self.x1 - self.x2) > 1e-6 or abs(self.y1 - self.y2) > 1e-6


@dataclass
class LoadedFile:
    path: Path
    enabled: bool = True
    role: LayerRole = LayerRole.COPPER
    detected_drill_format: Optional[DrillFormat] = None
    copper_geometry: Optional[BaseGeometry] = None
    outline_geometry: Optional[BaseGeometry] = None
    drills: List[DrillPrimitive] = field(default_factory=list)
    bbox_mm: Optional[Tuple[float, float, float, float]] = None
    summary: str = ""
    error: Optional[str] = None


@dataclass
class JobSettings:
    drill_format: DrillFormat = DrillFormat.FMT_4_3
    spot_shape: SpotShape = SpotShape.CIRCLE
    spot_diameter_mm: float = 0.08          # Диаметр круглого пятна лазера (мм)
    spot_width_mm: float = 0.08             # Ширина X квадратного/прямоугольного пятна (мм)
    spot_height_mm: float = 0.08            # Высота Y квадратного/прямоугольного пятна (мм)
    spot_square_lock: bool = True           # Связь X == Y (чистый квадрат)
    process_mode: ProcessMode = ProcessMode.NEGATIVE_FILL
    isolation_passes: int = 2               # Число проходов изоляции (для Line / Combined)
    isolation_overlap_pct: float = 35.0     # Перекрытие проходов (%)
    hole_mode: HoleMode = HoleMode.REAL_SIZE
    pilot_diameter_mm: float = 0.35         # Диаметр кернения в режиме PILOT_CENTER (мм)
    min_hole_burn_mm: float = 0.12          # Мин. размер выжигания внутри узкого отверстия (мм)
    burn_holes_in_copper: bool = True       # Вычитать/выжигать отверстия прямо в основном слое
    separate_holes_layer: bool = False      # Выносить контуры отверстий в отдельный слой C03
    export_board_outline: bool = True       # Добавлять контур обрезки платы на слой C02
    export_alignment_frame: bool = False    # Добавлять служебную рамку T1
    mirror_horizontal: bool = False         # Зеркалировать по горизонтали (для нижнего слоя)
    board_margin_mm: float = 0.0            # Дополнительный отступ рамки платы, если нет файла контура


@dataclass
class ProcessedJob:
    """Результат геометрического расчёта (в локальных координатах платы 0..W, 0..H мм, +Y вверх)."""
    width_mm: float
    height_mm: float
    board_poly: BaseGeometry                # Полигон контура платы
    raw_copper: BaseGeometry                # Исходная медь (для предпросмотра)
    compensated_copper: BaseGeometry        # Медь с компенсацией пятна
    raw_holes: BaseGeometry                 # Исходные отверстия (реальный размер сверла)
    burn_holes: BaseGeometry                # Выжигаемая геометрия отверстий (с учётом пятна/кернения)
    burn_fill_area: BaseGeometry            # Зона выжигания краски (негатив, C00 Fill)
    isolation_paths: List[BaseGeometry]     # Линии/кольца контурной изоляции (C01 Line)
    hole_count: int = 0
    slot_count: int = 0
