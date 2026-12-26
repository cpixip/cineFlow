#!/usr/bin/env python3
# cineFlow -- degraining small-gauge film scans
#
# Copyright (C) 2026 Dr. R. Henkel
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the
# Free Software Foundation, either version 3 of the License, or (at your
# option) any later version. See <https://www.gnu.org/licenses/>.
#
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Commercial licences are available for use cases the GPL does not cover.
# Enquiries: license@pixelcircus.com


import json
import math
import os
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor

import cv2
import numpy as np

try:
    from PyQt5.QtCore import Qt, QTimer, QPoint, QEvent, QRectF, pyqtSignal
    from PyQt5.QtGui import QImage, QPixmap, QPainter, QPalette, QColor
    from PyQt5.QtWidgets import (
        QApplication, QMainWindow, QWidget, QLabel, QLineEdit, QPushButton,
        QVBoxLayout, QHBoxLayout, QGridLayout, QRadioButton, QButtonGroup,
        QSpinBox, QDoubleSpinBox, QAbstractSpinBox, QComboBox, QSlider,
        QFileDialog, QGroupBox, QCheckBox,
        QSizePolicy, QMessageBox, QProgressBar)
except ImportError:
    sys.exit("\ncompareQt: PyQt5 is not installed.\n         pip install PyQt5\n")

import flowcore as fcore
import cineio
import cinemedia
from cinemedia import VIDEO_EXTS, IMAGE_EXTS

VERSION = "1.0"
BIG_STEP = {"zoom": 0.1, "shift": 10.0}
DIFF_SCALER = 6
B_FILL = 96
LABEL_COLOR = (255, 255, 0)
LABEL_EDGE = 2
SETTINGS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "compareQt_settings.json")
LAYOUTS = (("a",      "1  A only          (Up)"),
           ("b",      "2  B only          (Down)"),
           ("split",  "3  A | B  vertical split"),
           ("hsplit", "4  A / B  horizontal split"),
           ("side",   "5  A \u00b7 B  side by side"),
           ("diff",   "6  A | B  centres + diff"),
           ("diffonly", "7  diff only"))
HEIGHTS = (("orig", "original height"), ("1080", "1080 px"), ("720", "720 px"))
CODECS = (("avi", "AVI  \u00b7  MJPG"),
          ("mp4", "MP4  \u00b7  H.264"),
          ("png", "PNG image sequence"))

X264_ARGS = ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
             "-c:v", "libx264", "-preset", "slow", "-crf", "16",
             "-tune", "grain", "-profile:v", "high", "-pix_fmt", "yuv420p",
             "-color_range", "tv", "-colorspace", "bt709",
             "-color_primaries", "bt709", "-color_trc", "bt709",
             "-movflags", "+faststart"]

def to_u8(img):
    return np.clip(img * 255.0 + 0.5, 0, 255).astype(np.uint8)

def raw_to_u8(img):
    if img.dtype == np.uint8:
        return img
    if img.dtype == np.uint16:
        return cv2.convertScaleAbs(img, alpha=255.0 / 65535.0)
    if np.issubdtype(img.dtype, np.floating):
        return to_u8(img)
    top = float(np.iinfo(img.dtype).max)
    return to_u8(img.astype(np.float32) / top)

def put_label(img, text, x=20, y=None):
    if not text:
        return img
    h = img.shape[0]
    scale = max(0.6, h / 900.0)
    y = y or int(28 * scale + 12)
    thick = max(1, int(2 * scale))
    r = max(1, int(round(LABEL_EDGE * scale)))
    d = max(1, int(round(r * 0.7)))
    for dx, dy in ((r, 0), (-r, 0), (0, r), (0, -r), (d, d), (d, -d), (-d, d), (-d, -d)):
        cv2.putText(img, text, (x + dx, y + dy), cv2.FONT_HERSHEY_SIMPLEX, scale,
                    (0, 0, 0), thick, cv2.LINE_AA)
    cv2.putText(img, text, (x, y), cv2.FONT_HERSHEY_SIMPLEX, scale,
                LABEL_COLOR, thick, cv2.LINE_AA)
    return img

def diff_image(a, b, scaler, swapped=False):
    diff = 128 + int(scaler) * (a.astype(np.int16) - b.astype(np.int16))
    diff = np.clip(diff, 0, 255).astype(np.uint8)
    return put_label(diff, f"{'B - A' if swapped else 'A - B'}  x{int(scaler)}")

def place_b(b, size, scale=1.0, dx=0.0, dy=0.0, rot=0.0):
    w, h = size
    bh, bw = b.shape[:2]
    if scale == 1.0 and dx == 0.0 and dy == 0.0 and rot == 0.0:
        if (bw, bh) == (w, h):
            return b
        return cv2.resize(b, (w, h), interpolation=cv2.INTER_AREA)
    sx, sy = w / bw, h / bh
    if (bw, bh) != (w, h) and min(sx, sy) * scale < 1.0:
        b = cv2.resize(b, (w, h), interpolation=cv2.INTER_AREA)
        sx = sy = 1.0
    S = np.array([[sx, 0.0, 0.5 * sx - 0.5],
                  [0.0, sy, 0.5 * sy - 0.5],
                  [0.0, 0.0, 1.0]])
    R = cv2.getRotationMatrix2D(((w - 1) / 2.0, (h - 1) / 2.0),
                                float(rot), float(scale))
    M = R @ S
    M[0, 2] += dx
    M[1, 2] += dy
    return cv2.warpAffine(b, M, (w, h), flags=cv2.INTER_CUBIC,
                          borderMode=cv2.BORDER_CONSTANT,
                          borderValue=(B_FILL, B_FILL, B_FILL))

def compose(layout, a, b, title_a, title_b, scaler=DIFF_SCALER, swapped=False):
    h, w = a.shape[:2]
    if b is None:
        b = np.full_like(a, B_FILL)
    if layout == "diffonly":
        return diff_image(a, b, scaler, swapped)
    if layout == "a":
        return put_label(a.copy(), title_a)
    if layout == "b":
        return put_label(b.copy(), title_b)
    if layout == "hsplit":
        mid = h // 2
        img = np.vstack((a[:mid], b[mid:]))
        img[mid - 1:mid + 1, :] = LABEL_COLOR
        put_label(img, title_a)
        return put_label(img, title_b, y=mid + int(28 * max(0.6, h / 900.0) + 12))
    if layout == "side":
        img = np.hstack((a, b))
        put_label(img, title_a)
        return put_label(img, title_b, x=w + 20)
    mid = w // 2
    if layout == "diff":
        qa, qb = (w - mid) // 2, mid // 2
        split = np.hstack((a[:, qa:qa + mid], b[:, qb:qb + (w - mid)]))
    else:
        split = np.hstack((a[:, :mid], b[:, mid:]))
    split[:, mid - 1:mid + 1] = LABEL_COLOR
    put_label(split, title_a)
    put_label(split, title_b, x=mid + 20)
    if layout == "split":
        return split
    return np.hstack((split, diff_image(a, b, scaler, swapped)))

def fit_height(img, height):
    if not height or img.shape[0] == height:
        return img
    w = int(round(img.shape[1] * height / img.shape[0]))
    return cv2.resize(img, (w, height), interpolation=cv2.INTER_AREA)

