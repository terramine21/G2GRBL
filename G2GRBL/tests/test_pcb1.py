from __future__ import annotations

import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from shapely.geometry import Point

from core.geometry import process_job
from core.loader import load_single_file, parse_loaded_file
from core.models import (
    DrillFormat,
    HoleMode,
    JobSettings,
    LayerRole,
    ProcessMode,
    SpotShape,
)
from core.svg_exporter import (
    LB_COLOR_C00_FILL,
    LB_COLOR_C01_ISO,
    LB_COLOR_C02_CUT,
    LB_COLOR_C03_HOLES,
    LB_COLOR_T1_TOOL,
    export_lightburn_svg,
)

FOR_TEST_DIR = Path(__file__).resolve().parent.parent / "forTest" / "test1"
GBL_PATH = FOR_TEST_DIR / "PCB1.GBL"
TXT_PATH = FOR_TEST_DIR / "PCB1.TXT"


def test_load_and_drill_formats_4_2_4_3_4_4():
    assert GBL_PATH.is_file()
    assert TXT_PATH.is_file()

    gbl = load_single_file(GBL_PATH)
    assert gbl.role == LayerRole.COPPER
    assert gbl.error is None
    assert gbl.copper_geometry is not None and not gbl.copper_geometry.is_empty

    txt = load_single_file(TXT_PATH, drill_format=DrillFormat.FMT_4_3)
    assert txt.role == LayerRole.DRILL
    assert txt.detected_drill_format == DrillFormat.FMT_4_3
    assert len(txt.drills) == 8

    for d in txt.drills:
        assert gbl.copper_geometry.contains(Point(d.x1, d.y1)), f"Отверстие ({d.x1}, {d.y1}) вне меди!"

    assert pytest.approx(txt.drills[0].x1, abs=1e-4) == 14.210
    assert pytest.approx(txt.drills[0].y1, abs=1e-4) == 2.500

    parse_loaded_file(txt, DrillFormat.FMT_4_2)
    assert pytest.approx(txt.drills[0].x1, abs=1e-4) == 142.10
    assert pytest.approx(txt.drills[0].y1, abs=1e-4) == 25.00

    parse_loaded_file(txt, DrillFormat.FMT_4_4)
    assert pytest.approx(txt.drills[0].x1, abs=1e-4) == 1.4210
    assert pytest.approx(txt.drills[0].y1, abs=1e-4) == 0.2500


def test_circle_and_square_spot_compensation_and_mirroring():
    gbl = load_single_file(GBL_PATH)
    txt = load_single_file(TXT_PATH, drill_format=DrillFormat.FMT_4_3)

    s_circle = JobSettings(
        drill_format=DrillFormat.FMT_4_3,
        spot_shape=SpotShape.CIRCLE,
        spot_diameter_mm=0.10,
        process_mode=ProcessMode.NEGATIVE_FILL,
        burn_holes_in_copper=True,
    )
    job_c = process_job([gbl, txt], s_circle)

    s_square = JobSettings(
        drill_format=DrillFormat.FMT_4_3,
        spot_shape=SpotShape.SQUARE,
        spot_width_mm=0.10,
        spot_height_mm=0.10,
        process_mode=ProcessMode.NEGATIVE_FILL,
        burn_holes_in_copper=True,
    )
    job_sq = process_job([gbl, txt], s_square)

    # Квадратное пятно 0.10×0.10 имеет большую площадь охвата по диагоналям, чем круг Ø0.10
    assert job_sq.compensated_copper.area > job_c.compensated_copper.area > job_c.raw_copper.area
    assert job_sq.burn_holes.area < job_c.burn_holes.area < job_c.raw_holes.area

    # Прямоугольное асимметричное пятно 0.06 × 0.14 мм
    s_rect = JobSettings(
        drill_format=DrillFormat.FMT_4_3,
        spot_shape=SpotShape.SQUARE,
        spot_width_mm=0.06,
        spot_height_mm=0.14,
        spot_square_lock=False,
        process_mode=ProcessMode.COMBINED,
        isolation_passes=2,
    )
    job_rect = process_job([gbl, txt], s_rect)
    assert not job_rect.burn_fill_area.is_empty
    assert len(job_rect.isolation_paths) == 2

    ox, oy = gbl.copper_geometry.bounds[0], gbl.copper_geometry.bounds[1]
    for d in txt.drills:
        lx, ly = d.x1 - ox, d.y1 - oy
        assert job_sq.burn_fill_area.contains(Point(lx, ly))
        ring_probe = Point(lx + d.diameter_mm / 2.0 + 0.15, ly)
        assert not job_sq.burn_fill_area.contains(ring_probe)

    # Проверка зеркалирования
    s_mirrored = JobSettings(
        drill_format=DrillFormat.FMT_4_3,
        spot_shape=SpotShape.SQUARE,
        spot_width_mm=0.08,
        spot_height_mm=0.08,
        mirror_horizontal=True,
    )
    job_m = process_job([gbl, txt], s_mirrored)
    for d in txt.drills:
        lx = job_m.width_mm - (d.x1 - ox)
        ly = d.y1 - oy
        assert job_m.burn_fill_area.contains(Point(lx, ly))


