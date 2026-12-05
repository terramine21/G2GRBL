from __future__ import annotations

import json
import math
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import List, Optional, Tuple

from PySide6.QtCore import QRectF, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QColor,
    QDragEnterEvent,
    QDropEvent,
    QKeyEvent,
    QKeySequence,
    QPainter,
    QPen,
    QShortcut,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.geometry import process_job
from core.loader import load_single_file, parse_loaded_file
from core.models import (
    DrillFormat,
    HoleMode,
    JobSettings,
    LayerRole,
    LoadedFile,
    ProcessedJob,
    ProcessMode,
    SpotShape,
)
from core.svg_exporter import export_lightburn_svg
from ui.canvas import PcbPreviewCanvas, PreviewMode, mm_to_mil

APP_VERSION = "0.1"
APP_AUTHOR = "terramine21"

ROLE_LABELS = [
    (LayerRole.COPPER, "Медь (Gerber)"),
    (LayerRole.DRILL, "Сверловка (Excellon)"),
    (LayerRole.OUTLINE, "Контур платы"),
    (LayerRole.IGNORE, "Игнорировать"),
]

_BLOCKED_SPIN_KEYS = {
    Qt.Key.Key_Up,
    Qt.Key.Key_Down,
    Qt.Key.Key_PageUp,
    Qt.Key.Key_PageDown,
}

_BLOCKED_COMBO_KEYS = {
    Qt.Key.Key_Up,
    Qt.Key.Key_Down,
    Qt.Key.Key_Left,
    Qt.Key.Key_Right,
    Qt.Key.Key_PageUp,
    Qt.Key.Key_PageDown,
    Qt.Key.Key_Home,
    Qt.Key.Key_End,
}


class LockedDoubleSpinBox(QDoubleSpinBox):
    """Числовое поле без изменения значения колёсиком мыши и стрелками клавиатуры."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in _BLOCKED_SPIN_KEYS:
            event.ignore()
            return
        super().keyPressEvent(event)


class LockedSpinBox(QSpinBox):
    """Целочисленное поле без изменения значения колёсиком мыши и стрелками клавиатуры."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in _BLOCKED_SPIN_KEYS:
            event.ignore()
            return
        super().keyPressEvent(event)


class LockedComboBox(QComboBox):
    """Выпадающий список без переключения колёсиком мыши и стрелками клавиатуры."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in _BLOCKED_COMBO_KEYS:
            event.ignore()
            return
        super().keyPressEvent(event)


class FlatColorDot(QWidget):
    """Чистый плоский кружок одного цвета без градиента, обводки и тени."""

    def __init__(self, hex_color: str, diameter: int = 12, parent=None) -> None:
        super().__init__(parent)
        self._color = QColor(hex_color)
        self.setFixedSize(diameter, diameter)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(self._color))
        d = min(self.width(), self.height()) - 1.0
        painter.drawEllipse(QRectF(0.5, 0.5, d, d))


class LegendBar(QWidget):
    """Строка сухой легенды: плоские кружки точного цвета предпросмотра + лаконичный текст."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._light_theme = False
        self._items: List[Tuple[str, str]] = []
        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(2, 2, 2, 2)
        self._layout.setSpacing(14)

    def set_light_theme(self, light: bool) -> None:
        if self._light_theme != light:
            self._light_theme = light
            self.set_items(self._items)

    def set_items(self, items: List[Tuple[str, str]]) -> None:
        self._items = list(items)
        while self._layout.count():
            child = self._layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        text_col = "#1e293b" if self._light_theme else "#cbd5e1"
        for color_hex, html_text in items:
            pair = QWidget(self)
            pair_layout = QHBoxLayout(pair)
            pair_layout.setContentsMargins(0, 0, 0, 0)
            pair_layout.setSpacing(6)

            dot = FlatColorDot(color_hex, diameter=12, parent=pair)
            lbl = QLabel(html_text, pair)
            lbl.setStyleSheet(f"color: {text_col}; font-size: 12px; background: transparent;")
            pair_layout.addWidget(dot)
            pair_layout.addWidget(lbl)
            self._layout.addWidget(pair)

        self._layout.addStretch()


class FitSquareIcon(QWidget):
    """Кликабельный квадрат без кнопки и подписи (с всплывающей подсказкой «Вписать плату»)."""

    clicked = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setFixedSize(20, 20)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Вписать плату")
        self._hovered = False
        self._light_theme = False

    def set_light_theme(self, light: bool) -> None:
        self._light_theme = light
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if self._hovered:
            color = QColor("#2563eb" if self._light_theme else "#60a5fa")
        else:
            color = QColor("#334155" if self._light_theme else "#cbd5e1")
        pen = QPen(color, 1.6)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(3, 3, 13, 13)


def _fmt_mm_mil(val_mm: float) -> str:
    return f"{val_mm:.3f} мм ({mm_to_mil(val_mm):.1f} mil)"


def _find_default_lightburn_exe() -> Optional[Path]:
    candidates = [
        Path(r"C:\Program Files\LightBurn\LightBurn.exe"),
        Path(r"C:\Program Files (x86)\LightBurn\LightBurn.exe"),
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "LightBurn" / "LightBurn.exe")
    for p in candidates:
        if p.is_file():
            return p
    return None