def even(img):
    h, w = img.shape[:2]
    return img[:h - h % 2, :w - w % 2]

def read_back(path, n):
    cap = cv2.VideoCapture(path)
    ok = cap.isOpened()
    got = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0) if ok else 0
    ok = ok and cap.read()[0]
    cap.release()
    if not ok:
        raise RuntimeError(
            f"the file was written ({n} frames) but cannot be read "
            f"back -- no video track. Try the PNG sequence instead.")
    return got

class FFmpegOut:

    verified = None

    def __init__(self, path, w, h, fps, status=print):
        self.path = os.path.normpath(os.path.splitext(path)[0] + ".mp4")
        self.n, self.size = 0, (w, h)
        fps = round(float(fps or 18.0), 3) or 18.0
        cmd = [cineio.tool("ffmpeg"), "-hide_banner", "-v", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgb24",
               "-video_size", f"{w}x{h}", "-framerate", f"{fps:g}",
               "-i", "-"] + X264_ARGS + [self.path]
        flags = 0x08000000 if os.name == "nt" else 0
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL,
                                     stderr=subprocess.PIPE,
                                     creationflags=flags)
        self.drain = cineio.StderrDrain(self.proc)
        self.how = "ffmpeg libx264"

    def write(self, rgb):
        if (rgb.shape[1], rgb.shape[0]) != self.size:
            rgb = cv2.resize(rgb, self.size, interpolation=cv2.INTER_AREA)
        try:
            self.proc.stdin.write(np.ascontiguousarray(rgb).tobytes())
        except (BrokenPipeError, OSError):
            self.proc.wait()
            raise RuntimeError(f"ffmpeg stopped: {self.drain.text().strip()}")
        self.n += 1

    def close(self):
        if self.proc is None:
            return
        proc, self.proc = self.proc, None
        try:
            proc.stdin.close()
        except OSError:
            pass
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg exit code {rc}: "
                               f"{self.drain.text().strip()}")
        if self.n:
            self.verified = read_back(self.path, self.n)

