#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GTA IMG Studio
==============
GTA III / Vice City / San Andreas  .img  archive manager  (modern dark GUI)

Requirements : Python 3.9+   and   pip install PySide6
Optional speedups: pip install numpy numba
Run          : python gta_img_studio.py   [optional: one or more .img files]

Features
--------
* Open / Drag & Drop one or many IMG archives (V1 = .img + .dir  |  V2 = SA "VER2")
* OpenIV-style explorer  (archive tree -> type folders -> file table)
* Details panel  (archive info, file info, TXD textures + live preview,
                  DFF stats / used textures, COL models, hex view)
* Export  : toolbar / right-click / drag-out to Explorer / Export All
* Import  : Drop Box (per target IMG), drop on a tree node, or Import button
            -> confirmation (Yes / No) -> full IMG backup into
               Backup/<date_time>_<name>.img/  -> replace / add -> highlight
* Select All / Unselect All / Invert / Export All
* Every operation writes to the log file (Logs/) + live Activity Log
  and shows a progress bar (with Cancel)
* Extras: Delete, Rename, Rebuild/Optimize, New IMG, Backup Manager (restore),
          search + type filter, export file list, copy names, recent files,
          duplicate detection, "modified this session" view
"""
from __future__ import annotations

import html
import json
import logging
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property, lru_cache
from pathlib import Path
from typing import Callable, Optional

try:
    from PySide6.QtCore import (
        QByteArray, QEventLoop, QItemSelection, QItemSelectionModel, QMimeData, QModelIndex, QObject, QPoint, QRectF, QRunnable,
        QSize, QSortFilterProxyModel, QThread, QThreadPool, QTimer, QUrl, Qt, Signal,
        QAbstractTableModel,
    )
    from PySide6.QtGui import (
        QAction, QBrush, QColor, QDesktopServices, QDrag, QFont, QGuiApplication, QIcon,
        QImage, QKeySequence, QPainter, QPainterPath, QPalette, QPen, QPixmap, QShortcut,
    )
    from PySide6.QtSvg import QSvgRenderer
    from PySide6.QtWidgets import (
        QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
        QFileDialog, QFormLayout, QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
        QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
        QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter,
        QStackedWidget, QTableView, QTableWidget, QTableWidgetItem, QTabWidget, QToolBar,
        QToolButton, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
    )
except ImportError:  # pragma: no cover
    sys.stderr.write("PySide6 not found.\nInstall it with:  pip install PySide6\n")
    sys.exit(1)

APP_NAME = "GTA IMG Studio"
APP_VERSION = "1.1.0"
SECTOR = 2048
MAX_NAME = 23                      # 24 byte field, last byte = NUL
CHUNK = 8 * 1024 * 1024           # larger sequential I/O blocks reduce per-read overhead
MARKED = "__marked__"              # pseudo type-filter: items modified this session


# ----------------------------------------------------------------------------
#  Paths / settings
# ----------------------------------------------------------------------------
def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _data_dir() -> Path:
    """Return the dedicated data folder next to the script / frozen executable."""
    preferred = _app_dir() / "gta_img_studio"
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        probe = preferred / ".write_test"
        probe.write_text("ok", encoding="ascii")
        probe.unlink(missing_ok=True)
    except OSError:
        # Protected install locations (for example Program Files) may be read-only.
        # In that case keep the app usable while still using the same folder name.
        preferred = Path.home() / "gta_img_studio"
        preferred.mkdir(parents=True, exist_ok=True)

    # Preserve data from older versions, which stored these items directly beside
    # the program. Move only when the new destination does not already exist.
    app_root = _app_dir()
    for legacy_name in ("settings.json", "Logs", "Backup"):
        old_path = app_root / legacy_name
        new_path = preferred / legacy_name
        if old_path.exists() and not new_path.exists():
            try:
                shutil.move(str(old_path), str(new_path))
            except OSError:
                pass
    return preferred


DATA_DIR = _data_dir()
LOG_DIR = DATA_DIR / "Logs"
DEFAULT_BACKUP_DIR = DATA_DIR / "Backup"
SETTINGS_FILE = DATA_DIR / "settings.json"
TEMP_DIR = DATA_DIR / "Temp"
CACHE_DIR = DATA_DIR / "Cache"

DEFAULT_SETTINGS = {
    "backup_dir": str(DEFAULT_BACKUP_DIR),
    "auto_backup": True,
    "confirm_destructive": True,
    "overwrite_export": True,
    "group_by_type": False,
    "trim_rw_padding": False,
    "last_open_dir": "",
    "last_export_dir": "",
    "recent": [],
    "geometry": "",
    "show_bottom": True,
}


class Settings:
    def __init__(self) -> None:
        self.d = dict(DEFAULT_SETTINGS)
        try:
            if SETTINGS_FILE.exists():
                self.d.update(json.loads(SETTINGS_FILE.read_text("utf-8")))
        except Exception:
            pass

    def __getitem__(self, key):
        return self.d.get(key, DEFAULT_SETTINGS.get(key))

    def __setitem__(self, key, value) -> None:
        self.d[key] = value
        self.save()

    def save(self) -> None:
        try:
            SETTINGS_FILE.write_text(json.dumps(self.d, indent=2), "utf-8")
        except Exception:
            pass

    @property
    def backup_root(self) -> Path:
        return Path(self["backup_dir"] or DEFAULT_BACKUP_DIR)


# ----------------------------------------------------------------------------
#  Logging  (file + live panel)
# ----------------------------------------------------------------------------
log = logging.getLogger("imgstudio")
LOG_FILE: Optional[Path] = None


class LogBridge(QObject):
    message = Signal(int, str)


class QtLogHandler(logging.Handler):
    def __init__(self, bridge: LogBridge) -> None:
        super().__init__(logging.INFO)
        self.bridge = bridge
        self.setFormatter(logging.Formatter("%(asctime)s|%(message)s", "%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.bridge.message.emit(record.levelno, self.format(record))
        except Exception:
            pass


def setup_logging() -> None:
    global LOG_FILE
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        LOG_FILE = LOG_DIR / f"img_studio_{datetime.now():%Y-%m-%d}.log"
        fh = logging.FileHandler(LOG_FILE, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter(
            "%(asctime)s | %(levelname)-7s | %(message)s", "%Y-%m-%d %H:%M:%S"))
        log.addHandler(fh)
    except Exception:
        pass
    log.setLevel(logging.DEBUG)


# ----------------------------------------------------------------------------
#  Small helpers
# ----------------------------------------------------------------------------
def align_up(n: int, a: int = SECTOR) -> int:
    return (n + a - 1) // a * a


def human_size(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} GB"


def safe_filename(name: str) -> str:
    bad = '<>:"/\\|?*'
    out = "".join("_" if (c in bad or ord(c) < 32) else c for c in name).strip()
    return out or "unnamed"


def name_bytes(name: str) -> bytes:
    return name.encode("latin-1", "replace")[:MAX_NAME].ljust(24, b"\0")


def open_in_explorer(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


# ----------------------------------------------------------------------------
#  Theme
# ----------------------------------------------------------------------------
C = {
    "bg0": "#0c0e13", "bg1": "#11141b", "bg1b": "#141822", "bg2": "#181c27", "bg3": "#212736",
    "line": "#232a39", "line2": "#2f384d",
    "text": "#e8ebf4", "sub": "#8d96b0", "dim": "#59627a",
    "accent": "#7b8cff", "accent2": "#b06bff", "accentSoft": "rgba(123,140,255,0.20)",
    "accentSel": "rgba(123,140,255,0.34)",
    "ok": "#46e0a0", "warn": "#ffb347", "err": "#ff6b81",
    "warnBg": "rgba(255,179,71,0.17)", "okBg": "rgba(70,224,160,0.15)",
}

TYPE_INFO = {
    "dff": ("3D Model (RenderWare DFF)", "#4f8cff"),
    "txd": ("Texture Dictionary (TXD)", "#b46bff"),
    "col": ("Collision Data (COL)", "#ff9f43"),
    "ifp": ("Animation Package (IFP)", "#2ed3a1"),
    "ipl": ("Item Placement (IPL)", "#22c5d8"),
    "dat": ("Data File (DAT)", "#8b93a7"),
    "scm": ("Mission Script (SCM)", "#ff6b81"),
    "anm": ("Animation (ANM)", "#2ed3a1"),
    "ped": ("Ped Definition", "#f2c94c"),
}


def type_desc(ext: str) -> str:
    if not ext:
        return "File"
    return TYPE_INFO.get(ext, (f"{ext.upper()} File", ""))[0]


def type_color(ext: str) -> str:
    return TYPE_INFO.get(ext, ("", "#7d869c"))[1] or "#7d869c"


# Feather icons (MIT licence) - inline SVG fragments
SVG = {
    "folder": '<path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/>',
    "plus_square": '<rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="8" y1="12" x2="16" y2="12"/>',
    "download": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/>',
    "upload": '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/>',
    "check_square": '<polyline points="9 11 12 14 22 4"/><path d="M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11"/>',
    "square": '<rect x="3" y="3" width="18" height="18" rx="2" ry="2"/>',
    "trash": '<polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>',
    "refresh": '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>',
    "search": '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/>',
    "file_text": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    "archive": '<polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/>',
    "copy": '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    "edit": '<path d="M17 3a2.828 2.828 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"/>',
    "clock": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
    "hard_drive": '<line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/>',
    "info": '<circle cx="12" cy="12" r="10"/><line x1="12" y1="16" x2="12" y2="12"/><line x1="12" y1="8" x2="12.01" y2="8"/>',
    "x": '<line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>',
    "shuffle": '<polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/>',
    "package": '<line x1="16.5" y1="9.4" x2="7.5" y2="4.21"/><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><polyline points="3.27 6.96 12 12.01 20.73 6.96"/><line x1="12" y1="22.08" x2="12" y2="12"/>',
    "rotate_ccw": '<polyline points="1 4 1 10 7 10"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>',
    "image": '<rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/>',
    "terminal": '<polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/>',
    "list": '<line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/>',
    "check": '<polyline points="20 6 9 17 4 12"/>',
    "alert": '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/>',
    "inbox": '<polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
    "layers": '<polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/>',
    "scissors": '<circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><line x1="20" y1="4" x2="8.12" y2="15.88"/><line x1="14.47" y1="14.48" x2="20" y2="20"/><line x1="8.12" y1="8.12" x2="12" y2="12"/>',
}


def svg_pixmap(name: str, color: str, size: int = 20) -> QPixmap:
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
           f'stroke="{color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
           f'{SVG[name]}</svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    dpr = 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(p)
    p.end()
    pm.setDevicePixelRatio(dpr)
    return pm


@lru_cache(maxsize=None)
def icon(name: str, color: str = "", size: int = 20) -> QIcon:
    color = color or C["text"]
    ic = QIcon()
    ic.addPixmap(svg_pixmap(name, color, size), QIcon.Mode.Normal)
    ic.addPixmap(svg_pixmap(name, C["dim"], size), QIcon.Mode.Disabled)
    return ic


_badge_cache: dict = {}


def type_pixmap(ext: str, size: int = 22) -> QPixmap:
    key = (ext, size)
    if key in _badge_cache:
        return _badge_cache[key]
    dpr = 2
    px = size * dpr
    pm = QPixmap(px, px)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
    col = QColor(type_color(ext))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(col.red(), col.green(), col.blue(), 46))
    p.drawRoundedRect(QRectF(1, 1, px - 2, px - 2), px * 0.26, px * 0.26)
    p.setPen(QPen(col, 2))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawRoundedRect(QRectF(2, 2, px - 4, px - 4), px * 0.24, px * 0.24)
    f = QFont()
    f.setBold(True)
    label = (ext or "?")[:3].upper()
    f.setPixelSize(int(px * (0.30 if len(label) == 3 else 0.38)))
    p.setFont(f)
    p.setPen(col)
    p.drawText(QRectF(0, 0, px, px), Qt.AlignmentFlag.AlignCenter, label)
    p.end()
    pm.setDevicePixelRatio(dpr)
    _badge_cache[key] = pm
    return pm


@lru_cache(maxsize=None)
def type_icon(ext: str, size: int = 22) -> QIcon:
    return QIcon(type_pixmap(ext, size))


# ============================================================================
#  IMG ENGINE
# ============================================================================
class Cancelled(Exception):
    pass


@dataclass
class ImgEntry:
    name: str
    offset: int           # bytes
    size: int             # bytes (always a multiple of 2048 inside an IMG)
    index: int = 0
    broken: bool = False

    @cached_property
    def ext(self) -> str:
        return self.name.rsplit(".", 1)[-1].lower() if "." in self.name else ""

    @cached_property
    def lower_name(self) -> str:
        return self.name.lower()


class ImgArchive:
    """GTA IMG archive.  version 1 = GTA III / VC (.img + .dir), 2 = San Andreas (VER2)."""

    def __init__(self, path: Path, version: int, entries: list, dir_path: Optional[Path] = None):
        self.path = Path(path)
        self.version = version
        self.entries = entries
        self.dir_path = dir_path
        self.file_size = self.path.stat().st_size
        self.mtime = self.path.stat().st_mtime
        self.marks: dict = {}                 # name.lower() -> "replaced" | "new"
        self.recount()

    # -- bookkeeping --------------------------------------------------------
    def recount(self) -> None:
        self.name_counts = Counter(e.lower_name for e in self.entries)
        self.type_counts = Counter(e.ext for e in self.entries)
        self.type_bytes: Counter = Counter()
        for e in self.entries:
            self.type_bytes[e.ext] += e.size

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def version_label(self) -> str:
        return ("V2  -  San Andreas (single .img, VER2)" if self.version == 2
                else "V1  -  GTA III / Vice City (.img + .dir)")

    @property
    def header_size(self) -> int:
        return align_up(8 + 32 * len(self.entries)) if self.version == 2 else 0

    @property
    def data_bytes(self) -> int:
        return sum(e.size for e in self.entries)

    @property
    def wasted_bytes(self) -> int:
        return max(0, self.file_size - self.header_size - self.data_bytes)

    def is_duplicate(self, e: ImgEntry) -> bool:
        return self.name_counts.get(e.lower_name, 0) > 1

    @property
    def dup_count(self) -> int:
        return sum(1 for c in self.name_counts.values() if c > 1)

    # -- loading ------------------------------------------------------------
    @staticmethod
    def resolve_img_path(path: Path) -> Path:
        path = Path(path)
        if path.suffix.lower() == ".dir":
            candidate = path.with_suffix(".img")
            if candidate.is_file():
                return candidate
            for p in path.parent.iterdir():
                if p.stem.lower() == path.stem.lower() and p.suffix.lower() == ".img":
                    return p
            raise FileNotFoundError(f"No matching .img found for {path.name}")
        return path

    @staticmethod
    def find_dir(img_path: Path) -> Optional[Path]:
        candidate = img_path.with_suffix(".dir")
        if candidate.is_file():
            return candidate
        for p in img_path.parent.iterdir():
            if p.is_file() and p.stem.lower() == img_path.stem.lower() and p.suffix.lower() == ".dir":
                return p
        return None

    @classmethod
    def load(cls, path) -> "ImgArchive":
        path = cls.resolve_img_path(Path(path))
        if not path.is_file():
            raise FileNotFoundError(str(path))
        size = path.stat().st_size
        with open(path, "rb") as f:
            head = f.read(8)
        entries: list = []
        if head[:4] == b"VER2":
            count = struct.unpack_from("<I", head, 4)[0]
            if 8 + count * 32 > size:
                raise ValueError(f"Corrupt VER2 header (claims {count} entries, file too small)")
            with open(path, "rb") as f:
                f.seek(8)
                raw = f.read(count * 32)
            for i, (off, sz, _, nm) in enumerate(struct.iter_unpack("<IHH24s", raw)):
                name = nm.split(b"\0", 1)[0].decode("latin-1")
                e = ImgEntry(name, off * SECTOR, sz * SECTOR, i)
                e.broken = e.offset + e.size > size
                entries.append(e)
            return cls(path, 2, entries, None)

        dir_path = cls.find_dir(path)
        if dir_path is None:
            raise ValueError(
                f"'{path.name}' is not a VER2 archive and no matching '{path.stem}.dir' "
                f"was found next to it (GTA III / Vice City need both files).")
        raw = dir_path.read_bytes()
        count = len(raw) // 32
        table = raw[:count * 32]
        for i, (off, sz, nm) in enumerate(struct.iter_unpack("<II24s", table)):
            name = nm.split(b"\0", 1)[0].decode("latin-1")
            e = ImgEntry(name, off * SECTOR, sz * SECTOR, i)
            e.broken = e.offset + e.size > size
            entries.append(e)
        return cls(path, 1, entries, dir_path)

    # -- reading ------------------------------------------------------------
    def read_entry(self, entry: ImgEntry, limit: Optional[int] = None) -> bytes:
        n = entry.size if limit is None else min(entry.size, limit)
        with open(self.path, "rb") as f:
            f.seek(entry.offset)
            return f.read(n)

    def find(self, name: str) -> list:
        n = name.lower()
        return [e for e in self.entries if e.lower_name == n]


@dataclass
class OutItem:
    name: str
    size: int                            # planned (padded) size in bytes
    entry: Optional[ImgEntry] = None     # copy from the original archive
    path: Optional[Path] = None          # or copy from a file on disk


def _copy_stream(src, dst, remaining: int, ctx: "TaskContext", label: str = "") -> int:
    written = 0
    while remaining > 0:
        ctx.check()
        chunk = src.read(min(remaining, CHUNK))
        if not chunk:
            break
        dst.write(chunk)
        n = len(chunk)
        written += n
        remaining -= n
        ctx.add(n, label)
    return written


def write_archive(arc_path: Path, dir_path: Optional[Path], version: int, items: list,
                  src_path: Optional[Path], ctx: "TaskContext") -> None:
    """Rebuild an archive into temp files, then atomically swap them in."""
    n = len(items)
    header_len = align_up(8 + 32 * n) if version == 2 else 0
    tmp = arc_path.with_name(arc_path.name + ".tmp")
    tmp_dir = None
    if version == 1:
        dir_path = dir_path or arc_path.with_suffix(".dir")
        tmp_dir = dir_path.with_name(dir_path.name + ".tmp")
    src = open(src_path, "rb") if (src_path and Path(src_path).exists()) else None
    table: list = []
    try:
        with open(tmp, "wb") as out:
            out.write(bytes(header_len))
            pos = header_len
            for it in items:
                ctx.check()
                start = pos
                written = 0
                if it.entry is not None and src is not None:
                    src.seek(it.entry.offset)
                    written = _copy_stream(src, out, it.entry.size, ctx, it.name)
                    padded = it.entry.size
                elif it.path is not None:
                    with open(it.path, "rb") as f:
                        written = _copy_stream(f, out, 1 << 62, ctx, it.name)
                    padded = align_up(written)
                else:
                    padded = 0
                if padded - written > 0:
                    out.write(bytes(padded - written))
                if version == 2 and padded // SECTOR > 0xFFFF:
                    raise ValueError(f"'{it.name}' is too large for a V2 archive (max 128 MB)")
                table.append((start // SECTOR, padded // SECTOR, it.name))
                pos += padded
            if version == 2:
                out.seek(0)
                hdr = bytearray(b"VER2" + struct.pack("<I", n))
                for off, sz, nm in table:
                    hdr += struct.pack("<IHH24s", off, sz, 0, name_bytes(nm))
                out.write(bytes(hdr))
        if version == 1:
            with open(tmp_dir, "wb") as d:
                d.write(b"".join(struct.pack("<II24s", off, sz, name_bytes(nm)) for off, sz, nm in table))
    except BaseException:
        if src:
            src.close()
        for t in (tmp, tmp_dir):
            try:
                if t and Path(t).exists():
                    Path(t).unlink()
            except Exception:
                pass
        raise
    if src:
        src.close()
    os.replace(tmp, arc_path)
    if version == 1:
        os.replace(tmp_dir, dir_path)


def rename_in_place(arc: ImgArchive, entry: ImgEntry, new_name: str) -> None:
    nb = name_bytes(new_name)
    if arc.version == 2:
        with open(arc.path, "r+b") as f:
            f.seek(8 + 32 * entry.index + 8)
            f.write(nb)
    else:
        with open(arc.dir_path, "r+b") as f:
            f.seek(32 * entry.index + 8)
            f.write(nb)


def create_empty_archive(path: Path, version: int) -> None:
    path = Path(path)
    if version == 2:
        path.write_bytes(b"VER2" + struct.pack("<I", 0) + bytes(SECTOR - 8))
    else:
        path.write_bytes(b"")
        path.with_suffix(".dir").write_bytes(b"")


# ----------------------------------------------------------------------------
#  Backup / restore
# ----------------------------------------------------------------------------
def copy_file_progress(src: Path, dst: Path, ctx: "TaskContext", label: str) -> None:
    with open(src, "rb") as fi, open(dst, "wb") as fo:
        while True:
            ctx.check()
            buf = fi.read(CHUNK)
            if not buf:
                break
            fo.write(buf)
            ctx.add(len(buf), label)
    try:
        shutil.copystat(src, dst)
    except Exception:
        pass


def make_backup(arc_path: Path, dir_path: Optional[Path], version: int, entry_count: int,
                backup_root: Path, reason: str, ctx: "TaskContext") -> Path:
    """Copy the FULL original IMG (+ .dir) to  <backup_root>/<YYYY-MM-DD_HH-MM-SS>_<name>/"""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    folder = Path(backup_root) / f"{stamp}_{arc_path.name}"
    n = 1
    while folder.exists():
        n += 1
        folder = Path(backup_root) / f"{stamp}_{n}_{arc_path.name}"
    folder.mkdir(parents=True)
    try:
        copy_file_progress(arc_path, folder / arc_path.name, ctx, f"Backup: {arc_path.name}")
        if dir_path and dir_path.exists():
            copy_file_progress(dir_path, folder / dir_path.name, ctx, f"Backup: {dir_path.name}")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)       # never leave a half-written backup
        raise
    manifest = {
        "original_path": str(arc_path), "img": arc_path.name,
        "dir": dir_path.name if dir_path else None, "dir_original_path": str(dir_path) if dir_path else None,
        "version": version, "entries": entry_count, "size": arc_path.stat().st_size,
        "created": datetime.now().isoformat(timespec="seconds"), "reason": reason, "app": APP_NAME,
    }
    (folder / "backup_info.json").write_text(json.dumps(manifest, indent=2), "utf-8")
    return folder


def backup_bytes_needed(arc_path: Path, dir_path: Optional[Path]) -> int:
    n = arc_path.stat().st_size
    if dir_path and dir_path.exists():
        n += dir_path.stat().st_size
    return n


def list_backups(backup_root: Path) -> list:
    out = []
    root = Path(backup_root)
    if not root.is_dir():
        return out
    for d in sorted(root.iterdir(), reverse=True):
        mf = d / "backup_info.json"
        if d.is_dir() and mf.exists():
            try:
                info = json.loads(mf.read_text("utf-8"))
                info["folder"] = str(d)
                info["bytes"] = sum(f.stat().st_size for f in d.iterdir() if f.is_file())
                out.append(info)
            except Exception:
                continue
    return out


def check_disk_space(folder: Path, needed: int) -> None:
    folder = Path(folder)
    probe = folder
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < needed * 1.02 + 1024 * 1024:
        raise OSError(f"Not enough free disk space on '{probe.anchor or probe}': "
                      f"need {human_size(needed)}, free {human_size(free)}")


# ============================================================================
#  RENDERWARE PARSERS  (TXD / DFF / COL ...)
# ============================================================================
RW_STRUCT, RW_STRING, RW_EXT, RW_TEXTURE, RW_MATERIAL, RW_MATLIST = 0x01, 0x02, 0x03, 0x06, 0x07, 0x08
RW_FRAMELIST, RW_GEOMETRY, RW_CLUMP, RW_ATOMIC, RW_TEXNATIVE, RW_TXD, RW_GEOMLIST = (
    0x0E, 0x0F, 0x10, 0x14, 0x15, 0x16, 0x1A)


def rw_version_value(libid: int) -> int:
    if libid & 0xFFFF0000:
        return ((libid >> 14) & 0x3FF00) + 0x30000 | ((libid >> 16) & 0x3F)
    return libid << 8


def rw_version_str(libid: int) -> str:
    v = rw_version_value(libid)
    return f"{(v >> 16) & 0xF}.{(v >> 12) & 0xF}.{(v >> 8) & 0xF}.{v & 0xFF}"


def rw_game_hint(libid: int) -> str:
    v = rw_version_value(libid)
    if v in (0x31001, 0x32000, 0x33002):
        return "GTA III"
    if v in (0x34001, 0x34003, 0x34005, 0x35000):
        return "Vice City"
    if v in (0x36003, 0x36000):
        return "San Andreas"
    return ""


def rw_children(data: bytes, start: int, end: int):
    pos = start
    end = min(end, len(data))
    while pos + 12 <= end:
        t, s, v = struct.unpack_from("<III", data, pos)
        d = pos + 12
        yield t, min(s, max(0, end - d)), v, d
        pos = d + s


def rw_trim(data: bytes) -> bytes:
    if len(data) >= 12:
        t, s, _ = struct.unpack_from("<III", data, 0)
        if t in (RW_CLUMP, RW_TXD) and 12 + s <= len(data):
            return data[:12 + s]
    return data


def rw_real_size(data: bytes) -> Optional[int]:
    if len(data) >= 12:
        t, s, _ = struct.unpack_from("<III", data, 0)
        if t in (RW_CLUMP, RW_TXD) and 12 + s <= len(data):
            return 12 + s
    return None


@dataclass
class TexInfo:
    name: str
    mask: str
    platform: int
    width: int
    height: int
    depth: int
    mips: int
    raster: int
    fmt: str
    has_alpha: bool
    comp: int            # 0 / 1 / 2 / 3 / 4 / 5  (DXT n)
    pal: int             # 0 / 4 / 8
    struct_off: int
    chunk_end: int

    @property
    def previewable(self) -> bool:
        if self.platform not in (8, 9) or self.width <= 0 or self.height <= 0:
            return False
        if self.width * self.height > 4096 * 4096:
            return False
        if self.comp in (1, 2, 3, 4, 5):
            return True
        if self.pal in (4, 8):
            return True
        return self.depth in (16, 32)


_FOURCC = {0x31545844: 1, 0x32545844: 2, 0x33545844: 3, 0x34545844: 4, 0x35545844: 5}
_RASTER_NAMES = {1: "1555", 2: "565", 3: "4444", 4: "LUM8", 5: "8888", 6: "888", 0xA: "555"}


def parse_native_texture(data: bytes, sd: int, chunk_end: int) -> Optional[TexInfo]:
    if sd + 88 > len(data):
        return None
    platform, _filter = struct.unpack_from("<II", data, sd)
    name = data[sd + 8:sd + 40].split(b"\0", 1)[0].decode("latin-1")
    mask = data[sd + 40:sd + 72].split(b"\0", 1)[0].decode("latin-1")
    raster, v76 = struct.unpack_from("<II", data, sd + 72)
    w, h = struct.unpack_from("<HH", data, sd + 80)
    depth, mips, flag = data[sd + 84], data[sd + 85], data[sd + 87]
    pal = 8 if raster & 0x2000 else (4 if raster & 0x4000 else 0)
    if platform == 9:
        comp = _FOURCC.get(v76, 0)
        has_alpha = bool(flag & 1)
    elif platform == 8:
        comp = flag if flag in (1, 2, 3, 4, 5) else 0
        has_alpha = v76 != 0
    else:
        comp, has_alpha = 0, False
    if comp:
        fmt = f"DXT{comp}"
    elif pal:
        fmt = f"PAL{pal}"
    else:
        fmt = _RASTER_NAMES.get((raster >> 8) & 0xF, f"fmt{(raster >> 8) & 0xF}")
    if platform not in (8, 9):
        fmt = f"platform {platform}"
    return TexInfo(name, mask, platform, w, h, depth, mips, raster, fmt, has_alpha, comp, pal, sd, chunk_end)


def parse_txd(data: bytes) -> Optional[tuple]:
    if len(data) < 12:
        return None
    t, s, v = struct.unpack_from("<III", data, 0)
    if t != RW_TXD:
        return None
    end = min(len(data), 12 + s)
    count = 0
    texs: list = []
    first = True
    for ct, cs, cv, cd in rw_children(data, 12, end):
        if first and ct == RW_STRUCT and cs >= 2:
            count = struct.unpack_from("<H", data, cd)[0]
            first = False
            continue
        first = False
        if ct == RW_TEXNATIVE:
            if cd + 12 <= len(data):
                st, ss, sv = struct.unpack_from("<III", data, cd)
                if st == RW_STRUCT:
                    ti = parse_native_texture(data, cd + 12, cd + cs)
                    if ti:
                        texs.append(ti)
    return {"libid": v, "declared": count, "end": end}, texs


# -- texture decoding --------------------------------------------------------
def _c565(c: int) -> tuple:
    r, g, b = (c >> 11) & 31, (c >> 5) & 63, c & 31
    return (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b << 3) | (b >> 2)


_NUMPY_MODULE = None
_NUMPY_TRIED = False
_NUMBA_DXT_DECODER = None
_NUMBA_DXT_TRIED = False


def _get_numpy():
    """Load NumPy only when a texture preview actually needs it."""
    global _NUMPY_MODULE, _NUMPY_TRIED
    if not _NUMPY_TRIED:
        _NUMPY_TRIED = True
        try:
            import numpy as _np
            _NUMPY_MODULE = _np
        except Exception:
            _NUMPY_MODULE = None
    return _NUMPY_MODULE


def _decode_dxt_numba_impl(buf, out, off: int, w: int, h: int, kind: int):
    """Numba-compatible DXT1-5 decoder. `buf` and `out` are uint8 arrays."""
    bw = (w + 3) >> 2
    bh = (h + 3) >> 2
    block_size = 8 if kind == 1 else 16
    pos = off
    n = buf.size

    for by in range(bh):
        for bx in range(bw):
            if pos + block_size > n:
                return

            cpos = pos if kind == 1 else pos + 8
            alpha0 = 0
            alpha1 = 0

            c0 = int(buf[cpos]) | (int(buf[cpos + 1]) << 8)
            c1 = int(buf[cpos + 2]) | (int(buf[cpos + 3]) << 8)
            bits = (int(buf[cpos + 4]) | (int(buf[cpos + 5]) << 8)
                    | (int(buf[cpos + 6]) << 16) | (int(buf[cpos + 7]) << 24))

            r0 = (c0 >> 11) & 31
            g0 = (c0 >> 5) & 63
            b0 = c0 & 31
            r0 = (r0 << 3) | (r0 >> 2)
            g0 = (g0 << 2) | (g0 >> 4)
            b0 = (b0 << 3) | (b0 >> 2)

            r1 = (c1 >> 11) & 31
            g1 = (c1 >> 5) & 63
            b1 = c1 & 31
            r1 = (r1 << 3) | (r1 >> 2)
            g1 = (g1 << 2) | (g1 >> 4)
            b1 = (b1 << 3) | (b1 >> 2)

            if c0 > c1 or kind != 1:
                p2r = (2 * r0 + r1) // 3
                p2g = (2 * g0 + g1) // 3
                p2b = (2 * b0 + b1) // 3
                p3r = (r0 + 2 * r1) // 3
                p3g = (g0 + 2 * g1) // 3
                p3b = (b0 + 2 * b1) // 3
                one_bit_alpha = False
            else:
                p2r = (r0 + r1) // 2
                p2g = (g0 + g1) // 2
                p2b = (b0 + b1) // 2
                p3r = p3g = p3b = 0
                one_bit_alpha = True

            if kind == 4 or kind == 5:
                alpha0 = int(buf[pos])
                alpha1 = int(buf[pos + 1])

            for py in range(4):
                y = by * 4 + py
                if y >= h:
                    break
                for px in range(4):
                    x = bx * 4 + px
                    if x >= w:
                        break

                    pixel = py * 4 + px
                    ci = (bits >> (2 * pixel)) & 3
                    if ci == 0:
                        r, g, b = r0, g0, b0
                    elif ci == 1:
                        r, g, b = r1, g1, b1
                    elif ci == 2:
                        r, g, b = p2r, p2g, p2b
                    else:
                        r, g, b = p3r, p3g, p3b

                    if kind == 1:
                        a = 0 if (one_bit_alpha and ci == 3) else 255
                    elif kind == 2 or kind == 3:
                        alpha_byte = int(buf[pos + (pixel >> 1)])
                        alpha_nibble = (alpha_byte >> ((pixel & 1) * 4)) & 15
                        a = alpha_nibble * 17
                    else:
                        bit_pos = pixel * 3
                        byte_pos = pos + 2 + (bit_pos >> 3)
                        shift = bit_pos & 7
                        alpha_bits = (int(buf[byte_pos])
                                      | (int(buf[byte_pos + 1]) << 8)
                                      | (int(buf[byte_pos + 2]) << 16))
                        ai = (alpha_bits >> shift) & 7
                        if ai == 0:
                            a = alpha0
                        elif ai == 1:
                            a = alpha1
                        elif alpha0 > alpha1:
                            a = ((8 - ai) * alpha0 + (ai - 1) * alpha1) // 7
                        elif ai <= 5:
                            a = ((6 - ai) * alpha0 + (ai - 1) * alpha1) // 5
                        elif ai == 6:
                            a = 0
                        else:
                            a = 255

                    out_pos = (y * w + x) * 4
                    out[out_pos] = b
                    out[out_pos + 1] = g
                    out[out_pos + 2] = r
                    out[out_pos + 3] = a

            pos += block_size


def _get_numba_dxt_decoder():
    """Create the compiled decoder on first use; keep its cache under app data."""
    global _NUMBA_DXT_DECODER, _NUMBA_DXT_TRIED
    if _NUMBA_DXT_TRIED:
        return _NUMBA_DXT_DECODER
    _NUMBA_DXT_TRIED = True
    if _get_numpy() is None:
        return None
    try:
        cache_dir = CACHE_DIR / "numba"
        cache_dir.mkdir(parents=True, exist_ok=True)
        os.environ.setdefault("NUMBA_CACHE_DIR", str(cache_dir))
        from numba import njit
        _NUMBA_DXT_DECODER = njit(cache=True, nogil=True)(_decode_dxt_numba_impl)
    except Exception:
        _NUMBA_DXT_DECODER = None
    return _NUMBA_DXT_DECODER


def _decode_dxt_python(buf: bytes, off: int, w: int, h: int, kind: int) -> bytes:
    """Portable reference decoder used when the optional JIT stack is unavailable."""
    out = bytearray(w * h * 4)
    bw, bh = (w + 3) >> 2, (h + 3) >> 2
    block_size = 8 if kind == 1 else 16
    n = len(buf)
    pos = off
    unpack = struct.unpack_from
    for by in range(bh):
        for bx in range(bw):
            if pos + block_size > n:
                return bytes(out)
            cpos = pos if kind == 1 else pos + 8
            if kind in (2, 3):
                alpha_bits = unpack("<Q", buf, pos)[0]
            elif kind in (4, 5):
                a0, a1 = buf[pos], buf[pos + 1]
                alpha_bits = int.from_bytes(buf[pos + 2:pos + 8], "little")
                if a0 > a1:
                    alpha_table = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
                else:
                    alpha_table = [a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)] + [0, 255]
            c0, c1, color_bits = unpack("<HHI", buf, cpos)
            r0, g0, b0 = _c565(c0)
            r1, g1, b1 = _c565(c1)
            if c0 > c1 or kind != 1:
                palette = [(r0, g0, b0), (r1, g1, b1),
                           ((2 * r0 + r1) // 3, (2 * g0 + g1) // 3, (2 * b0 + b1) // 3),
                           ((r0 + 2 * r1) // 3, (g0 + 2 * g1) // 3, (b0 + 2 * b1) // 3)]
                one_bit_alpha = False
            else:
                palette = [(r0, g0, b0), (r1, g1, b1),
                           ((r0 + r1) // 2, (g0 + g1) // 2, (b0 + b1) // 2), (0, 0, 0)]
                one_bit_alpha = True
            for py in range(4):
                y = by * 4 + py
                if y >= h:
                    break
                for px in range(4):
                    x = bx * 4 + px
                    if x >= w:
                        break
                    pixel = py * 4 + px
                    ci = (color_bits >> (2 * pixel)) & 3
                    r, g, b = palette[ci]
                    if kind == 1:
                        a = 0 if (one_bit_alpha and ci == 3) else 255
                    elif kind in (2, 3):
                        a = ((alpha_bits >> (4 * pixel)) & 15) * 17
                    else:
                        a = alpha_table[(alpha_bits >> (3 * pixel)) & 7]
                    out_pos = (y * w + x) * 4
                    out[out_pos], out[out_pos + 1], out[out_pos + 2], out[out_pos + 3] = b, g, r, a
            pos += block_size
    return bytes(out)


def decode_dxt(buf: bytes, off: int, w: int, h: int, kind: int) -> bytes:
    """Decode DXT1-5 to BGRA bytes, using Numba when the optional stack exists."""
    np = _get_numpy()
    decoder = _get_numba_dxt_decoder() if np is not None else None
    if decoder is not None:
        try:
            src = np.frombuffer(buf, dtype=np.uint8)
            out = np.zeros(w * h * 4, dtype=np.uint8)
            decoder(src, out, off, w, h, kind)
            return out.tobytes()
        except Exception:
            # Any platform/JIT issue safely falls back to the pure-Python decoder.
            global _NUMBA_DXT_DECODER
            _NUMBA_DXT_DECODER = None
    return _decode_dxt_python(buf, off, w, h, kind)


def decode_texture(data: bytes, t: TexInfo) -> Optional[tuple]:
    """returns (w, h, BGRA bytes) for mip level 0, or None"""
    if not t.previewable:
        return None
    p = t.struct_off + 88
    palette = b""
    if t.pal == 8:
        palette, p = data[p:p + 1024], p + 1024
    elif t.pal == 4:
        palette, p = data[p:p + 128], p + 128
    if p + 4 > len(data):
        return None
    size = struct.unpack_from("<I", data, p)[0]
    p += 4
    px = data[p:p + size]
    w, h = t.width, t.height
    if t.comp:
        return w, h, decode_dxt(px, 0, w, h, 5 if t.comp == 4 else (3 if t.comp == 2 else t.comp))
    if t.pal:
        np = _get_numpy()
        if np is not None:
            pixel_count = w * h
            entries = 256 if t.pal == 8 else 16
            palette_raw = np.frombuffer(palette, dtype=np.uint8)
            palette_bgra = np.zeros((entries, 4), dtype=np.uint8)
            palette_bgra[:, 3] = 255  # matches the original fallback for missing palette entries
            available = min(entries, palette_raw.size // 4)
            if available:
                pal = palette_raw[:available * 4].reshape(available, 4)
                palette_bgra[:available, 0] = pal[:, 2]
                palette_bgra[:available, 1] = pal[:, 1]
                palette_bgra[:available, 2] = pal[:, 0]
                palette_bgra[:available, 3] = pal[:, 3]
            out = np.zeros((pixel_count, 4), dtype=np.uint8)
            packed = np.frombuffer(px, dtype=np.uint8)
            if t.pal == 8:
                count = min(pixel_count, packed.size)
                if count:
                    out[:count] = palette_bgra[packed[:count]]
            else:
                indices = np.empty(packed.size * 2, dtype=np.uint8)
                indices[0::2] = packed & 15
                indices[1::2] = packed >> 4
                count = min(pixel_count, indices.size)
                if count:
                    out[:count] = palette_bgra[indices[:count]]
            if not t.has_alpha:
                out[:, 3] = 255
            return w, h, out.tobytes()
        out = bytearray(w * h * 4)
        entries = 256 if t.pal == 8 else 16
        pal = [(palette[i * 4 + 2], palette[i * 4 + 1], palette[i * 4], palette[i * 4 + 3])
               if (i * 4 + 3) < len(palette) else (0, 0, 0, 255) for i in range(entries)]
        if t.pal == 8:
            for i in range(min(w * h, len(px))):
                out[i * 4:i * 4 + 4] = bytes(pal[px[i]])
        else:
            for i in range(min(w * h, len(px) * 2)):
                v = px[i >> 1]
                idx = (v >> 4) if (i & 1) else (v & 15)
                out[i * 4:i * 4 + 4] = bytes(pal[idx])
        if not t.has_alpha:
            out[3::4] = b"\xff" * (w * h)
        return w, h, bytes(out)
    if t.depth == 32:
        out = bytearray(px[:w * h * 4].ljust(w * h * 4, b"\0"))
        if not t.has_alpha:
            out[3::4] = b"\xff" * (w * h)
        return w, h, bytes(out)
    if t.depth == 16:
        np = _get_numpy()
        if np is not None:
            pixel_count = w * h
            values = np.frombuffer(px[:(len(px) // 2) * 2], dtype="<u2")[:pixel_count].astype(np.uint32)
            count = values.size
            out = np.zeros((pixel_count, 4), dtype=np.uint8)
            code = (t.raster >> 8) & 0xF
            if code == 1:  # 1555
                r5 = (values >> 10) & 31
                g5 = (values >> 5) & 31
                b5 = values & 31
                alpha = ((values >> 15) & 1) * 255
                red, green, blue = r5 * 255 // 31, g5 * 255 // 31, b5 * 255 // 31
            elif code == 3:  # 4444
                alpha = ((values >> 12) & 15) * 17
                red = ((values >> 8) & 15) * 17
                green = ((values >> 4) & 15) * 17
                blue = (values & 15) * 17
            elif code == 0xA:  # 555
                alpha = np.full(count, 255, dtype=np.uint32)
                red = ((values >> 10) & 31) * 255 // 31
                green = ((values >> 5) & 31) * 255 // 31
                blue = (values & 31) * 255 // 31
            else:  # 565, using the same bit replication as _c565()
                alpha = np.full(count, 255, dtype=np.uint32)
                red5 = (values >> 11) & 31
                green6 = (values >> 5) & 63
                blue5 = values & 31
                red = (red5 << 3) | (red5 >> 2)
                green = (green6 << 2) | (green6 >> 4)
                blue = (blue5 << 3) | (blue5 >> 2)
            if count:
                out[:count, 0] = blue
                out[:count, 1] = green
                out[:count, 2] = red
                out[:count, 3] = alpha
            return w, h, out.tobytes()
        code = (t.raster >> 8) & 0xF
        out = bytearray(w * h * 4)
        for i in range(min(w * h, len(px) // 2)):
            v = px[i * 2] | (px[i * 2 + 1] << 8)
            if code == 1:      # 1555
                a = 255 if (v >> 15) else 0
                r, g, b = ((v >> 10) & 31) * 255 // 31, ((v >> 5) & 31) * 255 // 31, (v & 31) * 255 // 31
            elif code == 3:    # 4444
                a = ((v >> 12) & 15) * 17
                r, g, b = ((v >> 8) & 15) * 17, ((v >> 4) & 15) * 17, (v & 15) * 17
            elif code == 0xA:  # 555
                a = 255
                r, g, b = ((v >> 10) & 31) * 255 // 31, ((v >> 5) & 31) * 255 // 31, (v & 31) * 255 // 31
            else:              # 565
                a = 255
                r, g, b = _c565(v)
            out[i * 4:i * 4 + 4] = bytes((b, g, r, a))
        return w, h, bytes(out)
    return None


# -- DFF ---------------------------------------------------------------------
def _find_textures(data: bytes, start: int, end: int, out: list, depth: int = 0) -> None:
    if depth > 10 or len(out) > 500:
        return
    for t, s, v, d in rw_children(data, start, end):
        if t == RW_TEXTURE:
            names = [data[d2:d2 + s2].split(b"\0", 1)[0].decode("latin-1")
                     for t2, s2, v2, d2 in rw_children(data, d, d + s) if t2 == RW_STRING]
            if names and names[0] not in out:
                out.append(names[0])
        elif t in (RW_GEOMETRY, RW_MATLIST, RW_MATERIAL, RW_GEOMLIST):
            _find_textures(data, d, d + s, out, depth + 1)


def parse_dff(data: bytes) -> Optional[dict]:
    if len(data) < 12:
        return None
    t, s, v = struct.unpack_from("<III", data, 0)
    if t != RW_CLUMP:
        return None
    info = {"libid": v, "frames": 0, "geometries": 0, "atomics": 0,
            "vertices": 0, "triangles": 0, "textures": []}
    end = min(len(data), 12 + s)
    for ct, cs, cv, cd in rw_children(data, 12, end):
        if ct == RW_STRUCT and cs >= 4 and info["atomics"] == 0:
            info["atomics"] = struct.unpack_from("<I", data, cd)[0]
        elif ct == RW_FRAMELIST:
            for st, ss, sv, sd in rw_children(data, cd, cd + cs):
                if st == RW_STRUCT and ss >= 4:
                    info["frames"] = struct.unpack_from("<I", data, sd)[0]
                break
        elif ct == RW_GEOMLIST:
            first = True
            for gt, gs, gv, gd in rw_children(data, cd, cd + cs):
                if first and gt == RW_STRUCT and gs >= 4:
                    info["geometries"] = struct.unpack_from("<I", data, gd)[0]
                    first = False
                elif gt == RW_GEOMETRY:
                    for st, ss, sv, sd in rw_children(data, gd, gd + gs):
                        if st == RW_STRUCT and ss >= 12:
                            _, ntri, nvert = struct.unpack_from("<III", data, sd)
                            info["triangles"] += ntri
                            info["vertices"] += nvert
                        break
                    _find_textures(data, gd, gd + gs, info["textures"])
    return info


# -- COL / IFP / IPL ---------------------------------------------------------
def parse_col(data: bytes) -> Optional[dict]:
    models: list = []
    pos = 0
    ver = ""
    while pos + 32 <= len(data) and len(models) < 5000:
        magic = data[pos:pos + 4]
        if magic not in (b"COLL", b"COL2", b"COL3", b"COL4"):
            break
        size = struct.unpack_from("<I", data, pos + 4)[0]
        name = data[pos + 8:pos + 30].split(b"\0", 1)[0].decode("latin-1")
        models.append((name, magic.decode("latin-1"), size + 8))
        ver = ver or magic.decode("latin-1")
        pos += 8 + size
    return {"models": models, "magic": ver} if models else None


def analyze_entry(entry: ImgEntry, data: bytes, truncated: bool) -> dict:
    """Heavy-ish parsing done in a worker thread. Returns dict for the details panel."""
    res: dict = {"rows": [], "kind": "", "items": [], "textures": [], "data": None,
                 "hex": hexdump(data, 2048)}
    ext = entry.ext
    rows = res["rows"]
    real = rw_real_size(data) if not truncated else None
    if real is not None:
        rows.append(("Actual data", f"{human_size(real)}  ({real:,} bytes)"))
    if ext == "txd" and not truncated:
        parsed = parse_txd(data)
        if parsed:
            meta, texs = parsed
            hint = rw_game_hint(meta["libid"])
            rows.append(("RW version", rw_version_str(meta["libid"]) + (f"  (typically {hint})" if hint else "")))
            rows.append(("Textures", f"{len(texs)}" + (f"  (header says {meta['declared']})"
                                                       if meta["declared"] != len(texs) else "")))
            if texs:
                rows.append(("Largest", max(texs, key=lambda t: t.width * t.height).name
                             + f"  {max(texs, key=lambda t: t.width * t.height).width}x"
                             f"{max(texs, key=lambda t: t.width * t.height).height}"))
                plat = {8: "Direct3D 8 (GTA III / VC)", 9: "Direct3D 9 (San Andreas)"}.get(texs[0].platform,
                                                                                         f"platform {texs[0].platform}")
                rows.append(("Platform", plat))
            res["kind"], res["textures"], res["data"] = "textures", texs, data
        else:
            rows.append(("Format", "Not a valid TXD header"))
    elif ext == "dff" and not truncated:
        info = parse_dff(data)
        if info:
            hint = rw_game_hint(info["libid"])
            rows.append(("RW version", rw_version_str(info["libid"]) + (f"  (typically {hint})" if hint else "")))
            rows.append(("Frames", str(info["frames"])))
            rows.append(("Geometries", str(info["geometries"])))
            rows.append(("Atomics", str(info["atomics"])))
            rows.append(("Vertices", f"{info['vertices']:,}"))
            rows.append(("Triangles", f"{info['triangles']:,}"))
            rows.append(("Textures used", str(len(info["textures"]))))
            res["kind"], res["items"] = "names", info["textures"]
        else:
            rows.append(("Format", "Not a valid DFF header"))
    elif ext == "col" and not truncated:
        info = parse_col(data)
        if info:
            ver = {"COLL": "COL 1 (GTA III / VC)", "COL2": "COL 2 (San Andreas)", "COL3": "COL 3 (San Andreas)",
                   "COL4": "COL 4"}.get(info["magic"], info["magic"])
            rows.append(("COL version", ver))
            rows.append(("Models", str(len(info["models"]))))
            res["kind"] = "models"
            res["items"] = [f"{n}   ({human_size(sz)})" for n, m, sz in info["models"][:1000]]
        else:
            rows.append(("Format", "No COL header found"))
    elif ext == "ifp" and len(data) >= 4:
        magic = data[:4].decode("latin-1", "replace")
        rows.append(("Header", magic + {"ANPK": "  (animation pack, GTA III / VC)",
                                        "ANP3": "  (animation pack, San Andreas)"}.get(magic, "")))
    elif ext == "ipl" and len(data) >= 8:
        if data[:4] == b"bnry":
            rows.append(("Format", "Binary IPL (streamed)"))
            rows.append(("Instances", f"{struct.unpack_from('<I', data, 4)[0]:,}"))
        else:
            rows.append(("Format", "Text IPL"))
    if truncated:
        rows.append(("Note", "File is large - structured analysis skipped (hex shows the beginning)"))
    return res


def hexdump(data: bytes, limit: int = 2048) -> str:
    lines = []
    for i in range(0, min(len(data), limit), 16):
        chunk = data[i:i + 16]
        hx = " ".join(f"{b:02X}" for b in chunk)
        asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{i:08X}  {hx:<47}  {asc}")
    if len(data) > limit:
        lines.append(f"... ({len(data) - limit:,} more bytes)")
    return "\n".join(lines)


# ============================================================================
#  BACKGROUND TASKS  (every operation reports progress + can be cancelled)
# ============================================================================
class TaskContext:
    def __init__(self, emit: Callable[[int, str], None]) -> None:
        self._emit = emit
        self.cancel_event = threading.Event()
        self.total = 1
        self.done = 0
        self.label = ""
        self._t = 0.0

    def begin(self, total: float, label: str = "") -> None:
        self.total = max(1, int(total))
        self.done = 0
        self.label = label
        self._push(True)

    def add(self, n: float, label: Optional[str] = None) -> None:
        self.done += n
        if label:
            self.label = label
        self._push()

    def set_label(self, label: str) -> None:
        self.label = label
        self._push(True)

    def _push(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._t > 0.05:
            self._t = now
            self._emit(int(min(100, self.done * 100 / self.total)), self.label)

    def check(self) -> None:
        if self.cancel_event.is_set():
            raise Cancelled()


class Task(QThread):
    progress = Signal(int, str)

    def __init__(self, name: str, fn: Callable[[TaskContext], object], parent=None) -> None:
        super().__init__(parent)
        self.name = name
        self.fn = fn
        self.ctx = TaskContext(lambda p, t: self.progress.emit(p, t))
        self.result = None
        self.error: Optional[BaseException] = None
        self.tb = ""
        self.was_cancelled = False
        self.t0 = time.monotonic()

    def run(self) -> None:
        try:
            self.result = self.fn(self.ctx)
            self.progress.emit(100, "Done")
        except Cancelled:
            self.was_cancelled = True
        except BaseException as e:  # noqa
            self.error = e
            self.tb = traceback.format_exc()


# ----------------------------------------------------------------------------
#  Export
# ----------------------------------------------------------------------------
@dataclass
class ExportResult:
    ok: int = 0
    skipped: int = 0
    bytes: int = 0
    errors: list = field(default_factory=list)
    paths: list = field(default_factory=list)
    dest: Optional[Path] = None


def export_entries(arc: ImgArchive, entries: list, dest: Path, opts: dict, ctx: TaskContext) -> ExportResult:
    res = ExportResult(dest=Path(dest))
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    ctx.begin(sum(e.size for e in entries) or 1, "Exporting...")
    used: set = set()
    with open(arc.path, "rb") as f:
        for e in entries:
            ctx.check()
            folder = dest / (e.ext or "misc") if opts.get("group") else dest
            target = folder / safe_filename(e.name)
            key = str(target).lower()
            if key in used:                                  # duplicate names inside selection
                stem, suf = target.stem, target.suffix
                i = 2
                while str(folder / f"{stem}_{i}{suf}").lower() in used:
                    i += 1
                target = folder / f"{stem}_{i}{suf}"
                key = str(target).lower()
            used.add(key)
            if target.exists() and not opts.get("overwrite", True):
                res.skipped += 1
                ctx.add(e.size, e.name)
                log.debug(f"[EXPORT] skipped (exists): {target}")
                continue
            try:
                folder.mkdir(parents=True, exist_ok=True)
                f.seek(e.offset)
                if opts.get("trim"):
                    header = f.read(min(12, e.size))
                    export_size = e.size
                    if len(header) >= 12:
                        chunk_type, chunk_size, _ = struct.unpack_from("<III", header, 0)
                        real_size = 12 + chunk_size
                        if chunk_type in (RW_CLUMP, RW_TXD) and real_size <= e.size:
                            export_size = real_size
                    f.seek(e.offset)
                    written = 0
                    remaining = export_size
                    with open(target, "wb") as out:
                        while remaining > 0:
                            ctx.check()
                            buf = f.read(min(remaining, CHUNK))
                            if not buf:
                                break
                            out.write(buf)
                            written += len(buf)
                            remaining -= len(buf)
                    ctx.add(e.size, e.name)
                    res.bytes += written
                else:
                    remaining = e.size
                    with open(target, "wb") as out:
                        while remaining > 0:
                            ctx.check()
                            buf = f.read(min(remaining, CHUNK))
                            if not buf:
                                break
                            out.write(buf)
                            remaining -= len(buf)
                            res.bytes += len(buf)
                            ctx.add(len(buf), e.name)
                        if remaining > 0:
                            ctx.add(remaining)
                res.ok += 1
                res.paths.append(target)
                log.debug(f"[EXPORT] {e.name} -> {target}")
            except Cancelled:
                raise
            except Exception as ex:
                res.errors.append(f"{e.name}: {ex}")
                log.error(f"[EXPORT] failed {e.name}: {ex}")
    return res


# ----------------------------------------------------------------------------
#  Import planning
# ----------------------------------------------------------------------------
@dataclass
class PlanItem:
    name: str
    path: Path
    size: int
    action: str            # "new" | "replace"


@dataclass
class ImportPlan:
    items: list = field(default_factory=list)
    skipped: list = field(default_factory=list)       # (name, reason)

    @property
    def n_new(self) -> int:
        return sum(1 for i in self.items if i.action == "new")

    @property
    def n_replace(self) -> int:
        return sum(1 for i in self.items if i.action == "replace")


def expand_paths(paths: list) -> list:
    files: list = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files.extend(sorted(x for x in p.rglob("*") if x.is_file()))
        elif p.is_file():
            files.append(p)
    return files


def build_import_plan(arc: ImgArchive, paths: list) -> ImportPlan:
    plan = ImportPlan()
    existing = {e.lower_name for e in arc.entries}
    seen: dict = {}
    for p in expand_paths(paths):
        name = p.name
        try:
            nb = name.encode("latin-1")
        except UnicodeEncodeError:
            plan.skipped.append((name, "name contains non-ASCII characters"))
            continue
        if len(nb) > MAX_NAME:
            plan.skipped.append((name, f"name longer than {MAX_NAME} characters"))
            continue
        try:
            size = p.stat().st_size
        except OSError as ex:
            plan.skipped.append((name, str(ex)))
            continue
        if size == 0:
            plan.skipped.append((name, "empty file"))
            continue
        if arc.version == 2 and align_up(size) // SECTOR > 0xFFFF:
            plan.skipped.append((name, "too large for V2 archive (max 128 MB)"))
            continue
        key = name.lower()
        if key in seen:
            plan.skipped.append((name, "duplicate in selection - the later file is used"))
        seen[key] = PlanItem(name, p, size, "replace" if key in existing else "new")
    plan.items = list(seen.values())
    return plan


def merged_items(arc: ImgArchive, plan: ImportPlan) -> list:
    repl = {i.name.lower(): i for i in plan.items if i.action == "replace"}
    out: list = []
    for e in arc.entries:
        pi = repl.get(e.lower_name)
        if pi:
            out.append(OutItem(e.name, align_up(pi.size), None, pi.path))
        else:
            out.append(OutItem(e.name, e.size, e, None))
    for pi in plan.items:
        if pi.action == "new":
            out.append(OutItem(pi.name, align_up(pi.size), None, pi.path))
    return out


# ----------------------------------------------------------------------------
#  Modify pipeline  (backup -> rebuild -> reload)
# ----------------------------------------------------------------------------
@dataclass
class ModifyResult:
    arc: ImgArchive
    backup: Optional[Path] = None
    replaced: list = field(default_factory=list)
    added: list = field(default_factory=list)
    removed: list = field(default_factory=list)
    note: str = ""


def modify_archive(ctx: TaskContext, arc: ImgArchive, items: list, op: str,
                   backup_root: Optional[Path]) -> ModifyResult:
    """Backup original (if backup_root) then rewrite the archive with `items`."""
    res_backup = None
    b_bytes = backup_bytes_needed(arc.path, arc.dir_path) if backup_root else 0
    w_bytes = sum(i.size for i in items)
    check_disk_space(arc.path.parent, w_bytes)
    if backup_root:
        Path(backup_root).mkdir(parents=True, exist_ok=True)
        check_disk_space(Path(backup_root), b_bytes)
    ctx.begin(b_bytes + w_bytes + 1, "Preparing...")
    if backup_root:
        res_backup = make_backup(arc.path, arc.dir_path, arc.version, len(arc.entries),
                                 Path(backup_root), op, ctx)
        log.info(f"[BACKUP] {arc.name} -> {res_backup}")
    ctx.set_label(f"Writing {arc.name}...")
    write_archive(arc.path, arc.dir_path, arc.version, items, arc.path, ctx)
    new = ImgArchive.load(arc.path)
    return ModifyResult(new, res_backup)


def do_import(ctx: TaskContext, arc: ImgArchive, plan: ImportPlan, backup_root: Optional[Path]) -> ModifyResult:
    r = modify_archive(ctx, arc, merged_items(arc, plan), "import", backup_root)
    r.replaced = [i.name for i in plan.items if i.action == "replace"]
    r.added = [i.name for i in plan.items if i.action == "new"]
    return r


def do_delete(ctx: TaskContext, arc: ImgArchive, entries: list, backup_root: Optional[Path]) -> ModifyResult:
    kill = {id(e) for e in entries}
    items = [OutItem(e.name, e.size, e, None) for e in arc.entries if id(e) not in kill]
    r = modify_archive(ctx, arc, items, "delete", backup_root)
    r.removed = [e.name for e in entries]
    return r


def do_rebuild(ctx: TaskContext, arc: ImgArchive, backup_root: Optional[Path]) -> ModifyResult:
    items = [OutItem(e.name, e.size, e, None) for e in arc.entries]
    r = modify_archive(ctx, arc, items, "rebuild", backup_root)
    r.note = f"{human_size(arc.file_size)} -> {human_size(r.arc.file_size)}"
    return r


def do_rename(ctx: TaskContext, arc: ImgArchive, entry: ImgEntry, new_name: str,
              backup_root: Optional[Path]) -> ModifyResult:
    backup = None
    ctx.begin((backup_bytes_needed(arc.path, arc.dir_path) if backup_root else 0) + 1, "Renaming...")
    if backup_root:
        Path(backup_root).mkdir(parents=True, exist_ok=True)
        check_disk_space(Path(backup_root), backup_bytes_needed(arc.path, arc.dir_path))
        backup = make_backup(arc.path, arc.dir_path, arc.version, len(arc.entries), Path(backup_root), "rename", ctx)
        log.info(f"[BACKUP] {arc.name} -> {backup}")
    rename_in_place(arc, entry, new_name)
    return ModifyResult(ImgArchive.load(arc.path), backup)


def do_backup_now(ctx: TaskContext, arc: ImgArchive, backup_root: Path) -> Path:
    Path(backup_root).mkdir(parents=True, exist_ok=True)
    need = backup_bytes_needed(arc.path, arc.dir_path)
    check_disk_space(Path(backup_root), need)
    ctx.begin(need, "Backing up...")
    return make_backup(arc.path, arc.dir_path, arc.version, len(arc.entries), Path(backup_root), "manual", ctx)


def do_restore(ctx: TaskContext, info: dict, backup_root: Path) -> Path:
    folder = Path(info["folder"])
    orig = Path(info["original_path"])
    src_img = folder / info["img"]
    total = src_img.stat().st_size
    src_dir = (folder / info["dir"]) if info.get("dir") else None
    dir_orig = Path(info["dir_original_path"]) if info.get("dir_original_path") else None
    if src_dir:
        total += src_dir.stat().st_size
    pre = 0
    if orig.exists():
        pre = orig.stat().st_size + (dir_orig.stat().st_size if dir_orig and dir_orig.exists() else 0)
    check_disk_space(orig.parent, total)
    ctx.begin(total + pre + 1, "Restoring...")
    if orig.exists():                                    # safety copy of what is there now
        make_backup(orig, dir_orig if (dir_orig and dir_orig.exists()) else None,
                    info.get("version", 2), -1, backup_root, "pre-restore", ctx)
    orig.parent.mkdir(parents=True, exist_ok=True)
    tmp = orig.with_name(orig.name + ".restore.tmp")
    copy_file_progress(src_img, tmp, ctx, f"Restoring {orig.name}")
    if src_dir and dir_orig:
        tmp2 = dir_orig.with_name(dir_orig.name + ".restore.tmp")
        copy_file_progress(src_dir, tmp2, ctx, f"Restoring {dir_orig.name}")
        os.replace(tmp2, dir_orig)
    os.replace(tmp, orig)
    return orig


def do_create(ctx: TaskContext, path: Path, version: int) -> ImgArchive:
    ctx.begin(1, "Creating archive...")
    create_empty_archive(path, version)
    return ImgArchive.load(path)


def do_open(ctx: TaskContext, paths: list) -> tuple:
    out, errs = [], []
    ctx.begin(len(paths), "Opening...")
    for p in paths:
        ctx.check()
        ctx.set_label(f"Reading {Path(p).name}")
        try:
            out.append(ImgArchive.load(p))
        except Exception as e:  # noqa
            errs.append((str(p), str(e)))
        ctx.add(1)
    return out, errs


def do_export_list(ctx: TaskContext, arc: ImgArchive, entries: list, target: Path) -> int:
    ctx.begin(len(entries) + 1, "Writing list...")
    lines = []
    csv = target.suffix.lower() == ".csv"
    if csv:
        lines.append("name,type,size_bytes,offset_bytes,sector")
    for e in entries:
        ctx.check()
        lines.append(f"{e.name},{e.ext},{e.size},{e.offset},{e.offset // SECTOR}" if csv else e.name)
        ctx.add(1)
    target.write_text("\n".join(lines) + "\n", "utf-8")
    return len(entries)


# ============================================================================
#  GUI  -  theme
# ============================================================================
DR = Qt.ItemDataRole


def build_qss(check_png: str) -> str:
    qss = """
