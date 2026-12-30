#!/usr/bin/env python3
"""
Wuwa Tappo 自动领取宝箱脚本 (方案 A: 外部视觉识别 + 模拟点击)

特性:
- 不修改客户端、不抓包、不伪造请求，仅做本地画面识别与模拟点击。
- 自动定位 DesktopCatInput 桌宠窗口（支持多显示器、负坐标、150% 等高 DPI 缩放）。
- 使用纯 NumPy + Pillow 的归一化互相关 (NCC) 匹配宝箱气泡图标，免装 OpenCV。
- 点击完成后自动把鼠标移回原位置，减少对正常操作的干扰。
- 支持 --dry-run（只识别不点击）、--once（执行一次）、--interval（检测间隔）。
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import ctypes.wintypes
import io
import logging
import math
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Tuple

import numpy as np
import win32api
import win32con
import win32gui
import win32process
from PIL import Image, ImageDraw, ImageGrab, ImageOps

try:
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    HAS_WIN_OCR = True
except Exception:
    HAS_WIN_OCR = False

# ---- 常量与路径 ----
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_TEMPLATE = BASE_DIR / "templates" / "chest_icon.png"
DEFAULT_ANCHOR_TEMPLATE = BASE_DIR / "templates" / "self_anchor.png"
DEFAULT_LOG_FILE = BASE_DIR / "claim.log"
TARGET_PROCESS_NAME = "WuwaTappo.exe"
MAIN_WINDOW_CLASS = "Tauri Window"
MAIN_WINDOW_TITLE = "Wuwa Tappo"
RENDER_WIDGET_CLASS = "Chrome_RenderWidgetHostHWND"
PET_WINDOW_CLASS = "DesktopCatInput"
PET_WINDOW_TITLE = "DesktopCatInput"

# 多尺度因子：兼容不同 DPI 或窗口缩放
DEFAULT_SCALES = (0.67, 0.80, 0.90, 1.00, 1.10, 1.25, 1.33)
# 单个宝箱的冷却时长（30 分钟），用于校验 OCR 倒计时是否合理
CHEST_COOLDOWN_SEC = 30 * 60
MAX_VALID_CD_SEC = CHEST_COOLDOWN_SEC + 5
OCR_VERIFY_DELAY_SEC = 2.0


def enable_dpi_awareness() -> None:
    """启用 Per-Monitor DPI v2 感知，保证多屏和高缩放下坐标一致。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def find_pet_window() -> Optional[Tuple[int, Tuple[int, int, int, int]]]:
    """查找 Wuwa Tappo 桌宠区域矩形。
    组队模式下 DesktopCatInput 的 IsWindowVisible 可能为 0，但仍保留整个队伍的准确坐标；
    若找不到 DesktopCatInput，则回退到主窗口 Wuwa Tappo 的矩形。
    """
    hwnd = win32gui.FindWindow(PET_WINDOW_CLASS, PET_WINDOW_TITLE)
    if hwnd:
        rect = win32gui.GetWindowRect(hwnd)
        if rect[2] - rect[0] > 0 and rect[3] - rect[1] > 0:
            return hwnd, rect

    top = win32gui.FindWindow(MAIN_WINDOW_CLASS, MAIN_WINDOW_TITLE)
    if top and win32gui.IsWindowVisible(top):
        rect = win32gui.GetWindowRect(top)
        if rect[2] - rect[0] > 0 and rect[3] - rect[1] > 0:
            return top, rect
    return None


def find_wuwa_pid() -> Optional[int]:
    """查找 WuwaTappo 主进程 PID（用于确认进程是否存活）。"""
    found: Optional[int] = None

    def _enum(hwnd: int, _: object) -> bool:
        nonlocal found
        cls = win32gui.GetClassName(hwnd)
        title = win32gui.GetWindowText(hwnd)
        if cls == PET_WINDOW_CLASS and title == PET_WINDOW_TITLE:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            found = pid
            return False
        return True

    try:
        win32gui.EnumWindows(_enum, None)
    except Exception:
        pass
    return found


