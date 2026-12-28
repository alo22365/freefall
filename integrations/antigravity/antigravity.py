"""Local, stdio-only optimized adapter (v3) for Freefall v0.3.0 on macOS.

Keeps /Applications/Freefall.app untouched (preserving its signature and TCC grants),
enforces Freefall's live Private-mode scope and safety boundaries, and provides:
1. Window-bound background Quartz CGEventPostToPid execution (NSEvent windowNumber
   field 51 + window-local top-left coordinates + chunked pixel scrolling + smooth
   HTML5/Pointer drag + numeric PID resolution + AXWebArea key routing).
2. Fast in-process AX snapshot mapped into Freefall JPEG pixel space, including
   scroll progress (y/max/pct), multi-window selection, and universal visual surface
   detection (canvas, large image, SVG/diagram).
3. Smart auto-image attachment with lightweight 100px JPEG-pixel coordinate ruler
   overlay and optional crop zoom so visual/canvas coordinates can be read directly
   without mental ratio math.
4. Lightweight live socket probe (`tasks`) on warm text-only observes to avoid
   redundant JPEG transfers while keeping strict live-connection verification.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re
import shlex
import struct
import time
from dataclasses import dataclass
from typing import Any

import ApplicationServices as AS
import CoreFoundation as CF
import Quartz as Q
from AppKit import NSEvent, NSEventTypeKeyDown, NSWorkspace
from PIL import Image, ImageDraw, ImageFont
from freefall.act.keys import KEY_CODES, MODIFIERS, flags_for, normalize_key
from freefall.mcp import build
from freefall.server import socket_path
from mcp.types import ImageContent, TextContent

OUR_TAG = 0x05C7D1FE
FREEFALL_BUNDLE = "ai.freefall.app"

SESSION_CHORDS: tuple[frozenset[str], ...] = (
    frozenset({"control", "cmd", "q"}),
    frozenset({"cmd", "shift", "q"}),
    frozenset({"cmd", "option", "shift", "q"}),
    frozenset({"cmd", "option", "escape"}),
    frozenset({"cmd", "option", "shift", "escape"}),
)
APP_ONLY_CHORDS: tuple[frozenset[str], ...] = (
    frozenset({"cmd", "space"}),
    frozenset({"cmd", "option", "space"}),
    frozenset({"cmd", "tab"}),
    frozenset({"cmd", "shift", "tab"}),
    frozenset({"cmd", "option", "d"}),
    frozenset({"cmd", "f5"}),
    frozenset({"cmd", "option", "f5"}),
    frozenset({"control", "f2"}),
    frozenset({"control", "f3"}),
    frozenset({"control", "f8"}),
    frozenset({"cmd", "shift", "3"}),
    frozenset({"cmd", "shift", "4"}),
    frozenset({"cmd", "shift", "5"}),
    frozenset({"cmd", "shift", "control", "3"}),
    frozenset({"cmd", "shift", "control", "4"}),
    frozenset({"cmd", "shift", "control", "5"}),
)

INTERACTIVE_ROLES = {
    "AXButton",
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXLink",
    "AXCheckBox",
    "AXRadioButton",
    "AXSlider",
    "AXTab",
    "AXMenuItem",
    "AXMenuButton",
    "AXPopUpButton",
}
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}
SKIP_SUBTREE_ROLES = {"AXToolbar", "AXTabGroup", "AXMenuBar"}
VISUAL_KEYWORDS = ("canvas", "svg", "graphic", "diagram", "chart", "map")


def _jpeg_size(raw: bytes) -> tuple[int, int] | None:
    """Fast JPEG SOF dimension parser (<0.05 ms, no PIL decode)."""
    n = len(raw)
    if n < 4 or raw[0] != 0xFF or raw[1] != 0xD8:
        return None
    i = 2
    while i + 9 < n:
        if raw[i] != 0xFF:
            i += 1
            continue
        while i < n and raw[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = raw[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if i + 2 > n:
            break
        seg_len = (raw[i] << 8) | raw[i + 1]
        if seg_len < 2 or i + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = (raw[i + 3] << 8) | raw[i + 4]
            w = (raw[i + 5] << 8) | raw[i + 6]
            return (w, h)
        i += seg_len
    return None


def _draw_coordinate_ruler(
    jpeg_b64: str,
    canvas_rects: list[list[int]] | None = None,
    crop: list[int] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Overlay a lightweight JPEG-pixel coordinate ruler & faint grid (labels always in full-frame JPEG pixels)."""
    raw = base64.b64decode(jpeg_b64)
    img = Image.open(io.BytesIO(raw)).convert("RGBA")
    full_w, full_h = img.size

    ox, oy, cw, ch = 0, 0, full_w, full_h
    scale = 1.0
    if crop and len(crop) == 4:
        cx, cy, rw, rh = [int(v) for v in crop]
        x1 = max(0, min(full_w - 2, cx))
        y1 = max(0, min(full_h - 2, cy))
        x2 = max(x1 + 2, min(full_w, cx + max(2, rw)))
        y2 = max(y1 + 2, min(full_h, cy + max(2, rh)))
        img = img.crop((x1, y1, x2, y2))
        ox, oy, cw, ch = x1, y1, x2 - x1, y2 - y1
        # Upscale small crops for legibility while keeping labels in original JPEG pixels
        max_dim = max(cw, ch)
        if max_dim < 720:
            scale = min(2.0, 720.0 / max(1, max_dim))
            img = img.resize((round(cw * scale), round(ch * scale)), Image.Resampling.LANCZOS)

    w, h = img.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()

    # Use 50px grid for zoomed crops, 100px for full-frame images
    major_step = 50 if (crop is not None and max(cw, ch) <= 600) else 100
    minor_step = major_step // 2

    def to_img_x(orig_x: int) -> int:
        return round((orig_x - ox) * scale)

    def to_img_y(orig_y: int) -> int:
        return round((orig_y - oy) * scale)

    def draw_pill(px: int, py: int, text: str) -> None:
        tw = len(text) * 6 + 6
        th = 13
        rx = max(1, min(w - tw - 1, px))
        ry = max(1, min(h - th - 1, py))
        draw.rectangle([(rx, ry), (rx + tw, ry + th)], fill=(15, 23, 42, 190))
        draw.text((rx + 3, ry + 2), text, fill=(255, 255, 255, 255), font=font)

    # Start from first multiple of minor_step inside [ox, ox + cw]
    x_start = ((ox + minor_step - 1) // minor_step) * minor_step
    for gx in range(x_start, ox + cw, minor_step):
        ix = to_img_x(gx)
        if not (0 <= ix < w):
            continue
        if gx % major_step == 0:
            draw.line([(ix, 0), (ix, h)], fill=(37, 99, 235, 58), width=1)
            draw_pill(ix - 12, 2, str(gx))
        else:
            draw.line([(ix, 0), (ix, h)], fill=(37, 99, 235, 26), width=1)
            draw.line([(ix, 0), (ix, 7)], fill=(15, 23, 42, 140), width=1)

    y_start = ((oy + minor_step - 1) // minor_step) * minor_step
    for gy in range(y_start, oy + ch, minor_step):
        iy = to_img_y(gy)
        if not (0 <= iy < h):
            continue
        if gy % major_step == 0:
            draw.line([(0, iy), (w, iy)], fill=(37, 99, 235, 58), width=1)
            draw_pill(2, iy - 6, str(gy))
        else:
            draw.line([(0, iy), (w, iy)], fill=(37, 99, 235, 26), width=1)
            draw.line([(0, iy), (7, iy)], fill=(15, 23, 42, 140), width=1)

    # Extra crisp ticks along the top/left border of detected canvas/visual boxes
    if canvas_rects and crop is None:
        for rect in canvas_rects[:3]:
            rx, ry, rw, rh = rect
            draw.rectangle([(rx, ry), (rx + rw, ry + rh)], outline=(37, 99, 235, 130), width=1)
            cx_start = ((rx + major_step - 1) // major_step) * major_step
            for gx in range(cx_start, rx + rw, major_step):
                draw_pill(gx - 12, max(16, ry - 15), str(gx))
            cy_start = ((ry + major_step - 1) // major_step) * major_step
            for gy in range(cy_start, ry + rh, major_step):
                draw_pill(max(26, rx - 28), gy - 6, str(gy))

    out_img = Image.alpha_composite(img, overlay).convert("RGB")
    buf = io.BytesIO()
    out_img.save(buf, format="JPEG", quality=82)
    meta = {
        "grid_step_px": major_step,
        "coord_space": "full_frame_jpeg_pixels",
        "full_size": [full_w, full_h],
    }
    if crop is not None:
        meta["crop_rect"] = [ox, oy, cw, ch]
    return base64.b64encode(buf.getvalue()).decode("ascii"), meta


@dataclass
class FrameGeometry:
    pid: int
    shot_w: int
    shot_h: int
    area_x: float
    area_y: float
    area_w: float
    area_h: float
    windows: list[tuple[int, dict[str, float], str]]
    preferred_wid: int | None = None

    def shot_to_global(self, x: float, y: float) -> tuple[float, float]:
        x = min(max(float(x), 0.0), float(self.shot_w - 1))
        y = min(max(float(y), 0.0), float(self.shot_h - 1))
        gx = self.area_x + (x + 0.5) * self.area_w / self.shot_w
        gy = self.area_y + (y + 0.5) * self.area_h / self.shot_h
        return round(gx, 1), round(gy, 1)

    def global_to_shot(self, gx: float, gy: float) -> tuple[int, int]:
        sx = round((gx - self.area_x) * self.shot_w / max(1.0, self.area_w))
        sy = round((gy - self.area_y) * self.shot_h / max(1.0, self.area_h))
        return sx, sy

    def rect_to_shot(self, x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
        x1, y1 = self.global_to_shot(x, y)
        x2, y2 = self.global_to_shot(x + w, y + h)
        return (x1, y1, max(1, x2 - x1), max(1, y2 - y1))

    def primary_window(self) -> tuple[int, dict[str, float], str] | None:
        if self.preferred_wid is not None:
            for item in self.windows:
                if item[0] == self.preferred_wid:
                    return item
        if not self.windows:
            return None
        return max(self.windows, key=lambda item: item[1]["Width"] * item[1]["Height"])

    def window_at(self, gx: float, gy: float) -> tuple[int, dict[str, float]] | None:
        if self.preferred_wid is not None:
            for wid, b, _ in self.windows:
                if wid == self.preferred_wid:
                    return wid, b
        for wid, b, _ in self.windows:
            if b["X"] <= gx <= b["X"] + b["Width"] and b["Y"] <= gy <= b["Y"] + b["Height"]:
                return wid, b
        pw = self.primary_window()
        return (pw[0], pw[1]) if pw else None


def _displays() -> list[tuple[float, float, float, float]]:
    err, active, cnt = Q.CGGetActiveDisplayList(16, None, None)
    if err != 0 or not cnt:
        b = Q.CGDisplayBounds(Q.CGMainDisplayID())
        return [(float(b.origin.x), float(b.origin.y), float(b.size.width), float(b.size.height))]
    out = []
    for d in active[:cnt]:
        b = Q.CGDisplayBounds(d)
        out.append((float(b.origin.x), float(b.origin.y), float(b.size.width), float(b.size.height)))
    return out


def _pid_windows(pid: int) -> list[tuple[int, dict[str, float], str]]:
    info = Q.CGWindowListCopyWindowInfo(
        Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
        Q.kCGNullWindowID,
    ) or []
    out: list[tuple[int, dict[str, float], str]] = []
    for w in info:
        if w.get("kCGWindowOwnerPID") != pid or w.get("kCGWindowLayer") != 0:
            continue
        b = w.get("kCGWindowBounds")
        if not b:
            continue
        bw, bh = float(b["Width"]), float(b["Height"])
        if bw < 8 or bh < 8:
            continue
        title = str(w.get("kCGWindowName") or "")
        out.append(
            (
                int(w["kCGWindowNumber"]),
                {"X": float(b["X"]), "Y": float(b["Y"]), "Width": bw, "Height": bh},
                title,
            )
        )
    return out


def _window_sig(wins: list[tuple[int, dict[str, float], str]]) -> tuple[Any, ...]:
    return tuple((wid, round(b["X"]), round(b["Y"]), round(b["Width"]), round(b["Height"])) for wid, b, _ in wins)


def _compute_geometry(
    pid: int,
    shot_w: int,
    shot_h: int,
    window_title: str | None = None,
    preferred_wid: int | None = None,
) -> FrameGeometry:
    """Replicate Freefall Capture.swift appRegion(pid, in: display, pad: 8)."""
    wins = _pid_windows(pid)
    if not wins:
        raise ValueError("Private app has no visible window on screen.")

    chosen_wid = preferred_wid
    if window_title:
        needle = window_title.strip().lower()
        for wid, _, wt in wins:
            if needle in wt.lower():
                chosen_wid = wid
                break

    # Pick display containing the first normal window's center
    largest = max(wins, key=lambda item: item[1]["Width"] * item[1]["Height"])
    b0 = largest[1]
    cx0, cy0 = b0["X"] + b0["Width"] / 2.0, b0["Y"] + b0["Height"] / 2.0
    disps = _displays()
    disp = disps[0]
    for d in disps:
        if d[0] <= cx0 <= d[0] + d[2] and d[1] <= cy0 <= d[1] + d[3]:
            disp = d
            break
    dx, dy, dw, dh = disp
    xs1, ys1, xs2, ys2 = [], [], [], []
    for _, b, _ in wins:
        wx1, wy1 = b["X"], b["Y"]
        wx2, wy2 = wx1 + b["Width"], wy1 + b["Height"]
        if wx2 > dx and wx1 < dx + dw and wy2 > dy and wy1 < dy + dh:
            xs1.append(wx1)
            ys1.append(wy1)
            xs2.append(wx2)
            ys2.append(wy2)
    if not xs1:
        ax, ay, aw, ah = dx, dy, dw, dh
    else:
        pad = 8.0
        ax1 = max(dx, min(xs1) - pad)
        ay1 = max(dy, min(ys1) - pad)
        ax2 = min(dx + dw, max(xs2) + pad)
        ay2 = min(dy + dh, max(ys2) + pad)
        ax, ay, aw, ah = ax1, ay1, max(1.0, ax2 - ax1), max(1.0, ay2 - ay1)
    return FrameGeometry(
        pid=pid,
        shot_w=shot_w,
        shot_h=shot_h,
        area_x=ax,
        area_y=ay,
        area_w=aw,
        area_h=ah,
        windows=wins,
        preferred_wid=chosen_wid,
    )


def _resolve_target_pid(who: str) -> int:
    if who.isdecimal():
        pid = int(who)
        try:
            os.kill(pid, 0)
        except OSError as exc:
            raise ValueError("Private app closed. Select a running app in Freefall Privacy.") from exc
        return pid
    q = who.lower()
    apps = NSWorkspace.sharedWorkspace().runningApplications() or []
    for app in apps:
        if (app.bundleIdentifier() or "").lower() == q:
            return int(app.processIdentifier())
    for app in apps:
        if (app.localizedName() or "").lower() == q:
            return int(app.processIdentifier())
    for app in apps:
        url = app.executableURL()
        if url and (url.lastPathComponent() or "").lower() == q:
            return int(app.processIdentifier())
    raise ValueError(f"Private app '{who}' is not running. Select a running app in Freefall Privacy.")


# ---------------------------------------------------------------------------
# Fast in-process AX Snapshot (with scroll progress, multi-window & SVG/canvas)
# ---------------------------------------------------------------------------


class AXInspector:
    def __init__(self) -> None:
        self._enhanced_pids: set[int] = set()

    @staticmethod
    def _attr(el: Any, name: str) -> Any:
        try:
            err, val = AS.AXUIElementCopyAttributeValue(el, name, None)
            return val if err == 0 else None
        except Exception:
            return None

    @classmethod
    def _frame(cls, el: Any) -> tuple[float, float, float, float] | None:
        pos = cls._attr(el, "AXPosition")
        sz = cls._attr(el, "AXSize")
        if pos is None or sz is None:
            return None
        try:
            ok1, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
            ok2, s = AS.AXValueGetValue(sz, AS.kAXValueCGSizeType, None)
            if ok1 and ok2 and s.width > 0 and s.height > 0:
                return (float(p.x), float(p.y), float(s.width), float(s.height))
        except Exception:
            return None
        return None

    def ensure_enhanced(self, pid: int) -> Any:
        app = AS.AXUIElementCreateApplication(pid)
        if pid not in self._enhanced_pids:
            try:
                AS.AXUIElementSetAttributeValue(app, "AXEnhancedUserInterface", True)
                AS.AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)
            except Exception:
                pass
            self._enhanced_pids.add(pid)
        return app

    def _match_ax_window(
        self,
        app: Any,
        geom: FrameGeometry,
        window_title: str | None = None,
    ) -> tuple[Any | None, dict[str, float] | None]:
        pw = geom.primary_window()
        main_bounds = pw[1] if pw else None
        ax_wins = list(self._attr(app, "AXWindows") or [])
        if not ax_wins:
            return None, main_bounds

        if window_title:
            needle = window_title.strip().lower()
            for w in ax_wins:
                t = str(self._attr(w, "AXTitle") or "")
                if needle in t.lower():
                    fr = self._frame(w)
                    if fr:
                        b = {"X": fr[0], "Y": fr[1], "Width": fr[2], "Height": fr[3]}
                        # Update geom.preferred_wid if a CGWindow matches this frame
                        for wid, cb, _ in geom.windows:
                            if abs(cb["X"] - fr[0]) <= 4 and abs(cb["Y"] - fr[1]) <= 4 and abs(cb["Width"] - fr[2]) <= 4:
                                geom.preferred_wid = wid
                                break
                        return w, b
                    return w, main_bounds

        # Match preferred CGWindow frame if set, else pick largest AXWindow
        if main_bounds:
            for w in ax_wins:
                fr = self._frame(w)
                if fr and abs(fr[0] - main_bounds["X"]) <= 6 and abs(fr[1] - main_bounds["Y"]) <= 6 and abs(fr[2] - main_bounds["Width"]) <= 6:
                    return w, main_bounds

        ax_wins.sort(key=lambda w: (fr := self._frame(w)) and (fr[2] * fr[3]) or 0.0, reverse=True)
        return ax_wins[0], main_bounds

    def _find_web_area(
        self,
        app: Any,
        geom: FrameGeometry,
        window_title: str | None = None,
    ) -> tuple[Any, dict[str, float] | None, Any | None]:
        target_ax_win, main_bounds = self._match_ax_window(app, geom, window_title=window_title)

        # 1) Fast hit-test inside target window bounds (only when single main window or matched bounds)
        if main_bounds and not window_title:
            b = main_bounds
            probe_pts = (
                (b["X"] + b["Width"] * 0.5, b["Y"] + b["Height"] * 0.55),
                (b["X"] + b["Width"] * 0.25, b["Y"] + b["Height"] * 0.35),
                (b["X"] + b["Width"] * 0.3, b["Y"] + min(b["Height"] - 40, 220)),
                (b["X"] + b["Width"] * 0.5, b["Y"] + b["Height"] * 0.3),
            )
            for px, py in probe_pts:
                try:
                    err, hit = AS.AXUIElementCopyElementAtPosition(app, float(px), float(py), None)
                except Exception:
                    continue
                if err != 0 or hit is None:
                    continue
                cur = hit
                for _ in range(28):
                    if cur is None:
                        break
                    role = self._attr(cur, "AXRole")
                    if role == "AXWebArea":
                        return cur, main_bounds, target_ax_win
                    if role in ("AXWindow", "AXApplication"):
                        break
                    cur = self._attr(cur, "AXParent")

        # 2) Fallback: walk down target AXWindow skipping toolbar/tabgroup
        if target_ax_win is None:
            return None, main_bounds, None
        q = [(target_ax_win, 0)]
        seen = 0
        while q and seen < 260:
            el, depth = q.pop(0)
            seen += 1
            role = str(self._attr(el, "AXRole") or "")
            if role == "AXWebArea":
                return el, main_bounds, target_ax_win
            if role in SKIP_SUBTREE_ROLES or depth >= 16:
                continue
            for ch in self._attr(el, "AXChildren") or []:
                q.append((ch, depth + 1))
        return target_ax_win, main_bounds, target_ax_win

    def _compute_scroll(self, web_area: Any, win_bounds: dict[str, float] | None) -> dict[str, Any] | None:
        """Compute vertical scroll progress from AXWebArea children extent vs visible viewport."""
        if web_area is None or win_bounds is None:
            return None
        web_fr = self._frame(web_area)
        vp_y = web_fr[1] if web_fr else (win_bounds["Y"] + 88.0)
        vp_h = web_fr[3] if web_fr else max(100.0, win_bounds["Height"] - 88.0)
        vp_h = min(vp_h, win_bounds["Y"] + win_bounds["Height"] - vp_y)
        if vp_h <= 40:
            return None
        children = self._attr(web_area, "AXChildren") or []
        min_y: float | None = None
        max_y: float | None = None
        for ch in children[:80]:
            fr = self._frame(ch)
            if fr is None:
                continue
            y1, y2 = fr[1], fr[1] + fr[3]
            min_y = y1 if min_y is None else min(min_y, y1)
            max_y = y2 if max_y is None else max(max_y, y2)
        if min_y is None or max_y is None:
            return None
        content_h = max_y - min_y
        max_scroll = content_h - vp_h
        if max_scroll <= 60:
            return None
        scrolled = max(0.0, vp_y - min_y)
        pct = round(min(100.0, max(0.0, scrolled * 100.0 / max_scroll)))
        return {"y": round(scrolled), "max": round(max_scroll), "pct": pct}

    def snapshot(
        self,
        geom: FrameGeometry,
        max_nodes: int = 450,
        window_title: str | None = None,
    ) -> dict[str, Any]:
        first_enhance = geom.pid not in self._enhanced_pids
        app = self.ensure_enhanced(geom.pid)
        root, win_bounds, ax_win = self._find_web_area(app, geom, window_title=window_title)
        if first_enhance and (root is None or str(self._attr(root, "AXRole") or "") != "AXWebArea"):
            time.sleep(0.15)
            root, win_bounds, ax_win = self._find_web_area(app, geom, window_title=window_title)

        # List visible normal windows (skip tiny <120x80 capture indicator overlays)
        win_list = []
        for idx, (wid, b, wt) in enumerate(geom.windows):
            if b["Width"] >= 120 and b["Height"] >= 80:
                win_list.append({
                    "wid": wid,
                    "title": wt,
                    "rect": list(geom.rect_to_shot(b["X"], b["Y"], b["Width"], b["Height"])),
                    "selected": (wid == geom.preferred_wid) or (geom.preferred_wid is None and idx == 0),
                })

        if root is None:
            return {
                "elements": [],
                "element_map": {},
                "page_text": [],
                "has_canvas": False,
                "canvas_rects": [],
                "scroll": None,
                "windows": win_list,
                "title": "",
                "url": "",
            }

        root_role = str(self._attr(root, "AXRole") or "")
        title = str(self._attr(root, "AXTitle") or "")
        if not title and ax_win is not None:
            title = str(self._attr(ax_win, "AXTitle") or "")
        url_obj = self._attr(root, "AXURL")
        url = str(url_obj) if url_obj else ""
        scroll_info = self._compute_scroll(root, win_bounds) if root_role == "AXWebArea" else None

        if win_bounds:
            vx1, vy1 = win_bounds["X"], win_bounds["Y"]
            vx2, vy2 = vx1 + win_bounds["Width"], vy1 + win_bounds["Height"]
        else:
            vx1, vy1 = geom.area_x, geom.area_y
            vx2, vy2 = vx1 + geom.area_w, vy1 + geom.area_h

        web_fr = self._frame(root)
        if root_role == "AXWebArea" and web_fr:
            vx1 = max(vx1, web_fr[0])
            vx2 = min(vx2, web_fr[0] + web_fr[2])

        elements: list[str] = []
        element_map: dict[int, tuple[int, int]] = {}
        page_text: list[str] = []
        seen_text: set[str] = set()
        canvas_rects: list[list[int]] = []
        has_canvas = False
        doc_min_y: float | None = None
        doc_max_y: float | None = None

        stack = [(root, 0)]
        visited = 0
        el_idx = 0

        while stack and visited < max_nodes:
            el, depth = stack.pop()
            visited += 1
            role = str(self._attr(el, "AXRole") or "")
            if role in SKIP_SUBTREE_ROLES and root_role != "AXWebArea":
                continue

            subrole = str(self._attr(el, "AXSubrole") or "")
            role_desc = str(self._attr(el, "AXRoleDescription") or "")
            dom_id = str(self._attr(el, "AXDOMIdentifier") or "")
            el_title = str(self._attr(el, "AXTitle") or "").strip()
            el_desc = str(self._attr(el, "AXDescription") or "").strip()
            val = self._attr(el, "AXValue")
            val_s = str(val).strip() if isinstance(val, (str, int, float)) else ""
            fr = self._frame(el)
            children = self._attr(el, "AXChildren") or [] if depth < 14 else []

            visible = False
            if fr:
                fx, fy, fw, fh = fr
                if depth > 0 and root_role == "AXWebArea" and fh < 20000:
                    doc_min_y = fy if doc_min_y is None else min(doc_min_y, fy)
                    doc_max_y = (fy + fh) if doc_max_y is None else max(doc_max_y, fy + fh)
                cx, cy = fx + fw / 2.0, fy + fh / 2.0
                if vx1 - 4 <= cx <= vx2 + 4 and vy1 - 4 <= cy <= vy2 + 4:
                    visible = True

            if visible and fr:
                fx, fy, fw, fh = fr
                sx, sy, sw, sh = geom.rect_to_shot(fx, fy, fw, fh)
                scx, scy = sx + sw // 2, sy + sh // 2

                # Detect canvas, large image, SVG / graphic surface, or large empty drawing box
                meta_lower = f"{subrole} {role_desc} {dom_id}".lower()
                is_visual = (
                    role == "AXCanvas"
                    or (role == "AXImage" and fw >= 120 and fh >= 120)
                    or (
                        fw >= 140
                        and fh >= 120
                        and any(kw in meta_lower for kw in VISUAL_KEYWORDS)
                    )
                    or (
                        role == "AXGroup"
                        and not children
                        and not el_title
                        and not val_s
                        and fw >= 240
                        and fh >= 180
                    )
                )
                # Detect contenteditable rich-text container
                is_editable_group = (
                    role == "AXGroup"
                    and ("editable" in role_desc.lower() or dom_id in ("editor", "richtext", "content"))
                    and bool(self._attr(el, "AXSelectedTextRange") is not None)
                )

                if is_visual:
                    has_canvas = True
                    # Avoid duplicate nested rects
                    if not any(abs(r[0] - sx) <= 6 and abs(r[1] - sy) <= 6 and abs(r[2] - sw) <= 12 for r in canvas_rects):
                        canvas_rects.append([sx, sy, sw, sh])
                        el_idx += 1
                        element_map[el_idx] = (scx, scy)
                        kind = "svg" if "svg" in meta_lower else "canvas"
                        tag = f" id={dom_id}" if dom_id else ""
                        elements.append(f"#{el_idx} {kind}{tag} @({scx},{scy}) rect=[{sx},{sy},{sw},{sh}]")

                elif role in INTERACTIVE_ROLES or is_editable_group:
                    label = el_title or el_desc or (val_s if role not in TEXT_ROLES else "")
                    label = " ".join(label.split())[:80]
                    el_idx += 1
                    element_map[el_idx] = (scx, scy)
                    short_role = "richtext" if is_editable_group else role.removeprefix("AX").lower()
                    entry = f"#{el_idx} {short_role}"
                    if label:
                        entry += f' "{label}"'
                    if (role in TEXT_ROLES or is_editable_group) and val_s:
                        entry += f' value="{val_s[:60]}"'
                    entry += f" @({scx},{scy})"
                    elements.append(entry)

                elif role == "AXStaticText":
                    txt = " ".join((val_s or el_title or el_desc).split())
                    if txt:
                        if txt not in seen_text and len(page_text) < 40:
                            seen_text.add(txt)
                            page_text.append(txt[:120])
                        if len(txt) <= 24 and fw <= 360 and fh <= 240:
                            el_idx += 1
                            element_map[el_idx] = (scx, scy)
                            elements.append(f'#{el_idx} text "{txt}" @({scx},{scy})')

            if children:
                for ch in reversed(children):
                    stack.append((ch, depth + 1))

        if scroll_info is None and root_role == "AXWebArea" and doc_min_y is not None and doc_max_y is not None:
            vp_y = web_fr[1] if web_fr else (vy1 + 88.0)
            vp_h = min(web_fr[3], vy2 - vp_y) if web_fr else max(100.0, vy2 - vp_y)
            max_scroll = (doc_max_y - doc_min_y) - vp_h
            if max_scroll > 80:
                scrolled = max(0.0, vp_y - doc_min_y)
                pct = round(min(100.0, max(0.0, scrolled * 100.0 / max_scroll)))
                scroll_info = {"y": round(scrolled), "max": round(max_scroll), "pct": pct}

        return {
            "elements": elements[:100],
            "element_map": element_map,
            "page_text": page_text,
            "has_canvas": has_canvas,
            "canvas_rects": canvas_rects,
            "scroll": scroll_info,
            "windows": win_list,
            "title": title,
            "url": url,
        }


# ---------------------------------------------------------------------------
# Window-Bound Background Quartz Executor
# ---------------------------------------------------------------------------


class WindowBoundExecutor:
    """Delivers background click, double, drag, scroll, type, replace, press to target_pid
    without stealing focus or moving the real mouse cursor."""

    def __init__(self, ax: AXInspector) -> None:
        self.ax = ax
        self.src = Q.CGEventSourceCreate(Q.kCGEventSourceStatePrivate)
        Q.CGEventSourceSetLocalEventsSuppressionInterval(self.src, 0.0)
        self._ev_num = 100
        self._last_focused: Any = None
        self._layout_fp: tuple[str, ...] | None = None
        self._char_table: dict[str, tuple[int, int]] = {}

    def _next_ev_num(self) -> int:
        self._ev_num += 1
        return self._ev_num

    @staticmethod
    def _bind_window(ev: Any, pid: int, wid: int, bounds: dict[str, float], gx: float, gy: float) -> Any:
        Q.CGEventSetIntegerValueField(ev, 51, wid)
        Q.CGEventSetIntegerValueField(ev, 91, wid)
        Q.CGEventSetIntegerValueField(ev, 92, wid)
        Q.CGEventSetIntegerValueField(ev, 40, pid)
        Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, OUR_TAG)
        raw = bytearray(bytes(Q.CGEventCreateData(None, ev)))
        wtlx = float(gx - bounds["X"])
        wtly = float(gy - bounds["Y"])
        struct.pack_into(">ff", raw, 32, float(gx), float(gy))
        struct.pack_into(">ff", raw, 44, wtlx, wtly)
        return Q.CGEventCreateFromData(None, bytes(raw))

    @staticmethod
    def _mouse_types(button: str) -> tuple[int, int, int, int]:
        return {
            "left": (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft),
            "right": (
                Q.kCGEventRightMouseDown,
                Q.kCGEventRightMouseUp,
                Q.kCGEventRightMouseDragged,
                Q.kCGMouseButtonRight,
            ),
            "middle": (
                Q.kCGEventOtherMouseDown,
                Q.kCGEventOtherMouseUp,
                Q.kCGEventOtherMouseDragged,
                Q.kCGMouseButtonCenter,
            ),
        }[button]

    def _post_mouse(
        self,
        pid: int,
        wid: int,
        bounds: dict[str, float],
        etype: int,
        btn: int,
        gx: float,
        gy: float,
        click_state: int = 1,
        pressure: float = 0.0,
    ) -> None:
        ev = Q.CGEventCreateMouseEvent(self.src, etype, (gx, gy), btn)
        if etype in (
            Q.kCGEventLeftMouseDown,
            Q.kCGEventLeftMouseUp,
            Q.kCGEventRightMouseDown,
            Q.kCGEventRightMouseUp,
            Q.kCGEventOtherMouseDown,
            Q.kCGEventOtherMouseUp,
        ):
            Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, click_state)
            Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventNumber, self._next_ev_num())
            Q.CGEventSetDoubleValueField(ev, Q.kCGMouseEventPressure, pressure)
        ev = self._bind_window(ev, pid, wid, bounds, gx, gy)
        Q.CGEventPostToPid(pid, ev)

    def _probe_char(self, code: int, flags: int) -> str:
        probe = Q.CGEventCreateKeyboardEvent(self.src, code, True)
        Q.CGEventSetFlags(probe, flags)
        ns = NSEvent.eventWithCGEvent_(probe)
        if not ns or ns.type() != NSEventTypeKeyDown:
            return ""
        return (ns.characters() or "").lower()

    def _char_stroke(self, ch: str) -> tuple[int, int]:
        fp_codes = (0, 6, 10, 12, 24, 29, 30, 33, 43, 50)
        fp = tuple(self._probe_char(c, 0) for c in fp_codes)
        if fp != self._layout_fp or not self._char_table:
            layers = (
                0,
                Q.kCGEventFlagMaskShift,
                Q.kCGEventFlagMaskAlternate,
                Q.kCGEventFlagMaskShift | Q.kCGEventFlagMaskAlternate,
            )
            table: dict[str, tuple[int, int]] = {}
            for fl in layers:
                for c in (*range(51), 93, 94):
                    s = self._probe_char(c, fl)
                    if len(s) == 1 and ord(s) >= 0x20 and s not in table:
                        table[s] = (c, fl)
            self._char_table = table
            self._layout_fp = fp
        if ch in self._char_table:
            return self._char_table[ch]
        if ch in KEY_CODES:
            return KEY_CODES[ch], 0
        raise ValueError(f"unsupported key: {ch}")

    @staticmethod
    def _check_refused_chord(keys: list[str]) -> None:
        norm = set()
        for k in keys:
            nk = normalize_key(k) or k.lower()
            if nk.startswith("right") and nk != "right":
                nk = nk[5:]
            if nk not in ("fn", "globe"):
                norm.add(nk)
        fs = frozenset(norm)
        if fs in SESSION_CHORDS or fs in APP_ONLY_CHORDS:
            raise ValueError(f"bad_command: system shortcut refused ({'+'.join(keys)})")

    def _ax_focus_at(self, pid: int, gx: float, gy: float) -> Any:
        app = self.ax.ensure_enhanced(pid)
        try:
            err, hit = AS.AXUIElementCopyElementAtPosition(app, float(gx), float(gy), None)
        except Exception:
            return None
        if err != 0 or hit is None:
            return None
        cur = hit
        for _ in range(5):
            if cur is None:
                break
            role = str(self.ax._attr(cur, "AXRole") or "")
            if role in TEXT_ROLES or (role == "AXGroup" and self.ax._attr(cur, "AXSelectedTextRange") is not None):
                AS.AXUIElementSetAttributeValue(cur, "AXFocused", True)
                self._last_focused = cur
                return cur
            cur = self.ax._attr(cur, "AXParent")
        return None

    def _ax_type(self, pid: int, text: str, replace_all: bool = False) -> bool:
        app = self.ax.ensure_enhanced(pid)
        focused = self.ax._attr(app, "AXFocusedUIElement")
        candidates = [c for c in (focused, self._last_focused) if c is not None]
        for el in candidates:
            role = str(self.ax._attr(el, "AXRole") or "")
            subrole = str(self.ax._attr(el, "AXSubrole") or "")
            if role not in TEXT_ROLES or subrole == "AXSecureTextField":
                continue
            before = self.ax._attr(el, "AXValue")
            before_s = str(before) if isinstance(before, (str, int, float)) else ""

            if replace_all:
                err_v, settable_v = AS.AXUIElementIsAttributeSettable(el, "AXValue", None)
                if err_v == 0 and settable_v and AS.AXUIElementSetAttributeValue(el, "AXValue", text) == 0:
                    for _ in range(8):
                        after = self.ax._attr(el, "AXValue")
                        after_s = str(after) if isinstance(after, (str, int, float)) else ""
                        if after_s.strip() == text.strip():
                            return True
                        time.sleep(0.01)
                # Fallback: select full range via AX and replace selection
                rng = AS.AXValueCreate(AS.kAXValueCFRangeType, AS.CFRange(0, len(before_s.encode("utf-16-le")) // 2))
                if rng is not None:
                    AS.AXUIElementSetAttributeValue(el, "AXSelectedTextRange", rng)

            # 1) Try AXSelectedText
            err_s, settable_s = AS.AXUIElementIsAttributeSettable(el, "AXSelectedText", None)
            if err_s == 0 and settable_s:
                if AS.AXUIElementSetAttributeValue(el, "AXSelectedText", text) == 0:
                    for _ in range(8):
                        after = self.ax._attr(el, "AXValue")
                        after_s = str(after) if isinstance(after, (str, int, float)) else ""
                        if (replace_all and after_s.strip() == text.strip()) or (not replace_all and after_s != before_s and text in after_s):
                            return True
                        time.sleep(0.01)

            # 2) Try AXValue
            err_v, settable_v = AS.AXUIElementIsAttributeSettable(el, "AXValue", None)
            if err_v == 0 and settable_v:
                nxt = text if (replace_all or before_s in ("", "\n", "\r\n")) else (before_s + text)
                if AS.AXUIElementSetAttributeValue(el, "AXValue", nxt) == 0:
                    for _ in range(8):
                        after = self.ax._attr(el, "AXValue")
                        after_s = str(after) if isinstance(after, (str, int, float)) else ""
                        if text in after_s:
                            return True
                        time.sleep(0.01)
        return False

    def _post_unicode(self, pid: int, text: str) -> None:
        chunk_size = 20
        for i in range(0, len(text), chunk_size):
            chunk = text[i : i + chunk_size]
            utf16_len = len(chunk.encode("utf-16-le")) // 2
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(self.src, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, utf16_len, chunk)
                Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, OUR_TAG)
                Q.CGEventPostToPid(pid, ev)
            time.sleep(0.006)

    def _post_key_chord(self, pid: int, raw_keys: list[str], geom: FrameGeometry | None = None) -> None:
        keys = [normalize_key(k) or k.lower() for k in raw_keys]
        self._check_refused_chord(keys)
        app = self.ax.ensure_enhanced(pid)
        focused = self.ax._attr(app, "AXFocusedUIElement")
        ax_wins = list(self.ax._attr(app, "AXWindows") or [])
        if ax_wins:
            main_win = None
            if geom is not None:
                main_win, _ = self.ax._match_ax_window(app, geom)
            if main_win is None:
                ax_wins.sort(key=lambda w: (f := self.ax._frame(w)) and (f[2] * f[3]) or 0.0, reverse=True)
                main_win = ax_wins[0]
            if not self.ax._attr(main_win, "AXMain"):
                AS.AXUIElementSetAttributeValue(main_win, "AXMain", True)
            f_role = str(self.ax._attr(focused, "AXRole") or "") if focused is not None else ""
            if focused is None or f_role not in TEXT_ROLES:
                if geom is not None:
                    web_root, _, _ = self.ax._find_web_area(app, geom)
                    if web_root is not None:
                        AS.AXUIElementSetAttributeValue(web_root, "AXFocused", True)
                AS.AXUIElementSetAttributeValue(main_win, "AXFocused", True)
                time.sleep(0.02)
                focused = self.ax._attr(app, "AXFocusedUIElement") or self._last_focused

        # Handle cmd+a on focused text field via AXSelectedTextRange first
        if len(keys) == 2 and "a" in keys and ("cmd" in keys or "rightcmd" in keys):
            if focused is not None and str(self.ax._attr(focused, "AXRole") or "") in TEXT_ROLES:
                val = self.ax._attr(focused, "AXValue")
                val_s = str(val) if isinstance(val, (str, int, float)) else ""
                rng = AS.AXValueCreate(AS.kAXValueCFRangeType, AS.CFRange(0, len(val_s.encode("utf-16-le")) // 2))
                if rng is not None and AS.AXUIElementSetAttributeValue(focused, "AXSelectedTextRange", rng) == 0:
                    return

        mods = [k for k in keys if k in MODIFIERS]
        mains = [k for k in keys if k not in MODIFIERS]
        fl = flags_for(mods)
        mod_mask = (
            Q.kCGEventFlagMaskAlphaShift
            | Q.kCGEventFlagMaskShift
            | Q.kCGEventFlagMaskControl
            | Q.kCGEventFlagMaskAlternate
            | Q.kCGEventFlagMaskCommand
        )

        def send_kc(code: int, down: bool, flags: int) -> None:
            ev = Q.CGEventCreateKeyboardEvent(self.src, code, down)
            base_flags = Q.CGEventGetFlags(ev) & ~mod_mask
            Q.CGEventSetFlags(ev, base_flags | flags)
            Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, OUR_TAG)
            Q.CGEventPostToPid(pid, ev)

        acc = 0
        for m in mods:
            acc |= flags_for([m])
            send_kc(KEY_CODES[m], True, acc)
        for k in mains:
            code, extra = self._char_stroke(k) if len(k) == 1 else (KEY_CODES[k], 0)
            send_kc(code, True, fl | extra)
            time.sleep(0.012)
            send_kc(code, False, fl | extra)
        for m in reversed(mods):
            acc &= ~flags_for([m])
            send_kc(KEY_CODES[m], False, acc)

    async def run_line(
        self,
        line: str,
        geom: FrameGeometry,
        element_map: dict[int, tuple[int, int]],
    ) -> tuple[str, str]:
        """Parse and execute one command line. Returns (status_str, verb)."""
        raw = line.strip()
        if not raw or "\n" in raw or "\r" in raw:
            raise ValueError(f"invalid command line: {line!r}")

        m_el_click = re.match(r"^(click|double|press)\s+#(\d+)$", raw, re.I)
        if m_el_click:
            verb_el = m_el_click.group(1).lower()
            nid = int(m_el_click.group(2))
            if nid not in element_map:
                raise ValueError(f"unknown element #{nid}; call freefall_observe first")
            ex, ey = element_map[nid]
            raw = f"{'double' if verb_el == 'double' else 'click'} {ex} {ey}"

        m_el_type = re.match(r"^(type|replace)\s+#(\d+)\s+(.+)$", raw, re.I)
        if m_el_type:
            v_type = m_el_type.group(1).lower()
            nid = int(m_el_type.group(2))
            if nid not in element_map:
                raise ValueError(f"unknown element #{nid}; call freefall_observe first")
            ex, ey = element_map[nid]
            await self.run_line(f"click {ex} {ey}", geom, element_map)
            raw = f"{v_type} {m_el_type.group(3)}"

        tokens = shlex.split(raw)
        if not tokens:
            raise ValueError("empty command")
        verb = tokens[0].lower()

        if verb == "wait":
            ms = int(float(tokens[1])) if len(tokens) >= 2 else 100
            await asyncio.sleep(max(0, min(ms, 5000)) / 1000.0)
            return f"{raw} (ok)", "wait"

        if verb in ("click", "double", "right_click"):
            btn = "left"
            count = 2 if verb == "double" else 1
            idx = 1
            if verb == "right_click":
                btn = "right"
            elif len(tokens) >= 4 and tokens[1].lower() in ("left", "right", "middle"):
                btn = tokens[1].lower()
                idx = 2
            x, y = float(tokens[idx]), float(tokens[idx + 1])
            gx, gy = geom.shot_to_global(x, y)
            win = geom.window_at(gx, gy)
            if win is None:
                raise ValueError("no_target_window")
            wid, bounds = win
            down_t, up_t, _, cg_btn = self._mouse_types(btn)
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventMouseMoved, cg_btn, gx, gy, 0, 0.0)
            await asyncio.sleep(0.01)
            for c in range(1, count + 1):
                self._post_mouse(geom.pid, wid, bounds, down_t, cg_btn, gx, gy, c, 1.0)
                await asyncio.sleep(0.016)
                self._post_mouse(geom.pid, wid, bounds, up_t, cg_btn, gx, gy, c, 0.0)
                if c < count:
                    await asyncio.sleep(0.025)
            if btn == "left":
                self._ax_focus_at(geom.pid, gx, gy)
            return f"{raw} (ok)", verb

        if verb == "move":
            x, y = float(tokens[1]), float(tokens[2])
            gx, gy = geom.shot_to_global(x, y)
            win = geom.window_at(gx, gy)
            if win is None:
                raise ValueError("no_target_window")
            wid, bounds = win
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventMouseMoved, Q.kCGMouseButtonLeft, gx, gy, 0, 0.0)
            return f"{raw} (ok)", "move"

        if verb == "drag":
            if len(tokens) < 5:
                raise ValueError("drag needs X1 Y1 X2 Y2")
            x1, y1, x2, y2 = float(tokens[1]), float(tokens[2]), float(tokens[3]), float(tokens[4])
            gx1, gy1 = geom.shot_to_global(x1, y1)
            gx2, gy2 = geom.shot_to_global(x2, y2)
            win = geom.window_at(gx1, gy1)
            if win is None:
                raise ValueError("no_target_window")
            wid, bounds = win
            dx, dy = gx2 - gx1, gy2 - gy1
            dist = math.hypot(dx, dy)
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventMouseMoved, Q.kCGMouseButtonLeft, gx1, gy1, 0, 0.0)
            await asyncio.sleep(0.015)
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventLeftMouseDown, Q.kCGMouseButtonLeft, gx1, gy1, 1, 1.0)
            await asyncio.sleep(0.045)
            # Initial 4px hysteresis nudge so HTML5 dragstart / jQuery UI / scrollbar grab engages cleanly
            if dist > 6.0:
                nx = gx1 + dx * (4.5 / dist)
                ny = gy1 + dy * (4.5 / dist)
                self._post_mouse(geom.pid, wid, bounds, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft, nx, ny, 1, 1.0)
                await asyncio.sleep(0.032)
            steps = 14
            for i in range(1, steps + 1):
                ix = gx1 + dx * i / steps
                iy = gy1 + dy * i / steps
                self._post_mouse(geom.pid, wid, bounds, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft, ix, iy, 1, 1.0)
                await asyncio.sleep(0.012)
            # Brief dwell over target so dragover / drop zone activates before mouseUp
            await asyncio.sleep(0.03)
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventLeftMouseUp, Q.kCGMouseButtonLeft, gx2, gy2, 1, 0.0)
            return f"{raw} (ok)", "drag"

        if verb == "scroll":
            if len(tokens) < 5:
                raise ValueError("scroll needs X Y DX DY")
            x, y, dx, dy = float(tokens[1]), float(tokens[2]), float(tokens[3]), float(tokens[4])
            gx, gy = geom.shot_to_global(x, y)
            win = geom.window_at(gx, gy)
            if win is None:
                raise ValueError("no_target_window")
            wid, bounds = win
            scale_x = geom.area_w / max(1.0, float(geom.shot_w))
            scale_y = geom.area_h / max(1.0, float(geom.shot_h))
            rem_x = -round(dx * scale_x)
            rem_y = -round(dy * scale_y)
            max_chunk = 360
            chunks = max(1, (max(abs(rem_x), abs(rem_y)) + max_chunk - 1) // max_chunk)
            chunks = min(chunks, 30)
            for i in range(chunks):
                step_x = round(rem_x / (chunks - i)) if rem_x else 0
                step_y = round(rem_y / (chunks - i)) if rem_y else 0
                rem_x -= step_x
                rem_y -= step_y
                if step_x == 0 and step_y == 0:
                    continue
                ev = Q.CGEventCreateScrollWheelEvent2(self.src, Q.kCGScrollEventUnitPixel, 2, int(step_y), int(step_x), 0)
                Q.CGEventSetLocation(ev, (gx, gy))
                ev = self._bind_window(ev, geom.pid, wid, bounds, gx, gy)
                Q.CGEventPostToPid(geom.pid, ev)
                if i + 1 < chunks:
                    await asyncio.sleep(0.018)
            return f"{raw} (ok)", "scroll"

        if verb in ("type", "replace"):
            if len(tokens) < 2:
                raise ValueError(f'{verb} needs "text"')
            text = tokens[1]
            is_replace = verb == "replace"
            if not self._ax_type(geom.pid, text, replace_all=is_replace):
                if is_replace:
                    self._post_key_chord(geom.pid, ["cmd", "a"], geom=geom)
                    await asyncio.sleep(0.02)
                    self._post_key_chord(geom.pid, ["delete"], geom=geom)
                    await asyncio.sleep(0.02)
                self._post_unicode(geom.pid, text)
            return f"{raw} (ok)", verb

        if verb == "press":
            if len(tokens) < 2:
                raise ValueError("press needs KEY")
            chord = [k for k in tokens[1].split("+") if k]
            self._post_key_chord(geom.pid, chord, geom=geom)
            return f"{raw} (ok)", "press"

        raise ValueError(f"unsupported command verb: {verb}")


# ---------------------------------------------------------------------------
# Live-Only Freefall Bridge (zero subprocess scope + lightweight live probe)
# ---------------------------------------------------------------------------


class LiveOnly:
    def __init__(self) -> None:
        self.ax = AXInspector()
        self.executor = WindowBoundExecutor(self.ax)
        self.last_geom: FrameGeometry | None = None
        self.last_element_map: dict[int, tuple[int, int]] = {}
        self.last_mode: str = "background"
        self.last_seq: int = 0
        self.last_shot_size: tuple[int, int] | None = None
        self.last_win_sig: tuple[Any, ...] | None = None
        self.selected_wid: int | None = None
        self.last_img_url: str = ""
        self.last_img_seq: int = 0

    async def close(self) -> None:
        pass

    def check_scope(self) -> int:
        CF.CFPreferencesAppSynchronize(FREEFALL_BUNDLE)
        cap_mode = CF.CFPreferencesCopyAppValue("captureMode", FREEFALL_BUNDLE)
        who = CF.CFPreferencesCopyAppValue("privateApp", FREEFALL_BUNDLE)
        who_s = str(who) if who is not None else ""
        if cap_mode != "app" or not who_s:
            raise ValueError("Select a single app in Freefall > Settings > Privacy before use.")
        return _resolve_target_pid(who_s)

    async def _raw_socket(self, op: str, **kwargs: Any) -> Any:
        p = socket_path(int(os.getenv("FREEFALL_PORT", "8765")))
        try:
            rd, wr = await asyncio.open_unix_connection(p, limit=16 << 20)
        except OSError as exc:
            raise ValueError("Freefall offline. Start Freefall and connect the app. No dry-run fallback.") from exc
        try:
            wr.write((json.dumps(dict(op=op, **kwargs)) + "\n").encode())
            await wr.drain()
            res = json.loads(await rd.readline())
        finally:
            wr.close()
            await wr.wait_closed()
        if "error" in res:
            raise ValueError(res["error"])
        if "value" not in res:
            raise ValueError("No live app connection. No local fallback.")
        return res["value"]

    async def ping_live(self) -> None:
        """Verify Freefall.app is live over Unix socket without transferring a full JPEG (~2 ms)."""
        await self._raw_socket("tasks")

    async def call(self, op: str, **kwargs: Any) -> Any:
        pid: int | None = None
        if op not in ("stop", "tasks", "task_status"):
            pid = self.check_scope()
        if op in ("set_mode", "run_task") and kwargs.get("mode") in ("dry-run", "guide"):
            raise ValueError("This adapter requires a live input mode.")

        if op == "act" and self.last_mode == "background" and pid is not None:
            lines = kwargs.get("lines") or []
            geom = await self.ensure_geometry(pid)
            results: list[str] = []
            for line in lines:
                status, _ = await self.executor.run_line(line, geom, self.last_element_map)
                results.append(status)
            return results

        v = await self._raw_socket(op, **kwargs)
        if op == "observe":
            mode = v.get("mode")
            if mode not in ("background", "drive"):
                raise ValueError("Use a live mode in Freefall. No simulated screenshot returned.")
            self.last_mode = mode
            self.last_seq = int(v.get("seq", 0))
            jpeg_b64 = v.get("jpeg", "")
            if jpeg_b64:
                raw = base64.b64decode(jpeg_b64)
                sz = _jpeg_size(raw)
                if sz:
                    self.last_shot_size = sz
        if op == "set_mode" and isinstance(v, dict) and v.get("mode"):
            self.last_mode = v["mode"]
        if op == "act" and "dry-run" in str(v).lower():
            raise ValueError("Simulated action, not a live result.")
        return v

    async def ensure_geometry(self, pid: int, window_title: str | None = None) -> FrameGeometry:
        wins = _pid_windows(pid)
        sig = _window_sig(wins)
        need_observe = (
            self.last_shot_size is None
            or self.last_geom is None
            or self.last_geom.pid != pid
            or self.last_win_sig != sig
        )
        if need_observe:
            obs = await self.call("observe")
            if self.last_shot_size is None:
                raw = base64.b64decode(obs["jpeg"])
                self.last_shot_size = _jpeg_size(raw) or (1280, 960)
            self.last_win_sig = sig
        else:
            await self.ping_live()
        sw, sh = self.last_shot_size
        geom = _compute_geometry(pid, sw, sh, window_title=window_title, preferred_wid=self.selected_wid)
        if window_title and geom.preferred_wid is not None:
            self.selected_wid = geom.preferred_wid
        self.last_geom = geom
        return geom


bridge = LiveOnly()
server = build(bridge)


def _want_image(flag: str | bool, has_canvas: bool, sparse: bool) -> bool:
    if isinstance(flag, bool):
        return flag
    s = str(flag or "auto").strip().lower()
    if s in ("always", "true", "1", "yes"):
        return True
    if s in ("never", "false", "0", "no"):
        return False
    return has_canvas or sparse


# Override freefall_observe with fast AX, scroll progress, multi-window, lightweight probe & ruler overlay
server._tool_manager._tools.pop("freefall_observe", None)


@server.tool()
async def freefall_observe(
    include_image: str = "auto",
    window_title: str | None = None,
    crop: list[int] | None = None,
):
    """Observe the Freefall Private-mode target app. Returns compact UI elements with exact JPEG pixel coordinates @(x,y), visible page text, scroll progress, image size, mode, and seq.
    include_image: 'auto' (default: text-only for DOM/native UI for speed; automatically attaches a JPEG screenshot with a 100px JPEG-pixel coordinate ruler when a canvas/SVG/visual surface is detected), 'always', or 'never'.
    window_title: optional title substring to lock a specific window when the app has multiple windows.
    crop: optional [x, y, w, h] in JPEG pixels to zoom into a sub-region (implies image attachment; ruler labels stay in full-frame JPEG pixels)."""
    pid = bridge.check_scope()
    wins = _pid_windows(pid)
    sig = _window_sig(wins)
    force_img = (crop is not None) or _want_image(include_image, False, False)

    # Lightweight warm path: skip JPEG transfer unless cold, window geometry changed, or image requested
    jpeg_b64: str | None = None
    seq = bridge.last_seq
    need_obs_now = (
        force_img
        or bridge.last_shot_size is None
        or bridge.last_geom is None
        or bridge.last_geom.pid != pid
        or bridge.last_win_sig != sig
    )
    if need_obs_now:
        obs = await bridge.call("observe")
        jpeg_b64 = obs.pop("jpeg")
        seq = int(obs.get("seq", seq))
        bridge.last_win_sig = sig
    else:
        await bridge.ping_live()

    sw, sh = bridge.last_shot_size or (1280, 960)
    geom = _compute_geometry(pid, sw, sh, window_title=window_title, preferred_wid=bridge.selected_wid)
    if window_title and geom.preferred_wid is not None:
        bridge.selected_wid = geom.preferred_wid
    bridge.last_geom = geom

    snap = bridge.ax.snapshot(geom, window_title=window_title)
    if window_title and geom.preferred_wid is not None:
        bridge.selected_wid = geom.preferred_wid
    bridge.last_element_map = snap["element_map"]
    sparse = len(snap["elements"]) < 2 and len(snap["page_text"]) < 2
    attach = (crop is not None) or _want_image(include_image, snap["has_canvas"], sparse)

    if attach:
        page_changed = bool(snap["url"]) and snap["url"] != bridge.last_img_url
        if jpeg_b64 is None:
            obs = await bridge.call("observe")
            jpeg_b64 = obs.pop("jpeg")
            seq = int(obs.get("seq", seq))
        # Guard against 4-fps ScreenCaptureKit 1-frame lag right after page navigation
        if page_changed and seq == bridge.last_img_seq:
            for _ in range(4):
                await asyncio.sleep(0.12)
                obs2 = await bridge.call("observe")
                seq2 = int(obs2.get("seq", seq))
                if seq2 != seq:
                    jpeg_b64 = obs2.pop("jpeg")
                    seq = seq2
                    break
        bridge.last_img_url = snap["url"]
        bridge.last_img_seq = seq

    payload: dict[str, Any] = {
        "mode": bridge.last_mode,
        "seq": seq,
        "image_size": [sw, sh],
        "has_canvas": snap["has_canvas"],
        "elements": snap["elements"],
        "page_text": snap["page_text"],
    }
    if snap["title"]:
        payload["title"] = snap["title"]
    if snap["url"]:
        payload["url"] = snap["url"]
    if snap["scroll"] is not None:
        payload["scroll"] = snap["scroll"]
    if snap["canvas_rects"]:
        payload["canvas_rects"] = snap["canvas_rects"]
    if len(snap["windows"]) > 1:
        payload["windows"] = snap["windows"]

    out: list[Any] = []
    if attach and jpeg_b64:
        annotated_b64, grid_meta = _draw_coordinate_ruler(jpeg_b64, canvas_rects=snap["canvas_rects"], crop=crop)
        payload["image_attached"] = True
        payload["ruler"] = grid_meta
        payload["hint"] = "Read target coordinates directly from the blue pixel ruler ticks on the image (full-frame JPEG pixels) and pass them as-is to freefall_step."
        out.append(TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)))
        out.append(ImageContent(type="image", data=annotated_b64, mimeType="image/jpeg"))
    else:
        payload["hint"] = "Use @(x,y) pixel coords directly with freefall_step; pass include_image='always' or crop=[x,y,w,h] only if pixels are needed."
        out.append(TextContent(type="text", text=json.dumps(payload, ensure_ascii=False)))
    return out