* { font-family: "Segoe UI", "Inter", "Noto Sans", "Helvetica Neue", sans-serif; font-size: 13px; color: @text; outline: 0; }
QMainWindow, QDialog { background: @bg0; }
QWidget#central { background: @bg0; }
QFrame#panel { background: @bg1; border: 1px solid @line; border-radius: 14px; }
QFrame#card { background: @bg2; border: 1px solid @line; border-radius: 12px; }
QLabel { background: transparent; }
QLabel#h1 { font-size: 16px; font-weight: 700; }
QLabel#h2 { font-size: 14px; font-weight: 600; }
QLabel#sub { color: @sub; }
QLabel#key { color: @sub; }
QLabel#panelTitle { color: @sub; font-size: 11px; font-weight: 700; letter-spacing: 1.5px; }
QLabel#overlay { background: rgba(12,14,19,0.88); border: 2px dashed @accent; border-radius: 18px; font-size: 22px; font-weight: 700; color: @text; }

QMenuBar { background: @bg0; border-bottom: 1px solid @line; padding: 3px 8px; }
QMenuBar::item { padding: 6px 12px; border-radius: 7px; background: transparent; }
QMenuBar::item:selected { background: @bg3; }
QMenu { background: @bg2; border: 1px solid @line2; border-radius: 10px; padding: 6px; }
QMenu::item { padding: 7px 30px 7px 12px; border-radius: 6px; }
QMenu::item:selected { background: @accentSoft; }
QMenu::item:disabled { color: @dim; }
QMenu::separator { height: 1px; background: @line; margin: 5px 8px; }
QMenu::icon { padding-left: 6px; }