class VideoOut:

    verified = None

    FOURCC = {"mp4": ("mp4v", ".mp4"), "avi": ("MJPG", ".avi")}

    def __init__(self, path, w, h, fps, status=print, kind="avi"):
        cc, ext = self.FOURCC.get(kind, self.FOURCC["avi"])
        self.cc = cc
        self.path = os.path.normpath(os.path.splitext(path)[0] + ext)
        self.n, self.size = 0, (w, h)
        self.cv = cv2.VideoWriter(self.path, cv2.VideoWriter_fourcc(*cc),
                                  round(float(fps or 18.0), 3) or 18.0, (w, h))
        if not self.cv.isOpened():
            raise RuntimeError("cv2.VideoWriter could not open the file "
                               "(codec, path or drive?)")
        self.how = f"cv2 {cc}"

    def write(self, rgb):
        if (rgb.shape[1], rgb.shape[0]) != self.size:
            rgb = cv2.resize(rgb, self.size, interpolation=cv2.INTER_AREA)
        bgr = np.ascontiguousarray(cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
        self.cv.write(bgr)
        self.n += 1

    def close(self):
        if self.cv is None:
            return
        self.cv.release()
        self.cv = None
        if self.n:
            self.verified = read_back(self.path, self.n)

class SeqOut:

    def __init__(self, path, w, h, fps, status=print):
        self.dir = self.path = os.path.normpath(
            os.path.splitext(path)[0] + "_frames")
        os.makedirs(self.dir, exist_ok=True)
        self.out = os.path.splitext(path)[0] + ".mp4"
        self.fps, self.n = float(fps or 18.0), 0
        self.how = "PNG sequence"

    def write(self, rgb):
        cv2.imwrite(os.path.join(self.dir, f"frame_{self.n:06d}.png"),
                    cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
        self.n += 1

    def cmd(self):
        args = [cineio.tool("ffmpeg") or "ffmpeg", "-framerate",
                f"{self.fps:g}", "-i",
                os.path.join(self.dir, "frame_%06d.png")] + X264_ARGS + \
               ["-y", self.out]
        return " ".join(f'"{a}"' if " " in a else a for a in args)

    def close(self):
        if self.n:
            print("\nEncode the sequence with:\n  " + self.cmd() + "\n")

class Source:

    def __init__(self, path, layout):
        self.path = path
        self.layout = layout
        self.containers = layout.containers
        if not self.containers:
            raise ValueError("neither an image folder, nor a video file, nor a "
                             "project folder with such containers below it")
        self.positional = layout.has_video
        self.notes = []
        if not self.positional:
            issues = cinemedia.check(layout)
            bad = [i for i in issues if i.kind in ("no_number", "duplicate", "overlap")]
            if bad:
                raise ValueError("the frame numbers are not unique -- frames "
                                 "cannot be paired:\n  "
                                 + "\n  ".join(i.message for i in bad))
            self.notes = [i.message for i in issues]
        self._video = {}
        self.fps = 18.0
        entries, numbers = [], []
        for ci, c in enumerate(self.containers):
            if c.kind == "video":
                src = fcore.open_source(c.path)
                self._video[ci] = src
                if ci == min(self._video):
                    self.fps = float(getattr(src, "fps", 0) or 18.0)
                entries += [(ci, k) for k in range(len(src))]
            else:
                entries += [(ci, k) for k in range(len(c))]
                numbers += c.numbers
        if self.positional:
            numbers = list(range(len(entries)))
        else:
            order = sorted(range(len(entries)), key=numbers.__getitem__)
            entries = [entries[i] for i in order]
            numbers = [numbers[i] for i in order]
        if not entries:
            raise ValueError(f"no frames in {path}")
        self.entries, self.numbers = entries, numbers
        self.index_of = {n: i for i, n in enumerate(numbers)}
        self.n = len(entries)
        self.record = self._read_record()
        h, w = self._read(0).shape[:2]
        self.size = (w, h)
        self._start_reader()

    @property
    def kind(self):
        if self.layout.mode == "project":
            return "project"
        return self.containers[0].kind

    def _read(self, i):
        ci, k = self.entries[i]
        if ci in self._video:
            return to_u8(self._video[ci][k])
        return raw_to_u8(cinemedia.read_frame(self.containers[ci].files[k]))

    def _read_record(self):
        if self.layout.mode != "flat":
            return None
        p = cineio.record_path(self.path)
        if not os.path.isfile(p):
            return None
        try:
            with open(p) as fh:
                return json.load(fh)
        except Exception:
            return None

    @property
    def frame_start(self):
        r = (self.record or {}).get("_run", {})
        fr = r.get("frame_range")
        return int(fr[0]) if fr else 0

    @property
    def name(self):
        p = self.path.rstrip("\\/")
        return os.path.basename(p) if os.path.isdir(p) \
            else os.path.splitext(os.path.basename(p))[0]

    U8_KEEP = 6

    def _start_reader(self):
        self._lock = threading.Lock()
        self._u8 = OrderedDict()
        self._pending = {}
        self.read_ms = None
        self._exec = ThreadPoolExecutor(max_workers=1)

    def _load(self, i):
        try:
            t0 = time.perf_counter()
            img = self._read(i)
            dt = (time.perf_counter() - t0) * 1000.0
            self.read_ms = dt if self.read_ms is None else \
                0.7 * self.read_ms + 0.3 * dt
            with self._lock:
                self._u8[i] = img
                self._u8.move_to_end(i)
                while len(self._u8) > self.U8_KEEP:
                    self._u8.popitem(last=False)
            return img
        finally:
            with self._lock:
                self._pending.pop(i, None)

    def frame_async(self, i):
        with self._lock:
            hit = None
            if 0 <= i < self.n:
                hit = self._u8.get(i)
                if hit is not None:
                    self._u8.move_to_end(i)
            if hit is not None or not (0 <= i < self.n):
                f = Future()
                f.set_result(hit)
                return f
            f = self._pending.get(i)
            if f is None:
                f = self._exec.submit(self._load, i)
                self._pending[i] = f
            return f

    def frame(self, i):
        return self.frame_async(i).result()

    def prefetch(self, i):
        if not (0 <= i < self.n):
            return
        with self._lock:
            for k in [k for k in self._pending if k != i]:
                if self._pending[k].cancel():
                    del self._pending[k]
        self.frame_async(i)

    def close(self):
        try:
            self._exec.shutdown(wait=True, cancel_futures=True)
        except Exception:
            pass
        for src in self._video.values():
            try:
                src.close()
            except Exception:
                pass

class Canvas(QWidget):

    ZOOMS = (0.0, 1.0, 2.0, 4.0)

    bDragStart = pyqtSignal()
    bShift = pyqtSignal(float, float)
    bZoom = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(320, 200)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._img = None
        self._pix = None
        self._pix_key = None
        self.paint_ms = 0.0
        self.zoom_i = 0
        self.pan = QPoint(0, 0)
        self._drag = None
        self._bdrag = None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

    def set_image(self, rgb):
        self._img = rgb
        self._pix = self._pix_key = None
        self.update()

    def scale(self):
        if self._img is None:
            return 1.0
        z = self.ZOOMS[self.zoom_i]
        if z > 0:
            return z
        h, w = self._img.shape[:2]
        return min(self.width() / w, self.height() / h)

    def _dpr(self):
        try:
            return float(self.devicePixelRatioF())
        except Exception:
            return 1.0

    def _pixmap(self, s):
        h, w = self._img.shape[:2]
        tw, th = w, h
        if s < 1.0:
            dpr = self._dpr()
            tw = max(1, int(round(w * s * dpr)))
            th = max(1, int(round(h * s * dpr)))
            if tw >= w:
                tw, th = w, h
        if self._pix_key != (tw, th):
            src = self._img if (tw, th) == (w, h) else \
                cv2.resize(self._img, (tw, th), interpolation=cv2.INTER_AREA)
            buf = np.ascontiguousarray(src)
            self._pix = QPixmap.fromImage(
                QImage(buf.data, tw, th, 3 * tw, QImage.Format_RGB888))
            self._pix_key = (tw, th)
        return self._pix, tw, th

    def paintEvent(self, ev):
        t0 = time.perf_counter()
        p = QPainter(self)
        p.fillRect(self.rect(), Qt.black)
        if self._img is None:
            p.setPen(Qt.gray)
            p.drawText(self.rect(), Qt.AlignCenter,
                       "\u2191  Source A and B are set in the two boxes above  \u2191\n\n"
                       "drop an image folder or a video file there -- or use \u2026\n"
                       "B is optional: with A alone, compareQt plays A")
            return
        s = self.scale()
        h0, w0 = self._img.shape[:2]
        pix, tw, th = self._pixmap(s)
        if (tw, th) != (w0, h0):
            dpr = self._dpr()
            w, h = tw / dpr, th / dpr
        else:
            w, h = w0 * s, h0 * s
        x = (self.width() - w) / 2 + (self.pan.x() if self.zoom_i else 0)
        y = (self.height() - h) / 2 + (self.pan.y() if self.zoom_i else 0)
        p.setRenderHint(QPainter.SmoothPixmapTransform, s < 1.0)
        p.drawPixmap(QRectF(x, y, w, h), pix, QRectF(0, 0, tw, th))
        p.end()
        self.paint_ms = (time.perf_counter() - t0) * 1000.0

    def wheelEvent(self, ev):
        d = 1 if ev.angleDelta().y() > 0 else -1
        if ev.modifiers() & Qt.ControlModifier:
            self.bZoom.emit(d)
            return
        self.zoom_i = max(0, min(len(self.ZOOMS) - 1, self.zoom_i + d))
        if self.zoom_i == 0:
            self.pan = QPoint(0, 0)
        self.update()

    def mousePressEvent(self, ev):
        self.setFocus()
        if ev.button() != Qt.LeftButton:
            return
        if ev.modifiers() & Qt.ControlModifier:
            self._bdrag = ev.pos()
            self.bDragStart.emit()
            return
        self._drag = ev.pos() - self.pan

    def mouseMoveEvent(self, ev):
        if self._bdrag is not None:
            d = ev.pos() - self._bdrag
            s = self.scale() or 1.0
            self.bShift.emit(d.x() / s, d.y() / s)
        elif self._drag is not None and self.zoom_i:
            self.pan = ev.pos() - self._drag
            self.update()

    def mouseReleaseEvent(self, ev):
        self._drag = None
        self._bdrag = None

    def mouseDoubleClickEvent(self, ev):
        self.zoom_i = 1 if self.zoom_i == 0 else 0
        self.pan = QPoint(0, 0)
        self.update()

class DropBox(QGroupBox):
    HINT = "drop an image folder (TIFF/JPG/PNG) or a video file here"
    EMPTY_CSS = ("color: #d8dde3; border: 2px dashed #8a96a8; border-radius: 5px;"
                 " padding: 6px 8px; background: #2a2f37;")
    HOT_CSS = ("color: #ffffff; border: 2px solid #5b9ae0; border-radius: 5px;"
               " padding: 6px 8px; background: #2f4a68;")
    FULL_CSS = "border: 2px solid transparent; padding: 6px 8px;"

    def __init__(self, letter, on_path, on_clear=None, parent=None):
        super().__init__(f"Source {letter}", parent)
        self.on_path = on_path
        self.setAcceptDrops(True)
        lay = QVBoxLayout(self)
        row = QHBoxLayout()
        self.path_lbl = QLabel(self.HINT)
        self.path_lbl.setStyleSheet(self.EMPTY_CSS)
        self.path_lbl.setWordWrap(True)
        row.addWidget(self.path_lbl, 1)
        b = QPushButton("\u2026")
        b.setFixedWidth(28)
        b.setToolTip("browse")
        b.clicked.connect(self._browse)
        row.addWidget(b)
        if on_clear is not None:
            b = QPushButton("\u00d7")
            b.setFixedWidth(28)
            b.setToolTip("unload this source" + (" -- compareQt then plays A alone"
                                                 if letter == "B" else ""))
            b.clicked.connect(on_clear)
            row.addWidget(b)
        lay.addLayout(row)
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("title"))
        self.title = QLineEdit()
        row2.addWidget(self.title, 1)
        lay.addLayout(row2)

    def dragEnterEvent(self, ev):
        if ev.mimeData().hasUrls():
            ev.acceptProposedAction()
            self.path_lbl.setStyleSheet(self.HOT_CSS)

    def dragLeaveEvent(self, ev):
        self._restyle()

    def _restyle(self):
        empty = self.path_lbl.text() == self.HINT
        self.path_lbl.setStyleSheet(self.EMPTY_CSS if empty else self.FULL_CSS)

    def dropEvent(self, ev):
        self._restyle()
        for url in ev.mimeData().urls():
            p = url.toLocalFile()
            if p:
                if os.path.isfile(p) and p.lower().endswith(IMAGE_EXTS):
                    p = os.path.dirname(p)
                self.on_path(p)
                break

    def _browse(self):
        exts = VIDEO_EXTS + IMAGE_EXTS
        pat = " ".join(f"*{e} *{e.upper()}" for e in exts)
        p, _f = QFileDialog.getOpenFileName(
            self, "Video file (for an image folder, drop it or pick any "
                  "file in it)",
            "", f"Video or images ({pat});;All files (*)")
        if not p:
            return
        if p.lower().endswith(IMAGE_EXTS):
            p = os.path.dirname(p)
        self.on_path(p)

    def set_path(self, p):
        self.path_lbl.setText(p if p else self.HINT)
        self._restyle()

class Main(QMainWindow):
    NAV_STEP = {Qt.NoModifier: 1, Qt.ShiftModifier: 10, Qt.ControlModifier: 100}
    PLAY_TXT = {"rev": "\u25c0", "stop": "\u25a0", "fwd": "\u25b6"}

    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"compareQt {VERSION}")
        self.a = None
        self.b = None
        self.pairs = []
        self._paired = False
        self.idx = 0
        self._cancel = False
        self._rendering = False
        self.settings = self._load_settings()
        self._play_dir, self._play_speed = 0, 1
        self._play_t0, self._play_n = 0.0, 0
        self._skipped = 0
        self._tm = {}
        self._bdrag0 = (0.0, 0.0)
        self._ahead = 1
        self._play_next, self._stride = 1, 1
        self._build()
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._tick)
        self._apply_settings()

    def _build(self):
        root = QWidget()
        self.setCentralWidget(root)
        v = QVBoxLayout(root)

        self.canvas = Canvas()
        self.canvas.bDragStart.connect(self._b_drag_start)
        self.canvas.bShift.connect(self._b_drag)
        self.canvas.bZoom.connect(self._b_zoom)

        top = QHBoxLayout()
        self.box_a = DropBox("A", lambda p: self._load("a", p), lambda: self._unload("a"))
        self.box_b = DropBox("B", lambda p: self._load("b", p), lambda: self._unload("b"))
        for box in (self.box_a, self.box_b):
            box.title.textChanged.connect(self._redraw)
            box.title.returnPressed.connect(self.canvas.setFocus)
            box.title.setToolTip("Enter hands the keyboard back to the picture.")
        top.addWidget(self.box_a, 1)
        top.addWidget(self.box_b, 1)
        v.addLayout(top)

        mid = QHBoxLayout()
        mid.addWidget(self.canvas, 1)

        side = QVBoxLayout()
        g = QGroupBox("Layout")
        gl = QVBoxLayout(g)
        self.layout_group = QButtonGroup(self)
        for i, (key, label) in enumerate(LAYOUTS):
            rb = QRadioButton(label)
            rb.setProperty("key", key)
            self.layout_group.addButton(rb, i)
            gl.addWidget(rb)
        self.layout_group.buttons()[2].setChecked(True)
        self.layout_group.buttonClicked.connect(lambda _b: self._redraw())
        self.cb_swap = QCheckBox("swap A and B")
        self.cb_swap.setToolTip("Put B on the left (or on top). Swapped before "
                                "the halves are cut, so a split stays a split.")
        self.cb_swap.toggled.connect(self._redraw)
        gl.addWidget(self.cb_swap)
        side.addWidget(g)

        g = QGroupBox("Difference")
        gl = QHBoxLayout(g)
        gl.addWidget(QLabel("amplify \u00d7"))
        self.diff_scaler = QSpinBox()
        self.diff_scaler.setRange(1, 40)
        self.diff_scaler.setValue(DIFF_SCALER)
        self.diff_scaler.setToolTip("How much the A-B difference is amplified "
                                    "around mid grey. 6 is noiseDiff's value.")
        self.diff_scaler.valueChanged.connect(self._redraw)
        gl.addWidget(self.diff_scaler, 1)
        side.addWidget(g)

        g = QGroupBox("Source B: offset and alignment")
        gl = QGridLayout(g)
        gl.addWidget(QLabel("frame"), 0, 0)
        self.offset = QSpinBox()
        self.offset.setRange(-100000, 100000)
        self.offset.setToolTip("B frame = A frame + offset.\n"
                               "Proposed from the run log beside B, if there is one.")
        self.offset.valueChanged.connect(self._offset_changed)
        gl.addWidget(self.offset, 0, 1)
        self.offset_note = QLabel("")
        self.offset_note.setStyleSheet("color: #8a9099")
        gl.addWidget(self.offset_note, 0, 2)

        def dsb(lo, hi, step, dec, val, tip):
            sb = QDoubleSpinBox()
            sb.setRange(lo, hi)
            sb.setDecimals(dec)
            sb.setSingleStep(step)
            sb.setValue(val)
            sb.setToolTip(tip)
            sb.setKeyboardTracking(False)
            sb.valueChanged.connect(self._geom_changed)
            return sb

        tip_drag = "\nIn the picture: Ctrl+drag moves B, Ctrl+wheel zooms B."
        tip_big = "\nShift+wheel: steps of %g."
        self.sp_bscale = dsb(0.5, 2.0, 0.01, 3, 1.0,
                             "Zoom of B about the image centre.\n"
                             "Arrows and wheel step 0.01; type for finer values."
                             + tip_big % BIG_STEP["zoom"] + tip_drag)
        self.sp_bdx = dsb(-4000.0, 4000.0, 0.5, 1, 0.0,
                          "Shift of B to the right, in pixels of A."
                          + tip_big % BIG_STEP["shift"] + tip_drag)
        self.sp_bdy = dsb(-4000.0, 4000.0, 0.5, 1, 0.0,
                          "Shift of B downwards, in pixels of A."
                          + tip_big % BIG_STEP["shift"] + tip_drag)
        self._big_step = {self.sp_bscale: BIG_STEP["zoom"],
                          self.sp_bdx: BIG_STEP["shift"], self.sp_bdy: BIG_STEP["shift"]}
        for sb in self._big_step:
            sb.installEventFilter(self)
        self.sp_brot = dsb(-2.0, 2.0, 0.05, 2, 0.0,
                           "Rotation of B about the image centre, in degrees;\n"
                           "positive = counter-clockwise.")
        for r, (lbl, sb) in enumerate((("zoom ×", self.sp_bscale),
                                       ("shift x", self.sp_bdx),
                                       ("shift y", self.sp_bdy),
                                       ("rotate °", self.sp_brot)), 1):
            gl.addWidget(QLabel(lbl), r, 0)
            gl.addWidget(sb, r, 1)
        b = QPushButton("reset")
        b.setToolTip("Zoom 1, no shift, no rotation (the frame offset stays).")
        b.clicked.connect(self._b_reset)
        gl.addWidget(b, 1, 2)
        self.btn_boff = b = QPushButton("off")
        b.setCheckable(True)
        b.setStyleSheet("QPushButton:checked { background: #ff8c28; color: black; }")
        b.setToolTip("Switch the alignment of B off for a moment (B only scaled to the\n"
                     "size of A); the values stay. Changing any of them switches it on again.")
        b.toggled.connect(self._b_off_toggled)
        gl.addWidget(b, 2, 2)
        gl.setColumnStretch(2, 1)
        side.addWidget(g)

        g = QGroupBox("Output folder")
        gl = QHBoxLayout(g)
        self.out_dir = QLineEdit()
        self.out_dir.setPlaceholderText("next to source A")
        self.out_dir.setToolTip("Where snapshots (p) and rendered videos go.\n"
                                "Empty: a _snapshots folder next to source A, "
                                "and the render dialog starts beside A.")
        self.out_dir.returnPressed.connect(self.canvas.setFocus)
        gl.addWidget(self.out_dir, 1)
        b = QPushButton("\u2026")
        b.setFixedWidth(28)
        b.clicked.connect(self._browse_out)
        gl.addWidget(b)
        side.addWidget(g)

        g = QGroupBox("Export")
        gl = QVBoxLayout(g)
        self.cb_codec = QComboBox()
        for key, label in CODECS:
            self.cb_codec.addItem(label, key)
        gl.addWidget(self.cb_codec)
        self.cb_height = QComboBox()
        for key, label in HEIGHTS:
            self.cb_height.addItem(label, key)
        self.cb_height.setToolTip("Original keeps the grain; a smaller height "
                                  "averages fine residual grain away, and the "
                                  "difference shows less.")
        self.cb_codec.setToolTip(
            "AVI / MJPG          every frame a JPEG, ~95 %\n"
            "MP4 / H.264        via ffmpeg (libx264, grain-tuned) -- plays in\n"
            "                          browsers; without ffmpeg: cv2 mp4v, which does not\n"
            "PNG sequence   lossless, plus an ffmpeg line on the console")
        gl.addWidget(self.cb_height)
        self.btn_render = QPushButton("Render \u2026")
        self.btn_render.clicked.connect(self._render_or_cancel)
        gl.addWidget(self.btn_render)
        self.progress = QProgressBar()
        self.progress.setTextVisible(True)
        self.progress.setFormat("%v / %m")
        self.progress.hide()
        gl.addWidget(self.progress)
        side.addWidget(g)
        side.addStretch(1)
        w = QWidget()
        w.setLayout(side)
        w.setFixedWidth(270)
        mid.addWidget(w)
        v.addLayout(mid, 1)

        nav = QHBoxLayout()
        b = QPushButton("<")
        b.setFixedWidth(30)
        b.clicked.connect(lambda: self._step(-1))
        nav.addWidget(b)
        self.slider = QSlider(Qt.Horizontal)
        self.slider.sliderPressed.connect(self._play_stop)
        self.slider.valueChanged.connect(self._goto)
        nav.addWidget(self.slider, 1)
        b = QPushButton(">")
        b.setFixedWidth(30)
        b.clicked.connect(lambda: self._step(1))
        nav.addWidget(b)
        self.lbl_frame = QLabel("0 / 0")
        self.lbl_frame.setMinimumWidth(90)
        nav.addWidget(self.lbl_frame)
        self.btn_play = {}
        for key, tip in (("rev", "Play backwards (j); again: 2x, 4x"),
                         ("stop", "Stop (k)"),
                         ("fwd", "Play forwards (l, space); again: 2x, 4x")):
            b = QPushButton(self.PLAY_TXT[key])
            b.setFixedWidth(52)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False, k=key: self._play_cmd(k))
            nav.addWidget(b)
            self.btn_play[key] = b
        self.cb_loop = QCheckBox("loop")
        self.cb_loop.setToolTip("Play the overlap of A and B round and round, "
                                "in either direction.")
        nav.addWidget(self.cb_loop)
        v.addLayout(nav)

        hint = QLabel("\u2190/\u2192 frame \u00b7 Shift \u00b110 \u00b7 Ctrl \u00b1100 "
                      "\u00b7 Home/End \u00b7 Up/Down: A \u21c4 B \u00b7 1\u20267: layout \u00b7 j/k/l: play back / "
                      "stop / play (again: 2\u00d7, 4\u00d7) \u00b7 space: play / pause "
                      "\u00b7 p: snapshot \u00b7 wheel: zoom \u00b7 double-click: fit / 1x "
                      "\u00b7 Ctrl+drag / Ctrl+wheel: move / zoom B "
                      "\u00b7 Esc: cancel render")
        hint.setStyleSheet("color: #8a9099")
        v.addWidget(hint)
        self.status = self.statusBar()

        for wdg in root.findChildren((QPushButton, QComboBox, QRadioButton,
                                      QCheckBox, QSlider)):
            wdg.setFocusPolicy(Qt.NoFocus)
        for sb in (self.offset, self.diff_scaler, self.sp_bscale,
                   self.sp_bdx, self.sp_bdy, self.sp_brot):
            sb.setFocusPolicy(Qt.ClickFocus)
            sb.installEventFilter(self)
            sb.lineEdit().installEventFilter(self)
        self.canvas.setFocus()

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.Wheel and obj in getattr(self, "_big_step", {}) \
                and ev.modifiers() & Qt.ShiftModifier:
            d = ev.angleDelta()
            v = d.y() if d.y() else d.x()
            if v:
                obj.setValue(obj.value() + (1 if v > 0 else -1) * self._big_step[obj])
            return True
        if ev.type() == QEvent.KeyPress and ev.key() in (
                Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            sb = obj if isinstance(obj, QAbstractSpinBox) else obj.parent()
            if isinstance(sb, QAbstractSpinBox):
                sb.interpretText()
                self.canvas.setFocus()
                if ev.key() == Qt.Key_Space:
                    self._play_cmd("toggle")
                return True
        return super().eventFilter(obj, ev)

    def keyPressEvent(self, ev):
        k = ev.key()
        if k == Qt.Key_Escape and self._rendering:
            self._cancel = True
            return
        if k in (Qt.Key_Left, Qt.Key_Right, Qt.Key_Home, Qt.Key_End,
                 Qt.Key_PageUp, Qt.Key_PageDown):
            self._play_stop()
        if k in (Qt.Key_Left, Qt.Key_Right):
            mods = ev.modifiers() & (Qt.ShiftModifier | Qt.ControlModifier)
            step = self.NAV_STEP.get(mods, 1)
            self._goto(self.idx + (step if k == Qt.Key_Right else -step))
        elif k == Qt.Key_Home:
            self._goto(self._range()[0])
        elif k == Qt.Key_End:
            self._goto(self._range()[1])
        elif k == Qt.Key_PageUp:
            self._goto(self.idx - 10)
        elif k == Qt.Key_PageDown:
            self._goto(self.idx + 10)
        elif k == Qt.Key_Space:
            self._play_cmd("toggle")
        elif k == Qt.Key_L:
            self._play_cmd("fwd")
        elif k == Qt.Key_J:
            self._play_cmd("rev")
        elif k == Qt.Key_K:
            self._play_cmd("stop")
        elif Qt.Key_1 <= k < Qt.Key_1 + len(LAYOUTS):
            self._set_layout(LAYOUTS[k - Qt.Key_1][0])
        elif k in (Qt.Key_Up, Qt.Key_Down):
            cur = self._layout()
            if cur in ("a", "b"):
                self._set_layout("b" if cur == "a" else "a")
            else:
                self._set_layout("a" if k == Qt.Key_Up else "b")
        elif k == Qt.Key_P:
            self._snapshot()
        else:
            super().keyPressEvent(ev)

    def _snapshot(self):
        img = self._composed(self.idx)
        if img is None:
            return
        d = self._out_folder("_snapshots")
        os.makedirs(d, exist_ok=True)
        na, nb = self._numbers(self.idx)
        stem = f"cmp_{self._layout()}_A{na:08d}" + (f"_B{nb:08d}" if nb is not None else "")
        path = os.path.join(d, stem + ".png")
        k = 1
        while os.path.exists(path):
            path = os.path.join(d, f"{stem}_{k}.png")
            k += 1
        cv2.imwrite(path, cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
        self.status.showMessage(f"snapshot -> {path}")

    def _load(self, which, path):
        layout = cinemedia.scan(path)
        if layout.mode == "loose":
            box = QMessageBox(self)
            box.setWindowTitle("compareQt")
            box.setIcon(QMessageBox.Warning)
            box.setText(layout.loose_message())
            b_flat = box.addButton(f"Use only the {len(layout.loose)} frame(s) "
                                   f"in the folder", QMessageBox.AcceptRole)
            b_cancel = box.addButton(QMessageBox.Cancel)
            box.setDefaultButton(b_cancel)
            box.exec_()
            if box.clickedButton() is not b_flat:
                return
            layout = layout.as_flat()
        try:
            src = Source(path, layout)
        except Exception as e:
            QMessageBox.warning(self, "compareQt", f"Cannot open {path}:\n{e}")
            return
        old = getattr(self, which)
        if old is not None:
            old.close()
        setattr(self, which, src)
        box = self.box_a if which == "a" else self.box_b
        box.set_path(path)
        self.settings[f"path_{which}"] = path
        self._propose_offset()
        self._sync_range()
        self._redraw()

    def _unload(self, which):
        src = getattr(self, which)
        if src is None:
            return
        self._play_stop()
        src.close()
        setattr(self, which, None)
        (self.box_a if which == "a" else self.box_b).set_path(None)
        self.settings.pop(f"path_{which}", None)
        self.offset_note.setText("")
        self._sync_range()
        self._redraw()
        self.canvas.setFocus()

    def _propose_offset(self):
        if self.a is None or self.b is None:
            return
        if self.b.record is None and self.a.record is None:
            self.offset_note.setText("")
            return
        pos = self.b.frame_start - self.a.frame_start
        if not (0 <= pos < self.a.n):
            self.offset_note.setText("")
            return
        off = self.b.numbers[0] - self.a.numbers[pos]
        self.offset.blockSignals(True)
        self.offset.setValue(off)
        self.offset.blockSignals(False)
        self.offset_note.setText("from run log")

    def _make_pairs(self):
        self.pairs, self._paired = [], False
        if self.a is None:
            return
        if self.b is not None:
            off = self.offset.value()
            idx = self.b.index_of
            self.pairs = [(i, idx[n + off]) for i, n in enumerate(self.a.numbers)
                          if n + off in idx]
            self._paired = bool(self.pairs)
        if not self.pairs:
            self.pairs = [(i, None) for i in range(self.a.n)]

    def _numbers(self, k):
        ia, ib = self.pairs[k]
        return self.a.numbers[ia], (self.b.numbers[ib] if ib is not None else None)

    @staticmethod
    def _num_text(src, n):
        return f"pos {n}" if src.positional else f"frame {n}"

    def _range(self):
        return 0, max(0, len(self.pairs) - 1)

    def _has_overlap(self):
        return self._paired

    def _offset_changed(self, *_):
        self.offset_note.setText("")
        self._sync_range()
        self._redraw()

    def _sync_range(self):
        keep = getattr(self, "_cur_a_num", None)
        self._make_pairs()
        if keep is not None and self.pairs:
            self.idx = next((k for k, (ia, _ib) in enumerate(self.pairs)
                             if self.a.numbers[ia] >= keep), len(self.pairs) - 1)
        lo, hi = self._range()
        self.slider.blockSignals(True)
        self.slider.setRange(lo, hi)
        self.idx = max(lo, min(hi, self.idx))
        self.slider.setValue(self.idx)
        self.slider.blockSignals(False)
        title = f"compareQt {VERSION}"
        if self.a:
            title += f" -- {self.a.name}"
            if self.b:
                title += f" vs {self.b.name}"
            title += f"  ({self.a.n} frames, {self.a.size[0]}x{self.a.size[1]})"
        self.setWindowTitle(title)

    def _layout(self):
        return self.layout_group.checkedButton().property("key")

    def _set_layout(self, key):
        for rb in self.layout_group.buttons():
            if rb.property("key") == key:
                rb.setChecked(True)
        self._redraw()

    def _b_values(self):
        return (self.sp_bscale.value(), self.sp_bdx.value(),
                self.sp_bdy.value(), self.sp_brot.value())

    def _b_geom(self):
        if self.btn_boff.isChecked():
            return (1.0, 0.0, 0.0, 0.0)
        return self._b_values()

    def _b_off_toggled(self, _on):
        self._redraw()
        self.canvas.setFocus()

    def _b_on(self):
        if self.btn_boff.isChecked():
            self.btn_boff.blockSignals(True)
            self.btn_boff.setChecked(False)
            self.btn_boff.blockSignals(False)

    def _set_b_geom(self, scale=None, dx=None, dy=None, rot=None):
        self._b_on()
        for sb, v in ((self.sp_bscale, scale), (self.sp_bdx, dx),
                      (self.sp_bdy, dy), (self.sp_brot, rot)):
            if v is not None:
                sb.blockSignals(True)
                sb.setValue(v)
                sb.blockSignals(False)
        self._redraw()

    def _geom_changed(self, *_):
        self._b_on()
        self._redraw()

    def _b_reset(self):
        self._set_b_geom(1.0, 0.0, 0.0, 0.0)
        self.canvas.setFocus()

    def _b_drag_start(self):
        self._bdrag0 = (self.sp_bdx.value(), self.sp_bdy.value())

    def _b_drag(self, tx, ty):
        self._set_b_geom(dx=self._bdrag0[0] + tx, dy=self._bdrag0[1] + ty)

    def _b_zoom(self, d):
        sb = self.sp_bscale
        sb.setValue(sb.value() + d * sb.singleStep())

    def _frames(self, k):
        if self.a is None or not self.pairs:
            return None, None
        t0 = time.perf_counter()
        i, j = self.pairs[k]
        fa = self.a.frame_async(i)
        fb = self.b.frame_async(j) if self.b is not None and j is not None else None
        a = fa.result()
        raw = fb.result() if fb is not None else None
        nk = k + self._ahead
        if 0 <= nk < len(self.pairs):
            ni, nj = self.pairs[nk]
            self.a.prefetch(ni)
            if self.b is not None and nj is not None:
                self.b.prefetch(nj)
        t1 = time.perf_counter()
        b = place_b(raw, self.a.size, *self._b_geom()) \
            if raw is not None else None
        self._tm["load"] = (t1 - t0) * 1000.0
        self._tm["align"] = (time.perf_counter() - t1) * 1000.0
        return a, b

    def _composed(self, i):
        a, b = self._frames(i)
        if a is None:
            return None
        t0 = time.perf_counter()
        img = self._compose_ab(a, b)
        self._tm["compose"] = (time.perf_counter() - t0) * 1000.0
        return img

    def _compose_ab(self, a, b):
        ta, tb = self.box_a.title.text(), self.box_b.title.text()
        swapped = False
        if self.cb_swap.isChecked():
            if b is not None:
                a, b = b, a
                ta, tb = tb, ta
                swapped = True
        return compose(self._layout(), a, b, ta, tb, self.diff_scaler.value(),
                       swapped)

    def _redraw(self, *_):
        self.canvas.set_image(self._composed(self.idx))
        if self.a is None or not self.pairs:
            self.lbl_frame.setText("0 / 0")
            return
        na, nb = self._numbers(self.idx)
        self._cur_a_num = na
        self.lbl_frame.setText(f"{self.idx + 1} / {len(self.pairs)}")
        msg = f"A {self._num_text(self.a, na)}"
        if self.b:
            msg += f"  \u00b7  B {self._num_text(self.b, nb)}" if nb is not None \
                else "  \u00b7  B none"
            if self._has_overlap():
                msg += (f"  \u00b7  {len(self.pairs)} common frames "
                        f"(A {self.a.n}, B {self.b.n})")
            else:
                msg += "  \u00b7  no common frame numbers at this offset"
        notes = [f"{w}: {t}" for w, x in (("A", self.a), ("B", self.b))
                 if x is not None for t in x.notes]
        if notes and not self._play_dir:
            msg += "  \u00b7  NOTE " + "; ".join(notes)
        if self._play_dir and self._tm:
            t = self._tm
            rd = "/".join(f"{x.read_ms:.0f}" if x.read_ms else "-"
                          for x in (self.a, self.b) if x is not None)
            msg += (f"  \u00b7  ms: read A/B {rd}, wait {t.get('load', 0):.0f}, "
                    f"align {t.get('align', 0):.0f}, "
                    f"compose {t.get('compose', 0):.0f}, "
                    f"draw {self.canvas.paint_ms:.0f}"
                    f"  \u00b7  stride {self._stride}, skipped {self._skipped}")
        self.status.showMessage(msg)

    def _goto(self, i):
        lo, hi = self._range()
        i = max(lo, min(hi, i)) if self.a else 0
        if i == self.idx and self.slider.value() == i:
            return
        if not self._play_dir and i != self.idx:
            self._ahead = 1 if i > self.idx else -1
        self.idx = i
        self.slider.blockSignals(True)
        self.slider.setValue(i)
        self.slider.blockSignals(False)
        self._redraw()

    def _step(self, d):
        self._play_stop()
        self._goto(self.idx + d)

    def _play_cmd(self, cmd):
        if self.a is None or self._rendering:
            return
        if cmd == "stop":
            self._play_stop()
        elif cmd == "toggle":
            if self._play_dir:
                self._play_stop()
            else:
                self._play_start(1, 1)
        else:
            d = 1 if cmd == "fwd" else -1
            self._play_start(d, min(4, self._play_speed * 2) if self._play_dir == d else 1)

    def _play_show(self):
        for key, b in self.btn_play.items():
            on = (key == "fwd" and self._play_dir > 0) or (key == "rev" and self._play_dir < 0)
            sp = f" {self._play_speed}\u00d7" if on and self._play_speed > 1 else ""
            b.setText(self.PLAY_TXT[key] + sp)
            b.setStyleSheet("color: #ffb000; font-weight: bold;" if on else "")

    def _play_start(self, d, speed):
        self._play_dir, self._play_speed = d, speed
        self._play_t0, self._play_n, self._skipped = time.perf_counter(), 0, 0
        self._play_next, self._stride = 1, 1
        self._play_show()
        self._timer.start(0)

    def _play_stop(self):
        if not self._play_dir:
            return
        self._play_dir, self._play_speed = 0, 1
        self._timer.stop()
        self._play_show()

    def _stride_now(self, period):
        reads = [s.read_ms or 0.0 for s in (self.a, self.b) if s is not None]
        main = (self._tm.get("align", 0.0) + self._tm.get("compose", 0.0)
                + self.canvas.paint_ms)
        cost = max(reads + [main]) / 1000.0
        return max(1, math.ceil(cost / period - 0.05))

    def _tick(self):
        if not self._play_dir or self.a is None:
            return
        period = 1.0 / max(1.0, self.a.fps)
        el = time.perf_counter() - self._play_t0
        due = int(el / period)
        if due < self._play_next:
            self._timer.start(max(0, math.ceil(
                (self._play_next * period - el) * 1000.0)))
            return
        k = due - self._play_n
        self._play_n = due
        self._stride = self._stride_now(period)
        self._play_next = due + self._stride
        self._skipped = (k - 1) * self._play_speed
        step = self._play_dir * self._play_speed
        self._ahead = step * self._stride
        lo, hi = self._range()
        nxt = self.idx + step * k
        if not (lo <= nxt <= hi):
            if self.cb_loop.isChecked() and hi > lo:
                nxt = lo + (nxt - lo) % (hi - lo + 1)
            else:
                end = hi if self._play_dir > 0 else lo
                self._goto(end)
                self._play_stop()
                return
        self._goto(nxt)
        el = time.perf_counter() - self._play_t0
        self._timer.start(max(0, math.ceil(
            (self._play_next * period - el) * 1000.0)))

    def _browse_out(self):
        p = QFileDialog.getExistingDirectory(self, "Output folder",
                                             self.out_dir.text() or "")
        if p:
            self.out_dir.setText(p)
        self.canvas.setFocus()

    def _out_folder(self, sub=None):
        d = self.out_dir.text().strip()
        if d and os.path.isdir(d):
            return os.path.join(d, sub) if sub else d
        base = self.a.path.rstrip("\\/")
        base = base if os.path.isdir(base) else os.path.dirname(base)
        return os.path.join(base, sub) if sub else base

    def _render_or_cancel(self):
        if self._rendering:
            self._cancel = True
        else:
            self._render()

    def _render(self):
        if self.a is None or self.b is None:
            QMessageBox.information(self, "compareQt", "Two sources are needed.")
            return
        self._play_stop()
        codec = self.cb_codec.currentData()
        height_key = self.cb_height.currentData()
        ext, flt, what = {
            "avi": (".avi", "AVI video (*.avi)", "Render to"),
            "mp4": (".mp4", "MP4 video (*.mp4)", "Render to"),
            "png": ("", "All files (*)", "Render to (a _frames folder is "
                                         "created beside this name)"),
        }[codec]
        start = os.path.join(self._out_folder(), f"{self.a.name}_compare{ext}")
        out, _f = QFileDialog.getSaveFileName(self, what, start, flt)
        if not out:
            return
        if ext and not out.lower().endswith(ext):
            out += ext
        self.settings["last_output"] = out
        self._save_settings()
        height = None if height_key == "orig" else int(height_key)

        lo, hi = self._range()
        n = hi - lo + 1
        self._ahead = 1
        first = even(fit_height(self._composed(lo), height))
        h, w = first.shape[:2]
        try:
            if codec == "png":
                writer = SeqOut(out, w, h, self.a.fps,
                                status=self.status.showMessage)
            elif codec == "mp4" and cineio.tool("ffmpeg"):
                writer = FFmpegOut(out, w, h, self.a.fps,
                                   status=self.status.showMessage)
            else:
                writer = VideoOut(out, w, h, self.a.fps,
                                  status=self.status.showMessage, kind=codec)
            out = writer.path
        except Exception as e:
            QMessageBox.warning(self, "compareQt", f"Cannot open {out}:\n{e}")
            return

        self._rendering, self._cancel = True, False
        self.btn_render.setText("Cancel  (Esc)")
        self.progress.setRange(0, n)
        self.progress.setValue(0)
        self.progress.show()
        t0 = time.time()
        err = None
        try:
            for i in range(lo, hi + 1):
                if self._cancel:
                    break
                img = first if i == lo else even(fit_height(self._composed(i), height))
                writer.write(img)
                if writer.n % 3 == 0 or i == hi:
                    self.idx = i
                    self.slider.blockSignals(True)
                    self.slider.setValue(i)
                    self.slider.blockSignals(False)
                    self.canvas.set_image(img)
                    self.lbl_frame.setText(f"{i + 1} / {len(self.pairs)}")
                    self.progress.setValue(writer.n)
                    self.status.showMessage(
                        f"rendering {writer.n}/{n} \u2026  ({writer.how})")
                    QApplication.processEvents()
        except Exception as e:
            err = e
        finally:
            try:
                writer.close()
            except Exception as e:
                err = err or e
            self._rendering = False
            self.btn_render.setText("Render \u2026")
            self.progress.hide()
        dt = time.time() - t0
        if err is not None:
            self.status.showMessage(f"render failed after {writer.n} frames: {err}")
        elif self._cancel:
            self.status.showMessage(f"cancelled -- {writer.n} of {n} frames written, "
                                    f"closed properly ({writer.how})")
        elif isinstance(writer, SeqOut):
            self.status.showMessage(f"{writer.n} frames -> {writer.dir}  "
                                    f"-- ffmpeg line printed on the console")
        else:
            ver = f", read back: {writer.verified} frames" \
                if getattr(writer, "verified", None) else ""
            warn = "  -- ffmpeg not found: mp4v, NOT playable in browsers" \
                if codec == "mp4" and isinstance(writer, VideoOut) else ""
            self.status.showMessage(f"done -> {out}  ({writer.n} frames, {dt:.1f}s, "
                                    f"{writer.how}{ver}){warn}")

    def _load_settings(self):
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            return {}

    def _save_settings(self):
        s = self.settings
        s["title_a"] = self.box_a.title.text()
        s["title_b"] = self.box_b.title.text()
        s["layout"] = self._layout()
        s["offset"] = self.offset.value()
        s["codec"] = self.cb_codec.currentData()
        s["height"] = self.cb_height.currentData()
        s["out_dir"] = self.out_dir.text().strip()
        s["swap"] = self.cb_swap.isChecked()
        s["diff_scaler"] = self.diff_scaler.value()
        s["b_scale"], s["b_dx"], s["b_dy"], s["b_rot"] = self._b_values()
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as fh:
                json.dump(s, fh, indent=2)
        except Exception:
            pass

    def _apply_settings(self):
        s = self.settings
        for i, (key, _l) in enumerate(LAYOUTS):
            if key == s.get("layout"):
                self.layout_group.buttons()[i].setChecked(True)
        for cb, key in ((self.cb_codec, "codec"), (self.cb_height, "height")):
            j = cb.findData(s.get(key))
            if j >= 0:
                cb.setCurrentIndex(j)
        self.box_a.title.setText(s.get("title_a", ""))
        self.box_b.title.setText(s.get("title_b", ""))
        self.out_dir.setText(s.get("out_dir", ""))
        self.cb_swap.setChecked(bool(s.get("swap", False)))
        self.diff_scaler.setValue(int(s.get("diff_scaler", DIFF_SCALER)))
        self._set_b_geom(float(s.get("b_scale", 1.0)), float(s.get("b_dx", 0.0)),
                         float(s.get("b_dy", 0.0)), float(s.get("b_rot", 0.0)))
        for which in ("a", "b"):
            p = s.get(f"path_{which}")
            if p and os.path.exists(p):
                self._load(which, p)
        if "offset" in s and not self.offset_note.text():
            self.offset.setValue(int(s["offset"]))

    def closeEvent(self, ev):
        self._cancel = True
        self._play_stop()
        self._save_settings()
        for src in (self.a, self.b):
            if src is not None:
                src.close()
        super().closeEvent(ev)

def _apply_dark(app):
    app.setStyle("Fusion")
    p = QPalette()
    bg, base, alt = QColor(30, 30, 32), QColor(22, 22, 24), QColor(38, 38, 41)
    text, dim, accent = QColor(210, 210, 214), QColor(130, 130, 136), QColor(78, 132, 190)
    p.setColor(QPalette.Window, bg)
    p.setColor(QPalette.WindowText, text)
    p.setColor(QPalette.Base, base)
    p.setColor(QPalette.AlternateBase, alt)
    p.setColor(QPalette.Text, text)
    p.setColor(QPalette.Button, QColor(33, 34, 38))
    p.setColor(QPalette.ButtonText, text)
    p.setColor(QPalette.ToolTipBase, base)
    p.setColor(QPalette.ToolTipText, text)
    p.setColor(QPalette.Highlight, accent)
    p.setColor(QPalette.HighlightedText, QColor(255, 255, 255))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        p.setColor(QPalette.Disabled, role, dim)
    app.setPalette(p)
    app.setStyleSheet("""
        QDialog, QFileDialog { background: #1e1e20; }
        QListView, QTreeView, QTableView {
            background: #161618; alternate-background-color: #1c1c1f;
            border: 1px solid #3a3a3e; }
        QListView::item:selected, QTreeView::item:selected { background: #4e84be; }
        QGroupBox { border: 1px solid #3a3a3e; border-radius: 4px; margin-top: 8px; }
        QGroupBox::title { subcontrol-origin: margin; left: 8px; padding: 0 3px; color: #8a9099; }
        QCheckBox::indicator, QRadioButton::indicator {
            width: 14px; height: 14px; border: 1px solid #8a9099; background: #161618; }
        QCheckBox::indicator { border-radius: 3px; }
        QRadioButton::indicator { border-radius: 8px; }
        QCheckBox::indicator:checked, QRadioButton::indicator:checked {
            background: #4e84be; border-color: #8fb8d8; }
        QCheckBox::indicator:hover, QRadioButton::indicator:hover { border-color: #d2d2d6; }
    """)

def _scale_font(app):
    scr = app.primaryScreen()
    if scr is None:
        return
    h = scr.geometry().height()
    f = app.font()
    f.setPointSize(12 if h >= 2000 else (10 if h >= 1400 else 9))
    app.setFont(f)

def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    _scale_font(app)
    _apply_dark(app)
    w = Main()
    w.resize(1280, 860)
    w.show()
    return app.exec_()

if __name__ == "__main__":
    sys.exit(main())
