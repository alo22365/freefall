"""Local, stdio-only optimized adapter for Freefall v0.3.0 on macOS.

Keeps Freefall.app untouched (preserving its signature and TCC grants), enforces
Freefall's live Private-mode scope and safety boundaries, and adds two key upgrades:
1. Window-bound background Quartz CGEventPostToPid execution (setting NSEvent
   windowNumber field 51 + window-local top-left coordinates + chunked pixel
   wheel scrolling + numeric PID resolution), fixing background canvas clicks,
   wheel scrolling, and dragging on Chromium/AppKit without stealing focus.
2. Fast in-process Accessibility snapshot mapped into Freefall JPEG pixel space
   with smart auto-image attachment (text-only for DOM/native UI, auto JPEG for
   canvas/visual targets), eliminating redundant read_file turns in Antigravity.
"""

from __future__ import annotations

import asyncio
import base64
import json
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


@dataclass
class FrameGeometry:
    pid: int
    shot_w: int
    shot_h: int
    area_x: float
    area_y: float
    area_w: float
    area_h: float
    windows: list[tuple[int, dict[str, float]]]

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

    def window_at(self, gx: float, gy: float) -> tuple[int, dict[str, float]] | None:
        for wid, b in self.windows:
            if b["X"] <= gx <= b["X"] + b["Width"] and b["Y"] <= gy <= b["Y"] + b["Height"]:
                return wid, b
        return self.windows[0] if self.windows else None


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


def _pid_windows(pid: int) -> list[tuple[int, dict[str, float]]]:
    info = Q.CGWindowListCopyWindowInfo(
        Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
        Q.kCGNullWindowID,
    ) or []
    out: list[tuple[int, dict[str, float]]] = []
    for w in info:
        if w.get("kCGWindowOwnerPID") != pid or w.get("kCGWindowLayer") != 0:
            continue
        b = w.get("kCGWindowBounds")
        if not b:
            continue
        bw, bh = float(b["Width"]), float(b["Height"])
        if bw < 8 or bh < 8:
            continue
        out.append(
            (
                int(w["kCGWindowNumber"]),
                {"X": float(b["X"]), "Y": float(b["Y"]), "Width": bw, "Height": bh},
            )
        )
    return out


def _compute_geometry(pid: int, shot_w: int, shot_h: int) -> FrameGeometry:
    """Replicate Freefall Capture.swift appRegion(pid, in: display, pad: 8)."""
    wins = _pid_windows(pid)
    if not wins:
        raise ValueError("Private app has no visible window on screen.")
    # Pick display containing the first window's center
    _, b0 = wins[0]
    cx0, cy0 = b0["X"] + b0["Width"] / 2.0, b0["Y"] + b0["Height"] / 2.0
    disps = _displays()
    disp = disps[0]
    for d in disps:
        if d[0] <= cx0 <= d[0] + d[2] and d[1] <= cy0 <= d[1] + d[3]:
            disp = d
            break
    dx, dy, dw, dh = disp
    # Union of normal windows on that display
    xs1, ys1, xs2, ys2 = [], [], [], []
    for _, b in wins:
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
    return FrameGeometry(pid=pid, shot_w=shot_w, shot_h=shot_h, area_x=ax, area_y=ay, area_w=aw, area_h=ah, windows=wins)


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
        bid = (app.bundleIdentifier() or "").lower()
        if bid == q:
            return int(app.processIdentifier())
    for app in apps:
        name = (app.localizedName() or "").lower()
        if name == q:
            return int(app.processIdentifier())
    for app in apps:
        url = app.executableURL()
        if url and (url.lastPathComponent() or "").lower() == q:
            return int(app.processIdentifier())
    raise ValueError(f"Private app '{who}' is not running. Select a running app in Freefall Privacy.")


