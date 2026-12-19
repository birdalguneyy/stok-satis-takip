from pathlib import Path

from app.database.connection import Database
from app.database.seed_data import seed_demo_products

SCHEMA_VERSION = 10

DEFAULT_CATEGORIES = ("Genel", "Gıda", "İçecek", "Temizlik", "Elektronik")


def _ensure_column(conn, table: str, column: str, definition: str) -> None:
    cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        except Exception:
            pass


def _ensure_security_infrastructure(conn) -> None:
    """Mevcut verileri bozmadan güvenlik, iptal, kasa/tahsilat ve değişmez audit log şemasını garanti eder."""
    # 1. users.role (mevcut tüm kullanıcılar varsayılan 'patron' olur)
    _ensure_column(conn, "users", "role", "TEXT NOT NULL DEFAULT 'patron'")

    # 2. Finansal tablolara soft-cancel kolonları
    cancel_cols = [
        ("status", "TEXT NOT NULL DEFAULT 'active'"),
        ("cancelled_at", "TEXT"),
        ("cancelled_by", "TEXT"),
        ("cancelled_by_role", "TEXT"),
        ("cancel_reason", "TEXT"),
        ("cancel_note", "TEXT"),
    ]
    creator_cols = [
        ("created_by", "TEXT"),
        ("created_by_role", "TEXT"),
    ]

    for tbl in ("sales", "expenses"):
        for col, col_def in cancel_cols + creator_cols:
            _ensure_column(conn, tbl, col, col_def)
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_status ON {tbl}(status)")
        except Exception:
            pass

    for tbl in ("farm_egg_sales", "farm_feed_purchases"):
        for col, col_def in cancel_cols:
            _ensure_column(conn, tbl, col, col_def)
        try:
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_status ON {tbl}(status)")
        except Exception:
            pass

    # 3. Günlük Kasa Açılış / Kapanış tablosu (cash_days)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cash_days (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id         INTEGER REFERENCES users(id),
            business_date   TEXT NOT NULL,
            opening_amount  REAL NOT NULL DEFAULT 0 CHECK (opening_amount >= 0),
            opened_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            opened_by       TEXT NOT NULL,
            opened_by_role  TEXT NOT NULL DEFAULT 'patron',
            opening_note    TEXT,
            status          TEXT NOT NULL DEFAULT 'open',
            closed_at       TEXT,
            closed_by       TEXT,
            closing_amount  REAL,
            UNIQUE(user_id, business_date)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cash_days_user_date ON cash_days(user_id, business_date)")

    # Mevcut sales ve expenses tablolarına payment_method, cash_days tablosuna mutabakat kolonları ekle
    _ensure_column(conn, "sales", "payment_method", "TEXT NOT NULL DEFAULT 'nakit'")
    _ensure_column(conn, "sales", "customer_id", "INTEGER")
    _ensure_column(conn, "sales", "crm_customer_id", "INTEGER")
    _ensure_column(conn, "sales", "customer_phone", "TEXT")
    _ensure_column(conn, "sales", "paid_cash_amount", "REAL NOT NULL DEFAULT 0")
    _ensure_column(conn, "sales", "paid_pos_amount", "REAL NOT NULL DEFAULT 0")
    _ensure_column(conn, "sales", "credit_amount", "REAL NOT NULL DEFAULT 0")
    _ensure_column(conn, "sales", "overpayment_mode", "TEXT")
    _ensure_column(conn, "sales", "idempotency_key", "TEXT")
    _ensure_column(conn, "sales", "receipt_no", "TEXT")
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_idempotency_key ON sales(idempotency_key)")
    except Exception:
        pass
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_receipt_no ON sales(receipt_no)")
    except Exception:
        pass
    try:
        from app.services.receipt_service import backfill_missing_receipt_numbers

        backfill_missing_receipt_numbers(conn)
    except Exception:
        pass
    _ensure_column(conn, "expenses", "payment_method", "TEXT NOT NULL DEFAULT 'nakit'")
    for col, col_def in (
        ("closed_by_role", "TEXT"),
        ("expected_cash", "REAL"),
        ("expected_pos", "REAL"),
        ("expected_expenses", "REAL"),
        ("counted_cash", "REAL"),
        ("entered_pos_total", "REAL"),
        ("entered_expenses_total", "REAL"),
        ("cash_diff", "REAL"),
        ("pos_diff", "REAL"),
        ("expense_diff", "REAL"),
        ("closing_note", "TEXT"),
        ("upper_drawer_cash", "REAL"),
        ("lower_drawer_cash", "REAL"),
        ("reopened_at", "TEXT"),
        ("reopened_by", "TEXT"),
        ("reopen_reason", "TEXT"),
        # Öğle Sonu Kapama (günde 2 gün sonu: 13:00 öğle sonu + akşam gün sonu)
        ("midday_status", "TEXT NOT NULL DEFAULT 'pending'"),
        ("midday_closed_at", "TEXT"),
        ("midday_closed_by", "TEXT"),
        ("midday_closed_by_role", "TEXT"),
        ("midday_expected_cash", "REAL"),
        ("midday_counted_cash", "REAL"),
        ("midday_cash_diff", "REAL"),
        ("midday_expected_pos", "REAL"),
        ("midday_entered_pos", "REAL"),
        ("midday_pos_diff", "REAL"),
        ("midday_lower_drawer_cash", "REAL NOT NULL DEFAULT 0"),
        ("midday_upper_drawer_cash", "REAL"),
        ("midday_closing_note", "TEXT"),
        ("midday_snoozed_until", "TEXT"),
        # Gün içi 600 ₺ limit aşımında alt çekmeceye aktarılan bütün paralar
        ("intraday_lower_drawer_cash", "REAL NOT NULL DEFAULT 0"),
        ("drawer_transfers_json", "TEXT"),
        ("drawer_limit_snoozed_until", "TEXT"),
    ):
        _ensure_column(conn, "cash_days", col, col_def)

    # 4. Tahsilat ve Kasa Hareketleri tablosu
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS cash_movements (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id           INTEGER REFERENCES users(id),
            cash_day_id       INTEGER REFERENCES cash_days(id),
            movement_type     TEXT NOT NULL CHECK (movement_type IN ('tahsilat', 'kasa_giris', 'kasa_cikis')),
            category          TEXT NOT NULL DEFAULT 'genel',
            amount            REAL NOT NULL CHECK (amount >= 0),
            description       TEXT NOT NULL,
            customer_name     TEXT,
            movement_date     TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            note              TEXT,
            status            TEXT NOT NULL DEFAULT 'active',
            cancelled_at      TEXT,
            cancelled_by      TEXT,
            cancelled_by_role TEXT,
            cancel_reason     TEXT,
            cancel_note       TEXT,
            created_by        TEXT,
            created_by_role   TEXT,
            synced_to_cloud   INTEGER NOT NULL DEFAULT 0,
            created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    _ensure_column(conn, "cash_movements", "cash_day_id", "INTEGER")
    _ensure_column(conn, "cash_movements", "category", "TEXT NOT NULL DEFAULT 'genel'")

    # 5. Veresiye / Cari Hesap tabloları (bakiye hareketlerden kuruş olarak türetilir)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_customers (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id    INTEGER REFERENCES users(id),
            name       TEXT NOT NULL,
            phone      TEXT,
            note       TEXT,
            is_active  INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_customers_user_name ON credit_customers(user_id, name)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS credit_transactions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id           INTEGER REFERENCES users(id),
            customer_id       INTEGER NOT NULL REFERENCES credit_customers(id),
            sale_id           INTEGER REFERENCES sales(id),
            tx_type           TEXT NOT NULL CHECK (tx_type IN ('borc', 'odeme', 'tahsilat')),
            payment_method    TEXT,
            amount_kurus      INTEGER NOT NULL CHECK (amount_kurus > 0),
            signed_kurus      INTEGER NOT NULL,
            description       TEXT NOT NULL,
            product_summary   TEXT,
            tx_date           TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            status            TEXT NOT NULL DEFAULT 'active',
            cancelled_at      TEXT,
            cancelled_by      TEXT,
            cancelled_by_role TEXT,
            cancel_reason     TEXT,
            cancel_note       TEXT,
            created_by        TEXT,
            created_by_role   TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_customer ON credit_transactions(customer_id, tx_date)")
    _ensure_column(conn, "credit_transactions", "linked_tx_id", "INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_sale ON credit_transactions(sale_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_status ON credit_transactions(status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_type_date ON credit_transactions(tx_type, tx_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cash_movements_user_date ON cash_movements(user_id, movement_date)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cash_movements_type ON cash_movements(movement_type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cash_movements_status ON cash_movements(status)")

    # 4. Değişmez Denetim Kaydı (audit_logs) tablosu ve trigger'ları
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER,
            actor_name  TEXT NOT NULL,
            actor_role  TEXT NOT NULL DEFAULT 'patron',
            action      TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id   TEXT,
            old_value   TEXT,
            new_value   TEXT,
            reason      TEXT,
            ip_address  TEXT,
            created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs(entity_type, entity_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action)")

    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
        BEFORE UPDATE ON audit_logs
        BEGIN
            SELECT RAISE(ABORT, 'Audit logs are immutable and cannot be updated');
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_delete
        BEFORE DELETE ON audit_logs
        BEGIN
            SELECT RAISE(ABORT, 'Audit logs are immutable and cannot be deleted');
        END
        """
    )

    # 5. Gallus Mama Desktop & İleri Operasyonel Tablolar (Geriye Dönük Uyumlu v8)
    _ensure_gallus_desktop_schema(conn)

    # 6. Şema sürümünü güncelle
    try:
        v_row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        if v_row is None:
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        elif int(v_row["version"]) < SCHEMA_VERSION:
            conn.execute("UPDATE schema_version SET version = ?", (SCHEMA_VERSION,))
    except Exception:
        pass


def _ensure_gallus_desktop_schema(conn) -> None:
    """Gallus Mama Desktop, gelişmiş veresiye, kör stok sayımı, personel oturumu,
    yönetici onayı, bildirim tercihleri ve gelecek donanım/AI tablolarını ekler."""
    # Mevcut tablolara geriye dönük uyumlu kolonlar
    for col, col_def in (
        ("due_date", "TEXT"),
        ("archived_at", "TEXT"),
        ("merged_into_id", "INTEGER"),
        ("preferred_products", "TEXT"),
        ("loyalty_opt_in", "INTEGER NOT NULL DEFAULT 0"),
        ("communication_consent", "INTEGER NOT NULL DEFAULT 0"),
        ("updated_at", "TEXT"),
    ):
        _ensure_column(conn, "credit_customers", col, col_def)

    for col, col_def in (
        ("tx_uuid", "TEXT"),
        ("entry_subtype", "TEXT NOT NULL DEFAULT 'standard'"),
        ("prev_balance_kurus", "INTEGER"),
        ("new_balance_kurus", "INTEGER"),
        ("edit_reason", "TEXT"),
        ("device_id", "TEXT"),
        ("original_created_at", "TEXT"),
        ("due_date", "TEXT"),
        ("idempotency_key", "TEXT"),
    ):
        _ensure_column(conn, "credit_transactions", col, col_def)
    try:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_idem ON credit_transactions(idempotency_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_credit_tx_uuid ON credit_transactions(tx_uuid)")
    except Exception:
        pass

    for col, col_def in (
        ("event_uuid", "TEXT"),
        ("device_id", "TEXT"),
        ("device_timestamp", "TEXT"),
        ("server_timestamp", "TEXT"),
    ):
        _ensure_column(conn, "audit_logs", col, col_def)

    for col, col_def in (
        ("device_id", "TEXT"),
        ("device_timestamp", "TEXT"),
        ("manual_discount", "REAL NOT NULL DEFAULT 0"),
    ):
        _ensure_column(conn, "sales", col, col_def)

    for col, col_def in (
        ("bag_weight_kg", "REAL NOT NULL DEFAULT 0"),
        ("parent_product_id", "INTEGER"),
        ("shelf_zone", "TEXT"),
    ):
        _ensure_column(conn, "products", col, col_def)

    # Personel bireysel hesapları (ortak hesap kullanımını önlemek için)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_accounts (
            id                         INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id                    INTEGER REFERENCES users(id),
            full_name                  TEXT NOT NULL,
            username                   TEXT NOT NULL,
            pin_hash                   TEXT NOT NULL,
            pin_salt                   TEXT NOT NULL,
            role                       TEXT NOT NULL DEFAULT 'calisan',
            is_active                  INTEGER NOT NULL DEFAULT 1,
            can_create_credit_customer INTEGER NOT NULL DEFAULT 1,
            last_login_at              TEXT,
            last_logout_at             TEXT,
            created_at                 TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            updated_at                 TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            UNIQUE(user_id, username)
        )
        """
    )

    # Personel giriş/çıkış oturum kayıtları
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staff_sessions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER REFERENCES users(id),
            staff_id    INTEGER REFERENCES staff_accounts(id),
            staff_name  TEXT NOT NULL,
            role        TEXT NOT NULL,
            device_id   TEXT,
            ip_address  TEXT,
            login_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            logout_at   TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staff_sessions_login ON staff_sessions(login_at)")

    # Yönetici uzaktan onay mekanizması (PWA / Desktop onay veya ret)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS approval_requests (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            request_uuid      TEXT NOT NULL UNIQUE,
            user_id           INTEGER REFERENCES users(id),
            action_type       TEXT NOT NULL,
            entity_type       TEXT NOT NULL,
            entity_id         TEXT,
            title             TEXT NOT NULL,
            payload_json      TEXT,
            reason            TEXT NOT NULL,
            requested_by      TEXT NOT NULL,
            requested_by_role TEXT NOT NULL DEFAULT 'calisan',
            device_id         TEXT,
            status            TEXT NOT NULL DEFAULT 'pending',
            decided_by        TEXT,
            decided_by_role   TEXT,
            decided_at        TEXT,
            decision_note     TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_approvals_status ON approval_requests(status, created_at)")

    # Kör stok sayımı oturumları ve satırları
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS blind_stock_counts (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            count_uuid      TEXT NOT NULL UNIQUE,
            user_id         INTEGER REFERENCES users(id),
            mode            TEXT NOT NULL DEFAULT 'full',
            category_id     INTEGER,
            status          TEXT NOT NULL DEFAULT 'submitted',
            counted_by      TEXT NOT NULL,
            counted_by_role TEXT NOT NULL DEFAULT 'calisan',
            device_id       TEXT,
            notes           TEXT,
            submitted_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            reviewed_by     TEXT,
            reviewed_at     TEXT,
            idempotency_key TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bsc_status ON blind_stock_counts(status, submitted_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS blind_stock_count_items (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            count_id        INTEGER NOT NULL REFERENCES blind_stock_counts(id) ON DELETE CASCADE,
            product_id      INTEGER NOT NULL REFERENCES products(id),
            product_name    TEXT NOT NULL,
            unit            TEXT NOT NULL DEFAULT 'adet',
            expected_stock  REAL NOT NULL,
            counted_stock   REAL,
            diff_qty        REAL,
            unit_cost       REAL NOT NULL DEFAULT 0,
            diff_value_tl   REAL NOT NULL DEFAULT 0,
            item_status     TEXT NOT NULL DEFAULT 'not_counted',
            resolved_by     TEXT,
            resolved_at     TEXT,
            resolution_note TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bsci_count ON blind_stock_count_items(count_id)")

    # Kapalı çuval -> açık mama (kg) stok dönüşüm kayıtları
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bag_conversions (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            conversion_uuid   TEXT NOT NULL UNIQUE,
            user_id           INTEGER REFERENCES users(id),
            closed_product_id INTEGER NOT NULL REFERENCES products(id),
            open_product_id   INTEGER NOT NULL REFERENCES products(id),
            bags_opened       REAL NOT NULL CHECK (bags_opened > 0),
            kg_per_bag        REAL NOT NULL CHECK (kg_per_bag > 0),
            total_kg_added    REAL NOT NULL CHECK (total_kg_added > 0),
            actor_name        TEXT NOT NULL,
            actor_role        TEXT NOT NULL DEFAULT 'patron',
            device_id         TEXT,
            note              TEXT,
            created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )

    # Bildirim tercihleri ve benzersiz olay kimlikli bildirim geçmişi
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_preferences (
            user_id    INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            enabled    INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (user_id, event_type)
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_events (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            event_uuid       TEXT NOT NULL UNIQUE,
            user_id          INTEGER,
            event_type       TEXT NOT NULL,
            title            TEXT NOT NULL,
            body             TEXT NOT NULL,
            url              TEXT DEFAULT '/',
            tag              TEXT,
            device_id        TEXT,
            metadata_json    TEXT,
            push_sent        INTEGER NOT NULL DEFAULT 0,
            push_result_json TEXT,
            device_timestamp TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_notif_events_created ON notification_events(created_at)")

    # Masaüstü PC bağlantı & heartbeat izleme
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS desktop_heartbeats (
            device_id           TEXT PRIMARY KEY,
            user_id             INTEGER,
            hostname            TEXT,
            app_version         TEXT,
            last_seen_at        TEXT NOT NULL,
            last_sync_at        TEXT,
            pending_queue_count INTEGER NOT NULL DEFAULT 0,
            failed_queue_count  INTEGER NOT NULL DEFAULT 0,
            hardware_status_json TEXT,
            ip_address          TEXT
        )
        """
    )

    # Sistem politikaları (örn. ortak personel hesabı engeli)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS security_policies (
            user_id    INTEGER NOT NULL,
            policy_key TEXT NOT NULL,
            policy_val TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            PRIMARY KEY (user_id, policy_key)
        )
        """
    )

    # Gelecek donanım & yerel yapay zekâ ürün hareketi şemaları (Bölüm 12 & 13)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS hardware_events (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            event_uuid       TEXT NOT NULL UNIQUE,
            user_id          INTEGER,
            device_id        TEXT,
            hardware_type    TEXT NOT NULL,
            event_type       TEXT NOT NULL,
            severity         TEXT NOT NULL DEFAULT 'info',
            sensor_verified  INTEGER NOT NULL DEFAULT 0,
            authorized       INTEGER NOT NULL DEFAULT 0,
            open_duration_ms INTEGER,
            linked_sale_id   INTEGER,
            camera_clip_ref  TEXT,
            payload_json     TEXT,
            device_timestamp TEXT,
            created_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_product_movement_events (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            event_uuid          TEXT NOT NULL UNIQUE,
            user_id             INTEGER,
            occurred_at         TEXT NOT NULL,
            camera_id           TEXT NOT NULL,
            shelf_zone_id       TEXT NOT NULL,
            movement_type       TEXT NOT NULL,
            product_class       TEXT,
            confidence_score    REAL NOT NULL DEFAULT 0,
            pre_event_video_ref TEXT,
            post_event_video_ref TEXT,
            linked_sale_id      INTEGER,
            sale_match_status   TEXT NOT NULL DEFAULT 'unmatched',
            admin_review_status TEXT NOT NULL DEFAULT 'pending_review',
            reviewed_by         TEXT,
            reviewed_at         TEXT,
            review_note         TEXT,
            created_at          TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
        """
    )


def _seed_categories(conn) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO users (id, company_name, full_name, phone, email, password_hash)
        VALUES (1, 'Yerel İşletme', 'Yönetici', '05000000000', 'admin@yerel.com', '')
        """
    )
    for cat in DEFAULT_CATEGORIES:
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, user_id, synced_to_cloud) VALUES (?, 1, 1)",
            (cat,),
        )


def run_migrations(_retried: bool = False) -> None:
    import sqlite3
    schema_path = Path(__file__).parent / "schema.sql"
    schema_sql = schema_path.read_text(encoding="utf-8")

    db = Database()
    try:
        _run_migrations_inner(db, schema_sql)
    except sqlite3.DatabaseError as exc:
        msg = str(exc).lower()
        if not _retried and ("malformed" in msg or "not a database" in msg or "corrupt" in msg):
            db.quarantine_corrupt_db()
            return run_migrations(_retried=True)
        raise


def _run_migrations_inner(db: Database, schema_sql: str) -> None:
    with db.get_connection() as conn:
        current = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_version'"
        ).fetchone()

        if current is None:
            conn.executescript(schema_sql)
            conn.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
            _seed_categories(conn)
            seed_demo_products(conn)
        else:
            # Ensure image_path column exists in existing database
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(products)").fetchall()]
            if "image_path" not in cols:
                try:
                    conn.execute("ALTER TABLE products ADD COLUMN image_path TEXT")
                except Exception:
                    pass

            if "user_id" not in cols:
                try:
                    conn.execute("ALTER TABLE products ADD COLUMN user_id INTEGER")
                except Exception:
                    pass

            if "synced_to_cloud" not in cols:
                try:
                    conn.execute("ALTER TABLE products ADD COLUMN synced_to_cloud INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass

            cat_cols = [r["name"] for r in conn.execute("PRAGMA table_info(categories)").fetchall()]
            if "user_id" not in cat_cols:
                try:
                    conn.execute("ALTER TABLE categories ADD COLUMN user_id INTEGER")
                except Exception:
                    pass

            if "synced_to_cloud" not in cat_cols:
                try:
                    conn.execute("ALTER TABLE categories ADD COLUMN synced_to_cloud INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass

            sales_cols = [r["name"] for r in conn.execute("PRAGMA table_info(sales)").fetchall()]
            if "user_id" not in sales_cols:
                try:
                    conn.execute("ALTER TABLE sales ADD COLUMN user_id INTEGER")
                except Exception:
                    pass

            if "synced_to_cloud" not in sales_cols:
                try:
                    conn.execute("ALTER TABLE sales ADD COLUMN synced_to_cloud INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass

            if "channel" not in sales_cols:
                try:
                    conn.execute("ALTER TABLE sales ADD COLUMN channel TEXT NOT NULL DEFAULT 'magaza'")
                except Exception:
                    pass
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_channel ON sales(channel)")
            except Exception:
                pass

            if "customer_name" not in sales_cols:
                try:
                    conn.execute("ALTER TABLE sales ADD COLUMN customer_name TEXT")
                except Exception:
                    pass
            try:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_customer_name ON sales(customer_name)")
            except Exception:
                pass

            # Ensure users table exists in existing database
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_name    TEXT NOT NULL,
                    full_name       TEXT NOT NULL,
                    phone           TEXT NOT NULL UNIQUE,
                    email           TEXT NOT NULL UNIQUE,
                    password_hash   TEXT NOT NULL,
                    auth_token      TEXT UNIQUE,
                    synced_to_cloud INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                    updated_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            users_cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
            if "synced_to_cloud" not in users_cols:
                try:
                    conn.execute("ALTER TABLE users ADD COLUMN synced_to_cloud INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass

            # Ensure expenses table exists and has synced_to_cloud
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS expenses (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id         INTEGER,
                    title           TEXT NOT NULL,
                    amount          REAL NOT NULL,
                    category        TEXT DEFAULT 'Fatura',
                    expense_date    TEXT NOT NULL,
                    note            TEXT,
                    synced_to_cloud INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            exp_cols = [r["name"] for r in conn.execute("PRAGMA table_info(expenses)").fetchall()]
            if "synced_to_cloud" not in exp_cols:
                try:
                    conn.execute("ALTER TABLE expenses ADD COLUMN synced_to_cloud INTEGER NOT NULL DEFAULT 0")
                except Exception:
                    pass

            # Rebuild products table if old global barcode UNIQUE constraint is present
            has_unique_barcode = False
            try:
                auto_indexes = conn.execute("PRAGMA index_list(products)").fetchall()
                for idx in auto_indexes:
                    if idx["unique"]:
                        idx_cols = [c["name"] for c in conn.execute(f"PRAGMA index_info('{idx['name']}')").fetchall()]
                        if idx_cols == ["barcode"]:
                            has_unique_barcode = True
                            break
            except Exception:
                pass

            if has_unique_barcode:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute(
                    """
                    CREATE TABLE products_new (
                        id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id              INTEGER REFERENCES users(id),
                        category_id          INTEGER NOT NULL REFERENCES categories(id),
                        name                 TEXT NOT NULL,
                        barcode              TEXT NOT NULL,
                        purchase_price       REAL NOT NULL CHECK (purchase_price >= 0),
                        sale_price           REAL NOT NULL CHECK (sale_price >= 0),
                        stock_quantity       INTEGER NOT NULL DEFAULT 0 CHECK (stock_quantity >= 0),
                        critical_stock_level INTEGER NOT NULL DEFAULT 5,
                        image_path           TEXT,
                        is_active            INTEGER NOT NULL DEFAULT 1,
                        created_at           TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                        updated_at           TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO products_new (
                        id, user_id, category_id, name, barcode, purchase_price, sale_price,
                        stock_quantity, critical_stock_level, image_path, is_active, created_at, updated_at
                    )
                    SELECT id, user_id, category_id, name, barcode, purchase_price, sale_price,
                           stock_quantity, critical_stock_level, image_path, is_active, created_at, updated_at
                    FROM products
                    """
                )
                conn.execute("DROP TABLE products")
                conn.execute("ALTER TABLE products_new RENAME TO products")
                conn.execute("PRAGMA foreign_keys=ON")

            # Ensure users table exists in existing database
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    company_name  TEXT NOT NULL,
                    full_name     TEXT NOT NULL,
                    phone         TEXT NOT NULL UNIQUE,
                    email         TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    auth_token    TEXT UNIQUE,
                    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                    updated_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_phone ON users(phone)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_users_auth_token ON users(auth_token)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_products_user_id ON products(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_categories_user_id ON categories(user_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_user_id ON sales(user_id)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS store_settings (
                    user_id                 INTEGER PRIMARY KEY,
                    weekday_hours           TEXT,
                    weekend_hours           TEXT,
                    cash_drawer_limit_tl    REAL NOT NULL DEFAULT 600
                )
                """
            )
            _ensure_column(conn, "store_settings", "cash_drawer_limit_tl", "REAL NOT NULL DEFAULT 600")

            # Ensure farm tables exist
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS farm_customers (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id         INTEGER,
                    name            TEXT NOT NULL,
                    phone           TEXT,
                    synced_to_cloud INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_farm_customers_name ON farm_customers(name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_farm_customers_user ON farm_customers(user_id)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS farm_egg_sales (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id         INTEGER,
                    customer_name   TEXT NOT NULL,
                    box_count       REAL NOT NULL CHECK (box_count > 0),
                    unit_price      REAL NOT NULL CHECK (unit_price >= 0),
                    total_amount    REAL NOT NULL CHECK (total_amount >= 0),
                    source          TEXT NOT NULL DEFAULT 'Ciftlik',
                    sale_date       TEXT NOT NULL,
                    note            TEXT,
                    synced_to_cloud INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_farm_egg_sales_user_date ON farm_egg_sales(user_id, sale_date)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_farm_egg_sales_cust ON farm_egg_sales(customer_name)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_farm_egg_sales_source ON farm_egg_sales(source)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS farm_feed_purchases (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id         INTEGER,
                    bag_count       REAL NOT NULL CHECK (bag_count > 0),
                    bag_weight_kg   REAL NOT NULL DEFAULT 50.0,
                    total_weight_kg REAL NOT NULL,
                    total_weight_ton REAL NOT NULL,
                    unit_price      REAL NOT NULL DEFAULT 0.0,
                    total_amount    REAL NOT NULL DEFAULT 0.0,
                    purchase_date   TEXT NOT NULL,
                    supplier        TEXT,
                    note            TEXT,
                    synced_to_cloud INTEGER NOT NULL DEFAULT 0,
                    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_farm_feed_purchases_user_date ON farm_feed_purchases(user_id, purchase_date)")

            # farm_egg_sales koli/adet sütunları ve veri güncellemesi
            cols_egg = [c["name"] for c in conn.execute("PRAGMA table_info(farm_egg_sales)").fetchall()]
            if "unit_type" not in cols_egg:
                conn.execute("ALTER TABLE farm_egg_sales ADD COLUMN unit_type TEXT DEFAULT 'koli'")
            if "piece_count" not in cols_egg:
                conn.execute("ALTER TABLE farm_egg_sales ADD COLUMN piece_count REAL DEFAULT 0")

            # Geçmiş dükkan kayıtlarını düzelt (30'lu koli dışındakileri adet yap)
            conn.execute("""
                UPDATE farm_egg_sales
                SET unit_type = 'adet',
                    piece_count = box_count,
                    box_count = ROUND(box_count / 30.0, 3)
                WHERE source = 'Dükkan' AND (note LIKE '%1 adet%' OR note LIKE '%adet%') AND (unit_type IS NULL OR unit_type = 'koli')
            """)
            conn.execute("""
                UPDATE farm_egg_sales
                SET unit_type = 'adet',
                    piece_count = box_count * 20.0,
                    box_count = ROUND((box_count * 20.0) / 30.0, 3)
                WHERE source = 'Dükkan' AND (note LIKE '%20''li%' OR note LIKE '%20li%') AND (unit_type IS NULL OR unit_type = 'koli')
            """)
            conn.execute("""
                UPDATE farm_egg_sales
                SET unit_type = 'koli',
                    piece_count = box_count * 30.0
                WHERE (unit_type IS NULL OR unit_type = 'koli') AND (piece_count = 0 OR piece_count IS NULL)
            """)

        _ensure_security_infrastructure(conn)

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crm_customers (
                id                        INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id                   INTEGER REFERENCES users(id),
                first_name                TEXT NOT NULL DEFAULT '',
                last_name                 TEXT NOT NULL DEFAULT '',
                full_name                 TEXT NOT NULL,
                phone                     TEXT NOT NULL,
                email                     TEXT NOT NULL DEFAULT '',
                custom_title              TEXT NOT NULL DEFAULT '',
                tags_json                 TEXT NOT NULL DEFAULT '[]',
                note                      TEXT NOT NULL DEFAULT '',
                source                    TEXT NOT NULL DEFAULT 'pos',
                whatsapp_opt_in           INTEGER NOT NULL DEFAULT 1,
                email_opt_in              INTEGER NOT NULL DEFAULT 1,
                linked_credit_customer_id INTEGER,
                is_active                 INTEGER NOT NULL DEFAULT 1,
                synced_to_cloud           INTEGER NOT NULL DEFAULT 0,
                created_at                TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                updated_at                TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_crm_customers_user_name ON crm_customers(user_id, full_name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_crm_customers_user_phone ON crm_customers(user_id, phone)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_sales_crm_customer ON sales(crm_customer_id)")

        for name in DEFAULT_CATEGORIES:
            conn.execute(
                "INSERT OR IGNORE INTO categories (name) VALUES (?)",
                (name,),
            )
