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


import os
import re

VERSION = "1.0"

TIFF_EXTS = (".tif", ".tiff")
IMAGE_EXTS = TIFF_EXTS + (".png", ".jpg", ".jpeg")
VIDEO_EXTS = (".mov", ".mkv", ".mp4", ".avi")

_FAMILY = {".tif": "TIFF", ".tiff": "TIFF", ".png": "PNG",
           ".jpg": "JPEG", ".jpeg": "JPEG"}
_FAMILY_RANK = ("TIFF", "PNG", "JPEG")

WORK_DIRS = ("_clips", "_snapshots", "_LUT", "_cineColor", "_cineAlign")
_WORK = {d.lower() for d in WORK_DIRS}

_TRAIL_NUM = re.compile(r"(\d+)\s*$")

def image_family(name):
    return _FAMILY.get(os.path.splitext(name)[1].lower())

def is_video(path):
    return os.path.splitext(path)[1].lower() in VIDEO_EXTS

def is_work_dir(name):
    return name.lower() in _WORK

def frame_number(name):
    m = _TRAIL_NUM.search(os.path.splitext(os.path.basename(name))[0])
    return int(m.group(1)) if m else None

def natural_key(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]

def frame_name(number, ext=".tif"):
    return f"frame_{int(number):08d}{ext}"

class Container:

    def __init__(self, kind, path, files=(), family=None, ignored=0):
        self.kind = kind
        self.path = path
        self.name = (os.path.basename(os.path.normpath(path)) if kind == "images"
                     else os.path.splitext(os.path.basename(path))[0])
        self.family = family
        self.ignored = ignored
        nums = [frame_number(f) for f in files]
        order = sorted(range(len(files)),
                       key=lambda i: (nums[i] is None, nums[i] or 0,
                                      natural_key(os.path.basename(files[i]))))
        self.files = [files[i] for i in order]
        self.numbers = [nums[i] for i in order]

    def __len__(self):
        return len(self.files)

    def __repr__(self):
        return f"Container({self.kind!r}, {self.name!r}, {len(self)} frames)"

    @property
    def numbered(self):
        return self.kind == "images" and None not in self.numbers

    @property
    def span(self):
        nums = [n for n in self.numbers if n is not None]
        return (min(nums), max(nums)) if nums else None

def _images_of(folder, entries):
    groups = {}
    for e in entries:
        fam = image_family(e.name)
        if fam:
            groups.setdefault(fam, []).append(e.path)
    if not groups:
        return [], None, 0
    fam = max(groups, key=lambda k: (len(groups[k]), -_FAMILY_RANK.index(k)))
    rest = sum(len(v) for k, v in groups.items() if k != fam)
    return groups[fam], fam, rest

def _scandir(path):
    try:
        with os.scandir(path) as it:
            return list(it)
    except OSError:
        return []

def _isfile(e):
    try:
        return e.is_file()
    except OSError:
        return False

def _isdir(e):
    try:
        return e.is_dir()
    except OSError:
        return False

class Layout:

    def __init__(self, path, mode, containers=(), loose=None):
        self.path = path
        self.mode = mode
        self.containers = list(containers)
        self.loose = loose

    def __repr__(self):
        return f"Layout({self.mode!r}, {self.containers!r})"

    @property
    def has_video(self):
        return any(c.kind == "video" for c in self.containers)

    def as_flat(self):
        return Layout(self.path, "flat", [self.loose]) if self.loose else self

    def loose_message(self):
        n = len(self.loose) if self.loose else 0
        return (f"{self.path} is not a valid project: {n} frame(s) lie in the "
                f"folder itself, next to {len(self.containers)} container(s) "
                f"below it.\nMove these frames into a container (a folder) of "
                f"their own -- or use only the {n} frame(s) in the folder.")

def scan(path):
    path = os.path.normpath(path)
    if os.path.isfile(path):
        if is_video(path):
            return Layout(path, "flat", [Container("video", path)])
        if image_family(path):
            path = os.path.dirname(path)
        else:
            return Layout(path, "empty")
    if not os.path.isdir(path):
        return Layout(path, "empty")

    entries = _scandir(path)
    files = [e for e in entries if _isfile(e)]
    own, fam, rest = _images_of(path, files)
    own_c = Container("images", path, own, fam, rest) if own else None

    subs = []
    for e in entries:
        if _isdir(e) and not is_work_dir(e.name):
            imgs, f2, r2 = _images_of(e.path, [x for x in _scandir(e.path) if _isfile(x)])
            if imgs:
                subs.append(Container("images", e.path, imgs, f2, r2))
    videos = [Container("video", e.path) for e in files if is_video(e.name)]
    below = sorted(subs + videos, key=lambda c: natural_key(c.name))

    if own_c is not None:
        if subs:
            return Layout(path, "loose", below, loose=own_c)
        return Layout(path, "flat", [own_c])
    if below:
        return Layout(path, "project", below)
    return Layout(path, "empty")