# ---------------------------------------------------------------------------
# Fast in-process AX Snapshot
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

    def _find_web_area(self, app: Any, geom: FrameGeometry) -> tuple[Any, dict[str, float] | None]:
        # Prefer the largest normal window of this PID (skip tiny macOS sharing indicator windows)
        sorted_wins = sorted(geom.windows, key=lambda item: item[1]["Width"] * item[1]["Height"], reverse=True)
        main_bounds = sorted_wins[0][1] if sorted_wins else None

        # 1) Fast hit-test at interior points of the main window
        if main_bounds:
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
                        return cur, main_bounds
                    if role in ("AXWindow", "AXApplication"):
                        break
                    cur = self._attr(cur, "AXParent")

        # 2) Fallback: walk down AXWindows (largest first) skipping toolbar/tabgroup
        ax_wins = list(self._attr(app, "AXWindows") or [])
        if not ax_wins:
            return None, main_bounds
        def _win_area(w_el: Any) -> float:
            fr = self._frame(w_el)
            return (fr[2] * fr[3]) if fr else 0.0
        ax_wins.sort(key=_win_area, reverse=True)
        for root in ax_wins:
            q = [(root, 0)]
            seen = 0
            while q and seen < 260:
                el, depth = q.pop(0)
                seen += 1
                role = str(self._attr(el, "AXRole") or "")
                if role == "AXWebArea":
                    return el, main_bounds
                if role in SKIP_SUBTREE_ROLES or depth >= 16:
                    continue
                for ch in self._attr(el, "AXChildren") or []:
                    q.append((ch, depth + 1))
        return ax_wins[0], main_bounds

    def snapshot(self, geom: FrameGeometry, max_nodes: int = 450) -> dict[str, Any]:
        first_enhance = geom.pid not in self._enhanced_pids
        app = self.ensure_enhanced(geom.pid)
        root, win_bounds = self._find_web_area(app, geom)
        if first_enhance and (root is None or str(self._attr(root, "AXRole") or "") != "AXWebArea"):
            time.sleep(0.15)
            root, win_bounds = self._find_web_area(app, geom)
        if root is None:
            return {
                "elements": [],
                "element_map": {},
                "page_text": [],
                "has_canvas": False,
                "canvas_rects": [],
                "title": "",
                "url": "",
            }

        root_role = str(self._attr(root, "AXRole") or "")
        title = str(self._attr(root, "AXTitle") or "")
        url_obj = self._attr(root, "AXURL")
        url = str(url_obj) if url_obj else ""

        # Clip visibility to the actual visible window viewport
        if win_bounds:
            vx1, vy1 = win_bounds["X"], win_bounds["Y"]
            vx2, vy2 = vx1 + win_bounds["Width"], vy1 + win_bounds["Height"]
        else:
            vx1, vy1 = geom.area_x, geom.area_y
            vx2, vy2 = vx1 + geom.area_w, vy1 + geom.area_h

        # Also clip to AXWebArea's visible frame if smaller (scroll container)
        web_fr = self._frame(root)
        if root_role == "AXWebArea" and web_fr:
            # AXWebArea height can be full document scrollHeight; keep window bounds as viewport clip
            vx1 = max(vx1, web_fr[0])
            vx2 = min(vx2, web_fr[0] + web_fr[2])

        elements: list[str] = []
        element_map: dict[int, tuple[int, int]] = {}
        page_text: list[str] = []
        seen_text: set[str] = set()
        canvas_rects: list[list[int]] = []
        has_canvas = False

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
            dom_id = str(self._attr(el, "AXDOMIdentifier") or "")
            el_title = str(self._attr(el, "AXTitle") or "").strip()
            el_desc = str(self._attr(el, "AXDescription") or "").strip()
            val = self._attr(el, "AXValue")
            val_s = str(val).strip() if isinstance(val, (str, int, float)) else ""
            fr = self._frame(el)

            # Visibility filter: center must be inside visible viewport
            visible = False
            if fr:
                fx, fy, fw, fh = fr
                cx, cy = fx + fw / 2.0, fy + fh / 2.0
                if vx1 - 4 <= cx <= vx2 + 4 and vy1 - 4 <= cy <= vy2 + 4:
                    visible = True

            if visible and fr:
                fx, fy, fw, fh = fr
                sx, sy, sw, sh = geom.rect_to_shot(fx, fy, fw, fh)
                scx, scy = sx + sw // 2, sy + sh // 2

                # Detect canvas / large drawing surface
                is_canvas = (
                    role == "AXCanvas"
                    or "canvas" in subrole.lower()
                    or (role == "AXImage" and fw >= 120 and fh >= 120)
                )
                if is_canvas:
                    has_canvas = True
                    canvas_rects.append([sx, sy, sw, sh])
                    el_idx += 1
                    element_map[el_idx] = (scx, scy)
                    tag = f" id={dom_id}" if dom_id else ""
                    elements.append(f"#{el_idx} canvas{tag} @({scx},{scy}) rect=[{sx},{sy},{sw},{sh}]")

                elif role in INTERACTIVE_ROLES:
                    label = el_title or el_desc or (val_s if role not in TEXT_ROLES else "")
                    label = " ".join(label.split())[:80]
                    el_idx += 1
                    element_map[el_idx] = (scx, scy)
                    short_role = role.removeprefix("AX").lower()
                    entry = f"#{el_idx} {short_role}"
                    if label:
                        entry += f' "{label}"'
                    if role in TEXT_ROLES and val_s:
                        entry += f' value="{val_s[:60]}"'
                    entry += f" @({scx},{scy})"
                    elements.append(entry)

                elif role == "AXStaticText":
                    txt = " ".join((val_s or el_title or el_desc).split())
                    if txt:
                        if txt not in seen_text and len(page_text) < 40:
                            seen_text.add(txt)
                            page_text.append(txt[:120])
                        # Also expose short labeled blocks (e.g. draggable box / drop target) with coords
                        if len(txt) <= 24 and fw <= 360 and fh <= 240:
                            el_idx += 1
                            element_map[el_idx] = (scx, scy)
                            elements.append(f'#{el_idx} text "{txt}" @({scx},{scy})')

            if depth < 14:
                children = self._attr(el, "AXChildren") or []
                for ch in reversed(children):
                    stack.append((ch, depth + 1))

        return {
            "elements": elements[:100],
            "element_map": element_map,
            "page_text": page_text,
            "has_canvas": has_canvas,
            "canvas_rects": canvas_rects,
            "title": title,
            "url": url,
        }