@dataclass
class Match:
    x: int  # 屏幕物理像素中心 X
    y: int  # 屏幕物理像素中心 Y
    w: int
    h: int
    score: float
    scale: float


def compute_ncc_map(image_gray: np.ndarray, template_gray: np.ndarray) -> np.ndarray:
    """使用 NumPy 滑动窗口 + 积分图/FFT 思想计算归一化互相关 (NCC)。"""
    img = image_gray.astype(np.float64)
    tpl = template_gray.astype(np.float64)

    th, tw = tpl.shape
    ih, iw = img.shape
    if th > ih or tw > iw:
        return np.empty((0, 0), dtype=np.float64)

    tpl_zero = tpl - tpl.mean()
    tpl_norm = float(np.sqrt(np.sum(tpl_zero * tpl_zero)))
    if tpl_norm < 1e-6:
        return np.zeros((ih - th + 1, iw - tw + 1), dtype=np.float64)

    # 通过 FFT 计算互相关分子和局部平方和，速度快且无额外依赖
    fft_h = 1 << (ih + th - 1).bit_length()
    fft_w = 1 << (iw + tw - 1).bit_length()

    f_img = np.fft.rfft2(img, s=(fft_h, fft_w))
    f_tpl = np.fft.rfft2(tpl_zero[::-1, ::-1], s=(fft_h, fft_w))
    corr_full = np.fft.irfft2(f_img * f_tpl, s=(fft_h, fft_w))
    corr = corr_full[th - 1 : ih, tw - 1 : iw]

    # 局部均值与方差（用二维积分图精确计算）
    n = float(th * tw)
    s1 = np.pad(img, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)
    s2 = np.pad(img * img, ((1, 0), (1, 0))).cumsum(axis=0).cumsum(axis=1)

    win_sum = s1[th:, tw:] - s1[:-th, tw:] - s1[th:, :-tw] + s1[:-th, :-tw]
    win_sq = s2[th:, tw:] - s2[:-th, tw:] - s2[th:, :-tw] + s2[:-th, :-tw]
    win_var = np.maximum(win_sq - (win_sum * win_sum) / n, 0.0)
    win_norm = np.sqrt(win_var)

    denom = win_norm * tpl_norm
    ncc = np.zeros_like(corr)
    valid = denom > 1e-3
    ncc[valid] = corr[valid] / denom[valid]
    return ncc


def verify_chest_color(patch_rgb: np.ndarray, tpl_rgb: np.ndarray) -> bool:
    """透明模式兼容的颜色一致性校验：
    半透明叠加均匀背景时 obs = α*fg + (1-α)*bg，去均值后的 3D RGB 向量方向不变，
    因此用去均值 RGB 余弦相似度 + 最小对比度替代绝对色差，兼容任意透明度与背景色。
    """
    p = patch_rgb.astype(np.float64)
    t = tpl_rgb.astype(np.float64)

    # 过滤纯色/极低对比度噪声区域
    if float(p.mean(axis=2).std()) < 6.0:
        return False

    # 去均值后的 RGB 对比向量（对透明度 α 与背景色偏移 bg 不敏感）
    p_zero = p - p.mean(axis=(0, 1), keepdims=True)
    t_zero = t - t.mean(axis=(0, 1), keepdims=True)
    p_norm = float(np.linalg.norm(p_zero))
    t_norm = float(np.linalg.norm(t_zero))
    if p_norm < 1e-6 or t_norm < 1e-6:
        return False

    rgb_corr = float(np.sum(p_zero * t_zero) / (p_norm * t_norm))
    if rgb_corr < 0.75:
        return False

    # 同时要求亮部(气泡底色)相对暗部(宝箱本体)偏暖 (R >= B)，防止反色或纯冷色误触
    t_gray = t.mean(axis=2)
    bright_mask = t_gray > float(t_gray.mean())
    dark_mask = ~bright_mask
    if np.any(bright_mask) and np.any(dark_mask):
        diff = p[bright_mask].mean(axis=0) - p[dark_mask].mean(axis=0)
        # 气泡亮部应该明显比宝箱暗部更亮
        if float(diff.mean()) < 4.0:
            return False

    return True


