'use strict';

const http = require('http');
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { Readable } = require('stream');

const GALLUS_BACKENDS = new Set([
  'https://stok-satis-takip-3g6s.onrender.com',
  'https://stok-satis-takip.onrender.com'
]);
const UNAVAILABLE = new Set([502, 503, 504]);

const MIME_TYPES = {
  '.html': 'text/html; charset=utf-8',
  '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8',
  '.json': 'application/json; charset=utf-8',
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.svg': 'image/svg+xml',
  '.ico': 'image/x-icon',
  '.txt': 'text/plain; charset=utf-8',
  '.woff2': 'font/woff2'
};

// Security: Actions strictly prohibited while offline (Section 7)
const OFFLINE_FORBIDDEN_PATTERNS = [
  { method: 'POST', pattern: /^\/api\/auth\/register/i, reason: 'İnternet yokken yeni kullanıcı/yönetici oluşturulamaz.' },
  { method: 'POST', pattern: /^\/api\/staff\/accounts/i, reason: 'İnternet yokken personel yetkileri değiştirilemez.' },
  { method: 'PUT', pattern: /^\/api\/staff\/accounts/i, reason: 'İnternet yokken personel yetkileri değiştirilemez.' },
  { method: 'POST', pattern: /^\/api\/firebase\//i, reason: 'İnternet yokken güvenlik/Firebase ayarları değiştirilemez.' },
  { method: 'POST', pattern: /^\/api\/settings\//i, reason: 'İnternet yokken sistem güvenlik ayarları değiştirilemez.' },
  { method: 'POST', pattern: /^\/api\/credit\/customers\/merge/i, reason: 'İnternet yokken müşteri hesapları birleştirilemez.' },
  { method: 'POST', pattern: /^\/api\/credit\/customers\/\d+\/archive/i, reason: 'İnternet yokken müşteri hesapları arşivlenemez.' },
  { method: 'POST', pattern: /^\/api\/day\/reopen/i, reason: 'İnternet yokken kapanan gün yeniden açılamaz.' }
];

const OFFLINE_SESSION_TTL_MS = 14 * 24 * 60 * 60 * 1000; // 14 days offline session validity

function readRequestBody(req, maxBytes = 10 * 1024 * 1024) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    req.on('data', (chunk) => {
      total += chunk.length;
      if (total > maxBytes) {
        reject(new Error('PAYLOAD_TOO_LARGE'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks)));
    req.on('error', reject);
  });
}

class LocalDesktopServer {
  constructor(options = {}) {
    this.distDir = options.distDir;
    this.store = options.store;
    this.settingsStore = options.settingsStore;
    this.wakeUpService = options.wakeUpService;
    this.syncWorker = options.syncWorker;
    this.hardwareManager = options.hardwareManager || null;
    this.localBackendManager = options.localBackendManager || null;
    this.sharedOfflineSessionsPath = options.sharedOfflineSessionsPath || null;
    this.fetchImpl = options.fetchImpl || global.fetch;
    this.preferredPort = options.preferredPort || 18420;
    this.isDev = Boolean(options.isDev);

    this.server = null;
    this.port = null;
    this.origin = null;
    this._lastAuthHeaders = {};
    this._archiveAttempts = new Map();
    this._archiveRunning = new Set();
  }

  getAuthHeaders() {
    return { ...this._lastAuthHeaders };
  }

  _captureAuthHeaders(req) {
    const gateToken = req.headers['x-gate-token'] || this._extractCookie(req.headers.cookie, 'stok_gate_token');
    const auth = req.headers.authorization;
    const actorName = req.headers['x-actor-name'];
    if (gateToken) this._lastAuthHeaders['X-Gate-Token'] = String(gateToken);
    if (auth) this._lastAuthHeaders.Authorization = String(auth);
    if (actorName) this._lastAuthHeaders['X-Actor-Name'] = String(actorName);
  }

  _extractCookie(cookieHeader, name) {
    if (!cookieHeader) return '';
    const parts = String(cookieHeader).split(';');
    for (const part of parts) {
      const idx = part.indexOf('=');
      if (idx > 0 && part.slice(0, idx).trim() === name) {
        return decodeURIComponent(part.slice(idx + 1).trim());
      }
    }
    return '';
  }

  _buildCspHeader() {
    return [
      "default-src 'self'",
      "script-src 'self' 'unsafe-inline' https://unpkg.com",
      "style-src 'self' 'unsafe-inline'",
      "img-src 'self' data: blob: https://stok-satis-takip-3g6s.onrender.com",
      "connect-src 'self' https://stok-satis-takip-3g6s.onrender.com http://127.0.0.1:* http://localhost:*",
      "font-src 'self' data:",
      "media-src 'self' blob:",
      "object-src 'none'",
      "base-uri 'self'",
      "frame-ancestors 'self'"
    ].join('; ');
  }

  _sendJson(res, statusCode, payload, extraHeaders = {}) {
    const body = Buffer.from(JSON.stringify(payload), 'utf8');
    res.writeHead(statusCode, {
      'Content-Type': 'application/json; charset=utf-8',
      'Content-Length': body.length,
      'Cache-Control': 'no-store, no-cache, must-revalidate',
      'X-Content-Type-Options': 'nosniff',
      'X-Frame-Options': 'SAMEORIGIN',
      'Cross-Origin-Resource-Policy': 'same-origin',
      ...extraHeaders
    });
    res.end(body);
  }

  _serveStaticFile(req, res, urlPath) {
    let rel = urlPath === '/' ? 'index.html' : urlPath.replace(/^\/+/, '');
    if (rel.startsWith('static/')) {
      rel = rel.slice('static/'.length);
    }
    // Path traversal guard
    const safeRel = path.normalize(rel).replace(/^(\.\.(\/|\\|$))+/, '');
    const fullPath = path.resolve(this.distDir, safeRel);
    if (!fullPath.startsWith(path.resolve(this.distDir))) {
      this._sendJson(res, 403, { ok: false, message: 'Forbidden' });
      return;
    }
    if (!fs.existsSync(fullPath) || !fs.statSync(fullPath).isFile()) {
      res.writeHead(404, { 'Content-Type': 'text/plain; charset=utf-8' });
      res.end('Not Found');
      return;
    }

    const ext = path.extname(fullPath).toLowerCase();
    const mime = MIME_TYPES[ext] || 'application/octet-stream';
    const data = fs.readFileSync(fullPath);
    const headers = {
      'Content-Type': mime,
      'Content-Length': data.length,
      'X-Content-Type-Options': 'nosniff',
      'X-Frame-Options': 'SAMEORIGIN',
      'Referrer-Policy': 'strict-origin-when-cross-origin',
      'Cross-Origin-Resource-Policy': 'same-origin',
      'Cache-Control': ext === '.html' || ext === '.js' ? 'no-store, no-cache' : 'public, max-age=86400'
    };
    if (ext === '.html') {
      headers['Content-Security-Policy'] = this._buildCspHeader();
    }
    res.writeHead(200, headers);
    res.end(data);
  }

  _readSharedOfflineSessions() {
    if (!this.sharedOfflineSessionsPath) return {};
    try {
      if (!fs.existsSync(this.sharedOfflineSessionsPath)) return {};
      const parsed = JSON.parse(fs.readFileSync(this.sharedOfflineSessionsPath, 'utf8'));
      return (parsed && typeof parsed === 'object') ? parsed : {};
    } catch (_) {
      return {};
    }
  }

  _writeSharedOfflineSessions(sessions) {
    if (!this.sharedOfflineSessionsPath) return;
    let tmp = null;
    try {
      const dir = path.dirname(this.sharedOfflineSessionsPath);
      fs.mkdirSync(dir, { recursive: true });
      tmp = `${this.sharedOfflineSessionsPath}.tmp.${process.pid}.${Date.now()}`;
      fs.writeFileSync(tmp, JSON.stringify(sessions, null, 2), 'utf8');
      fs.renameSync(tmp, this.sharedOfflineSessionsPath);
      tmp = null;
    } catch (_) {
      if (tmp) {
        try { fs.unlinkSync(tmp); } catch (__) {}
      }
      // Best-effort mirror across Windows profiles
    }
  }

  _saveOfflinePinSession(pin, respJson) {
    if (!pin || !respJson || !respJson.ok || !respJson.token) return;
    const salt = crypto.randomBytes(16).toString('hex');
    const pinHash = crypto.scryptSync(String(pin), salt, 32).toString('hex');
    const existingRaw = this.settingsStore.getSecret('offline_pin_sessions');
    let sessions = {};
    if (existingRaw) {
      try { sessions = JSON.parse(existingRaw) || {}; } catch (_) { sessions = {}; }
    }
    const roleKey = `${respJson.role || 'calisan'}:${(respJson.actor_name || 'user').toLowerCase()}`;
    const entry = {
      salt,
      pinHash,
      token: respJson.token,
      role: respJson.role || 'calisan',
      actor_name: respJson.actor_name || 'Kullanıcı',
      is_master: Boolean(respJson.is_master),
      permissions: Array.isArray(respJson.permissions) ? respJson.permissions : [],
      expiresAt: Date.now() + OFFLINE_SESSION_TTL_MS,
      savedAt: new Date().toISOString()
    };
    sessions[roleKey] = entry;
    this.settingsStore.setSecret('offline_pin_sessions', JSON.stringify(sessions));

    if (this.sharedOfflineSessionsPath) {
      const shared = this._readSharedOfflineSessions();
      shared[roleKey] = entry;
      this._writeSharedOfflineSessions(shared);
    }
  }

  _matchOfflineSessionEntry(pin, sessions) {
    if (!sessions || typeof sessions !== 'object') return null;
    const now = Date.now();
    for (const entry of Object.values(sessions)) {
      if (!entry || !entry.salt || !entry.pinHash) continue;
      if (Number(entry.expiresAt || 0) < now) continue;
      try {
        const calc = crypto.scryptSync(String(pin), entry.salt, 32).toString('hex');
        if (crypto.timingSafeEqual(Buffer.from(calc, 'hex'), Buffer.from(entry.pinHash, 'hex'))) {
          // Offline permissions are strictly bounded (never allow admin user/role mutation offline)
          const restrictedPerms = (entry.permissions || []).filter(
            (p) => !['users:manage', 'settings:manage', 'day:reopen'].includes(p)
          );
          return {
            ok: true,
            offline_auth: true,
            token: entry.token,
            role: entry.role,
            is_master: Boolean(entry.is_master),
            actor_name: entry.actor_name,
            permissions: restrictedPerms,
            offline_expires_at: new Date(entry.expiresAt).toISOString(),
            message: `Çevrimdışı oturum doğrulandı (${entry.actor_name}). Yetkiler çevrimdışı güvenlik sınırındadır.`
          };
        }
      } catch (_) {}
    }
    return null;
  }

  _verifyOfflinePin(pin) {
    const raw = this.settingsStore.getSecret('offline_pin_sessions');
    if (raw) {
      try {
        const hit = this._matchOfflineSessionEntry(pin, JSON.parse(raw) || {});
        if (hit) return hit;
      } catch (_) {}
    }
    if (this.sharedOfflineSessionsPath) {
      const sharedHit = this._matchOfflineSessionEntry(pin, this._readSharedOfflineSessions());
      if (sharedHit) return sharedHit;
    }
    return null;
  }

  _mergeQueuedSalesIntoRecent(baseSales = [], limit = 5) {
    const safeLimit = Math.max(1, Math.min(Number(limit || 5), 50));
    const serverSales = Array.isArray(baseSales) ? baseSales : [];
    const queuedSales = this.store && typeof this.store.getRecentQueuedSales === 'function'
      ? this.store.getRecentQueuedSales(safeLimit)
      : [];
    const seenKeys = new Set(
      serverSales
        .map((s) => s && s.idempotency_key ? String(s.idempotency_key) : '')
        .filter(Boolean)
    );
    const freshQueued = queuedSales.filter((q) => !q.idempotency_key || !seenKeys.has(String(q.idempotency_key)));
    return [...freshQueued, ...serverSales].slice(0, safeLimit);
  }

  _handleOfflineReadFallback(pathname, searchParams, res) {
    const lastSync = this.store.getMeta('last_sync_at') || null;
    const hdrs = {
      'X-Gallus-Offline-Cache': '1',
      ...(lastSync ? { 'X-Gallus-Last-Sync': lastSync } : {})
    };

    if (pathname === '/api/products') {
      const search = searchParams.get('search') || '';
      const products = this.store.getLocalProducts(search);
      this._sendJson(res, 200, {
        ok: true,
        offline_cache: true,
        last_sync_at: lastSync,
        stock_warning: 'İnternet bağlantısı yok: stoklar son senkronizasyon anına ve yerel satışlara aittir.',
        products
      }, hdrs);
      return true;
    }

    const barcodeMatch = pathname.match(/^\/api\/products\/barcode\/(.+)$/);
    if (barcodeMatch) {
      const prod = this.store.getLocalProductByBarcode(decodeURIComponent(barcodeMatch[1]));
      if (prod) {
        this._sendJson(res, 200, { ok: true, offline_cache: true, last_sync_at: lastSync, product: prod }, hdrs);
      } else {
        this._sendJson(res, 404, { ok: false, offline_cache: true, message: 'Barkod yerel önbellekte bulunamadı.' }, hdrs);
      }
      return true;
    }

    if (pathname === '/api/credit/customers') {
      const search = searchParams.get('search') || '';
      this._sendJson(res, 200, this.store.getLocalCreditCustomers(search), hdrs);
      return true;
    }

    if (pathname === '/api/crm/customers') {
      const search = searchParams.get('search') || '';
      this._sendJson(res, 200, this.store.getLocalCrmCustomers(search), hdrs);
      return true;
    }

    if (pathname === '/api/gate/status') {
      const cached = this.store.getCachedResponse('GET:/api/gate/status');
      if (cached && cached.data) {
        this._sendJson(res, 200, { ...cached.data, offline_cache: true }, hdrs);
        return true;
      }
    }

    const cacheKey = `GET:${pathname}${searchParams.toString() ? '?' + searchParams.toString() : ''}`;
    const cached = this.store.getCachedResponse(cacheKey) || this.store.getCachedResponse(`GET:${pathname}`);
    if (pathname === '/api/sales/recent') {
      const limit = Number(searchParams.get('limit') || 5);
      const baseSales = (cached && cached.data && Array.isArray(cached.data.sales)) ? cached.data.sales : [];
      const merged = this._mergeQueuedSalesIntoRecent(baseSales, limit);
      this._sendJson(res, 200, {
        ...(cached && cached.data ? cached.data : { ok: true, has_firebase: false }),
        ok: true,
        offline_cache: true,
        last_sync_at: (cached && cached.updatedAt) || lastSync,
        sales: merged
      }, hdrs);
      return true;
    }
    if (cached && cached.data) {
      this._sendJson(res, 200, { ...cached.data, offline_cache: true, last_sync_at: cached.updatedAt }, hdrs);
      return true;
    }

    return false;
  }

  _handleOfflineWriteFallback(req, pathname, bodyBuf, res) {
    const method = (req.method || 'POST').toUpperCase();
    for (const rule of OFFLINE_FORBIDDEN_PATTERNS) {
      if (rule.method === method && rule.pattern.test(pathname)) {
        this.store.appendLocalAudit({
          action: 'OFFLINE_FORBIDDEN_ACTION',
          entityType: 'security',
          entityId: pathname,
          reason: rule.reason,
          actorName: req.headers['x-actor-name'] || 'Kullanıcı',
          actorRole: 'unknown'
        });
        this._sendJson(res, 503, {
          ok: false,
          offline_blocked: true,
          message: `🔒 ${rule.reason}`
        });
        return true;
      }
    }

    let payload = {};
    try { payload = bodyBuf.length ? JSON.parse(bodyBuf.toString('utf8')) : {}; } catch (_) { payload = {}; }
    const actor = {
      name: req.headers['x-actor-name'] || 'Kasiyer',
      role: req.headers['x-actor-role'] || 'calisan'
    };

    if (method === 'POST' && pathname === '/api/gate/verify') {
      const verified = this._verifyOfflinePin(payload.pin || '');
      if (verified) {
        this.store.appendLocalAudit({
          action: 'OFFLINE_AUTH_LOGIN',
          entityType: 'security',
          entityId: 'gate',
          newValue: { actor_name: verified.actor_name, role: verified.role },
          reason: 'Çevrimdışı süreli oturum girişi',
          actorName: verified.actor_name,
          actorRole: verified.role
        });
        this._lastAuthHeaders['X-Gate-Token'] = verified.token;
        this._sendJson(res, 200, verified, {
          'Set-Cookie': `stok_gate_token=${verified.token}; Path=/; Max-Age=86400; SameSite=Lax`
        });
        return true;
      }
      this._sendJson(res, 503, {
        ok: false,
        offline_auth_unavailable: true,
        message: 'Bulut giriş sunucusu (Render) yanıt vermedi (uyanıyor olabilir) ve bu PIN için kayıtlı çevrimdışı oturum bulunamadı. 30-60 sn bekleyip tekrar deneyin.'
      });
      return true;
    }

    if (method === 'POST' && pathname === '/api/sales') {
      const qRes = this.store.enqueueOfflineSale(payload, req.headers, actor);
      const nowD = new Date();
      const dd = String(nowD.getDate()).padStart(2, '0');
      const mm = String(nowD.getMonth() + 1).padStart(2, '0');
      const offSeq = String(qRes.queueId || 1).padStart(2, '0');
      const offReceiptNo = `${dd}${mm}-OFF-${offSeq}`;
      const cachedRecent = this.store.getCachedResponse('GET:/api/sales/recent?limit=5') || this.store.getCachedResponse('GET:/api/sales/recent');
      const baseRecent = (cachedRecent && cachedRecent.data && Array.isArray(cachedRecent.data.sales)) ? cachedRecent.data.sales : [];
      const mergedRecent = this._mergeQueuedSalesIntoRecent(baseRecent, 5);
      if (this.hardwareManager && this.hardwareManager.camera) {
        const itemsTxt = Array.isArray(payload.items)
          ? payload.items.slice(0, 4).map((i) => `${i.product_name || 'Ürün'} x${i.quantity || 1}`).join(', ')
          : '';
        this.hardwareManager.camera.notifySale({
          sale_id: `OFFLINE-${qRes.queueId || 1}`,
          receipt_no: offReceiptNo,
          customer_name: payload.customer_name || '',
          total_amount: Number(payload.total_amount || 0),
          payment_method: payload.payment_method || 'nakit',
          items_summary: itemsTxt
        }).catch(() => {});
      }
      this._sendJson(res, 200, {
        ok: true,
        offline_queued: true,
        queued_offline: true,
        deduplicated: qRes.deduplicated,
        idempotency_key: qRes.opUuid,
        queue_id: qRes.queueId,
        sale_id: `OFFLINE-${qRes.queueId || qRes.opUuid.slice(0, 8)}`,
        receipt_no: offReceiptNo,
        recent_sales: mergedRecent,
        message: qRes.deduplicated
          ? 'ℹ️ Bu çevrimdışı satış zaten yerel kuyrukta kayıtlı (mükerrer kayıt engellendi).'
          : '📦 İnternet yok — satış yerel SQLite kuyruğuna güvenle kaydedildi, bağlantı gelince otomatik senkronize edilecek.'
      });
      return true;
    }

    if (method === 'POST' && pathname === '/api/credit/collections') {
      const qRes = this.store.enqueueOfflineCollection(payload, req.headers, actor);
      this._sendJson(res, 200, {
        ok: true,
        offline_queued: true,
        deduplicated: qRes.deduplicated,
        idempotency_key: qRes.opUuid,
        queue_id: qRes.queueId,
        message: qRes.deduplicated
          ? 'ℹ️ Bu tahsilat zaten yerel kuyrukta kayıtlı.'
          : '📦 Çevrimdışı tahsilat yerel kuyruğa kaydedildi; bağlantı geldiğinde senkronize edilecek.'
      });
      return true;
    }

    if (method === 'POST' && pathname === '/api/crm/customers') {
      const fName = String(payload.first_name || '').trim();
      const lName = String(payload.last_name || '').trim();
      const fullName = String(payload.full_name || `${fName} ${lName}`).trim();
      const phone = String(payload.phone || '').trim();
      if (!fullName || !phone) {
        this._sendJson(res, 400, { ok: false, message: 'Müşteri adı soyadı ve telefon numarası zorunludur!' });
        return true;
      }
      const qRes = this.store.enqueueGenericOperation({
        opType: 'crm_customer_create',
        method: 'POST',
        endpoint: '/api/crm/customers',
        payload,
        headers: req.headers,
        actor
      });
      const localCust = this.store.upsertLocalCrmCustomer({
        id: null,
        first_name: fName,
        last_name: lName,
        full_name: fullName,
        phone,
        email: String(payload.email || '').trim(),
        custom_title: String(payload.custom_title || '').trim(),
        tags: Array.isArray(payload.tags) ? payload.tags : [],
        note: String(payload.note || '').trim(),
        source: 'pos_offline'
      });
      this._sendJson(res, 200, {
        ok: true,
        offline_queued: true,
        queue_id: qRes.queueId,
        customer: localCust,
        message: `📦 İnternet yok — '${fullName}' yerel rehbere kaydedildi, bağlantı gelince Firebase'e senkronize edilecek.`
      });
      return true;
    }

    if (method === 'POST' && pathname === '/api/cash-day/midday/check-blind') {
      this._sendJson(res, 200, {
        ok: true,
        has_difference: false,
        offline_mode: true,
        message: 'Çevrimdışı modda kör sayım kaydedilmeye hazır.'
      });
      return true;
    }

    if (
      method === 'POST' &&
      (
        pathname === '/api/stock-counts/submit' ||
        pathname === '/api/cash-day/open' ||
        pathname === '/api/cash-day/close' ||
        pathname === '/api/cash-day/midday/close' ||
        pathname === '/api/cash-day/midday/snooze' ||
        pathname === '/api/cash-day/drawer-transfer' ||
        pathname === '/api/cash-day/drawer-transfer/snooze'
      )
    ) {
      const opType = pathname.includes('stock-counts') ? 'blind_stock_count' : 'cash_day';
      const qRes = this.store.enqueueGenericOperation({ opType, method, endpoint: pathname, payload, headers: req.headers, actor });
      // Update local cached cash-day summary immediately so closing & reopening the app never re-prompts!
      this._patchCachedCashSummaryForOfflineAction(pathname, payload, actor);
      const msg = pathname === '/api/cash-day/midday/close'
        ? '☀️ Öğle durumu yerel önbelleğe ve kuyruğa kaydedildi; sunucu erişildiğinde otomatik işlenecek.'
        : (pathname === '/api/cash-day/midday/snooze'
          ? '⏰ Öğle durumu 10 dakika ertelendi.'
          : (pathname === '/api/cash-day/drawer-transfer'
            ? '⬇️ Alt çekmece bütün para aktarımı kaydedildi; bağlantı gelince senkronize edilecek.'
            : '📦 İşlem yerel SQLite kuyruğuna alındı; internet bağlantısı gelince otomatik gönderilecek.'));
      this._sendJson(res, 200, {
        ok: true,
        offline_queued: true,
        deduplicated: qRes.deduplicated,
        idempotency_key: qRes.opUuid,
        queue_id: qRes.queueId,
        midday: pathname === '/api/cash-day/midday/close' ? { status: 'completed', is_completed: true, should_prompt: false } : undefined,
        message: msg
      });
      return true;
    }

    if (method === 'POST' && pathname === '/api/notifications/dispatch') {
      const nRes = this.store.enqueueNotification({
        eventUuid: payload.event_uuid,
        eventType: payload.event_type || 'desktop_event',
        title: payload.title || 'Gallus Mama POS Bildirimi',
        body: payload.body || '',
        url: payload.url || '/',
        tag: payload.tag || 'desktop-event',
        metadata: payload.metadata || {}
      });
      this._sendJson(res, 200, { ok: true, offline_queued: true, ...nRes });
      return true;
    }

    this._sendJson(res, 503, {
      ok: false,
      offline: true,
      message: '⚠️ Sunucuya şu an ulaşılamıyor. Bu işlem çevrimdışı modda desteklenmiyor; bağlantı sağlandığında tekrar deneyiniz.'
    });
    return true;
  }

  _patchCachedCashSummaryForOfflineAction(pathname, payload = {}, actor = {}) {
    if (!this.store) return;
    try {
      const cached = this.store.getCachedResponse('GET:/api/cash-day/summary');
      if (!cached || !cached.data || !cached.data.summary) return;
      const nextData = JSON.parse(JSON.stringify(cached.data));
      const s = nextData.summary;
      const nowIso = new Date().toISOString().replace('T', ' ').slice(0, 19);
      if (pathname === '/api/cash-day/midday/close') {
        const lVal = Number(payload.lower_drawer_cash || 0);
        const uVal = Number(payload.upper_drawer_cash || 0);
        s.midday = {
          ...(s.midday || {}),
          status: 'completed',
          is_completed: true,
          should_prompt: false,
          is_snoozed: false,
          closed_at: nowIso,
          closed_by: actor.name || 'Kullanıcı',
          lower_drawer_cash: lVal,
          upper_drawer_cash: uVal,
          counted_cash: Number(payload.counted_cash || (lVal + uVal))
        };
        if (s.day) {
          s.day.midday_status = 'completed';
          s.day.midday_closed_at = nowIso;
          s.day.midday_lower_drawer_cash = lVal;
          s.day.midday_upper_drawer_cash = uVal;
        }
        s.midday_lower_drawer_cash = lVal;
        if (typeof s.expected_cash === 'number') {
          s.expected_cash = Math.round((s.expected_cash - lVal) * 100) / 100;
        }
      } else if (pathname === '/api/cash-day/midday/snooze') {
        const mins = Number(payload.minutes || 10);
        s.midday = {
          ...(s.midday || {}),
          is_snoozed: true,
          should_prompt: false,
          snooze_remaining_seconds: mins * 60
        };
      } else if (pathname === '/api/cash-day/drawer-transfer') {
        const tfAmt = Number(payload.transfer_amount || 0);
        s.intraday_lower_drawer_cash = Math.round((Number(s.intraday_lower_drawer_cash || 0) + tfAmt) * 100) / 100;
        if (typeof s.expected_cash === 'number') {
          s.expected_cash = Math.round((s.expected_cash - tfAmt) * 100) / 100;
        }
        const lim = Number(s.upper_drawer_limit || 600);
        s.upper_drawer_alert = {
          ...(s.upper_drawer_alert || {}),
          limit_tl: lim,
          exceeded: Number(s.expected_cash || 0) > lim + 0.005,
          should_prompt: false
        };
      } else if (pathname === '/api/cash-day/close') {
        s.is_closed = true;
        s.is_open = false;
        if (s.day) s.day.status = 'closed';
      } else if (pathname === '/api/cash-day/open') {
        s.is_open = true;
        s.is_closed = false;
        s.opening_amount = Number(payload.opening_amount || 0);
      }
      this.store.cacheResponse('GET:/api/cash-day/summary', '/api/cash-day/summary', nextData);
    } catch (_) {}
  }

  _updateLocalCacheFromResponse(pathname, searchParams, jsonData) {
    if (!jsonData || typeof jsonData !== 'object') return;
    try {
      if (pathname === '/api/products' && !searchParams.get('search') && Array.isArray(jsonData.products)) {
        this.store.syncProductsCache(jsonData.products);
      } else if (pathname === '/api/credit/customers' && !searchParams.get('search') && Array.isArray(jsonData.customers)) {
        this.store.syncCreditCustomersCache(jsonData.customers);
      } else if (pathname === '/api/crm/customers' && !searchParams.get('search') && Array.isArray(jsonData.customers)) {
        this.store.syncCrmCustomersCache(jsonData.customers);
      } else if (
        pathname === '/api/categories' ||
        pathname === '/api/cash-day/status' ||
        pathname === '/api/cash-day/summary' ||
        pathname === '/api/sales/recent' ||
        pathname === '/api/gate/status' ||
        pathname === '/api/info' ||
        pathname === '/api/auth/stores' ||
        pathname === '/api/settings/store-hours' ||
        pathname === '/api/settings/cash-drawer-limit' ||
        pathname === '/api/printer/settings' ||
        pathname === '/api/notifications/preferences' ||
        pathname === '/api/reports/day-shifts-summary'
      ) {
        const key = `GET:${pathname}${searchParams.toString() ? '?' + searchParams.toString() : ''}`;
        this.store.cacheResponse(key, pathname, jsonData);
      }
    } catch (_) {
      // Never break live request flow on cache write warning
    }
  }

  _dailyArchiveDirectory(req) {
    const token = req.headers['x-gate-token'] || this._extractCookie(req.headers.cookie, 'stok_gate_token');
    if (!token || !this.settingsStore.userDataDir) return null;
    let sessions;
    try {
      sessions = JSON.parse(this.settingsStore.getSecret('offline_pin_sessions') || '{}');
    } catch (_) { return null; }
    const authorized = Object.values(sessions).some(entry =>
      entry.token === token && entry.role === 'patron' && entry.expiresAt > Date.now());
    if (!authorized) return null;
    const account = crypto.createHash('sha256').update(JSON.stringify([
      token, req.headers.authorization || ''
    ])).digest('hex');
    return path.join(this.settingsStore.userDataDir, 'daily-sales-archive', account);
  }

  async _saveDailyArchives(directory, renderBase, headers) {
    if (this._archiveRunning.has(directory)) return;
    const now = Date.now();
    const lastAttempt = this._archiveAttempts.get(directory) || 0;
    if (now - lastAttempt < 15 * 60000) return;
    this._archiveRunning.add(directory);
    this._archiveAttempts.set(directory, now);
    const dayFormat = new Intl.DateTimeFormat('sv-SE', {timeZone: 'Europe/Istanbul'});
    const today = dayFormat.format(now);
    const yesterday = dayFormat.format(now - 86400000);
    try {
      await fs.promises.mkdir(directory, {recursive: true});
      for (const day of [yesterday, today]) {
        const filename = path.join(directory, day + '.json');
        const existing = await fs.promises.stat(filename).catch(() => null);
        const midnight = Date.parse(today + 'T00:00:00+03:00');
        if (existing && (day === yesterday ? existing.mtimeMs >= midnight : now - existing.mtimeMs < 30 * 60000)) continue;
        const response = await this.fetchImpl(renderBase + '/api/reporting/daily-pc-archive?date=' + day, {
          headers, redirect: 'error', signal: AbortSignal.timeout(12000)
        });
        if (!response.ok) continue;
        const report = await response.json();
        if (!report.ok || report.date !== day || !report.metrics || !Array.isArray(report.rows)) continue;
        const temporary = filename + '.tmp';
        await fs.promises.writeFile(temporary, JSON.stringify(report), {encoding: 'utf8', mode: 0o600});
        await fs.promises.rename(temporary, filename);
      }
    } catch (_) {
      // Keep the previous archive intact when the network or disk is unavailable.
    } finally {
      this._archiveRunning.delete(directory);
    }
  }

  async _readDailyArchive(req, res, query) {
    const directory = this._dailyArchiveDirectory(req);
    if (!directory) {
      this._sendJson(res, 403, {ok: false, message: 'PC satış arşivi patron oturumu gerektirir.'});
      return;
    }
    const date = query.get('date');
    try {
      if (!date) {
        const names = await fs.promises.readdir(directory).catch(() => []);
        this._sendJson(res, 200, {ok: true, dates: names.filter(name => /^\d{4}-\d{2}-\d{2}\.json$/.test(name))
          .map(name => name.slice(0, 10)).sort().reverse()});
        return;
      }
      if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) {
        this._sendJson(res, 400, {ok: false, message: 'Geçersiz tarih.'});
        return;
      }
      const report = JSON.parse(await fs.promises.readFile(path.join(directory, date + '.json'), 'utf8'));
      this._sendJson(res, 200, report);
    } catch (_) {
      this._sendJson(res, 404, {ok: false, message: 'Bu güne ait yerel arşiv bulunamadı.'});
    }
  }

  async _fetchLogin(renderBase, pathAndQuery, options) {
    const request = (origin, timeout) => this.fetchImpl(origin + pathAndQuery, {
      ...options, redirect: 'error', signal: AbortSignal.timeout(timeout)
    });
    const backup = GALLUS_BACKENDS.has(renderBase)
      ? [...GALLUS_BACKENDS].find(origin => origin !== renderBase)
      : null;
    if (!backup) return request(renderBase, 25000);

    const isDefaultPrimary = renderBase === 'https://stok-satis-takip-3g6s.onrender.com';
    const primaryTimeout = isDefaultPrimary ? 45000 : 4500;
    const backupTimeout = isDefaultPrimary ? 8000 : 20000;

    let primary;
    let primaryErr = null;
    try {
      primary = await request(renderBase, primaryTimeout);
      if (!UNAVAILABLE.has(primary.status)) return primary;
    } catch (err) {
      primaryErr = err;
      // Only a network failure or upstream outage permits a second login attempt.
    }
    let backupRes = null;
    let backupErr = null;
    try {
      backupRes = await request(backup, backupTimeout);
      if (backupRes.ok) {
        const login = await backupRes.clone().json().catch(() => null);
        if (login?.ok && (login.token || login.user?.auth_token)) {
          this.settingsStore.update({renderUrl: backup});
        }
        return backupRes;
      }
      if (!UNAVAILABLE.has(backupRes.status)) return backupRes;
    } catch (error) {
      backupErr = error;
    }

    // If both primary and backup are temporarily unavailable (cold start), try primary once more (20s).
    if (isDefaultPrimary) {
      try {
        const retryRes = await request(renderBase, 20000);
        if (!UNAVAILABLE.has(retryRes.status)) return retryRes;
        return retryRes;
      } catch (retryErr) {
        if (primary) return primary;
        if (backupRes) return backupRes;
        throw retryErr || backupErr || primaryErr;
      }
    }
    if (backupRes) return backupRes;
    if (primary) return primary;
    throw backupErr || primaryErr;
  }

  async _handleApiProxy(req, res, parsedUrl) {
    this._captureAuthHeaders(req);
    const method = (req.method || 'GET').toUpperCase();
    const pathname = parsedUrl.pathname;
    const isBodyMethod = !['GET', 'HEAD'].includes(method);
    const bodyBuf = isBodyMethod ? await readRequestBody(req) : Buffer.alloc(0);

    const isLogin = method === 'POST' && ['/api/gate/verify', '/api/auth/login'].includes(pathname);
    if (isLogin && this.localBackendManager && !(this.localBackendManager.isLocalReady ? this.localBackendManager.isLocalReady() : this.localBackendManager.isFirebaseReady())) {
      await this.localBackendManager.waitUntilReady(5000).catch(() => {});
      await this.localBackendManager.probeHealth(1500).catch(() => {});
    }
    const localFirebaseOrigin = this.localBackendManager ? this.localBackendManager.getActiveOrigin() : null;
    const renderBase = localFirebaseOrigin || String(this.settingsStore.get('renderUrl') || '').replace(/\/+$/, '');
    const pathAndQuery = pathname + (parsedUrl.search || '');
    const targetUrl = renderBase + pathAndQuery;

    // Build clean upstream headers
    const fwdHeaders = {
      'User-Agent': 'GallusMamaDesktop/1.0.0',
      'X-Platform': 'electron-desktop',
      'X-Device-Id': this.settingsStore.get('deviceId') || 'gm-desktop'
    };
    const passList = ['authorization', 'x-gate-token', 'x-gate-pin', 'x-actor-name', 'content-type', 'cookie', 'accept', 'x-idempotency-key'];
    for (const h of passList) {
      if (req.headers[h]) fwdHeaders[h] = req.headers[h];
    }

    // Instant local PIN verification: never block the login screen waiting on Render cold-start!
    if (method === 'POST' && pathname === '/api/gate/verify') {
      try {
        const reqJson = JSON.parse(bodyBuf.toString('utf8') || '{}');
        const verified = this._verifyOfflinePin(reqJson.pin || '');
        if (verified) {
          this._lastAuthHeaders['X-Gate-Token'] = verified.token;
          this._sendJson(res, 200, verified, {
            'Set-Cookie': `stok_gate_token=${verified.token}; Path=/; Max-Age=86400; SameSite=Lax`
          });
          // Refresh Render session silently in background without blocking the UI
          if (renderBase) {
            Promise.resolve().then(async () => {
              try {
                const bgRes = await this._fetchLogin(renderBase, pathAndQuery, {
                  method, headers: fwdHeaders, body: bodyBuf
                });
                if (bgRes.ok) {
                  const bgParsed = await bgRes.json().catch(() => null);
                  if (bgParsed && bgParsed.ok) {
                    this._saveOfflinePinSession(reqJson.pin, bgParsed);
                    if (bgParsed.token) this._lastAuthHeaders['X-Gate-Token'] = bgParsed.token;
                  }
                }
              } catch (_) {}
            });
          }
          return;
        }
      } catch (_) {}
    }

    // Use generous timeouts for Render cold-start / Firestore sync latency; only short-circuit when confirmed offline
    const wakeInfo = this.wakeUpService ? this.wakeUpService.getStatus() : { status: 'connected', internetOnline: true };
    const isCriticalWrite = method === 'POST' && (
      pathname === '/api/sales' ||
      pathname === '/api/sales/online' ||
      pathname === '/api/credit/collections' ||
      pathname.startsWith('/api/cash-day/')
    );
    const timeoutMs = isCriticalWrite
      ? 32000
      : ((wakeInfo.status === 'offline' && wakeInfo.internetOnline === false) ? 8000 : 25000);
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);

    try {
      const options = {method, headers: fwdHeaders, body: isBodyMethod && bodyBuf.length ? bodyBuf : undefined};
      const upstream = await (isLogin
        ? this._fetchLogin(renderBase, pathAndQuery, options)
        : this.fetchImpl(targetUrl, {...options, signal: controller.signal}));
      clearTimeout(timer);

      if (upstream.ok && method === 'GET' && ['/api/events/poll', '/api/reporting/overview'].includes(pathname)) {
        const target = this._dailyArchiveDirectory(req);
        if (target) this._saveDailyArchives(target, renderBase, fwdHeaders).catch(() => {});
      }

      // If Render is cold-starting (502/503/504), trigger background wake-up & use offline cache/queue!
      if ([502, 503, 504].includes(upstream.status)) {
        if (this.wakeUpService) {
          this.wakeUpService.wake('upstream_cold_start').catch(() => {});
        }
        if (method === 'GET' && this._handleOfflineReadFallback(pathname, parsedUrl.searchParams, res)) return;
        if (isBodyMethod && this._handleOfflineWriteFallback(req, pathname, bodyBuf, res)) return;
      }

      const ct = upstream.headers.get('content-type') || 'application/octet-stream';
      let respBuf = Buffer.from(await upstream.arrayBuffer());

      // Intercept JSON responses for caching + login wake-up/offline session refresh + queued sales injection
      if (ct.includes('application/json')) {
        try {
          const parsed = JSON.parse(respBuf.toString('utf8'));
          if (upstream.ok && method === 'GET') {
            this._updateLocalCacheFromResponse(pathname, parsedUrl.searchParams, parsed);
            if (pathname === '/api/sales/recent' && Array.isArray(parsed.sales)) {
              if (parsedUrl.searchParams.get('limit') === '50') require('../mama-bridge').snapshot(parsed, this.store);
              const limit = Number(parsedUrl.searchParams.get('limit') || 5);
              const merged = this._mergeQueuedSalesIntoRecent(parsed.sales, limit);
              if (merged.length !== parsed.sales.length || merged.some((x) => x && x.is_queued)) {
                parsed.sales = merged;
                respBuf = Buffer.from(JSON.stringify(parsed), 'utf8');
              }
            }
          }
          if (upstream.ok && method === 'POST' && pathname === '/api/crm/customers' && parsed.ok && parsed.customer) {
            this.store.upsertLocalCrmCustomer(parsed.customer);
          }
          if (upstream.ok && method === 'POST' && pathname === '/api/sales' && parsed.ok) {
            if (Array.isArray(parsed.recent_sales)) {
              this._updateLocalCacheFromResponse('/api/sales/recent', new URLSearchParams('limit=5'), {
                ok: true,
                has_firebase: Boolean(parsed.has_firebase),
                sales: parsed.recent_sales
              });
            }
            if (this.hardwareManager && this.hardwareManager.camera) {
              let saleReq = {};
              try { saleReq = JSON.parse(bodyBuf.toString('utf8') || '{}'); } catch (_) {}
              const itemsTxt = Array.isArray(saleReq.items)
                ? saleReq.items.slice(0, 4).map((i) => `${i.product_name || 'Ürün'} x${i.quantity || 1}`).join(', ')
                : '';
              this.hardwareManager.camera.notifySale({
                sale_id: parsed.sale_id,
                receipt_no: parsed.receipt_no,
                customer_name: saleReq.customer_name || '',
                total_amount: Number(saleReq.total_amount || 0),
                payment_method: saleReq.payment_method || 'nakit',
                items_summary: itemsTxt
              }).catch(() => {});
            }
          }
          if (upstream.ok && method === 'POST' && pathname.startsWith('/api/cash-day/') && parsed.ok) {
            if (parsed.summary && typeof parsed.summary === 'object' && parsed.summary.day) {
              this._updateLocalCacheFromResponse('/api/cash-day/summary', new URLSearchParams(), {
                ok: true,
                summary: parsed.summary
              });
            } else {
              let reqPayload = {};
              try { reqPayload = JSON.parse(bodyBuf.toString('utf8') || '{}'); } catch (_) {}
              this._patchCachedCashSummaryForOfflineAction(pathname, reqPayload, { name: req.headers['x-actor-name'] || 'Kullanıcı' });
            }
          }
          if (upstream.ok && method === 'POST' && pathname === '/api/gate/verify' && parsed.ok) {
            const reqJson = JSON.parse(bodyBuf.toString('utf8') || '{}');
            this._saveOfflinePinSession(reqJson.pin, parsed);
            this._lastAuthHeaders['X-Gate-Token'] = parsed.token;
            if (this.wakeUpService) {
              this.wakeUpService.wake('user_login', { maxRetries: 1 }).catch(() => {});
            }
            if (this.syncWorker) {
              this.syncWorker.flushAll('user_login').catch(() => {});
            }
          }
          if (upstream.ok && method === 'POST' && pathname === '/api/auth/login' && parsed.ok && parsed.user && parsed.user.auth_token) {
            this._lastAuthHeaders.Authorization = `Bearer ${parsed.user.auth_token}`;
            if (this.wakeUpService) {
              this.wakeUpService.wake('user_login', { maxRetries: 1 }).catch(() => {});
            }
          }
        } catch (_) {}
      }

      const outHeaders = {
        'Content-Type': ct,
        'Content-Length': respBuf.length,
        'Cache-Control': 'no-store, no-cache',
        'X-Content-Type-Options': 'nosniff',
        'Cross-Origin-Resource-Policy': 'same-origin'
      };
      const setCookies = typeof upstream.headers.getSetCookie === 'function' ? upstream.headers.getSetCookie() : [];
      if (setCookies.length) {
        outHeaders['Set-Cookie'] = setCookies.map((c) => c.replace(/;\s*Domain=[^;]+/gi, '').replace(/;\s*Secure/gi, ''));
      }
      res.writeHead(upstream.status, outHeaders);
      res.end(respBuf);
    } catch (err) {
      clearTimeout(timer);
      if (this.wakeUpService) {
        this.wakeUpService.wake('network_fallback', { maxRetries: 1 }).catch(() => {});
      }
      if (method === 'GET' && this._handleOfflineReadFallback(pathname, parsedUrl.searchParams, res)) return;
      if (isBodyMethod && this._handleOfflineWriteFallback(req, pathname, bodyBuf, res)) return;
      this._sendJson(res, 503, {
        ok: false,
        offline: true,
        message: '⚠️ Sunucu şu an erişilemiyor ve bu veri yerel önbellekte bulunamadı.'
      });
    }
  }

  async start() {
    this.server = http.createServer(async (req, res) => {
      try {
        const parsedUrl = new URL(req.url || '/', 'http://127.0.0.1');
        const pathname = parsedUrl.pathname;

        if (pathname === '/health' || pathname === '/ping') {
          this._sendJson(res, 200, {
            ok: true,
            desktop_loopback: true,
            local_firebase_backend: this.localBackendManager ? this.localBackendManager.getStatus() : null,
            render_status: this.wakeUpService ? this.wakeUpService.getStatus() : null,
            queue: this.store ? this.store.getQueueCounts() : null
          });
          return;
        }

        if (pathname === '/api/desktop/offline-queue/cancel' && (req.method || '').toUpperCase() === 'POST') {
          const bodyBuf = await readRequestBody(req);
          let payload = {};
          try { payload = bodyBuf.length ? JSON.parse(bodyBuf.toString('utf8')) : {}; } catch (_) {}
          const keyOrId = payload.idempotency_key || payload.op_uuid || payload.queue_id || payload.id || '';
          const actor = {
            name: req.headers['x-actor-name'] || 'Kullanıcı',
            role: req.headers['x-actor-role'] || 'patron'
          };
          const cancelRes = this.store
            ? this.store.cancelQueueItemByUuidOrId(keyOrId, actor, payload.reason || 'Kullanıcı tarafından iptal edildi')
            : { ok: false, cancelled: false };
          this._sendJson(res, 200, {
            ok: true,
            cancelled: Boolean(cancelRes && cancelRes.cancelled),
            queue: this.store ? this.store.getQueueCounts() : null
          });
          return;
        }

        if (pathname === '/api/desktop/ui-prefs') {
          const m = (req.method || 'GET').toUpperCase();
          if (m === 'GET') {
            const uiPrefs = (this.settingsStore && this.settingsStore.get('uiPrefs')) || {};
            const cashDrawerLimitTl = (this.settingsStore && this.settingsStore.get('cashDrawerLimitTl')) || 600;
            this._sendJson(res, 200, { ok: true, uiPrefs, cashDrawerLimitTl });
            return;
          }
          if (m === 'POST') {
            const bodyBuf = await readRequestBody(req);
            let payload = {};
            try { payload = bodyBuf.length ? JSON.parse(bodyBuf.toString('utf8')) : {}; } catch (_) {}
            if (this.settingsStore) {
              const patch = {};
              if (payload.uiPrefs && typeof payload.uiPrefs === 'object') patch.uiPrefs = payload.uiPrefs;
              if (payload.cashDrawerLimitTl !== undefined) patch.cashDrawerLimitTl = payload.cashDrawerLimitTl;
              this.settingsStore.update(patch);
            }
            this._sendJson(res, 200, {
              ok: true,
              uiPrefs: (this.settingsStore && this.settingsStore.get('uiPrefs')) || {}
            });
            return;
          }
        }

        if (pathname === '/api/desktop/daily-sales-archive' && req.method === 'GET') {
          await this._readDailyArchive(req, res, parsedUrl.searchParams);
          return;
        }

        if (pathname === '/api/camera/cleaning-confirmations' && req.method === 'GET') {
          const directory = path.join(process.env.LOCALAPPDATA || '.', 'MamaTakip');
          const date = parsedUrl.searchParams.get('date') || '';
          this._sendJson(res, 200, {ok: true, confirmations: require('../clean').listConfirmations(directory, date)});
          return;
        }

        // Route Tapo TC71 LAN camera endpoints to local PC sidecar worker (never through Render cloud!)
        if (
          pathname.startsWith('/api/camera/') &&
          pathname !== '/api/camera/drive-config' &&
          this.hardwareManager &&
          this.hardwareManager.camera
        ) {
          if (!this.hardwareManager.camera.sidecarReady && !this.hardwareManager.camera.sidecarProc) {
            this.hardwareManager.camera.startSidecar();
          }
          const camOrigin = this.hardwareManager.camera.sidecarOrigin || 'http://127.0.0.1:18429';
          const m = (req.method || 'GET').toUpperCase();
          const isBody = !['GET', 'HEAD'].includes(m);
          const bodyBuf = isBody ? await readRequestBody(req) : Buffer.alloc(0);
          try {
            const fwdHeaders = isBody ? { 'Content-Type': req.headers['content-type'] || 'application/json' } : {};
            if (req.headers.range) {
              fwdHeaders['Range'] = req.headers.range;
            }
            const camRes = await this.fetchImpl(`${camOrigin}${pathname}${parsedUrl.search || ''}`, {
              method: m,
              headers: fwdHeaders,
              body: isBody && bodyBuf.length ? bodyBuf : undefined
            });
            if (this.hardwareManager.camera && !this.hardwareManager.camera.sidecarReady) {
              this.hardwareManager.camera.sidecarReady = true;
            }
            const ct = camRes.headers.get('content-type') || 'application/json; charset=utf-8';
            if (pathname.startsWith('/api/camera/media/') && (camRes.status === 200 || camRes.status === 206) && camRes.body) {
              const headers = {'Content-Type': ct, 'Cache-Control': 'no-store'};
              const size = camRes.headers.get('content-length');
              const acceptRanges = camRes.headers.get('accept-ranges');
              const contentRange = camRes.headers.get('content-range');
              if (size) headers['Content-Length'] = size;
              if (acceptRanges) headers['Accept-Ranges'] = acceptRanges;
              if (contentRange) headers['Content-Range'] = contentRange;
              res.writeHead(camRes.status, headers);
              const stream = Readable.fromWeb(camRes.body);
              stream.on('error', () => res.destroy());
              res.on('close', () => stream.destroy());
              stream.pipe(res);
              return;
            }
            const buf = Buffer.from(await camRes.arrayBuffer());
            if (m === 'GET' && pathname === '/api/camera/status' && camRes.ok) {
              try {
                const stJson = JSON.parse(buf.toString('utf8'));
                if (typeof this.hardwareManager.camera.updateHealthSnapshot === 'function') {
                  this.hardwareManager.camera.updateHealthSnapshot(stJson);
                }
              } catch (_) {}
            }
            if (m === 'POST' && pathname === '/api/camera/config' && camRes.ok && this.settingsStore) {
              try {
                const reqCfg = JSON.parse(bodyBuf.toString('utf8') || '{}');
                if (reqCfg.host !== undefined && reqCfg.password) {
                  this.hardwareManager.camera.saveCredentials({
                    host: reqCfg.host,
                    rtspPort: reqCfg.rtsp_port || 554,
                    username: reqCfg.username || '',
                    password: reqCfg.password,
                    cameraName: reqCfg.camera_name || 'Tapo TC71'
                  });
                } else if (reqCfg.host !== undefined) {
                  this.settingsStore.update({
                    cameraHost: String(reqCfg.host || ''),
                    cameraEnabled: Boolean(reqCfg.enabled),
                    cameraName: String(reqCfg.camera_name || 'Tapo TC71')
                  });
                }
              } catch (_) {}
            }
            res.writeHead(camRes.status, {
              'Content-Type': ct,
              'Content-Length': buf.length,
              'Cache-Control': 'no-store'
            });
            res.end(buf);
            return;
          } catch (_) {
            this.hardwareManager.camera.sidecarReady = false;
            this.hardwareManager.camera.connected = false;
            this.hardwareManager.camera.startSidecar();
            const message = this.hardwareManager.camera.sidecarError || 'Yerel kamera servisine ulaşılamadı.';
            this._sendJson(res, 503, {ok: false, message});
            return;
          }
        }

        if (pathname === '/api/camera/pos-prompts' && (!this.hardwareManager || !this.hardwareManager.camera || !this.hardwareManager.camera.sidecarReady)) {
          this._sendJson(res, 200, { ok: true, prompts: [], stats: {} });
          return;
        }

        if (pathname.startsWith('/api/') || pathname.startsWith('/uploads/')) {
          await this._handleApiProxy(req, res, parsedUrl);
          return;
        }

        this._serveStaticFile(req, res, pathname);
      } catch (err) {
        this._sendJson(res, 500, { ok: false, message: 'Yerel sunucu hatası' });
      }
    });

    const tryListen = (port) =>
      new Promise((resolve, reject) => {
        this.server.once('error', reject);
        this.server.listen(port, '127.0.0.1', () => {
          this.server.removeAllListeners('error');
          const addr = this.server.address();
          this.port = addr.port;
          this.origin = `http://127.0.0.1:${this.port}`;
          resolve(this.origin);
        });
      });

    // Retry preferredPort briefly first so origin (and Chromium localStorage!) never drifts on quick app restart
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        return await tryListen(this.preferredPort);
      } catch (_) {
        if (attempt < 2) {
          await new Promise((r) => setTimeout(r, 200));
        }
      }
    }

    for (let p = this.preferredPort + 1; p < this.preferredPort + 10; p++) {
      try {
        return await tryListen(p);
      } catch (_) {}
    }
    return tryListen(0);
  }

  async stop() {
    if (!this.server) return;
    await new Promise((resolve) => this.server.close(() => resolve()));
    this.server = null;
  }
}

module.exports = {
  LocalDesktopServer
};