# ---------------------------------------------------------------------------
# Window-Bound Background Quartz Executor
# ---------------------------------------------------------------------------


class WindowBoundExecutor:
    """Delivers background click, double, drag, scroll, type, press to target_pid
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
        for _ in range(4):
            if cur is None:
                break
            role = str(self.ax._attr(cur, "AXRole") or "")
            if role in TEXT_ROLES:
                AS.AXUIElementSetAttributeValue(cur, "AXFocused", True)
                self._last_focused = cur
                return cur
            cur = self.ax._attr(cur, "AXParent")
        return None

    def _ax_type(self, pid: int, text: str) -> bool:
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
            # 1) Try AXSelectedText
            err_s, settable_s = AS.AXUIElementIsAttributeSettable(el, "AXSelectedText", None)
            if err_s == 0 and settable_s:
                if AS.AXUIElementSetAttributeValue(el, "AXSelectedText", text) == 0:
                    for _ in range(8):
                        after = self.ax._attr(el, "AXValue")
                        after_s = str(after) if isinstance(after, (str, int, float)) else ""
                        if after_s != before_s and text in after_s:
                            return True
                        time.sleep(0.01)
            # 2) Try AXValue
            err_v, settable_v = AS.AXUIElementIsAttributeSettable(el, "AXValue", None)
            if err_v == 0 and settable_v:
                nxt = text if before_s in ("", "\n", "\r\n") else (before_s + text)
                if AS.AXUIElementSetAttributeValue(el, "AXValue", nxt) == 0:
                    for _ in range(8):
                        after = self.ax._attr(el, "AXValue")
                        after_s = str(after) if isinstance(after, (str, int, float)) else ""
                        if text in after_s:
                            return True
                        time.sleep(0.01)
        return False

    def _post_unicode(self, pid: int, wid: int, text: str) -> None:
        chunk_size = 20
        for i in range(0, len(text), chunk_size):
            chunk = text[i : i + chunk_size]
            utf16_len = len(chunk.encode("utf-16-le")) // 2
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(self.src, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, utf16_len, chunk)
                Q.CGEventSetIntegerValueField(ev, Q.kCGEventSourceUserData, OUR_TAG)
                Q.CGEventPostToPid(pid, ev)
            time.sleep(0.005)

    def _post_key_chord(self, pid: int, wid: int, raw_keys: list[str], geom: FrameGeometry | None = None) -> None:
        keys = [normalize_key(k) or k.lower() for k in raw_keys]
        self._check_refused_chord(keys)
        app = self.ax.ensure_enhanced(pid)
        focused = self.ax._attr(app, "AXFocusedUIElement")
        # Ensure the largest browser window (not macOS ScreenCaptureKit sharing indicator) owns key routing
        ax_wins = list(self.ax._attr(app, "AXWindows") or [])
        if ax_wins:
            ax_wins.sort(key=lambda w: (f := self.ax._frame(w)) and (f[2] * f[3]) or 0.0, reverse=True)
            main_win = ax_wins[0]
            if not self.ax._attr(main_win, "AXMain"):
                AS.AXUIElementSetAttributeValue(main_win, "AXMain", True)
            f_role = str(self.ax._attr(focused, "AXRole") or "") if focused is not None else ""
            if focused is None or f_role not in TEXT_ROLES:
                if geom is not None:
                    web_root, _ = self.ax._find_web_area(app, geom)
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

        # Expand #N shorthand for click/double/press/type
        m_el_click = re.match(r"^(click|double|press)\s+#(\d+)$", raw, re.I)
        if m_el_click:
            verb_el = m_el_click.group(1).lower()
            nid = int(m_el_click.group(2))
            if nid not in element_map:
                raise ValueError(f"unknown element #{nid}; call freefall_observe first")
            ex, ey = element_map[nid]
            raw = f"{'double' if verb_el == 'double' else 'click'} {ex} {ey}"

        m_el_type = re.match(r'^type\s+#(\d+)\s+(.+)$', raw, re.I)
        if m_el_type:
            nid = int(m_el_type.group(1))
            if nid not in element_map:
                raise ValueError(f"unknown element #{nid}; call freefall_observe first")
            ex, ey = element_map[nid]
            await self.run_line(f"click {ex} {ey}", geom, element_map)
            raw = f"type {m_el_type.group(2)}"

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
            # If clicked on a text input, ensure AX focus for immediate background typing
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
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventMouseMoved, Q.kCGMouseButtonLeft, gx1, gy1, 0, 0.0)
            await asyncio.sleep(0.015)
            self._post_mouse(geom.pid, wid, bounds, Q.kCGEventLeftMouseDown, Q.kCGMouseButtonLeft, gx1, gy1, 1, 1.0)
            await asyncio.sleep(0.03)
            steps = 12
            for i in range(1, steps + 1):
                ix = gx1 + (gx2 - gx1) * i / steps
                iy = gy1 + (gy2 - gy1) * i / steps
                self._post_mouse(geom.pid, wid, bounds, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft, ix, iy, 1, 1.0)
                await asyncio.sleep(0.012)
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
            # Scale screenshot pixels to display points; positive DY = scroll down -> negative wheel delta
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

        if verb == "type":
            if len(tokens) < 2:
                raise ValueError('type needs "text"')
            text = tokens[1]
            if not self._ax_type(geom.pid, text):
                wid = geom.windows[0][0]
                self._post_unicode(geom.pid, wid, text)
            return f"{raw} (ok)", "type"

        if verb == "press":
            if len(tokens) < 2:
                raise ValueError("press needs KEY")
            chord = [k for k in tokens[1].split("+") if k]
            wid = geom.windows[0][0]
            self._post_key_chord(geom.pid, wid, chord, geom=geom)
            return f"{raw} (ok)", "press"

        raise ValueError(f"unsupported command verb: {verb}")


# ---------------------------------------------------------------------------
# Live-Only Freefall Bridge (zero subprocess scope check + fast caching)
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

    async def call(self, op: str, **kwargs: Any) -> Any:
        pid: int | None = None
        if op not in ("stop", "tasks", "task_status"):
            pid = self.check_scope()
        if op in ("set_mode", "run_task") and kwargs.get("mode") in ("dry-run", "guide"):
            raise ValueError("This adapter requires a live input mode.")

        # Route background `act` through our fixed WindowBoundExecutor
        if op == "act" and self.last_mode == "background" and pid is not None:
            lines = kwargs.get("lines") or []
            geom = await self.ensure_geometry(pid)
            results: list[str] = []
            for line in lines:
                status, _ = await self.executor.run_line(line, geom, self.last_element_map)
                results.append(status)
            return results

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
        v = res["value"]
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

    async def ensure_geometry(self, pid: int) -> FrameGeometry:
        if self.last_shot_size is None or self.last_geom is None or self.last_geom.pid != pid:
            obs = await self.call("observe")
            if self.last_shot_size is None:
                raw = base64.b64decode(obs["jpeg"])
                self.last_shot_size = _jpeg_size(raw) or (1280, 960)
        sw, sh = self.last_shot_size
        geom = _compute_geometry(pid, sw, sh)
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


# Override freefall_observe with fast AX + exact JPEG coords + smart auto-image
server._tool_manager._tools.pop("freefall_observe", None)


@server.tool()
async def freefall_observe(include_image: str = "auto"):
    """Observe the Freefall Private-mode target app. Returns compact UI elements with exact JPEG pixel coordinates @(x,y), visible page text, screen size, mode, and seq.
    include_image: 'auto' (default: text-only for DOM/native UI for speed; automatically attaches the JPEG screenshot when a canvas or sparse visual UI is detected), 'always', or 'never'."""
    pid = bridge.check_scope()
    obs = await bridge.call("observe")
    jpeg_b64 = obs.pop("jpeg")
    obs.pop("tasks", None)
    sw, sh = bridge.last_shot_size or (1280, 960)
    geom = _compute_geometry(pid, sw, sh)
    bridge.last_geom = geom

    snap = bridge.ax.snapshot(geom)
    bridge.last_element_map = snap["element_map"]
    sparse = len(snap["elements"]) < 2 and len(snap["page_text"]) < 2
    attach = _want_image(include_image, snap["has_canvas"], sparse)

    payload: dict[str, Any] = {
        "mode": obs.get("mode"),
        "seq": obs.get("seq"),
        "image_size": [sw, sh],
        "has_canvas": snap["has_canvas"],
        "elements": snap["elements"],
        "page_text": snap["page_text"],
    }
    if snap["title"]:
        payload["title"] = snap["title"]
    if snap["url"]:
        payload["url"] = snap["url"]
    if snap["canvas_rects"]:
        payload["canvas_rects"] = snap["canvas_rects"]
    if attach:
        payload["image_attached"] = True
    else:
        payload["hint"] = "Use @(x,y) pixel coords directly with freefall_step; pass include_image='always' only if pixels are needed."

    out: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    if attach:
        out.append(ImageContent(type="image", data=jpeg_b64, mimeType="image/jpeg"))
    return out


@server.tool()
async def freefall_step(lines: list[str], settle_ms: int = 80, include_image: str = "auto"):
    """Execute 1-20 actions in one batch through Freefall (background window-bound CGEvent/AX or drive), wait briefly, and return updated UI text, elements, and diff.
    Actions use JPEG pixels (or #N from freefall_observe): click X Y, double X Y, right_click X Y, drag X1 Y1 X2 Y2, scroll X Y DX DY (positive DY scrolls down), type "text", press KEY, wait MS.
    include_image: 'auto' (default: returns compact text/AX diff without screenshot when text changed; attaches JPEG if a canvas had no AX text change), 'always', or 'never'."""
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

    # Give Chromium enough settle time for smooth-scroll/drag animations to finish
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
    ax_changed = (after_snap["page_text"] != before_snap["page_text"]) or (after_snap["elements"] != before_snap["elements"])

    s_flag = str(include_image or "auto").strip().lower()
    if isinstance(include_image, bool):
        attach = include_image
    elif s_flag in ("always", "true", "1", "yes"):
        attach = True
    elif s_flag in ("never", "false", "0", "no"):
        attach = False
    else:
        # Auto: only attach screenshot if AX didn't show a text change on a canvas/sparse page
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

    jpeg_b64: str | None = None
    if attach:
        obs = await bridge.call("observe")
        jpeg_b64 = obs.pop("jpeg")
        payload["seq"] = obs.get("seq")
        payload["image_attached"] = True
    elif not ax_changed:
        payload["warning"] = "No AX change detected; recheck or pass include_image='always' before retrying."

    out: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    if attach and jpeg_b64:
        out.append(ImageContent(type="image", data=jpeg_b64, mimeType="image/jpeg"))
    return out


if __name__ == "__main__":
    server.run()