QToolBar { background: @bg1; border: none; border-bottom: 1px solid @line; spacing: 3px; padding: 6px 10px; }
QToolBar::separator { background: @line; width: 1px; margin: 8px 7px; }
QToolButton { background: transparent; border: 1px solid transparent; border-radius: 10px; padding: 6px 9px; color: @text; font-size: 12px; font-weight: 600; }
QToolButton:hover { background: @bg3; border-color: @line2; }
QToolButton:pressed { background: @accentSoft; border-color: @accent; }
QToolButton:disabled { color: @dim; }
QToolButton#flat { padding: 4px 6px; border-radius: 8px; }

QTableView { background: @bg1; alternate-background-color: @bg1b; border: none; border-radius: 10px; gridline-color: transparent; selection-background-color: @accentSel; selection-color: @text; }
QTableView::item { padding: 3px 8px; border: none; }
QTableView::item:selected { background: @accentSel; color: @text; }
QTableView::item:hover { background: @bg3; }
QHeaderView { background: @bg1; border: none; }
QHeaderView::section { background: @bg1; color: @sub; border: none; border-bottom: 1px solid @line; padding: 9px 10px; font-weight: 700; font-size: 11px; }
QHeaderView::section:hover { color: @text; }
QTableCornerButton::section { background: @bg1; border: none; }

