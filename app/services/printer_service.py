import ctypes
import json
import logging
import os
import sys
import threading
from ctypes import wintypes
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFont

from app.config import DATA_DIR, get_turkey_now_str

logger = logging.getLogger(__name__)

PRINTER_SETTINGS_PATH = DATA_DIR / "printer_settings.json"

DEFAULT_PRINTER_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "printer_name": "",
    "store_name": "SİPARİŞ BİLGİ FİŞİ",
    "paper_width_mm": 80,
    "auto_cut": True,
    "copies": 1,
}

# 80mm thermal printer standard printable width: 72mm @ 203 DPI = 576 dots
PAPER_DOTS = {
    80: 576,
    58: 384,
}

_PRINT_LOCK = threading.Lock()


def is_windows() -> bool:
    return sys.platform.startswith("win")


# ---------------------------------------------------------------------------
# Windows Winspool (ctypes) — Zero external dependencies, 64-bit safe
# ---------------------------------------------------------------------------
if is_windows():
    _winspool = ctypes.WinDLL("winspool.drv", use_last_error=True)

    PRINTER_ENUM_LOCAL = 0x00000002
    PRINTER_ENUM_CONNECTIONS = 0x00000004

    class _DOC_INFO_1W(ctypes.Structure):
        _fields_ = [
            ("pDocName", wintypes.LPWSTR),
            ("pOutputFile", wintypes.LPWSTR),
            ("pDatatype", wintypes.LPWSTR),
        ]

    class _PRINTER_INFO_4W(ctypes.Structure):
        _fields_ = [
            ("pPrinterName", wintypes.LPWSTR),
            ("pServerName", wintypes.LPWSTR),
            ("Attributes", wintypes.DWORD),
        ]

    _winspool.OpenPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.HANDLE), ctypes.c_void_p]
    _winspool.OpenPrinterW.restype = wintypes.BOOL

    _winspool.ClosePrinter.argtypes = [wintypes.HANDLE]
    _winspool.ClosePrinter.restype = wintypes.BOOL

    _winspool.StartDocPrinterW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(_DOC_INFO_1W)]
    _winspool.StartDocPrinterW.restype = wintypes.DWORD

    _winspool.EndDocPrinter.argtypes = [wintypes.HANDLE]
    _winspool.EndDocPrinter.restype = wintypes.BOOL

    _winspool.StartPagePrinter.argtypes = [wintypes.HANDLE]
    _winspool.StartPagePrinter.restype = wintypes.BOOL

    _winspool.EndPagePrinter.argtypes = [wintypes.HANDLE]
    _winspool.EndPagePrinter.restype = wintypes.BOOL

    _winspool.WritePrinter.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _winspool.WritePrinter.restype = wintypes.BOOL

    _winspool.EnumPrintersW.argtypes = [
        wintypes.DWORD,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _winspool.EnumPrintersW.restype = wintypes.BOOL

    _winspool.GetDefaultPrinterW.argtypes = [wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    _winspool.GetDefaultPrinterW.restype = wintypes.BOOL


def list_printers() -> List[str]:
    """Windows üzerinde kurulu yerel ve ağ yazıcılarının adlarını döndürür."""
    if not is_windows():
        return []
    try:
        flags = PRINTER_ENUM_LOCAL | PRINTER_ENUM_CONNECTIONS
        needed = wintypes.DWORD(0)
        returned = wintypes.DWORD(0)
        _winspool.EnumPrintersW(flags, None, 4, None, 0, ctypes.byref(needed), ctypes.byref(returned))
        if needed.value == 0:
            return []
        buf = ctypes.create_string_buffer(needed.value)
        ok = _winspool.EnumPrintersW(flags, None, 4, buf, needed.value, ctypes.byref(needed), ctypes.byref(returned))
        if not ok or returned.value == 0:
            return []
        arr_type = _PRINTER_INFO_4W * returned.value
        arr = ctypes.cast(buf, ctypes.POINTER(arr_type)).contents
        names = [arr[i].pPrinterName for i in range(returned.value) if arr[i].pPrinterName]
        # Remove duplicates while preserving order
        seen = set()
        unique_names: List[str] = []
        for n in names:
            if n not in seen:
                seen.add(n)
                unique_names.append(n)
        return unique_names
    except Exception as exc:
        logger.warning("Yazıcı listesi alınamadı: %s", exc)
        return []


def get_default_printer() -> Optional[str]:
    """Windows varsayılan yazıcı adını döndürür."""
    if not is_windows():
        return None
    try:
        size = wintypes.DWORD(0)
        _winspool.GetDefaultPrinterW(None, ctypes.byref(size))
        if size.value == 0:
            return None
        buf = ctypes.create_unicode_buffer(size.value)
        if _winspool.GetDefaultPrinterW(buf, ctypes.byref(size)):
            return buf.value or None
    except Exception as exc:
        logger.warning("Varsayılan yazıcı alınamadı: %s", exc)
    return None


def detect_thermal_printer(printers: Optional[List[str]] = None) -> Optional[str]:
    """Kurulu yazıcılar arasından 80mm termal POS yazıcıyı (örn. POS-80) otomatik tespit eder."""
    printer_list = printers if printers is not None else list_printers()
    if not printer_list:
        return get_default_printer()

    keywords = ("pos-80", "pos80", "xp-80", "80mm", "thermal", "receipt", "pos-", "tm-t", "fis", "fiş")
    matches: List[Tuple[int, int, str]] = []
    for name in printer_list:
        low = name.lower()
        for prio, kw in enumerate(keywords):
            if kw in low:
                # Prefer non-copy names (shorter, without 'copy' / 'kopya')
                is_copy = 1 if ("copy" in low or "kopya" in low) else 0
                matches.append((prio, is_copy, len(name), name))
                break

    if matches:
        matches.sort(key=lambda x: (x[0], x[1], x[2]))
        return matches[0][3]

    return get_default_printer() or printer_list[0]


# ---------------------------------------------------------------------------
# Persistent Settings
# ---------------------------------------------------------------------------
def load_printer_settings() -> Dict[str, Any]:
    settings = dict(DEFAULT_PRINTER_SETTINGS)
    try:
        if PRINTER_SETTINGS_PATH.exists():
            with open(PRINTER_SETTINGS_PATH, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                settings.update(saved)
    except Exception as exc:
        logger.warning("Yazıcı ayarları okunamadı: %s", exc)
    return settings


def save_printer_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    settings = load_printer_settings()
    for key in DEFAULT_PRINTER_SETTINGS:
        if key in updates:
            settings[key] = updates[key]

    settings["enabled"] = bool(settings.get("enabled", True))
    settings["auto_cut"] = bool(settings.get("auto_cut", True))
    settings["printer_name"] = str(settings.get("printer_name") or "").strip()
    settings["store_name"] = str(settings.get("store_name") or "SİPARİŞ BİLGİ FİŞİ").strip() or "SİPARİŞ BİLGİ FİŞİ"
    try:
        pw = int(settings.get("paper_width_mm", 80))
        settings["paper_width_mm"] = pw if pw in PAPER_DOTS else 80
    except (TypeError, ValueError):
        settings["paper_width_mm"] = 80
    try:
        copies = int(settings.get("copies", 1))
        settings["copies"] = max(1, min(copies, 3))
    except (TypeError, ValueError):
        settings["copies"] = 1

    try:
        PRINTER_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(PRINTER_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("Yazıcı ayarları kaydedilemedi: %s", exc)
    return settings


def resolve_printer_name(settings: Optional[Dict[str, Any]] = None) -> Optional[str]:
    cfg = settings if settings is not None else load_printer_settings()
    printers = list_printers()
    configured = str(cfg.get("printer_name") or "").strip()
    if configured:
        if configured in printers or not printers:
            return configured
        # Case-insensitive fallback match
        for p in printers:
            if p.lower() == configured.lower():
                return p
    return detect_thermal_printer(printers)


# ---------------------------------------------------------------------------
# Receipt Layout Renderer (80mm / 576 dots) using Pillow
# ---------------------------------------------------------------------------
def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    windir = os.environ.get("WINDIR", r"C:\Windows")
    font_dir = Path(windir) / "Fonts"
    candidates = (
        ["segoeuib.ttf", "arialbd.ttf", "tahomabd.ttf", "DejaVuSans-Bold.ttf"]
        if bold
        else ["segoeui.ttf", "arial.ttf", "tahoma.ttf", "DejaVuSans.ttf"]
    )
    for fname in candidates:
        fpath = font_dir / fname
        if fpath.exists():
            try:
                return ImageFont.truetype(str(fpath), size)
            except Exception:
                continue
        try:
            return ImageFont.truetype(fname, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _fmt_money(value: float) -> str:
    return f"{float(value):,.2f} ₺".replace(",", "X").replace(".", ",").replace("X", ".")


def _fmt_qty(qty: float) -> str:
    val = float(qty)
    if val.is_integer():
        return str(int(val))
    return f"{val:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _fmt_datetime(raw: Optional[str]) -> str:
    if not raw:
        raw = get_turkey_now_str()
    s = str(raw).strip().replace("T", " ")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%d.%m.%Y %H:%M")
        except ValueError:
            continue
    return s[:16]


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> List[str]:
    words = str(text or "").split()
    if not words:
        return [""]
    lines: List[str] = []
    current = words[0]
    for word in words[1:]:
        test = f"{current} {word}"
        bbox = draw.textbbox((0, 0), test, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            current = test
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _is_veresiye_sale(sale_data: Dict[str, Any]) -> bool:
    if sale_data.get("is_veresiye"):
        return True
    pm = str(sale_data.get("payment_method") or "").strip().lower()
    if pm == "veresiye":
        return True
    for field in ("channel", "note", "customer_name"):
        val = str(sale_data.get(field) or "")
        norm = val.replace("İ", "i").replace("I", "ı").lower()
        if "veresiye" in norm:
            return True
    return False


def _channel_label(channel: Optional[str], is_veresiye: bool = False, payment_method: Optional[str] = None) -> str:
    ch = str(channel or "magaza").strip().lower()
    pm = str(payment_method or "").strip().lower()
    if ch == "internet":
        return "İNTERNET SATIŞI"
    if is_veresiye or pm == "veresiye":
        return "MAĞAZA - VERESİYE SATIŞ"
    if pm in ("kart", "pos"):
        return "MAĞAZA SATIŞI (POS / KART)"
    if pm == "karma":
        return "MAĞAZA SATIŞI (KARMA ÖDEME)"
    return "MAĞAZA SATIŞI (NAKİT)" if pm == "nakit" else "MAĞAZA SATIŞI"


def render_receipt_image(
    sale_data: Dict[str, Any],
    store_name: str = "SİPARİŞ BİLGİ FİŞİ",
    paper_width_mm: int = 80,
) -> Image.Image:
    """80mm (veya 58mm) termal yazıcı için kompakt sipariş bilgi fişi görseli üretir."""
    width = PAPER_DOTS.get(paper_width_mm, 576)
    scale = width / 576.0
    pad_x = int(12 * scale)
    content_w = width - (pad_x * 2)

    f_veresiye = _load_font(max(34, int(56 * scale)), bold=True)
    f_title = _load_font(max(18, int(28 * scale)), bold=True)
    f_badge = _load_font(max(16, int(23 * scale)), bold=True)
    f_meta_b = _load_font(max(14, int(20 * scale)), bold=True)
    f_meta = _load_font(max(14, int(20 * scale)), bold=False)
    f_item_name = _load_font(max(15, int(21 * scale)), bold=True)
    f_item_detail = _load_font(max(14, int(19 * scale)), bold=False)
    f_item_price = _load_font(max(14, int(20 * scale)), bold=True)
    f_total_lbl = _load_font(max(18, int(26 * scale)), bold=True)
    f_footer = _load_font(max(13, int(18 * scale)), bold=False)

    # First pass: measure height on a scratch canvas
    scratch = Image.new("L", (width, 64), 255)
    m_draw = ImageDraw.Draw(scratch)

    def _text_size(txt: str, font) -> Tuple[int, int]:
        bbox = m_draw.textbbox((0, 0), txt, font=font)
        return (bbox[2] - bbox[0], bbox[3] - bbox[1])

    is_veresiye = _is_veresiye_sale(sale_data)
    sale_id = sale_data.get("sale_id") or sale_data.get("id")
    sold_at = _fmt_datetime(sale_data.get("sold_at"))
    channel_text = _channel_label(
        sale_data.get("channel"),
        is_veresiye=is_veresiye,
        payment_method=sale_data.get("payment_method"),
    )
    customer_name = str(sale_data.get("customer_name") or "").strip()
    raw_note = str(sale_data.get("note") or "").strip()
    generic_notes = {"mobil satış", "mobil pos satış", "mobil/pc satış", "mağaza satışı", "internet satışı", "veresiye", ""}
    note_text = "" if raw_note.replace("İ", "i").replace("I", "ı").lower() in generic_notes else raw_note
    if note_text and customer_name and note_text.lower() == customer_name.lower():
        note_text = ""

    items = sale_data.get("items") or []
    calc_total = 0.0
    total_qty = 0.0
    normalized_items: List[Dict[str, Any]] = []
    for it in items:
        qty = float(it.get("quantity", 1) or 1)
        unit_price = float(it.get("unit_price", 0) or 0)
        subtotal = float(it.get("subtotal", round(qty * unit_price, 2)) or 0)
        unit = str(it.get("unit") or "adet").strip() or "adet"
        name = str(it.get("product_name") or "Ürün").strip() or "Ürün"
        calc_total += subtotal
        total_qty += qty
        normalized_items.append({
            "product_name": name,
            "quantity": qty,
            "unit_price": unit_price,
            "subtotal": subtotal,
            "unit": unit,
        })

    total_amount = float(sale_data.get("total_amount") if sale_data.get("total_amount") is not None else calc_total)

    # Build drawing commands so measurement & rendering stay 100% in sync
    commands: List[Tuple[str, Any]] = []
    y = 10

    # HUGE VERESİYE BANNER if credit/veresiye sale
    if is_veresiye:
        v_txt = "VERESİYE"
        vw, vh = _text_size(v_txt, f_veresiye)
        v_box_h = vh + 26
        commands.append(("rect", (pad_x, y, width - pad_x, y + v_box_h, 0)))
        commands.append(("text", ((width - vw) // 2, y + 10, v_txt, f_veresiye, 255)))
        y += v_box_h + 12

    # Title
    for line in _wrap_text(m_draw, store_name.upper(), f_title, content_w):
        tw, th = _text_size(line, f_title)
        commands.append(("text", ((width - tw) // 2, y, line, f_title, 0)))
        y += th + 8

    # Channel badge (black banner with white bold text)
    y += 2
    bw, bh = _text_size(channel_text, f_badge)
    badge_h = bh + 14
    commands.append(("rect", (pad_x, y, width - pad_x, y + badge_h, 0)))
    commands.append(("text", ((width - bw) // 2, y + 6, channel_text, f_badge, 255)))
    y += badge_h + 10

    # Receipt No & Date/Time
    left_meta = f"Fiş No: #{sale_id}" if sale_id else "Sipariş Fişi"
    rw, rh = _text_size(sold_at, f_meta)
    _, lh = _text_size(left_meta, f_meta_b)
    commands.append(("text", (pad_x, y, left_meta, f_meta_b, 0)))
    commands.append(("text", (width - pad_x - rw, y, sold_at, f_meta, 0)))
    y += max(lh, rh) + 6

    # Customer Name
    if customer_name:
        for line in _wrap_text(m_draw, f"Müşteri: {customer_name}", f_meta_b, content_w):
            _, h = _text_size(line, f_meta_b)
            commands.append(("text", (pad_x, y, line, f_meta_b, 0)))
            y += h + 5

    # Note / Platform
    if note_text:
        for line in _wrap_text(m_draw, f"Not: {note_text}", f_meta, content_w):
            _, h = _text_size(line, f_meta)
            commands.append(("text", (pad_x, y, line, f_meta, 0)))
            y += h + 5

    # Divider
    y += 4
    commands.append(("line", (pad_x, y, width - pad_x, y, 2)))
    y += 8

    # Table Header
    hdr_r = "TUTAR"
    hrw, hrh = _text_size(hdr_r, f_meta_b)
    _, hlh = _text_size("ÜRÜN", f_meta_b)
    commands.append(("text", (pad_x, y, "ÜRÜN", f_meta_b, 0)))
    commands.append(("text", (width - pad_x - hrw, y, hdr_r, f_meta_b, 0)))
    y += max(hlh, hrh) + 6
    commands.append(("dashed", (pad_x, y, width - pad_x, y)))
    y += 8

    # Product Items
    for it in normalized_items:
        for line in _wrap_text(m_draw, it["product_name"], f_item_name, content_w):
            _, h = _text_size(line, f_item_name)
            commands.append(("text", (pad_x, y, line, f_item_name, 0)))
            y += h + 3

        detail_left = f"  {_fmt_qty(it['quantity'])} {it['unit']} x {_fmt_money(it['unit_price'])}"
        detail_right = _fmt_money(it["subtotal"])
        drw, drh = _text_size(detail_right, f_item_price)
        _, dlh = _text_size(detail_left, f_item_detail)
        commands.append(("text", (pad_x, y, detail_left, f_item_detail, 0)))
        commands.append(("text", (width - pad_x - drw, y, detail_right, f_item_price, 0)))
        y += max(dlh, drh) + 8

    # Divider before totals
    commands.append(("line", (pad_x, y, width - pad_x, y, 2)))
    y += 8

    # Total item count
    qty_lbl = f"Toplam Kalem: {len(normalized_items)}  ({ _fmt_qty(total_qty) } birim)"
    _, qh = _text_size(qty_lbl, f_meta)
    commands.append(("text", (pad_x, y, qty_lbl, f_meta, 0)))
    y += qh + 6

    # If custom total override / discount was applied
    if normalized_items and abs(calc_total - total_amount) >= 0.01:
        sub_l = "Ara Toplam:"
        sub_r = _fmt_money(calc_total)
        srw, srh = _text_size(sub_r, f_meta)
        commands.append(("text", (pad_x, y, sub_l, f_meta, 0)))
        commands.append(("text", (width - pad_x - srw, y, sub_r, f_meta, 0)))
        y += srh + 4

        diff = total_amount - calc_total
        diff_l = "İndirim:" if diff < 0 else "Fark:"
        diff_r = _fmt_money(diff)
        drw, drh = _text_size(diff_r, f_meta)
        commands.append(("text", (pad_x, y, diff_l, f_meta, 0)))
        commands.append(("text", (width - pad_x - drw, y, diff_r, f_meta, 0)))
        y += drh + 6

    # Grand Total
    gt_l = "GENEL TOPLAM"
    gt_r = _fmt_money(total_amount)
    grw, grh = _text_size(gt_r, f_total_lbl)
    _, glh = _text_size(gt_l, f_total_lbl)
    commands.append(("text", (pad_x, y, gt_l, f_total_lbl, 0)))
    commands.append(("text", (width - pad_x - grw, y, gt_r, f_total_lbl, 0)))
    y += max(glh, grh) + 10

    commands.append(("dashed", (pad_x, y, width - pad_x, y)))
    y += 8

    # Compact footer
    footer_txt = "Bilgi fişidir, mali değeri yoktur."
    fw, fh = _text_size(footer_txt, f_footer)
    commands.append(("text", ((width - fw) // 2, y, footer_txt, f_footer, 0)))
    y += fh + 16

    # Second pass: draw final image
    img = Image.new("L", (width, y), 255)
    draw = ImageDraw.Draw(img)
    for kind, args in commands:
        if kind == "text":
            tx, ty, txt, font, fill = args
            draw.text((tx, ty), txt, font=font, fill=fill)
        elif kind == "rect":
            x0, y0, x1, y1, fill = args
            draw.rectangle([x0, y0, x1, y1], fill=fill)
        elif kind == "line":
            x0, y0, x1, y1, lw = args
            draw.line([x0, y0, x1, y1], fill=0, width=lw)
        elif kind == "dashed":
            x0, y0, x1, y1 = args
            cx = x0
            while cx < x1:
                draw.line([cx, y0, min(cx + 8, x1), y1], fill=0, width=1)
                cx += 14

    return img


def image_to_escpos_bytes(img: Image.Image, auto_cut: bool = True) -> bytes:
    """Grayscale Pillow görselini ESC/POS GS v 0 raster bayt dizisine dönüştürür."""
    # Ensure width is divisible by 8
    w, h = img.size
    if w % 8 != 0:
        new_w = ((w + 7) // 8) * 8
        padded = Image.new("L", (new_w, h), 255)
        padded.paste(img, (0, 0))
        img = padded
        w = new_w

    # Crisp 1-bit threshold (no Floyd-Steinberg dithering artifacts)
    # In ESC/POS GS v 0: bit 1 = black dot, bit 0 = white
    bw_bytes_per_row = w // 8
    gray = img.convert("L")
    pixels = gray.tobytes()

    # Pack pixels into monochrome bitmap (1 = black)
    raster_rows = bytearray()
    for row_idx in range(h):
        row_offset = row_idx * w
        for byte_idx in range(bw_bytes_per_row):
            b = 0
            px_base = row_offset + byte_idx * 8
            for bit in range(8):
                if pixels[px_base + bit] < 160:
                    b |= (1 << (7 - bit))
            raster_rows.append(b)

    out = bytearray()
    out.extend(b"\x1b\x40")        # ESC @ — Initialize printer
    out.extend(b"\x1b\x61\x01")    # ESC a 1 — Center align

    # Send in 200-row bands to stay well within any 80mm printer's receive buffer
    band_height = 200
    xL = bw_bytes_per_row & 0xFF
    xH = (bw_bytes_per_row >> 8) & 0xFF
    for start_y in range(0, h, band_height):
        slice_h = min(band_height, h - start_y)
        yL = slice_h & 0xFF
        yH = (slice_h >> 8) & 0xFF
        out.extend(b"\x1d\x76\x30\x00")
        out.extend(bytes([xL, xH, yL, yH]))
        start_byte = start_y * bw_bytes_per_row
        end_byte = (start_y + slice_h) * bw_bytes_per_row
        out.extend(raster_rows[start_byte:end_byte])

    out.extend(b"\x1b\x64\x04")    # ESC d 4 — Feed 4 lines past cutter
    if auto_cut:
        out.extend(b"\x1d\x56\x42\x03")  # GS V 66 3 — Feed & partial cut

    return bytes(out)


def send_raw_to_printer(printer_name: str, data: bytes, doc_name: str = "Siparis Bilgi Fisi") -> Tuple[bool, str]:
    """Windows Spooler (RAW) üzerinden doğrudan termal yazıcıya ESC/POS baytlarını gönderir."""
    if not is_windows():
        return False, "Yazıcı desteği yalnızca Windows ortamında aktiftir."
    if not printer_name:
        return False, "Yazıcı bulunamadı."

    h_printer = wintypes.HANDLE()
    if not _winspool.OpenPrinterW(printer_name, ctypes.byref(h_printer), None):
        err = ctypes.get_last_error()
        return False, f"Yazıcı açılamadı ({printer_name}, hata={err})"

    try:
        doc_info = _DOC_INFO_1W()
        doc_info.pDocName = doc_name
        doc_info.pOutputFile = None
        doc_info.pDatatype = "RAW"

        job_id = _winspool.StartDocPrinterW(h_printer, 1, ctypes.byref(doc_info))
        if job_id == 0:
            err = ctypes.get_last_error()
            return False, f"Yazdırma işi başlatılamadı (hata={err})"

        try:
            if not _winspool.StartPagePrinter(h_printer):
                err = ctypes.get_last_error()
                return False, f"Yazdırma sayfası başlatılamadı (hata={err})"
            try:
                written = wintypes.DWORD(0)
                buf = ctypes.create_string_buffer(data, len(data))
                if not _winspool.WritePrinter(h_printer, buf, len(data), ctypes.byref(written)):
                    err = ctypes.get_last_error()
                    return False, f"Yazıcıya veri yazılamadı (hata={err})"
            finally:
                _winspool.EndPagePrinter(h_printer)
        finally:
            _winspool.EndDocPrinter(h_printer)

        return True, f"Fiş '{printer_name}' yazıcısına gönderildi."
    finally:
        _winspool.ClosePrinter(h_printer)


# ---------------------------------------------------------------------------
# High-Level Print API
# ---------------------------------------------------------------------------
def print_sale_receipt(
    sale_data: Dict[str, Any],
    force: bool = False,
    printer_override: Optional[str] = None,
) -> Tuple[bool, str]:
    """Satış bilgisi sözlüğünü 80mm sipariş bilgi fişi olarak yazdırır."""
    if not is_windows():
        return False, "Yazıcı yalnızca yerel Windows bilgisayarda çalışır."

    settings = load_printer_settings()
    if not force and not settings.get("enabled", True):
        return False, "Otomatik fiş yazdırma ayarı kapalı."

    printer_name = (printer_override or "").strip() or resolve_printer_name(settings)
    if not printer_name:
        return False, "Bağlı 80mm yazıcı bulunamadı."

    try:
        img = render_receipt_image(
            sale_data=sale_data,
            store_name=settings.get("store_name", "SİPARİŞ BİLGİ FİŞİ"),
            paper_width_mm=int(settings.get("paper_width_mm", 80)),
        )
        escpos_data = image_to_escpos_bytes(img, auto_cut=bool(settings.get("auto_cut", True)))
    except Exception as exc:
        logger.error("Fiş görseli oluşturulurken hata: %s", exc, exc_info=True)
        return False, f"Fiş oluşturulamadı: {exc}"

    copies = 1 if force else max(1, min(int(settings.get("copies", 1)), 3))
    with _PRINT_LOCK:
        last_ok, last_msg = False, ""
        for _ in range(copies):
            last_ok, last_msg = send_raw_to_printer(printer_name, escpos_data)
            if not last_ok:
                logger.warning("Fiş yazdırma hatası (%s): %s", printer_name, last_msg)
                return False, last_msg
    logger.info("80mm fiş yazdırıldı -> %s (Fiş #%s)", printer_name, sale_data.get("sale_id") or sale_data.get("id"))
    return True, last_msg


def _is_test_environment() -> bool:
    if os.getenv("DISABLE_AUTO_PRINT", "").strip().lower() in ("1", "true", "yes"):
        return True
    return ("unittest" in sys.modules) or ("pytest" in sys.modules)


def print_sale_receipt_async(sale_data: Dict[str, Any], force: bool = False) -> None:
    """Satış akışını bloke etmeden arka planda 80mm sipariş bilgi fişi yazdırır."""
    if not is_windows():
        return
    if not force:
        if _is_test_environment():
            return
        settings = load_printer_settings()
        if not settings.get("enabled", True):
            return

    def _worker() -> None:
        try:
            print_sale_receipt(sale_data, force=force)
        except Exception as exc:
            logger.warning("Arka plan fiş yazdırma uyarısı: %s", exc)

    threading.Thread(target=_worker, daemon=True, name="ReceiptPrinterThread").start()


def print_test_receipt(
    printer_name: Optional[str] = None,
    store_name: Optional[str] = None,
    auto_cut: Optional[bool] = None,
) -> Tuple[bool, str]:
    """80mm yazıcı bağlantısını doğrulamak için örnek bir sipariş bilgi fişi yazdırır."""
    if not is_windows():
        return False, "Yazıcı yalnızca yerel Windows bilgisayarda çalışır."

    settings = load_printer_settings()
    target_printer = (printer_name or "").strip() or resolve_printer_name(settings)
    if not target_printer:
        return False, "Bağlı yazıcı bulunamadı."

    title = (store_name or "").strip() or settings.get("store_name", "SİPARİŞ BİLGİ FİŞİ")
    cut = settings.get("auto_cut", True) if auto_cut is None else bool(auto_cut)

    sample_sale = {
        "sale_id": "TEST",
        "sold_at": get_turkey_now_str(),
        "channel": "magaza",
        "customer_name": "Test Müşterisi",
        "note": "80mm Yazıcı Bağlantı Testi",
        "total_amount": 350.0,
        "items": [
            {"product_name": "Örnek Ürün (15 kg)", "quantity": 1, "unit": "adet", "unit_price": 250.0, "subtotal": 250.0},
            {"product_name": "Örnek Ek Ürün", "quantity": 2, "unit": "adet", "unit_price": 50.0, "subtotal": 100.0},
        ],
    }

    try:
        img = render_receipt_image(
            sale_data=sample_sale,
            store_name=title,
            paper_width_mm=int(settings.get("paper_width_mm", 80)),
        )
        escpos_data = image_to_escpos_bytes(img, auto_cut=cut)
    except Exception as exc:
        return False, f"Test fişi oluşturulamadı: {exc}"

    with _PRINT_LOCK:
        return send_raw_to_printer(target_printer, escpos_data, doc_name="Test Siparis Fisi")
