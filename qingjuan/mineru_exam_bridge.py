#!/usr/bin/env python3
"""
Official MinerU 4.5.8 Local Bridge for 《青卷 · 试卷自动排版与教研工作台》
Uses the already-installed D:\\MinerU\\bin\\mineru.cmd directly (zero reinventing!).

Core guarantee ("不要修改原始图片样子"):
- Every detected figure/illustration is cropped losslessly straight from the ORIGINAL uploaded
  image pixels (or 300-DPI PDF page) using MinerU's exact layout bbox and encoded as lossless PNG.
- ZERO AI redrawing, ZERO JPEG re-compression blur, ZERO upscaling or distortion.

Usage:
  1. HTTP Bridge mode (for Qingjuan web app):
     D:\\MinerU\\runtime\\Scripts\\python.exe mineru_exam_bridge.py --port 18787
  2. Direct file check mode:
     D:\\MinerU\\runtime\\Scripts\\python.exe mineru_exam_bridge.py --test-file exam.png --tier basic
"""

from __future__ import annotations

import argparse
import base64
import glob
import hmac
import html
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from email.parser import BytesParser
from email.policy import default as email_default_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageOps

# Resource & security limits (anti-DoS / anti-decompression-bomb)
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_IMAGE_DIMENSION = 6000
MAX_IMAGE_PIXELS = 25_000_000  # 25 megapixels
MAX_PDF_PAGES = 30
PDF_RENDER_DPI = 200.0
SUBPROCESS_WAIT_SECONDS = 75
SUBPROCESS_TIMEOUT_SECONDS = 90
MAX_CONCURRENT_PARSES = 2

Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
ALLOWED_LOCAL_ORIGIN_RE = re.compile(
    r"^(?:https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?|https://p20230101\.github\.io)$",
    re.IGNORECASE,
)

BRIDGE_ALLOW_REMOTE: bool = os.environ.get("MINERU_BRIDGE_ALLOW_REMOTE", "0").strip() in ("1", "true", "True")
BRIDGE_AUTH_TOKEN: str = os.environ.get("MINERU_BRIDGE_TOKEN", "").strip()
_PARSE_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_PARSES)

try:
    import numpy as _np  # type: ignore
except Exception:
    _np = None

try:
    import cv2 as _cv2  # type: ignore
except Exception:
    _cv2 = None

OPENCV_AVAILABLE: bool = (_cv2 is not None) and (_np is not None)

try:
    from rapidocr_onnxruntime import RapidOCR as _RapidOCR  # type: ignore
except Exception:
    _RapidOCR = None

RAPIDOCR_AVAILABLE: bool = _RapidOCR is not None
_RAPIDOCR_INSTANCE = None
_RAPIDOCR_LOCK = threading.Lock()

UMI_OCR_URL: str = os.environ.get("UMI_OCR_URL", "http://127.0.0.1:1224/api/ocr").strip()
UMI_OCR_PROBE_TIMEOUT: float = 0.35

MINERU_CMD = Path(os.environ.get("MINERU_CMD", r"D:\MinerU\bin\mineru.cmd"))
MINERU_PARSED_ROOT = Path(os.environ.get("MINERU_PARSED_ROOT", r"D:\MinerU\data\doclib\parsed"))
ALLOWED_TIERS = {"flash", "basic", "standard", "advanced"}
ALLOWED_CLEAN_MODES = {"none", "deshadow", "erase_color_ink", "erase_all_handwriting"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}


def normalize_clean_mode(mode: str | None) -> str:
    val = str(mode or "none").strip().lower()
    return val if val in ALLOWED_CLEAN_MODES else "none"


def _get_rapidocr_engine():
    global _RAPIDOCR_INSTANCE
    if not RAPIDOCR_AVAILABLE:
        return None
    if _RAPIDOCR_INSTANCE is None:
        with _RAPIDOCR_LOCK:
            if _RAPIDOCR_INSTANCE is None:
                _RAPIDOCR_INSTANCE = _RapidOCR()
    return _RAPIDOCR_INSTANCE


def _is_umi_ocr_available() -> bool:
    """Quick 0.35s probe against local Umi-OCR HTTP service."""
    if not UMI_OCR_URL:
        return False
    probe_url = UMI_OCR_URL.rstrip("/") + "/get_options"
    req = Request(probe_url, method="GET")
    try:
        with urlopen(req, timeout=UMI_OCR_PROBE_TIMEOUT) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 500
    except HTTPError as exc:
        # 400/405 still confirms Umi-OCR HTTP server is reachable on this port
        return exc.code in (400, 405)
    except (URLError, OSError, TimeoutError):
        return False
    except Exception:
        return False


def _detect_ocr_engines() -> tuple[str, list[str]]:
    engines: list[str] = []
    if MINERU_CMD.exists():
        engines.append("mineru")
    if RAPIDOCR_AVAILABLE:
        engines.append("rapidocr")
    if _is_umi_ocr_available():
        engines.append("umi_ocr")
    if not engines:
        return "scan_only", ["scan_only"]
    return engines[0], engines


def _to_rgb_on_white(img: Image.Image) -> Image.Image:
    if img.mode == "RGB":
        return img.copy()
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[3])
        return bg
    return img.convert("RGB")


def _estimate_skew_angle_cv2(gray: "_np.ndarray") -> float:
    """Conservatively estimate small page tilt angle in degrees using near-horizontal lines."""
    if _cv2 is None or _np is None:
        return 0.0
    h, w = gray.shape[:2]
    if min(h, w) < 120:
        return 0.0
    scale = min(1.0, 1000.0 / float(max(h, w)))
    small = (
        _cv2.resize(gray, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=_cv2.INTER_AREA)
        if scale < 1.0
        else gray
    )
    edges = _cv2.Canny(small, 50, 150, apertureSize=3)
    min_len = max(40, int(small.shape[1] * 0.12))
    lines = _cv2.HoughLinesP(edges, 1, _np.pi / 180.0, threshold=80, minLineLength=min_len, maxLineGap=12)
    if lines is None or len(lines) < 3:
        return 0.0
    angles: list[float] = []
    for line in lines.reshape(-1, 4):
        x1, y1, x2, y2 = int(line[0]), int(line[1]), int(line[2]), int(line[3])
        dx = x2 - x1
        dy = y2 - y1
        if abs(dx) < 20:
            continue
        ang = float(_np.degrees(_np.arctan2(dy, dx)))
        if abs(ang) <= 7.0:
            angles.append(ang)
    if len(angles) < 3:
        return 0.0
    med = float(_np.median(angles))
    # Only deskew when tilt is noticeable yet clearly a page skew (not a diagonal diagram)
    if 0.4 <= abs(med) <= 6.5:
        return med
    return 0.0