def non_max_suppression(matches: List[Match], min_dist: int = 28) -> List[Match]:
    """按得分降序做非极大值抑制，避免同一个宝箱被重复点击。"""
    matches_sorted = sorted(matches, key=lambda m: m.score, reverse=True)
    kept: List[Match] = []
    for m in matches_sorted:
        if all((m.x - k.x) ** 2 + (m.y - k.y) ** 2 >= min_dist**2 for k in kept):
            kept.append(m)
    return kept


def detect_chests(
    region_img: Image.Image,
    region_origin: Tuple[int, int],
    template_img: Image.Image,
    threshold: float = 0.85,
    scales: Tuple[float, ...] = DEFAULT_SCALES,
) -> List[Match]:
    """在截图中检测所有可领取的宝箱气泡。"""
    img_rgb = np.array(region_img.convert("RGB"), dtype=np.uint8)
    img_gray = np.array(region_img.convert("L"), dtype=np.float64)

    ox, oy = region_origin
    raw_matches: List[Match] = []

    for scale in scales:
        tw = max(8, int(round(template_img.width * scale)))
        th = max(8, int(round(template_img.height * scale)))
        if tw >= img_gray.shape[1] or th >= img_gray.shape[0]:
            continue

        resized = template_img.resize((tw, th), Image.Resampling.BILINEAR)
        tpl_rgb = np.array(resized.convert("RGB"), dtype=np.uint8)
        tpl_gray = np.array(resized.convert("L"), dtype=np.float64)

        ncc = compute_ncc_map(img_gray, tpl_gray)
        if ncc.size == 0:
            continue

        ys, xs = np.where(ncc >= threshold)
        if len(ys) == 0:
            continue

        # 局部按得分降序取候选，加快 NMS
        scores = ncc[ys, xs]
        order = np.argsort(scores)[::-1]
        for idx in order[:40]:
            y = int(ys[idx])
            x = int(xs[idx])
            score = float(scores[idx])
            patch = img_rgb[y : y + th, x : x + tw]
            if not verify_chest_color(patch, tpl_rgb):
                continue
            cx = ox + x + tw // 2
            cy = oy + y + th // 2
            raw_matches.append(Match(x=cx, y=cy, w=tw, h=th, score=score, scale=scale))

    return non_max_suppression(raw_matches, min_dist=max(24, template_img.width))


def find_render_widget_hwnd() -> Optional[int]:
    """查找 Wuwa Tappo 主窗口下的 WebView2 渲染子窗口 Chrome_RenderWidgetHostHWND。"""
    top = win32gui.FindWindow(MAIN_WINDOW_CLASS, MAIN_WINDOW_TITLE)
    if not top:
        return None
    found: Optional[int] = None

    def _enum(hwnd: int, _: object) -> bool:
        nonlocal found
        if win32gui.GetClassName(hwnd) == RENDER_WIDGET_CLASS:
            found = hwnd
            return False
        return True

    try:
        win32gui.EnumChildWindows(top, _enum, None)
    except Exception:
        pass
    return found


def click_background(hwnd: int, x: int, y: int) -> None:
    """后台静默点击：向 WebView2 渲染窗口投递鼠标消息，不移动真实鼠标、不抢焦点。"""
    cx, cy = win32gui.ScreenToClient(hwnd, (x, y))
    lp = win32api.MAKELONG(cx, cy)
    win32api.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lp)
    time.sleep(0.05)
    win32api.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lp)
    time.sleep(0.06)
    win32api.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lp)


