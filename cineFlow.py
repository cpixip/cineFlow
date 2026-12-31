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


from cineflow_defaults import VERSION as __version__
import argparse
import datetime
import json
import math
import subprocess
import errno
import os
import shutil
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from queue import Queue, Empty, Full

import numpy as np
import cv2
import tifffile

APP_TAG = f"CINEFLOW v{__version__}"

def _ff(name):
    return cineio.ff(name)

_NEED = (("cineflow_defaults", (3, 0)), ("cineio", (3, 0)),
         ("flowcore", (3, 0)), ("cinemedia", (1, 0)))

def _stale_files(need=_NEED):
    out = []
    for name, ver in need:
        mod = sys.modules.get(name)
        if mod is None:
            continue
        try:
            have = tuple(int(v) for v in str(getattr(mod, "VERSION", "0")).split(".")[:2])
        except ValueError:
            have = (0,)
        if have < ver:
            out.append("%s  (version %s, %s or newer needed)"
                       % (getattr(mod, "__file__", name), getattr(mod, "VERSION", "none"),
                          ".".join(str(v) for v in ver)))
    return out

def _loaded_files(need=_NEED):
    import importlib.util
    out = []
    for name, _ in need:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            spec = None
        out.append(spec.origin if spec and spec.origin else name + " (not found)")
    return out

try:
    import cinemedia as cm
    from cinemedia import VIDEO_EXTS, IMAGE_EXTS
    import cineio
    from cineio import scene_config_path, safe_name, SCENE_CONFIG_FILENAME
    import flowcore as _flowcore_check
except ImportError as _e:
    sys.exit("\ncineFlow: %s\nProbably an older copy of a file of this package was loaded:\n   %s\n"
             % (_e, "\n   ".join(_loaded_files())))
_old = _stale_files()
if _old:
    sys.exit("\ncineFlow: older files were loaded -- replace them with the ones delivered "
             "with cineFlow, or remove the old copies:\n   " + "\n   ".join(_old) + "\n")

from cineflow_defaults import DEFAULT_CONFIG, MODES, EPS_GUARD

def _load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    if isinstance(doc, dict):
        doc = {k: v for k, v in doc.items() if not str(k).startswith("_")}
    return doc

FOLDER_CONFIG_FILENAME = "cineflow_folder.json"

def _check_config_keys(cfg, path):
    unknown = [k for k in cfg if k not in DEFAULT_CONFIG]
    if unknown:
        sys.exit(f"[{APP_TAG}] ERROR: {path} has unknown keys {unknown} -- "
                 f"nothing was processed.\n"
                 f"  an old config? v2 renamed several keys.")

def load_global_config(path, input_path=None):
    cfg = dict(DEFAULT_CONFIG)
    sources = []

    if input_path:
        folder = input_path if os.path.isdir(input_path) \
            else os.path.dirname(input_path)
        fpath = os.path.join(folder, FOLDER_CONFIG_FILENAME)
        if os.path.isfile(fpath):
            try:
                folder_cfg = _load_json(fpath)
            except json.JSONDecodeError as e:
                sys.exit(f"[{APP_TAG}] ERROR: {fpath} is not valid JSON "
                         f"(line {e.lineno}, column {e.colno}): {e.msg}")
            _check_config_keys(folder_cfg, fpath)
            cfg.update(folder_cfg)
            sources.append(FOLDER_CONFIG_FILENAME)

    if path:
        if not os.path.isfile(path):
            sys.exit(f"[{APP_TAG}] ERROR: config file not found: {path}")
        try:
            user_cfg = _load_json(path)
        except json.JSONDecodeError as e:
            sys.exit(f"[{APP_TAG}] ERROR: {path} is not valid JSON "
                      f"(line {e.lineno}, column {e.colno}): {e.msg}")
        _check_config_keys(user_cfg, path)
        cfg.update(user_cfg)
        sources.append("--config")
    cfg["_config_sources"] = sources
    return cfg

def load_scene_config(global_config, scene, forced=False):
    cfg = dict(global_config)

    if forced:
        return cfg

    override_path = scene_config_path(scene.input_path, scene.kind == "image_dir")
    if os.path.isfile(override_path):
        try:
            override = _load_json(override_path)
            cfg.update(override)
            unknown = [k for k in override if k not in DEFAULT_CONFIG]
            if unknown:
                print(f"  [config] ERROR: unknown keys {unknown} "
                      f"-- scene skipped")
                print(f"  [config]   an old recipe? v2 renamed several keys "
                      f"-- re-export it from flowQt.")
                return None
        except json.JSONDecodeError as e:
            print(f"  [config] WARNING: {override_path} is not valid JSON "
                  f"(line {e.lineno}, column {e.colno}) -- ignored, global config stays active")
    else:
        src = " + ".join(cfg.get("_config_sources") or []) or "defaults"
        what = ("copy" if cfg["mode"] == "copy" else
                f"{cfg['mode']}, {cfg['flow_backend']}, "
                f"context=+-{cfg['context']}")
        print(f"  [config] no {SCENE_CONFIG_FILENAME} -- using {src} "
              f"({what})")
    return cfg

class Scene:
    __slots__ = ("kind", "input_path", "rel_path", "name", "files", "numbers")

    def __init__(self, kind, input_path, rel_path, name, files=None,
                 numbers=None):
        self.kind = kind
        self.input_path = input_path
        self.rel_path = rel_path
        self.name = name
        self.files = files
        self.numbers = numbers

    def __repr__(self):
        return f"Scene(kind={self.kind!r}, rel_path={self.rel_path!r})"

def discover_scenes(input_path):
    if not os.path.exists(input_path):
        sys.exit(f"[{APP_TAG}] ERROR: {input_path} does not exist.")
    if os.path.isfile(input_path) and not cm.is_video(input_path) \
            and not cm.image_family(input_path):
        sys.exit(f"[{APP_TAG}] ERROR: {input_path} is neither a video file "
                 f"({', '.join(VIDEO_EXTS)}) nor a frame "
                 f"({', '.join(IMAGE_EXTS)}).")

    lay = cm.scan(input_path)
    if lay.mode == "empty":
        sys.exit(f"[{APP_TAG}] ERROR: in {input_path} neither image files "
                 f"({', '.join(IMAGE_EXTS)}) nor video files found.")
    if lay.mode == "loose":
        sys.exit(f"[{APP_TAG}] ERROR: {lay.path} is not a valid project: "
                 f"{len(lay.loose)} frame(s) lie in the folder itself, next to "
                 f"{len(lay.containers)} scene(s) below it.\n"
                 f"  Move these frames into a folder of their own, or give a "
                 f"single scene folder as input.")

    issues = cm.check(lay)
    fatal = [i.message for i in issues if i.kind in ("no_number", "duplicate")]
    if fatal:
        sys.exit(f"[{APP_TAG}] ERROR:\n  " + "\n  ".join(fatal) +
                 "\n  cineFlow needs a unique frame number at the end of every "
                 "file name (e.g. frame_00012345.tif) -- gaps are fine.")
    notes = [i.message for i in issues if i.kind in ("overlap", "order")]

    flat = lay.mode == "flat"
    scenes = []
    for c in lay.containers:
        if c.kind == "video":
            scenes.append(Scene("video_file", os.path.abspath(c.path),
                                "" if flat else c.name, c.name))
            continue
        scenes.append(Scene("image_dir", os.path.abspath(c.path),
                            "" if flat else c.name, c.name,
                            c.files, c.numbers))
        if c.ignored:
            notes.append(f"{c.name}: {c.ignored} image(s) of another format "
                         f"ignored (using the {len(c)} {c.family} frames)")
    return scenes, notes

def _read_sample_shape(f_path):
    try:
        return cineio.load_image(f_path, want_float=False).shape[:2]
    except Exception:
        return None

def resolve_output(input_path, out_cli, config, tag=None):
    base = out_cli or config["output_dir"]
    if base and not tag:
        return os.path.abspath(base), False
    if not base:
        in_p = os.path.abspath(input_path)
        par = os.path.dirname(in_p) if os.path.isfile(in_p) else in_p
        base = os.path.join(os.path.dirname(par), "results")
    return run_dir_path(os.path.abspath(base), tag), True

def check_output(out_dir, input_path, new):
    in_p = os.path.abspath(input_path)
    is_file = os.path.isfile(in_p)
    o = os.path.normcase(os.path.abspath(out_dir))
    i = os.path.normcase(os.path.dirname(in_p) if is_file else in_p)
    inside = (not is_file) and o.startswith(i.rstrip(os.sep) + os.sep)
    if o == i or inside:
        sys.exit(f"[{APP_TAG}] ERROR: the output {out_dir} is the input "
                 f"folder or lies inside it -- choose another output folder.")
    if os.path.exists(out_dir) and not os.path.isdir(out_dir):
        sys.exit(f"[{APP_TAG}] ERROR: the output {out_dir} is a file.")
    if not new and os.path.isdir(out_dir):
        try:
            inhalt = sorted(os.listdir(out_dir))
        except OSError as e:
            sys.exit(f"[{APP_TAG}] ERROR: cannot read the output {out_dir}: {e}")
        if inhalt:
            sys.exit(f"[{APP_TAG}] ERROR: the output {out_dir} is not empty "
                     f"({len(inhalt)} entries, e.g. {inhalt[0]}).\n"
                     f"  cineFlow writes only into an empty or new folder. "
                     f"Clear it, choose another one, or add --tag for a new "
                     f"timestamped folder inside it.")

