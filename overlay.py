"""
Native Windows Click-Through In-Game Win/Loss Overlay for Rocket League Tracker.
Uses Pillow for crisp 2x supersampled Overdrive graphics and Win32 UpdateLayeredWindow
for per-pixel alpha transparency + true click-through (WS_EX_TRANSPARENT).
"""
from __future__ import annotations

import ctypes
import sqlite3
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

DEFAULT_OVERLAY_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "locked": True,
    "scope": "session",
    "layout": "standard",
    "position": "top-left",
    "x": 20,
    "y": 20,
    "opacity": 0.88,
    "scale": 1.0,
    "only_when_rl_running": False,
    "show_recent": True,
    "show_streak": True,
}

VALID_SCOPES = ("session", "today", "overall")
VALID_LAYOUTS = ("standard", "compact")
VALID_POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right", "custom")


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return default


def _as_float(val: Any, default: float, lo: float, hi: float) -> float:
    try:
        f = float(val)
        if f != f:  # NaN
            return default
        return max(lo, min(hi, f))
    except (TypeError, ValueError):
        return default


def _as_int(val: Any, default: int) -> int:
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return default


def normalize_overlay_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Return a clean, validated overlay config dictionary."""
    src = raw if isinstance(raw, dict) else {}
    scope = str(src.get("scope", DEFAULT_OVERLAY_CONFIG["scope"]) or "").strip().lower()
    if scope not in VALID_SCOPES:
        scope = DEFAULT_OVERLAY_CONFIG["scope"]

    layout = str(src.get("layout", DEFAULT_OVERLAY_CONFIG["layout"]) or "").strip().lower()
    if layout not in VALID_LAYOUTS:
        layout = DEFAULT_OVERLAY_CONFIG["layout"]

    position = str(src.get("position", DEFAULT_OVERLAY_CONFIG["position"]) or "").strip().lower()
    if position not in VALID_POSITIONS:
        position = DEFAULT_OVERLAY_CONFIG["position"]

    return {
        "enabled": _as_bool(src.get("enabled"), DEFAULT_OVERLAY_CONFIG["enabled"]),
        "locked": _as_bool(src.get("locked"), DEFAULT_OVERLAY_CONFIG["locked"]),
        "scope": scope,
        "layout": layout,
        "position": position,
        "x": _as_int(src.get("x"), DEFAULT_OVERLAY_CONFIG["x"]),
        "y": _as_int(src.get("y"), DEFAULT_OVERLAY_CONFIG["y"]),
        "opacity": round(_as_float(src.get("opacity"), DEFAULT_OVERLAY_CONFIG["opacity"], 0.40, 1.00), 2),
        "scale": round(_as_float(src.get("scale"), DEFAULT_OVERLAY_CONFIG["scale"], 0.75, 1.60), 2),
        "only_when_rl_running": _as_bool(
            src.get("only_when_rl_running"), DEFAULT_OVERLAY_CONFIG["only_when_rl_running"]
        ),
        "show_recent": _as_bool(src.get("show_recent"), DEFAULT_OVERLAY_CONFIG["show_recent"]),
        "show_streak": _as_bool(src.get("show_streak"), DEFAULT_OVERLAY_CONFIG["show_streak"]),
    }


def _short_playlist_label(playlist: str) -> str:
    p = (playlist or "").strip()
    if not p or p.lower() == "unknown":
        return "LIVE"
    replacements = (
        ("Ranked ", ""),
        ("Casual ", "Cas "),
        ("Competitive ", ""),
        ("Tournament", "Tourney"),
        ("Tournaments", "Tourney"),
    )
    for old, new in replacements:
        p = p.replace(old, new)
    return p[:14].upper()


def fetch_overlay_stats(
    db_path: Path,
    scope: str = "session",
    live_snapshot: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Query SQLite match results for the requested scope and merge live listener state."""
    sc = str(scope or "session").strip().lower()
    if sc not in VALID_SCOPES:
        sc = "session"

    results: List[str] = []
    has_active_session = False
    active_session_id: Optional[int] = None

    p = Path(db_path)
    if p.exists():
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(str(p), timeout=1.5)
            conn.row_factory = sqlite3.Row
            if sc == "session":
                srow = conn.execute(
                    "SELECT id FROM sessions WHERE status='active' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                if srow:
                    has_active_session = True
                    active_session_id = int(srow["id"])
                    rows = conn.execute(
                        "SELECT result FROM matches WHERE session_id=? ORDER BY played_at ASC, id ASC",
                        (active_session_id,),
                    ).fetchall()
                    results = [str(r["result"] or "").lower() for r in rows]
            elif sc == "today":
                local_midnight = (
                    datetime.now()
                    .astimezone()
                    .replace(hour=0, minute=0, second=0, microsecond=0)
                    .astimezone(timezone.utc)
                    .isoformat()
                )
                rows = conn.execute(
                    "SELECT result FROM matches WHERE played_at >= ? ORDER BY played_at ASC, id ASC",
                    (local_midnight,),
                ).fetchall()
                results = [str(r["result"] or "").lower() for r in rows]
            else:  # overall
                rows = conn.execute(
                    "SELECT result FROM matches ORDER BY played_at ASC, id ASC"
                ).fetchall()
                results = [str(r["result"] or "").lower() for r in rows]
        except Exception:
            results = []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    wins = sum(1 for r in results if r == "win")
    losses = sum(1 for r in results if r == "loss")
    draws = sum(1 for r in results if r == "draw")
    total = len(results)
    decided = wins + losses
    winrate = round(wins / decided * 100) if decided > 0 else 0

    streak_type = "none"
    streak_len = 0
    if results:
        last_res = results[-1]
        if last_res in ("win", "loss"):
            streak_type = last_res
            for r in reversed(results):
                if r == last_res:
                    streak_len += 1
                else:
                    break

    live = live_snapshot or {}
    return {
        "scope": sc,
        "has_active_session": has_active_session,
        "active_session_id": active_session_id,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "total": total,
        "decided": decided,
        "winrate": winrate,
        "streak_type": streak_type,
        "streak_len": streak_len,
        "recent": results[-10:],
        "connection_state": str(live.get("connection_state") or "disconnected"),
        "rl_running": bool(live.get("rl_running", False)),
        "in_match": bool(live.get("in_match", False)),
        "tracking_active": bool(live.get("tracking_active", False)),
        "playlist": str(live.get("playlist") or ""),
        "mode": str(live.get("mode") or "solo"),
    }


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = (
        ["C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf"]
        if bold
        else ["C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf"]
    )
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: Any) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return max(0, bbox[2] - bbox[0]), max(0, bbox[3] - bbox[1])