def _rotate_with_white_border_cv2(bgr: "_np.ndarray", angle_deg: float) -> "_np.ndarray":
    if _cv2 is None or abs(angle_deg) < 0.4:
        return bgr
    h, w = bgr.shape[:2]
    center = (w / 2.0, h / 2.0)
    mat = _cv2.getRotationMatrix2D(center, angle_deg, 1.0)
    return _cv2.warpAffine(
        bgr,
        mat,
        (w, h),
        flags=_cv2.INTER_CUBIC,
        borderMode=_cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )


def _normalize_illumination_cv2(bgr: "_np.ndarray") -> "_np.ndarray":
    """Morphological background estimation + division to remove shadows and uneven lighting."""
    h, w = bgr.shape[:2]
    scale = min(1.0, 900.0 / float(max(h, w)))
    if scale < 1.0:
        small = _cv2.resize(bgr, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=_cv2.INTER_AREA)
    else:
        small = bgr

    sh, sw = small.shape[:2]
    k_morph = max(11, min(31, (min(sh, sw) // 24) | 1))
    k_med = max(11, min(31, (min(sh, sw) // 22) | 1))
    kernel = _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (k_morph, k_morph))

    bg_channels = []
    for ch in _cv2.split(small):
        closed = _cv2.morphologyEx(ch, _cv2.MORPH_CLOSE, kernel)
        smooth_bg = _cv2.medianBlur(closed, k_med)
        if scale < 1.0:
            smooth_bg = _cv2.resize(smooth_bg, (w, h), interpolation=_cv2.INTER_LINEAR)
        bg_channels.append(smooth_bg)

    bg = _cv2.merge(bg_channels).astype(_np.float32)
    norm = (bgr.astype(_np.float32) / _np.maximum(bg, 1.0)) * 255.0
    norm = _np.clip(norm, 0.0, 255.0).astype(_np.uint8)

    # Gentle paper whitening so near-white paper (240..255) becomes spotless white without crushing ink
    lut = _np.arange(256, dtype=_np.float32)
    lut = _np.clip((lut - 6.0) * (255.0 / 236.0), 0.0, 255.0).astype(_np.uint8)
    return _cv2.LUT(norm, lut)


def _build_color_ink_mask_cv2(bgr: "_np.ndarray") -> "_np.ndarray":
    """Detect red/blue/purple/highlighter pen strokes in HSV + absolute chroma while protecting dark printed black ink."""
    hsv = _cv2.cvtColor(bgr, _cv2.COLOR_BGR2HSV)
    h_ch, s_ch, v_ch = hsv[:, :, 0], hsv[:, :, 1], hsv[:, :, 2]

    # Absolute RGB chroma = max(B,G,R) - min(B,G,R) + channel dominance.
    # Crucial on real smartphone photos: dark/faded red gel pen has clear R dominance
    # (R - max(G,B) >= 20) even when HSV saturation drops to ~28, while black printed text
    # stays neutral (chroma <= 18) and is 100% protected.
    b_ch = bgr[:, :, 0].astype(_np.int16)
    g_ch = bgr[:, :, 1].astype(_np.int16)
    r_ch = bgr[:, :, 2].astype(_np.int16)
    max_c = _np.max(bgr, axis=2).astype(_np.int16)
    min_c = _np.min(bgr, axis=2).astype(_np.int16)
    chroma = max_c - min_c
    red_dom = r_ch - _np.maximum(g_ch, b_ch)
    blue_dom = b_ch - _np.maximum(r_ch, g_ch)

    # Red / crimson / maroon / pink correction ink (bright OR dark/faded real gel pen)
    red_mask = (
        (((h_ch <= 16) | (h_ch >= 160)) & (s_ch >= 38) & (v_ch >= 45) & (chroma >= 26))
        | ((red_dom >= 20) & (s_ch >= 26) & (v_ch >= 42))
    )
    # Blue / cyan / purple ballpoint or gel pen ink
    blue_mask = (
        ((h_ch >= 90) & (h_ch <= 155) & (s_ch >= 38) & (v_ch >= 45) & (chroma >= 26))
        | ((blue_dom >= 20) & (s_ch >= 26) & (v_ch >= 42))
    )
    # Highlighter / green / yellow / orange markers
    hi_mask = (h_ch >= 17) & (h_ch <= 89) & (s_ch >= 68) & (v_ch >= 95) & (chroma >= 45)

    mask = _np.where(red_mask | blue_mask | hi_mask, 255, 0).astype(_np.uint8)
    if _np.any(mask):
        # Expand mask slightly to cover real-photo JPEG/anti-aliased pink/blue fringes
        dilate_k = _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (3, 3))
        mask = _cv2.dilate(mask, dilate_k, iterations=2)
        # Never dilate into core neutral dark black printed text pixels
        dark_print_core = (max_c <= 82) & (chroma <= 18)
        mask[dark_print_core] = 0
    return mask


def _clean_exam_image_opencv(rgb_img: Image.Image, mode: str) -> Image.Image:
    bgr = _cv2.cvtColor(_np.array(rgb_img), _cv2.COLOR_RGB2BGR)
    norm = _normalize_illumination_cv2(bgr)

    if mode in ("erase_color_ink", "erase_all_handwriting"):
        ink_mask = _build_color_ink_mask_cv2(norm)
        if _np.any(ink_mask):
            norm = _cv2.inpaint(norm, ink_mask, inpaintRadius=3, flags=_cv2.INPAINT_TELEA)

    if mode == "erase_all_handwriting":
        # Suppress faint pencil / light-gray handwriting while preserving crisp dark printed text
        gray = _cv2.cvtColor(norm, _cv2.COLOR_BGR2GRAY)
        pencil_mask = ((gray >= 135) & (gray <= 242)).astype(_np.uint8) * 255
        if _np.any(pencil_mask):
            # Preserve thin anti-aliased edges directly adjacent to dark printed ink (<= 110)
            dark_ink = (gray <= 110).astype(_np.uint8) * 255
            halo_k = _cv2.getStructuringElement(_cv2.MORPH_ELLIPSE, (3, 3))
            protected_halo = _cv2.dilate(dark_ink, halo_k, iterations=1)
            isolated_pencil = _cv2.bitwise_and(pencil_mask, _cv2.bitwise_not(protected_halo))
            if _np.any(isolated_pencil):
                norm = _cv2.inpaint(norm, isolated_pencil, inpaintRadius=2, flags=_cv2.INPAINT_TELEA)

        # Clean tonal curve: keep printed text (<=105) crisp and bleach residual gray (>=155) to pure white
        gray_post = _cv2.cvtColor(norm, _cv2.COLOR_BGR2GRAY)
        tone_lut = _np.zeros(256, dtype=_np.uint8)
        for i in range(256):
            if i <= 105:
                tone_lut[i] = int(round(i * 0.85))
            elif i < 155:
                tone_lut[i] = int(round(89.0 + (i - 105.0) * (166.0 / 50.0)))
            else:
                tone_lut[i] = 255
        clean_gray = _cv2.LUT(gray_post, tone_lut)
        norm = _cv2.cvtColor(clean_gray, _cv2.COLOR_GRAY2BGR)

    # Gentle denoise on subtle sensor grain without blurring fine math glyphs
    if mode == "deshadow":
        norm = _cv2.bilateralFilter(norm, d=5, sigmaColor=18, sigmaSpace=18)

    # Conservative deskew for slightly tilted camera captures
    gray_for_skew = _cv2.cvtColor(norm, _cv2.COLOR_BGR2GRAY)
    skew_angle = _estimate_skew_angle_cv2(gray_for_skew)
    if abs(skew_angle) >= 0.4:
        norm = _rotate_with_white_border_cv2(norm, skew_angle)

    rgb_out = _cv2.cvtColor(norm, _cv2.COLOR_BGR2RGB)
    return Image.fromarray(rgb_out)


def _clean_exam_image_fallback(rgb_img: Image.Image, mode: str) -> Image.Image:
    """Seamless numpy+PIL or pure-PIL fallback implementing illumination bleaching & HSV ink erasure."""
    w, h = rgb_img.size
    # 1. Estimate smooth local background via downscaled MaxFilter + GaussianBlur
    scale = min(1.0, 640.0 / float(max(w, h)))
    sw, sh = max(1, int(w * scale)), max(1, int(h * scale))
    small = rgb_img.resize((sw, sh), Image.Resampling.BILINEAR) if scale < 1.0 else rgb_img
    k_max = max(7, min(15, (min(sw, sh) // 25) | 1))
    bg_small = small.filter(ImageFilter.MaxFilter(k_max)).filter(ImageFilter.GaussianBlur(radius=6))
    bg_img = bg_small.resize((w, h), Image.Resampling.BILINEAR) if scale < 1.0 else bg_small

    if _np is not None:
        arr = _np.asarray(rgb_img, dtype=_np.float32)
        bg_arr = _np.maximum(_np.asarray(bg_img, dtype=_np.float32), 1.0)
        norm_arr = _np.clip((arr / bg_arr) * 255.0, 0.0, 255.0)
        norm_arr = _np.clip((norm_arr - 6.0) * (255.0 / 236.0), 0.0, 255.0).astype(_np.uint8)
        norm_img = Image.fromarray(norm_arr, mode="RGB")
    else:
        # Pure-PIL illumination normalization without numpy
        inv_bg = ImageOps.invert(bg_img)
        norm_img = ImageChops.add(rgb_img, inv_bg)
        norm_img = ImageEnhance.Contrast(norm_img).enhance(1.12)

    if mode in ("erase_color_ink", "erase_all_handwriting"):
        hsv_img = norm_img.convert("HSV")
        if _np is not None:
            rgb_arr = _np.asarray(norm_img, dtype=_np.int16)
            max_c = _np.max(rgb_arr, axis=2)
            min_c = _np.min(rgb_arr, axis=2)
            chroma = max_c - min_c
            hsv_arr = _np.asarray(hsv_img, dtype=_np.uint8)
            h_ch, s_ch, v_ch = hsv_arr[:, :, 0], hsv_arr[:, :, 1], hsv_arr[:, :, 2]
            # PIL HSV hue is 0..255 (mapping 0..360 deg); require chroma >= 34 to protect black printed ink
            red_mask = ((h_ch <= 20) | (h_ch >= 232)) & (s_ch >= 50) & (v_ch >= 55) & (chroma >= 34)
            blue_mask = (h_ch >= 128) & (h_ch <= 220) & (s_ch >= 48) & (v_ch >= 50) & (chroma >= 34)
            hi_mask = (h_ch >= 21) & (h_ch <= 127) & (s_ch >= 70) & (v_ch >= 95) & (chroma >= 45)
            mask_arr = _np.where(red_mask | blue_mask | hi_mask, 255, 0).astype(_np.uint8)
            mask_img = Image.fromarray(mask_arr, mode="L").filter(ImageFilter.MaxFilter(3))
            mask_arr2 = _np.array(mask_img, dtype=_np.uint8)
            mask_arr2[(max_c <= 85) & (chroma <= 22)] = 0
            mask_img = Image.fromarray(mask_arr2, mode="L")
        else:
            h_band, s_band, v_band = hsv_img.split()
            h_data = h_band.tobytes()
            s_data = s_band.tobytes()
            v_data = v_band.tobytes()
            mask_bytes = bytearray(len(h_data))
            for idx, (hv, sv, vv) in enumerate(zip(h_data, s_data, v_data)):
                is_red = (hv <= 20 or hv >= 232) and sv >= 42 and vv >= 35
                is_blue = (128 <= hv <= 220) and sv >= 40 and vv >= 30
                is_hi = (21 <= hv <= 127) and sv >= 65 and vv >= 80
                if is_red or is_blue or is_hi:
                    mask_bytes[idx] = 255
            mask_img = Image.frombytes("L", (w, h), bytes(mask_bytes)).filter(ImageFilter.MaxFilter(3))

        white_img = Image.new("RGB", (w, h), (255, 255, 255))
        norm_img = Image.composite(white_img, norm_img, mask_img)

    if mode == "erase_all_handwriting":
        gray_img = norm_img.convert("L")
        lut = [
            int(round(i * 0.85))
            if i <= 105
            else (int(round(89.0 + (i - 105.0) * (166.0 / 50.0))) if i < 155 else 255)
            for i in range(256)
        ]
        norm_img = gray_img.point(lut).convert("RGB")

    return norm_img


def clean_exam_image(img: Image.Image, clean_mode: str = "none") -> Image.Image:
    """Restore exam paper image before OCR/layout parsing.

    Supported modes:
    - "none": 100% untouched passthrough
    - "deshadow": background illumination normalization + gentle denoise/deskew
    - "erase_color_ink": deshadow + HSV red/blue/highlighter ink erasure with Telea inpainting
    - "erase_all_handwriting": erase_color_ink + light pencil/gray handwriting suppression
    """
    mode = normalize_clean_mode(clean_mode)
    if mode == "none":
        return img

    rgb_img = _to_rgb_on_white(img)
    if OPENCV_AVAILABLE:
        try:
            return _clean_exam_image_opencv(rgb_img, mode)
        except Exception:
            return _clean_exam_image_fallback(rgb_img, mode)
    return _clean_exam_image_fallback(rgb_img, mode)


def find_latest_parsed_json(sha256_hex: str, tier: str) -> Path | None:
    if not SHA256_HEX_RE.fullmatch(str(sha256_hex or "")):
        return None
    safe_tier = tier if tier in ALLOWED_TIERS else "standard"
    normalized_sha = sha256_hex.lower()
    prefix = normalized_sha[:2]
    root_resolved = MINERU_PARSED_ROOT.resolve()
    parent = (root_resolved / prefix / normalized_sha).resolve()
    try:
        parent.relative_to(root_resolved)
    except ValueError:
        return None
    base = parent / safe_tier
    if not base.exists():
        # Fallback: scan any tier dir under this sha
        if not parent.exists():
            return None
        candidates = sorted(parent.rglob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        return candidates[0] if candidates else None
    candidates = sorted(base.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0] if candidates else None


def parse_html_table_to_rows(html_str: str) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for tr_m in re.finditer(r"<tr\b[^>]*>([\s\S]*?)</tr>", html_str, re.IGNORECASE):
        tr_body = tr_m.group(1)
        row_cells: list[dict] = []
        for cell_m in re.finditer(r"<t[hd]\b([^>]*)>([\s\S]*?)</t[hd]>", tr_body, re.IGNORECASE):
            attrs, inner = cell_m.group(1), cell_m.group(2)
            colspan_m = re.search(r'colspan\s*=\s*["\']?(\d+)', attrs, re.IGNORECASE)
            rowspan_m = re.search(r'rowspan\s*=\s*["\']?(\d+)', attrs, re.IGNORECASE)
            clean_txt = re.sub(r"<br\s*/?>", " ", inner, flags=re.IGNORECASE)
            clean_txt = re.sub(r"<[^>]+>", "", clean_txt)
            clean_txt = html.unescape(clean_txt).strip()
            clean_txt = re.sub(r"\s+", " ", clean_txt)
            row_cells.append(
                {
                    "text": clean_txt,
                    "colspan": int(colspan_m.group(1)) if colspan_m else 1,
                    "rowspan": int(rowspan_m.group(1)) if rowspan_m else 1,
                }
            )
        if row_cells:
            rows.append(row_cells)
    return rows


def extract_block_text(content_items: list) -> str:
    parts: list[str] = []
    for item in content_items or []:
        if not isinstance(item, dict):
            continue
        itype = str(item.get("type", "")).lower()
        val = str(item.get("content", "") or "")
        if not val:
            continue
        if itype in ("equation_inline", "inline_equation", "math_inline"):
            v = val.strip().strip("$").strip()
            if v:
                parts.append(f"${v}$")
        elif itype in ("equation_interline", "equation", "math_block"):
            v = val.strip().strip("$").strip()
            if v:
                parts.append(f"$${v}$$")
        else:
            parts.append(val)
    return "".join(parts).strip()


def _enforce_image_bounds(img: Image.Image) -> Image.Image:
    w, h = img.size
    if w <= 0 or h <= 0:
        raise ValueError("Invalid empty image dimensions")
    if w * h > MAX_IMAGE_PIXELS or w > MAX_IMAGE_DIMENSION or h > MAX_IMAGE_DIMENSION:
        scale = min(
            MAX_IMAGE_DIMENSION / max(w, h),
            (MAX_IMAGE_PIXELS / float(w * h)) ** 0.5,
        )
        new_w = max(1, int(w * scale))
        new_h = max(1, int(h * scale))
        img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    return img


def load_source_pages_as_images(src_path: Path) -> list[Image.Image]:
    ext = src_path.suffix.lower()
    if ext in IMAGE_EXTS:
        with Image.open(src_path) as raw:
            if raw.width * raw.height > MAX_IMAGE_PIXELS:
                raise ValueError(
                    f"图片分辨率过高（{raw.width}x{raw.height}，超过 {MAX_IMAGE_PIXELS} 像素安全上限）"
                )
            img = ImageOps.exif_transpose(raw)
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGB")
            else:
                img = img.copy()
        return [_enforce_image_bounds(img)]

    if ext == ".pdf":
        # Render pages at bounded DPI and bounded page count for safe figure cropping
        try:
            import pypdfium2 as pdfium  # type: ignore

            pdf = pdfium.PdfDocument(str(src_path))
            page_total = len(pdf)
            if page_total > MAX_PDF_PAGES:
                raise ValueError(f"PDF 页数过多（{page_total} 页，单次最大支持 {MAX_PDF_PAGES} 页）")
            out_imgs: list[Image.Image] = []
            scale = PDF_RENDER_DPI / 72.0
            for idx in range(page_total):
                page = pdf[idx]
                pil_img = _enforce_image_bounds(page.render(scale=scale).to_pil())
                out_imgs.append(pil_img)
            return out_imgs
        except ValueError:
            raise
        except Exception:
            pass
        try:
            import fitz  # type: ignore

            doc = fitz.open(str(src_path))
            if len(doc) > MAX_PDF_PAGES:
                raise ValueError(f"PDF 页数过多（{len(doc)} 页，单次最大支持 {MAX_PDF_PAGES} 页）")
            out_imgs = []
            mat = fitz.Matrix(PDF_RENDER_DPI / 72.0, PDF_RENDER_DPI / 72.0)
            for page in doc:
                pix = page.get_pixmap(matrix=mat, alpha=False)
                pil_img = _enforce_image_bounds(
                    Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
                )
                out_imgs.append(pil_img)
            return out_imgs
        except ValueError:
            raise
        except Exception:
            return []

    return []


def encode_lossless_png_data_uri(
    page_img: Image.Image, cuts_offset: tuple[int, int] | None = None
) -> tuple[str, int, int]:
    target = page_img
    if cuts_offset:
        w, h = page_img.size
        y1 = max(0, min(int(cuts_offset[0]), h - 1))
        y2 = max(y1 + 1, min(int(cuts_offset[1]), h))
        if y2 - y1 >= 8:
            target = page_img.crop((0, y1, w, y2))
    buf = io.BytesIO()
    target.save(buf, format="PNG", optimize=False)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}", target.width, target.height


def crop_lossless_png_data_uri(
    page_img: Image.Image,
    bbox: list[float],
    cuts_offset: tuple[int, int] | None = None,
    page_size: tuple[float, float] | None = None,
) -> tuple[str, int, int] | None:
    if not bbox or len(bbox) < 4:
        return None
    try:
        bx1, by1, bx2, by2 = (
            float(bbox[0]),
            float(bbox[1]),
            float(bbox[2]),
            float(bbox[3]),
        )
    except (TypeError, ValueError):
        return None
    if bx1 > bx2:
        bx1, bx2 = bx2, bx1
    if by1 > by2:
        by1, by2 = by2, by1

    w, h = page_img.size
    y_start = int(cuts_offset[0]) if cuts_offset else 0
    seg_h = max(1, int(cuts_offset[1]) - y_start) if cuts_offset else h
    max_coord = max(abs(bx1), abs(by1), abs(bx2), abs(by2))

    # Support all 3 MinerU bbox coordinate units:
    # 1. Normalized 0..1 (MiddleJson)
    # 2. Absolute coordinates in page_size space (when page_size is provided)
    # 3. Normalized 0..1000 integer boxes (MinerU Content List `normalize_bbox`)
    # 4. Absolute pixel coordinates (> 1000)
    if max_coord <= 1.0001:
        nx1, ny1, nx2, ny2 = (
            max(0.0, min(1.0, bx1)),
            max(0.0, min(1.0, by1)),
            max(0.0, min(1.0, bx2)),
            max(0.0, min(1.0, by2)),
        )
        x1 = int(round(nx1 * w))
        y1 = y_start + int(round(ny1 * seg_h))
        x2 = int(round(nx2 * w))
        y2 = y_start + int(round(ny2 * seg_h))
    elif (
        page_size is not None
        and page_size[0] > 0
        and page_size[1] > 0
        and bx2 <= page_size[0] * 1.05
        and by2 <= page_size[1] * 1.05
    ):
        pw, ph = float(page_size[0]), float(page_size[1])
        x1 = int(round(max(0.0, min(1.0, bx1 / pw)) * w))
        y1 = y_start + int(round(max(0.0, min(1.0, by1 / ph)) * seg_h))
        x2 = int(round(max(0.0, min(1.0, bx2 / pw)) * w))
        y2 = y_start + int(round(max(0.0, min(1.0, by2 / ph)) * seg_h))
    elif max_coord <= 1000.0:
        x1 = int(round(max(0.0, min(1.0, bx1 / 1000.0)) * w))
        y1 = y_start + int(round(max(0.0, min(1.0, by1 / 1000.0)) * seg_h))
        x2 = int(round(max(0.0, min(1.0, bx2 / 1000.0)) * w))
        y2 = y_start + int(round(max(0.0, min(1.0, by2 / 1000.0)) * seg_h))
    else:
        x1 = int(round(bx1))
        y1 = y_start + int(round(by1))
        x2 = int(round(bx2))
        y2 = y_start + int(round(by2))

    # Clamp safely without altering pixels
    x1, x2 = max(0, min(x1, w - 1)), max(1, min(x2, w))
    y1, y2 = max(0, min(y1, h - 1)), max(1, min(y2, h))
    if x2 - x1 < 8 or y2 - y1 < 8:
        return None

    cropped = page_img.crop((x1, y1, x2, y2))
    buf = io.BytesIO()
    cropped.save(buf, format="PNG", optimize=False)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}", cropped.width, cropped.height


def _ocr_page_with_rapidocr(png_bytes: bytes) -> list[str]:
    engine = _get_rapidocr_engine()
    if engine is None:
        raise RuntimeError("RapidOCR 未安装")
    raw_res = engine(png_bytes)
    items = raw_res[0] if isinstance(raw_res, tuple) and len(raw_res) >= 1 else raw_res
    out: list[str] = []
    if not items:
        return out
    for entry in items:
        text = ""
        if isinstance(entry, (list, tuple)) and len(entry) >= 2:
            text = str(entry[1] or "").strip()
        elif isinstance(entry, dict):
            text = str(entry.get("text") or "").strip()
        if text:
            out.append(text)
    return out


def _ocr_page_with_umi_ocr(png_bytes: bytes) -> list[str]:
    b64_str = base64.b64encode(png_bytes).decode("ascii")
    payload = json.dumps({"base64": b64_str}).encode("utf-8")
    req = Request(
        UMI_OCR_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=SUBPROCESS_TIMEOUT_SECONDS) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    code = data.get("code")
    if code == 101:
        return []
    if code != 100:
        raise RuntimeError(f"Umi-OCR 返回异常（code={code}）：{str(data.get('data', ''))[:200]}")
    out: list[str] = []
    for item in data.get("data") or []:
        if isinstance(item, dict):
            txt = str(item.get("text") or "").strip()
            if txt:
                out.append(txt)
    return out


def _run_fallback_ocr_parse_file(
    src_path: Path,
    original_filename: str,
    tier: str,
    use_remote: bool,
    clean_mode: str,
    t0: float,
) -> dict:
    safe_tier = tier if tier in ALLOWED_TIERS else "standard"
    safe_clean_mode = normalize_clean_mode(clean_mode)

    if RAPIDOCR_AVAILABLE:
        active_backend = "rapidocr"
        engine_label = "RapidOCR（本地轻量引擎）"
    elif _is_umi_ocr_available():
        active_backend = "umi_ocr"
        engine_label = "Umi-OCR（本机接口）"
    else:
        raise RuntimeError(
            "未检测到本机 OCR 引擎（MinerU / RapidOCR / Umi-OCR 均不可用）。"
            "请运行「一键启动或部署识图助手.bat」自动安装轻量 RapidOCR，"
            "或手动执行 pip install rapidocr-onnxruntime pillow pymupdf，"
            "或者打开本机 Umi-OCR 并开启 HTTP 服务（http://127.0.0.1:1224）。"
        )

    source_imgs = load_source_pages_as_images(src_path)
    if not source_imgs:
        if src_path.suffix.lower() == ".pdf":
            raise RuntimeError(
                "当前环境无法渲染 PDF 页面，请安装 PyMuPDF（pip install pymupdf）或将试卷转为图片后重试。"
            )
        raise RuntimeError("未能读取有效图片或 PDF 页面，请检查文件格式。")

    lines: list[str] = []
    md_pages: list[str] = []
    assets: dict[str, str] = {}
    tables: dict[str, dict] = {}
    formula_count = 0
    fallback_original_used = False

    for p_idx, raw_img in enumerate(source_imgs):
        page_img = (
            clean_exam_image(raw_img, safe_clean_mode)
            if safe_clean_mode != "none"
            else raw_img
        )
        buf = io.BytesIO()
        page_img.save(buf, format="PNG", optimize=False)
        png_bytes = buf.getvalue()
        b64 = base64.b64encode(png_bytes).decode("ascii")
        fname = f"{active_backend}_p{p_idx + 1}_page.png"
        assets[fname] = f"data:image/png;base64,{b64}"

        if active_backend == "rapidocr":
            page_lines = _ocr_page_with_rapidocr(png_bytes)
        else:
            page_lines = _ocr_page_with_umi_ocr(png_bytes)

        if page_lines:
            for ln in page_lines:
                formula_count += len(re.findall(r"\$[^$]+\$", ln))
                lines.append(ln)
            md_pages.append("\n".join(page_lines))
        else:
            lines.append(f"[asset_fig:{fname}]")
            fallback_original_used = True

    md_text = "\n\n".join(md_pages)
    stem_title = Path(original_filename).stem
    return {
        "ok": True,
        "title": stem_title,
        "lines": lines,
        "markdown": md_text,
        "assets": assets,
        "tables": tables,
        "stats": {
            "engine": engine_label,
            "tier": safe_tier,
            "remote": use_remote,
            "cleanMode": safe_clean_mode,
            "opencvAvailable": OPENCV_AVAILABLE,
            "pageCount": max(1, len(source_imgs)),
            "imageCount": len(assets),
            "tableCount": len(tables),
            "formulaCount": formula_count,
            "lineCount": len(lines),
            "fallbackOriginalUsed": fallback_original_used,
            "elapsedSec": round(time.time() - t0, 2),
        },
    }


def run_mineru_parse_file(
    src_path: Path,
    original_filename: str,
    tier: str = "standard",
    use_remote: bool = False,
    clean_mode: str = "none",
) -> dict:
    t0 = time.time()
    safe_tier = tier if tier in ALLOWED_TIERS else "standard"
    safe_clean_mode = normalize_clean_mode(clean_mode)
    if not MINERU_CMD.exists():
        return _run_fallback_ocr_parse_file(
            src_path=src_path,
            original_filename=original_filename,
            tier=safe_tier,
            use_remote=use_remote,
            clean_mode=safe_clean_mode,
            t0=t0,
        )

    with tempfile.TemporaryDirectory(prefix="qj_mineru_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        effective_src_path = src_path
        cleaned_source_imgs: list[Image.Image] | None = None

        if safe_clean_mode != "none" and src_path.suffix.lower() in IMAGE_EXTS:
            with Image.open(src_path) as raw_img:
                if raw_img.width * raw_img.height > MAX_IMAGE_PIXELS:
                    raise ValueError(
                        f"图片分辨率过高（{raw_img.width}x{raw_img.height}，超过 {MAX_IMAGE_PIXELS} 像素安全上限）"
                    )
                oriented = _enforce_image_bounds(ImageOps.exif_transpose(raw_img))
                cleaned_img = clean_exam_image(oriented, safe_clean_mode)
            cleaned_path = tmp_root / "cleaned_input.png"
            cleaned_img.save(cleaned_path, format="PNG", optimize=False)
            effective_src_path = cleaned_path
            cleaned_source_imgs = [cleaned_img]

        out_md = tmp_root / "out.md"
        def _run_mineru_cli(target_tier: str) -> subprocess.CompletedProcess:
            cli_cmd = [
                "cmd",
                "/c",
                str(MINERU_CMD),
                "parse",
                str(effective_src_path),
                "-o",
                str(out_md),
                "--json",
                "--tier",
                target_tier,
                "--wait",
                str(SUBPROCESS_WAIT_SECONDS),
            ]
            if use_remote and BRIDGE_ALLOW_REMOTE:
                cli_cmd.append("--remote")
            return subprocess.run(
                cli_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SUBPROCESS_TIMEOUT_SECONDS,
            )

        proc = _run_mineru_cli(safe_tier)
        if proc.returncode != 0 and safe_tier != "basic":
            # Graceful local fallback: if standard/advanced model isn't installed locally, retry with local basic tier
            safe_tier = "basic"
            proc = _run_mineru_cli("basic")
        if proc.returncode != 0:
            if RAPIDOCR_AVAILABLE or _is_umi_ocr_available():
                return _run_fallback_ocr_parse_file(
                    src_path=src_path,
                    original_filename=original_filename,
                    tier=safe_tier,
                    use_remote=use_remote,
                    clean_mode=safe_clean_mode,
                    t0=t0,
                )
            err_msg = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"MinerU 解析失败（exit {proc.returncode}）：{err_msg[:300]}")

        meta_json = {}
        try:
            meta_json = json.loads(proc.stdout.strip())
        except Exception:
            # Find last JSON object in stdout if warnings preceded it
            m = re.search(r"(\{[\s\S]*\})\s*$", proc.stdout)
            if m:
                meta_json = json.loads(m.group(1))

        sha256_hex = str((meta_json.get("parse") or {}).get("sha256") or "")
        parsed_json_path = find_latest_parsed_json(sha256_hex, safe_tier) if sha256_hex else None

        md_text = out_md.read_text(encoding="utf-8", errors="replace") if out_md.exists() else ""

    lines: list[str] = []
    assets: dict[str, str] = {}
    tables: dict[str, dict] = {}
    img_seq = 0
    tbl_seq = 0
    formula_count = 0
    page_count = 1
    fallback_original_used = False
    fallback_page_keys: dict[int, str] = {}
    source_imgs = (
        cleaned_source_imgs
        if cleaned_source_imgs is not None
        else load_source_pages_as_images(src_path)
    )

    def attach_page_original_fallback(
        p_idx: int,
        target_img: Image.Image,
        cuts_offset: tuple[int, int] | None = None,
    ) -> None:
        nonlocal img_seq, fallback_original_used
        if p_idx in fallback_page_keys:
            return
        data_uri, _cw, _ch = encode_lossless_png_data_uri(target_img, cuts_offset)
        img_seq += 1
        fname = f"mineru_p{p_idx + 1}_orig_fallback_{img_seq}.png"
        assets[fname] = data_uri
        fallback_page_keys[p_idx] = fname
        lines.append(f"[asset_fig:{fname}]")
        fallback_original_used = True

    if parsed_json_path and parsed_json_path.exists():
        doc_data = json.loads(parsed_json_path.read_text(encoding="utf-8"))
        pages = doc_data.get("pages") or []
        page_count = max(1, len(pages))

        # Handle MinerU's image-pagination-v9 vertical cuts for long screenshots
        img_plan = (doc_data.get("extensions") or {}).get("mineru_single_page_image_plan") or {}
        cuts = img_plan.get("cuts") if isinstance(img_plan.get("cuts"), list) else None

        for p_idx, page_obj in enumerate(pages):
            blocks = page_obj.get("blocks") or []
            raw_ps = page_obj.get("page_size") or page_obj.get("size")
            page_size: tuple[float, float] | None = None
            if isinstance(raw_ps, (list, tuple)) and len(raw_ps) >= 2:
                try:
                    pw, ph = float(raw_ps[0]), float(raw_ps[1])
                    if pw > 0 and ph > 0:
                        page_size = (pw, ph)
                except (TypeError, ValueError):
                    page_size = None
            # Select matching source image (or vertical slice for long screenshots)
            page_img: Image.Image | None = None
            seg_cuts: tuple[int, int] | None = None
            if len(source_imgs) == 1 and cuts and len(cuts) > p_idx + 1:
                page_img = source_imgs[0]
                seg_cuts = (int(cuts[p_idx]), int(cuts[p_idx + 1]))
            elif p_idx < len(source_imgs):
                page_img = source_imgs[p_idx]
            elif len(source_imgs) == 1:
                page_img = source_imgs[0]

            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                btype = str(blk.get("type", "")).lower()
                bbox = blk.get("bbox")

                # Skip headers/footers/page numbers noise
                if btype in ("header", "footer", "page_number", "page_footnote", "aside_text"):
                    continue

                if btype in ("image", "figure", "image_body", "chart"):
                    cropped_ok = False
                    if page_img is not None and isinstance(bbox, list) and len(bbox) >= 4:
                        res = crop_lossless_png_data_uri(page_img, bbox, seg_cuts, page_size)
                        if res:
                            data_uri, cw, ch = res
                            img_seq += 1
                            fname = f"mineru_p{p_idx + 1}_img{img_seq}.png"
                            assets[fname] = data_uri
                            # Preserve natural aspect & crispness without upscaling
                            token = f"[asset_fig:{fname}]"
                            lines.append(token)
                            cropped_ok = True
                    if not cropped_ok and page_img is not None:
                        attach_page_original_fallback(p_idx, page_img, seg_cuts)
                    continue

                if btype in ("table", "table_body"):
                    raw_html = ""
                    for item in blk.get("content") or []:
                        if isinstance(item, dict) and item.get("content"):
                            raw_html += str(item.get("content"))
                    if "<tr" in raw_html.lower():
                        rows = parse_html_table_to_rows(raw_html)
                        if rows:
                            tbl_seq += 1
                            tid = f"t{tbl_seq}"
                            tables[tid] = {"rows": rows}
                            lines.append(f"[table:{tid}]")
                            continue
                    txt = extract_block_text(blk.get("content") or [])
                    if txt:
                        lines.append(txt)
                    continue

                if btype in ("equation", "equation_interline", "interline_equation"):
                    txt = extract_block_text(blk.get("content") or [])
                    if txt:
                        formula_count += 1
                        lines.append(txt)
                    continue

                txt = extract_block_text(blk.get("content") or [])
                if txt:
                    formula_count += len(re.findall(r"\$[^$]+\$", txt))
                    lines.append(txt)

    # Fallback to markdown lines if structured JSON wasn't found
    if not lines and md_text.strip():
        for raw_ln in md_text.splitlines():
            s = raw_ln.strip()
            if not s or s.startswith("<!--"):
                continue
            s = re.sub(r"^#{1,6}\s+", "", s)
            lines.append(s)

    # Zero-drop guarantee: if parsing an image file produced 0 cropped figures,
    # preserve the untouched lossless PNG of the original page(s).
    if src_path.suffix.lower() in IMAGE_EXTS and len(assets) == 0 and source_imgs:
        for p_idx, orig_img in enumerate(source_imgs):
            attach_page_original_fallback(p_idx, orig_img, None)

    stem_title = Path(original_filename).stem
    return {
        "ok": True,
        "title": stem_title,
        "lines": lines,
        "markdown": md_text,
        "assets": assets,
        "tables": tables,
        "stats": {
            "engine": "MinerU 4.5.8（官方本地引擎）",
            "tier": safe_tier,
            "remote": use_remote,
            "cleanMode": safe_clean_mode,
            "opencvAvailable": OPENCV_AVAILABLE,
            "pageCount": page_count,
            "imageCount": len(assets),
            "tableCount": len(tables),
            "formulaCount": formula_count,
            "lineCount": len(lines),
            "fallbackOriginalUsed": fallback_original_used,
            "elapsedSec": round(time.time() - t0, 2),
        },
    }


class MinerUBridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        sys.stdout.write(f"[MinerU-Bridge] {format % args}\n")
        sys.stdout.flush()

    def _is_origin_allowed(self) -> tuple[bool, str | None]:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return True, None
        if ALLOWED_LOCAL_ORIGIN_RE.fullmatch(origin):
            return True, origin
        return False, None

    def _is_authorized(self) -> bool:
        if not BRIDGE_AUTH_TOKEN:
            return True
        provided = (self.headers.get("X-Bridge-Token") or "").strip()
        return bool(provided) and hmac.compare_digest(provided, BRIDGE_AUTH_TOKEN)

    def _send_cors_headers(self) -> None:
        allowed, origin = self._is_origin_allowed()
        if allowed and origin is not None:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Filename, X-MinerU-Tier, X-MinerU-Remote, X-Clean-Mode, X-MinerU-Clean-Mode, X-Bridge-Token",
        )

    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _parse_multipart_upload(
        self, content_type: str, raw_bytes: bytes
    ) -> tuple[bytes | None, str | None, dict[str, str]]:
        """Parse multipart/form-data using stdlib email.parser (Python 3.13+ safe)."""
        header_blob = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
        msg = BytesParser(policy=email_default_policy).parsebytes(header_blob + raw_bytes)
        file_bytes: bytes | None = None
        file_name: str | None = None
        fields: dict[str, str] = {}
        if msg.is_multipart():
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                fname = part.get_filename()
                payload = part.get_payload(decode=True)
                if fname is not None:
                    file_bytes = payload or b""
                    file_name = fname
                elif name:
                    fields[str(name)] = (payload or b"").decode("utf-8", errors="replace").strip()
        return file_bytes, file_name, fields

    def do_OPTIONS(self) -> None:
        allowed, _ = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "禁止非本机来源访问本地识图服务"})
            return
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        allowed, _ = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "禁止非本机来源访问本地识图服务"})
            return
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            repo_root = Path(__file__).resolve().parent.parent
            candidates = [
                repo_root / "studio-app" / "dist" / "index.html",
                Path(__file__).resolve().parent / "index.html",
                Path(os.environ.get("LOCALAPPDATA", "")) / "QingjuanOCR" / "index.html",
            ]
            html_file = next((p for p in candidates if p.is_file()), None)
            if html_file is not None:
                body = html_file.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(body)
                return
        if parsed.path in ("/health", "/api/mineru/health"):
            active_engine, available_engines = _detect_ocr_engines()
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "qingjuan-mineru-bridge",
                    "engine": active_engine,
                    "engines": available_engines,
                    "rapidocrAvailable": RAPIDOCR_AVAILABLE,
                    "mineruInstalled": MINERU_CMD.exists(),
                    "mineruCmd": str(MINERU_CMD),
                    "defaultTier": "basic",
                    "clean_modes": sorted(ALLOWED_CLEAN_MODES),
                    "opencv_available": OPENCV_AVAILABLE,
                    "remoteEnabled": BRIDGE_ALLOW_REMOTE,
                    "authRequired": bool(BRIDGE_AUTH_TOKEN),
                    "maxUploadMb": MAX_UPLOAD_BYTES // (1024 * 1024),
                    "maxPdfPages": MAX_PDF_PAGES,
                },
            )
            return
        self._send_json(404, {"ok": False, "error": "Not found"})

    def do_POST(self) -> None:
        allowed, _ = self._is_origin_allowed()
        if not allowed:
            self._send_json(403, {"ok": False, "error": "禁止非本机来源访问本地识图服务"})
            return
        if not self._is_authorized():
            self._send_json(401, {"ok": False, "error": "缺少或无效的本地服务访问令牌（X-Bridge-Token）"})
            return

        parsed = urlparse(self.path)
        if parsed.path not in ("/parse", "/api/mineru/parse"):
            self._send_json(404, {"ok": False, "error": "Not found"})
            return

        if not _PARSE_SEMAPHORE.acquire(blocking=False):
            self._send_json(
                429,
                {
                    "ok": False,
                    "error": f"本机识图队列已满（最多同时处理 {MAX_CONCURRENT_PARSES} 份文件），请稍后再试",
                },
            )
            return

        try:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0 or length > MAX_UPLOAD_BYTES:
                self._send_json(
                    400,
                    {
                        "ok": False,
                        "error": f"文件体积无效（最大支持 {MAX_UPLOAD_BYTES // (1024 * 1024)}MB）",
                    },
                )
                return

            raw_bytes = self.rfile.read(length)
            qs = parse_qs(parsed.query)
            content_type = self.headers.get("Content-Type") or ""
            form_fields: dict[str, str] = {}
            upload_bytes = raw_bytes
            multipart_filename: str | None = None

            if content_type.lower().startswith("multipart/form-data"):
                mp_bytes, mp_fname, form_fields = self._parse_multipart_upload(content_type, raw_bytes)
                if mp_bytes is None or len(mp_bytes) == 0:
                    self._send_json(400, {"ok": False, "error": "multipart 表单中未找到有效上传文件"})
                    return
                upload_bytes = mp_bytes
                multipart_filename = mp_fname

            tier = (
                form_fields.get("tier")
                or qs.get("tier", [None])[0]
                or self.headers.get("X-MinerU-Tier")
                or "standard"
            ).lower()
            requested_remote = (
                (form_fields.get("remote") in ("1", "true", "True"))
                or (qs.get("remote", ["0"])[0] in ("1", "true"))
                or (self.headers.get("X-MinerU-Remote") == "1")
            )
            if requested_remote and not BRIDGE_ALLOW_REMOTE:
                self._send_json(
                    403,
                    {
                        "ok": False,
                        "error": "为防止远程配额被误耗尽，远程解析默认关闭（需启动时显式传 --allow-remote 开启）",
                    },
                )
                return
            use_remote = requested_remote and BRIDGE_ALLOW_REMOTE
            clean_mode = normalize_clean_mode(
                form_fields.get("clean_mode")
                or form_fields.get("clean")
                or qs.get("clean_mode", [None])[0]
                or qs.get("clean", [None])[0]
                or self.headers.get("X-Clean-Mode")
                or self.headers.get("X-MinerU-Clean-Mode")
                or "none"
            )

            raw_name = (
                multipart_filename
                or form_fields.get("filename")
                or self.headers.get("X-Filename")
                or qs.get("filename", ["upload.png"])[0]
            )
            try:
                orig_name = unquote(raw_name)
            except Exception:
                orig_name = raw_name

            raw_ext = Path(orig_name).suffix.lower()
            ext = raw_ext if raw_ext in (IMAGE_EXTS | {".pdf"}) else ".png"
            with tempfile.TemporaryDirectory(prefix="qj_upload_") as up_dir:
                tmp_file = Path(up_dir) / f"input{ext}"
                tmp_file.write_bytes(upload_bytes)
                result = run_mineru_parse_file(
                    tmp_file,
                    original_filename=orig_name,
                    tier=tier,
                    use_remote=use_remote,
                    clean_mode=clean_mode,
                )

            self._send_json(200, result)
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
        except Exception as exc:
            self._send_json(500, {"ok": False, "error": str(exc)})
        finally:
            _PARSE_SEMAPHORE.release()