def click_screen(x: int, y: int, restore_cursor: bool = True) -> None:
    """在物理屏幕坐标 (x, y) 执行左键点击，可选恢复原鼠标位置。"""
    orig_pos = win32api.GetCursorPos()
    try:
        win32api.SetCursorPos((x, y))
        time.sleep(0.06)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
        time.sleep(0.05)
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        time.sleep(0.06)
    finally:
        if restore_cursor:
            win32api.SetCursorPos(orig_pos)


def get_self_chest_zone(anchor: Match) -> Tuple[int, int, int, int]:
    """根据自己桌宠底部的 ≡ 菜单标识，计算仅属于自己的宝箱气泡搜索范围。
    正常气泡出现在标识右上方 (实测 dx≈+20~+31, dy≈-46~-98)；左侧适当留白兼容贴边翻转。
    """
    s = anchor.scale
    left = int(round(anchor.x - 195 * s))
    right = int(round(anchor.x + 85 * s))
    top = int(round(anchor.y - 230 * s))
    bottom = int(round(anchor.y + 15 * s))
    return (left, top, right, bottom)


def get_self_cooldown_zone(anchor: Match) -> Tuple[int, int, int, int]:
    """仅裁剪自己桌宠右侧的倒计时气泡区域（尽量贴合气泡，减少背景文字干扰）。"""
    s = anchor.scale
    left = int(round(anchor.x - 20 * s))
    right = int(round(anchor.x + 85 * s))
    top = int(round(anchor.y - 145 * s))
    bottom = int(round(anchor.y - 15 * s))
    return (left, top, right, bottom)


_COUNTDOWN_RE = re.compile(r"(\d)\s*(\d)\s*[:：]\s*(\d)\s*(\d)")


async def _ocr_image_async(img: Image.Image) -> List[str]:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(buf.getvalue())
    await writer.store_async()
    await writer.flush_async()
    stream.seek(0)
    decoder = await BitmapDecoder.create_async(stream)
    bmp = await decoder.get_software_bitmap_async()
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return []
    res = await engine.recognize_async(bmp)
    return [line.text for line in res.lines]


def _ocr_cooldown_once(
    region_img: Image.Image,
    region_origin: Tuple[int, int],
    anchor: Match,
    logger: logging.Logger,
) -> List[int]:
    """单帧 OCR 识别倒计时候选值（仅保留 00:00 ~ 30:05 范围内的值）。"""
    ox, oy = region_origin
    zl, zt, zr, zb = get_self_cooldown_zone(anchor)
    cl = max(0, zl - ox)
    ct = max(0, zt - oy)
    cr = min(region_img.width, zr - ox)
    cb = min(region_img.height, zb - oy)
    if cr - cl < 16 or cb - ct < 16:
        return []

    crop = region_img.crop((cl, ct, cr, cb)).convert("L")
    # 放大 3 倍 + 自动拉伸对比度，半透明文字也能稳定识别
    up = crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.BICUBIC)
    up = ImageOps.autocontrast(up)

    try:
        lines = asyncio.run(_ocr_image_async(up))
    except Exception as exc:
        logger.debug("OCR 读取倒计时失败: %s", exc)
        return []

    secs: List[int] = []
    for line in lines:
        for m in _COUNTDOWN_RE.finditer(line):
            mm = int(m.group(1) + m.group(2))
            ss = int(m.group(3) + m.group(4))
            total = mm * 60 + ss
            if 0 <= mm <= 30 and 0 <= ss < 60 and total <= MAX_VALID_CD_SEC:
                secs.append(total)
    return secs


def verify_cooldown_pair(cds1: List[int], cds2: List[int], dt: float) -> List[int]:
    """双帧递减校验：真实倒计时在间隔 dt 秒后必须严格递减约 dt 秒。
    可过滤背景静态时间（如聊天时间戳 23:58）、正计时（如视频进度条）以及单帧 OCR 错字。
    """
    if not cds1 or not cds2 or dt <= 0:
        return []
    min_drop = max(1, int(dt) - 1)
    max_drop = max(min_drop, math.ceil(dt) + 1)
    verified: List[int] = []
    for c2 in cds2:
        if any(min_drop <= (c1 - c2) <= max_drop for c1 in cds1):
            verified.append(c2)
    return verified