def _estimate_frame_count(st):
    nb = st.get("nb_frames")
    if nb and str(nb).isdigit() and int(nb) > 0:
        return int(nb), True
    try:
        return int(float(st["duration"]) * cineio.video_fps(st)), False
    except (KeyError, TypeError, ValueError):
        return 0, False

def estimate_output_bytes(scenes, config, output_format=None,
                          video_codec=None):
    bit = int(config.get("output_bit_depth",
                         DEFAULT_CONFIG["output_bit_depth"]))
    bpp_video = VIDEO_CODECS[video_codec or DEFAULT_VIDEO_CODEC]["bpp"]
    tiff_bpp = 3 * (2 if bit == 16 else 1)
    total = 0
    exakt = True
    zeilen = []
    for sc in scenes:
        fmt = output_format or ("tiff" if sc.kind == "image_dir" else "video")

        if sc.kind == "image_dir":
            files = sc.files or []
            if not files:
                zeilen.append(f"  {sc.name}: no readable images -- skipped")
                continue
            shape = _read_sample_shape(files[0])
            if shape is None:
                zeilen.append(f"  {sc.name}: not readable -- skipped")
                continue
            h, w = shape
            n, n_exakt = len(files), True
        else:
            try:
                st = _ffprobe(sc.input_path)
                h, w = int(st["height"]), int(st["width"])
            except (ValueError, OSError, KeyError,
                    subprocess.SubprocessError) as e:
                zeilen.append(f"  {sc.name}: not probeable ({e}) -- skipped")
                continue
            n, n_exakt = _estimate_frame_count(st)
            if not n:
                zeilen.append(f"  {sc.name}: frame count unknown -- skipped")
                continue

        if fmt == "video":
            gross = int(n * h * w * bpp_video)
            exakt = False
            wie = f"{video_codec}, estimated"
        else:
            gross = int(n * h * w * tiff_bpp * 1.01)
            wie = "TIFF"
            if not n_exakt:
                exakt = False
        exakt = exakt and n_exakt
        total += gross
        zeilen.append(f"  {sc.name}: {n} frames{'' if n_exakt else ' (est.)'}"
                      f", {wie}, ~{gross/2**30:.2f} GiB")
    return total, exakt, zeilen

def check_disk_space(scenes, config, output_root, output_format=None,
                     reserve_frac=0.05,
                     video_codec=None):
    probe = output_root
    while probe and not os.path.isdir(probe) and os.path.dirname(probe) != probe:
        probe = os.path.dirname(probe)
    try:
        frei = shutil.disk_usage(probe).free
    except OSError as e:
        print(f"  [space] WARNING: cannot determine free space ({e!r}) "
              f"-- check skipped.")
        return True

    noetig, exakt, zeilen = estimate_output_bytes(scenes, config,
                                                  output_format, video_codec)
    noetig = int(noetig * (1.0 + reserve_frac))
    g = 2 ** 30
    print(f"[space] estimated need: {noetig/g:.2f} GiB"
          f"{'' if exakt else ' (estimate)'}"
          f" | free on {output_root}: {frei/g:.2f} GiB")
    for z in zeilen:
        print(z)

    if noetig <= frei:
        return True

    fehlt = (noetig - frei) / g
    print(f"[space] SHORT BY ~{fehlt:.2f} GiB.")
    if not exakt:
        print("  Compressed output is estimated from measured bytes per "
              "pixel -- the real size depends on the material.")
    return False

def run_dir_path(output_root, tag=None):
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M")
    name = f"{stamp}_{safe_name(tag)}" if tag else stamp
    path = os.path.join(output_root, name)
    if os.path.exists(path):
        for i in range(2, 100):
            alt = f"{path}_{i}"
            if not os.path.exists(alt):
                path = alt
                break
    return path

def scene_output_dir(run_dir, scene):
    base = scene.rel_path
    if scene.kind == "video_file":
        base = os.path.splitext(base)[0]
    parts = [safe_name(p) for p in base.replace("\\", "/").split("/") if p]
    return os.path.join(run_dir, *parts)

class AsyncImageReader:
    def __init__(self, file_list, height, width, start_frame=0, end_frame=None,
                 queue_size=120, read_timeout=0.1, num_workers=4):
        self.file_list = file_list
        self.height = height
        self.width = width
        self.queue = Queue(maxsize=queue_size)
        self.read_timeout = read_timeout
        self.running = True
        self.error = None
        n = len(file_list)
        self.start_frame = max(0, start_frame)
        self.end_frame = end_frame if (end_frame is not None and 0 < end_frame < n) else n - 1
        self.num_workers = max(1, int(num_workers))
        self._thread = None

    def _load(self, f_path):
        img = cineio.load_image(f_path, want_float=False)
        div = 65535.0 if img.dtype == np.uint16 else 255.0
        return img.astype(np.float32) / div

    def _push(self, idx, frame):
        while self.running:
            try:
                self.queue.put((idx, frame), timeout=self.read_timeout)
                return True
            except Full:
                continue
        return False

    def _run(self):
        indices = iter(range(self.start_frame, self.end_frame + 1))
        next_to_emit = self.start_frame
        pending = {}
        completed = {}

        try:
            self._run_body(pending, completed, indices, next_to_emit)
        except Exception as e:
            self.error = e

    def _run_body(self, pending, completed, indices, next_to_emit):
        with ThreadPoolExecutor(max_workers=self.num_workers) as pool:
            for _ in range(self.num_workers):
                idx = next(indices, None)
                if idx is None:
                    break
                pending[pool.submit(self._load, self.file_list[idx])] = idx

            while (pending or completed) and self.running:
                while next_to_emit in completed:
                    frame = completed.pop(next_to_emit)
                    if not self._push(next_to_emit, frame):
                        return
                    next_to_emit += 1

                if not pending:
                    break

                done, _ = wait(pending.keys(), timeout=0.5, return_when=FIRST_COMPLETED)
                for fut in done:
                    idx = pending.pop(fut)
                    completed[idx] = fut.result()
                    nxt = next(indices, None)
                    if nxt is not None and self.running:
                        pending[pool.submit(self._load, self.file_list[nxt])] = nxt

    def start(self):
        import threading
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def get_frame(self, timeout=1.5):
        try:
            return self.queue.get(timeout=timeout)
        except Empty:
            if self.error is not None:
                raise self.error
            return None, np.zeros((self.height, self.width, 3), dtype=np.float32)

    def stop(self):
        self.running = False
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except Empty:
                break
        if self._thread is not None:
            self._thread.join(timeout=5.0)

VIDEO_CODECS = {
    "prores4444": {
        "args": ["-c:v", "prores", "-profile:v", "4",
                 "-pix_fmt", "yuv444p10le", "-vendor", "apl0"],
        "ext": ".mov",
        "bpp": 0.78,
        "note": "10 bit 4:4:4, via RGB->YUV. For DaVinci versions older "
                "than 19, which cannot read FFV1.",
    },
    "prores4444xq": {
        "args": ["-c:v", "prores_ks", "-profile:v", "5",
                 "-pix_fmt", "yuv444p10le", "-vendor", "apl0"],
        "ext": ".mov",
        "bpp": 3.09,
        "note": "As prores4444, higher bitrate. Larger files.",
    },
    "ffv1": {
        "args": ["-c:v", "ffv1", "-level", "3", "-pix_fmt", "gbrp16le"],
        "ext": ".mkv",
        "bpp": 3.09,
        "note": "16 bit RGB, lossless (measured bit-identical) -- the "
                "quality choice, and the default. DaVinci reads it from "
                "version 19 on.",
    },
    "h264": {
        "args": ["-c:v", "libx264", "-preset", "slow", "-crf", "14",
                 "-pix_fmt", "yuv420p"],
        "ext": ".mp4",
        "bpp": 0.78,
        "note": "8 bit 4:2:0, lossy -- expect slight color shifts. Quick "
                "preview and sharing only.",
    },
}

DEFAULT_VIDEO_CODEC = "ffv1"

def codec_table(width=78):
    w = max(len(k) for k in VIDEO_CODECS)
    out = ["video codecs:"]
    for name in sorted(VIDEO_CODECS):
        spec = VIDEO_CODECS[name]
        head = f"  {name:<{w}}  {spec['ext']:<5} "
        body = textwrap.wrap(spec["note"], max(20, width - len(head))) or [""]
        out.append(head + body[0])
        out += [" " * len(head) + ln for ln in body[1:]]
    return "\n".join(out)

_ffprobe = cineio.ffprobe
_video_fps = cineio.video_fps
_video_frame_count = cineio.video_frame_count

_FORCED_RANGE = [None]