def test_lightburn_svg_export_all_layers(tmp_path: Path):
    gbl = load_single_file(GBL_PATH)
    txt = load_single_file(TXT_PATH, drill_format=DrillFormat.FMT_4_3)

    settings = JobSettings(
        drill_format=DrillFormat.FMT_4_3,
        spot_shape=SpotShape.SQUARE,
        spot_width_mm=0.08,
        spot_height_mm=0.08,
        process_mode=ProcessMode.COMBINED,
        isolation_passes=2,
        hole_mode=HoleMode.PILOT_CENTER,
        pilot_diameter_mm=0.35,
        burn_holes_in_copper=True,
        separate_holes_layer=True,
        export_board_outline=True,
        export_alignment_frame=True,
    )
    job = process_job([gbl, txt], settings)
    out_svg = tmp_path / "pcb1_lightburn.svg"
    export_lightburn_svg(job, settings, out_svg)

    assert out_svg.is_file()
    tree = ET.parse(out_svg)
    root = tree.getroot()
    assert root.attrib["width"].endswith("mm")
    assert root.attrib["height"].endswith("mm")
    assert root.attrib["viewBox"] == f"0 0 {job.width_mm:.4f} {job.height_mm:.4f}"

    svg_text = out_svg.read_text(encoding="utf-8")
    assert LB_COLOR_C00_FILL in svg_text
    assert LB_COLOR_C01_ISO in svg_text
    assert LB_COLOR_C02_CUT in svg_text
    assert LB_COLOR_C03_HOLES in svg_text
    assert LB_COLOR_T1_TOOL in svg_text