def read_cooldown_seconds(
    region_img: Image.Image,
    region_origin: Tuple[int, int],
    anchor: Match,
    pet_rect: Tuple[int, int, int, int],
    grab_ts: float,
    logger: logging.Logger,
    verify_delay: float = OCR_VERIFY_DELAY_SEC,
) -> List[int]:
    """使用 Windows 离线 OCR 读取自己气泡上的倒计时 (MM:SS)，并做双帧递减校验。"""
    if not HAS_WIN_OCR:
        logger.debug("未检测到 winrt OCR 组件，跳过倒计时识别。")
        return []

    cds1 = _ocr_cooldown_once(region_img, region_origin, anchor, logger)
    if not cds1:
        return []

    # 仅在初次识别到候选倒计时时，等待约 2 秒做二次采样校验，确认其正在真实倒数
    elapsed = time.monotonic() - grab_ts
    remain = verify_delay - elapsed
    if remain > 0:
        time.sleep(remain)

    img2, origin2 = grab_pet_region(pet_rect)
    t2 = time.monotonic()
    cds2 = _ocr_cooldown_once(img2, origin2, anchor, logger)
    verified = verify_cooldown_pair(cds1, cds2, t2 - grab_ts)
    if not verified:
        logger.debug(
            "OCR 倒计时未通过双帧递减校验（疑似背景文字或误读），已忽略: 初次=%s, %.1fs后=%s",
            [format_mmss(c) for c in cds1],
            t2 - grab_ts,
            [format_mmss(c) for c in cds2],
        )
    return verified


def format_mmss(total_seconds: int) -> str:
    m, s = divmod(max(0, int(total_seconds)), 60)
    return f"{m:02d}:{s:02d}"


def save_debug_image(
    region_img: Image.Image,
    region_origin: Tuple[int, int],
    matches: List[Match],
    out_path: Path,
    anchor: Optional[Match] = None,
    self_zone: Optional[Tuple[int, int, int, int]] = None,
) -> None:
    """保存带检测框标注的调试图。"""
    vis = region_img.convert("RGB").copy()
    draw = ImageDraw.Draw(vis)
    ox, oy = region_origin
    if self_zone is not None:
        zl, zt, zr, zb = self_zone
        draw.rectangle([zl - ox, zt - oy, zr - ox, zb - oy], outline=(0, 200, 255), width=2)
    if anchor is not None:
        ax = anchor.x - ox - anchor.w // 2
        ay = anchor.y - oy - anchor.h // 2
        draw.rectangle([ax, ay, ax + anchor.w, ay + anchor.h], outline=(255, 215, 0), width=2)
        draw.text((ax, max(0, ay - 14)), f"SELF {anchor.score:.2f}", fill=(255, 215, 0))
    for i, m in enumerate(matches, 1):
        lx = m.x - ox - m.w // 2
        ly = m.y - oy - m.h // 2
        draw.rectangle([lx, ly, lx + m.w, ly + m.h], outline=(0, 255, 0), width=2)
        draw.text((lx, max(0, ly - 14)), f"#{i} {m.score:.2f} @{m.scale:.2f}x", fill=(0, 255, 0))
    vis.save(out_path)


def grab_pet_region(
    pet_rect: Tuple[int, int, int, int], pad_x: int = 220, pad_y: int = 120
) -> Tuple[Image.Image, Tuple[int, int]]:
    """抓取桌宠周边区域（兼容负坐标多显示器）。"""
    vx = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    vy = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    vw = win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN)
    vh = win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN)

    left = max(vx, pet_rect[0] - pad_x)
    top = max(vy, pet_rect[1] - pad_y)
    right = min(vx + vw, pet_rect[2] + pad_x)
    bottom = min(vy + vh, pet_rect[3] + pad_y)

    img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
    return img, (left, top)


