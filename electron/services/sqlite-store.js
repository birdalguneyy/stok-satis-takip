'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

function resolveWasmPath() {
  const candidates = [
    path.join(__dirname, '..', '..', 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm'),
    path.join(process.resourcesPath || '', 'app.asar.unpacked', 'node_modules', 'sql.js', 'dist', 'sql-wasm.wasm')
  ];
  for (const p of candidates) {
    if (p && fs.existsSync(p)) return p;
  }
  return null;
}

class SqliteOfflineStore {
  constructor(dbPath, options = {}) {
    this.dbPath = dbPath;
    this.deviceId = options.deviceId || 'gm-desktop';
    this.SQL = null;
    this.db = null;
    this.ready = false;
    this.lastError = null;
  }

  async init() {
    const initSqlJs = require('sql.js');
    const wasmPath = resolveWasmPath();
    this.SQL = await initSqlJs(wasmPath ? { locateFile: () => wasmPath } : {});

    fs.mkdirSync(path.dirname(this.dbPath), { recursive: true });
    if (fs.existsSync(this.dbPath)) {
      try {
        const raw = fs.readFileSync(this.dbPath);
        this.db = new this.SQL.Database(new Uint8Array(raw));
      } catch (err) {
        // Quarantine corrupted local cache DB without losing the file
        const quarantine = `${this.dbPath}.corrupt.${Date.now()}`;
        try { fs.renameSync(this.dbPath, quarantine); } catch (_) {}
        this.db = new this.SQL.Database();
      }
    } else {
      this.db = new this.SQL.Database();
    }

    this._initSchema();
    this._persist();
    this.ready = true;
    return true;
  }

  _initSchema() {
    this.db.run(`
      CREATE TABLE IF NOT EXISTS meta_kv (
        key TEXT PRIMARY KEY,
        value TEXT,
        updated_at TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS cached_responses (
        cache_key TEXT PRIMARY KEY,
        endpoint TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
      );

      CREATE TABLE IF NOT EXISTS local_products (
        id INTEGER PRIMARY KEY,
        category_id INTEGER,
        name TEXT NOT NULL,
        barcode TEXT NOT NULL DEFAULT '',
        purchase_price REAL NOT NULL DEFAULT 0,
        sale_price REAL NOT NULL DEFAULT 0,
        stock_quantity REAL NOT NULL DEFAULT 0,
        critical_stock_level REAL NOT NULL DEFAULT 5,
        unit TEXT NOT NULL DEFAULT 'adet',
        image_path TEXT,
        is_active INTEGER NOT NULL DEFAULT 1,
        raw_json TEXT,
        updated_at TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_lp_barcode ON local_products(barcode);
      CREATE INDEX IF NOT EXISTS idx_lp_name ON local_products(name);

      CREATE TABLE IF NOT EXISTS local_credit_customers (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        phone TEXT DEFAULT '',
        note TEXT DEFAULT '',
        balance_kurus INTEGER NOT NULL DEFAULT 0,
        due_date TEXT,
        is_active INTEGER NOT NULL DEFAULT 1,
        raw_json TEXT,
        updated_at TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_lcc_name ON local_credit_customers(name);

      CREATE TABLE IF NOT EXISTS local_crm_customers (
        cache_key TEXT PRIMARY KEY,
        id INTEGER,
        first_name TEXT DEFAULT '',
        last_name TEXT DEFAULT '',
        full_name TEXT NOT NULL,
        phone TEXT DEFAULT '',
        email TEXT DEFAULT '',
        custom_title TEXT DEFAULT '',
        note TEXT DEFAULT '',
        is_active INTEGER NOT NULL DEFAULT 1,
        raw_json TEXT,
        updated_at TEXT NOT NULL
      );
      CREATE INDEX IF NOT EXISTS idx_lcrm_name ON local_crm_customers(full_name);
      CREATE INDEX IF NOT EXISTS idx_lcrm_phone ON local_crm_customers(phone);

      CREATE TABLE IF NOT EXISTS offline_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        op_uuid TEXT NOT NULL UNIQUE,
        op_type TEXT NOT NULL,
        method TEXT NOT NULL,
        endpoint TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        headers_json TEXT NOT NULL,
        actor_name TEXT,
        actor_role TEXT,
        device_timestamp TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        retry_count INTEGER NOT NULL DEFAULT 0,
        next_retry_at TEXT,
        last_error TEXT,
        conflict_details TEXT,
        created_at TEXT NOT NULL,
        synced_at TEXT
      );
      CREATE INDEX IF NOT EXISTS idx_oq_status ON offline_queue(status, id);

      CREATE TABLE IF NOT EXISTS notification_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_uuid TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        url TEXT DEFAULT '/',
        tag TEXT DEFAULT 'desktop-event',
        metadata_json TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        retry_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at TEXT NOT NULL,
        sent_at TEXT
      );
      CREATE INDEX IF NOT EXISTS idx_nq_status ON notification_queue(status, id);

      CREATE TABLE IF NOT EXISTS local_audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_uuid TEXT NOT NULL UNIQUE,
        actor_name TEXT NOT NULL,
        actor_role TEXT NOT NULL,
        device_id TEXT NOT NULL,
        action TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT,
        old_value TEXT,
        new_value TEXT,
        reason TEXT,
        device_timestamp TEXT NOT NULL,
        synced INTEGER NOT NULL DEFAULT 0
      );

      CREATE TRIGGER IF NOT EXISTS trg_local_audit_no_update
      BEFORE UPDATE OF action, entity_type, entity_id, old_value, new_value, actor_name, actor_role, device_timestamp
      ON local_audit_logs
      BEGIN
        SELECT RAISE(ABORT, 'Local audit logs are append-only');
      END;

      CREATE TRIGGER IF NOT EXISTS trg_local_audit_no_delete
      BEFORE DELETE ON local_audit_logs
      BEGIN
        SELECT RAISE(ABORT, 'Local audit logs cannot be deleted');
      END;

      CREATE TABLE IF NOT EXISTS local_hardware_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_uuid TEXT NOT NULL UNIQUE,
        hardware_type TEXT NOT NULL,
        event_type TEXT NOT NULL,
        severity TEXT NOT NULL DEFAULT 'info',
        payload_json TEXT,
        device_timestamp TEXT NOT NULL,
        synced INTEGER NOT NULL DEFAULT 0
      );
    `);
  }

  _persist() {
    if (!this.db) return;
    const data = this.db.export();
    const tmpPath = `${this.dbPath}.tmp.${process.pid}.${Date.now()}`;
    fs.writeFileSync(tmpPath, Buffer.from(data));
    fs.renameSync(tmpPath, this.dbPath);
  }

  _queryAll(sql, params = []) {
    const stmt = this.db.prepare(sql);
    const rows = [];
    try {
      stmt.bind(params);
      while (stmt.step()) {
        rows.push(stmt.getAsObject());
      }
    } finally {
      stmt.free();
    }
    return rows;
  }

  _queryOne(sql, params = []) {
    const rows = this._queryAll(sql, params);
    return rows.length ? rows[0] : null;
  }

  setMeta(key, value) {
    const now = new Date().toISOString();
    const strVal = typeof value === 'string' ? value : JSON.stringify(value);
    this.db.run(
      'INSERT OR REPLACE INTO meta_kv (key, value, updated_at) VALUES (?, ?, ?)',
      [key, strVal, now]
    );
    this._persist();
  }

  getMeta(key, fallback = null) {
    const row = this._queryOne('SELECT value FROM meta_kv WHERE key = ?', [key]);
    if (!row) return fallback;
    return row.value;
  }

  cacheResponse(cacheKey, endpoint, payloadObj) {
    const now = new Date().toISOString();
    this.db.run(
      'INSERT OR REPLACE INTO cached_responses (cache_key, endpoint, payload_json, updated_at) VALUES (?, ?, ?, ?)',
      [cacheKey, endpoint, JSON.stringify(payloadObj), now]
    );
    this.setMeta('last_sync_at', now);
  }

  getCachedResponse(cacheKey) {
    const row = this._queryOne('SELECT payload_json, updated_at FROM cached_responses WHERE cache_key = ?', [cacheKey]);
    if (!row) return null;
    try {
      return { data: JSON.parse(row.payload_json), updatedAt: row.updated_at };
    } catch (_) {
      return null;
    }
  }

  syncProductsCache(products) {
    if (!Array.isArray(products)) return;
    const now = new Date().toISOString();
    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run('DELETE FROM local_products');
      const stmt = this.db.prepare(`
        INSERT OR REPLACE INTO local_products
        (id, category_id, name, barcode, purchase_price, sale_price, stock_quantity, critical_stock_level, unit, image_path, is_active, raw_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `);
      for (const p of products) {
        if (!p || p.id == null) continue;
        stmt.run([
          Number(p.id),
          p.category_id != null ? Number(p.category_id) : 1,
          String(p.name || ''),
          String(p.barcode || ''),
          Number(p.purchase_price || 0),
          Number(p.sale_price || 0),
          Number(p.stock_quantity || 0),
          Number(p.critical_stock_level || 5),
          String(p.unit || 'adet'),
          p.image_path || null,
          p.is_active === 0 ? 0 : 1,
          JSON.stringify(p),
          now
        ]);
      }
      stmt.free();
      this.db.run('INSERT OR REPLACE INTO meta_kv (key, value, updated_at) VALUES (?, ?, ?)', ['last_products_sync_at', now, now]);
      this.db.run('INSERT OR REPLACE INTO meta_kv (key, value, updated_at) VALUES (?, ?, ?)', ['last_sync_at', now, now]);
      this.db.run('COMMIT');
      this._persist();
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  getLocalProducts(search = '') {
    const s = String(search || '').trim().toLowerCase();
    let rows;
    if (s) {
      const like = `%${s}%`;
      rows = this._queryAll(
        'SELECT * FROM local_products WHERE is_active = 1 AND (LOWER(name) LIKE ? OR LOWER(barcode) LIKE ?) ORDER BY name ASC',
        [like, like]
      );
    } else {
      rows = this._queryAll('SELECT * FROM local_products WHERE is_active = 1 ORDER BY name ASC');
    }
    return rows.map((r) => {
      let base = {};
      try { base = r.raw_json ? JSON.parse(r.raw_json) : {}; } catch (_) {}
      return {
        ...base,
        id: r.id,
        category_id: r.category_id,
        name: r.name,
        barcode: r.barcode,
        purchase_price: r.purchase_price,
        sale_price: r.sale_price,
        stock_quantity: r.stock_quantity,
        critical_stock_level: r.critical_stock_level,
        unit: r.unit,
        image_path: r.image_path,
        is_active: r.is_active,
        _offline_cached: true,
        _cached_at: r.updated_at
      };
    });
  }

  getLocalProductByBarcode(barcode) {
    const clean = String(barcode || '').trim();
    if (!clean) return null;
    const row = this._queryOne('SELECT * FROM local_products WHERE is_active = 1 AND barcode = ? LIMIT 1', [clean]);
    if (!row) return null;
    let base = {};
    try { base = row.raw_json ? JSON.parse(row.raw_json) : {}; } catch (_) {}
    return { ...base, id: row.id, name: row.name, barcode: row.barcode, sale_price: row.sale_price, stock_quantity: row.stock_quantity, unit: row.unit, _offline_cached: true };
  }

  syncCreditCustomersCache(customers) {
    if (!Array.isArray(customers)) return;
    const now = new Date().toISOString();
    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run('DELETE FROM local_credit_customers');
      const stmt = this.db.prepare(`
        INSERT OR REPLACE INTO local_credit_customers
        (id, name, phone, note, balance_kurus, due_date, is_active, raw_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
      `);
      for (const c of customers) {
        if (!c || c.id == null) continue;
        const balK = c.balance_kurus != null ? Number(c.balance_kurus) : Math.round(Number(c.balance || 0) * 100);
        stmt.run([
          Number(c.id),
          String(c.name || ''),
          String(c.phone || ''),
          String(c.note || ''),
          balK,
          c.due_date || null,
          c.is_active === 0 ? 0 : 1,
          JSON.stringify(c),
          now
        ]);
      }
      stmt.free();
      this.db.run('INSERT OR REPLACE INTO meta_kv (key, value, updated_at) VALUES (?, ?, ?)', ['last_credit_sync_at', now, now]);
      this.db.run('COMMIT');
      this._persist();
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  getLocalCreditCustomers(search = '') {
    const s = String(search || '').trim().toLowerCase();
    const rows = s
      ? this._queryAll(
          'SELECT * FROM local_credit_customers WHERE is_active = 1 AND (LOWER(name) LIKE ? OR LOWER(phone) LIKE ?) ORDER BY balance_kurus DESC, name ASC',
          [`%${s}%`, `%${s}%`]
        )
      : this._queryAll('SELECT * FROM local_credit_customers WHERE is_active = 1 ORDER BY balance_kurus DESC, name ASC');

    let totalReceivableK = 0;
    let totalCustomerCreditK = 0;
    let debtorCount = 0;
    const customers = rows.map((r) => {
      const balK = Number(r.balance_kurus || 0);
      if (balK > 0) { totalReceivableK += balK; debtorCount += 1; }
      else if (balK < 0) { totalCustomerCreditK += Math.abs(balK); }
      let base = {};
      try { base = r.raw_json ? JSON.parse(r.raw_json) : {}; } catch (_) {}
      return {
        ...base,
        id: r.id,
        name: r.name,
        phone: r.phone || '',
        note: r.note || '',
        due_date: r.due_date || base.due_date || null,
        balance_kurus: balK,
        balance: Number((balK / 100).toFixed(2)),
        balance_status: balK > 0 ? 'borclu' : (balK < 0 ? 'alacakli' : 'kapali'),
        _offline_cached: true
      };
    });

    return {
      ok: true,
      offline_cache: true,
      last_sync_at: this.getMeta('last_credit_sync_at') || this.getMeta('last_sync_at'),
      customers,
      summary: {
        customer_count: customers.length,
        debtor_count: debtorCount,
        total_receivable: Number((totalReceivableK / 100).toFixed(2)),
        total_customer_credit: Number((totalCustomerCreditK / 100).toFixed(2)),
        net_receivable: Number(((totalReceivableK - totalCustomerCreditK) / 100).toFixed(2))
      }
    };
  }

  syncCrmCustomersCache(customers) {
    if (!Array.isArray(customers)) return;
    const now = new Date().toISOString();
    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run("DELETE FROM local_crm_customers WHERE cache_key NOT LIKE 'offline_%'");
      const stmt = this.db.prepare(`
        INSERT OR REPLACE INTO local_crm_customers
        (cache_key, id, first_name, last_name, full_name, phone, email, custom_title, note, is_active, raw_json, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
      `);
      for (const c of customers) {
        if (!c || !c.full_name) continue;
        const key = c.id != null ? `crm_${c.id}` : String(c.legacy_key || `name_${c.full_name}`);
        stmt.run([
          key,
          c.id != null ? Number(c.id) : null,
          String(c.first_name || ''),
          String(c.last_name || ''),
          String(c.full_name || ''),
          String(c.phone || ''),
          String(c.email || ''),
          String(c.custom_title || ''),
          String(c.note || ''),
          c.is_active === 0 ? 0 : 1,
          JSON.stringify(c),
          now
        ]);
      }
      stmt.free();
      this.db.run('INSERT OR REPLACE INTO meta_kv (key, value, updated_at) VALUES (?, ?, ?)', ['last_crm_sync_at', now, now]);
      this.db.run('COMMIT');
      this._persist();
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  upsertLocalCrmCustomer(c) {
    if (!c || !c.full_name) return null;
    const now = new Date().toISOString();
    const key = c.id != null ? `crm_${c.id}` : `offline_${String(c.phone || c.full_name).replace(/\W+/g, '_')}`;
    this.db.run(
      `INSERT OR REPLACE INTO local_crm_customers
       (cache_key, id, first_name, last_name, full_name, phone, email, custom_title, note, is_active, raw_json, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)`,
      [
        key,
        c.id != null ? Number(c.id) : null,
        String(c.first_name || ''),
        String(c.last_name || ''),
        String(c.full_name || ''),
        String(c.phone || ''),
        String(c.email || ''),
        String(c.custom_title || ''),
        String(c.note || ''),
        JSON.stringify(c),
        now
      ]
    );
    this._persist();
    return c;
  }

  getLocalCrmCustomers(search = '') {
    const s = String(search || '').trim().toLowerCase();
    const rows = s
      ? this._queryAll(
          'SELECT * FROM local_crm_customers WHERE is_active = 1 AND (LOWER(full_name) LIKE ? OR LOWER(phone) LIKE ? OR LOWER(email) LIKE ?) ORDER BY full_name ASC',
          [`%${s}%`, `%${s}%`, `%${s}%`]
        )
      : this._queryAll('SELECT * FROM local_crm_customers WHERE is_active = 1 ORDER BY full_name ASC');

    const customers = rows.map((r) => {
      let base = {};
      try { base = r.raw_json ? JSON.parse(r.raw_json) : {}; } catch (_) {}
      return {
        ...base,
        id: r.id,
        first_name: r.first_name || base.first_name || '',
        last_name: r.last_name || base.last_name || '',
        full_name: r.full_name,
        phone: r.phone || '',
        email: r.email || '',
        custom_title: r.custom_title || '',
        note: r.note || '',
        _offline_cached: true
      };
    });

    return {
      ok: true,
      offline_cache: true,
      last_sync_at: this.getMeta('last_crm_sync_at') || this.getMeta('last_sync_at'),
      customers,
      count: customers.length
    };
  }

  appendLocalAudit({ action, entityType, entityId = null, oldValue = null, newValue = null, reason = null, actorName = 'Sistem', actorRole = 'patron', eventUuid = null }) {
    const uuid = eventUuid || crypto.randomUUID();
    const now = new Date().toISOString();
    this.db.run(
      `INSERT OR IGNORE INTO local_audit_logs
       (event_uuid, actor_name, actor_role, device_id, action, entity_type, entity_id, old_value, new_value, reason, device_timestamp, synced)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)`,
      [
        uuid,
        String(actorName || 'Sistem'),
        String(actorRole || 'patron'),
        this.deviceId,
        String(action || 'EVENT').toUpperCase(),
        String(entityType || 'system').toLowerCase(),
        entityId != null ? String(entityId) : null,
        oldValue != null ? JSON.stringify(oldValue) : null,
        newValue != null ? JSON.stringify(newValue) : null,
        reason ? String(reason) : null,
        now
      ]
    );
    return uuid;
  }

  enqueueOfflineSale(payload, headers = {}, actor = {}) {
    const opUuid = String(payload.idempotency_key || '').trim() || crypto.randomUUID();
    const existing = this._queryOne('SELECT id, op_uuid, status FROM offline_queue WHERE op_uuid = ?', [opUuid]);
    if (existing) {
      return { deduplicated: true, opUuid, queueId: existing.id };
    }

    const now = new Date().toISOString();
    const enrichedPayload = {
      ...payload,
      idempotency_key: opUuid,
      device_id: this.deviceId,
      device_timestamp: payload.device_timestamp || now
    };

    const items = Array.isArray(payload.items) ? payload.items : [];
    const safeHeaders = this._sanitizeForwardHeaders(headers);

    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run(
        `INSERT INTO offline_queue
         (op_uuid, op_type, method, endpoint, payload_json, headers_json, actor_name, actor_role, device_timestamp, status, created_at)
         VALUES (?, 'sale', 'POST', '/api/sales', ?, ?, ?, ?, ?, 'pending', ?)`,
        [
          opUuid,
          JSON.stringify(enrichedPayload),
          JSON.stringify(safeHeaders),
          String(actor.name || 'Kasiyer'),
          String(actor.role || 'calisan'),
          enrichedPayload.device_timestamp,
          now
        ]
      );

      // Atomic local stock projection
      for (const it of items) {
        const pid = Number(it.product_id || it.id || 0);
        const qty = Number(it.quantity || 0);
        if (pid > 0 && qty > 0) {
          this.db.run(
            'UPDATE local_products SET stock_quantity = MAX(0, stock_quantity - ?), updated_at = ? WHERE id = ?',
            [qty, now, pid]
          );
        }
      }

      // Atomic local veresiye balance projection if credit sale
      const pm = String(payload.payment_method || 'nakit').toLowerCase();
      const creditAmt = Number(payload.credit_amount || (pm === 'veresiye' ? payload.total_amount : 0) || 0);
      const custId = Number(payload.customer_id || 0);
      if (custId > 0 && creditAmt > 0) {
        this.db.run(
          'UPDATE local_credit_customers SET balance_kurus = balance_kurus + ?, updated_at = ? WHERE id = ?',
          [Math.round(creditAmt * 100), now, custId]
        );
      }

      this.appendLocalAudit({
        action: 'OFFLINE_SALE_QUEUED',
        entityType: 'sale',
        entityId: opUuid,
        newValue: {
          op_uuid: opUuid,
          item_count: items.length,
          total_amount: payload.total_amount,
          payment_method: pm,
          customer_id: custId || null
        },
        reason: 'Çevrimdışı satış yerel kuyruğa alındı',
        actorName: actor.name || 'Kasiyer',
        actorRole: actor.role || 'calisan'
      });

      const inserted = this._queryOne('SELECT id FROM offline_queue WHERE op_uuid = ?', [opUuid]);
      this.db.run('COMMIT');
      this._persist();
      return { deduplicated: false, opUuid, queueId: inserted ? inserted.id : null };
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  enqueueOfflineCollection(payload, headers = {}, actor = {}) {
    const opUuid = String(payload.idempotency_key || '').trim() || crypto.randomUUID();
    const existing = this._queryOne('SELECT id, op_uuid FROM offline_queue WHERE op_uuid = ?', [opUuid]);
    if (existing) {
      return { deduplicated: true, opUuid, queueId: existing.id };
    }

    const now = new Date().toISOString();
    const enrichedPayload = {
      ...payload,
      idempotency_key: opUuid,
      device_id: this.deviceId,
      device_timestamp: payload.device_timestamp || now
    };
    const safeHeaders = this._sanitizeForwardHeaders(headers);

    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run(
        `INSERT INTO offline_queue
         (op_uuid, op_type, method, endpoint, payload_json, headers_json, actor_name, actor_role, device_timestamp, status, created_at)
         VALUES (?, 'credit_collection', 'POST', '/api/credit/collections', ?, ?, ?, ?, ?, 'pending', ?)`,
        [
          opUuid,
          JSON.stringify(enrichedPayload),
          JSON.stringify(safeHeaders),
          String(actor.name || 'Kasiyer'),
          String(actor.role || 'calisan'),
          enrichedPayload.device_timestamp,
          now
        ]
      );

      const custId = Number(payload.customer_id || 0);
      const amtK = Math.round(Number(payload.amount || 0) * 100);
      if (custId > 0 && amtK > 0) {
        this.db.run(
          'UPDATE local_credit_customers SET balance_kurus = balance_kurus - ?, updated_at = ? WHERE id = ?',
          [amtK, now, custId]
        );
      }

      this.appendLocalAudit({
        action: 'OFFLINE_COLLECTION_QUEUED',
        entityType: 'credit_collection',
        entityId: opUuid,
        newValue: { op_uuid: opUuid, customer_id: custId, amount: payload.amount, payment_method: payload.payment_method },
        reason: 'Çevrimdışı veresiye tahsilatı yerel kuyruğa alındı',
        actorName: actor.name || 'Kasiyer',
        actorRole: actor.role || 'calisan'
      });

      const inserted = this._queryOne('SELECT id FROM offline_queue WHERE op_uuid = ?', [opUuid]);
      this.db.run('COMMIT');
      this._persist();
      return { deduplicated: false, opUuid, queueId: inserted ? inserted.id : null };
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  enqueueGenericOperation({ opType, method = 'POST', endpoint, payload = {}, headers = {}, actor = {} }) {
    const opUuid = String(payload.idempotency_key || payload.op_uuid || '').trim() || crypto.randomUUID();
    const existing = this._queryOne('SELECT id, op_uuid FROM offline_queue WHERE op_uuid = ?', [opUuid]);
    if (existing) {
      return { deduplicated: true, opUuid, queueId: existing.id };
    }
    const now = new Date().toISOString();
    const enrichedPayload = {
      ...payload,
      idempotency_key: opUuid,
      device_id: this.deviceId,
      device_timestamp: payload.device_timestamp || now
    };
    const safeHeaders = this._sanitizeForwardHeaders(headers);

    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run(
        `INSERT INTO offline_queue
         (op_uuid, op_type, method, endpoint, payload_json, headers_json, actor_name, actor_role, device_timestamp, status, created_at)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)`,
        [
          opUuid,
          String(opType || 'generic'),
          String(method || 'POST').toUpperCase(),
          String(endpoint),
          JSON.stringify(enrichedPayload),
          JSON.stringify(safeHeaders),
          String(actor.name || 'Kullanıcı'),
          String(actor.role || 'calisan'),
          enrichedPayload.device_timestamp,
          now
        ]
      );
      this.appendLocalAudit({
        action: `OFFLINE_${String(opType || 'OP').toUpperCase()}_QUEUED`,
        entityType: String(opType || 'queue'),
        entityId: opUuid,
        newValue: { endpoint, op_uuid: opUuid },
        reason: 'Çevrimdışı işlem kuyruğa eklendi',
        actorName: actor.name || 'Kullanıcı',
        actorRole: actor.role || 'calisan'
      });
      const inserted = this._queryOne('SELECT id FROM offline_queue WHERE op_uuid = ?', [opUuid]);
      this.db.run('COMMIT');
      this._persist();
      return { deduplicated: false, opUuid, queueId: inserted ? inserted.id : null };
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  enqueueNotification({ eventUuid, eventType, title, body, url = '/', tag = 'desktop-event', metadata = {}, isTest = false, coalesceWindowSec = null }) {
    const evType = String(eventType || 'system').trim().toLowerCase();
    // Heartbeat, health, and test events MUST NEVER enter production notification queue
    if (['heartbeat', 'health', 'ping', 'desktop_heartbeat'].includes(evType)) {
      return { ignored: true, reason: 'heartbeat_health_excluded' };
    }
    if (isTest || (metadata && (metadata.is_test || metadata.simulation))) {
      return { ignored: true, reason: 'test_event_excluded' };
    }

    const uuid = String(eventUuid || '').trim() || crypto.randomUUID();
    const existing = this._queryOne('SELECT id, status FROM notification_queue WHERE event_uuid = ?', [uuid]);
    if (existing) return { deduplicated: true, eventUuid: uuid, id: existing.id };

    // Coalesce noisy repeating events (camera/drawer disconnects, sync errors, reconnect bursts)
    const defaultWindows = {
      hardware_disconnected: 300,
      camera_disconnected: 300,
      sync_error: 300,
      internet_reconnected: 180
    };
    const winSec = coalesceWindowSec != null ? Number(coalesceWindowSec) : (defaultWindows[evType] || 0);
    const cleanTag = String(tag || 'desktop-event').slice(0, 60);
    if (winSec > 0) {
      const cutoffIso = new Date(Date.now() - winSec * 1000).toISOString();
      const recentSame = this._queryOne(
        `SELECT id, event_uuid FROM notification_queue
         WHERE event_type = ? AND tag = ? AND created_at >= ? AND status IN ('pending', 'sent')
         ORDER BY id DESC LIMIT 1`,
        [evType, cleanTag, cutoffIso]
      );
      if (recentSame) {
        return { coalesced: true, eventUuid: recentSame.event_uuid, id: recentSame.id };
      }
    }

    const now = new Date().toISOString();
    this.db.run(
      `INSERT INTO notification_queue
       (event_uuid, event_type, title, body, url, tag, metadata_json, status, created_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)`,
      [uuid, evType, String(title), String(body), String(url || '/'), cleanTag, JSON.stringify(metadata || {}), now]
    );
    this._persist();
    return { deduplicated: false, coalesced: false, eventUuid: uuid };
  }

  purgeStaleNotificationsOnStartup(maxAgeHours = 24) {
    const cutoffIso = new Date(Date.now() - Math.max(1, Number(maxAgeHours || 24)) * 3600 * 1000).toISOString();
    const before = this._queryOne("SELECT COUNT(*) AS cnt FROM notification_queue WHERE status = 'pending'");
    this.db.run(
      `UPDATE notification_queue
       SET status = 'expired_on_startup', last_error = 'Eski veya test bildirimi başlangıçta temizlendi'
       WHERE status = 'pending'
         AND (
           created_at < ?
           OR LOWER(COALESCE(event_type, '')) LIKE '%test%'
           OR LOWER(COALESCE(tag, '')) LIKE '%test%'
           OR LOWER(COALESCE(metadata_json, '')) LIKE '%"is_test":true%'
         )`,
      [cutoffIso]
    );
    const after = this._queryOne("SELECT COUNT(*) AS cnt FROM notification_queue WHERE status = 'pending'");
    const purged = Math.max(0, Number((before && before.cnt) || 0) - Number((after && after.cnt) || 0));
    if (purged > 0) this._persist();
    return purged;
  }

  getRecentQueuedSales(limit = 5) {
    const safeLimit = Math.max(1, Math.min(Number(limit || 5), 25));
    const rows = this._queryAll(
      `SELECT id, op_uuid, payload_json, status, last_error, created_at
       FROM offline_queue
       WHERE op_type = 'sale' AND status IN ('pending', 'failed', 'conflict')
       ORDER BY id DESC LIMIT ?`,
      [safeLimit]
    );
    return rows.map((r) => {
      let payload = {};
      try { payload = JSON.parse(r.payload_json || '{}'); } catch (_) {}
      const rawDt = String(payload.sold_at || r.created_at || '').replace('T', ' ');
      let dd = '00';
      let mm = '00';
      if (/^\d{4}-\d{2}-\d{2}/.test(rawDt)) {
        dd = rawDt.slice(8, 10);
        mm = rawDt.slice(5, 7);
      } else {
        const d = new Date();
        dd = String(d.getDate()).padStart(2, '0');
        mm = String(d.getMonth() + 1).padStart(2, '0');
      }
      const seq = String(r.id || 1).padStart(2, '0');
      const items = Array.isArray(payload.items) ? payload.items : [];
      const calcFallbackTotal = Math.round(
        items.reduce((acc, it) => {
          const sub = it.subtotal != null ? Number(it.subtotal) : Number(it.unit_price || 0) * Number(it.quantity || 1);
          return acc + (Number.isFinite(sub) ? sub : 0);
        }, 0) * 100
      ) / 100;
      const resolvedTotal = payload.total_amount != null && Number.isFinite(Number(payload.total_amount))
        ? Math.round(Number(payload.total_amount) * 100) / 100
        : calcFallbackTotal;
      return {
        id: null,
        offline_queue_id: r.id,
        is_queued: true,
        queue_status: r.status,
        queue_error: r.last_error || null,
        entry_type: 'sale',
        idempotency_key: r.op_uuid,
        receipt_no: `${dd}${mm}-OFF-${seq}`,
        sold_at: rawDt,
        channel: payload.channel || 'magaza',
        payment_method: payload.payment_method || 'nakit',
        customer_id: payload.customer_id || null,
        customer_name: payload.customer_name || null,
        total_amount: resolvedTotal,
        item_count: items.length || 1,
        note: payload.note || 'Kuyrukta Bekleyen Satış',
        items,
        synced_to_cloud: 0
      };
    });
  }

  getPendingQueueItems(limit = 50) {
    const nowIso = new Date().toISOString();
    return this._queryAll(
      `SELECT * FROM offline_queue
       WHERE status = 'pending' AND (next_retry_at IS NULL OR next_retry_at <= ?)
       ORDER BY id ASC LIMIT ?`,
      [nowIso, Number(limit || 50)]
    );
  }

  listQueueItems(limit = 100) {
    return this._queryAll(
      'SELECT * FROM offline_queue ORDER BY CASE status WHEN \'conflict\' THEN 0 WHEN \'failed\' THEN 1 WHEN \'pending\' THEN 2 ELSE 3 END, id DESC LIMIT ?',
      [Number(limit || 100)]
    ).map((r) => ({
      ...r,
      payload: this._safeParse(r.payload_json),
      conflict: this._safeParse(r.conflict_details)
    }));
  }

  markQueueSynced(id) {
    const now = new Date().toISOString();
    this.db.run(
      "UPDATE offline_queue SET status = 'synced', synced_at = ?, last_error = NULL WHERE id = ?",
      [now, Number(id)]
    );
    this._persist();
  }

  markQueueRetry(id, retryCount, errorMsg, backoffMs) {
    const nextRetry = new Date(Date.now() + backoffMs).toISOString();
    this.db.run(
      "UPDATE offline_queue SET status = 'pending', retry_count = ?, next_retry_at = ?, last_error = ? WHERE id = ?",
      [Number(retryCount), nextRetry, String(errorMsg || '').slice(0, 400), Number(id)]
    );
    this._persist();
  }

  markQueueConflict(id, errorMsg, conflictDetails) {
    this.db.run(
      "UPDATE offline_queue SET status = 'conflict', last_error = ?, conflict_details = ? WHERE id = ?",
      [String(errorMsg || '').slice(0, 400), JSON.stringify(conflictDetails || {}), Number(id)]
    );
    this._persist();
  }

  markQueueFailed(id, retryCount, errorMsg) {
    this.db.run(
      "UPDATE offline_queue SET status = 'failed', retry_count = ?, last_error = ? WHERE id = ?",
      [Number(retryCount), String(errorMsg || '').slice(0, 400), Number(id)]
    );
    this._persist();
  }

  retryQueueItem(id) {
    this.db.run(
      "UPDATE offline_queue SET status = 'pending', retry_count = 0, next_retry_at = NULL, last_error = NULL WHERE id = ? AND status IN ('failed', 'conflict')",
      [Number(id)]
    );
    this._persist();
  }

  cancelQueueItemByUuidOrId(keyOrId, actor = {}, reason = 'Kullanıcı tarafından iptal edildi') {
    const raw = String(keyOrId == null ? '' : keyOrId).trim();
    if (!raw) return { ok: false, cancelled: false };
    const numId = /^\d+$/.test(raw) ? Number(raw) : -1;
    const item = this._queryOne(
      `SELECT * FROM offline_queue
       WHERE (op_uuid = ? OR id = ?) AND status IN ('pending', 'failed', 'conflict')
       LIMIT 1`,
      [raw, numId]
    );
    if (!item) return { ok: true, cancelled: false };

    const now = new Date().toISOString();
    let payload = {};
    try { payload = JSON.parse(item.payload_json || '{}'); } catch (_) {}

    this.db.run('BEGIN TRANSACTION');
    try {
      this.db.run(
        "UPDATE offline_queue SET status = 'cancelled', last_error = ? WHERE id = ?",
        [String(reason || 'Kullanıcı iptali').slice(0, 300), Number(item.id)]
      );

      // Revert local stock & veresiye balance projection for cancelled offline sale
      if (item.op_type === 'sale') {
        const items = Array.isArray(payload.items) ? payload.items : [];
        for (const it of items) {
          const pid = Number(it.product_id || it.id || 0);
          const qty = Number(it.quantity || 0);
          if (pid > 0 && qty > 0) {
            this.db.run(
              'UPDATE local_products SET stock_quantity = stock_quantity + ?, updated_at = ? WHERE id = ?',
              [qty, now, pid]
            );
          }
        }
        const pm = String(payload.payment_method || 'nakit').toLowerCase();
        const creditAmt = Number(payload.credit_amount || (pm === 'veresiye' ? payload.total_amount : 0) || 0);
        const custId = Number(payload.customer_id || 0);
        if (custId > 0 && creditAmt > 0) {
          this.db.run(
            'UPDATE local_credit_customers SET balance_kurus = balance_kurus - ?, updated_at = ? WHERE id = ?',
            [Math.round(creditAmt * 100), now, custId]
          );
        }
      }

      this.appendLocalAudit({
        action: 'OFFLINE_SALE_CANCELLED',
        entityType: 'offline_queue',
        entityId: item.op_uuid,
        oldValue: { status: item.status, op_type: item.op_type, total_amount: payload.total_amount || null },
        newValue: { status: 'cancelled' },
        reason,
        actorName: actor.name || 'Kullanıcı',
        actorRole: actor.role || 'patron'
      });

      this.db.run('COMMIT');
      this._persist();
      return { ok: true, cancelled: true, id: item.id, opUuid: item.op_uuid };
    } catch (err) {
      try { this.db.run('ROLLBACK'); } catch (_) {}
      throw err;
    }
  }

  dismissConflictItem(id, actor = {}, reason = 'Yönetici tarafından kapatıldı') {
    const item = this._queryOne('SELECT * FROM offline_queue WHERE id = ?', [Number(id)]);
    if (!item) return false;
    this.db.run(
      "UPDATE offline_queue SET status = 'dismissed', last_error = ? WHERE id = ?",
      [String(reason || 'Yönetici iptali'), Number(id)]
    );
    this.appendLocalAudit({
      action: 'OFFLINE_CONFLICT_DISMISSED',
      entityType: 'offline_queue',
      entityId: item.op_uuid,
      oldValue: { status: item.status, endpoint: item.endpoint },
      newValue: { status: 'dismissed' },
      reason,
      actorName: actor.name || 'Patron',
      actorRole: actor.role || 'patron'
    });
    this._persist();
    return true;
  }

  getPendingNotifications(limit = 30) {
    return this._queryAll(
      "SELECT * FROM notification_queue WHERE status = 'pending' ORDER BY id ASC LIMIT ?",
      [Number(limit || 30)]
    );
  }

  markNotificationSent(id) {
    const now = new Date().toISOString();
    this.db.run(
      "UPDATE notification_queue SET status = 'sent', sent_at = ?, last_error = NULL WHERE id = ?",
      [now, Number(id)]
    );
    this._persist();
  }

  markNotificationFailed(id, retryCount, errMsg) {
    const status = retryCount >= 8 ? 'failed' : 'pending';
    this.db.run(
      'UPDATE notification_queue SET status = ?, retry_count = ?, last_error = ? WHERE id = ?',
      [status, Number(retryCount), String(errMsg || '').slice(0, 300), Number(id)]
    );
    this._persist();
  }

  getQueueCounts() {
    const rows = this._queryAll('SELECT status, COUNT(*) AS cnt FROM offline_queue GROUP BY status');
    const map = { pending: 0, failed: 0, conflict: 0, synced: 0, dismissed: 0 };
    for (const r of rows) {
      map[r.status] = Number(r.cnt || 0);
    }
    const notifPending = this._queryOne("SELECT COUNT(*) AS cnt FROM notification_queue WHERE status = 'pending'");
    const localProdCount = this._queryOne('SELECT COUNT(*) AS cnt FROM local_products WHERE is_active = 1');
    const localCustCount = this._queryOne('SELECT COUNT(*) AS cnt FROM local_credit_customers WHERE is_active = 1');
    return {
      pending: map.pending,
      failed: map.failed,
      conflict: map.conflict,
      synced: map.synced,
      pendingNotifications: notifPending ? Number(notifPending.cnt || 0) : 0,
      cachedProducts: localProdCount ? Number(localProdCount.cnt || 0) : 0,
      cachedCreditCustomers: localCustCount ? Number(localCustCount.cnt || 0) : 0,
      lastSyncAt: this.getMeta('last_sync_at'),
      lastProductsSyncAt: this.getMeta('last_products_sync_at')
    };
  }

  getLocalAuditLogs(limit = 100) {
    return this._queryAll('SELECT * FROM local_audit_logs ORDER BY id DESC LIMIT ?', [Number(limit || 100)]);
  }

  recordHardwareEvent({ hardwareType, eventType, severity = 'info', payload = {} }) {
    const uuid = crypto.randomUUID();
    const now = new Date().toISOString();
    this.db.run(
      `INSERT INTO local_hardware_events (event_uuid, hardware_type, event_type, severity, payload_json, device_timestamp, synced)
       VALUES (?, ?, ?, ?, ?, ?, 0)`,
      [uuid, String(hardwareType), String(eventType), String(severity), JSON.stringify(payload || {}), now]
    );
    this._persist();
    return uuid;
  }

  _sanitizeForwardHeaders(headers) {
    const allow = ['authorization', 'x-gate-token', 'x-actor-name', 'content-type'];
    const out = {};
    for (const [k, v] of Object.entries(headers || {})) {
      if (allow.includes(k.toLowerCase()) && typeof v === 'string') {
        out[k] = v;
      }
    }
    return out;
  }

  _safeParse(str) {
    if (!str) return null;
    try { return JSON.parse(str); } catch (_) { return str; }
  }

  close() {
    if (this.db) {
      try { this._persist(); } catch (_) {}
      try { this.db.close(); } catch (_) {}
      this.db = null;
      this.ready = false;
    }
  }
}

module.exports = {
  SqliteOfflineStore
};