def _guess_range(path, st):
    return cineio.guess_range(path, st, forced=_FORCED_RANGE[0])

class AsyncVideoReader:

    def __init__(self, path, queue_size=60, read_timeout=5.0):
        self.path = path
        self.st = _ffprobe(path)
        self.width = int(self.st["width"])
        self.height = int(self.st["height"])
        self.fps = _video_fps(self.st)
        self.n_frames = _video_frame_count(path, self.st)
        self.color_range = _guess_range(path, self.st)
        self.color_space = self.st.get("color_space") or "bt709"
        if self.color_space in ("unknown", "-"):
            self.color_space = "bt709"
        self.color_trc = self.st.get("color_transfer")
        self.color_prim = self.st.get("color_primaries")

        self.queue = Queue(maxsize=queue_size)
        self.read_timeout = read_timeout
        self.running = True
        self._thread = None
        self._proc = None

    def _cmd(self):
        cmd = [_ff("ffmpeg"), "-nostdin", "-v", "error", "-i", self.path]
        pix = str(self.st.get("pix_fmt", ""))
        if not ("gbr" in pix or "rgb" in pix):
            cmd += ["-vf", f"scale=in_color_matrix={self.color_space}:"
                           f"in_range={self.color_range}:out_range=full"]
        cmd += ["-pix_fmt", "rgb48le", "-f", "rawvideo", "-"]
        return cmd

    def _run(self):
        fb = self.width * self.height * 3 * 2
        self._proc = subprocess.Popen(
            self._cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=fb)
        drain = cineio.StderrDrain(self._proc)
        idx = 0
        try:
            while self.running and idx < self.n_frames:
                buf = self._proc.stdout.read(fb)
                if not buf or len(buf) < fb:
                    if idx < self.n_frames and self.running:
                        err = drain.text(400)
                        print(f"\n  [reader] ffmpeg ended early at frame "
                              f"{idx}/{self.n_frames}"
                              + (f":\n{err}" if err.strip() else ""))
                    break
                frame = (np.frombuffer(buf, dtype="<u2")
                         .reshape(self.height, self.width, 3)
                         .astype(np.float32) / 65535.0)
                self.queue.put((idx, frame))
                idx += 1
        except Exception as e:
            print(f"\n  [reader] ERROR: {e!r}")
        finally:
            try:
                self._proc.stdout.close()
            except Exception:
                pass

    def start(self):
        import threading
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def get_frame(self, timeout=None):
        try:
            return self.queue.get(timeout=timeout or self.read_timeout)
        except Empty:
            return None, np.zeros((self.height, self.width, 3), dtype=np.float32)

    def stop(self):
        self.running = False
        try:
            if self._proc:
                self._proc.terminate()
        except Exception:
            pass
        while not self.queue.empty():
            try:
                self.queue.get_nowait()
            except Exception:
                break
        if self._thread is not None:
            self._thread.join(timeout=5.0)