QTreeWidget { background: transparent; border: none; selection-background-color: transparent; }
QTreeView::branch { background: transparent; }
QTreeWidget::item { padding: 5px 4px; border-radius: 8px; margin: 1px 2px; }
QTreeWidget::item:hover { background: @bg3; }
QTreeWidget::item:selected { background: @accentSoft; color: @text; }

QListWidget { background: @bg0; border: 1px solid @line; border-radius: 10px; padding: 4px; }
QListWidget::item { padding: 6px 8px; border-radius: 7px; }
QListWidget::item:hover { background: @bg3; }
QListWidget::item:selected { background: @accentSoft; color: @text; }

QLineEdit, QComboBox, QSpinBox { background: @bg2; border: 1px solid @line2; border-radius: 10px; padding: 7px 11px; selection-background-color: @accent; }
QLineEdit:focus, QComboBox:focus { border-color: @accent; }
QLineEdit:disabled { color: @dim; }
QComboBox::drop-down { border: none; width: 26px; }
QComboBox QAbstractItemView { background: @bg2; border: 1px solid @line2; border-radius: 8px; selection-background-color: @accentSoft; padding: 4px; outline: 0; }

QPushButton { background: @bg3; border: 1px solid @line2; border-radius: 10px; padding: 8px 16px; font-weight: 600; }
QPushButton:hover { border-color: @accent; }
QPushButton:pressed { background: @accentSoft; }
QPushButton:disabled { color: @dim; border-color: @line; }
QPushButton[primary="true"] { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 @accent, stop:1 @accent2); border: none; color: white; }
QPushButton[primary="true"]:hover { background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #8e9dff, stop:1 #c084ff); }
QPushButton[danger="true"] { color: @err; }
QPushButton[danger="true"]:hover { border-color: @err; }
QPushButton#small { padding: 5px 12px; border-radius: 8px; font-size: 12px; }

QProgressBar { background: @bg2; border: 1px solid @line; border-radius: 9px; text-align: center; min-height: 18px; max-height: 18px; color: @text; font-size: 11px; font-weight: 700; }
QProgressBar::chunk { border-radius: 8px; background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 @accent, stop:1 @accent2); }

