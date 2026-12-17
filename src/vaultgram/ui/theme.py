"""Paleta própria do VaultGram para widgets Qt."""

from pathlib import Path
from string import Template

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication, QToolTip

# VaultGram Navy. Os nomes da identidade servem de referência para outras plataformas.
MIDNIGHT_NAVY = "#080F1C"
DEEP_NAVY = "#0E192B"
OCEAN_NAVY = "#152238"
STEEL_NAVY = "#1D304D"
ROYAL_NAVY = "#27466D"
ATLANTIC_BLUE = "#365D8D"
SOFT_BLUE = "#7199C6"
MIST_BLUE = "#A3B5CC"
ICE_WHITE = "#EDF2F9"

NAVY = {
    "canvas": MIDNIGHT_NAVY,
    "side": DEEP_NAVY,
    "surface": OCEAN_NAVY,
    "header": STEEL_NAVY,
    "line": STEEL_NAVY,
    "hover": STEEL_NAVY,
    "selected": ROYAL_NAVY,
    "primary": ROYAL_NAVY,
    "pressed": ATLANTIC_BLUE,
    "focus": SOFT_BLUE,
    "accent": SOFT_BLUE,
    "progress": SOFT_BLUE,
    "muted": MIST_BLUE,
    "ink": ICE_WHITE,
    "disabled": "#8294AC",
    "danger": "#FFC2BB",
    "destructive": "#542934",
    "warning": "#F3CB86",
    "ok": "#A6DFC0",
}


def apply_theme(window) -> None:
    app = QApplication.instance()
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
        "LinkVisited": "muted",
        "Accent": "accent",
        "Light": "line",
        "Midlight": "line",
        "Mid": "pressed",
        "Dark": "side",
        "Shadow": "canvas",
        "BrightText": "ink",
    }
    for role, token in roles.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(NAVY[token]))
    for role in ("Text", "WindowText", "ButtonText", "PlaceholderText"):
        palette.setColor(
            QPalette.ColorGroup.Disabled,
            getattr(QPalette.ColorRole, role),
            QColor(NAVY["disabled"]),
        )
    app.setPalette(palette)
    QToolTip.setPalette(palette)
    app.setFont(QFont("Noto Sans", 10))
    window.setStyleSheet(
        Template(
            """
        QMainWindow, QWidget#main, QWidget#content, QStackedWidget { background: $canvas; }
        QWidget#sidebar { background: $side; border-right: 1px solid $line; }
        QWidget#top { background: $side; border-bottom: 1px solid $line; }
        QWidget#pane { background: $surface; border-left: 1px solid $line; }
        QWidget#footer { background: $side; border-top: 1px solid $line; }
        QDialog { background: $surface; }
        QLabel { color: $ink; }
        QLabel:disabled { color: $disabled; }
        QLabel#brand { font-size: 20px; font-weight: 700; }
        QLabel#title { font-size: 28px; font-weight: 700; }
        QLabel#subhead { font-size: 16px; font-weight: 650; }
        QLabel#muted, QLabel#hint { color: $muted; }
        QLabel[urgent="true"] { color: $warning; }
        QLabel#state { color: $muted; }
        QLabel#state[connection="ready"] { color: $ok; }
        QLabel#state[connection="warning"] { color: $warning; }
        QLabel#state[connection="error"] { color: $danger; }
        QLabel#feedback { color: $muted; }
        QLabel#feedback[problem="true"], QLabel#muted[problem="true"] { color: $danger; }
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
        QPushButton:hover, QToolButton:hover, QComboBox:hover, QSpinBox:hover {
            background: $hover;
        }
        QPushButton:pressed, QToolButton:pressed, QComboBox:on {
            background: $pressed;
        }
        QToolButton:checked, QPushButton:checked {
            background: $selected;
        }
        QPushButton:focus, QToolButton:focus, QComboBox:focus, QSpinBox:focus, QLineEdit:focus {
            border: 1px solid $focus;
        }
        QPushButton:disabled, QToolButton:disabled, QComboBox:disabled, QSpinBox:disabled {
            color: $disabled; background: $canvas; border-color: $line;
        }
        QPushButton#primary {
            background: $primary; color: $ink; font-weight: 700;
            text-align: left; padding: 4px 13px; min-height: 35px;
        }
        QPushButton#primary:hover { background: $pressed; }
        QPushButton#primary:pressed { background: $pressed; }
        QPushButton#primary:focus { border: 2px solid $focus; padding: 3px 12px; }
        QPushButton#primary:hover:focus, QPushButton#primary:pressed { border-color: $muted; }
        QPushButton#primary:disabled { background: $header; color: $disabled; }
        QPushButton[destructive="true"]:enabled { color: $danger; }
        QPushButton[destructive="true"]:hover:enabled,
        QPushButton[destructive="true"]:pressed:enabled { background: $destructive; }
        QPushButton#nav, QPushButton#crumb {
            background: transparent; border-color: transparent; text-align: left; padding-left: 10px;
        }
        QPushButton#crumb { min-height: 26px; padding: 1px 5px; color: $muted; }
        QPushButton#nav:hover, QPushButton#crumb:hover { background: $hover; }
        QPushButton#nav:checked { background: $selected; color: $ink; font-weight: 650; }
        QPushButton#nav:focus, QPushButton#crumb:focus { border-color: $focus; }
        QPushButton[dropTarget="true"] {
            background: $selected; border: 1px solid $accent; color: $ink;
        }
        QLineEdit {
            background: $surface; color: $ink; border: 1px solid $line;
            border-radius: 7px; min-height: 34px; padding: 2px 9px;
            selection-background-color: $selected; selection-color: $ink;
        }
        QLineEdit:disabled { color: $disabled; background: $canvas; }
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
        QTableView::item:hover, QListView::item:hover, QTreeWidget::item:hover {
            background: $hover;
        }
        QTableView::item:selected, QListView::item:selected, QTreeWidget::item:selected {
            background: $selected;
        }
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
        QProgressBar::chunk { background: $progress; border-radius: 4px; }
        QScrollArea { background: transparent; border: 0; }
        QTabBar { background: transparent; border: 0; }
        QTabBar::tab {
            background: transparent; color: $muted; border: 1px solid transparent;
            border-bottom: 2px solid transparent; border-radius: 6px;
            padding: 6px 14px; margin-right: 4px; font-weight: 500;
        }
        QTabBar::tab:hover { background: $hover; color: $ink; }
        QTabBar::tab:selected {
            background: $selected; color: $ink; border-color: $line;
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
            NAVY, combo_arrow=(Path(__file__).with_name("assets") / "chevron-down.svg").as_posix()
        )
    )
