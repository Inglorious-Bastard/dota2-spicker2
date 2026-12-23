from __future__ import annotations

DARK_STYLESHEET = """
QMainWindow, QDialog {
    background-color: #0F1115;
    color: #E6EDF3;
    font-family: "Segoe UI", "Inter", "DejaVu Sans", sans-serif;
    font-size: 13px;
}

QFrame#ControlPanel, QFrame#ActionBar, QFrame#LogContainer {
    background-color: #171A21;
    border: 1px solid #252A34;
    border-radius: 8px;
}

QLabel {
    color: #E6EDF3;
}

QLabel#MutedLabel {
    color: #8B949E;
    font-size: 12px;
}

QLabel#BadgeLabel {
    background-color: #1F242E;
    border: 1px solid #2D3340;
    border-radius: 6px;
    padding: 4px 10px;
    color: #C9D1D9;
    font-size: 12px;
}

QLineEdit, QDoubleSpinBox, QSpinBox, QComboBox, QPlainTextEdit {
    background-color: #0F1115;
    color: #E6EDF3;
    border: 1px solid #2D3340;
    border-radius: 6px;
    padding: 6px 10px;
    selection-background-color: #3B82F6;
}

QLineEdit:focus, QDoubleSpinBox:focus, QSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {
    border: 1px solid #3B82F6;
}

QComboBox::drop-down {
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 24px;
    border-left: 1px solid #2D3340;
    background-color: #171A21;
    border-top-right-radius: 5px;
    border-bottom-right-radius: 5px;
}

QComboBox::down-arrow {
    width: 0px;
    height: 0px;
    border-left: 5px solid transparent;
    border-right: 5px solid transparent;
    border-top: 6px solid #9CA3AF;
}

QComboBox QAbstractItemView {
    background-color: #171A21;
    color: #E6EDF3;
    border: 1px solid #2D3340;
    selection-background-color: #1E324F;
    selection-color: #FFFFFF;
}

QCheckBox {
    spacing: 8px;
    color: #E6EDF3;
}

QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid #3A4150;
    background-color: #0F1115;
}

QCheckBox::indicator:checked {
    background-color: #3B82F6;
    border: 1px solid #3B82F6;
}

QPushButton {
    background-color: #212631;
    color: #E6EDF3;
    border: 1px solid #303644;
    border-radius: 6px;
    padding: 7px 14px;
    font-weight: 500;
}

QPushButton:hover {
    background-color: #2A303E;
    border-color: #3F4759;
}

QPushButton:pressed {
    background-color: #1A1E27;
}

QPushButton:disabled {
    background-color: #161920;
    color: #5C6573;
    border-color: #222731;
}

QPushButton#PrimaryButton {
    background-color: #3B82F6;
    border: 1px solid #3B82F6;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#PrimaryButton:hover {
    background-color: #2563EB;
}

QPushButton#DangerButton {
    background-color: #DC2626;
    border: 1px solid #DC2626;
    color: #FFFFFF;
    font-weight: 600;
}

QPushButton#DangerButton:hover {
    background-color: #B91C1C;
}

QTableView {
    background-color: #13161C;
    alternate-background-color: #171A21;
    color: #E6EDF3;
    gridline-color: #212631;
    border: 1px solid #252A34;
    border-radius: 8px;
    selection-background-color: #1E324F;
    outline: 0;
}

QTableView::item {
    padding: 4px 8px;
}

QTableView::item:selected {
    background-color: #1E324F;
}

QHeaderView::section {
    background-color: #171A21;
    color: #9CA3AF;
    border: none;
    border-bottom: 1px solid #252A34;
    border-right: 1px solid #212631;
    padding: 8px 10px;
    font-weight: 600;
    font-size: 12px;
}

QStatusBar {
    background-color: #14171D;
    color: #9CA3AF;
    border-top: 1px solid #252A34;
    padding: 2px 8px;
}

QStatusBar::item {
    border: none;
}

QScrollBar:vertical {
    background: #0F1115;
    width: 10px;
    margin: 0;
}

QScrollBar::handle:vertical {
    background: #2D3340;
    min-height: 24px;
    border-radius: 5px;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}

QTabWidget::pane { border: none; background: #0F1115; }
QTabBar::tab {
    background: #171A21; color: #A8B5C9; padding: 12px 26px;
    border-bottom: 3px solid transparent; font-weight: bold;
}
QTabBar::tab:selected { color: white; border-bottom-color: #3B82F6; }
QTabBar::tab:hover { background: #232C3C; }
QListWidget, QTextBrowser {
    background: #151A23; color: #E6EDF3; border: 1px solid #293345;
    border-radius: 8px; padding: 10px; font-size: 14px;
}
QListWidget::item { padding: 14px; border-radius: 6px; }
QListWidget::item:selected { background: #234879; color: white; }
"""
