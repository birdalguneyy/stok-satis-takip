"""Yumurta paket adedi eşleştirme ve koli hesabı (1 koli = 30 adet)."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Optional, Tuple

EGGS_PER_KOLI = 30

_NAME_PACK_PATTERNS = (
    (re.compile(r"\b20\s*['’]?\s*li\b|\b20\s*adet\b", re.I), 20),
    (re.compile(r"\b30\s*['’]?\s*lu\b|\b30\s*adet\b|\b30lu\b", re.I), 30),
    (re.compile(r"\b15\s*['’]?\s*li\b|\b15\s*adet\b|\b15li\b", re.I), 15),
    (re.compile(r"\b10\s*['’]?\s*lu\b|\b10\s*adet\b|\b10lu\b", re.I), 10),
    (re.compile(r"\b6\s*['’]?\s*l[ıi]\b|\b6\s*adet\b", re.I), 6),
    (re.compile(r"\btek\b|\b1\s*adet\b", re.I), 1),
)


def money_kurus(value: Any) -> int:
    try:
        return int((Decimal(str(value or 0)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (TypeError, ValueError, InvalidOperation, OverflowError):
        return 0


def kurus_to_tl(kurus: int) -> float:
    return round(int(kurus or 0) / 100.0, 2)


def looks_like_egg(name: str = "", category_name: str = "", is_egg_product: Any = None) -> bool:
    if is_egg_product is not None:
        try:
            if int(is_egg_product) == 1:
                return True
            if int(is_egg_product) == 0:
                return False
        except (TypeError, ValueError):
            pass
    cat = (category_name or "").strip().lower()
    if "yumurta" in cat:
        return True
    nm = (name or "").strip().lower()
    return "yumurta" in nm or "egg" in nm


def infer_egg_pack_count(
    *,
    name: str = "",
    category_name: str = "",
    is_egg_product: Any = None,
    egg_pack_count: Any = None,
    snapshot_pack: Any = None,
    unit: str = "adet",
) -> Tuple[bool, Optional[int], str]:
    """(is_egg, pack_count or None, source) — kaynak: product | snapshot | name | category | unknown."""
    if snapshot_pack not in (None, ""):
        try:
            pack = int(snapshot_pack)
            if pack > 0:
                return True, pack, "snapshot"
        except (TypeError, ValueError):
            pass
    if egg_pack_count not in (None, ""):
        try:
            pack = int(egg_pack_count)
            if pack > 0:
                return True, pack, "product"
        except (TypeError, ValueError):
            pass
    is_egg = looks_like_egg(name, category_name, is_egg_product)
    if not is_egg:
        return False, None, "none"
    nm = name or ""
    for pattern, pack in _NAME_PACK_PATTERNS:
        if pattern.search(nm):
            return True, pack, "name"
    if re.search(r"\bkoli\b", nm, re.I) or (unit or "").lower() in ("koli", "koliye"):
        return True, EGGS_PER_KOLI, "unit"
    if re.search(r"\b(adet|tane)\b", nm, re.I):
        return True, 1, "name"
    return True, None, "unknown"


def format_koli_parts(total_pieces: float) -> Dict[str, Any]:
    pieces = max(0.0, float(total_pieces or 0.0))
    koli = pieces / EGGS_PER_KOLI
    full = int(pieces // EGGS_PER_KOLI)
    remainder = int(round(pieces - full * EGGS_PER_KOLI))
    if remainder >= EGGS_PER_KOLI:
        full += remainder // EGGS_PER_KOLI
        remainder = remainder % EGGS_PER_KOLI
    return {
        "pieces": round(pieces, 3),
        "koli": round(koli, 4),
        "koli_display": f"{koli:.2f}".replace(".", ","),
        "full_koli": full,
        "remainder_pieces": remainder,
        "parts_label": f"{full} tam koli + {remainder} adet",
    }