QScrollBar:vertical { background: transparent; width: 11px; margin: 2px; }
QScrollBar::handle:vertical { background: @line2; border-radius: 4px; min-height: 32px; }
QScrollBar::handle:vertical:hover { background: @dim; }
QScrollBar:horizontal { background: transparent; height: 11px; margin: 2px; }
QScrollBar::handle:horizontal { background: @line2; border-radius: 4px; min-width: 32px; }
QScrollBar::handle:horizontal:hover { background: @dim; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QScrollArea { border: none; background: transparent; }
QScrollArea > QWidget > QWidget { background: transparent; }

QSplitter::handle { background: transparent; }
QSplitter::handle:horizontal { width: 10px; }
QSplitter::handle:vertical { height: 10px; }

QTabWidget::pane { border: none; top: 0; }
QTabBar { background: transparent; }
QTabBar::tab { background: transparent; color: @sub; padding: 8px 14px; border-bottom: 2px solid transparent; font-weight: 700; }
QTabBar::tab:selected { color: @text; border-bottom: 2px solid @accent; }
QTabBar::tab:hover { color: @text; }

QPlainTextEdit, QTextEdit { background: @bg0; border: 1px solid @line; border-radius: 10px; font-family: "Cascadia Mono", Consolas, "DejaVu Sans Mono", monospace; font-size: 12px; padding: 6px; selection-background-color: @accent; }

QStatusBar { background: @bg1; border-top: 1px solid @line; }
QStatusBar::item { border: none; }
QToolTip { background: @bg2; color: @text; border: 1px solid @line2; padding: 6px 9px; border-radius: 6px; }

QCheckBox { spacing: 9px; }
QCheckBox::indicator { width: 17px; height: 17px; border-radius: 5px; border: 1px solid @line2; background: @bg2; }
QCheckBox::indicator:hover { border-color: @accent; }
QCheckBox::indicator:checked { background: @accent; border-color: @accent; image: url(@check); }

QMessageBox { background: @bg0; }
QMessageBox QLabel { color: @text; }
QDialogButtonBox QPushButton { min-width: 80px; }
"""
    for k in sorted(C, key=len, reverse=True):
        qss = qss.replace("@" + k, C[k])
    return qss.replace("@check", check_png)


def apply_theme(app: QApplication, check_png: str) -> None:
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor(C["bg0"]))
    pal.setColor(QPalette.ColorRole.WindowText, QColor(C["text"]))
    pal.setColor(QPalette.ColorRole.Base, QColor(C["bg1"]))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor(C["bg1b"]))
    pal.setColor(QPalette.ColorRole.Text, QColor(C["text"]))
    pal.setColor(QPalette.ColorRole.Button, QColor(C["bg3"]))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor(C["text"]))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor(C["bg2"]))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor(C["text"]))
    pal.setColor(QPalette.ColorRole.Highlight, QColor(C["accent"]))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.PlaceholderText, QColor(C["dim"]))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText, QPalette.ColorRole.WindowText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, QColor(C["dim"]))
    app.setPalette(pal)
    app.setStyleSheet(build_qss(check_png))


def enable_dark_titlebar(widget: QWidget) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = int(widget.winId())
        val = ctypes.c_int(1)
        for attr in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
    except Exception:
        pass


# ============================================================================
#  Table model / proxy / view
# ============================================================================
class EntryModel(QAbstractTableModel):
    HEAD = ["Name", "Type", "Size", "Offset", "Status"]

    def __init__(self) -> None:
        super().__init__()
        self.arc: Optional[ImgArchive] = None
        self.entries: list = []

    def set_archive(self, arc: Optional[ImgArchive]) -> None:
        self.beginResetModel()
        self.arc = arc
        self.entries = arc.entries if arc else []
        self.endResetModel()

    def refresh(self) -> None:
        if self.entries:
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.entries) - 1, 4))

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else 5

    def headerData(self, section, orientation, role=DR.DisplayRole):
        if orientation == Qt.Orientation.Horizontal:
            if role == DR.DisplayRole:
                return self.HEAD[section]
            if role == DR.TextAlignmentRole:
                al = Qt.AlignmentFlag.AlignRight if section in (2, 3) else Qt.AlignmentFlag.AlignLeft
                return int(al | Qt.AlignmentFlag.AlignVCenter)
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled

    def mark_of(self, e: ImgEntry) -> str:
        return self.arc.marks.get(e.lower_name, "") if self.arc else ""

    def status_text(self, e: ImgEntry) -> str:
        parts = []
        m = self.mark_of(e)
        if m == "replaced":
            parts.append("Replaced")
        elif m == "new":
            parts.append("New")
        if e.broken:
            parts.append("Corrupt")
        if self.arc and self.arc.is_duplicate(e):
            parts.append("Duplicate")
        return " | ".join(parts)

    def data(self, index, role=DR.DisplayRole):
        if not index.isValid():
            return None
        e = self.entries[index.row()]
        c = index.column()
        if role == DR.DisplayRole:
            if c == 0:
                return e.name
            if c == 1:
                return e.ext.upper() or "-"
            if c == 2:
                return human_size(e.size)
            if c == 3:
                return f"0x{e.offset:X}"
            return self.status_text(e)
        if role == DR.DecorationRole and c == 0:
            return type_icon(e.ext)
        if role == DR.UserRole:
            if c == 0:
                return e.lower_name
            if c == 1:
                return e.ext
            if c == 2:
                return e.size
            if c == 3:
                return e.offset
            return self.status_text(e)
        if role == DR.TextAlignmentRole:
            alignment = Qt.AlignmentFlag.AlignRight if c in (2, 3) else Qt.AlignmentFlag.AlignLeft
            return int(alignment | Qt.AlignmentFlag.AlignVCenter)
        if role == DR.BackgroundRole or role == DR.ForegroundRole:
            mark = self.mark_of(e)
            if role == DR.BackgroundRole and mark:
                return QBrush(QColor(C["warnBg"] if mark == "replaced" else C["okBg"]))
            if role == DR.ForegroundRole:
                if mark == "replaced":
                    return QBrush(QColor(C["warn"]))
                if mark == "new":
                    return QBrush(QColor(C["ok"]))
                if e.broken:
                    return QBrush(QColor(C["err"]))
                if c in (2, 3, 4):
                    return QBrush(QColor(C["sub"]))
        if role == DR.ToolTipRole and c == 0:
            return f"{e.name}\n{type_desc(e.ext)}\n{human_size(e.size)}  @ 0x{e.offset:X}"
        return None


class EntryProxy(QSortFilterProxyModel):
    def __init__(self) -> None:
        super().__init__()
        self.text = ""
        self.ext: Optional[str] = None
        self.setSortRole(DR.UserRole)
        self.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

    def set_text(self, t: str) -> None:
        value = t.strip().lower()

        if value == self.text:
            return

        if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
            self.beginFilterChange()
            self.text = value
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self.text = value
            self.invalidateFilter()


    def set_ext(self, ext: Optional[str]) -> None:
        if ext == self.ext:
            return

        if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
            self.beginFilterChange()
            self.ext = ext
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self.ext = ext
            self.invalidateFilter()

    def filterAcceptsRow(self, row: int, parent) -> bool:
        m: EntryModel = self.sourceModel()
        if row >= len(m.entries):
            return False
        e = m.entries[row]
        if self.ext is not None:
            if self.ext == MARKED:
                if e.lower_name not in (m.arc.marks if m.arc else {}):
                    return False
            elif e.ext != self.ext:
                return False
        return not self.text or self.text in e.lower_name


class EntryTable(QTableView):
    """Table with custom drag-OUT (extracts to a temp folder, then drags real files)."""

    def __init__(self) -> None:
        super().__init__()
        self.drag_provider: Optional[Callable[[], list]] = None
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragOnly)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setIconSize(QSize(22, 22))
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(32)
        self.horizontalHeader().setHighlightSections(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)

    def startDrag(self, supportedActions) -> None:
        if not self.drag_provider:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            urls = self.drag_provider()
        finally:
            QApplication.restoreOverrideCursor()
        if not urls:
            return
        mime = QMimeData()
        mime.setUrls(urls)
        drag = QDrag(self)
        drag.setMimeData(mime)
        pm = self._drag_pixmap(len(urls))
        drag.setPixmap(pm)
        drag.setHotSpot(QPoint(14, pm.height() // 2))
        drag.exec(Qt.DropAction.CopyAction)

    @staticmethod
    def _drag_pixmap(n: int) -> QPixmap:
        text = f"{n} file" + ("s" if n != 1 else "")
        f = QFont()
        f.setBold(True)
        f.setPixelSize(13)
        w = max(90, len(text) * 8 + 44)
        pm = QPixmap(w * 2, 36 * 2)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(2, 2)
        grad_col = QColor(C["accent"])
        p.setBrush(QColor(grad_col.red(), grad_col.green(), grad_col.blue(), 235))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(QRectF(1, 1, w - 2, 34), 12, 12)
        p.drawPixmap(10, 8, svg_pixmap("download", "#ffffff", 20))
        p.setPen(QColor("white"))
        p.setFont(f)
        p.drawText(QRectF(34, 0, w - 38, 36), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        p.end()
        pm.setDevicePixelRatio(2)
        return pm


class ArchiveTree(QTreeWidget):
    """Left explorer tree.  Accepts external file drops (import into the node's archive)."""
    filesDropped = Signal(list, str)          # paths, archive key ("" = none)

    def __init__(self) -> None:
        super().__init__()
        self.setHeaderHidden(True)
        self.setIndentation(14)
        self.setIconSize(QSize(20, 20))
        self.setAcceptDrops(True)
        self.setExpandsOnDoubleClick(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._hover: Optional[QTreeWidgetItem] = None
        self.internal_prefix: Optional[str] = None

    def _is_internal(self, e) -> bool:
        if not self.internal_prefix:
            return False
        return any(u.toLocalFile().startswith(self.internal_prefix) for u in e.mimeData().urls())

    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls() and not self._is_internal(e):
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragMoveEvent(self, e) -> None:
        if not e.mimeData().hasUrls() or self._is_internal(e):
            e.ignore()
            return
        item = self.itemAt(e.position().toPoint())
        if item is not self._hover:
            self._hover = item
            if item:
                self.scrollToItem(item)
            self.viewport().update()
        e.acceptProposedAction()

    def dragLeaveEvent(self, e) -> None:
        self._hover = None
        self.viewport().update()

    def dropEvent(self, e) -> None:
        item = self.itemAt(e.position().toPoint())
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        key = ""
        if item is not None:
            top = item if item.parent() is None else item.parent()
            key = top.data(0, DR.UserRole) or ""
        self._hover = None
        e.acceptProposedAction()
        if paths:
            self.filesDropped.emit(paths, key)

    def paintEvent(self, e) -> None:
        super().paintEvent(e)
        if self._hover is not None:
            p = QPainter(self.viewport())
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            r = self.visualItemRect(self._hover).adjusted(2, 1, -2, -1)
            p.setPen(QPen(QColor(C["accent"]), 2, Qt.PenStyle.DashLine))
            p.setBrush(QColor(C["accentSoft"]))
            p.drawRoundedRect(QRectF(r), 8, 8)
            p.end()


# ============================================================================
#  Image preview (checkerboard)
# ============================================================================
class ImagePreview(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setMinimumHeight(190)
        self.img: Optional[QImage] = None
        self.msg = "No preview"
        self._tile = QPixmap(20, 20)
        t = QPainter(self._tile)
        t.fillRect(0, 0, 20, 20, QColor("#1d2230"))
        t.fillRect(0, 0, 10, 10, QColor("#262c3d"))
        t.fillRect(10, 10, 10, 10, QColor("#262c3d"))
        t.end()

    def set_image(self, img: Optional[QImage], msg: str = "") -> None:
        self.img = img
        self.msg = msg
        self.update()

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 10, 10)
        p.setClipPath(path)
        p.drawTiledPixmap(self.rect(), self._tile)
        if self.img is not None and not self.img.isNull():
            iw, ih = self.img.width(), self.img.height()
            m = 10
            scale = min((self.width() - 2 * m) / iw, (self.height() - 2 * m) / ih)
            scale = min(scale, 8.0)
            tw, th = iw * scale, ih * scale
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, scale < 1.0)
            p.drawImage(QRectF((self.width() - tw) / 2, (self.height() - th) / 2, tw, th), self.img)
        else:
            p.setPen(QColor(C["dim"]))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.msg)
        p.setClipping(False)
        p.setPen(QPen(QColor(C["line2"]), 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
        p.end()


# ============================================================================
#  Details panel
# ============================================================================
class _AnalysisSignals(QObject):
    done = Signal(int, object)
    preview = Signal(int, int, object)


class _AnalysisJob(QRunnable):
    def __init__(self, token: int, path: Path, entry: ImgEntry, sig: _AnalysisSignals) -> None:
        super().__init__()
        self.token, self.path, self.entry, self.sig = token, path, entry, sig

    def run(self) -> None:
        limit = 48 * 1024 * 1024
        try:
            with open(self.path, "rb") as f:
                f.seek(self.entry.offset)
                truncated = self.entry.size > limit
                if truncated:
                    # Large entries are never structurally parsed; only the first
                    # 2 KiB are used for the Hex tab and simple header labels.
                    available = min(self.entry.size,
                                    max(0, os.fstat(f.fileno()).st_size - self.entry.offset))
                    displayed_len = min(limit, available)
                    data = f.read(min(2048, displayed_len))
                else:
                    displayed_len = self.entry.size
                    data = f.read(self.entry.size)
            res = analyze_entry(self.entry, data, truncated)
            if truncated and displayed_len > len(data):
                # Preserve the old Hex-tab truncation message without reading
                # the remaining ~48 MiB just to count bytes.
                res["hex"] += f"\n... ({displayed_len - len(data):,} more bytes)"
        except Exception as ex:  # noqa
            res = {"error": str(ex), "rows": [("Error", str(ex))], "kind": "", "items": [],
                   "textures": [], "data": None, "hex": ""}
        self.sig.done.emit(self.token, res)


class _PreviewJob(QRunnable):
    def __init__(self, token: int, idx: int, data: bytes, tex: TexInfo, sig: _AnalysisSignals) -> None:
        super().__init__()
        self.token, self.idx, self.data, self.tex, self.sig = token, idx, data, tex, sig

    def run(self) -> None:
        try:
            out = decode_texture(self.data, self.tex)
        except Exception:
            out = None
        self.sig.preview.emit(self.token, self.idx, out)


class DetailsPanel(QFrame):
    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("panel")
        self.sig = _AnalysisSignals()
        self.sig.done.connect(self._on_analysis)
        self.sig.preview.connect(self._on_preview)
        self._token = 0
        self._res: Optional[dict] = None
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, min(4, os.cpu_count() or 2)))
        self._pool.setExpiryTimeout(30000)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(10)
        t = QLabel("DETAILS")
        t.setObjectName("panelTitle")
        lay.addWidget(t)

        head = QHBoxLayout()
        head.setSpacing(12)
        self.badge = QLabel()
        self.badge.setFixedSize(46, 46)
        head.addWidget(self.badge)
        vb = QVBoxLayout()
        vb.setSpacing(2)
        self.name_lbl = QLabel("-")
        self.name_lbl.setObjectName("h1")
        self.name_lbl.setWordWrap(True)
        self.name_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.sub_lbl = QLabel("")
        self.sub_lbl.setObjectName("sub")
        self.sub_lbl.setWordWrap(True)
        vb.addWidget(self.name_lbl)
        vb.addWidget(self.sub_lbl)
        head.addLayout(vb, 1)
        lay.addLayout(head)

        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)

        self.info_host = QWidget()
        self.form = QFormLayout(self.info_host)
        self.form.setContentsMargins(2, 6, 6, 6)
        self.form.setHorizontalSpacing(14)
        self.form.setVerticalSpacing(8)
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setFrameShape(QFrame.Shape.NoFrame)
        sc.setWidget(self.info_host)
        self.tabs.addTab(sc, "Info")

        cont = QWidget()
        cl = QVBoxLayout(cont)
        cl.setContentsMargins(0, 8, 0, 0)
        cl.setSpacing(8)
        self.preview = ImagePreview()
        self.cap = QLabel("")
        self.cap.setObjectName("sub")
        self.cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cont_title = QLabel("")
        self.cont_title.setObjectName("panelTitle")
        self.list = QListWidget()
        self.list.setIconSize(QSize(18, 18))
        self.list.currentRowChanged.connect(self._on_row)
        cl.addWidget(self.preview)
        cl.addWidget(self.cap)
        cl.addWidget(self.cont_title)
        cl.addWidget(self.list, 1)
        self.tabs.addTab(cont, "Contents")

        self.hex = QPlainTextEdit()
        self.hex.setReadOnly(True)
        self.hex.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.tabs.addTab(self.hex, "Hex")
        self.show_empty()

    # -- helpers ------------------------------------------------------------
    def _clear(self) -> None:
        while self.form.rowCount():
            self.form.removeRow(0)

    def _section(self, text: str) -> None:
        l = QLabel(text.upper())
        l.setObjectName("panelTitle")
        l.setContentsMargins(0, 8, 0, 0)
        self.form.addRow(l)

    def _row(self, k: str, v, color: str = "", rich: bool = False, path: bool = False) -> None:
        kl = QLabel(k)
        kl.setObjectName("key")
        s = str(v)
        if path:
            s = s.replace("\\", "\\\u200b").replace("/", "/\u200b")
        vl = QLabel(s)
        if rich:
            vl.setTextFormat(Qt.TextFormat.RichText)
        vl.setWordWrap(True)
        vl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        if color:
            vl.setStyleSheet(f"color:{color}; font-weight:600;")
        self.form.addRow(kl, vl)

    def _reset_contents(self) -> None:
        self._res = None
        self.list.clear()
        self.list.hide()
        self.preview.show()
        self.preview.set_image(None, "Select a single file\nto see its contents")
        self.cap.setText("")
        self.cont_title.setText("")
        self.hex.setPlainText("")

    def _set_header(self, ext: Optional[str], icon_name: str, title: str, sub: str) -> None:
        if ext is not None:
            self.badge.setPixmap(type_pixmap(ext, 46))
        else:
            self.badge.setPixmap(svg_pixmap(icon_name, C["accent"], 36))
            self.badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.name_lbl.setText(title)
        self.sub_lbl.setText(sub)

    # -- states -------------------------------------------------------------
    def show_empty(self, msg: str = "Open an IMG archive to begin") -> None:
        self._token += 1
        self._pool.clear()
        self._clear()
        self._reset_contents()
        self._set_header(None, "inbox", "No selection", msg)
        self.preview.set_image(None, "No preview")

    def show_archive(self, arc: ImgArchive) -> None:
        self._token += 1
        self._pool.clear()
        self._clear()
        self._reset_contents()
        self._set_header(None, "archive", arc.name, f"{len(arc.entries):,} files  -  {human_size(arc.file_size)}")
        self._section("Archive")
        self._row("File", arc.path.name)
        self._row("Folder", str(arc.path.parent), path=True)
        self._row("Format", arc.version_label)
        if arc.dir_path:
            self._row("Directory", arc.dir_path.name)
        self._row("Entries", f"{len(arc.entries):,}")
        self._row("Archive size", f"{human_size(arc.file_size)}  ({arc.file_size:,} bytes)")
        self._row("Data size", human_size(arc.data_bytes))
        if arc.version == 2:
            self._row("Header", human_size(arc.header_size))
        wasted = arc.wasted_bytes
        self._row("Unused space", human_size(wasted), color=C["warn"] if wasted > SECTOR * 4 else "")
        self._row("Modified", datetime.fromtimestamp(arc.mtime).strftime("%Y-%m-%d  %H:%M:%S"))
        if arc.dup_count:
            self._row("Duplicates", f"{arc.dup_count} name(s) appear more than once", color=C["warn"])
        n_rep = sum(1 for v in arc.marks.values() if v == "replaced")
        n_new = sum(1 for v in arc.marks.values() if v == "new")
        if n_rep or n_new:
            self._section("This session")
            if n_rep:
                self._row("Replaced", f"{n_rep} item(s)", color=C["warn"])
            if n_new:
                self._row("Added", f"{n_new} item(s)", color=C["ok"])
        self._section("Contents by type")
        lines = []
        for ext, cnt in arc.type_counts.most_common():
            lines.append(f"<span style='color:{type_color(ext)}'>&#9632;</span>&nbsp;<b>{(ext or '-').upper()}</b>"
                         f"&nbsp;&nbsp;{cnt:,} &middot; <span style='color:{C['sub']}'>{human_size(arc.type_bytes[ext])}</span>")
        self._row("", "<br>".join(lines), rich=True)
        self.cont_title.setText("")
        self.hex.setPlainText("")

    def show_multi(self, arc: ImgArchive, ents: list) -> None:
        self._token += 1
        self._pool.clear()
        self._clear()
        self._reset_contents()
        total = sum(e.size for e in ents)
        self._set_header(None, "layers", f"{len(ents):,} items selected", f"{human_size(total)} total")
        self._section("Selection")
        self._row("Items", f"{len(ents):,}")
        self._row("Total size", f"{human_size(total)}  ({total:,} bytes)")
        big = max(ents, key=lambda e: e.size)
        self._row("Largest", f"{big.name}  ({human_size(big.size)})")
        cnt: Counter = Counter(e.ext for e in ents)
        sizes: Counter = Counter()
        for e in ents:
            sizes[e.ext] += e.size
        lines = [f"<span style='color:{type_color(x)}'>&#9632;</span>&nbsp;<b>{(x or '-').upper()}</b>&nbsp;&nbsp;{c:,}"
                 f" &middot; <span style='color:{C['sub']}'>{human_size(sizes[x])}</span>" for x, c in cnt.most_common()]
        self._row("By type", "<br>".join(lines), rich=True)
        marked = sum(1 for e in ents if e.lower_name in arc.marks)
        if marked:
            self._row("Modified", f"{marked} item(s) changed this session", color=C["warn"])
        names = ", ".join(e.name for e in ents[:8]) + (" ..." if len(ents) > 8 else "")
        self._row("Names", names)
        self.hex.setPlainText("")

    def show_entry(self, arc: ImgArchive, e: ImgEntry) -> None:
        self._token += 1
        self._clear()
        self._reset_contents()
        self._set_header(e.ext, "", e.name, type_desc(e.ext))
        self._section("File")
        self._row("Name", e.name)
        self._row("Type", type_desc(e.ext))
        self._row("Stored size", f"{human_size(e.size)}  ({e.size:,} bytes)")
        self._row("Offset", f"0x{e.offset:X}  ({e.offset:,})")
        self._row("Sector", f"{e.offset // SECTOR:,}  (x {e.size // SECTOR} sectors)")
        self._row("Index", f"#{e.index}")
        self._row("Archive", arc.name)
        mark = arc.marks.get(e.lower_name)
        if mark == "replaced":
            self._row("Status", "Replaced (this session)", color=C["warn"])
        elif mark == "new":
            self._row("Status", "Newly added (this session)", color=C["ok"])
        if arc.is_duplicate(e):
            self._row("Warning", "Duplicate name inside this archive", color=C["warn"])
        if e.broken:
            self._row("Warning", "Entry points beyond end of file (corrupt)", color=C["err"])
        self._section("Analysis")
        self._row("", "Reading...")
        self.cont_title.setText("")
        self._pool.clear()
        self._pool.start(_AnalysisJob(self._token, arc.path, e, self.sig))

    # -- async results ------------------------------------------------------
    def _on_analysis(self, token: int, res: dict) -> None:
        if token != self._token:
            return
        n = self.form.rowCount()
        self.form.removeRow(n - 1)                 # "Reading..."
        for k, v in res.get("rows", []):
            self._row(k, v)
        if not res.get("rows"):
            self._row("", "No extra information for this type")
        self._res = res
        self.hex.setPlainText(res.get("hex", ""))
        kind = res.get("kind")
        self.list.clear()
        self.list.setVisible(kind in ("textures", "names", "models"))
        self.preview.setVisible(kind not in ("names", "models"))
        self.cap.setVisible(kind not in ("names", "models"))
        if kind == "textures":
            self.cont_title.setText(f"TEXTURES ({len(res['textures'])})")
            for t in res["textures"]:
                it = QListWidgetItem(icon("image", C["accent2"], 18),
                                     f"{t.name}\n{t.width}x{t.height}  -  {t.fmt}  -  {t.mips} mip" + ("s" if t.mips != 1 else ""))
                self.list.addItem(it)
            if res["textures"]:
                self.list.setCurrentRow(0)
        elif kind == "names":
            self.cont_title.setText(f"TEXTURES USED BY THIS MODEL ({len(res['items'])})")
            for s in res["items"]:
                self.list.addItem(QListWidgetItem(icon("image", C["accent2"], 18), s))
        elif kind == "models":
            self.cont_title.setText(f"COLLISION MODELS ({len(res['items'])})")
            for s in res["items"]:
                self.list.addItem(QListWidgetItem(icon("package", C["warn"], 18), s))
        else:
            self.cont_title.setText("")
            self.preview.set_image(None, "No structured contents for this file type")

    def _on_row(self, row: int) -> None:
        res = self._res
        if not res or res.get("kind") != "textures" or row < 0 or row >= len(res["textures"]):
            return
        t: TexInfo = res["textures"][row]
        self.cap.setText(f"{t.name}  -  {t.width}x{t.height}  -  {t.fmt}")
        if not t.previewable:
            self.preview.set_image(None, f"Preview not supported\n({t.fmt}, platform {t.platform})")
            return
        self.preview.set_image(None, "Decoding...")
        self._pool.clear()
        self._pool.start(_PreviewJob(self._token, row, res["data"], t, self.sig))

    def _on_preview(self, token: int, idx: int, out) -> None:
        if token != self._token or idx != self.list.currentRow():
            return
        if out is None:
            self.preview.set_image(None, "Could not decode this texture")
            return
        w, h, buf = out
        img = QImage(buf, w, h, w * 4, QImage.Format.Format_ARGB32).copy()
        self.preview.set_image(img)