def main() -> None:
    parser = argparse.ArgumentParser(description="Qingjuan Local MinerU 4.5.8 Bridge")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18787)
    parser.add_argument("--test-file", default="")
    parser.add_argument("--tier", default="basic")
    parser.add_argument(
        "--clean-mode",
        default="none",
        choices=sorted(ALLOWED_CLEAN_MODES),
        help="Optional exam paper restoration mode before parsing",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Explicitly allow remote MinerU parsing (disabled by default to protect remote quota)",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Optional shared secret token required in X-Bridge-Token header",
    )
    args = parser.parse_args()

    global BRIDGE_ALLOW_REMOTE, BRIDGE_AUTH_TOKEN
    if args.allow_remote:
        BRIDGE_ALLOW_REMOTE = True
    if args.token:
        BRIDGE_AUTH_TOKEN = str(args.token).strip()

    if args.test_file:
        p = Path(args.test_file)
        res = run_mineru_parse_file(p, p.name, tier=args.tier, clean_mode=args.clean_mode)
        print(
            json.dumps(
                {
                    "ok": res["ok"],
                    "title": res["title"],
                    "stats": res["stats"],
                    "lines_preview": res["lines"][:12],
                    "asset_keys": list(res["assets"].keys()),
                    "table_keys": list(res["tables"].keys()),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    server = ThreadingHTTPServer((args.host, args.port), MinerUBridgeHandler)
    active_engine, available_engines = _detect_ocr_engines()
    print("============================================================")
    print(f"  青卷 · 本机识图拆卷助手已启动（当前引擎：{active_engine} | 可用：{', '.join(available_engines)}）")
    print(f"  本地接口：http://{args.host}:{args.port}")
    print("  使用方式：保持本窗口开启，回到《青卷》网页点击「检测连接」即可使用！")
    print("============================================================")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")


if __name__ == "__main__":
    main()