def test_gui_labels_wheel_arrow_locks_and_fortest_offscreen():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QWheelEvent
    from PySide6.QtWidgets import QApplication
    from ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    win = MainWindow(initial_paths=[FOR_TEST_DIR])
    assert win._current_job is not None
    assert win._current_job.hole_count == 8

    # Проверка новых надписей и одинаковых размеров кнопок вида
    assert win.btn_view_raw.text() == "Оригинал"
    assert win.btn_view_lb.text() == "Результат"
    assert win.btn_view_spot.text() == "До/После"
    assert win.btn_view_raw.size() == win.btn_view_lb.size() == win.btn_view_spot.size()
    assert win.btn_view_raw.toolTip() != ""
    assert win.btn_view_lb.toolTip() != ""
    assert win.btn_view_spot.toolTip() != ""

    # Проверка отсутствия подписей цветов в блоке 3
    for chk in (win.chk_sep_holes, win.chk_outline_c02, win.chk_align_t1):
        txt = chk.text().lower()
        assert "зел" not in txt
        assert "красн" not in txt
        assert "tool" not in txt

    # Проверка блокировки колёсика и стрелок на полях ввода и списках
    orig_spot = win.spn_spot.value()
    wheel_ev = QWheelEvent(
        QPointF(5, 5), QPointF(5, 5), QPoint(0, 120), QPoint(0, 120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    app.sendEvent(win.spn_spot, wheel_ev)
    assert win.spn_spot.value() == orig_spot

    up_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier)
    app.sendEvent(win.spn_spot, up_ev)
    assert win.spn_spot.value() == orig_spot

    orig_mode_idx = win.cmb_mode.currentIndex()
    app.sendEvent(win.cmb_mode, wheel_ev)
    app.sendEvent(win.cmb_mode, up_ev)
    down_ev = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
    app.sendEvent(win.cmb_mode, down_ev)
    assert win.cmb_mode.currentIndex() == orig_mode_idx

    win.close()


def test_standalone_npth_hole_and_combined_trench_and_test2():
    from core.models import DrillPrimitive, LoadedFile

    gbl = load_single_file(GBL_PATH)
    txt = load_single_file(TXT_PATH, drill_format=DrillFormat.FMT_4_3)

    # 1. В комбинированном режиме область заливки C00 меньше, чем в обычном негативе
    #    (не выжигает повторно векторные проходы изоляции вокруг дорожек)
    job_neg = process_job(
        [gbl, txt],
        JobSettings(process_mode=ProcessMode.NEGATIVE_FILL, spot_diameter_mm=0.10),
    )
    job_comb = process_job(
        [gbl, txt],
        JobSettings(process_mode=ProcessMode.COMBINED, spot_diameter_mm=0.10, isolation_passes=2),
    )
    assert len(job_comb.isolation_paths) == 2
    assert job_comb.burn_fill_area.area < job_neg.burn_fill_area.area

    # 2. Крепёжное отверстие в зоне без меди не должно теряться в режиме контурной изоляции
    test2_dir = FOR_TEST_DIR.parent / "test2"
    if test2_dir.is_dir():
        gm1 = load_single_file(test2_dir / "PCB1.GM1")
        assert gm1.role == LayerRole.OUTLINE
        # В точке (6.5, 5.5) вырез полигона (%LPC*%), меди там нет
        custom_drill = LoadedFile(
            path=TXT_PATH,
            enabled=True,
            role=LayerRole.DRILL,
            drills=[DrillPrimitive(x1=16.5, y1=6.0, x2=16.5, y2=6.0, diameter_mm=0.8)],
        )
        job_iso = process_job(
            [gbl, gm1, custom_drill],
            JobSettings(process_mode=ProcessMode.ISOLATION_LINE, spot_diameter_mm=0.08, isolation_passes=2),
        )
        assert pytest.approx(job_iso.width_mm, abs=1e-3) == 29.0
        assert pytest.approx(job_iso.height_mm, abs=1e-3) == 12.0
        assert len(job_iso.isolation_paths) == 2
        # Контур одиночного отверстия присутствует в 1-м проходе
        assert job_iso.isolation_paths[0].distance(Point(16.5, 6.0)) < 0.5


def test_menus_themes_and_point_to_point_measurement():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    from ui.canvas import mm_to_mil
    from ui.main_window import APP_AUTHOR, APP_VERSION, MainWindow

    assert APP_VERSION == "0.1"
    assert APP_AUTHOR == "terramine21"
    assert pytest.approx(mm_to_mil(2.54), abs=1e-4) == 100.0

    app = QApplication.instance() or QApplication([])
    win = MainWindow(initial_paths=[FOR_TEST_DIR])
    win.resize(1440, 890)
    win.show()
    app.processEvents()

    # Проверка вкладок верхнего меню
    menu_titles = [a.text() for a in win.menuBar().actions()]
    assert menu_titles == ["Файл", "Инструменты", "Настройки", "Помощь"]

    # Проверка порядка: сначала квадрат «Вписать плату» (левее), затем «Сетка (мм)» (правее)
    assert win.fit_square.pos().x() < win.chk_grid.pos().x()

    # Проверка легенды До/После («Отверстие»)
    win.btn_view_spot.click()
    app.processEvents()
    legend_texts = [t for _, t in win.legend_bar._items]
    assert "<b>Отверстие</b>" in legend_texts
    assert all("Прожиг" not in t for t in legend_texts)

    # Проверка переключения на белую (светлую) тему и обратно
    win.act_theme_light.trigger()
    app.processEvents()
    assert win._light_theme is True
    assert win.canvas.is_light_theme is True

    # Проверка инструмента «Измерить точка-точка» (мм и mil в скобках)
    win.act_measure.setChecked(True)
    app.processEvents()
    assert win.canvas.is_measure_active is True
    assert win.measure_bar.isVisible() is True

    win.canvas._measure_p1 = (2.0, 2.75)
    win.canvas._measure_p2 = (4.54, 5.29)
    win.canvas._measure_finalized = True
    win.canvas._update_measure_graphics()
    win._on_measurement_updated(win.canvas._measure_p1, win.canvas._measure_p2, True)

    txt = win.lbl_measure_info.text()
    assert "2.540 мм (100.0 mil)" in txt
    assert "Точка 1:" in txt and "Точка 2:" in txt
    assert "ΔX:" in txt and "ΔY:" in txt

    # Возврат тёмной темы по умолчанию для чистых настроек
    win.act_measure.setChecked(False)
    win.act_theme_dark.trigger()
    win.close()