class Issue:

    def __init__(self, kind, message, containers=()):
        self.kind = kind
        self.message = message
        self.containers = list(containers)

    def __repr__(self):
        return f"Issue({self.kind!r}, {self.message!r})"

def check(layout):
    out = []
    imgs = [c for c in layout.containers if c.kind == "images"]
    for c in imgs:
        missing = [f for f, n in zip(c.files, c.numbers) if n is None]
        if missing:
            out.append(Issue("no_number",
                             f"{c.name}: {len(missing)} file(s) without a frame "
                             f"number at the end of the name, e.g. "
                             f"{os.path.basename(missing[0])}", [c]))
        seen, dup = set(), []
        for f, n in zip(c.files, c.numbers):
            if n is None:
                continue
            if n in seen:
                dup.append((n, f))
            seen.add(n)
        if dup:
            out.append(Issue("duplicate",
                             f"{c.name}: {len(dup)} frame number(s) occur more "
                             f"than once, e.g. {dup[0][0]} "
                             f"({os.path.basename(dup[0][1])})", [c]))
    spans = [(c, c.span) for c in imgs if c.span is not None]
    by_start = sorted(spans, key=lambda t: t[1][0])
    for (c1, s1), (c2, s2) in zip(by_start, by_start[1:]):
        if s2[0] <= s1[1]:
            out.append(Issue("overlap",
                             f"{c1.name} ({s1[0]}-{s1[1]}) and {c2.name} "
                             f"({s2[0]}-{s2[1]}) overlap in their frame numbers",
                             [c1, c2]))
    if len(spans) > 1:
        names = [c for c, _ in spans]
        nums = [c for c, _ in by_start]
        if names != nums:
            k = next(i for i, (a, b) in enumerate(zip(names, nums)) if a is not b)
            out.append(Issue("order",
                             f"the name order of the containers differs from "
                             f"their frame numbers: {names[k].name} comes before "
                             f"{nums[k].name} by name, after it by number",
                             [names[k], nums[k]]))
    return out

_DEVICE_ERRNO = None
_WARNED = set()

def _device_error(e):
    global _DEVICE_ERRNO
    if _DEVICE_ERRNO is None:
        import errno
        _DEVICE_ERRNO = {errno.EIO, errno.ENODEV, errno.ENXIO,
                         getattr(errno, "EREMOTEIO", -1)}
    return getattr(e, "errno", None) in _DEVICE_ERRNO

def _cv2_read(path):
    import cv2
    import numpy as np
    try:
        buf = np.fromfile(path, dtype=np.uint8)
    except OSError as e:
        if _device_error(e):
            raise RuntimeError(f"cannot read {path}: {e} -- input storage gone?")
        raise RuntimeError(f"cannot read {path}: {e}")
    img = cv2.imdecode(buf, cv2.IMREAD_UNCHANGED) if buf.size else None
    if img is None:
        raise RuntimeError(f"cannot decode {path} -- damaged file?")
    if img.ndim == 3:
        img = img[:, :, 2::-1] if img.shape[2] == 3 else \
            np.concatenate([img[:, :, 2::-1], img[:, :, 3:]], axis=2)
    return img

def read_frame(path):
    import numpy as np
    path = str(path)
    img, why = None, None
    if path.lower().endswith(TIFF_EXTS):
        try:
            import tifffile
        except ImportError:
            tifffile = None
        if tifffile is not None:
            try:
                img = tifffile.imread(path)
            except OSError as e:
                if _device_error(e):
                    raise RuntimeError(f"cannot read {path}: {e} -- input "
                                       f"storage gone? (no second attempt)")
                img = None
                why = f"{type(e).__name__}: {e}"
            except Exception as e:
                img = None
                why = f"{type(e).__name__}: {e}"
            if img is None and why is not None and why not in _WARNED:
                _WARNED.add(why)
                print(f"  [cinemedia] tifffile fails ({why}) -- reading with "
                      f"cv2; further files with the same cause silently")
    if img is None:
        img = _cv2_read(path)
    if img.ndim == 2:
        img = np.stack([img, img, img], axis=-1)
    elif img.shape[2] > 3:
        img = img[:, :, :3]
    return np.ascontiguousarray(img)