@server.tool()
async def freefall_step(lines: list[str], settle_ms: int = 80, include_image: str = "auto"):
    """Execute 1-20 actions in one batch through Freefall (background window-bound CGEvent/AX or drive), wait briefly, and return updated UI text, elements, scroll progress, and diff.
    Actions use JPEG pixels (or #N from freefall_observe): click X Y, double X Y, right_click X Y, drag X1 Y1 X2 Y2, scroll X Y DX DY (positive DY scrolls down), type "text", replace "text", press KEY, wait MS.
    include_image: 'auto' (default: returns compact text/AX diff without screenshot when text changed; attaches JPEG with pixel ruler if a canvas had no AX text change), 'always', or 'never'."""
    if not lines or len(lines) > 20 or not 0 <= settle_ms <= 3000:
        raise ValueError("Expected 1-20 actions, settle_ms 0-3000.")

    pid = bridge.check_scope()
    geom = await bridge.ensure_geometry(pid)
    before_snap = bridge.ax.snapshot(geom)
    if before_snap["element_map"]:
        bridge.last_element_map = before_snap["element_map"]

    verbs: list[str] = []
    if bridge.last_mode == "background":
        actions: list[str] = []
        for line in lines:
            status, verb = await bridge.executor.run_line(line, geom, bridge.last_element_map)
            actions.append(status)
            verbs.append(verb)
    else:
        actions = await bridge.call("act", lines=lines)

    effective_settle = settle_ms
    if any(v in ("scroll", "drag") for v in verbs):
        effective_settle = max(effective_settle, 160)
    if any(
        v == "press" and any(k in ln.lower() for k in ("end", "home", "pagedown", "pageup"))
        for v, ln in zip(verbs, lines)
    ):
        effective_settle = max(effective_settle, 480)
    if effective_settle > 0:
        await asyncio.sleep(effective_settle / 1000.0)

    after_snap = bridge.ax.snapshot(geom)
    if after_snap["element_map"]:
        bridge.last_element_map = after_snap["element_map"]

    before_set = set(before_snap["page_text"])
    added_text = [t for t in after_snap["page_text"] if t not in before_set]
    ax_changed = (
        (after_snap["page_text"] != before_snap["page_text"])
        or (after_snap["elements"] != before_snap["elements"])
        or (after_snap["scroll"] != before_snap["scroll"])
    )

    s_flag = str(include_image or "auto").strip().lower()
    if isinstance(include_image, bool):
        attach = include_image
    elif s_flag in ("always", "true", "1", "yes"):
        attach = True
    elif s_flag in ("never", "false", "0", "no"):
        attach = False
    else:
        sparse = len(after_snap["elements"]) < 2 and len(after_snap["page_text"]) < 2
        attach = (after_snap["has_canvas"] or sparse) and not ax_changed

    payload: dict[str, Any] = {
        "mode": bridge.last_mode,
        "actions": actions,
        "ax_changed": ax_changed,
        "added_text": added_text,
        "page_text": after_snap["page_text"],
        "elements": after_snap["elements"],
        "image_size": [geom.shot_w, geom.shot_h],
    }
    if after_snap["scroll"] is not None:
        payload["scroll"] = after_snap["scroll"]

    annotated_b64: str | None = None
    if attach:
        obs = await bridge.call("observe")
        jpeg_b64 = obs.pop("jpeg")
        annotated_b64, grid_meta = _draw_coordinate_ruler(jpeg_b64, canvas_rects=after_snap["canvas_rects"])
        payload["seq"] = obs.get("seq")
        payload["image_attached"] = True
        payload["ruler"] = grid_meta
    elif not ax_changed:
        payload["warning"] = "No AX change detected; recheck or pass include_image='always' before retrying."

    out: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    if attach and annotated_b64:
        out.append(ImageContent(type="image", data=annotated_b64, mimeType="image/jpeg"))
    return out


if __name__ == "__main__":
    server.run()