class AsyncVideoWriter:

    def __init__(self, path, codec, width, height, fps=18.0,
                 color_space="bt709", color_trc=None, color_prim=None,
                 color_range="pc", queue_size=60):
        self.path = path
        self.codec = codec
        self.width = width
        self.height = height
        self.fps = fps
        self.color_space = color_space
        self.color_trc = color_trc
        self.color_prim = color_prim
        self.color_range = color_range
        self.queue = Queue(maxsize=queue_size)
        self.running = True
        self._thread = None
        self._proc = None
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def _cmd(self):
        spec = VIDEO_CODECS[self.codec]
        cmd = [_ff("ffmpeg"), "-nostdin", "-v", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgb48le",
               "-s", f"{self.width}x{self.height}", "-r", f"{self.fps}",
               "-i", "-"]
        if self.codec == "ffv1":
            cmd += spec["args"] + [self.path]
            return cmd

        cmd += ["-vf", f"scale=out_color_matrix={self.color_space}:"
                       f"out_range={self.color_range}"]
        cmd += ["-color_range", self.color_range]
        if self.color_space and self.color_space not in ("unknown", "-"):
            cmd += ["-colorspace", self.color_space]
        if self.color_trc and self.color_trc not in ("unknown", "-"):
            cmd += ["-color_trc", self.color_trc]
        if self.color_prim and self.color_prim not in ("unknown", "-"):
            cmd += ["-color_primaries", self.color_prim]
        cmd += spec["args"] + [self.path]
        return cmd

    def _run(self):
        self._proc = subprocess.Popen(
            self._cmd(), stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        drain = cineio.StderrDrain(self._proc)
        pending = {}
        want = 0
        try:
            while self.running or not self.queue.empty() or pending:
                try:
                    idx, frame = self.queue.get(timeout=0.5)
                except Empty:
                    if not self.running and not pending:
                        break
                    if not self.running and self.queue.empty() and pending:
                        print(f"\n  [writer] STALLED: waiting for frame "
                              f"{want}, buffered: "
                              f"{sorted(pending)[:8]} -- dropping "
                              f"{len(pending)} frame(s), closing file.")
                        pending.clear()
                        break
                    continue
                pending[idx] = frame
                while want in pending:
                    f = pending.pop(want)
                    u16 = np.clip(f * 65535.0, 0, 65535).astype(np.uint16)
                    self._proc.stdin.write(np.ascontiguousarray(u16).tobytes())
                    want += 1
        except BrokenPipeError:
            pass
        except Exception as e:
            print(f"\n  [writer] ERROR: {e!r}")
        finally:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
            self._proc.wait()
            if self._proc.returncode != 0:
                print(f"\n  [writer] ffmpeg error:\n{drain.text(400)}")

    def start(self):
        import threading
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def add_frame(self, idx, frame):
        self.queue.put((idx, frame))

    def stop(self):
        self.running = False
        if self._thread is not None:
            self._thread.join(timeout=120.0)

class AsyncWriter:
    def __init__(self, output_path, bit_depth=16, queue_size=150, write_timeout=0.2,
                 tiff_compression="none", flush_interval=0, num_workers=4,
                 frame_numbers=None):
        self.output_path = output_path
        self.frame_numbers = list(frame_numbers) if frame_numbers else None
        self.bit_depth = 16 if bit_depth not in (8, 16) else bit_depth
        self.queue = Queue(maxsize=queue_size)
        self.write_timeout = write_timeout
        self.running = True
        comp = str(tiff_compression).lower()
        self._compression = None if comp == "none" else comp
        self._flush_interval = int(flush_interval)
        self.num_workers = max(1, int(num_workers))
        self._thread = None
        self._frames_since_flush = 0
        self._flush_lock = None
        os.makedirs(output_path, exist_ok=True)

    def _write_one(self, idx, frame):
        num = self.frame_numbers[idx] if self.frame_numbers else idx
        path = os.path.join(self.output_path, cm.frame_name(num))
        if self.bit_depth == 16:
            out = np.clip(frame * 65535.0, 0, 65535).astype(np.uint16)
        else:
            out = np.clip(frame * 255.0, 0, 255).astype(np.uint8)
        with open(path, "wb") as fh:
            tifffile.imwrite(fh, out, compression=self._compression, photometric="rgb")
            if self._flush_interval > 0:
                with self._flush_lock:
                    self._frames_since_flush += 1
                    do_flush = self._frames_since_flush >= self._flush_interval
                    if do_flush:
                        self._frames_since_flush = 0
                if do_flush:
                    fh.flush()
                    os.fsync(fh.fileno())
        return idx

    def _run(self):
        pending = set()
        with ThreadPoolExecutor(max_workers=self.num_workers) as pool:
            while self.running or not self.queue.empty() or pending:
                while len(pending) < self.num_workers:
                    try:
                        idx, frame = self.queue.get_nowait()
                    except Empty:
                        break
                    pending.add(pool.submit(self._write_one, idx, frame))

                if not pending:
                    try:
                        idx, frame = self.queue.get(timeout=self.write_timeout)
                        pending.add(pool.submit(self._write_one, idx, frame))
                    except Empty:
                        continue

                done, pending = wait(pending, timeout=self.write_timeout, return_when=FIRST_COMPLETED)
                for fut in done:
                    fut.result()

    def start(self):
        import threading
        self._flush_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def add_frame(self, idx, frame):
        self.queue.put((idx, frame))

    def stop(self):
        self.running = False
        if self._thread is not None:
            self._thread.join(timeout=30.0)

_TORCH_OK = None

def _torch_available():
    global _TORCH_OK
    if _TORCH_OK is None:
        try:
            import importlib
            importlib.import_module("torch")
            importlib.import_module("torchvision")
            _TORCH_OK = True
        except Exception:
            _TORCH_OK = False
    return _TORCH_OK

def build_pipeline(config):
    try:
        import torch
        import torchvision.models.optical_flow as tv_of
    except Exception as e:
        sys.exit(f"[{APP_TAG}] ERROR: best/dust need PyTorch + "
                 f"torchvision, import failed: {e!r}\n"
                 f"  (copy runs without torch -- the algorithm modes do not.)")

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    if device.type != "cuda":
        print(f"  [pipeline] WARNING: no CUDA GPU found -- running on CPU "
              f"(extremely slow, only meant for testing the logic).")

    weights = tv_of.Raft_Small_Weights.DEFAULT
    model = tv_of.raft_small(weights=weights).to(device).eval()
    model.raft_iterations = int(config["raft_iterations"])
    model.num_flow_updates = model.raft_iterations
    print(f"  [pipeline] RAFT_small loaded ({device}, "
          f"{model.num_flow_updates} iterations, "
          f"FP16={bool(config.get('raft_fp16', True)) and device.type == 'cuda'}).")
    return Pipeline(torch, model, device, config)

class GpuFrameWindow:
    def __init__(self, torch_mod, reader, device, height, width):
        self.torch = torch_mod
        self.reader = reader
        self.device = device
        self.height = height
        self.width = width
        self._resident = {}

    def _upload(self, frame_hwc):
        t = self.torch.from_numpy(np.ascontiguousarray(frame_hwc))
        t = t.permute(2, 0, 1).unsqueeze(0).float()
        return t.to(self.device)

    def ensure(self, idx, frame_hwc):
        if idx not in self._resident:
            self._resident[idx] = self._upload(frame_hwc)
        return self._resident[idx]

    def get(self, idx):
        return self._resident.get(idx)

    def evict_before(self, keep_from):
        for k in [k for k in self._resident if k < keep_from]:
            del self._resident[k]

    def clear(self):
        self._resident.clear()

class Pipeline:
    def __init__(self, torch_mod, model, device, config):
        self.torch = torch_mod
        self.model = model
        self.device = device
        self.config = config
        self.PF = torch_mod.nn.functional
        self.raft_iters = int(config.get(
            "raft_iterations", DEFAULT_CONFIG["raft_iterations"]))

        self.downscale = float(config["downscale"])
        self.raft_fp16 = bool(config["raft_fp16"])
        self.context = int(config["context"])

        self.geo_mismatch = float(config["geo_mismatch"])
        self.geo_softness = float(config["geo_softness"])
        self.photo_mismatch = float(config["photo_mismatch"])
        self.photo_radius = int(config["photo_radius"])
        self.photo_softness = float(config["photo_softness"])

        self.center_weight = int(config["center_weight"])
        self.dustA_mismatch = float(config["dustA_mismatch"])
        self.dustA_softness = float(config["dustA_softness"])
        self.dustB_mismatch = float(config["dustB_mismatch"])
        self.dustB_softness = float(config["dustB_softness"])
        self.dustB_disagreement = float(config["dustB_disagreement"])
        self.dustB_disagreement_softness = float(config["dustB_disagreement_softness"])

        self.sharp_base = float(config["sharp_base"])
        self.sharp_full = float(config["sharp_full"])
        self.sharp_gamma = float(config["sharp_gamma"])
        self.sharp_amount = float(config["sharp_amount"])
        self.detail_filter = str(config["detail_filter"]).lower()
        self._filter_warned = False
        self.detail_sigma = float(config["detail_sigma"])
        self.detail_eps = float(config["detail_eps"])

    def _to_gray(self, rgb):
        return (0.299 * rgb[:, 0:1] + 0.587 * rgb[:, 1:2] + 0.114 * rgb[:, 2:3])

    def _box_blur(self, x, radius):
        k = 2 * radius + 1
        return self.PF.avg_pool2d(x, kernel_size=k, stride=1, padding=radius)

    def _gauss_blur(self, x, radius, sigma=None):
        k = 2 * radius + 1
        if sigma is None:
            sigma = max(k / 6.0, 0.1)
        ax = self.torch.arange(k, device=x.device, dtype=x.dtype) - radius
        g1 = self.torch.exp(-0.5 * (ax / sigma) ** 2)
        g1 = g1 / g1.sum()
        g2 = (g1[:, None] @ g1[None, :]).view(1, 1, k, k)
        c = x.shape[1]
        g2 = g2.expand(c, 1, k, k)
        return self.PF.conv2d(x, g2, padding=radius, groups=c)

    def _guided_gray(self, guide, src, radius, eps):
        mean_I = self._box_blur(guide, radius)
        mean_p = self._box_blur(src, radius)
        corr_I = self._box_blur(guide * guide, radius)
        corr_Ip = self._box_blur(guide * src, radius)
        var_I = corr_I - mean_I * mean_I
        cov_Ip = corr_Ip - mean_I * mean_p
        a = cov_Ip / (var_I + eps)
        b = mean_p - a * mean_I
        mean_a = self._box_blur(a, radius)
        mean_b = self._box_blur(b, radius)
        return mean_a * guide + mean_b

    def _smooth_detail(self, luma):
        r = max(1, int(math.ceil(3.0 * self.detail_sigma)))
        if self.detail_filter == "guided":
            return self._guided_gray(luma, luma, r, self.detail_eps)
        if self.detail_filter != "gauss" and not self._filter_warned:
            self._filter_warned = True
            print(f"  [detail_filter] WARNING: unknown value "
                  f"{self.detail_filter!r} -- continuing with 'gauss' "
                  f"(valid: guided | gauss)")
        return self._gauss_blur(luma, r, sigma=self.detail_sigma)

    def _pyr_down_gpu(self, img, levels):
        if levels <= 0:
            return img
        c = img.shape[1]
        k1d = self.torch.tensor([1., 4., 6., 4., 1.], device=img.device, dtype=img.dtype) / 16.0
        kh = k1d.view(1, 1, 1, 5).repeat(c, 1, 1, 1)
        kv = k1d.view(1, 1, 5, 1).repeat(c, 1, 1, 1)
        out = img
        for _ in range(levels):
            out = self.PF.pad(out, (2, 2, 0, 0), mode='reflect')
            out = self.PF.conv2d(out, kh, groups=c)
            out = self.PF.pad(out, (0, 0, 2, 2), mode='reflect')
            out = self.PF.conv2d(out, kv, groups=c)
            out = out[:, :, ::2, ::2]
        return out

    def _gauss_resample(self, img, factor):
        if factor <= 1.0 + 1e-6:
            return img
        _, c, h, w = img.shape
        sigma = 0.5 * math.sqrt(max(factor * factor - 1.0, 0.0))
        if sigma > 1e-3:
            r = max(1, int(math.ceil(3.0 * sigma)))
            k = 2 * r + 1
            ax = self.torch.arange(k, device=img.device, dtype=img.dtype) - r
            g1 = self.torch.exp(-0.5 * (ax / sigma) ** 2)
            g1 = g1 / g1.sum()
            kh = g1.view(1, 1, 1, k).repeat(c, 1, 1, 1)
            kv = g1.view(1, 1, k, 1).repeat(c, 1, 1, 1)
            img = self.PF.pad(img, (r, r, 0, 0), mode='reflect')
            img = self.PF.conv2d(img, kh, groups=c)
            img = self.PF.pad(img, (0, 0, r, r), mode='reflect')
            img = self.PF.conv2d(img, kv, groups=c)
        nh = max(8, int(round(h / factor)))
        nw = max(8, int(round(w / factor)))
        return self.PF.interpolate(img, size=(nh, nw), mode='bilinear',
                                   align_corners=False)

    def stage_a_flow_prep(self, rgb_full):
        f = self.downscale
        if f <= 1.0 + 1e-6:
            return rgb_full
        levels = int(math.floor(math.log2(f)))
        out = self._pyr_down_gpu(rgb_full, levels)
        rest = f / (2 ** levels)
        return self._gauss_resample(out, rest)

    def _raft_prepare(self, rgb_down):
        _, _, h, w = rgb_down.shape
        ph = (8 - h % 8) % 8
        pw = (8 - w % 8) % 8
        t = rgb_down * 2.0 - 1.0
        if ph or pw:
            t = self.PF.pad(t, (0, pw, 0, ph), mode='replicate')
        return t, h, w

    def stage_b_flow(self, prep_from, prep_to, full_h, full_w):
        t_from, dh, dw = self._raft_prepare(prep_from)
        t_to, _, _ = self._raft_prepare(prep_to)
        use_amp = self.raft_fp16 and self.device.type == "cuda"
        with self.torch.inference_mode():
            with self.torch.autocast(device_type="cuda", enabled=use_amp):
                flow = self.model(
                    t_from, t_to,
                    num_flow_updates=self.raft_iters)[-1]
        flow = flow[:, :, :dh, :dw]
        if (dh, dw) != (full_h, full_w):
            sx = float(full_w) / float(dw)
            sy = float(full_h) / float(dh)
            flow = self.PF.interpolate(flow, size=(full_h, full_w),
                                       mode='bilinear', align_corners=False)
            flow = flow.clone()
            flow[:, 0] *= sx
            flow[:, 1] *= sy
        return flow

    def _warp(self, img, flow, cubic=False):
        _, _, h, w = img.shape
        grid_y, grid_x = self.torch.meshgrid(
            self.torch.linspace(-1.0, 1.0, h, device=img.device, dtype=img.dtype),
            self.torch.linspace(-1.0, 1.0, w, device=img.device, dtype=img.dtype),
            indexing='ij')
        base = self.torch.stack((grid_x, grid_y), dim=-1).unsqueeze(0)
        norm_flow = self.torch.stack(
            (flow[:, 0] * 2.0 / max(w - 1, 1),
             flow[:, 1] * 2.0 / max(h - 1, 1)), dim=-1)
        grid = base + norm_flow
        out = self.PF.grid_sample(img, grid,
                                  mode='bicubic' if cubic else 'bilinear',
                                  padding_mode='reflection', align_corners=True)
        return out.clamp(0.0, 1.0) if cubic else out

    def sigmoid_trust(self, err, mismatch, softness):
        raw = 1.0 - self.torch.sigmoid((err - mismatch) / softness)
        raw0 = 1.0 - 1.0 / (1.0 + math.exp(mismatch / softness))
        return self.torch.clamp(raw / max(raw0, 1e-12), 0.0, 1.0)

    def _geometric_trust(self, resid):
        error = self.torch.linalg.vector_norm(resid, dim=1, keepdim=True)
        error = self.torch.clamp(error, 0.0, 15.0)
        return self.sigmoid_trust(error, self.geo_mismatch, self.geo_softness)

    def _photometric_trust(self, warped, frame_0):
        dev = self.torch.abs(warped - frame_0).mean(dim=1, keepdim=True)
        smooth = self._box_blur(dev, self.photo_radius)
        return self.sigmoid_trust(smooth, self.photo_mismatch, self.photo_softness)

    def stage_c_trust(self, data):
        f0 = data["frame_0"]
        _, _, H, W = f0.shape
        prep = data["flow_prep"]
        pairs = {}
        for off in data["neighbor_offsets"]:
            flow_fwd = self.stage_b_flow(prep[0], prep[off], H, W)
            flow_bwd = self.stage_b_flow(prep[off], prep[0], H, W)
            warped_frame = self._warp(data["neighbors"][off], flow_fwd, cubic=True)
            warped_flow_bw = self._warp(flow_bwd, flow_fwd)
            resid = flow_fwd + warped_flow_bw
            gtrust = self._geometric_trust(resid)
            ptrust = self._photometric_trust(warped_frame, f0)
            ctrust = gtrust * ptrust
            pairs[off] = {"flow_fwd": flow_fwd, "warped_frame": warped_frame,
                          "gtrust": gtrust, "ptrust": ptrust, "trust": ctrust}
        data["pairs"] = pairs
        return data

    def dispatch_best(self, data):
        f0 = data["frame_0"]
        pairs = data["pairs"]
        num = f0.clone()
        den = self.torch.ones_like(f0[:, 0:1])
        trust_list = []
        for off, d in pairs.items():
            ct = d["trust"]
            num = num + d["warped_frame"] * ct
            den = den + ct
            trust_list.append(ct)
        data["base"] = num / den
        if trust_list:
            data["trust_mean"] = self.torch.stack(trust_list, dim=0).mean(dim=0)
        else:
            data["trust_mean"] = self.torch.zeros_like(f0[:, 0:1])
        return data

    def _median0(self, stack):
        k = stack.shape[0]
        srt, _ = self.torch.sort(stack, dim=0)
        if k % 2:
            return srt[k // 2:k // 2 + 1]
        return (srt[k // 2 - 1:k // 2] + srt[k // 2:k // 2 + 1]) * 0.5

    def dispatch_dustA(self, data):
        f0 = data["frame_0"]
        pairs = data["pairs"]
        warped = [d["warped_frame"] for d in pairs.values()]
        gtrusts = [d["gtrust"] for d in pairs.values()]
        if not warped:
            data["base"] = f0.clone()
            data["trust_mean"] = self.torch.zeros_like(f0[:, 0:1])
            return data

        fw = max(1, self.center_weight)
        stack = self.torch.cat([f0] * fw + warped, dim=0)
        median_img = self._median0(stack)
        dev = self.torch.abs(stack - median_img).mean(dim=1, keepdim=True)
        mad = self._median0(dev)

        def outlier_trust(dev_member):
            score = dev_member / (mad[0] + EPS_GUARD)
            return self.sigmoid_trust(score, self.dustA_mismatch, self.dustA_softness)

        f0_trust = outlier_trust(dev[0:1])
        grp_trusts = [outlier_trust(dev[fw + i:fw + i + 1]) for i in range(len(warped))]

        num = f0 * f0_trust
        den = f0_trust.clone()
        ctg_list = []
        for wf, gt, pgt in zip(warped, gtrusts, grp_trusts):
            ctg = gt * pgt
            ctg_list.append(ctg)
            num = num + wf * ctg
            den = den + ctg
        den = self.torch.clamp(den, 1e-4, None)
        data["base"] = self.torch.clamp(num / den, 0.0, 1.0)
        data["trust_mean"] = self.torch.stack(ctg_list, dim=0).mean(dim=0) if ctg_list \
            else self.torch.zeros_like(f0[:, 0:1])
        return data

    def dispatch_dustB(self, data):
        f0 = data["frame_0"]
        pairs = data["pairs"]
        warped = [d["warped_frame"] for d in pairs.values()]
        gtrusts = [d["gtrust"] for d in pairs.values()]
        if not warped:
            data["base"] = f0.clone()
            data["trust_mean"] = self.torch.zeros_like(f0[:, 0:1])
            return data

        stack = self.torch.cat(warped, dim=0)
        median_nb = self._median0(stack)
        dev_nb = self.torch.abs(stack - median_nb).mean(dim=1, keepdim=True)
        disp = self._median0(dev_nb)

        resid = self.torch.abs(f0 - median_nb).mean(dim=1, keepdim=True)

        score = resid / (disp + EPS_GUARD)
        t_center = self.sigmoid_trust(score, self.dustB_mismatch, self.dustB_softness)
        committee_ok = self.sigmoid_trust(disp, self.dustB_disagreement,
                                           self.dustB_disagreement_softness)

        f0_trust = self.torch.clamp(
            1.0 - (1.0 - t_center) * committee_ok, 0.0, 1.0)

        def outlier_trust(dev_member):
            sc = dev_member / (disp + EPS_GUARD)
            return self.sigmoid_trust(sc, self.dustB_mismatch, self.dustB_softness)

        grp_trusts = [outlier_trust(dev_nb[i:i + 1]) for i in range(len(warped))]

        num = f0 * f0_trust
        den = f0_trust.clone()
        ctg_list = []
        for wf, gt, pgt in zip(warped, gtrusts, grp_trusts):
            ctg = gt * pgt
            ctg_list.append(ctg)
            num = num + wf * ctg
            den = den + ctg
        den = self.torch.clamp(den, 1e-4, None)
        data["base"] = self.torch.clamp(num / den, 0.0, 1.0)
        data["trust_mean"] = self.torch.stack(ctg_list, dim=0).mean(dim=0) if ctg_list \
            else self.torch.zeros_like(f0[:, 0:1])
        return data

    def stage_e_enhance(self, data):
        base = data["base"]
        trust_mean = data["trust_mean"]
        luma = self._to_gray(base)

        r = 4
        mean = self._gauss_blur(luma, r)
        mean_sq = self._gauss_blur(luma * luma, r)
        var = self.torch.clamp(mean_sq - mean * mean, min=0.0)
        texture = self.torch.sqrt(var)

        t = self.torch.clamp(texture / self.sharp_full, 0.0, 1.0) ** self.sharp_gamma
        tex_w = self.sharp_base + (1.0 - self.sharp_base) * t
        sharp_gate_w = tex_w * trust_mean

        luma_smooth = self._smooth_detail(luma)
        detail = luma - luma_smooth

        sharp = base + detail * self.sharp_amount * sharp_gate_w
        data["output"] = self.torch.clamp(sharp, 0.0, 1.0)

        return data

    def process_frame(self, window, mode):
        data = {
            "frame_0": window["frame_0"],
            "neighbors": window["neighbors"],
            "neighbor_offsets": window["neighbor_offsets"],
        }
        flow_prep = {0: self.stage_a_flow_prep(window["frame_0"])}
        for off in window["neighbor_offsets"]:
            flow_prep[off] = self.stage_a_flow_prep(window["neighbors"][off])
        data["flow_prep"] = flow_prep

        self.stage_c_trust(data)

        if mode == "dustA":
            self.dispatch_dustA(data)
        elif mode == "dustB":
            self.dispatch_dustB(data)
        else:
            self.dispatch_best(data)

        self.stage_e_enhance(data)
        return data["output"]

def _write_resolved(out_path, config, scene, runner=None,
                    frames=None, fps=None, seconds=None):
    cineio.write_run_record(out_path, config, scene.name, scene.input_path,
                            APP_TAG, runner=runner, frames=frames, fps=fps,
                            seconds=seconds)

class _Progress:

    def __init__(self, mode, n, every):
        self.mode = mode
        self.n = n
        self.every = max(1, int(every))
        self.t0 = time.time()
        self.t_steady = None

    def update(self, win):
        if win == 0:
            self.t_steady = time.time()
        if (win + 1) % self.every and win != self.n - 1:
            return
        elapsed = time.time() - self.t0
        if self.t_steady is not None and win > 0:
            fps = win / (time.time() - self.t_steady)
        else:
            fps = (win + 1) / elapsed if elapsed > 0 else 0.0
        pct = (win + 1) / self.n * 100
        eta = (str(datetime.timedelta(seconds=int((self.n - win - 1) / fps)))
               if fps > 0 else "?")
        print(f"\r  [{self.mode}] {pct:5.1f}% | Frame {win+1}/{self.n} | "
              f"{fps:.2f} fps | ETA: {eta}   ", end="", flush=True)

    def finish(self):
        print()
        total = time.time() - self.t0
        steady = ((self.n - 1) / (time.time() - self.t_steady)
                  if (self.t_steady is not None and self.n > 1
                      and time.time() > self.t_steady) else 0.0)
        wall = self.n / total if total > 0 else 0.0
        return total, steady, wall

def _finish_run(out_dir, config, scene, st, n, total, fps):
    _write_resolved(out_dir, config, scene, st,
                    frames=n, fps=fps, seconds=total)
    return {"out": out_dir, "frames": n, "fps": fps, "seconds": total,
            "runner": st}

def run_copy(scene, config, run_dir, force_format=None,
             video_codec=DEFAULT_VIDEO_CODEC):
    reader, writer, meta = open_scene_io(scene, config, run_dir,
                                         force_format, video_codec)
    if reader is None:
        print(f"  [copy] WARNING: {scene.name} not readable, skipped")
        return None

    n = meta["n"]
    out_dir = meta["out"]
    kind = "video" if meta["fmt"] == "video" else "TIFF"
    print(f"  [copy] {scene.name}: {n} frames, "
          f"{meta['width']}x{meta['height']} ({kind}) -> {out_dir}")

    reader.start()
    writer.start()
    prog = _Progress("copy", n, every=50)
    for i in range(n):
        idx, frame = reader.get_frame()
        if idx is None:
            idx = i
        writer.add_frame(idx, frame)
        prog.update(i)
    reader.stop()
    writer.stop()
    total, _steady, _wall = prog.finish()
    print(f"  [copy] done: {n} frames in {total:.1f}s")
    _write_resolved(out_dir, config, scene, runner={"path": "copy"},
                    frames=n, fps=n / total if total else None, seconds=total)
    return {"out": out_dir, "frames": n, "fps": n / total if total else None,
            "seconds": total}

def scene_out_path(scene, run_dir, fmt, video_codec=DEFAULT_VIDEO_CODEC):
    if fmt == "video":
        return (scene_output_dir(run_dir, scene) if scene.rel_path
                else os.path.join(run_dir, safe_name(scene.name))) \
            + VIDEO_CODECS[video_codec]["ext"]
    return scene_output_dir(run_dir, scene)

INCOMPLETE = {"_incomplete": True}

def _has_output(path, fmt):
    if fmt == "video":
        return os.path.isfile(path)
    if not os.path.isdir(path):
        return False
    if os.path.isfile(os.path.join(path, cineio.RECORD_NAME)):
        return True
    try:
        return any(cm.frame_number(f) is not None and
                   f.lower().endswith((".tif", ".tiff"))
                   for f in os.listdir(path))
    except OSError:
        return False

def update_state(scene, scene_cfg, run_dir, force_format=None,
                 video_codec=DEFAULT_VIDEO_CODEC):
    fmt = force_format or ("video" if scene.kind == "video_file" else "tiff")
    out = scene_out_path(scene, run_dir, fmt, video_codec)
    if not _has_output(out, fmt):
        others = [(f, c) for f, c in [("tiff", None)] +
                  [("video", c) for c in sorted(VIDEO_CODECS)]
                  if (f, c) != (fmt, video_codec if fmt == "video" else None)]
        for f, c in others:
            p = scene_out_path(scene, run_dir, f, c or DEFAULT_VIDEO_CODEC)
            if p != out and _has_output(p, f):
                return "format"
        return "new"
    rec = cineio.record_path(out)
    try:
        with open(rec) as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return "incomplete"
    if not isinstance(doc, dict) or doc.get("_incomplete"):
        return "incomplete"
    done = {k: v for k, v in doc.items() if not str(k).startswith("_")}
    return "same" if done == cineio.scene_recipe(scene_cfg) else "changed"

def mark_incomplete(scene, run_dir, force_format=None,
                    video_codec=DEFAULT_VIDEO_CODEC):
    fmt = force_format or ("video" if scene.kind == "video_file" else "tiff")
    rec = cineio.record_path(scene_out_path(scene, run_dir, fmt, video_codec))
    if os.path.isfile(rec):
        try:
            with open(rec, "w") as fh:
                json.dump(INCOMPLETE, fh)
                fh.write("\n")
        except OSError as e:
            print(f"  [update] WARNING: cannot mark {rec}: {e!r}")

def open_scene_io(scene, config, run_dir, force_format=None,
                  video_codec=DEFAULT_VIDEO_CODEC):
    fmt = force_format or ("video" if scene.kind == "video_file" else "tiff")

    files = None
    if scene.kind == "video_file":
        try:
            reader = AsyncVideoReader(scene.input_path,
                                      queue_size=config["reader_queue_size"])
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            print(f"  [scene] WARNING: {scene.name} not probeable "
                  f"({e}) -- skipped")
            return None, None, None
        n, h, w = reader.n_frames, reader.height, reader.width
        src_meta = dict(fps=reader.fps, color_space=reader.color_space,
                        color_trc=reader.color_trc,
                        color_prim=reader.color_prim,
                        color_range=reader.color_range)
    else:
        files = scene.files
        if not files:
            return None, None, None
        sample = _read_sample_shape(files[0])
        if sample is None:
            return None, None, None
        h, w = sample
        n = len(files)
        reader = AsyncImageReader(files, h, w,
                                  queue_size=config["reader_queue_size"],
                                  read_timeout=config["reader_timeout"],
                                  num_workers=config["reader_workers"])
        src_meta = dict(fps=float(config.get("tiff_fps",
                                             DEFAULT_CONFIG["tiff_fps"])),
                        color_space="bt709", color_trc=None,
                        color_prim=None, color_range="pc")

    if fmt == "video":
        out = scene_out_path(scene, run_dir, fmt, video_codec)
        writer = AsyncVideoWriter(out, video_codec, w, h,
                                  fps=src_meta["fps"],
                                  color_space=src_meta["color_space"],
                                  color_trc=src_meta["color_trc"],
                                  color_prim=src_meta["color_prim"],
                                  color_range=src_meta["color_range"],
                                  queue_size=config["writer_queue_size"])
    else:
        out = scene_out_path(scene, run_dir, fmt)
        frame_numbers = scene.numbers if files else None
        writer = AsyncWriter(out,
                             bit_depth=config["output_bit_depth"],
                             queue_size=config["writer_queue_size"],
                             write_timeout=config["writer_timeout"],
                             tiff_compression=config["tiff_compression"],
                             flush_interval=config["writer_flush_interval"],
                             num_workers=config["writer_workers"],
                             frame_numbers=frame_numbers)

    return reader, writer, {"n": n, "height": h, "width": w, "out": out,
                            "fmt": fmt, "codec": video_codec}

def run_cpu_scene(scene, config, run_dir,
                  force_format=None, video_codec=DEFAULT_VIDEO_CODEC):
    import flowcore as fcore

    reader, writer, meta = open_scene_io(scene, config, run_dir,
                                         force_format, video_codec)
    if reader is None:
        print(f"  [{config['mode']}] WARNING: {scene.name} not readable "
              f"-- skipped")
        return None

    n = meta["n"]
    out_dir = meta["out"]
    mode = str(config["mode"])
    radius = int(config["context"])
    eff, want = fcore.resolve_backend(config, None)

    kind = "video" if meta["fmt"] == "video" else "TIFF"
    print(f"  [{mode}] {n} frames, {meta['width']}x{meta['height']} ({kind}) "
          f"| CPU path (flowcore), flow={eff}, context=+-{radius}")
    if eff != want:
        why = fcore.backend_reason(want) or "not available on this machine"
        print(f"  [{mode}] NOTE: recipe says {want}, running {eff} "
              f"({why}) -- the result differs from the recipe.")
    print(f"  [{mode}] -> {out_dir}")

    writer.start()

    reader.stop()
    try:
        source = fcore.open_source(scene.input_path)
    except Exception as e:
        writer.stop()
        print(f"  [{mode}] ERROR: {scene.input_path} not readable: {e!r}")
        return None
    n = min(n, len(source))

    try:
        return _run_cpu_body(scene, config, out_dir, source, writer, mode, n,
                             eff, want)
    finally:
        try:
            source.close()
        except Exception:
            pass
        try:
            writer.stop()
        except Exception:
            pass

def _run_cpu_body(scene, config, out_dir, source, writer, mode, n, eff, want):
    import flowcore as fcore
    cfg_run = dict(config)
    cfg_run["_need_dustA"] = (mode == "dustA")
    cfg_run["_need_dustB"] = (mode == "dustB")

    prog = _Progress(mode, n, every=10)

    for win in range(n):
        data = fcore.compute_flow_trust(win, source, cfg_run, backend=eff)
        key = {"dustA": "output_dustA", "dustB": "output_dustB"}.get(mode, "output_best")
        img = data.get(key)
        if img is None:
            img = data.get("output_best")
        if img is None:
            img = data["input"]
        writer.add_frame(win, np.clip(img, 0.0, 1.0).astype(np.float32))
        prog.update(win)

    total, _steady_fps, wall_fps = prog.finish()
    writer.stop()
    print(f"  [{mode}] done: {n} frames in {total:.1f}s ({wall_fps:.2f} fps)")

    st = {"path": "cpu/flowcore", "flow": eff}
    if eff != want:
        st["note"] = f"recipe said {want}, computed {eff}"
    return _finish_run(out_dir, config, scene, st, n, total, wall_fps)

def run_pipeline_scene(scene, config, run_dir, pipeline,
                       force_format=None, video_codec=DEFAULT_VIDEO_CODEC):
    reader, writer, meta = open_scene_io(scene, config, run_dir,
                                         force_format, video_codec)
    if reader is None:
        print(f"  [{config['mode']}] WARNING: {scene.name} not readable "
              f"-- skipped")
        return None

    n = meta["n"]
    height, width = meta["height"], meta["width"]
    out_dir = meta["out"]
    mode = str(config["mode"])
    radius = int(config["context"])
    fscale = float(config["downscale"])

    kind = "Video" if meta["fmt"] == "video" else "TIFF"
    print(f"  [{mode}] {n} frames, {width}x{height} ({kind}) | "
          f"downscale={fscale:.2f} | "
          f"context=+-{radius} ({2*2*radius} flow calls/frame)")

    import flowcore as _fc
    _want = str(config.get("flow_backend", "RAFT"))
    _lo = _fc.min_flow_div(_want, width, height, radius)
    if _lo is None or fscale < _lo - 1e-6:
        print(f"  [{mode}] WARNING: {_fc.backend_label(_want)} at "
              f"{width}x{height}, context +-{radius}, downscale {fscale:.2f} "
              f"does not fit into VRAM -- expect an out-of-memory abort.")
        if _lo is None:
            print(f"  [{mode}]   No downscale fits at this context. Lower "
                  f"context, or run this scene with flow_backend DIS.")
        else:
            print(f"  [{mode}]   Raise downscale to {_lo:.2f} or more, lower "
                  f"context, or run this scene with flow_backend DIS.")
    if meta["fmt"] == "video":
        print(f"  [{mode}] Codec: {meta['codec']}")
    print(f"  [{mode}] -> {out_dir}")

    reader.start()
    writer.start()
    try:
        return _run_pipeline_body(scene, config, out_dir, pipeline,
                                  reader, writer, mode, n, height, width,
                                  radius)
    finally:
        try:
            reader.stop()
        except Exception:
            pass
        try:
            writer.stop()
        except Exception:
            pass

def _run_pipeline_body(scene, config, out_dir, pipeline, reader, writer,
                       mode, n, height, width, radius):
    torch = pipeline.torch
    window = GpuFrameWindow(torch, reader, pipeline.device, height, width)

    cpu_buffer = {}
    next_read = 0

    READ_TRY, READ_TRIES = 1.5, 20

    def pull_until(idx_needed):
        nonlocal next_read
        while next_read <= idx_needed and next_read < n:
            for _ in range(READ_TRIES):
                r_idx, frame = reader.get_frame(timeout=READ_TRY)
                if r_idx is not None:
                    break
            else:
                raise RuntimeError(
                    f"reader stalled at frame {next_read} of {n} "
                    f"(no data for {READ_TRY * READ_TRIES:.0f} s) -- "
                    f"slow or unavailable input storage?")
            cpu_buffer[r_idx] = frame
            next_read = r_idx + 1

    prog = _Progress(mode, n, every=25)

    for win in range(n):
        lo = max(0, win - radius)
        hi = min(n - 1, win + radius)
        pull_until(hi)

        for j in range(lo, hi + 1):
            if j in cpu_buffer:
                window.ensure(j, cpu_buffer[j])
        window.evict_before(lo)
        for j in list(cpu_buffer):
            if j < lo:
                del cpu_buffer[j]

        neighbors = {}
        offsets = []
        for off in range(-radius, radius + 1):
            if off == 0:
                continue
            j = win + off
            if 0 <= j < n and window.get(j) is not None:
                neighbors[off] = window.get(j)
                offsets.append(off)
        if window.get(win) is None:
            raise RuntimeError(f"frame {win} missing from the GPU window "
                               f"-- buffer/reader out of sync")
        win_data = {
            "frame_0": window.get(win),
            "neighbors": neighbors,
            "neighbor_offsets": sorted(offsets),
        }

        result_gpu = pipeline.process_frame(win_data, mode)
        result_np = result_gpu.squeeze(0).permute(1, 2, 0).contiguous().cpu().numpy()
        writer.add_frame(win, result_np)
        prog.update(win)

    total, steady_fps, wall_fps = prog.finish()
    window.clear()
    reader.stop()
    writer.stop()
    print(f"  [{mode}] done: {n} frames in {total:.1f}s "
          f"({steady_fps:.2f} fps steady, {wall_fps:.2f} fps wall)")

    st = {"path": "gpu/torch", "flow": str(config.get("flow_backend", "RAFT"))}
    return _finish_run(out_dir, config, scene, st, n, total, steady_fps)

def _print_summary(rows, elapsed, skipped=()):
    NW = 18
    COLS = (("scene", NW, "<"), ("mode", 6, "<"), ("downscale", 9, ">"),
            ("context", 7, ">"), ("frames", 7, ">"), ("fps", 6, ">"))
    WIDTH = 2 + sum(w for _, w, _ in COLS) + (len(COLS) - 1) + 1 + NW
    RULE = "=" * WIDTH
    THIN = "-" * WIDTH

    def _fit(s, w=NW):
        s = str(s)
        if len(s) <= w:
            return s
        keep = w - 3
        a = (keep + 1) // 2
        b = keep - a
        return s[:a] + "..." + (s[-b:] if b else "")

    print("\n" + RULE)
    if not rows:
        print(f"  {APP_TAG}  --  no scene processed"
              f"{f', {len(skipped)} skipped' if skipped else ''}.")
        for nm in skipped:
            print(f"  skipped: {_fit(nm, NW)}")
        print(RULE)
        return
    print(f"  {APP_TAG}  --  {len(rows)} scene(s) in "
          f"{datetime.timedelta(seconds=int(elapsed))}"
          f"{f', {len(skipped)} skipped' if skipped else ''}")
    print(RULE)

    head = "  " + " ".join(f"{name:{al}{w}}" for name, w, al in COLS) + "  output"
    print(head)
    print(THIN)
    for r in rows:
        fps = f"{r['fps']:.2f}" if r.get("fps") else "  -  "
        n   = str(r.get("frames", "-"))
        if r["mode"] == "copy":
            lvl = rad = "-"
        else:
            lvl = f"{r.get('scale', 0):.2f}"
            rad = f"+-{r.get('radius','-')}"
        out = os.path.basename(r.get("out") or "-")
        cells = (_fit(r["name"], NW), r["mode"], lvl, rad, n, fps)
        line = "  " + " ".join(f"{c:{al}{w}}" for c, (_, w, al) in zip(cells, COLS))
        print(f"{line}  {_fit(out, NW)}")
    for nm in skipped:
        cells = (_fit(nm, NW), "-", "", "", "", "")
        line = "  " + " ".join(f"{c:{al}{w}}"
                               for c, (_, w, al) in zip(cells, COLS))
        print(f"{line}  (skipped)")
    tot = sum(r.get("frames", 0) for r in rows)
    if tot:
        print(THIN)
        tcells = ("total", "", "", "", str(tot), f"{tot/elapsed:.2f}")
        print("  " + " ".join(f"{c:{al}{w}}"
                              for c, (_, w, al) in zip(tcells, COLS)))
    print(RULE)

CONFIG_EPILOG = """
config precedence (each level beats the previous):
  1  built-in defaults
  2  <input folder>/cineflow_folder.json
  3  --config <file>
  4  the scene's own recipe:  <scene>/cineflow.json    (image folder)
                              <scene>_cineflow.json    (video file)

  Unknown keys abort -- at levels 2 and 3 the whole run before anything
  is processed, at level 4 only that scene.
"""

def parse_cli(argv):
    ap = argparse.ArgumentParser(
        description=f"{APP_TAG} -- batch processing",
        epilog=codec_table() + "\n" + CONFIG_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input",
                    help="Input: a video file or a folder of frames (TIFF, "
                         "JPG or PNG -- output is always TIFF), or a project "
                         "folder whose scenes (frame folders and video "
                         "files, mixed is fine) lie ONE level below. Every "
                         "frame needs a unique number at the end of its file "
                         "name; gaps are fine.")
    ap.add_argument("output", nargs="?", default=None,
                    help="Output folder. Without --tag the run writes "
                         "directly into it -- a single scene flat, a project "
                         "with its scene folders -- and the folder has to be "
                         "empty or new. With --tag it writes into a new "
                         "timestamped folder inside it. Default: output_dir "
                         "from the config, else results/<timestamp> next to "
                         "the input. Never the input folder or inside it.")
    ap.add_argument("--config", default=None, metavar="FILE",
                    help="Global JSON config -- see 'config precedence' "
                         "below.")
    ap.add_argument("--video-codec", default=DEFAULT_VIDEO_CODEC,
                    choices=sorted(VIDEO_CODECS),
                    help="Codec for video OUTPUT (default: %(default)s). "
                         "Applies only when a video is written, and it "
                         "decides the file extension -- see the table "
                         "below.")
    ap.add_argument("--video-range", default=None, choices=["pc", "tv"],
                    help="Force the range of INPUT videos -- overrides both "
                         "the tag and the measurement. pc = full (DaVinci: "
                         "'Data Levels: Full'), tv = limited. Untagged files "
                         "are measured, and that can go wrong on flat (Log) "
                         "material -- then say it here. No effect on image "
                         "input. With a YUV output codec the same value is "
                         "written to the output file.")
    ap.add_argument("--output-format", default=None, choices=["tiff", "video"],
                    help="Force the output format. Default: follows the "
                         "input (image dir -> TIFFs, video file -> video). "
                         "Forcing 'video' on image input writes tiff_fps "
                         "(default 18, see --fps) -- there is no frame rate "
                         "in an image folder to read.")
    ap.add_argument("--fps", default=None, type=float, metavar="N",
                    help="Frame rate of video output from an image folder "
                         "(with --output-format video), e.g. 16 for Normal 8. "
                         "Overrides tiff_fps from the configs. A video input "
                         "keeps its own frame rate.")
    ap.add_argument("--tag", default=None,
                    help="Write into a new folder <output>/<timestamp>_<tag> "
                         "instead of directly into the output folder -- for "
                         "comparing runs. '--tag texref-sweep' gives "
                         "2026-07-12_1834_texref-sweep.")
    ap.add_argument("--update", action="store_true",
                    help="Write into the output of an earlier run and compute "
                         "only what has changed: scenes whose recipe differs "
                         "from the one in their cineflow_run.json, and scenes "
                         "without one (new, aborted, or cleared by hand). The "
                         "others are skipped; frames are overwritten in "
                         "place. A changed input is not detected -- clear "
                         "that scene's output folder. Not with --tag.")
    ap.add_argument("--force-config", default=None, metavar="FILE",
                    help="Use THIS config and IGNORE the scenes' own recipes "
                         "(level 4 below). For A/B tests of several parameter "
                         "sets on the same frames, without duplicating them "
                         "-- give each run its own --tag to tell the results "
                         "apart. Replaces --config; cineflow_folder.json "
                         "still applies underneath.")

    if not argv:
        ap.print_help(sys.stderr)
        sys.exit(2)

    return ap.parse_args(argv)

def main(argv=None):
    args = parse_cli(argv if argv is not None else sys.argv[1:])

    forced = args.force_config is not None
    config = load_global_config(args.force_config if forced else args.config,
                                input_path=args.input)
    if args.fps is not None:
        if not args.fps > 0:
            sys.exit(f"[{APP_TAG}] ERROR: --fps must be a positive number.")
        config["tiff_fps"] = float(args.fps)
    scenes, notes = discover_scenes(args.input)
    run_dir, new = resolve_output(args.input, args.output, config, args.tag)
    if args.update:
        if args.tag:
            sys.exit(f"[{APP_TAG}] ERROR: --update writes into the output of "
                     f"an earlier run -- it cannot be combined with --tag.")
        if new:
            sys.exit(f"[{APP_TAG}] ERROR: --update needs the output folder of "
                     f"an earlier run.")
        check_output(run_dir, args.input, True)
    else:
        check_output(run_dir, args.input, new)

    print("=" * 68)
    print(f"  {APP_TAG}")
    print(f"  input:   {args.input}")
    print(f"  output:  {run_dir}{'  (new)' if new else ''}"
          f"{'  (update)' if args.update else ''}")
    if FOLDER_CONFIG_FILENAME in config["_config_sources"]:
        print(f"  config:  {FOLDER_CONFIG_FILENAME} (applies to every scene)")
    if forced:
        print(f"  config:  FORCED -- {args.force_config}")
        print("           (scene recipes are IGNORED)")

    if args.video_range:
        _FORCED_RANGE[0] = args.video_range
        print(f"  range:   FORCED -- {args.video_range}")
    print("=" * 68)

    print(f"[scenes] {len(scenes)} scene(s) found")
    for t in notes:
        print(f"  [scenes] NOTE: {t}")

    states = {}
    todo = scenes
    if args.update:
        import contextlib, io
        for scene in scenes:
            with contextlib.redirect_stdout(io.StringIO()):
                cfg = load_scene_config(config, scene, forced=forced)
            states[id(scene)] = ("new" if cfg is None else
                                 update_state(scene, cfg, run_dir,
                                              args.output_format,
                                              args.video_codec))
        count = {}
        for st in states.values():
            count[st] = count.get(st, 0) + 1
        parts = [f"{count[k]} {label}" for k, label in
                 (("same", "unchanged (skipped)"), ("changed", "changed"),
                  ("new", "new"), ("incomplete", "incomplete"),
                  ("format", "with another output format (skipped)"))
                 if count.get(k)]
        print(f"[update] {', '.join(parts)}")
        for scene in scenes:
            st = states[id(scene)]
            if st in ("changed", "new", "incomplete"):
                print(f"  [update] {st:<10} {scene.name}")
            elif st == "format":
                print(f"  [update] {scene.name}: the output there has another "
                      f"format -- clear it to compute this scene")
        todo = [s for s in scenes
                if states[id(s)] in ("changed", "new", "incomplete")]
        if not todo:
            print(f"[update] nothing to compute.")
            return

    if not check_disk_space(todo, config, run_dir, args.output_format,
                            video_codec=args.video_codec):
        sys.exit(f"[{APP_TAG}] aborted -- not enough disk space.")
    os.makedirs(run_dir, exist_ok=True)

    _loaded = {"model": None, "torch": None, "device": None}

    def get_pipeline(scene_cfg):
        if _loaded["model"] is None:
            p = build_pipeline(scene_cfg)
            _loaded["model"] = p.model
            _loaded["torch"] = p.torch
            _loaded["device"] = p.device
            return p
        return Pipeline(_loaded["torch"], _loaded["model"], _loaded["device"], scene_cfg)

    t_batch = time.time()
    summary = []
    skipped = []

    for i, scene in enumerate(todo):
        print(f"\n[{i+1}/{len(todo)}] {scene.name}  ({scene.kind})")
        scene_cfg = load_scene_config(config, scene, forced=forced)
        if scene_cfg is not None and args.fps is not None:
            scene_cfg["tiff_fps"] = float(args.fps)
        if args.update and states.get(id(scene)) in ("changed", "incomplete"):
            mark_incomplete(scene, run_dir, args.output_format,
                            args.video_codec)
        if scene_cfg is None:
            skipped.append(scene.name)
            continue
        mode = str(scene_cfg["mode"])
        result = None
        import flowcore as fcore

        _fb = str(scene_cfg.get("flow_backend", fcore.DEFAULT_BACKEND))
        if _fb not in fcore.ALL_BACKENDS:
            print(f"  [scene] WARNING: unknown flow_backend '{_fb}' -- skipped "
                  f"(valid: {' | '.join(fcore.ALL_BACKENDS)})")
            skipped.append(scene.name)
            continue
        if mode == "copy":
            result = run_copy(scene, scene_cfg, run_dir,
                             args.output_format, args.video_codec)
        elif mode in ("best", "dustA", "dustB"):
            want = str(scene_cfg.get("flow_backend", "RAFT"))
            import flowcore as _fc
            try:
                if not _fc.backend_is_gpu(want) or not _torch_available():
                    result = run_cpu_scene(scene, scene_cfg, run_dir,
                                           args.output_format,
                                           args.video_codec)
                else:
                    pipeline = get_pipeline(scene_cfg)
                    result = run_pipeline_scene(scene, scene_cfg, run_dir,
                                                pipeline, args.output_format,
                                                args.video_codec)
            except Exception as e:
                print(f"  [{mode}] ERROR: {type(e).__name__}: {e}")
                print(f"  [{mode}] scene aborted -- continuing with the "
                      f"next one.")
                result = None
                skipped.append(scene.name)
        else:
            print(f"  [scene] WARNING: unknown mode '{mode}' -- skipped "
                  f"(valid: {' | '.join(MODES)})")
            skipped.append(scene.name)
        if result:
            result.update({"name": scene.name, "mode": mode,
                           "scale": scene_cfg["downscale"],
                           "radius": scene_cfg["context"]})
            summary.append(result)

    _print_summary(summary, time.time() - t_batch, skipped)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
        print(f"[{APP_TAG}] aborted by user (Ctrl+C).")
        print(f"[{APP_TAG}] Partial output stays where it is.")
        sys.exit(130)