class MainWindow(QMainWindow):
    def __init__(self, initial_paths: Optional[List[Path]] = None) -> None:
        super().__init__()
        self.setWindowTitle(f"G2GRBL v{APP_VERSION} — Подготовка печатных плат в SVG")
        self.resize(1440, 890)
        self.setAcceptDrops(True)

        self._qsettings = QSettings("G2GRBL", "G2GRBL_Desktop")
        self._files: List[LoadedFile] = []
        self._settings = JobSettings()
        self._current_job: Optional[ProcessedJob] = None
        self._updating_ui = False
        self._light_theme = False

        self._recalc_timer = QTimer(self)
        self._recalc_timer.setSingleShot(True)
        self._recalc_timer.setInterval(100)
        self._recalc_timer.timeout.connect(self._recalculate_now)

        self._build_menu()
        self._build_ui()
        self._setup_shortcuts()
        self._restore_saved_settings()
        self._apply_theme(self._light_theme)

        if initial_paths:
            self.load_paths(initial_paths, clear_existing=True)

    # ---------------- ТЕМЫ ОФОРМЛЕНИЯ (ТЁМНАЯ И БЕЛАЯ) ----------------
    def _apply_theme(self, light: bool) -> None:
        self._light_theme = light
        check_svg = (Path(__file__).resolve().parent / "check.svg").as_posix()

        if light:
            qss = f"""
            QMainWindow, QWidget {{
                background-color: #ffffff;
                color: #0f172a;
                font-family: "Segoe UI", sans-serif;
                font-size: 13px;
            }}
            QMenuBar {{
                background-color: #f8fafc;
                color: #0f172a;
                border-bottom: 1px solid #e2e8f0;
                padding: 2px 4px;
            }}
            QMenuBar::item:selected {{
                background-color: #e2e8f0;
                border-radius: 4px;
            }}
            QMenu {{
                background-color: #ffffff;
                color: #0f172a;
                border: 1px solid #cbd5e1;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 5px 24px 5px 22px;
                border-radius: 3px;
            }}
            QMenu::item:selected {{
                background-color: #dbeafe;
                color: #1e3a8a;
            }}
            QGroupBox {{
                background-color: #f8fafc;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                margin-top: 10px;
                padding: 10px 8px 8px 8px;
                font-weight: 600;
                color: #1d4ed8;
            }}
            QGroupBox::title {{
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
                background-color: #ffffff;
            }}
            QLabel {{
                background-color: transparent;
                color: #0f172a;
            }}
            QPushButton {{
                background-color: #f1f5f9;
                border: 1px solid #cbd5e1;
                border-radius: 5px;
                padding: 5px 10px;
                color: #0f172a;
            }}
            QPushButton:hover {{
                background-color: #e2e8f0;
                border-color: #3b82f6;
            }}
            QPushButton:checked {{
                background-color: #2563eb;
                border-color: #1d4ed8;
                color: #ffffff;
                font-weight: 600;
            }}
            QPushButton#primaryExportBtn {{
                background-color: #16a34a;
                border-color: #15803d;
                color: #ffffff;
                font-weight: 700;
                font-size: 14px;
                padding: 9px 14px;
            }}
            QPushButton#primaryExportBtn:hover {{
                background-color: #15803d;
            }}
            QPushButton#lightburnOpenBtn {{
                background-color: #ea580c;
                border-color: #c2410c;
                color: #ffffff;
                font-weight: 700;
                padding: 8px 12px;
            }}
            QPushButton#lightburnOpenBtn:hover {{
                background-color: #c2410c;
            }}
            QDoubleSpinBox, QSpinBox, QComboBox {{
                background-color: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 4px;
                padding: 4px 6px;
                color: #0f172a;
            }}
            QDoubleSpinBox:disabled, QSpinBox:disabled {{
                background-color: #f1f5f9;
                color: #64748b;
            }}
            QCheckBox {{
                background-color: transparent;
                color: #0f172a;
            }}
            QCheckBox::indicator {{
                width: 15px;
                height: 15px;
                border: 1px solid #64748b;
                border-radius: 3px;
                background-color: #ffffff;
            }}
            QCheckBox::indicator:hover {{
                border-color: #2563eb;
            }}
            QCheckBox::indicator:checked {{
                background-color: #2563eb;
                border-color: #1d4ed8;
                image: url({check_svg});
            }}
            QTableWidget {{
                background-color: #ffffff;
                border: 1px solid #cbd5e1;
                gridline-color: #e2e8f0;
                selection-background-color: #dbeafe;
                selection-color: #0f172a;
                color: #0f172a;
            }}
            QHeaderView::section {{
                background-color: #f1f5f9;
                color: #334155;
                border: none;
                border-bottom: 1px solid #cbd5e1;
                padding: 5px;
                font-weight: 600;
            }}
            QStatusBar {{
                background-color: #f8fafc;
                color: #334155;
                border-top: 1px solid #e2e8f0;
            }}
            QToolTip {{
                background-color: #ffffff;
                color: #0f172a;
                border: 1px solid #94a3b8;
                padding: 4px 6px;
            }}
            """
            summary_qss = (
                "background-color: #ffffff; border: 1px solid #cbd5e1; "
                "border-radius: 5px; padding: 8px; color: #0f172a;"
            )
            measure_qss = (
                "QFrame#measureBar { background-color: #f5f3ff; border: 1px solid #c4b5fd; border-radius: 5px; }"
            )
            muted_col = "#475569"
            view_lbl_col = "#1e293b"
        else:
            qss = f"""
            QMainWindow, QWidget {{
                background-color: #1b2028;
                color: #e2e8f0;
                font-family: "Segoe UI", sans-serif;
                font-size: 13px;
            }}
            QMenuBar {{
                background-color: #161a22;
                color: #e2e8f0;
                border-bottom: 1px solid #283140;
                padding: 2px 4px;
            }}
            QMenuBar::item:selected {{
                background-color: #2b3545;
                border-radius: 4px;
            }}
            QMenu {{
                background-color: #1e2430;
                color: #e2e8f0;
                border: 1px solid #384457;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 5px 24px 5px 22px;
                border-radius: 3px;
            }}
            QMenu::item:selected {{
                background-color: #2563eb;
                color: #ffffff;
            }}
            QGroupBox {{
                border: 1px solid #2e3746;
                border-radius: 6px;
                margin-top: 10px;
                padding: 10px 8px 8px 8px;
                font-weight: 600;
                color: #93c5fd;
            }}
            QGroupBox::title {{
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 5px;
            }}
            QPushButton {{
                background-color: #2b3545;
                border: 1px solid #3c4a60;
                border-radius: 5px;
                padding: 5px 10px;
                color: #f1f5f9;
            }}
            QPushButton:hover {{
                background-color: #364357;
                border-color: #60a5fa;
            }}
            QPushButton:checked {{
                background-color: #2563eb;
                border-color: #60a5fa;
                color: #ffffff;
                font-weight: 600;
            }}
            QPushButton#primaryExportBtn {{
                background-color: #16a34a;
                border-color: #22c55e;
                font-weight: 700;
                font-size: 14px;
                padding: 9px 14px;
            }}
            QPushButton#primaryExportBtn:hover {{
                background-color: #15803d;
            }}
            QPushButton#lightburnOpenBtn {{
                background-color: #ea580c;
                border-color: #fb923c;
                font-weight: 700;
                padding: 8px 12px;
            }}
            QPushButton#lightburnOpenBtn:hover {{
                background-color: #c2410c;
            }}
            QDoubleSpinBox, QSpinBox, QComboBox {{
                background-color: #13171e;
                border: 1px solid #384457;
                border-radius: 4px;
                padding: 4px 6px;
                color: #f8fafc;
            }}
            QDoubleSpinBox:disabled, QSpinBox:disabled {{
                background-color: #191e26;
                color: #64748b;
            }}
            QCheckBox::indicator {{
                width: 15px;
                height: 15px;
                border: 1px solid #64748b;
                border-radius: 3px;
                background-color: #13171e;
            }}
            QCheckBox::indicator:hover {{
                border-color: #93c5fd;
            }}
            QCheckBox::indicator:checked {{
                background-color: #2563eb;
                border-color: #60a5fa;
                image: url({check_svg});
            }}
            QTableWidget {{
                background-color: #13171e;
                border: 1px solid #2e3746;
                gridline-color: #252d3a;
                selection-background-color: #1e3a5f;
            }}
            QHeaderView::section {{
                background-color: #232b38;
                color: #cbd5e1;
                border: none;
                border-bottom: 1px solid #334155;
                padding: 5px;
                font-weight: 600;
            }}
            QStatusBar {{
                background-color: #13171e;
                color: #94a3b8;
                border-top: 1px solid #283140;
            }}
            QToolTip {{
                background-color: #0f172a;
                color: #f8fafc;
                border: 1px solid #475569;
                padding: 4px 6px;
            }}
            """
            summary_qss = (
                "background-color: #13171e; border: 1px solid #2e3746; "
                "border-radius: 5px; padding: 8px; color: #e2e8f0;"
            )
            measure_qss = (
                "QFrame#measureBar { background-color: #231d33; border: 1px solid #6d28d9; border-radius: 5px; }"
            )
            muted_col = "#94a3b8"
            view_lbl_col = "#cbd5e1"

        self.setStyleSheet(qss)
        self.lbl_summary.setStyleSheet(summary_qss)
        self.measure_bar.setStyleSheet(measure_qss)
        self.lbl_detected_fmt.setStyleSheet(f"color: {muted_col}; font-size: 12px;")
        self.lbl_view_caption.setStyleSheet(f"font-weight: 600; color: {view_lbl_col};")

        self.canvas.set_light_theme(light)
        self.fit_square.set_light_theme(light)
        self.legend_bar.set_light_theme(light)
        self._update_legend_items()
        if self._current_job is not None:
            self._update_summary_box(self._current_job, self._settings)

        self.act_theme_light.setChecked(light)
        self.act_theme_dark.setChecked(not light)
        self._qsettings.setValue("light_theme", light)

    # ---------------- ВЕРХНЕЕ МЕНЮ ----------------
    def _build_menu(self) -> None:
        menubar = self.menuBar()

        # 1. ФАЙЛ
        file_menu = menubar.addMenu("Файл")

        act_folder = QAction("Открыть папку с файлами платы...", self)
        act_folder.setShortcut("Ctrl+O")
        act_folder.triggered.connect(self._on_open_folder)
        file_menu.addAction(act_folder)

        act_files = QAction("Добавить отдельные файлы...", self)
        act_files.setShortcut("Ctrl+Shift+O")
        act_files.triggered.connect(self._on_add_files)
        file_menu.addAction(act_files)

        test1_dir = Path(__file__).resolve().parent.parent / "forTest" / "test1"
        if test1_dir.is_dir():
            act_test = QAction("Загрузить тестовый набор (forTest/test1)", self)
            act_test.triggered.connect(lambda: self.load_paths([test1_dir], clear_existing=True))
            file_menu.addAction(act_test)

        file_menu.addSeparator()
        act_save_preset = QAction("Сохранить пресет настроек...", self)
        act_save_preset.triggered.connect(self._on_save_preset)
        file_menu.addAction(act_save_preset)

        act_load_preset = QAction("Загрузить пресет настроек...", self)
        act_load_preset.triggered.connect(self._on_load_preset)
        file_menu.addAction(act_load_preset)

        file_menu.addSeparator()
        act_lb_path = QAction("Указать путь к LightBurn.exe...", self)
        act_lb_path.triggered.connect(self._on_choose_lightburn_exe)
        file_menu.addAction(act_lb_path)

        file_menu.addSeparator()
        act_export = QAction("Экспортировать SVG...", self)
        act_export.setShortcut("Ctrl+S")
        act_export.triggered.connect(self._on_export_svg)
        file_menu.addAction(act_export)

        # 2. ИНСТРУМЕНТЫ
        tools_menu = menubar.addMenu("Инструменты")
        self.act_measure = QAction("Измерить точка-точка", self)
        self.act_measure.setCheckable(True)
        self.act_measure.toggled.connect(self._on_toggle_measure_tool)
        tools_menu.addAction(self.act_measure)

        # 3. НАСТРОЙКИ
        settings_menu = menubar.addMenu("Настройки")

        lang_menu = settings_menu.addMenu("Язык")
        lang_group = QActionGroup(self)
        self.act_lang_ru = QAction("Русский", self)
        self.act_lang_ru.setCheckable(True)
        self.act_lang_ru.setChecked(True)

        self.act_lang_en = QAction("Английский", self)
        self.act_lang_en.setCheckable(True)
        self.act_lang_en.triggered.connect(self._on_select_english_placeholder)

        lang_group.addAction(self.act_lang_ru)
        lang_group.addAction(self.act_lang_en)
        lang_menu.addAction(self.act_lang_ru)
        lang_menu.addAction(self.act_lang_en)

        theme_menu = settings_menu.addMenu("Тема")
        theme_group = QActionGroup(self)
        self.act_theme_dark = QAction("Тёмная", self)
        self.act_theme_dark.setCheckable(True)
        self.act_theme_dark.setChecked(True)
        self.act_theme_dark.triggered.connect(lambda: self._apply_theme(False))

        self.act_theme_light = QAction("Светлая", self)
        self.act_theme_light.setCheckable(True)
        self.act_theme_light.triggered.connect(lambda: self._apply_theme(True))

        theme_group.addAction(self.act_theme_dark)
        theme_group.addAction(self.act_theme_light)
        theme_menu.addAction(self.act_theme_dark)
        theme_menu.addAction(self.act_theme_light)

        settings_menu.addSeparator()
        act_about = QAction("О программе", self)
        act_about.triggered.connect(self._on_show_about)
        settings_menu.addAction(act_about)

        # 4. ПОМОЩЬ
        help_menu = menubar.addMenu("Помощь")
        act_hotkeys = QAction("Горячие клавиши", self)
        act_hotkeys.setShortcut("F1")
        act_hotkeys.triggered.connect(self._on_show_hotkeys)
        help_menu.addAction(act_hotkeys)

    def _setup_shortcuts(self) -> None:
        """Настраивает одноклавишные горячие клавиши (срабатывают вне полей числового ввода)."""
        def _bind(key_str: str, fn) -> None:
            sc = QShortcut(QKeySequence(key_str), self)
            sc.activated.connect(lambda: self._run_if_not_editing(fn))

        _bind("M", lambda: self.act_measure.toggle())
        _bind("F", lambda: self.canvas.fit_board())
        _bind("Home", lambda: self.canvas.fit_board())
        _bind("G", lambda: self.chk_grid.toggle())
        _bind("1", lambda: self.btn_view_raw.click())
        _bind("2", lambda: self.btn_view_lb.click())
        _bind("3", lambda: self.btn_view_spot.click())

        sc_esc = QShortcut(QKeySequence("Esc"), self)
        sc_esc.activated.connect(self._on_escape_pressed)

    def _run_if_not_editing(self, fn) -> None:
        fw = QApplication.focusWidget()
        if isinstance(fw, QAbstractSpinBox):
            return
        fn()

    def _on_escape_pressed(self) -> None:
        if self.act_measure.isChecked():
            self.act_measure.setChecked(False)

    # ---------------- ОКНА МЕНЮ НАСТРОЕК И ПОМОЩИ ----------------
    def _on_select_english_placeholder(self) -> None:
        self.act_lang_ru.setChecked(True)
        QMessageBox.information(
            self,
            "Язык интерфейса",
            "Английский перевод зарезервирован и будет подключён в следующих обновлениях.\n"
            "Текущий язык: Русский.",
        )

    def _on_show_about(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("О программе")
        dlg.setMinimumWidth(520)
        layout = QVBoxLayout(dlg)
        layout.setSpacing(10)

        lbl = QLabel(
            f"<h3 style='margin-bottom:2px;'>G2GRBL</h3>"
            f"<b>Версия:</b> {APP_VERSION}<br>"
            f"<b>Автор:</b> {APP_AUTHOR}<br><br>"
            "Формирователь векторных файлов SVG из технологических файлов производства печатных плат.<br><br>"
            "Программа предназначена для автоматизированной подготовки векторной графики "
            "в точном физическом масштабе 1:1 (в миллиметрах) на основе исходных файлов топологии "
            "проводящих слоёв, контура печатной платы и координат сверловки.<br><br>"
            "<b>Основные возможности:</b>"
            "<ul>"
            "<li>совмещение слоёв меди, контура платы и файлов сверловки с выбором координатного формата (4:2, 4:3, 4:4);</li>"
            "<li>геометрическая компенсация круглого или прямоугольного пятна рабочего инструмента для сохранения проектных размеров дорожек и контактных площадок;</li>"
            "<li>формирование полного негатива для удаления защитного покрытия, многопроходных контуров изоляции проводников и комбинированной обработки с точным переносом всех отверстий и пазов;</li>"
            "<li>горизонтальное зеркалирование слоёв и интерактивный векторный предпросмотр с измерением расстояний.</li>"
            "</ul>"
        )
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(dlg.accept)
        layout.addWidget(buttons)
        dlg.exec()

    def _on_show_hotkeys(self) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle("Горячие клавиши")
        dlg.setMinimumWidth(480)
        layout = QVBoxLayout(dlg)

        rows = [
            ("Ctrl + O", "Открыть папку с файлами платы"),
            ("Ctrl + Shift + O", "Добавить отдельные файлы"),
            ("Ctrl + S", "Сохранить итоговый SVG"),
            ("M", "Включить / выключить инструмент «Измерить точка-точка»"),
            ("Esc", "Завершить режим измерения"),
            ("F  или  Home", "Вписать плату в окно предпросмотра"),
            ("G", "Показать / скрыть миллиметровую сетку"),
            ("1 / 2 / 3", "Вид предпросмотра: Оригинал / Результат / До/После"),
            ("F1", "Открыть справку по горячим клавишам"),
            ("Колёсико мыши", "Масштабирование предпросмотра к курсору"),
            ("ЛКМ / СКМ / ПКМ", "Перетаскивание (панорамирование) платы на холсте"),
        ]

        tbl_html = "<table cellspacing='0' cellpadding='5' width='100%'>"
        for key_name, desc in rows:
            tbl_html += (
                f"<tr>"
                f"<td style='padding-right:16px; white-space:nowrap;'><b>{key_name}</b></td>"
                f"<td>{desc}</td>"
                f"</tr>"
            )
        tbl_html += "</table>"

        lbl = QLabel(tbl_html)
        lbl.setWordWrap(True)
        layout.addWidget(lbl)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok)
        buttons.accepted.connect(dlg.accept)
        layout.addWidget(buttons)
        dlg.exec()

    # ---------------- ИНСТРУМЕНТ «ИЗМЕРИТЬ ТОЧКА-ТОЧКА» ----------------
    def _on_toggle_measure_tool(self, active: bool) -> None:
        self.canvas.set_measure_mode(active)
        self.measure_bar.setVisible(active)
        if active:
            self.lbl_measure_info.setText(
                "<b>Измерение точка-точка:</b> выберите первую точку левой кнопкой мыши на плате (Esc — выход)."
            )

    def _on_measurement_updated(
        self,
        p1: Optional[Tuple[float, float]],
        p2: Optional[Tuple[float, float]],
        finalized: bool,
    ) -> None:
        if not self.act_measure.isChecked():
            return
        if p1 is None or p2 is None:
            self.lbl_measure_info.setText(
                "<b>Измерение точка-точка:</b> выберите первую точку левой кнопкой мыши на плате (Esc — выход)."
            )
            return

        x1, y1 = p1
        x2, y2 = p2
        dx = abs(x2 - x1)
        dy = abs(y2 - y1)
        dist = math.hypot(dx, dy)
        state_hint = "" if finalized else " <i>(выберите 2-ю точку...)</i>"

        self.lbl_measure_info.setText(
            f"<span style='font-size:12px;'>"
            f"<b>Точка 1:</b> X = {_fmt_mm_mil(x1)}, Y = {_fmt_mm_mil(y1)} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Точка 2:</b> X = {_fmt_mm_mil(x2)}, Y = {_fmt_mm_mil(y2)}{state_hint}<br>"
            f"<b>ΔX:</b> {_fmt_mm_mil(dx)} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>ΔY:</b> {_fmt_mm_mil(dy)} &nbsp;&nbsp;|&nbsp;&nbsp; "
            f"<b>Расстояние:</b> {_fmt_mm_mil(dist)}"
            f"</span>"
        )

    # ---------------- ПОСТРОЕНИЕ ИНТЕРФЕЙСА ----------------
    def _build_ui(self) -> None:
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.setCentralWidget(splitter)

        # ---------------- ЛЕВАЯ ПАНЕЛЬ НАСТРОЕК ----------------
        left_scroll = QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setMinimumWidth(520)
        left_scroll.setMaximumWidth(590)
        left_scroll.setFrameShape(QFrame.Shape.NoFrame)

        left_container = QWidget()
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(10, 8, 18, 10)
        left_layout.setSpacing(6)

        # 1. Файлы проекта
        grp_files = QGroupBox("1. Файлы Gerber и сверловки (можно перетащить сюда)")
        v_files = QVBoxLayout(grp_files)

        btn_row = QHBoxLayout()
        btn_open_dir = QPushButton("📂 Папка...")
        btn_open_dir.clicked.connect(self._on_open_folder)
        btn_add_files = QPushButton("➕ Файлы...")
        btn_add_files.clicked.connect(self._on_add_files)
        btn_clear = QPushButton("Очистить")
        btn_clear.clicked.connect(self._on_clear_files)
        btn_row.addWidget(btn_open_dir)
        btn_row.addWidget(btn_add_files)
        btn_row.addWidget(btn_clear)
        v_files.addLayout(btn_row)

        self.tbl_files = QTableWidget(0, 4)
        self.tbl_files.setHorizontalHeaderLabels(["Вкл", "Файл", "Роль", "Статус / Инфо"])
        self.tbl_files.verticalHeader().setVisible(False)
        self.tbl_files.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_files.setMinimumHeight(140)
        hdr = self.tbl_files.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tbl_files.setColumnWidth(1, 95)
        self.tbl_files.itemChanged.connect(self._on_table_item_changed)
        v_files.addWidget(self.tbl_files)
        left_layout.addWidget(grp_files)

        # 2. Сверловка (4:2, 4:3, 4:4) и ориентация
        grp_drill = QGroupBox("2. Формат сверловки и ориентация платы")
        f_drill = QFormLayout(grp_drill)
        f_drill.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)

        fmt_widget = QWidget()
        fmt_layout = QHBoxLayout(fmt_widget)
        fmt_layout.setContentsMargins(0, 0, 0, 0)
        fmt_layout.setSpacing(6)

        self._fmt_group = QButtonGroup(self)
        self._fmt_buttons = {}
        for fmt in (DrillFormat.FMT_4_2, DrillFormat.FMT_4_3, DrillFormat.FMT_4_4):
            btn = QPushButton(fmt.value)
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFixedWidth(52)
            if fmt == DrillFormat.FMT_4_3:
                btn.setChecked(True)
            self._fmt_group.addButton(btn)
            self._fmt_buttons[fmt] = btn
            fmt_layout.addWidget(btn)
        self._fmt_group.buttonClicked.connect(self._on_drill_format_clicked)

        self.lbl_detected_fmt = QLabel("")
        fmt_layout.addWidget(self.lbl_detected_fmt)
        fmt_layout.addStretch()
        f_drill.addRow("Формат сверловки:", fmt_widget)

        self.chk_mirror = QCheckBox("Отзеркалить по горизонтали (для нижнего слоя)")
        self.chk_mirror.toggled.connect(self._schedule_recalc)
        f_drill.addRow(self.chk_mirror)

        self.spn_margin = LockedDoubleSpinBox()
        self.spn_margin.setRange(0.0, 20.0)
        self.spn_margin.setSingleStep(0.10)
        self.spn_margin.setDecimals(2)
        self.spn_margin.setSuffix(" мм")
        self.spn_margin.setToolTip(
            "Добавляет поле вокруг габаритов меди, если не загружен отдельный файл контура платы"
        )
        self.spn_margin.valueChanged.connect(self._schedule_recalc)
        f_drill.addRow("Отступ от меди (без контура):", self.spn_margin)
        left_layout.addWidget(grp_drill)

        # 3. Параметры пятна лазера и отверстий
        grp_laser = QGroupBox("3. Пятно лазера, режим и отверстия")
        f_laser = QFormLayout(grp_laser)

        spot_type_widget = QWidget()
        spot_type_layout = QHBoxLayout(spot_type_widget)
        spot_type_layout.setContentsMargins(0, 0, 0, 0)
        spot_type_layout.setSpacing(6)

        self._spot_shape_group = QButtonGroup(self)
        self.btn_spot_circle = QPushButton("Диаметр")
        self.btn_spot_circle.setCheckable(True)
        self.btn_spot_circle.setChecked(True)
        self.btn_spot_circle.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_spot_circle.setFixedWidth(105)
        self.btn_spot_circle.setToolTip("Круглое пятно лазера (задаётся диаметром)")

        self.btn_spot_square = QPushButton("Квадрат")
        self.btn_spot_square.setCheckable(True)
        self.btn_spot_square.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_spot_square.setFixedWidth(105)
        self.btn_spot_square.setToolTip("Квадратное или прямоугольное пятно лазера (X × Y)")

        self._spot_shape_group.addButton(self.btn_spot_circle)
        self._spot_shape_group.addButton(self.btn_spot_square)
        self._spot_shape_group.buttonClicked.connect(self._on_spot_shape_changed)

        spot_type_layout.addWidget(self.btn_spot_circle)
        spot_type_layout.addWidget(self.btn_spot_square)
        spot_type_layout.addStretch()
        f_laser.addRow("Форма пятна:", spot_type_widget)

        self.spn_spot = LockedDoubleSpinBox()
        self.spn_spot.setRange(0.0, 2.0)
        self.spn_spot.setSingleStep(0.01)
        self.spn_spot.setDecimals(3)
        self.spn_spot.setValue(0.080)
        self.spn_spot.setSuffix(" мм")
        self.spn_spot.valueChanged.connect(self._schedule_recalc)
        self.lbl_spot_circle = QLabel("Диаметр пятна:")
        f_laser.addRow(self.lbl_spot_circle, self.spn_spot)

        self.spot_rect_widget = QWidget()
        rect_layout = QHBoxLayout(self.spot_rect_widget)
        rect_layout.setContentsMargins(0, 0, 0, 0)
        rect_layout.setSpacing(5)

        self.spn_spot_x = LockedDoubleSpinBox()
        self.spn_spot_x.setRange(0.0, 2.0)
        self.spn_spot_x.setSingleStep(0.01)
        self.spn_spot_x.setDecimals(3)
        self.spn_spot_x.setValue(0.080)
        self.spn_spot_x.setPrefix("X: ")
        self.spn_spot_x.setSuffix(" мм")
        self.spn_spot_x.valueChanged.connect(self._on_spot_x_changed)

        self.btn_lock_xy = QPushButton("=")
        self.btn_lock_xy.setCheckable(True)
        self.btn_lock_xy.setChecked(True)
        self.btn_lock_xy.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_lock_xy.setFixedWidth(30)
        self.btn_lock_xy.setToolTip("Равные стороны квадрата (X = Y). Отключите для прямоугольного пятна X × Y.")
        self.btn_lock_xy.toggled.connect(self._on_lock_xy_toggled)

        self.spn_spot_y = LockedDoubleSpinBox()
        self.spn_spot_y.setRange(0.0, 2.0)
        self.spn_spot_y.setSingleStep(0.01)
        self.spn_spot_y.setDecimals(3)
        self.spn_spot_y.setValue(0.080)
        self.spn_spot_y.setPrefix("Y: ")
        self.spn_spot_y.setSuffix(" мм")
        self.spn_spot_y.setEnabled(False)
        self.spn_spot_y.valueChanged.connect(self._schedule_recalc)

        rect_layout.addWidget(self.spn_spot_x, stretch=1)
        rect_layout.addWidget(self.btn_lock_xy)
        rect_layout.addWidget(self.spn_spot_y, stretch=1)
        self.lbl_spot_square = QLabel("Размер квадрата:")
        f_laser.addRow(self.lbl_spot_square, self.spot_rect_widget)

        self.cmb_mode = LockedComboBox()
        self.cmb_mode.addItem("Негатив — полное снятие краски (C00 Fill)", ProcessMode.NEGATIVE_FILL)
        self.cmb_mode.addItem("Контурная изоляция дорожек (C01 Line)", ProcessMode.ISOLATION_LINE)
        self.cmb_mode.addItem("Комбинированный (Контур C01 + Негатив C00)", ProcessMode.COMBINED)
        self.cmb_mode.currentIndexChanged.connect(self._on_mode_changed)
        f_laser.addRow("Режим обработки:", self.cmb_mode)

        iso_row = QWidget()
        iso_layout = QHBoxLayout(iso_row)
        iso_layout.setContentsMargins(0, 0, 0, 0)
        self.spn_passes = LockedSpinBox()
        self.spn_passes.setRange(1, 25)
        self.spn_passes.setValue(2)
        self.spn_passes.setSuffix(" прох.")
        self.spn_passes.valueChanged.connect(self._schedule_recalc)

        self.spn_overlap = LockedDoubleSpinBox()
        self.spn_overlap.setRange(0.0, 85.0)
        self.spn_overlap.setSingleStep(5.0)
        self.spn_overlap.setDecimals(0)
        self.spn_overlap.setValue(35.0)
        self.spn_overlap.setSuffix(" % перекрытие")
        self.spn_overlap.valueChanged.connect(self._schedule_recalc)

        iso_layout.addWidget(self.spn_passes)
        iso_layout.addWidget(self.spn_overlap)
        self.lbl_iso_params = QLabel("Изоляция контуров:")
        f_laser.addRow(self.lbl_iso_params, iso_row)
        self._iso_row_widget = iso_row

        self.cmb_hole_mode = LockedComboBox()
        self.cmb_hole_mode.addItem("Реальный диаметр сверла (− пятно)", HoleMode.REAL_SIZE)
        self.cmb_hole_mode.addItem("Кернение центров (фикс. диаметр)", HoleMode.PILOT_CENTER)
        self.cmb_hole_mode.currentIndexChanged.connect(self._on_hole_mode_changed)
        f_laser.addRow("Размер отверстий:", self.cmb_hole_mode)

        self.spn_pilot = LockedDoubleSpinBox()
        self.spn_pilot.setRange(0.05, 3.0)
        self.spn_pilot.setSingleStep(0.05)
        self.spn_pilot.setDecimals(2)
        self.spn_pilot.setValue(0.35)
        self.spn_pilot.setSuffix(" мм")
        self.spn_pilot.valueChanged.connect(self._schedule_recalc)
        self.lbl_pilot = QLabel("Диаметр кернения:")
        f_laser.addRow(self.lbl_pilot, self.spn_pilot)

        self.chk_holes_in_copper = QCheckBox("Выжигать отверстия прямо в основном слое")
        self.chk_holes_in_copper.setChecked(True)
        self.chk_holes_in_copper.toggled.connect(self._schedule_recalc)
        f_laser.addRow(self.chk_holes_in_copper)

        self.chk_sep_holes = QCheckBox("Вынести отверстия на отдельный слой C03")
        self.chk_sep_holes.setChecked(False)
        self.chk_sep_holes.toggled.connect(self._schedule_recalc)
        f_laser.addRow(self.chk_sep_holes)

        self.chk_outline_c02 = QCheckBox("Добавить контур платы на слой C02")
        self.chk_outline_c02.setChecked(True)
        self.chk_outline_c02.toggled.connect(self._schedule_recalc)
        f_laser.addRow(self.chk_outline_c02)

        self.chk_align_t1 = QCheckBox("Добавить рамку прицеливания на слой T1")
        self.chk_align_t1.setChecked(False)
        self.chk_align_t1.setToolTip(
            "Экспортирует контур цветом T1 (#F36926). Чтобы LightBurn при импорте SVG назначал слой T1 (а не 05),\n"
            "включите в LightBurn: Правка → Настройки → Параметры файлов → Разрешить импорт на слои инструментов."
        )
        self.chk_align_t1.toggled.connect(self._schedule_recalc)
        f_laser.addRow(self.chk_align_t1)

        left_layout.addWidget(grp_laser)

        # 4. Сводка и экспорт
        grp_export = QGroupBox("4. Итог и экспорт в LightBurn")
        v_exp = QVBoxLayout(grp_export)

        self.lbl_summary = QLabel("Загрузите файлы Gerber и сверловки для расчёта.")
        self.lbl_summary.setWordWrap(True)
        v_exp.addWidget(self.lbl_summary)

        btn_export = QPushButton("💾 Сохранить SVG для LightBurn...")
        btn_export.setObjectName("primaryExportBtn")
        btn_export.clicked.connect(self._on_export_svg)
        v_exp.addWidget(btn_export)

        btn_export_open = QPushButton("🚀 Сохранить SVG и открыть в LightBurn")
        btn_export_open.setObjectName("lightburnOpenBtn")
        btn_export_open.clicked.connect(self._on_export_and_open_lightburn)
        v_exp.addWidget(btn_export_open)

        left_layout.addWidget(grp_export)
        left_layout.addStretch()

        left_scroll.setWidget(left_container)
        splitter.addWidget(left_scroll)

        # ---------------- ПРАВАЯ ПАНЕЛЬ ПРЕДПРОСМОТРА ----------------
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(6, 8, 10, 8)
        right_layout.setSpacing(5)

        toolbar_row = QHBoxLayout()
        self.lbl_view_caption = QLabel("Вид предпросмотра:")
        toolbar_row.addWidget(self.lbl_view_caption)

        self._view_btn_group = QButtonGroup(self)

        self.btn_view_raw = QPushButton("Оригинал")
        self.btn_view_raw.setCheckable(True)
        self.btn_view_raw.setToolTip("Исходная медь + Сверловка")

        self.btn_view_lb = QPushButton("Результат")
        self.btn_view_lb.setCheckable(True)
        self.btn_view_lb.setChecked(True)
        self.btn_view_lb.setToolTip("Результат LightBurn (Выжигание)")

        self.btn_view_spot = QPushButton("До/После")
        self.btn_view_spot.setCheckable(True)
        self.btn_view_spot.setToolTip("Компенсация пятна (До / После)")

        for b in (self.btn_view_raw, self.btn_view_lb, self.btn_view_spot):
            b.setFixedSize(102, 30)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            self._view_btn_group.addButton(b)
            toolbar_row.addWidget(b)
        self._view_btn_group.buttonClicked.connect(self._on_preview_mode_clicked)

        toolbar_row.addStretch()

        # Сначала квадрат «Вписать плату», затем галочка «Сетка (мм)»
        self.fit_square = FitSquareIcon(self)
        toolbar_row.addWidget(self.fit_square)
        toolbar_row.addSpacing(8)

        self.chk_grid = QCheckBox("Сетка (мм)")
        self.chk_grid.setChecked(True)
        toolbar_row.addWidget(self.chk_grid)

        right_layout.addLayout(toolbar_row)

        # Легенда с плоскими кружками чистых цветов предпросмотра
        self.legend_bar = LegendBar(self)
        right_layout.addWidget(self.legend_bar)

        # Панель измерения «точка-точка» (появляется при включении инструмента)
        self.measure_bar = QFrame(self)
        self.measure_bar.setObjectName("measureBar")
        m_layout = QHBoxLayout(self.measure_bar)
        m_layout.setContentsMargins(10, 5, 8, 5)
        m_layout.setSpacing(8)

        self.lbl_measure_info = QLabel("", self.measure_bar)
        self.lbl_measure_info.setWordWrap(False)
        m_layout.addWidget(self.lbl_measure_info, stretch=1)

        btn_reset_m = QPushButton("Сброс")
        btn_reset_m.setFixedWidth(68)
        btn_reset_m.clicked.connect(lambda: self.canvas.clear_measurement())
        m_layout.addWidget(btn_reset_m)

        btn_close_m = QPushButton("Закрыть")
        btn_close_m.setFixedWidth(76)
        btn_close_m.clicked.connect(lambda: self.act_measure.setChecked(False))
        m_layout.addWidget(btn_close_m)

        self.measure_bar.setVisible(False)
        right_layout.addWidget(self.measure_bar)

        self.canvas = PcbPreviewCanvas(self)
        self.chk_grid.toggled.connect(self.canvas.set_show_grid)
        self.fit_square.clicked.connect(self.canvas.fit_board)
        self.canvas.cursorMovedMm.connect(self._on_cursor_moved)
        self.canvas.measurementUpdated.connect(self._on_measurement_updated)
        self.canvas.measureToolExited.connect(lambda: self.act_measure.setChecked(False))
        right_layout.addWidget(self.canvas, stretch=1)

        splitter.addWidget(right_panel)
        splitter.setCollapsible(0, False)
        splitter.setCollapsible(1, False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([530, 910])

        status = QStatusBar(self)
        self.setStatusBar(status)
        self.lbl_cursor = QLabel("Курсор: X = 0.00 мм, Y = 0.00 мм")
        self.lbl_cursor.setMinimumWidth(330)
        self.lbl_cursor.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        status.addPermanentWidget(self.lbl_cursor)

        self._update_visibility_states()
        self._update_legend_items()

    # ---------------- DRAG & DROP ----------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        paths = [Path(u.toLocalFile()) for u in event.mimeData().urls() if u.isLocalFile()]
        if paths:
            clear = len(paths) == 1 and paths[0].is_dir()
            self.load_paths(paths, clear_existing=clear)

    # ---------------- ЗАГРУЗКА ФАЙЛОВ ----------------
    def _on_open_folder(self) -> None:
        last_dir = self._qsettings.value("last_open_dir", str(Path.cwd()))
        folder = QFileDialog.getExistingDirectory(self, "Выберите папку с файлами Gerber и сверловки", str(last_dir))
        if folder:
            p = Path(folder)
            self._qsettings.setValue("last_open_dir", str(p))
            self.load_paths([p], clear_existing=True)

    def _on_add_files(self) -> None:
        last_dir = self._qsettings.value("last_open_dir", str(Path.cwd()))
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Выберите файлы Gerber и сверловки",
            str(last_dir),
            "Файлы плат (*.gbl *.gtl *.gbr *.gko *.gm1 *.txt *.drl *.xnc *.exl *.*)",
        )
        if files:
            p_list = [Path(f) for f in files]
            self._qsettings.setValue("last_open_dir", str(p_list[0].parent))
            self.load_paths(p_list, clear_existing=False)

    def _on_clear_files(self) -> None:
        self._files.clear()
        self._refresh_file_table()
        self._recalculate_now(auto_fit=True)

    def load_paths(self, paths: List[Path], clear_existing: bool = False) -> None:
        if clear_existing:
            self._files.clear()

        collected: List[Path] = []
        for p in paths:
            if p.is_dir():
                for child in sorted(p.iterdir()):
                    if child.is_file():
                        collected.append(child)
            elif p.is_file():
                collected.append(p)

        existing_resolved = {lf.path.resolve() for lf in self._files}
        newly_added: List[LoadedFile] = []

        for fpath in collected:
            if fpath.resolve() in existing_resolved:
                continue
            lf = load_single_file(fpath, drill_format=self._settings.drill_format)
            if clear_existing and lf.role == LayerRole.IGNORE and fpath.suffix.lower() in {
                ".py", ".bat", ".svg", ".json", ".md", ".lbrn", ".lbrn2"
            }:
                continue
            self._files.append(lf)
            newly_added.append(lf)
            existing_resolved.add(fpath.resolve())

        for lf in newly_added:
            if lf.role == LayerRole.DRILL and lf.detected_drill_format is not None:
                if lf.detected_drill_format != self._settings.drill_format:
                    self._set_drill_format_ui(lf.detected_drill_format)
                    for item in self._files:
                        if item.role == LayerRole.DRILL:
                            parse_loaded_file(item, self._settings.drill_format)
                break

        enabled_coppers = [lf for lf in self._files if lf.enabled and lf.role == LayerRole.COPPER]
        if len(enabled_coppers) > 1:
            for extra in enabled_coppers[1:]:
                extra.enabled = False

        self._update_detected_format_hint()
        self._refresh_file_table()
        self._recalculate_now(auto_fit=True)

    def _refresh_file_table(self) -> None:
        self._updating_ui = True
        self.tbl_files.setRowCount(len(self._files))

        for row, lf in enumerate(self._files):
            chk_item = QTableWidgetItem()
            chk_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            chk_item.setCheckState(Qt.CheckState.Checked if lf.enabled else Qt.CheckState.Unchecked)
            self.tbl_files.setItem(row, 0, chk_item)

            name_item = QTableWidgetItem(lf.path.name)
            name_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            name_item.setToolTip(str(lf.path))
            self.tbl_files.setItem(row, 1, name_item)

            cmb = LockedComboBox()
            for role_val, label in ROLE_LABELS:
                cmb.addItem(label, role_val)
            idx = next((i for i, (r, _) in enumerate(ROLE_LABELS) if r == lf.role), 0)
            cmb.setCurrentIndex(idx)
            cmb.currentIndexChanged.connect(lambda _idx, r=row: self._on_file_role_changed(r))
            self.tbl_files.setCellWidget(row, 2, cmb)

            info_item = QTableWidgetItem(lf.summary)
            info_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            if lf.error:
                info_item.setForeground(QColor("#dc2626" if self._light_theme else "#f87171"))
            self.tbl_files.setItem(row, 3, info_item)

        self._updating_ui = False

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._updating_ui or item.column() != 0:
            return
        row = item.row()
        if 0 <= row < len(self._files):
            self._files[row].enabled = item.checkState() == Qt.CheckState.Checked
            self._schedule_recalc()

    def _on_file_role_changed(self, row: int) -> None:
        if self._updating_ui or not (0 <= row < len(self._files)):
            return
        cmb = self.tbl_files.cellWidget(row, 2)
        if isinstance(cmb, QComboBox):
            new_role = LayerRole(cmb.currentData())
            lf = self._files[row]
            lf.role = new_role
            lf.enabled = new_role != LayerRole.IGNORE
            parse_loaded_file(lf, self._settings.drill_format)
            self._update_detected_format_hint()
            self._refresh_file_table()
            self._recalculate_now(auto_fit=False)

    # ---------------- ПАРАМЕТРЫ И ПЕРЕСЧЁТ ----------------
    def _set_drill_format_ui(self, fmt: DrillFormat) -> None:
        self._settings.drill_format = fmt
        btn = self._fmt_buttons.get(fmt)
        if btn is not None:
            btn.setChecked(True)

    def _update_detected_format_hint(self) -> None:
        hints = [
            lf.detected_drill_format.value
            for lf in self._files
            if lf.role == LayerRole.DRILL and lf.detected_drill_format is not None
        ]
        if hints:
            self.lbl_detected_fmt.setText(f"(в заголовке: {hints[0]})")
        else:
            self.lbl_detected_fmt.setText("")

    def _on_drill_format_clicked(self) -> None:
        for fmt, btn in self._fmt_buttons.items():
            if btn.isChecked():
                self._settings.drill_format = fmt
                break
        for lf in self._files:
            if lf.role == LayerRole.DRILL:
                parse_loaded_file(lf, self._settings.drill_format)
        self._refresh_file_table()
        self._recalculate_now(auto_fit=False)

    def _on_spot_shape_changed(self) -> None:
        self._update_visibility_states()
        self._schedule_recalc()

    def _on_spot_x_changed(self, val: float) -> None:
        if self.btn_lock_xy.isChecked():
            self.spn_spot_y.blockSignals(True)
            self.spn_spot_y.setValue(val)
            self.spn_spot_y.blockSignals(False)
        self._schedule_recalc()

    def _on_lock_xy_toggled(self, locked: bool) -> None:
        self.spn_spot_y.setEnabled(not locked)
        if locked:
            self.spn_spot_y.blockSignals(True)
            self.spn_spot_y.setValue(self.spn_spot_x.value())
            self.spn_spot_y.blockSignals(False)
        self._schedule_recalc()

    def _on_mode_changed(self) -> None:
        self._update_visibility_states()
        self._update_legend_items()
        self._schedule_recalc()

    def _on_hole_mode_changed(self) -> None:
        self._update_visibility_states()
        self._schedule_recalc()

    def _update_visibility_states(self) -> None:
        is_circle = self.btn_spot_circle.isChecked()
        self.lbl_spot_circle.setVisible(is_circle)
        self.spn_spot.setVisible(is_circle)
        self.lbl_spot_square.setVisible(not is_circle)
        self.spot_rect_widget.setVisible(not is_circle)

        mode = ProcessMode(self.cmb_mode.currentData())
        show_iso = mode in (ProcessMode.ISOLATION_LINE, ProcessMode.COMBINED)
        self.lbl_iso_params.setVisible(show_iso)
        self._iso_row_widget.setVisible(show_iso)

        hole_mode = HoleMode(self.cmb_hole_mode.currentData())
        is_pilot = hole_mode == HoleMode.PILOT_CENTER
        self.lbl_pilot.setVisible(is_pilot)
        self.spn_pilot.setVisible(is_pilot)

    def _on_preview_mode_clicked(self) -> None:
        if self.btn_view_lb.isChecked():
            self.canvas.set_preview_mode(PreviewMode.LIGHTBURN_RESULT)
        elif self.btn_view_raw.isChecked():
            self.canvas.set_preview_mode(PreviewMode.RAW_COPPER_DRILL)
        elif self.btn_view_spot.isChecked():
            self.canvas.set_preview_mode(PreviewMode.SPOT_COMPARISON)
        self._update_legend_items()

    def _update_legend_items(self) -> None:
        tc = self.canvas.get_theme_colors()
        if self.btn_view_lb.isChecked():
            mode = ProcessMode(self.cmb_mode.currentData())
            items: List[Tuple[str, str]] = [
                (tc["lb_copper"], "<b>Остаётся</b> (дорожки)"),
            ]
            if mode in (ProcessMode.NEGATIVE_FILL, ProcessMode.COMBINED):
                items.append((tc["lb_burn"], "<b>Выжигается</b>"))
            if mode in (ProcessMode.ISOLATION_LINE, ProcessMode.COMBINED):
                items.append((tc["lb_iso"], "<b>Изоляция</b>"))
            if self.chk_sep_holes.isChecked():
                items.append((tc["lb_holes"], "<b>Отверстия C03</b>"))
            if self.chk_outline_c02.isChecked():
                items.append((tc["lb_cut"], "<b>Контур</b>"))
            if self.chk_align_t1.isChecked():
                items.append((tc["lb_t1"], "<b>Рамка T1</b>"))
            self.legend_bar.set_items(items)
        elif self.btn_view_raw.isChecked():
            self.legend_bar.set_items([
                (tc["raw_copper"], "<b>Медь</b>"),
                (tc["raw_drill"], "<b>Отверстия</b>"),
            ])
        else:
            self.legend_bar.set_items([
                (tc["raw_copper"], "<b>Медь</b>"),
                (tc["spot_comp"], "<b>Расширение меди</b>"),
                (tc["spot_drill"], "<b>Сверло</b>"),
                (tc["spot_hole"], "<b>Отверстие</b>"),
            ])

    def _collect_ui_settings(self) -> JobSettings:
        for fmt, btn in self._fmt_buttons.items():
            if btn.isChecked():
                self._settings.drill_format = fmt
                break
        self._settings.spot_shape = (
            SpotShape.CIRCLE if self.btn_spot_circle.isChecked() else SpotShape.SQUARE
        )
        self._settings.spot_diameter_mm = self.spn_spot.value()
        self._settings.spot_width_mm = self.spn_spot_x.value()
        self._settings.spot_square_lock = self.btn_lock_xy.isChecked()
        self._settings.spot_height_mm = (
            self.spn_spot_x.value() if self.btn_lock_xy.isChecked() else self.spn_spot_y.value()
        )
        self._settings.mirror_horizontal = self.chk_mirror.isChecked()
        self._settings.board_margin_mm = self.spn_margin.value()
        self._settings.process_mode = ProcessMode(self.cmb_mode.currentData())
        self._settings.isolation_passes = self.spn_passes.value()
        self._settings.isolation_overlap_pct = self.spn_overlap.value()
        self._settings.hole_mode = HoleMode(self.cmb_hole_mode.currentData())
        self._settings.pilot_diameter_mm = self.spn_pilot.value()
        self._settings.burn_holes_in_copper = self.chk_holes_in_copper.isChecked()
        self._settings.separate_holes_layer = self.chk_sep_holes.isChecked()
        self._settings.export_board_outline = self.chk_outline_c02.isChecked()
        self._settings.export_alignment_frame = self.chk_align_t1.isChecked()
        return self._settings

    def _schedule_recalc(self) -> None:
        if not self._updating_ui:
            self._update_legend_items()
            self._recalc_timer.start()

    def _recalculate_now(self, auto_fit: bool = False) -> None:
        self._recalc_timer.stop()
        settings = self._collect_ui_settings()
        self._save_current_qsettings()
        self._update_legend_items()

        job = process_job(self._files, settings)
        self._current_job = job
        self.canvas.update_job(job, settings, auto_fit=auto_fit)
        self._update_summary_box(job, settings)

    def _update_summary_box(self, job: ProcessedJob, settings: JobSettings) -> None:
        if job.width_mm <= 0 or job.height_mm <= 0:
            self.lbl_summary.setText("Нет активных слоёв меди или сверловки. Добавьте файлы и отметьте их галочкой.")
            return

        mirror_txt = "Да (отзеркалено)" if settings.mirror_horizontal else "Нет (исходный вид)"
        holes_txt = f"{job.hole_count}" + (f" + пазов: {job.slot_count}" if job.slot_count else "")
        if settings.spot_shape == SpotShape.CIRCLE:
            spot_txt = f"Ø {settings.spot_diameter_mm:.3f} мм"
        else:
            spot_txt = f"□ {settings.spot_width_mm:.3f} × {settings.spot_height_mm:.3f} мм"

        t1_note = ""
        if settings.export_alignment_frame:
            warn_col = "#b45309" if self._light_theme else "#fbbf24"
            t1_note = (
                f"<br><span style='color:{warn_col}; font-size:11px;'>"
                "Для импорта в T1 (а не 05) в LightBurn включите: "
                "Правка → Настройки → Параметры файлов → Разрешить импорт на слои инструментов."
                "</span>"
            )

        self.lbl_summary.setText(
            f"<b>Габариты SVG (1:1):</b> {job.width_mm:.3f} × {job.height_mm:.3f} мм<br>"
            f"<b>Отверстий в расчёте:</b> {holes_txt} шт. (формат <b>{settings.drill_format.value}</b>)<br>"
            f"<b>Пятно лазера:</b> {spot_txt}<br>"
            f"<b>Зеркалирование:</b> {mirror_txt}"
            f"{t1_note}"
        )

    def _on_cursor_moved(self, x_mm: float, y_mm: float) -> None:
        scale_px = self.canvas.transform().m11()
        self.lbl_cursor.setText(f"Курсор: X = {x_mm:6.2f} мм, Y = {y_mm:6.2f} мм   |   Масштаб: {scale_px:.1f} px/мм")

    # ---------------- ЭКСПОРТ SVG И LIGHTBURN ----------------
    def _default_svg_filename(self) -> str:
        copper_files = [lf for lf in self._files if lf.enabled and lf.role == LayerRole.COPPER]
        base = copper_files[0].path.stem if copper_files else (self._files[0].path.stem if self._files else "pcb_laser")
        suffix = "_mirrored" if self._settings.mirror_horizontal else ""
        return f"{base}_lightburn{suffix}.svg"

    def _export_to_dialog_path(self) -> Optional[Path]:
        if self._current_job is None or self._current_job.width_mm <= 0:
            QMessageBox.warning(self, "Нет данных", "Сначала загрузите файлы платы для расчёта.")
            return None

        default_dir = (
            str(self._files[0].path.parent)
            if self._files
            else str(self._qsettings.value("last_export_dir", str(Path.cwd())))
        )
        suggested = str(Path(default_dir) / self._default_svg_filename())
        out_str, _ = QFileDialog.getSaveFileName(
            self,
            "Сохранить SVG для LightBurn",
            suggested,
            "SVG (*.svg)",
        )
        if not out_str:
            return None

        out_path = Path(out_str)
        self._qsettings.setValue("last_export_dir", str(out_path.parent))
        try:
            export_lightburn_svg(self._current_job, self._settings, out_path)
            self.statusBar().showMessage(f"SVG сохранён: {out_path}", 7000)
            return out_path
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка экспорта SVG", f"Не удалось сохранить файл:\n{exc}")
            return None

    def _on_export_svg(self) -> None:
        out_path = self._export_to_dialog_path()
        if out_path is not None:
            QMessageBox.information(
                self,
                "SVG готов",
                f"Файл успешно сохранён в масштабе 1:1 (мм):\n{out_path}\n\n"
                f"Размер: {self._current_job.width_mm:.2f} × {self._current_job.height_mm:.2f} мм\n"
                f"Отверстий: {self._current_job.hole_count}",
            )

    def _on_choose_lightburn_exe(self) -> Optional[Path]:
        exe_str, _ = QFileDialog.getOpenFileName(
            self,
            "Укажите исполняемый файл LightBurn.exe",
            r"C:\Program Files",
            "LightBurn (LightBurn.exe);;Все исполняемые файлы (*.exe)",
        )
        if exe_str:
            p = Path(exe_str)
            self._qsettings.setValue("lightburn_exe", str(p))
            return p
        return None

    def _on_export_and_open_lightburn(self) -> None:
        out_path = self._export_to_dialog_path()
        if out_path is None:
            return

        saved_exe = self._qsettings.value("lightburn_exe", "")
        lb_exe: Optional[Path] = (
            Path(saved_exe) if saved_exe and Path(saved_exe).is_file() else _find_default_lightburn_exe()
        )

        if lb_exe is None:
            ans = QMessageBox.question(
                self,
                "Путь к LightBurn",
                "LightBurn.exe не найден в стандартной папке Program Files.\n"
                "Хотите указать путь к LightBurn.exe сейчас?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ans == QMessageBox.StandardButton.Yes:
                lb_exe = self._on_choose_lightburn_exe()

        if lb_exe is not None and lb_exe.is_file():
            subprocess.Popen([str(lb_exe), str(out_path)])
        else:
            os.startfile(str(out_path))

    # ---------------- ПРЕСЕТЫ И СОХРАНЕНИЕ НАСТРОЕК ----------------
    def _save_current_qsettings(self) -> None:
        self._qsettings.setValue("spot_shape", self._settings.spot_shape.value)
        self._qsettings.setValue("spot_diameter_mm", self._settings.spot_diameter_mm)
        self._qsettings.setValue("spot_width_mm", self._settings.spot_width_mm)
        self._qsettings.setValue("spot_height_mm", self._settings.spot_height_mm)
        self._qsettings.setValue("spot_square_lock", self._settings.spot_square_lock)
        self._qsettings.setValue("drill_format", self._settings.drill_format.value)
        self._qsettings.setValue("process_mode", self._settings.process_mode.value)
        self._qsettings.setValue("isolation_passes", self._settings.isolation_passes)
        self._qsettings.setValue("isolation_overlap_pct", self._settings.isolation_overlap_pct)
        self._qsettings.setValue("hole_mode", self._settings.hole_mode.value)
        self._qsettings.setValue("pilot_diameter_mm", self._settings.pilot_diameter_mm)
        self._qsettings.setValue("burn_holes_in_copper", self._settings.burn_holes_in_copper)
        self._qsettings.setValue("separate_holes_layer", self._settings.separate_holes_layer)
        self._qsettings.setValue("export_board_outline", self._settings.export_board_outline)
        self._qsettings.setValue("export_alignment_frame", self._settings.export_alignment_frame)
        self._qsettings.setValue("mirror_horizontal", self._settings.mirror_horizontal)
        self._qsettings.setValue("board_margin_mm", self._settings.board_margin_mm)

    def _restore_saved_settings(self) -> None:
        self._updating_ui = True
        try:
            self._light_theme = str(self._qsettings.value("light_theme", "false")).lower() == "true"

            shape_str = str(self._qsettings.value("spot_shape", SpotShape.CIRCLE.value))
            if shape_str == SpotShape.SQUARE.value:
                self.btn_spot_square.setChecked(True)
            else:
                self.btn_spot_circle.setChecked(True)

            if self._qsettings.contains("spot_diameter_mm"):
                self.spn_spot.setValue(float(self._qsettings.value("spot_diameter_mm", 0.08)))
            self.spn_spot_x.setValue(float(self._qsettings.value("spot_width_mm", 0.08)))
            locked = str(self._qsettings.value("spot_square_lock", "true")).lower() == "true"
            self.btn_lock_xy.setChecked(locked)
            self.spn_spot_y.setEnabled(not locked)
            self.spn_spot_y.setValue(
                self.spn_spot_x.value() if locked else float(self._qsettings.value("spot_height_mm", 0.08))
            )

            fmt_str = str(self._qsettings.value("drill_format", "4:3"))
            for df in DrillFormat:
                if df.value == fmt_str:
                    self._set_drill_format_ui(df)
                    break
            mode_str = str(self._qsettings.value("process_mode", ProcessMode.NEGATIVE_FILL.value))
            for i in range(self.cmb_mode.count()):
                val = self.cmb_mode.itemData(i)
                if (val.value if hasattr(val, "value") else str(val)) == mode_str:
                    self.cmb_mode.setCurrentIndex(i)
                    break
            self.spn_passes.setValue(int(self._qsettings.value("isolation_passes", 2)))
            self.spn_overlap.setValue(float(self._qsettings.value("isolation_overlap_pct", 35.0)))

            hm_str = str(self._qsettings.value("hole_mode", HoleMode.REAL_SIZE.value))
            for i in range(self.cmb_hole_mode.count()):
                val = self.cmb_hole_mode.itemData(i)
                if (val.value if hasattr(val, "value") else str(val)) == hm_str:
                    self.cmb_hole_mode.setCurrentIndex(i)
                    break
            self.spn_pilot.setValue(float(self._qsettings.value("pilot_diameter_mm", 0.35)))
            self.chk_holes_in_copper.setChecked(str(self._qsettings.value("burn_holes_in_copper", "true")).lower() == "true")
            self.chk_sep_holes.setChecked(str(self._qsettings.value("separate_holes_layer", "false")).lower() == "true")
            self.chk_outline_c02.setChecked(str(self._qsettings.value("export_board_outline", "true")).lower() == "true")
            self.chk_align_t1.setChecked(str(self._qsettings.value("export_alignment_frame", "false")).lower() == "true")
            self.chk_mirror.setChecked(str(self._qsettings.value("mirror_horizontal", "false")).lower() == "true")
            self.spn_margin.setValue(float(self._qsettings.value("board_margin_mm", 0.0)))
        finally:
            self._updating_ui = False
            self._update_visibility_states()
            self._update_legend_items()

    def _on_save_preset(self) -> None:
        self._collect_ui_settings()
        path_str, _ = QFileDialog.getSaveFileName(
            self, "Сохранить пресет G2GRBL", "laser_preset.json", "JSON пресет (*.json)"
        )
        if not path_str:
            return
        data = asdict(self._settings)
        for k, v in list(data.items()):
            if hasattr(v, "value"):
                data[k] = v.value
        Path(path_str).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.statusBar().showMessage(f"Пресет сохранён: {path_str}", 5000)

    def _on_load_preset(self) -> None:
        path_str, _ = QFileDialog.getOpenFileName(
            self, "Загрузить пресет G2GRBL", "", "JSON пресет (*.json)"
        )
        if not path_str:
            return
        try:
            data = json.loads(Path(path_str).read_text(encoding="utf-8"))
            for k, v in data.items():
                self._qsettings.setValue(k, v)
            self._restore_saved_settings()
            for lf in self._files:
                if lf.role == LayerRole.DRILL:
                    parse_loaded_file(lf, self._settings.drill_format)
            self._refresh_file_table()
            self._recalculate_now(auto_fit=False)
            self.statusBar().showMessage(f"Пресет загружен: {path_str}", 5000)
        except Exception as exc:
            QMessageBox.critical(self, "Ошибка чтения пресета", str(exc))
