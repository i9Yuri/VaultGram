"""Paleta própria do VaultGram para widgets Qt."""

from pathlib import Path
from string import Template

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

DARK = {
    "canvas": "#14161b",
    "side": "#1b1e24",
    "surface": "#1b1e24",
    "header": "#22252c",
    "line": "#333842",
    "ink": "#f1f4f9",
    "muted": "#b2bccb",
    "disabled": "#82909f",
    "focus": "#9acaff",
    "accent": "#98caff",
    "on_accent": "#102435",
    "hover": "#28313b",
    "selected": "#263b51",
    "danger": "#ffc2bb",
    "ok": "#a6dfc0",
}
LIGHT = {
    "canvas": "#f4f6f8",
    "side": "#e8edf2",
    "surface": "#ffffff",
    "header": "#eef2f6",
    "line": "#c8d0d9",
    "ink": "#14202e",
    "muted": "#435365",
    "disabled": "#596978",
    "focus": "#18497b",
    "accent": "#17497c",
    "on_accent": "#ffffff",
    "hover": "#e1e9f2",
    "selected": "#cfe2f7",
    "danger": "#8b3027",
    "ok": "#175839",
}


def apply_theme(window, preference: str) -> dict[str, str]:
    app = QApplication.instance()
    dark = preference == "dark" or (
        preference == "system" and app.styleHints().colorScheme() != Qt.ColorScheme.Light
    )
    colors = DARK if dark else LIGHT
    palette = QPalette()
    roles = {
        "Window": "canvas",
        "WindowText": "ink",
        "Base": "surface",
        "AlternateBase": "canvas",
        "Text": "ink",
        "Button": "surface",
        "ButtonText": "ink",
        "Highlight": "selected",
        "HighlightedText": "ink",
        "ToolTipBase": "surface",
        "ToolTipText": "ink",
        "PlaceholderText": "muted",
        "Link": "accent",
    }
    for role, token in roles.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(colors[token]))
    for role in ("Text", "WindowText", "ButtonText"):
        palette.setColor(
            QPalette.ColorGroup.Disabled,
            getattr(QPalette.ColorRole, role),
            QColor(colors["disabled"]),
        )
    app.setPalette(palette)
    app.setFont(QFont("Noto Sans", 10))
    window.setStyleSheet(
        Template(
            """
        QMainWindow, QWidget#main, QWidget#content, QStackedWidget { background: $canvas; }
        QWidget#sidebar { background: $side; border-right: 1px solid $line; }
        QWidget#top { background: $canvas; border-bottom: 1px solid $line; }
        QWidget#pane { background: $surface; border-left: 1px solid $line; }
        QWidget#footer { background: $side; border-top: 1px solid $line; }
        QLabel { color: $ink; }
        QLabel#brand { font-size: 20px; font-weight: 700; }
        QLabel#title { font-size: 28px; font-weight: 700; }
        QLabel#subhead { font-size: 16px; font-weight: 650; }
        QLabel#muted, QLabel#hint { color: $muted; }
        QLabel#state { color: $muted; }
        QLabel#state[connection="ready"] { color: $ok; }
        QLabel#state[connection="error"] { color: $danger; }
        QLabel#feedback { color: $muted; }
        QLabel#feedback[problem="true"] { color: $danger; }
        QPlainTextEdit#checksum {
            font-family: "Noto Sans Mono", monospace; color: $muted; background: $surface;
            border: 1px solid $line; border-radius: 5px; padding: 3px;
        }
        QLabel#environment {
            border: 1px solid $line; color: $muted; padding: 4px 8px; border-radius: 5px;
        }
        QPushButton, QToolButton, QComboBox, QSpinBox {
            background: $surface; color: $ink; border: 1px solid $line;
            border-radius: 7px; min-height: 30px; padding: 2px 10px;
        }
        QComboBox { padding-right: 32px; }
        QComboBox::drop-down {
            subcontrol-origin: padding; subcontrol-position: top right;
            width: 28px; border: 0; background: transparent;
        }
        QComboBox::down-arrow { image: url("$combo_arrow"); width: 16px; height: 16px; }
        QPushButton:hover, QToolButton:hover, QComboBox:hover { background: $hover; }
        QPushButton:pressed, QToolButton:pressed, QToolButton:checked, QPushButton:checked {
            background: $selected;
        }
        QPushButton:focus, QToolButton:focus, QComboBox:focus, QSpinBox:focus, QLineEdit:focus {
            border: 1px solid $focus;
        }
        QPushButton:disabled, QToolButton:disabled, QComboBox:disabled, QSpinBox:disabled {
            color: $disabled; background: $canvas; border-color: $line;
        }
        QPushButton#primary {
            background: $accent; color: $on_accent; font-weight: 700;
            text-align: left; padding: 4px 13px; min-height: 35px;
        }
        QPushButton#primary:pressed, QPushButton#primary:hover { border-color: $focus; }
        QPushButton#primary:focus { border: 2px solid $on_accent; padding: 3px 12px; }
        QPushButton#primary:disabled { background: $header; color: $disabled; }
        QPushButton#nav, QPushButton#crumb {
            background: transparent; border-color: transparent; text-align: left; padding-left: 10px;
        }
        QPushButton#crumb { min-height: 26px; padding: 1px 5px; color: $muted; }
        QPushButton#nav:hover, QPushButton#crumb:hover { background: $hover; }
        QPushButton#nav:checked { background: $selected; color: $accent; font-weight: 650; }
        QPushButton#nav:focus, QPushButton#crumb:focus { border-color: $focus; }
        QPushButton[dropTarget="true"] {
            background: $selected; border: 1px solid $accent; color: $ink;
        }
        QLineEdit {
            background: $surface; color: $ink; border: 1px solid $line;
            border-radius: 7px; min-height: 34px; padding: 2px 9px;
            selection-background-color: $selected; selection-color: $ink;
        }
        QTableView, QListView, QTreeWidget {
            background: $surface; color: $ink; border: 1px solid $line;
            border-radius: 9px; selection-background-color: $selected;
            selection-color: $ink; gridline-color: $line;
        }
        QTableView:focus, QListView:focus, QTreeWidget:focus { border-color: $focus; }
        QHeaderView { background: $header; }
        QHeaderView::section {
            background: $header; color: $muted; padding: 8px 9px;
            border: 0; border-bottom: 1px solid $line; font-weight: 650;
        }
        QTableView::item { border-bottom: 1px solid $line; padding: 2px 8px; }
        QTableView::item:hover, QListView::item:hover { background: $hover; }
        QTableView::item:selected, QListView::item:selected { background: $selected; }
        QListView::item { border-radius: 6px; padding: 5px; }
        QMenu { background: $surface; border: 1px solid $line; padding: 4px; }
        QMenu::item { padding: 7px 25px 7px 24px; margin: 1px; border-radius: 5px; }
        QMenu::item:selected { background: $selected; color: $ink; }
        QMenu::item:disabled { color: $disabled; }
        QMenu::separator { height: 1px; background: $line; margin: 4px 8px; }
        QFrame#rule { background: $line; max-height: 1px; min-height: 1px; }
        QProgressBar {
            background: $header; color: $ink; border: 0; border-radius: 4px; text-align: center;
        }
        QProgressBar::chunk { background: $selected; border-radius: 4px; }
        QScrollArea { background: transparent; border: 0; }
        QTabBar { background: transparent; border: 0; }
        QTabBar::tab {
            background: transparent; color: $muted; border: 1px solid transparent;
            border-bottom: 2px solid transparent; border-radius: 6px;
            padding: 6px 14px; margin-right: 4px; font-weight: 500;
        }
        QTabBar::tab:hover { background: $hover; color: $ink; }
        QTabBar::tab:selected {
            background: $selected; color: $accent; border-color: $line;
            border-bottom: 2px solid $accent; font-weight: 650;
        }
        QTabBar::tab:focus { border-color: $focus; }
        QWidget#transferDrawer { background: $side; border-top: 1px solid $line; }
        QWidget#drawerBar { background: $side; }
        QWidget#drawerBar:hover { background: $hover; }
        QWidget#drawerBody { background: $surface; border-bottom: 1px solid $line; }
        QWidget#drawerHeader { background: $header; border-bottom: 1px solid $line; }
        QWidget#drawerRow { border-bottom: 1px solid $line; }
    """
        ).substitute(
            colors, combo_arrow=(Path(__file__).with_name("assets") / "chevron-down.svg").as_posix()
        )
    )
    return colors