def _render_top_accent(width: int, height: int, radius: int, bar_h: int) -> Image.Image:
    """Create a sleek Overdrive gradient accent bar clipped to top rounded corners."""
    grad = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grad)
    c_blue = (56, 189, 248, 255)
    c_cyan = (34, 211, 238, 255)
    c_orange = (251, 146, 60, 255)
    steps = max(width, 1)
    for x in range(steps):
        t = x / steps
        if t < 0.5:
            u = t / 0.5
            c0, c1 = c_blue, c_cyan
        else:
            u = (t - 0.5) / 0.5
            c0, c1 = c_cyan, c_orange
        col = tuple(int(c0[i] + (c1[i] - c0[i]) * u) for i in range(4))
        gdraw.line([(x, 0), (x, bar_h - 1)], fill=col)

    mask = Image.new("L", (width, height), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle([(0, 0), (width - 1, height - 1)], radius=radius, fill=255)
    clipped = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    clipped.paste(grad, (0, 0), mask)
    return clipped


def render_overlay_image(stats: Dict[str, Any], cfg: Dict[str, Any]) -> Image.Image:
    """Render the Overdrive overlay card with 2x supersampling for crisp edges & text."""
    norm = normalize_overlay_config(cfg)
    scale = norm["scale"]
    opacity = norm["opacity"]
    layout = norm["layout"]
    locked = norm["locked"]
    show_recent = norm["show_recent"]
    show_streak = norm["show_streak"]

    ss = 2
    if layout == "compact":
        base_w = 178
        base_h = 42 + (18 if not locked else 0)
    else:
        base_w = 240
        base_h = 80 + (20 if not locked else 0)

    out_w = max(80, int(round(base_w * scale)))
    out_h = max(32, int(round(base_h * scale)))
    w = out_w * ss
    h = out_h * ss
    sf = scale * ss

    def px(v: float) -> int:
        return max(1, int(round(v * sf)))

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    bg_alpha = max(80, min(250, int(round(244 * opacity))))
    border_alpha = 235 if not locked else max(110, min(220, int(round(180 * opacity))))
    card_bg = (9, 15, 30, bg_alpha)
    border_col = (34, 211, 238, border_alpha) if not locked else (56, 189, 248, int(round(border_alpha * 0.55)))

    green = (34, 197, 94, 255)
    red = (239, 68, 68, 255)
    cyan = (34, 211, 238, 255)
    text_col = (241, 245, 249, 255)
    muted_col = (148, 163, 184, 255)
    slot_col = (148, 163, 184, 58)

    in_match = bool(stats.get("in_match")) and bool(stats.get("tracking_active"))
    conn_live = stats.get("connection_state") == "connected"
    dot_col = cyan if in_match else (green if conn_live else (100, 116, 139, 255))

    wins = int(stats.get("wins", 0) or 0)
    losses = int(stats.get("losses", 0) or 0)
    decided = int(stats.get("decided", wins + losses) or 0)
    winrate = int(stats.get("winrate", 0) or 0)
    streak_type = str(stats.get("streak_type") or "none")
    streak_len = int(stats.get("streak_len", 0) or 0)
    recent: List[str] = list(stats.get("recent") or [])

    if layout == "compact":
        banner_h = px(18) if not locked else 0
        card_h = h - banner_h - (px(2) if banner_h else 0)
        radius = px(12)
        draw.rounded_rectangle([(0, 0), (w - 1, card_h - 1)], radius=radius, fill=card_bg, outline=border_col, width=px(1.2))
        accent = _render_top_accent(w, card_h, radius, px(2.5))
        img.alpha_composite(accent, (0, 0))
        draw = ImageDraw.Draw(img)

        dot_r = px(3.5)
        dot_cx = px(12)
        dot_cy = card_h // 2
        draw.ellipse([(dot_cx - dot_r, dot_cy - dot_r), (dot_cx + dot_r, dot_cy + dot_r)], fill=dot_col)

        f_num = _load_font(px(19), bold=True)
        f_wr = _load_font(px(11.5), bold=True)
        f_st = _load_font(px(9.5), bold=True)

        x_cur = px(21)
        w_str = f"{wins}W"
        d_str = "–"
        l_str = f"{losses}L"
        _, num_h = _text_size(draw, "0W", f_num)
        num_y = (card_h - num_h) // 2 - px(2)
        draw.text((x_cur, num_y), w_str, font=f_num, fill=green)
        x_cur += _text_size(draw, w_str, f_num)[0] + px(3.5)
        draw.text((x_cur, num_y), d_str, font=f_num, fill=muted_col)
        x_cur += _text_size(draw, d_str, f_num)[0] + px(3.5)
        draw.text((x_cur, num_y), l_str, font=f_num, fill=red)

        wr_str = f"{winrate}%" if decided > 0 else "—"
        wr_w, wr_h = _text_size(draw, wr_str, f_wr)
        wr_x = w - px(10) - wr_w
        wr_y = (card_h - wr_h) // 2 - px(1.5)
        draw.text((wr_x, wr_y), wr_str, font=f_wr, fill=text_col if decided > 0 else muted_col)

        if show_streak and streak_len >= 2 and streak_type in ("win", "loss"):
            st_txt = f"{'W' if streak_type == 'win' else 'L'}{streak_len}"
            st_col = green if streak_type == "win" else red
            st_bg = (34, 197, 94, 48) if streak_type == "win" else (239, 68, 68, 48)
            sw, sh = _text_size(draw, st_txt, f_st)
            pw = sw + px(7)
            ph = sh + px(4)
            px0 = wr_x - px(6) - pw
            py0 = (card_h - ph) // 2
            if px0 > x_cur + _text_size(draw, l_str, f_num)[0] + px(4):
                draw.rounded_rectangle([(px0, py0), (px0 + pw, py0 + ph)], radius=px(5), fill=st_bg, outline=st_col, width=px(0.8))
                draw.text((px0 + px(3.5), py0 + px(1)), st_txt, font=f_st, fill=st_col)

        if not locked:
            by0 = card_h + px(2)
            draw.rounded_rectangle([(0, by0), (w - 1, h - 1)], radius=px(6), fill=(8, 47, 73, 235), outline=cyan, width=px(1))
            f_hint = _load_font(px(8.5), bold=True)
            hint = "DRAG · RIGHT-CLICK LOCK"
            hw, hh = _text_size(draw, hint, f_hint)
            draw.text(((w - hw) // 2, by0 + (h - by0 - hh) // 2 - px(1)), hint, font=f_hint, fill=cyan)

        return img.resize((out_w, out_h), Image.Resampling.LANCZOS)

    # ===== STANDARD CARD LAYOUT =====
    banner_h = px(20) if not locked else 0
    card_h = h - banner_h - (px(2) if banner_h else 0)
    radius = px(14)

    draw.rounded_rectangle([(0, 0), (w - 1, card_h - 1)], radius=radius, fill=card_bg, outline=border_col, width=px(1.2))
    accent = _render_top_accent(w, card_h, radius, px(3))
    img.alpha_composite(accent, (0, 0))
    draw = ImageDraw.Draw(img)

    # Header row
    pad_x = px(13)
    top_y = px(9)
    dot_r = px(3.5)
    dot_cy = top_y + px(6)
    draw.ellipse([(pad_x - dot_r + px(2), dot_cy - dot_r), (pad_x + dot_r + px(2), dot_cy + dot_r)], fill=dot_col)

    scope_labels = {"session": "SESSION", "today": "TODAY", "overall": "ALL-TIME"}
    if in_match:
        hdr_label = f"LIVE · {_short_playlist_label(stats.get('playlist') or '')}"
    else:
        hdr_label = scope_labels.get(stats.get("scope", "session"), "SESSION")

    f_hdr = _load_font(px(10.5), bold=True)
    draw.text((pad_x + px(9), top_y - px(1)), hdr_label, font=f_hdr, fill=cyan if in_match else muted_col)

    # Right header: winrate + optional streak pill
    f_wr = _load_font(px(12), bold=True)
    wr_txt = f"{winrate}%" if decided > 0 else "—"
    wr_w, _ = _text_size(draw, wr_txt, f_wr)
    wr_x = w - pad_x - wr_w
    draw.text((wr_x, top_y - px(2)), wr_txt, font=f_wr, fill=text_col if decided > 0 else muted_col)

    if show_streak and streak_len >= 2 and streak_type in ("win", "loss"):
        f_st = _load_font(px(9.5), bold=True)
        st_txt = f"{'W' if streak_type == 'win' else 'L'}{streak_len}"
        st_col = green if streak_type == "win" else red
        st_bg = (34, 197, 94, 48) if streak_type == "win" else (239, 68, 68, 48)
        sw, sh = _text_size(draw, st_txt, f_st)
        pw = sw + px(8)
        ph = sh + px(4)
        px0 = wr_x - px(6) - pw
        py0 = top_y - px(2)
        draw.rounded_rectangle([(px0, py0), (px0 + pw, py0 + ph)], radius=px(6), fill=st_bg, outline=st_col, width=px(0.8))
        draw.text((px0 + px(4), py0 + px(1)), st_txt, font=f_st, fill=st_col)

    # Main W - L row
    f_big = _load_font(px(27), bold=True)
    f_sub = _load_font(px(10.5), bold=False)
    num_y = px(25) if show_recent else px(30)
    x_cur = pad_x

    w_str = f"{wins}W"
    d_str = " – "
    l_str = f"{losses}L"
    draw.text((x_cur, num_y), w_str, font=f_big, fill=green)
    x_cur += _text_size(draw, w_str, f_big)[0]
    draw.text((x_cur, num_y), d_str, font=f_big, fill=muted_col)
    x_cur += _text_size(draw, d_str, f_big)[0]
    draw.text((x_cur, num_y), l_str, font=f_big, fill=red)
    x_cur += _text_size(draw, l_str, f_big)[0]

    # Games count on right side of main row
    games_txt = f"{decided}G" if decided > 0 else "0G"
    gw, gh = _text_size(draw, games_txt, f_sub)
    draw.text((w - pad_x - gw, num_y + px(13)), games_txt, font=f_sub, fill=muted_col)

    # Bottom recent form strip (up to 8 bars)
    if show_recent:
        strip_y0 = card_h - px(14)
        strip_y1 = card_h - px(8)
        max_bars = 8
        recent_slice = recent[-max_bars:]
        gap = px(4)
        avail_w = w - 2 * pad_x
        bar_w = max(px(10), (avail_w - gap * (max_bars - 1)) // max_bars)
        for idx in range(max_bars):
            bx0 = pad_x + idx * (bar_w + gap)
            bx1 = bx0 + bar_w
            if idx < len(recent_slice):
                res = recent_slice[idx]
                bcol = green if res == "win" else (red if res == "loss" else (148, 163, 184, 180))
            else:
                bcol = slot_col
            draw.rounded_rectangle([(bx0, strip_y0), (bx1, strip_y1)], radius=px(2.5), fill=bcol)

    if not locked:
        by0 = card_h + px(2)
        draw.rounded_rectangle([(0, by0), (w - 1, h - 1)], radius=px(7), fill=(8, 47, 73, 238), outline=cyan, width=px(1))
        f_hint = _load_font(px(9), bold=True)
        hint = "DRAG TO MOVE · RIGHT-CLICK TO LOCK"
        hw, hh = _text_size(draw, hint, f_hint)
        draw.text(((w - hw) // 2, by0 + (h - by0 - hh) // 2 - px(1)), hint, font=f_hint, fill=cyan)

    return img.resize((out_w, out_h), Image.Resampling.LANCZOS)


# ===== WIN32 LAYERED WINDOW BACKEND =====
_IS_WIN32 = sys.platform == "win32"

if _IS_WIN32:
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    kernel32 = ctypes.windll.kernel32

    LRESULT = ctypes.c_ssize_t
    WNDPROC_TYPE = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    WS_POPUP = 0x80000000
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOPMOST = 0x00000008
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000

    GWL_EXSTYLE = -20
    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4
    HWND_TOPMOST = wintypes.HWND(-1)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020

    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_TIMER = 0x0113
    WM_LBUTTONDOWN = 0x0201
    WM_RBUTTONUP = 0x0205
    WM_NCLBUTTONDOWN = 0x00A1
    WM_EXITSIZEMOVE = 0x0232
    WM_APP = 0x8000
    WM_APP_SYNC = WM_APP + 101
    WM_APP_STOP = WM_APP + 102

    HTCAPTION = 2
    ULW_ALPHA = 0x00000002
    AC_SRC_OVER = 0x00
    AC_SRC_ALPHA = 0x01
    DIB_RGB_COLORS = 0
    BI_RGB = 0
    ERROR_CLASS_ALREADY_EXISTS = 1410

    SM_CXSCREEN = 0
    SM_CYSCREEN = 1
    SM_XVIRTUALSCREEN = 76
    SM_YVIRTUALSCREEN = 77
    SM_CXVIRTUALSCREEN = 78
    SM_CYVIRTUALSCREEN = 79

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC_TYPE),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HICON),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", ctypes.c_ubyte),
            ("BlendFlags", ctypes.c_ubyte),
            ("SourceConstantAlpha", ctypes.c_ubyte),
            ("AlphaFormat", ctypes.c_ubyte),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    # Explicit 64-bit safe ctypes signatures
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    kernel32.GetLastError.argtypes = []
    kernel32.GetLastError.restype = wintypes.DWORD

    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = LRESULT
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    user32.SetWindowLongW.restype = ctypes.c_long
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.ReleaseCapture.argtypes = []
    user32.ReleaseCapture.restype = wintypes.BOOL
    user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadCursorW.restype = wintypes.HICON
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND,
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        ctypes.POINTER(wintypes.SIZE),
        wintypes.HDC,
        ctypes.POINTER(wintypes.POINT),
        wintypes.COLORREF,
        ctypes.POINTER(BLENDFUNCTION),
        wintypes.DWORD,
    ]
    user32.UpdateLayeredWindow.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL


class OverlayManager:
    """Manages a lightweight, topmost, click-through Win32 layered overlay window."""

    WINDOW_CLASS = "RLTrackerOverlayWindowV1"
    TIMER_ID = 1
    TIMER_MS = 750

    def __init__(
        self,
        db_path: Path,
        live_provider: Callable[[], Dict[str, Any]],
        initial_config: Optional[Dict[str, Any]] = None,
        on_config_persist: Optional[Callable[[Dict[str, Any]], None]] = None,
        headless: bool = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.live_provider = live_provider
        self.on_config_persist = on_config_persist
        self.headless = bool(headless) or (not _IS_WIN32)
        self.supported = _IS_WIN32

        self._lock = threading.Lock()
        self._cfg: Dict[str, Any] = normalize_overlay_config(initial_config)
        self._thread: Optional[threading.Thread] = None
        self._hwnd: Any = None
        self._ready_event = threading.Event()
        self._running = False
        self._visible = False
        self._last_error: Optional[str] = None
        self._last_render_key: Optional[Tuple[Any, ...]] = None
        self._last_size: Tuple[int, int] = (240, 80)
        self._last_pos: Tuple[int, int] = (self._cfg["x"], self._cfg["y"])
        self._wndproc_ref = None

    def get_config(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._cfg)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "supported": self.supported,
                "headless": self.headless,
                "running": self._running,
                "visible": self._visible,
                "error": self._last_error,
                "width": self._last_size[0],
                "height": self._last_size[1],
                "x": self._last_pos[0],
                "y": self._last_pos[1],
                "config": dict(self._cfg),
            }

    def start(self) -> None:
        if self.headless:
            with self._lock:
                self._running = True
                self._visible = bool(self._cfg["enabled"])
            return

        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._ready_event.clear()
            self._last_error = None
            t = threading.Thread(target=self._run_loop, daemon=True, name="rl-overlay")
            self._thread = t
            t.start()
        self._ready_event.wait(timeout=2.5)

    def stop(self) -> None:
        if self.headless:
            with self._lock:
                self._running = False
                self._visible = False
            return

        with self._lock:
            hwnd = self._hwnd
            t = self._thread
        if hwnd and _IS_WIN32:
            try:
                user32.PostMessageW(hwnd, WM_APP_STOP, 0, 0)
            except Exception:
                pass
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.5)
        with self._lock:
            self._running = False
            self._visible = False
            self._hwnd = None
            self._thread = None

    def apply_config(self, new_cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        norm = normalize_overlay_config(new_cfg)
        with self._lock:
            self._cfg = norm
            self._last_render_key = None
            hwnd = self._hwnd
            t = self._thread

        if self.headless:
            with self._lock:
                self._running = True
                self._visible = bool(norm["enabled"])
            return dict(norm)

        if norm["enabled"]:
            if not (t and t.is_alive()):
                self.start()
            elif hwnd and _IS_WIN32:
                try:
                    user32.PostMessageW(hwnd, WM_APP_SYNC, 0, 0)
                except Exception:
                    pass
        else:
            if hwnd and _IS_WIN32:
                try:
                    user32.PostMessageW(hwnd, WM_APP_SYNC, 0, 0)
                except Exception:
                    pass
        return dict(norm)

    def _compute_position(self, w: int, h: int, cfg: Dict[str, Any]) -> Tuple[int, int]:
        margin = 20
        if not _IS_WIN32:
            return int(cfg.get("x", margin)), int(cfg.get("y", margin))

        sw = user32.GetSystemMetrics(SM_CXSCREEN) or 1920
        sh = user32.GetSystemMetrics(SM_CYSCREEN) or 1080
        pos = cfg.get("position", "top-left")

        if pos == "top-left":
            x, y = margin, margin
        elif pos == "top-right":
            x, y = max(margin, sw - w - margin), margin
        elif pos == "bottom-left":
            x, y = margin, max(margin, sh - h - margin)
        elif pos == "bottom-right":
            x, y = max(margin, sw - w - margin), max(margin, sh - h - margin)
        else:
            vx = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
            vy = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
            vw = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) or sw
            vh = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) or sh
            x = max(vx, min(vx + vw - w, int(cfg.get("x", margin))))
            y = max(vy, min(vy + vh - h, int(cfg.get("y", margin))))
        return int(x), int(y)

    def _persist_async(self, cfg: Dict[str, Any]) -> None:
        cb = self.on_config_persist
        if not cb:
            return
        try:
            cb(dict(cfg))
        except Exception:
            pass

    def _apply_layered_bitmap(self, hwnd: Any, img: Image.Image, x: int, y: int) -> bool:
        rgba = img.convert("RGBA")
        w, h = rgba.size
        # Convert to premultiplied RGBA then swap R/B into BGRA bytes for GDI UpdateLayeredWindow
        premul = rgba.convert("RGBa")
        r, g, b, a = premul.split()
        bgra_bytes = Image.merge("RGBA", (b, g, r, a)).tobytes()

        screen_dc = user32.GetDC(None)
        if not screen_dc:
            return False
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            user32.ReleaseDC(None, screen_dc)
            return False

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bmi.bmiHeader.biSizeImage = w * h * 4

        bits_ptr = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(screen_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0)
        if not hbmp or not bits_ptr.value:
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)
            return False

        old_bmp = gdi32.SelectObject(mem_dc, hbmp)
        ok = False
        try:
            ctypes.memmove(bits_ptr.value, bgra_bytes, len(bgra_bytes))
            pt_dst = wintypes.POINT(x, y)
            sz = wintypes.SIZE(w, h)
            pt_src = wintypes.POINT(0, 0)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            ok = bool(
                user32.UpdateLayeredWindow(
                    hwnd,
                    screen_dc,
                    ctypes.byref(pt_dst),
                    ctypes.byref(sz),
                    mem_dc,
                    ctypes.byref(pt_src),
                    0,
                    ctypes.byref(blend),
                    ULW_ALPHA,
                )
            )
            if not ok:
                err = kernel32.GetLastError()
                with self._lock:
                    self._last_error = f"UpdateLayeredWindow failed (error {err})"
        finally:
            if old_bmp:
                gdi32.SelectObject(mem_dc, old_bmp)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)
        return ok

    def _sync_window(self, hwnd: Any, force_redraw: bool = False) -> None:
        if not hwnd or not _IS_WIN32:
            return
        cfg = self.get_config()

        if not cfg["enabled"]:
            user32.ShowWindow(hwnd, SW_HIDE)
            with self._lock:
                self._visible = False
            return

        live = {}
        try:
            live = self.live_provider() or {}
        except Exception:
            live = {}
        stats = fetch_overlay_stats(self.db_path, cfg["scope"], live)

        if cfg["only_when_rl_running"] and cfg["locked"] and not stats["rl_running"]:
            user32.ShowWindow(hwnd, SW_HIDE)
            with self._lock:
                self._visible = False
            return

        # Sync WS_EX_TRANSPARENT according to lock state
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        want_transparent = bool(cfg["locked"])
        has_transparent = bool(ex_style & WS_EX_TRANSPARENT)
        if want_transparent != has_transparent:
            new_style = (ex_style | WS_EX_TRANSPARENT) if want_transparent else (ex_style & ~WS_EX_TRANSPARENT)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_style)
            user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )

        stats_key = (
            stats["scope"],
            stats["wins"],
            stats["losses"],
            stats["draws"],
            stats["streak_type"],
            stats["streak_len"],
            tuple(stats["recent"]),
            stats["connection_state"],
            stats["in_match"],
            stats["tracking_active"],
            stats["playlist"] if (stats["in_match"] and stats["tracking_active"]) else "",
        )
        cfg_key = (
            cfg["locked"],
            cfg["scope"],
            cfg["layout"],
            cfg["position"],
            cfg["x"],
            cfg["y"],
            cfg["opacity"],
            cfg["scale"],
            cfg["show_recent"],
            cfg["show_streak"],
        )
        render_key = (stats_key, cfg_key)

        with self._lock:
            changed = force_redraw or (render_key != self._last_render_key)

        if changed:
            img = render_overlay_image(stats, cfg)
            w, h = img.size
            x, y = self._compute_position(w, h, cfg)
            if self._apply_layered_bitmap(hwnd, img, x, y):
                with self._lock:
                    self._last_render_key = render_key
                    self._last_size = (w, h)
                    self._last_pos = (x, y)

        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        with self._lock:
            self._visible = True

    def _run_loop(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)

        def _wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_TIMER or msg == WM_APP_SYNC:
                self._sync_window(hwnd, force_redraw=(msg == WM_APP_SYNC))
                return 0
            if msg == WM_APP_STOP or msg == WM_CLOSE:
                user32.KillTimer(hwnd, self.TIMER_ID)
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_LBUTTONDOWN:
                cfg = self.get_config()
                if not cfg["locked"]:
                    user32.ReleaseCapture()
                    user32.SendMessageW(hwnd, WM_NCLBUTTONDOWN, HTCAPTION, 0)
                return 0
            if msg == WM_EXITSIZEMOVE:
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    with self._lock:
                        self._cfg["position"] = "custom"
                        self._cfg["x"] = int(rect.left)
                        self._cfg["y"] = int(rect.top)
                        self._last_pos = (int(rect.left), int(rect.top))
                        self._last_render_key = None
                        updated = dict(self._cfg)
                    self._persist_async(updated)
                return 0
            if msg == WM_RBUTTONUP:
                cfg = self.get_config()
                if not cfg["locked"]:
                    with self._lock:
                        self._cfg["locked"] = True
                        self._last_render_key = None
                        updated = dict(self._cfg)
                    self._sync_window(hwnd, force_redraw=True)
                    self._persist_async(updated)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC_TYPE(_wndproc)

        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinst
        wc.hIcon = None
        wc.hCursor = user32.LoadCursorW(None, ctypes.cast(32512, wintypes.LPCWSTR))  # IDC_ARROW
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = self.WINDOW_CLASS
        wc.hIconSm = None

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = kernel32.GetLastError()
            if err != ERROR_CLASS_ALREADY_EXISTS:
                with self._lock:
                    self._last_error = f"RegisterClassExW failed ({err})"
                    self._running = False
                self._ready_event.set()
                return

        ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_LAYERED | WS_EX_NOACTIVATE
        if self.get_config()["locked"]:
            ex_style |= WS_EX_TRANSPARENT

        hwnd = user32.CreateWindowExW(
            ex_style,
            self.WINDOW_CLASS,
            "RL Tracker Win/Loss Overlay",
            WS_POPUP,
            self._cfg["x"],
            self._cfg["y"],
            240,
            80,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            err = kernel32.GetLastError()
            with self._lock:
                self._last_error = f"CreateWindowExW failed ({err})"
                self._running = False
            self._ready_event.set()
            return

        with self._lock:
            self._hwnd = hwnd
            self._running = True

        self._sync_window(hwnd, force_redraw=True)
        user32.SetTimer(hwnd, self.TIMER_ID, self.TIMER_MS, None)
        self._ready_event.set()

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        with self._lock:
            self._hwnd = None
            self._running = False
            self._visible = False