# ============================================================================
#  Drop box
# ============================================================================
class DropZone(QFrame):
    filesDropped = Signal(list)
    clicked = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(100)
        self.hover = False
        self.target = ""
        self.internal_prefix: Optional[str] = None

    def set_target(self, name: str) -> None:
        self.target = name
        self.update()

    def _internal(self, e) -> bool:
        return bool(self.internal_prefix) and any(
            u.toLocalFile().startswith(self.internal_prefix) for u in e.mimeData().urls())

    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls() and not self._internal(e):
            self.hover = True
            self.update()
            e.acceptProposedAction()
        else:
            e.ignore()

    def dragLeaveEvent(self, e) -> None:
        self.hover = False
        self.update()

    def dropEvent(self, e) -> None:
        self.hover = False
        self.update()
        paths = [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]
        e.acceptProposedAction()
        if paths:
            self.filesDropped.emit(paths)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()

    def enterEvent(self, e) -> None:
        self.hover = True
        self.update()

    def leaveEvent(self, e) -> None:
        self.hover = False
        self.update()

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        col = QColor(C["accent"] if self.hover else C["line2"])
        p.setBrush(QColor(C["accentSoft"]) if self.hover else QColor(C["bg0"]))
        pen = QPen(col, 2, Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.drawRoundedRect(r, 14, 14)
        ic = svg_pixmap("inbox", C["accent"] if self.hover else C["sub"], 30)
        p.drawPixmap(int(r.center().x() - 15), int(r.top() + 12), ic)
        f = self.font()
        f.setBold(True)
        f.setPixelSize(14)
        p.setFont(f)
        p.setPen(QColor(C["text"]))
        p.drawText(QRectF(r.left(), r.top() + 46, r.width(), 22), Qt.AlignmentFlag.AlignCenter,
                   "Drop files here to import")
        f.setBold(False)
        f.setPixelSize(12)
        p.setFont(f)
        p.setPen(QColor(C["sub"]))
        tgt = self.target or "(no archive open)"
        p.drawText(QRectF(r.left() + 8, r.top() + 68, r.width() - 16, 20), Qt.AlignmentFlag.AlignCenter,
                   f"into  {tgt}  -  click to browse")
        p.end()


class DropBox(QFrame):
    filesDropped = Signal(list, str)           # paths, archive key
    browse = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("panel")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        top = QHBoxLayout()
        t = QLabel("DROP BOX  -  IMPORT")
        t.setObjectName("panelTitle")
        top.addWidget(t)
        top.addStretch(1)
        lay.addLayout(top)
        row = QHBoxLayout()
        lb = QLabel("Target IMG")
        lb.setObjectName("sub")
        self.combo = QComboBox()
        self.combo.setMinimumWidth(180)
        row.addWidget(lb)
        row.addWidget(self.combo, 1)
        lay.addLayout(row)
        self.zone = DropZone()
        lay.addWidget(self.zone, 1)
        self.note = QLabel("Same names are replaced  -  IMG is backed up first")
        self.note.setObjectName("sub")
        self.note.setWordWrap(True)
        lay.addWidget(self.note)
        self.zone.filesDropped.connect(lambda paths: self.filesDropped.emit(paths, self.current_key()))
        self.zone.clicked.connect(lambda: self.browse.emit(self.current_key()))
        self.combo.currentIndexChanged.connect(lambda _: self.zone.set_target(self.combo.currentText()))

    def current_key(self) -> str:
        return self.combo.currentData() or ""

    def set_archives(self, arcs: list, active: Optional[ImgArchive]) -> None:
        self.combo.blockSignals(True)
        self.combo.clear()
        for a in arcs:
            self.combo.addItem(a.name, str(a.path))
        if active is not None:
            i = self.combo.findData(str(active.path))
            if i >= 0:
                self.combo.setCurrentIndex(i)
        self.combo.blockSignals(False)
        self.zone.set_target(self.combo.currentText())


# ============================================================================
#  Log panel
# ============================================================================
class LogPanel(QFrame):
    def __init__(self, bridge: LogBridge) -> None:
        super().__init__()
        self.setObjectName("panel")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)
        top = QHBoxLayout()
        t = QLabel("ACTIVITY LOG")
        t.setObjectName("panelTitle")
        top.addWidget(t)
        top.addStretch(1)
        b1 = QPushButton("Open log file")
        b1.setObjectName("small")
        b1.clicked.connect(self._open_file)
        b2 = QPushButton("Clear")
        b2.setObjectName("small")
        top.addWidget(b1)
        top.addWidget(b2)
        lay.addLayout(top)
        self.edit = QPlainTextEdit()
        self.edit.setReadOnly(True)
        self.edit.setMaximumBlockCount(4000)
        lay.addWidget(self.edit, 1)
        b2.clicked.connect(self.edit.clear)
        bridge.message.connect(self.append)

    def _open_file(self) -> None:
        if LOG_FILE and LOG_FILE.exists():
            open_in_explorer(LOG_FILE)

    def append(self, level: int, text: str) -> None:
        ts, _, msg = text.partition("|")
        col = C["text"]
        if level >= logging.ERROR:
            col = C["err"]
        elif level >= logging.WARNING:
            col = C["warn"]
        tag = ""
        if msg.startswith("["):
            end = msg.find("]")
            if end > 0:
                tag, msg = msg[:end + 1], msg[end + 1:]
        h = (f'<span style="color:{C["dim"]}">{ts}</span>&nbsp;&nbsp;'
             f'<span style="color:{C["accent"]};font-weight:700">{html.escape(tag)}</span>'
             f'<span style="color:{col}">{html.escape(msg)}</span>')
        self.edit.appendHtml(h)


