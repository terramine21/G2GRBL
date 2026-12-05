from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from ui.main_window import MainWindow


def main() -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("G2GRBL")
    app.setOrganizationName("G2GRBL")

    # Если при запуске переданы пути к файлам/папке — открываем их сразу;
    # иначе если рядом есть папка forTest с примером и запуск первый — можно открыть через меню или аргумент.
    cli_paths = [Path(arg) for arg in sys.argv[1:] if not arg.startswith("-")]
    win = MainWindow(initial_paths=cli_paths if cli_paths else None)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