def run_check(
    template_img: Image.Image,
    anchor_img: Optional[Image.Image],
    threshold: float,
    anchor_threshold: float,
    dry_run: bool,
    click_delay: float,
    debug_image: Optional[Path],
    restore_cursor: bool,
    foreground: bool,
    use_ocr: bool,
    logger: logging.Logger,
) -> Tuple[int, Optional[int]]:
    """执行一次检测（及可选自动点击）。
    返回: (检测到/尝试领取的宝箱数量, 最短倒计时秒数或 None)
    """
    pet = find_pet_window()
    if pet is None:
        logger.debug("未找到 Wuwa Tappo 桌宠窗口 (%s/%s)，等待下次检测。", PET_WINDOW_CLASS, PET_WINDOW_TITLE)
        return 0, None

    _, pet_rect = pet
    region_img, origin = grab_pet_region(pet_rect)
    grab_ts = time.monotonic()

    anchor: Optional[Match] = None
    self_zone: Optional[Tuple[int, int, int, int]] = None
    if anchor_img is not None:
        anchors = detect_chests(region_img, origin, anchor_img, threshold=anchor_threshold)
        if not anchors:
            if debug_image is not None:
                save_debug_image(region_img, origin, [], debug_image)
            logger.info("未定位到自己桌宠的 ≡ 标识（可能被遮挡或隐藏），本次跳过。")
            return 0, None
        anchor = anchors[0]
        self_zone = get_self_chest_zone(anchor)
        logger.debug("已定位自己桌宠标识: (%d, %d) 相似度=%.3f 缩放=%.2fx | 限定区域=%s",
                     anchor.x, anchor.y, anchor.score, anchor.scale, self_zone)

    all_matches = detect_chests(region_img, origin, template_img, threshold=threshold)
    if self_zone is not None:
        zl, zt, zr, zb = self_zone
        matches = [m for m in all_matches if zl <= m.x <= zr and zt <= m.y <= zb]
        skipped = len(all_matches) - len(matches)
        if skipped > 0:
            logger.info("已忽略 %d 个不在自己桌宠范围内的宝箱气泡。", skipped)
    else:
        matches = all_matches

    if debug_image is not None:
        save_debug_image(region_img, origin, matches, debug_image, anchor=anchor, self_zone=self_zone)

    min_cd: Optional[int] = None
    if not matches:
        if use_ocr and anchor is not None:
            cds = read_cooldown_seconds(region_img, origin, anchor, pet_rect, grab_ts, logger)
            if cds:
                min_cd = min(cds)
                logger.info("未发现可领取宝箱 | 冷却倒计时: %s (最短 %s)",
                            ", ".join(format_mmss(c) for c in cds), format_mmss(min_cd))
                return 0, min_cd
        logger.info("未发现自己桌宠的可领取宝箱 (窗口区域 %s)", pet_rect)
        return 0, None

    logger.info("检测到 %d 个可领取宝箱:", len(matches))
    for i, m in enumerate(matches, 1):
        logger.info("  [%d] 屏幕坐标=(%d, %d) 相似度=%.3f 缩放=%.2fx", i, m.x, m.y, m.score, m.scale)

    if dry_run:
        logger.info("[dry-run] 仅识别不点击。")
        return len(matches), None

    rwh = None if foreground else find_render_widget_hwnd()
    if not foreground and rwh is None:
        logger.warning("未找到 WebView2 渲染子窗口 (%s)，本次跳过（如需前台点击可加 --foreground）。", RENDER_WIDGET_CLASS)
        return 0, None

    claimed = 0
    for i, m in enumerate(matches, 1):
        if rwh is not None:
            logger.info("后台静默点击第 %d/%d 个宝箱: (%d, %d)...", i, len(matches), m.x, m.y)
            click_background(rwh, m.x, m.y)
        else:
            logger.info("前台点击第 %d/%d 个宝箱: (%d, %d)...", i, len(matches), m.x, m.y)
            click_screen(m.x, m.y, restore_cursor=restore_cursor)
        claimed += 1
        if i < len(matches):
            time.sleep(click_delay)

    logger.info("本次共点击 %d 个宝箱。", claimed)

    # 领取后稍等一下，直接读取最新冷却倒计时用于智能休眠
    if use_ocr and anchor is not None:
        time.sleep(1.5)
        after_img, after_origin = grab_pet_region(pet_rect)
        after_ts = time.monotonic()
        cds = read_cooldown_seconds(after_img, after_origin, anchor, pet_rect, after_ts, logger)
        if cds:
            min_cd = min(cds)
            logger.info("领取后检测到冷却倒计时: %s (最短 %s)",
                        ", ".join(format_mmss(c) for c in cds), format_mmss(min_cd))

    return claimed, min_cd