# ============================================================================
#  Dialogs
# ============================================================================
class SettingsDialog(QDialog):
    def __init__(self, settings: Settings, parent=None) -> None:
        super().__init__(parent)
        self.s = settings
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(12)
        h = QLabel("Settings")
        h.setObjectName("h1")
        lay.addWidget(h)

        lay.addWidget(self._title("BACKUP"))
        row = QHBoxLayout()
        self.backup_edit = QLineEdit(str(settings["backup_dir"]))
        b = QPushButton("Browse...")
        b.clicked.connect(self._pick)
        o = QPushButton("Open")
        o.clicked.connect(lambda: (Path(self.backup_edit.text()).mkdir(parents=True, exist_ok=True),
                                   open_in_explorer(Path(self.backup_edit.text()))))
        row.addWidget(self.backup_edit, 1)
        row.addWidget(b)
        row.addWidget(o)
        lay.addLayout(row)
        self.c_backup = QCheckBox("Create a full IMG backup before every modification (import / delete / rename / rebuild)")
        self.c_backup.setChecked(bool(settings["auto_backup"]))
        self.c_confirm = QCheckBox("Ask for confirmation before Delete / Rebuild")
        self.c_confirm.setChecked(bool(settings["confirm_destructive"]))
        lay.addWidget(self.c_backup)
        lay.addWidget(self.c_confirm)

        lay.addWidget(self._title("EXPORT"))
        self.c_over = QCheckBox("Overwrite existing files when exporting")
        self.c_over.setChecked(bool(settings["overwrite_export"]))
        self.c_group = QCheckBox("Group exported files into sub-folders by type (dff / txd / col ...)")
        self.c_group.setChecked(bool(settings["group_by_type"]))
        self.c_trim = QCheckBox("Trim sector padding of DFF / TXD files on export (exact original size)")
        self.c_trim.setChecked(bool(settings["trim_rw_padding"]))
        for c in (self.c_over, self.c_group, self.c_trim):
            lay.addWidget(c)

        lay.addWidget(self._title("LOG"))
        r2 = QHBoxLayout()
        lbl = QLabel(str(LOG_DIR))
        lbl.setObjectName("sub")
        lbl.setWordWrap(True)
        ob = QPushButton("Open log folder")
        ob.clicked.connect(lambda: (LOG_DIR.mkdir(parents=True, exist_ok=True), open_in_explorer(LOG_DIR)))
        r2.addWidget(lbl, 1)
        r2.addWidget(ob)
        lay.addLayout(r2)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Save).setProperty("primary", True)
        bb.accepted.connect(self._save)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    @staticmethod
    def _title(t: str) -> QLabel:
        l = QLabel(t)
        l.setObjectName("panelTitle")
        l.setContentsMargins(0, 6, 0, 0)
        return l

    def _pick(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Backup folder", self.backup_edit.text())
        if d:
            self.backup_edit.setText(d)

    def _save(self) -> None:
        s = self.s
        s["backup_dir"] = self.backup_edit.text().strip() or str(DEFAULT_BACKUP_DIR)
        s["auto_backup"] = self.c_backup.isChecked()
        s["confirm_destructive"] = self.c_confirm.isChecked()
        s["overwrite_export"] = self.c_over.isChecked()
        s["group_by_type"] = self.c_group.isChecked()
        s["trim_rw_padding"] = self.c_trim.isChecked()
        self.accept()


class BackupDialog(QDialog):
    restoreRequested = Signal(dict)

    def __init__(self, settings: Settings, parent=None) -> None:
        super().__init__(parent)
        self.s = settings
        self.setWindowTitle("Backup Manager")
        self.resize(880, 460)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 16)
        lay.setSpacing(10)
        h = QLabel("Backup Manager")
        h.setObjectName("h1")
        sub = QLabel(f"Folder:  {settings.backup_root}")
        sub.setObjectName("sub")
        lay.addWidget(h)
        lay.addWidget(sub)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["Date / Time", "Archive", "Operation", "Entries", "Size", "Original path"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        hh = self.table.horizontalHeader()
        hh.setStretchLastSection(True)
        for i, w in enumerate((150, 130, 90, 70, 90)):
            self.table.setColumnWidth(i, w)
        lay.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.b_restore = QPushButton("Restore selected")
        self.b_restore.setProperty("primary", True)
        self.b_del = QPushButton("Delete backup")
        self.b_del.setProperty("danger", True)
        b_open = QPushButton("Open folder")
        b_close = QPushButton("Close")
        for b in (self.b_restore, self.b_del, b_open):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(b_close)
        lay.addLayout(row)
        self.b_restore.clicked.connect(self._restore)
        self.b_del.clicked.connect(self._delete)
        b_open.clicked.connect(lambda: (settings.backup_root.mkdir(parents=True, exist_ok=True),
                                        open_in_explorer(settings.backup_root)))
        b_close.clicked.connect(self.accept)
        self.infos: list = []
        self.reload()

    def reload(self) -> None:
        self.infos = list_backups(self.s.backup_root)
        self.table.setRowCount(len(self.infos))
        for r, i in enumerate(self.infos):
            vals = [i.get("created", "").replace("T", "  "), i.get("img", ""), i.get("reason", ""),
                    str(i.get("entries", "")), human_size(i.get("bytes", 0)), i.get("original_path", "")]
            for c, v in enumerate(vals):
                self.table.setItem(r, c, QTableWidgetItem(v))
        self.b_restore.setEnabled(bool(self.infos))
        self.b_del.setEnabled(bool(self.infos))

    def _current(self) -> Optional[dict]:
        r = self.table.currentRow()
        return self.infos[r] if 0 <= r < len(self.infos) else None

    def _restore(self) -> None:
        i = self._current()
        if i:
            self.restoreRequested.emit(i)
            self.accept()

    def _delete(self) -> None:
        i = self._current()
        if not i:
            return
        if QMessageBox.question(self, "Delete backup", f"Permanently delete this backup?\n\n{i['folder']}",
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            try:
                shutil.rmtree(i["folder"])
                log.info(f"[BACKUP] deleted backup {i['folder']}")
            except Exception as ex:
                QMessageBox.warning(self, "Delete backup", str(ex))
            self.reload()


# ============================================================================
#  MAIN WINDOW
# ============================================================================
class MainWindow(QMainWindow):
    def __init__(self, settings: Settings, bridge: LogBridge) -> None:
        super().__init__()
        self.settings = settings
        self.archives: list = []
        self.active: Optional[ImgArchive] = None
        self.cur_filter: tuple = ("all", None)
        self.task: Optional[Task] = None
        self._task_cb: tuple = (None, None)
        self._op_name = ""
        self.sel_count = 0
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        self.temp_root = Path(tempfile.mkdtemp(prefix="drag_", dir=TEMP_DIR))
        self._prefix = str(self.temp_root)

        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(QIcon(svg_pixmap("archive", C["accent"], 64)))
        self.resize(1500, 900)
        self.setMinimumSize(1120, 660)
        self.setAcceptDrops(True)

        self.model = EntryModel()
        self.proxy = EntryProxy()
        self.proxy.setSourceModel(self.model)
        self._sel_timer = QTimer(self)
        self._sel_timer.setSingleShot(True)
        self._sel_timer.setInterval(40)
        self._sel_timer.timeout.connect(self._on_selection)

        self._make_actions()
        self._make_menu()
        self._make_toolbar()
        self._make_ui(bridge)
        self._make_statusbar()
        self.update_actions()
        self._rebuild_recent_menu()
        self._apply_view()
        self._restore_geometry()

    # ------------------------------------------------------------------ actions
    def _act(self, text: str, icon_name: str, slot: Callable, shortcut: str = "", tip: str = "") -> QAction:
        a = QAction(icon(icon_name), text, self)
        if shortcut:
            a.setShortcut(QKeySequence(shortcut))
        tip = tip or text
        a.setToolTip(f"{tip}   [{a.shortcut().toString()}]" if shortcut else tip)
        a.setStatusTip(tip)
        a.triggered.connect(lambda checked=False, s=slot: s())
        return a

    def _make_actions(self) -> None:
        A = self._act
        self.act_open = A("Open IMG", "folder", self.open_dialog, "Ctrl+O", "Open one or more IMG archives")
        self.act_new = A("New IMG", "plus_square", self.new_archive, "Ctrl+N", "Create a new empty IMG archive")
        self.act_close = A("Close", "x", self.close_archive, "Ctrl+W", "Close the current archive")
        self.act_close_all = A("Close All", "x", self.close_all, "", "Close all archives")
        self.act_import = A("Import", "upload", self.import_dialog, "Ctrl+I", "Import files into the current archive")
        self.act_export = A("Export", "download", self.export_selected, "Ctrl+E", "Export the selected files")
        self.act_export_all = A("Export All", "package", self.export_all, "Ctrl+Shift+E", "Export every file of the archive")
        self.act_sel_all = A("Select All", "check_square", self.select_all, "Ctrl+A", "Select all visible items")
        self.act_unsel = A("Unselect All", "square", self.unselect_all, "Ctrl+D", "Clear the selection")
        self.act_invert = A("Invert Selection", "shuffle", self.invert_selection, "Ctrl+Shift+A", "Invert the selection")
        self.act_delete = A("Delete", "trash", self.delete_selected, "Del", "Delete the selected files from the archive")
        self.act_rename = A("Rename", "edit", self.rename_selected, "F2", "Rename the selected file")
        self.act_rebuild = A("Rebuild", "refresh", self.rebuild_archive, "", "Rebuild / optimize the archive (removes unused space)")
        self.act_backup = A("Backup", "hard_drive", self.backup_now, "", "Create a full backup of the current archive")
        self.act_backups = A("Backups", "clock", self.show_backups, "Ctrl+B", "Backup manager (restore / delete backups)")
        self.act_marks = A("Clear Highlights", "check", self.clear_marks, "", "Clear replaced / new highlights")
        self.act_list = A("Export File List", "list", self.export_list, "", "Save the file names as .txt / .csv")
        self.act_copy = A("Copy Name(s)", "copy", self.copy_names, "Ctrl+C", "Copy selected file names to the clipboard")
        self.act_folder = A("Show in Folder", "folder", self.show_in_folder, "", "Open the folder that contains the archive")
        self.act_log = A("Activity Log", "terminal", self.toggle_bottom, "Ctrl+L", "Show / hide Drop Box and Activity Log")
        self.act_settings = A("Settings", "settings", self.show_settings, "Ctrl+,", "Application settings")
        self.act_about = A("About", "info", self.show_about, "F1", "About / shortcuts")
        self.act_exit = A("Exit", "x", self.close, "Ctrl+Q", "Quit")
        self.act_find = A("Find", "search", lambda: (self.search.setFocus(), self.search.selectAll()), "Ctrl+F", "Search files")

    def _make_menu(self) -> None:
        mb = self.menuBar()
        m = mb.addMenu("&File")
        for a in (self.act_open, self.act_new):
            m.addAction(a)
        self.recent_menu = m.addMenu(icon("clock"), "Open Recent")
        m.addSeparator()
        for a in (self.act_folder, self.act_close, self.act_close_all):
            m.addAction(a)
        m.addSeparator()
        m.addAction(self.act_exit)
        m = mb.addMenu("&Edit")
        for a in (self.act_sel_all, self.act_unsel, self.act_invert):
            m.addAction(a)
        m.addSeparator()
        for a in (self.act_copy, self.act_rename, self.act_delete, self.act_find):
            m.addAction(a)
        m = mb.addMenu("&Archive")
        for a in (self.act_import, self.act_export, self.act_export_all, self.act_list):
            m.addAction(a)
        m.addSeparator()
        for a in (self.act_rebuild, self.act_backup, self.act_backups, self.act_marks):
            m.addAction(a)
        m = mb.addMenu("&View")
        m.addAction(self.act_log)
        m = mb.addMenu("&Tools")
        m.addAction(self.act_settings)
        m = mb.addMenu("&Help")
        m.addAction(self.act_about)

    def _make_toolbar(self) -> None:
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setFloatable(False)
        tb.setIconSize(QSize(22, 22))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextUnderIcon)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
        for a in (self.act_open, self.act_new):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.act_import, self.act_export, self.act_export_all):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.act_sel_all, self.act_unsel, self.act_invert):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.act_rename, self.act_delete, self.act_rebuild):
            tb.addAction(a)
        tb.addSeparator()
        for a in (self.act_backup, self.act_backups):
            tb.addAction(a)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        for a in (self.act_log, self.act_settings, self.act_about):
            tb.addAction(a)
        self.toolbar = tb

    # ------------------------------------------------------------------ UI
    def _make_ui(self, bridge: LogBridge) -> None:
        central = QWidget()
        central.setObjectName("central")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 10, 12, 8)
        self.vsplit = QSplitter(Qt.Orientation.Vertical)
        root.addWidget(self.vsplit)
        self.hsplit = QSplitter(Qt.Orientation.Horizontal)

        # --- left : explorer tree
        left = QFrame()
        left.setObjectName("panel")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(12, 12, 8, 10)
        ll.setSpacing(6)
        row = QHBoxLayout()
        t = QLabel("EXPLORER")
        t.setObjectName("panelTitle")
        row.addWidget(t)
        row.addStretch(1)
        for a in (self.act_open,):
            b = QToolButton()
            b.setObjectName("flat")
            b.setDefaultAction(a)
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            row.addWidget(b)
        ll.addLayout(row)
        self.tree = ArchiveTree()
        self.tree.internal_prefix = self._prefix
        self.tree.currentItemChanged.connect(self._on_tree_item)
        self.tree.customContextMenuRequested.connect(self._tree_menu)
        self.tree.filesDropped.connect(self._on_tree_drop)
        ll.addWidget(self.tree, 1)

        # --- centre : files
        centre = QFrame()
        centre.setObjectName("panel")
        cl = QVBoxLayout(centre)
        cl.setContentsMargins(14, 12, 14, 10)
        cl.setSpacing(8)
        head = QHBoxLayout()
        self.path_lbl = QLabel("No archive")
        self.path_lbl.setObjectName("h1")
        self.stats_lbl = QLabel("")
        self.stats_lbl.setObjectName("sub")
        head.addWidget(self.path_lbl)
        head.addStretch(1)
        head.addWidget(self.stats_lbl)
        cl.addLayout(head)
        frow = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search files ...   (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icon("search", C["sub"], 18), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self._on_search)
        frow.addWidget(self.search, 1)
        for a in (self.act_sel_all, self.act_unsel):
            b = QToolButton()
            b.setDefaultAction(a)
            b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            frow.addWidget(b)
        cl.addLayout(frow)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._make_empty_page())
        self.table = EntryTable()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.SortOrder.AscendingOrder)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i, w in ((1, 70), (2, 100), (3, 100), (4, 150)):
            hh.setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(i, w)
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._sel_timer.start())
        self.table.customContextMenuRequested.connect(self._table_menu)
        self.table.doubleClicked.connect(self._on_double_click)
        self.table.drag_provider = self.drag_urls
        self.stack.addWidget(self.table)
        cl.addWidget(self.stack, 1)

        # --- right : details
        self.details = DetailsPanel()

        self.hsplit.addWidget(left)
        self.hsplit.addWidget(centre)
        self.hsplit.addWidget(self.details)
        self.hsplit.setSizes([270, 820, 380])
        self.hsplit.setStretchFactor(1, 1)
        self.hsplit.setCollapsible(1, False)

        # --- bottom : drop box + log
        self.bottom = QSplitter(Qt.Orientation.Horizontal)
        self.dropbox = DropBox()
        self.dropbox.zone.internal_prefix = self._prefix
        self.dropbox.filesDropped.connect(self._on_dropbox)
        self.dropbox.browse.connect(self._on_dropbox_browse)
        self.logpanel = LogPanel(bridge)
        self.bottom.addWidget(self.dropbox)
        self.bottom.addWidget(self.logpanel)
        self.bottom.setSizes([380, 1000])
        self.bottom.setStretchFactor(1, 1)

        self.vsplit.addWidget(self.hsplit)
        self.vsplit.addWidget(self.bottom)
        self.bottom.setMinimumHeight(215)
        self.vsplit.setSizes([650, 225])
        self.vsplit.setStretchFactor(0, 1)
        self.vsplit.setCollapsible(0, False)
        if not self.settings["show_bottom"]:
            self.bottom.hide()

        self.overlay = QLabel("", central)
        self.overlay.setObjectName("overlay")
        self.overlay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.overlay.hide()

        QShortcut(QKeySequence("Escape"), self, activated=lambda: self.search.clear())

    def _make_empty_page(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(10)
        ic = QLabel()
        ic.setPixmap(svg_pixmap("inbox", C["dim"], 72))
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        t = QLabel("Drop IMG files here")
        t.setObjectName("h1")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s = QLabel("GTA III  -  Vice City  -  San Andreas      .img  (+ .dir for V1)")
        s.setObjectName("sub")
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        b = QPushButton("  Open IMG...  ")
        b.setProperty("primary", True)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.clicked.connect(self.open_dialog)
        for x in (ic, t, s):
            lay.addWidget(x)
        lay.addSpacing(8)
        lay.addWidget(b, 0, Qt.AlignmentFlag.AlignCenter)
        return w

    def _make_statusbar(self) -> None:
        sb = self.statusBar()
        sb.setSizeGripEnabled(False)
        self.sb_msg = QLabel("Ready")
        self.sb_msg.setObjectName("sub")
        sb.addWidget(self.sb_msg, 1)
        self.sb_op = QLabel("")
        self.sb_op.setMinimumWidth(260)
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setFixedWidth(280)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setObjectName("small")
        self.btn_cancel.setProperty("danger", True)
        self.btn_cancel.clicked.connect(self.cancel_task)
        for w in (self.sb_op, self.progress, self.btn_cancel):
            sb.addPermanentWidget(w)
            w.hide()
        self.sb_right = QLabel("")
        self.sb_right.setObjectName("sub")
        sb.addPermanentWidget(self.sb_right)

    # ------------------------------------------------------------------ geometry
    def _restore_geometry(self) -> None:
        try:
            g = self.settings["geometry"]
            if g:
                from base64 import b64decode
                self.restoreGeometry(QByteArray(b64decode(g)))
        except Exception:
            pass

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        c = self.centralWidget()
        if c:
            self.overlay.setGeometry(c.rect().adjusted(14, 14, -14, -14))

    def closeEvent(self, e) -> None:
        if self.task is not None:
            if QMessageBox.question(self, APP_NAME, "An operation is still running.\nCancel it and quit?",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                e.ignore()
                return
            self.task.ctx.cancel_event.set()
            self.task.wait(8000)
        try:
            from base64 import b64encode
            self.settings["geometry"] = b64encode(bytes(self.saveGeometry())).decode()
        except Exception:
            pass
        shutil.rmtree(self.temp_root, ignore_errors=True)
        log.info(f"[APP] {APP_NAME} closed")
        e.accept()

    # ------------------------------------------------------------------ small utils
    def _arc_by_key(self, key: str) -> Optional[ImgArchive]:
        for a in self.archives:
            if str(a.path) == key:
                return a
        return None

    def _find_top(self, key: str) -> Optional[QTreeWidgetItem]:
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            if it.data(0, DR.UserRole) == key:
                return it
        return None

    def _toast(self, text: str) -> None:
        self.sb_msg.setText(text)

    def _confirm(self, title: str, text: str, info: str = "", detail: str = "", default_yes: bool = False,
                 icon_kind=QMessageBox.Icon.Question) -> bool:
        m = QMessageBox(self)
        m.setIcon(icon_kind)
        m.setWindowTitle(title)
        m.setText(f"<b>{html.escape(text)}</b>")
        if info:
            m.setInformativeText(info)
        if detail:
            m.setDetailedText(detail)
        m.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        m.setDefaultButton(QMessageBox.StandardButton.Yes if default_yes else QMessageBox.StandardButton.No)
        m.setStyleSheet("QLabel{min-width:470px;}")
        return m.exec() == QMessageBox.StandardButton.Yes

    def _backup_root(self) -> Optional[Path]:
        return self.settings.backup_root if self.settings["auto_backup"] else None

    def _backup_note(self, arc: ImgArchive) -> str:
        if not self.settings["auto_backup"]:
            return "WARNING: automatic backup is DISABLED in Settings - the original will not be saved!"
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        return (f"A full backup of the original IMG will be created first:\n"
                f"{self.settings.backup_root / (stamp + '_' + arc.name)}")

    # ------------------------------------------------------------------ enable / disable
    def update_actions(self) -> None:
        busy = self.task is not None
        arc = self.active
        has = arc is not None and not busy
        n = self.sel_count
        rows = self.proxy.rowCount() if arc else 0
        e = lambda a, v: a.setEnabled(bool(v))  # noqa
        e(self.act_open, not busy)
        e(self.act_new, not busy)
        e(self.act_close, has)
        e(self.act_close_all, bool(self.archives) and not busy)
        e(self.act_folder, arc)
        e(self.act_import, has)
        e(self.act_export, has and n > 0)
        e(self.act_export_all, has and arc is not None and len(arc.entries) > 0)
        e(self.act_sel_all, arc and rows > 0)
        e(self.act_unsel, arc and n > 0)
        e(self.act_invert, arc and rows > 0)
        e(self.act_delete, has and n > 0)
        e(self.act_rename, has and n == 1)
        e(self.act_rebuild, has)
        e(self.act_backup, has)
        e(self.act_backups, not busy)
        e(self.act_marks, arc is not None and bool(arc.marks))
        e(self.act_list, has)
        e(self.act_copy, arc and n > 0)
        e(self.act_settings, not busy)
        self.dropbox.setEnabled(not busy)
        self.sb_right.setText(f"{len(self.archives)} archive(s) open")

    # ------------------------------------------------------------------ tasks
    def run_task(self, name: str, fn: Callable, on_ok: Optional[Callable] = None) -> bool:
        if self.task is not None:
            QMessageBox.information(self, APP_NAME, "Another operation is still running. Please wait.")
            return False
        t = Task(name, fn, self)
        self.task = t
        self._task_cb = (on_ok, None)
        self._op_name = name
        t.progress.connect(self._on_progress)
        t.finished.connect(self._task_finished)
        self.progress.setValue(0)
        for w in (self.sb_op, self.progress, self.btn_cancel):
            w.show()
        self.btn_cancel.setEnabled(True)
        self.sb_op.setText(name)
        self._toast(f"{name} ...")
        log.info(f"[{name.upper()}] started")
        self.update_actions()
        t.start()
        return True

    def _on_progress(self, pct: int, text: str) -> None:
        self.progress.setValue(pct)
        text = text if len(text) < 48 else text[:45] + "..."
        self.sb_op.setText(f"{self._op_name}  -  {text}" if text else self._op_name)

    def cancel_task(self) -> None:
        if self.task is not None:
            self.task.ctx.cancel_event.set()
            self.btn_cancel.setEnabled(False)
            self.sb_op.setText(f"{self._op_name}  -  cancelling ...")
            log.warning(f"[{self._op_name.upper()}] cancel requested")

    def _hide_progress(self) -> None:
        if self.task is None:
            for w in (self.sb_op, self.progress, self.btn_cancel):
                w.hide()

    def _task_finished(self) -> None:
        t = self.task
        if t is None:
            return
        t.wait()
        self.task = None
        name = t.name
        on_ok = self._task_cb[0]
        dt = time.monotonic() - t.t0
        if t.was_cancelled:
            log.warning(f"[{name.upper()}] cancelled by user")
            self._toast(f"{name} cancelled")
        elif t.error is not None:
            log.error(f"[{name.upper()}] FAILED: {t.error}")
            log.debug(t.tb)
            self._toast(f"{name} failed")
            QMessageBox.critical(self, f"{name} failed", f"{t.error}")
        else:
            log.info(f"[{name.upper()}] finished in {dt:.1f}s")
            self._toast(f"{name} finished in {dt:.1f}s")
            if on_ok:
                try:
                    on_ok(t.result)
                except Exception as ex:  # noqa
                    log.error(f"[{name.upper()}] post-processing error: {ex}")
                    log.debug(traceback.format_exc())
                    QMessageBox.critical(self, name, f"Unexpected error: {ex}")
        t.deleteLater()
        QTimer.singleShot(1000, self._hide_progress)
        self.update_actions()

    # ------------------------------------------------------------------ open / close / new
    def open_dialog(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "Open IMG archive(s)", self.settings["last_open_dir"],
            "GTA IMG archives (*.img *.IMG *.dir *.DIR);;All files (*.*)")
        if files:
            self.settings["last_open_dir"] = str(Path(files[0]).parent)
            self.open_archives(files)

    def open_archives(self, paths: list) -> None:
        todo, seen = [], {str(a.path).lower() for a in self.archives}
        for p in paths:
            try:
                rp = ImgArchive.resolve_img_path(Path(p))
            except Exception as ex:  # noqa
                log.error(f"[OPEN] {p}: {ex}")
                QMessageBox.warning(self, "Open IMG", str(ex))
                continue
            if str(rp).lower() in seen:
                log.info(f"[OPEN] {rp.name} is already open")
                self._select_archive(next((a for a in self.archives if str(a.path).lower() == str(rp).lower()), None))
                continue
            seen.add(str(rp).lower())
            todo.append(rp)
        if todo:
            self.run_task("Open", lambda ctx: do_open(ctx, todo), self._after_open)

    def _after_open(self, res: tuple) -> None:
        arcs, errs = res
        for arc in arcs:
            self.archives.append(arc)
            self._add_tree_archive(arc)
            self._add_recent(str(arc.path))
            log.info(f"[OPEN] {arc.name} - {'V2 (SA)' if arc.version == 2 else 'V1 (III/VC)'} - "
                     f"{len(arc.entries):,} entries - {human_size(arc.file_size)} - {arc.path}")
            if arc.dup_count:
                log.warning(f"[OPEN] {arc.name}: {arc.dup_count} duplicate file name(s) found")
            broken = sum(1 for e in arc.entries if e.broken)
            if broken:
                log.warning(f"[OPEN] {arc.name}: {broken} entr{'y' if broken == 1 else 'ies'} point beyond the end of the file")
        for p, msg in errs:
            log.error(f"[OPEN] {p}: {msg}")
        if errs:
            QMessageBox.warning(self, "Open IMG", "\n\n".join(f"{Path(p).name}\n{m}" for p, m in errs))
        if arcs:
            self._select_archive(arcs[-1])
        self._rebuild_recent_menu()

    def _select_archive(self, arc: Optional[ImgArchive]) -> None:
        if arc is None:
            return
        top = self._find_top(str(arc.path))
        if top is not None:
            self.tree.setCurrentItem(top)
            top.setExpanded(True)

    def close_archive(self, arc: Optional[ImgArchive] = None) -> None:
        arc = arc or self.active
        if arc is None or self.task:
            return
        top = self._find_top(str(arc.path))
        idx = self.archives.index(arc)
        self.archives.remove(arc)
        if top is not None:
            self.tree.blockSignals(True)
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(top))
            self.tree.blockSignals(False)
        log.info(f"[CLOSE] {arc.name}")
        if self.active is arc:
            self.active = None
            self.cur_filter = ("all", None)
            if self.archives:
                self._select_archive(self.archives[min(idx, len(self.archives) - 1)])
                return
        self._apply_view()

    def close_all(self) -> None:
        for a in list(self.archives):
            self.close_archive(a)

    def new_archive(self) -> None:
        path, _ = QFileDialog.getSaveFileName(self, "Create new IMG", self.settings["last_open_dir"],
                                              "GTA IMG archive (*.img)")
        if not path:
            return
        p = Path(path)
        if p.suffix.lower() != ".img":
            p = p.with_suffix(".img")
        item, ok = QInputDialog.getItem(self, "New IMG", "Archive format:",
                                        ["V2 - San Andreas (single .img)", "V1 - GTA III / Vice City (.img + .dir)"], 0, False)
        if not ok:
            return
        ver = 2 if item.startswith("V2") else 1

        def done(arc: ImgArchive) -> None:
            self.archives.append(arc)
            self._add_tree_archive(arc)
            log.info(f"[NEW] created {arc.path} (V{ver})")
            self._select_archive(arc)

        self.run_task("New IMG", lambda ctx: do_create(ctx, p, ver), done)

    def _add_recent(self, path: str) -> None:
        r = [x for x in self.settings["recent"] if x.lower() != path.lower()]
        r.insert(0, path)
        self.settings["recent"] = r[:10]

    def _rebuild_recent_menu(self) -> None:
        self.recent_menu.clear()
        recent = [r for r in self.settings["recent"] if Path(r).exists()]
        for r in recent:
            a = self.recent_menu.addAction(icon("archive"), r)
            a.triggered.connect(lambda _=False, p=r: self.open_archives([p]))
        if not recent:
            self.recent_menu.addAction("(empty)").setEnabled(False)

    # ------------------------------------------------------------------ explorer tree
    def _add_tree_archive(self, arc: ImgArchive) -> None:
        top = QTreeWidgetItem([arc.name])
        top.setIcon(0, icon("archive", C["accent"], 20))
        top.setData(0, DR.UserRole, str(arc.path))
        top.setToolTip(0, f"{arc.path}\n{arc.version_label}")
        f = top.font(0)
        f.setBold(True)
        top.setFont(0, f)
        self.tree.addTopLevelItem(top)
        self._fill_children(top, arc)
        top.setExpanded(True)

    def _fill_children(self, top: QTreeWidgetItem, arc: ImgArchive) -> None:
        top.takeChildren()

        def child(text: str, ic: QIcon, data: tuple, color: str = "") -> None:
            it = QTreeWidgetItem(top, [text])
            it.setIcon(0, ic)
            it.setData(0, DR.UserRole + 1, data)
            if color:
                it.setForeground(0, QBrush(QColor(color)))

        child(f"All files  ({len(arc.entries):,})", icon("layers", C["sub"], 18), ("all", None))
        if arc.marks:
            child(f"Modified  ({len(arc.marks)})", icon("alert", C["warn"], 18), ("marked", None), C["warn"])
        for ext, cnt in arc.type_counts.most_common():
            child(f"{(ext or 'other').upper()}  ({cnt:,})", type_icon(ext, 18), ("ext", ext))

    def _refresh_node(self, arc: ImgArchive) -> None:
        top = self._find_top(str(arc.path))
        if top is None:
            return
        self.tree.blockSignals(True)
        self._fill_children(top, arc)
        target = None
        for i in range(top.childCount()):
            if top.child(i).data(0, DR.UserRole + 1) == self.cur_filter:
                target = top.child(i)
        if self.active is arc:
            if target is None:
                self.cur_filter = ("all", None)
                target = top.child(0)
            self.tree.setCurrentItem(target)
        self.tree.blockSignals(False)

    def _on_tree_item(self, cur: Optional[QTreeWidgetItem], prev) -> None:
        if cur is None:
            return
        top = cur if cur.parent() is None else cur.parent()
        arc = self._arc_by_key(top.data(0, DR.UserRole) or "")
        data = cur.data(0, DR.UserRole + 1) if cur.parent() is not None else ("all", None)
        self.active = arc
        self.cur_filter = tuple(data) if data else ("all", None)
        self._apply_view()

    def _tree_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if item is None:
            return
        top = item if item.parent() is None else item.parent()
        arc = self._arc_by_key(top.data(0, DR.UserRole) or "")
        if arc is None:
            return
        if self.active is not arc:
            self.tree.setCurrentItem(top)
        m = QMenu(self)
        for a in (self.act_import, self.act_export_all, self.act_list):
            m.addAction(a)
        m.addSeparator()
        for a in (self.act_rebuild, self.act_backup, self.act_folder):
            m.addAction(a)
        m.addSeparator()
        m.addAction(self.act_close)
        m.exec(self.tree.viewport().mapToGlobal(pos))

    def _on_tree_drop(self, paths: list, key: str) -> None:
        self.handle_drop(paths, key)

    # ------------------------------------------------------------------ view
    def _apply_view(self) -> None:
        arc = self.active
        if self.model.arc is not arc:
            self.model.set_archive(arc)
        kind, val = self.cur_filter
        self.proxy.set_ext(None if kind == "all" else (MARKED if kind == "marked" else val))
        self.stack.setCurrentIndex(1 if arc else 0)
        if arc:
            sub = {"all": "All files", "marked": "Modified this session"}.get(kind, (val or "other").upper() + " files")
            self.path_lbl.setText(f"{arc.name}   <span style='color:{C['sub']};font-weight:500'>/ {sub}</span>")
            self.path_lbl.setTextFormat(Qt.TextFormat.RichText)
            self.setWindowTitle(f"{APP_NAME}  -  {arc.path}")
        else:
            self.path_lbl.setText("No archive")
            self.setWindowTitle(APP_NAME)
        self.dropbox.set_archives(self.archives, arc)
        self._on_selection()

    def _on_search(self, text: str) -> None:
        self.proxy.set_text(text)
        self._on_selection()

    def selected_entries(self) -> list:
        if not self.model.arc:
            return []
        rows = self.table.selectionModel().selectedRows()
        ents = [self.model.entries[self.proxy.mapToSource(ix).row()] for ix in rows]
        ents.sort(key=lambda e: e.index)
        return ents

    def _on_selection(self) -> None:
        arc = self.active
        ents = self.selected_entries() if arc else []
        self.sel_count = len(ents)
        if arc:
            vis = self.proxy.rowCount()
            s = f"{vis:,} of {len(arc.entries):,} items"
            if ents:
                s += f"   -   <span style='color:{C['accent']}'>{len(ents):,} selected ({human_size(sum(e.size for e in ents))})</span>"
            self.stats_lbl.setText(s)
            self.stats_lbl.setTextFormat(Qt.TextFormat.RichText)
        else:
            self.stats_lbl.setText("")
        if not arc:
            self.details.show_empty()
        elif not ents:
            self.details.show_archive(arc)
        elif len(ents) == 1:
            self.details.show_entry(arc, ents[0])
        else:
            self.details.show_multi(arc, ents)
        self.update_actions()

    def _on_double_click(self, index) -> None:
        ents = self.selected_entries()
        if len(ents) == 1 and ents[0].ext in ("txd", "dff", "col"):
            self.details.tabs.setCurrentIndex(1)

    def _table_menu(self, pos) -> None:
        m = QMenu(self)
        for a in (self.act_export, self.act_copy, self.act_rename, self.act_delete):
            m.addAction(a)
        m.addSeparator()
        for a in (self.act_sel_all, self.act_unsel, self.act_invert):
            m.addAction(a)
        m.addSeparator()
        for a in (self.act_import, self.act_export_all):
            m.addAction(a)
        m.exec(self.table.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------------ selection ops
    def select_all(self) -> None:
        if self.active is None:
            return
        self.table.setFocus()
        self.table.selectAll()
        log.info(f"[SELECT] all {self.proxy.rowCount():,} visible item(s) in {self.active.name}")

    def unselect_all(self) -> None:
        if self.active is None:
            return
        n = self.sel_count
        self.table.clearSelection()
        log.info(f"[SELECT] cleared selection ({n:,} item(s))")

    def invert_selection(self) -> None:
        if self.active is None or self.proxy.rowCount() == 0:
            return
        sel = QItemSelection(self.proxy.index(0, 0),
                             self.proxy.index(self.proxy.rowCount() - 1, self.proxy.columnCount() - 1))
        self.table.selectionModel().select(sel, QItemSelectionModel.SelectionFlag.Toggle
                                           | QItemSelectionModel.SelectionFlag.Rows)
        log.info(f"[SELECT] inverted selection in {self.active.name}")

    def copy_names(self) -> None:
        ents = self.selected_entries()
        if ents:
            QGuiApplication.clipboard().setText("\n".join(e.name for e in ents))
            log.info(f"[COPY] {len(ents)} file name(s) copied to clipboard")
            self._toast(f"{len(ents)} name(s) copied")

    def show_in_folder(self) -> None:
        if self.active:
            open_in_explorer(self.active.path.parent)

    def clear_marks(self) -> None:
        if self.active and self.active.marks:
            n = len(self.active.marks)
            self.active.marks.clear()
            self.model.refresh()
            self._refresh_node(self.active)
            self._apply_view()
            log.info(f"[HIGHLIGHT] cleared {n} highlight(s) in {self.active.name}")

    # ------------------------------------------------------------------ EXPORT
    def _export_opts(self) -> dict:
        return {"overwrite": bool(self.settings["overwrite_export"]),
                "group": bool(self.settings["group_by_type"]),
                "trim": bool(self.settings["trim_rw_padding"])}

    def export_selected(self) -> None:
        ents = self.selected_entries()
        if ents and self.active:
            self._export(self.active, ents, f"{len(ents):,} selected file(s)")

    def export_all(self) -> None:
        if self.active and self.active.entries:
            self._export(self.active, list(self.active.entries), f"all {len(self.active.entries):,} file(s)")

    def _export(self, arc: ImgArchive, ents: list, label: str) -> None:
        start = self.settings["last_export_dir"] or str(arc.path.parent)
        dest = QFileDialog.getExistingDirectory(self, f"Export {label} - choose destination folder", start)
        if not dest:
            return
        self.settings["last_export_dir"] = dest
        opts = self._export_opts()
        log.info(f"[EXPORT] {arc.name}: {len(ents):,} file(s) -> {dest}")
        self.run_task("Export", lambda ctx: export_entries(arc, ents, Path(dest), opts, ctx),
                      lambda r: self._after_export(r))

    def _after_export(self, r: ExportResult) -> None:
        msg = f"{r.ok:,} file(s) exported ({human_size(r.bytes)})"
        log.info(f"[EXPORT] done: {r.ok:,} file(s), {human_size(r.bytes)}, skipped {r.skipped}, errors {len(r.errors)} -> {r.dest}")
        for er in r.errors[:50]:
            log.error(f"[EXPORT] {er}")
        m = QMessageBox(self)
        m.setIcon(QMessageBox.Icon.Information if not r.errors else QMessageBox.Icon.Warning)
        m.setWindowTitle("Export finished")
        m.setText(f"<b>{msg}</b>")
        info = f"Destination:\n{r.dest}"
        if r.skipped:
            info += f"\n\n{r.skipped} existing file(s) skipped (overwrite is off)."
        if r.errors:
            info += f"\n\n{len(r.errors)} error(s) - see log."
            m.setDetailedText("\n".join(r.errors))
        m.setInformativeText(info)
        b = m.addButton("Open folder", QMessageBox.ButtonRole.ActionRole)
        m.addButton(QMessageBox.StandardButton.Ok)
        m.setStyleSheet("QLabel{min-width:420px;}")
        m.exec()
        if m.clickedButton() is b:
            open_in_explorer(r.dest)

    def drag_urls(self) -> list:
        """Called by the table when a drag starts: extract to temp and return file URLs."""
        arc, ents = self.active, self.selected_entries()
        if not arc or not ents or self.task is not None:
            return []
        sub = self.temp_root / f"d{time.time_ns()}"
        self._op_name = "Drag export"
        for w in (self.sb_op, self.progress):
            w.show()

        def emit(p: int, t: str) -> None:
            self._on_progress(p, t)
            QApplication.processEvents(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)

        ctx = TaskContext(emit)
        try:
            r = export_entries(arc, ents, sub, {"overwrite": True, "group": False,
                                                "trim": bool(self.settings["trim_rw_padding"])}, ctx)
        except Exception as ex:  # noqa
            log.error(f"[DRAG-EXPORT] failed: {ex}")
            return []
        finally:
            self.progress.setValue(100)
            QTimer.singleShot(900, self._hide_progress)
        log.info(f"[DRAG-EXPORT] {arc.name}: {r.ok:,} file(s) ({human_size(r.bytes)}) prepared for drag & drop")
        for er in r.errors:
            log.error(f"[DRAG-EXPORT] {er}")
        return [QUrl.fromLocalFile(str(p)) for p in r.paths]

    # ------------------------------------------------------------------ IMPORT
    def import_dialog(self) -> None:
        if self.active:
            self._browse_import(self.active)

    def _on_dropbox_browse(self, key: str) -> None:
        arc = self._arc_by_key(key)
        if arc is None:
            QMessageBox.information(self, "Drop Box", "Open an IMG archive first.")
            return
        self._browse_import(arc)

    def _browse_import(self, arc: ImgArchive) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, f"Select files to import into {arc.name}", self.settings["last_export_dir"] or str(arc.path.parent),
            "GTA files (*.dff *.txd *.col *.ifp *.ipl *.dat *.scm *.anm);;All files (*.*)")
        if files:
            self.import_files(arc, files)

    def _on_dropbox(self, paths: list, key: str) -> None:
        self.handle_drop(paths, key)

    def import_files(self, arc: ImgArchive, paths: list) -> None:
        if self.task is not None:
            QMessageBox.information(self, APP_NAME, "Another operation is still running. Please wait.")
            return
        plan = build_import_plan(arc, paths)
        for name, why in plan.skipped:
            log.warning(f"[IMPORT] skipped '{name}': {why}")
        if not plan.items:
            msg = "Nothing can be imported."
            if plan.skipped:
                msg += "\n\n" + "\n".join(f"{n}: {w}" for n, w in plan.skipped[:20])
            QMessageBox.information(self, "Import", msg)
            return
        total = sum(i.size for i in plan.items)
        info = [f"{plan.n_replace} existing item(s) will be REPLACED (shown in orange)",
                f"{plan.n_new} new item(s) will be ADDED (shown in green)"]
        if plan.skipped:
            info.append(f"{len(plan.skipped)} file(s) skipped (see details)")
        text = "\n".join(f"-  {x}" for x in info) + f"\n\nTotal: {human_size(total)}\n\n" + self._backup_note(arc)
        detail = "\n".join(
            [f"[REPLACE]  {i.name}   ({human_size(i.size)})" for i in plan.items if i.action == "replace"]
            + [f"[NEW]      {i.name}   ({human_size(i.size)})" for i in plan.items if i.action == "new"]
            + [f"[SKIPPED]  {n}  -  {w}" for n, w in plan.skipped])
        if not self._confirm("Confirm import", f"Import {len(plan.items)} file(s) into {arc.name}?", text, detail,
                             default_yes=True):
            log.info(f"[IMPORT] cancelled by user ({arc.name}, {len(plan.items)} file(s))")
            return
        log.info(f"[IMPORT] {arc.name}: {plan.n_replace} to replace, {plan.n_new} new, {len(plan.skipped)} skipped")
        self.run_task("Import", lambda ctx: do_import(ctx, arc, plan, self._backup_root()),
                      lambda r: self._after_modify(arc, r, "import"))

    # ------------------------------------------------------------------ DELETE / RENAME / REBUILD / BACKUP
    def delete_selected(self) -> None:
        arc, ents = self.active, self.selected_entries()
        if not arc or not ents:
            return
        if self.settings["confirm_destructive"]:
            detail = "\n".join(e.name for e in ents[:500])
            if not self._confirm("Confirm delete", f"Delete {len(ents):,} file(s) from {arc.name}?",
                                 self._backup_note(arc), detail, icon_kind=QMessageBox.Icon.Warning):
                log.info("[DELETE] cancelled by user")
                return
        log.info(f"[DELETE] {arc.name}: {len(ents):,} file(s)")
        self.run_task("Delete", lambda ctx: do_delete(ctx, arc, ents, self._backup_root()),
                      lambda r: self._after_modify(arc, r, "delete"))

    def rename_selected(self) -> None:
        arc, ents = self.active, self.selected_entries()
        if not arc or len(ents) != 1:
            return
        e = ents[0]
        new, ok = QInputDialog.getText(self, "Rename", f"New name for '{e.name}'  (max {MAX_NAME} characters):",
                                       QLineEdit.EchoMode.Normal, e.name)
        new = new.strip()
        if not ok or not new or new == e.name:
            return
        err = ""
        if len(new) > MAX_NAME:
            err = f"Name is longer than {MAX_NAME} characters."
        elif any(c in new for c in '<>:"/\\|?*'):
            err = "Name contains invalid characters."
        elif any(x is not e and x.lower_name == new.lower() for x in arc.entries):
            err = "Another file with this name already exists."
        else:
            try:
                new.encode("latin-1")
            except UnicodeEncodeError:
                err = "Only ASCII characters are allowed."
        if err:
            QMessageBox.warning(self, "Rename", err)
            return
        old_name = e.name

        def done(r: ModifyResult) -> None:
            mk = arc.marks.pop(old_name.lower(), None)
            if mk:
                arc.marks[new.lower()] = mk
            log.info(f"[RENAME] {arc.name}: '{old_name}' -> '{new}'")
            self._swap_archive(arc, r.arc)

        self.run_task("Rename", lambda ctx: do_rename(ctx, arc, e, new, self._backup_root()), done)

    def rebuild_archive(self) -> None:
        arc = self.active
        if not arc:
            return
        if self.settings["confirm_destructive"]:
            if not self._confirm("Rebuild archive", f"Rebuild {arc.name}?",
                                 f"The archive will be rewritten without unused space.\n"
                                 f"Unused space now: {human_size(arc.wasted_bytes)}\n\n" + self._backup_note(arc)):
                log.info("[REBUILD] cancelled by user")
                return
        self.run_task("Rebuild", lambda ctx: do_rebuild(ctx, arc, self._backup_root()),
                      lambda r: self._after_modify(arc, r, "rebuild"))

    def backup_now(self) -> None:
        arc = self.active
        if not arc:
            return
        root = self.settings.backup_root

        def done(p: Path) -> None:
            log.info(f"[BACKUP] {arc.name} -> {p}")
            self._toast(f"Backup created: {p.name}")

        self.run_task("Backup", lambda ctx: do_backup_now(ctx, arc, root), done)

    def show_backups(self) -> None:
        d = BackupDialog(self.settings, self)
        d.restoreRequested.connect(self.restore_backup)
        d.exec()

    def restore_backup(self, info: dict) -> None:
        orig = Path(info["original_path"])
        if not self._confirm("Restore backup", f"Restore '{info['img']}' from {info.get('created', '').replace('T', ' ')}?",
                             f"This overwrites:\n{orig}\n\nThe current file is backed up first ('pre-restore')."):
            return
        log.info(f"[RESTORE] {info['folder']} -> {orig}")

        def done(p: Path) -> None:
            log.info(f"[RESTORE] restored {p}")
            for a in list(self.archives):
                if str(a.path).lower() == str(p).lower():
                    self.reload_archive(a)

        self.run_task("Restore", lambda ctx: do_restore(ctx, info, self.settings.backup_root), done)

    def reload_archive(self, arc: ImgArchive) -> None:
        def done(res: tuple) -> None:
            arcs, errs = res
            if arcs:
                arcs[0].marks = {}
                self._swap_archive(arc, arcs[0])
            for p, m in errs:
                QMessageBox.warning(self, "Reload", f"{p}\n{m}")

        self.run_task("Reload", lambda ctx: do_open(ctx, [arc.path]), done)

    # ------------------------------------------------------------------ after modification
    def _swap_archive(self, old: ImgArchive, new: ImgArchive) -> None:
        if old in self.archives:
            self.archives[self.archives.index(old)] = new
        new.marks = old.marks
        was_active = self.active is old
        if was_active:
            self.active = new
        self._refresh_node(new)
        if was_active:
            self._apply_view()
        else:
            self.dropbox.set_archives(self.archives, self.active)

    def _after_modify(self, old: ImgArchive, r: ModifyResult, kind: str) -> None:
        marks = old.marks
        if kind == "import":
            for n in r.replaced:
                marks[n.lower()] = "replaced"
            for n in r.added:
                if marks.get(n.lower()) != "replaced":
                    marks[n.lower()] = "new"
            for n in r.replaced:
                log.info(f"[IMPORT]   replaced  {n}")
            for n in r.added:
                log.info(f"[IMPORT]   added     {n}")
            log.info(f"[IMPORT] {old.name}: {len(r.replaced)} replaced, {len(r.added)} added"
                     + (f" - backup: {r.backup}" if r.backup else " - NO BACKUP"))
        elif kind == "delete":
            for n in r.removed:
                marks.pop(n.lower(), None)
                log.info(f"[DELETE]   removed   {n}")
            log.info(f"[DELETE] {old.name}: {len(r.removed)} removed" + (f" - backup: {r.backup}" if r.backup else ""))
        elif kind == "rebuild":
            log.info(f"[REBUILD] {old.name}: {r.note}" + (f" - backup: {r.backup}" if r.backup else ""))
        self._swap_archive(old, r.arc)

        if kind == "import" and self.active is r.arc:      # bring first changed item into view
            for row in range(self.proxy.rowCount()):
                e = self.model.entries[self.proxy.mapToSource(self.proxy.index(row, 0)).row()]
                if e.lower_name in marks:
                    self.table.scrollTo(self.proxy.index(row, 0), QAbstractItemView.ScrollHint.PositionAtTop)
                    break
        if kind == "import":
            m = QMessageBox(self)
            m.setIcon(QMessageBox.Icon.Information)
            m.setWindowTitle("Import finished")
            m.setText(f"<b>{len(r.replaced)} replaced  -  {len(r.added)} added</b>")
            info = "Replaced items are highlighted in orange, new items in green."
            if r.backup:
                info += f"\n\nBackup:\n{r.backup}"
            m.setInformativeText(info)
            b = m.addButton("Open backup folder", QMessageBox.ButtonRole.ActionRole) if r.backup else None
            m.addButton(QMessageBox.StandardButton.Ok)
            m.setStyleSheet("QLabel{min-width:420px;}")
            m.exec()
            if b is not None and m.clickedButton() is b:
                open_in_explorer(r.backup)
        self.update_actions()

    # ------------------------------------------------------------------ export list
    def export_list(self) -> None:
        arc = self.active
        if not arc:
            return
        ents = self.selected_entries() or list(arc.entries)
        path, _ = QFileDialog.getSaveFileName(self, "Save file list", str(arc.path.with_suffix(".txt")),
                                              "Text file (*.txt);;CSV (*.csv)")
        if not path:
            return
        self.run_task("Export list", lambda ctx: do_export_list(ctx, arc, ents, Path(path)),
                      lambda n: log.info(f"[EXPORT-LIST] {n:,} name(s) -> {path}"))

    # ------------------------------------------------------------------ drag & drop (window)
    def _drop_paths(self, e) -> list:
        out = []
        for u in e.mimeData().urls():
            if u.isLocalFile():
                p = u.toLocalFile()
                if not p.startswith(self._prefix):
                    out.append(p)
        return out

    def dragEnterEvent(self, e) -> None:
        if not e.mimeData().hasUrls():
            e.ignore()
            return
        paths = self._drop_paths(e)
        if not paths:
            e.ignore()
            return
        imgs = [p for p in paths if Path(p).suffix.lower() in (".img", ".dir")]
        if imgs:
            msg = f"Drop to open {len(imgs)} IMG archive(s)"
        elif self.active:
            msg = f"Drop to import {len(paths)} item(s) into  {self.active.name}"
        else:
            msg = "Open an IMG archive first"
        self.overlay.setText(msg)
        self.overlay.setGeometry(self.centralWidget().rect().adjusted(14, 14, -14, -14))
        self.overlay.show()
        self.overlay.raise_()
        e.acceptProposedAction()

    def dragMoveEvent(self, e) -> None:
        e.acceptProposedAction()

    def dragLeaveEvent(self, e) -> None:
        self.overlay.hide()

    def dropEvent(self, e) -> None:
        self.overlay.hide()
        paths = self._drop_paths(e)
        e.acceptProposedAction()
        if paths:
            self.handle_drop(paths, "")

    def handle_drop(self, paths: list, key: str = "") -> None:
        self.overlay.hide()
        paths = [p for p in paths if not str(p).startswith(self._prefix)]
        imgs = [p for p in paths if Path(p).is_file() and Path(p).suffix.lower() in (".img", ".dir")]
        others = [p for p in paths if p not in imgs]
        if imgs:
            if others:
                log.warning(f"[DROP] {len(others)} non-IMG item(s) ignored because IMG archives were dropped too")
            log.info(f"[DROP] {len(imgs)} IMG file(s) dropped -> open")
            self.open_archives(imgs)
            return
        arc = self._arc_by_key(key) or self.active
        if arc is None:
            QMessageBox.information(self, "Import", "Open an IMG archive first, then drop the files again.")
            return
        log.info(f"[DROP] {len(others)} item(s) dropped -> import into {arc.name}")
        self.import_files(arc, others)

    # ------------------------------------------------------------------ misc dialogs
    def toggle_bottom(self) -> None:
        vis = not self.bottom.isVisible()
        self.bottom.setVisible(vis)
        self.settings["show_bottom"] = vis

    def show_settings(self) -> None:
        SettingsDialog(self.settings, self).exec()

    def show_about(self) -> None:
        QMessageBox.about(self, f"About {APP_NAME}", f"""
<h3>{APP_NAME} &nbsp;<span style='color:{C['sub']}'>v{APP_VERSION}</span></h3>
<p>Manager for GTA III / Vice City / San Andreas <b>.img</b> archives.</p>
<p><b>Shortcuts</b><br>
Ctrl+O open &nbsp;|&nbsp; Ctrl+N new &nbsp;|&nbsp; Ctrl+I import &nbsp;|&nbsp; Ctrl+E export<br>
Ctrl+Shift+E export all &nbsp;|&nbsp; Ctrl+A select all &nbsp;|&nbsp; Ctrl+D unselect<br>
Ctrl+Shift+A invert &nbsp;|&nbsp; F2 rename &nbsp;|&nbsp; Del delete &nbsp;|&nbsp; Ctrl+F search<br>
Ctrl+B backups &nbsp;|&nbsp; Ctrl+L log panel</p>
<p><b>Tips</b><br>
&bull; Drag IMG files onto the window to open them.<br>
&bull; Drag files onto the Drop Box (or an archive in the tree) to import them.<br>
&bull; Drag selected rows out of the table into Explorer to export.<br>
&bull; Data folder: {DATA_DIR}</p>
""")


# ============================================================================
#  main
# ============================================================================
def main() -> int:
    setup_logging()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    session_tmp = Path(tempfile.mkdtemp(prefix="session_", dir=TEMP_DIR))
    check_png = session_tmp / "check.png"
    svg_pixmap("check", "#ffffff", 12).save(str(check_png), "PNG")
    apply_theme(app, check_png.as_posix())

    bridge = LogBridge()
    handler = QtLogHandler(bridge)
    log.addHandler(handler)
    settings = Settings()

    win = MainWindow(settings, bridge)
    win.show()
    enable_dark_titlebar(win)
    log.info(f"[APP] Data folder: {DATA_DIR}")
    log.info(f"[APP] {APP_NAME} v{APP_VERSION} started  -  log: {LOG_FILE}")
    args = [a for a in sys.argv[1:] if Path(a).exists()]
    if args:
        QTimer.singleShot(150, lambda: win.open_archives(args))
    code = app.exec()
    shutil.rmtree(session_tmp, ignore_errors=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
