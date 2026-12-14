"""Günlük sıralı fiş numarası üretimi (GGAA01 biçimi — örn. 14 Aralık 1. fiş: 141201).

Kurallar:
- `sales.id` (tamsayı birincil anahtar) ve Firestore doküman kimliği (`u{uid}_s{id}`)
  geriye dönük uyumluluk için korunur.
- Kullanıcıya gösterilen ve 80mm fişe basılan numara `receipt_no` alanında tutulur:
  `DDMM` + gün içi 2+ haneli sıra (`01`, `02`, ..., `99`, `100`, ...).
- İptal edilen fişlerin numaraları o gün içinde yeniden kullanılmaz.
"""

from __future__ import annotations

import re
from typing import Optional

from app.config import get_turkey_now_str

_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def extract_iso_day(sold_at: Optional[str]) -> str:
    """Satış tarihinden YYYY-MM-DD gün anahtarını güvenli şekilde çıkarır."""
    raw = str(sold_at or "").strip().replace("T", " ")
    m = _ISO_DATE_RE.match(raw)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return get_turkey_now_str("%Y-%m-%d")


def format_receipt_prefix(sold_at: Optional[str] = None) -> str:
    """Verilen satış tarihi için GGAA (DDMM) önekini döndürür (örn. 2026-12-14 -> '1412')."""
    iso_day = extract_iso_day(sold_at)
    # iso_day = YYYY-MM-DD
    return f"{iso_day[8:10]}{iso_day[5:7]}"


def format_receipt_no(sold_at: Optional[str], seq: int) -> str:
    """Gün öneki + en az 2 haneli sıfır dolgulu sıra numarası üretir (örn. 141201, 141210, 1412100)."""
    safe_seq = max(1, int(seq))
    return f"{format_receipt_prefix(sold_at)}{safe_seq:02d}"


def allocate_receipt_no(conn, user_id: Optional[int], sold_at: Optional[str] = None) -> str:
    """Verilen kullanıcı ve satış günü için bir sonraki çakışmasız fiş numarasını üretir.
    Aynı SQLite işlemi (transaction) içinde `INSERT INTO sales` hemen öncesinde çağrılmalıdır.
    İptal edilmiş satışlar da hesaba katılır, böylece bir gün içinde aynı fiş numarası asla tekrar etmez.
    """
    uid = int(user_id) if user_id is not None else 1
    iso_day = extract_iso_day(sold_at)
    prefix = f"{iso_day[8:10]}{iso_day[5:7]}"

    rows = conn.execute(
        """
        SELECT receipt_no
        FROM sales
        WHERE (user_id = ? OR user_id IS NULL)
          AND substr(replace(COALESCE(sold_at, ''), 'T', ' '), 1, 10) = ?
        """,
        (uid, iso_day),
    ).fetchall()

    used: set[str] = set()
    max_seq = 0
    for r in rows:
        rno = str(r["receipt_no"] or "").strip()
        if not rno:
            continue
        used.add(rno)
        if rno.startswith(prefix):
            tail = rno[len(prefix):]
            if tail.isdigit():
                val = int(tail)
                if val > max_seq:
                    max_seq = val

    # Daha önce receipt_no atanmamış eski satırlar varsa onların sayısını da dikkate al
    next_seq = max(max_seq, len(rows)) + 1
    candidate = f"{prefix}{next_seq:02d}"
    while candidate in used:
        next_seq += 1
        candidate = f"{prefix}{next_seq:02d}"
    return candidate


def backfill_missing_receipt_numbers(conn) -> int:
    """`receipt_no` alanı boş olan mevcut satışlara, satış günü ve zaman sırasına göre
    deterministik `GGAA01` biçiminde fiş numarası atar. Mevcut dolu `receipt_no` değerlerine dokunmaz.
    """
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(sales)").fetchall()]
    if "receipt_no" not in cols:
        return 0

    missing_groups = conn.execute(
        """
        SELECT DISTINCT
            COALESCE(user_id, 1) AS uid,
            substr(replace(COALESCE(sold_at, ''), 'T', ' '), 1, 10) AS iso_day
        FROM sales
        WHERE receipt_no IS NULL OR TRIM(receipt_no) = ''
        """
    ).fetchall()

    updated = 0
    for grp in missing_groups:
        uid = int(grp["uid"])
        iso_day = str(grp["iso_day"] or "").strip()
        if not _ISO_DATE_RE.match(iso_day):
            iso_day_resolved = get_turkey_now_str("%Y-%m-%d")
        else:
            iso_day_resolved = iso_day
        prefix = f"{iso_day_resolved[8:10]}{iso_day_resolved[5:7]}"

        day_rows = conn.execute(
            """
            SELECT id, receipt_no
            FROM sales
            WHERE COALESCE(user_id, 1) = ?
              AND substr(replace(COALESCE(sold_at, ''), 'T', ' '), 1, 10) = ?
            ORDER BY replace(COALESCE(sold_at, ''), 'T', ' ') ASC, id ASC
            """,
            (uid, iso_day),
        ).fetchall()

        used: set[str] = set()
        for r in day_rows:
            existing = str(r["receipt_no"] or "").strip()
            if existing:
                used.add(existing)

        seq = 1
        for r in day_rows:
            existing = str(r["receipt_no"] or "").strip()
            if existing:
                continue
            candidate = f"{prefix}{seq:02d}"
            while candidate in used:
                seq += 1
                candidate = f"{prefix}{seq:02d}"
            used.add(candidate)
            conn.execute("UPDATE sales SET receipt_no = ? WHERE id = ?", (candidate, r["id"]))
            updated += 1
            seq += 1

    return updated