def update_claim_history(claim_history: List[float], claimed: int, now_mono: float) -> List[float]:
    """维护最近一个冷却周期内的领取时间戳，用于校验 OCR 倒计时上限。"""
    if claimed >= 2:
        # 两个宝箱均已领取，重置为本次时间
        return [now_mono]
    if claimed == 1:
        # 移除已完成冷却的那一条，保留尚未到期的一条，并记录本次领取
        kept = [t for t in claim_history if now_mono - t < CHEST_COOLDOWN_SEC - 120]
        kept.append(now_mono)
        return kept
    # 未领取时清理已超期超过 2 分钟的历史记录
    return [t for t in claim_history if now_mono - t <= CHEST_COOLDOWN_SEC + 120]


def validate_ocr_cooldown(
    min_cd: Optional[int],
    claim_history: List[float],
    now_mono: float,
    logger: logging.Logger,
) -> Optional[int]:
    """结合已知领取时间校验 OCR 倒计时，防止误读导致睡过下次刷新时间。"""
    if min_cd is None:
        return None
    if min_cd > MAX_VALID_CD_SEC:
        logger.warning("OCR 倒计时 %s 超出合理上限 (%s)，已忽略本次智能休眠。",
                       format_mmss(min_cd), format_mmss(MAX_VALID_CD_SEC))
        return None
    if claim_history:
        expected_rem = min(CHEST_COOLDOWN_SEC - (now_mono - t) for t in claim_history)
        if min_cd > max(0.0, expected_rem) + 90.0:
            logger.warning(
                "OCR 倒计时 %s 远大于上次领取推算剩余时间 %s，已忽略本次智能休眠，改用常规间隔检测。",
                format_mmss(min_cd),
                format_mmss(int(max(0.0, expected_rem))),
            )
            return None
    return min_cd


def sleep_until(wake_ts: float) -> None:
    """按墙钟时间分段休眠，避免系统休眠/睡眠唤醒后继续多睡。"""
    while True:
        remaining = wake_ts - time.time()
        if remaining <= 0:
            break
        time.sleep(min(15.0, remaining))


def setup_logging(log_file: Path, verbose: bool) -> logging.Logger:
    logger = logging.getLogger("wuwa_tappo_auto")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("[%(asctime)s] %(levelname)s: %(message)s", "%Y-%m-%d %H:%M:%S")

    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(fh)
    return logger


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wuwa Tappo 自动领取宝箱脚本")
    parser.add_argument("--interval", type=float, default=60.0, help="检测间隔秒数 (默认: 60)")
    parser.add_argument("--threshold", type=float, default=0.85, help="宝箱模板匹配相似度阈值 (默认: 0.85)")
    parser.add_argument("--anchor-threshold", type=float, default=0.80, help="自己桌宠 ✦ ≡ 标识匹配阈值 (默认: 0.80)")
    parser.add_argument("--click-delay", type=float, default=1.0, help="多个宝箱之间的点击间隔秒数 (默认: 1.0)")
    parser.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE, help="宝箱图标模板路径")
    parser.add_argument("--anchor-template", type=Path, default=DEFAULT_ANCHOR_TEMPLATE, help="自己桌宠 ✦ ≡ 标识模板路径")
    parser.add_argument("--no-anchor", action="store_true", help="禁用自己桌宠标识定位（不建议组队时开启）")
    parser.add_argument("--no-ocr", action="store_true", help="禁用倒计时 OCR 智能休眠（退回固定间隔）")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_FILE, help="日志文件路径")
    parser.add_argument("--once", action="store_true", help="只执行一次检测后退出")
    parser.add_argument("--dry-run", action="store_true", help="只识别并打印坐标，不执行点击")
    parser.add_argument("--debug-image", type=Path, default=None, help="保存标注检测框的调试图片路径")
    parser.add_argument("--foreground", action="store_true", help="使用前台模拟点击（会移动鼠标；默认使用后台静默点击）")
    parser.add_argument("--no-restore-cursor", action="store_true", help="前台点击后不恢复鼠标位置")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    return parser.parse_args()


def main() -> int:
    enable_dpi_awareness()
    args = parse_args()
    logger = setup_logging(args.log, args.verbose)

    if not args.template.exists():
        logger.error("模板文件不存在: %s", args.template)
        return 1

    template_img = Image.open(args.template).convert("RGB")
    anchor_img: Optional[Image.Image] = None
    if not args.no_anchor:
        if args.anchor_template.exists():
            anchor_img = Image.open(args.anchor_template).convert("RGB")
        else:
            logger.warning("未找到自己桌宠标识模板 %s，将不限制搜索范围。", args.anchor_template)

    mode = "前台点击" if args.foreground else "后台静默点击(不抢鼠标)"
    anchor_state = "已开启(组队仅认自己)" if anchor_img is not None else "已关闭"
    ocr_state = "已开启(智能休眠)" if (not args.no_ocr and HAS_WIN_OCR) else "已关闭"
    logger.info("Wuwa Tappo 自动领宝箱已启动 | 模式=%s | 自己标识=%s | 倒计时OCR=%s | 兜底间隔=%.0fs | 阈值=%.2f",
                mode, anchor_state, ocr_state, args.interval, args.threshold)

    if args.foreground and not is_admin() and not args.dry_run:
        logger.warning("当前未以管理员权限运行。前台点击若被拦截，可改用 start_admin.bat 启动。")

    claim_history: List[float] = []
    try:
        while True:
            claimed, min_cd = run_check(
                template_img=template_img,
                anchor_img=anchor_img,
                threshold=args.threshold,
                anchor_threshold=args.anchor_threshold,
                dry_run=args.dry_run,
                click_delay=args.click_delay,
                debug_image=args.debug_image,
                restore_cursor=not args.no_restore_cursor,
                foreground=args.foreground,
                use_ocr=not args.no_ocr,
                logger=logger,
            )
            if args.once:
                break
            now_mono = time.monotonic()
            claim_history = update_claim_history(claim_history, claimed, now_mono)
            min_cd = validate_ocr_cooldown(min_cd, claim_history, now_mono, logger)
            if min_cd is not None:
                # 冷却结束后多等 5 秒再检；上限 30:10 防止误读睡太久
                wait_sec = min(max(5, min_cd + 5), CHEST_COOLDOWN_SEC + 10)
                wake_ts = time.time() + wait_sec
                wake_at = datetime.fromtimestamp(wake_ts).strftime("%H:%M:%S")
                logger.info("智能休眠 %s，将于 %s 再次检测。", format_mmss(wait_sec), wake_at)
                sleep_until(wake_ts)
            else:
                time.sleep(max(1.0, args.interval))
    except KeyboardInterrupt:
        logger.info("收到退出信号，已停止。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
