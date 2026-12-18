'use strict';

const fs = require('fs');
const admin = require('firebase-admin');

function normalizePhone(rawPhone) {
  const s = String(rawPhone || '').trim().replace(/[^\d+]/g, '');
  if (!s) return '';
  const digits = s.replace(/\D/g, '');
  if (digits.length === 10 && digits.startsWith('5')) return `+90${digits}`;
  if (digits.length === 11 && digits.startsWith('05')) return `+90${digits.slice(1)}`;
  if (digits.length === 12 && digits.startsWith('905')) return `+${digits}`;
  if (s.startsWith('+') && digits.length >= 7) return `+${digits}`;
  return digits.length >= 7 ? digits : '';
}

function phoneKey(rawPhone) {
  const digits = String(rawPhone || '').replace(/\D/g, '');
  return digits.length >= 10 ? digits.slice(-10) : digits;
}

function normalizeNameKey(name) {
  return String(name || '')
    .trim()
    .toLocaleLowerCase('tr-TR')
    .replace(/\s+/g, ' ');
}

function formatTurkeyNow() {
  const now = new Date();
  const tr = new Date(now.toLocaleString('en-US', { timeZone: 'Europe/Istanbul' }));
  const pad = (n) => String(n).padStart(2, '0');
  return `${tr.getFullYear()}-${pad(tr.getMonth() + 1)}-${pad(tr.getDate())} ${pad(tr.getHours())}:${pad(tr.getMinutes())}:${pad(tr.getSeconds())}`;
}

function renderPersonalizedTemplate(templateText, customer = {}) {
  const fullName = String(customer.full_name || '').trim() || 'Değerli Müşterimiz';
  const parts = fullName.split(/\s+/);
  const firstName = String(customer.first_name || parts[0] || fullName).trim();
  const lastName = String(customer.last_name || parts.slice(1).join(' ') || '').trim();
  const hitap = String(customer.custom_title || '').trim() || firstName || fullName;
  const lastProd = String(customer.last_product || 'mama ve yem ürünlerimiz').trim();
  const favProd = String(customer.favorite_product || customer.last_product || 'Gallus Mama ürünlerimiz').trim();
  const totalSpent = Number(customer.total_spent || 0).toFixed(2) + ' ₺';

  return String(templateText || '')
    .replace(/\{hitap\}/gi, hitap)
    .replace(/\{ad\}/gi, firstName)
    .replace(/\{soyad\}/gi, lastName)
    .replace(/\{tam_ad\}/gi, fullName)
    .replace(/\{telefon\}/gi, customer.phone || '')
    .replace(/\{son_urun\}/gi, lastProd)
    .replace(/\{favori_urun\}/gi, favProd)
    .replace(/\{toplam_alisveris\}/gi, totalSpent);
}

class FirebaseCrmService {
  constructor(settingsVault) {
    this.vault = settingsVault;
    this.app = null;
    this.db = null;
    this.projectId = null;
    this.credPath = null;
    this.lastError = null;
    this._cache = null;
    this._lastSyncAt = null;
    this._resolvedTenantId = null;
  }

  connect(forceReconnect = false) {
    const resolvedPath = this.vault.resolveFirebaseCredPath();
    if (!resolvedPath) {
      this.lastError = 'Firebase kimlik dosyası (firebase_credentials.json) bulunamadı. Ayarlardan dosyayı seçebilirsiniz.';
      return { ok: false, error: this.lastError };
    }

    if (this.db && !forceReconnect && this.credPath === resolvedPath) {
      return { ok: true, projectId: this.projectId, credPath: this.credPath };
    }

    try {
      const raw = JSON.parse(fs.readFileSync(resolvedPath, 'utf8'));
      if (!raw.project_id || !raw.private_key || !raw.client_email) {
        throw new Error('Geçersiz Firebase Service Account JSON dosyası.');
      }
      if (this.app) {
        try { this.app.delete(); } catch (_) {}
        this.app = null;
      }
      const appName = `gallus-crm-${Date.now()}`;
      this.app = admin.initializeApp({
        credential: admin.credential.cert(raw),
        projectId: raw.project_id
      }, appName);
      this.db = this.app.firestore();
      this.projectId = raw.project_id;
      this.credPath = resolvedPath;
      this.lastError = null;
      return { ok: true, projectId: this.projectId, credPath: this.credPath };
    } catch (err) {
      this.lastError = err.message || String(err);
      this.db = null;
      return { ok: false, error: this.lastError };
    }
  }

  getStatus() {
    const conn = this.connect(false);
    return {
      ok: conn.ok,
      connected: Boolean(this.db),
      projectId: this.projectId,
      credPath: this.credPath,
      resolvedTenantId: this._resolvedTenantId,
      lastSyncAt: this._lastSyncAt,
      error: this.lastError
    };
  }

  _matchesTenant(docData, tenantId) {
    if (!docData) return false;
    if (docData.user_id == null) return tenantId === 1;
    return Number(docData.user_id) === Number(tenantId);
  }

  _detectBestTenantId(usersSnap, salesSnap, crmSnap, creditCustSnap) {
    const configured = Number(this.vault.data.tenantUserId || 0);
    if (configured > 0) return configured;

    // Score each user_id by real POS activity (sales + credit_customers + POS-created crm_customers)
    const scores = new Map();
    const bump = (uid, pts) => {
      const id = Number(uid);
      if (id > 0) scores.set(id, (scores.get(id) || 0) + pts);
    };

    for (const doc of salesSnap.docs) {
      const d = doc.data() || {};
      bump(d.user_id, 5);
    }
    for (const doc of creditCustSnap.docs) {
      const d = doc.data() || {};
      bump(d.user_id, 20);
    }
    for (const doc of crmSnap.docs) {
      const d = doc.data() || {};
      if (d.source === 'pos') bump(d.user_id, 50);
      else if (d.phone) bump(d.user_id, 10);
    }
    for (const doc of usersSnap.docs) {
      const d = doc.data() || {};
      const uid = Number(d.id || doc.id);
      const comp = String(d.company_name || '').toUpperCase();
      if (comp.includes('GALLUS')) bump(uid, 30);
    }

    let bestId = 1;
    let bestScore = -1;
    for (const [uid, sc] of scores.entries()) {
      if (sc > bestScore) {
        bestScore = sc;
        bestId = uid;
      }
    }
    return bestId;
  }

  async _resolveActiveTenantId() {
    const configured = Number(this.vault.data.tenantUserId || 0);
    if (configured > 0) {
      this._resolvedTenantId = configured;
      return configured;
    }
    if (this._resolvedTenantId > 0) return this._resolvedTenantId;
    const dash = await this.fetchFullDashboard(true);
    return dash.tenantId || 1;
  }

  async fetchFullDashboard(forceRefresh = true) {
    const conn = this.connect(false);
    if (!conn.ok || !this.db) {
      return { ok: false, error: conn.error || 'Firebase bağlantısı kurulamadı.' };
    }
    if (!forceRefresh && this._cache) {
      return { ok: true, ...this._cache };
    }

    const [
      usersSnap,
      crmSnap,
      creditCustSnap,
      creditTxSnap,
      farmCustSnap,
      salesSnap,
      eggSalesSnap,
      campaignsSnap
    ] = await Promise.all([
      this.db.collection('users').get().catch(() => ({ docs: [] })),
      this.db.collection('crm_customers').get(),
      this.db.collection('credit_customers').get(),
      this.db.collection('credit_transactions').get(),
      this.db.collection('farm_customers').get(),
      this.db.collection('sales').get(),
      this.db.collection('farm_egg_sales').get(),
      this.db.collection('campaign_logs').get().catch(() => ({ docs: [] }))
    ]);

    const stores = usersSnap.docs
      .map((doc) => {
        const d = doc.data() || {};
        const id = Number(d.id || ( /^\d+$/.test(doc.id) ? doc.id : 0 ));
        if (!id) return null;
        return {
          id,
          company_name: String(d.company_name || `Mağaza #${id}`),
          email: String(d.email || ''),
          full_name: String(d.full_name || '')
        };
      })
      .filter(Boolean)
      .sort((a, b) => a.id - b.id);

    const tenantId = this._detectBestTenantId(usersSnap, salesSnap, crmSnap, creditCustSnap);
    this._resolvedTenantId = tenantId;
    const activeStore = stores.find((s) => s.id === tenantId) || { id: tenantId, company_name: `Mağaza #${tenantId}`, email: '' };

    // 1. Compute live credit balances per credit_customer_id
    const creditBalancesKurus = new Map();
    for (const doc of creditTxSnap.docs) {
      const d = doc.data() || {};
      if (!this._matchesTenant(d, tenantId)) continue;
      if (String(d.status || 'active').toLowerCase() === 'cancelled') continue;
      const cid = Number(d.customer_id);
      if (!cid) continue;
      creditBalancesKurus.set(cid, (creditBalancesKurus.get(cid) || 0) + Number(d.signed_kurus || 0));
    }

    // 2. Build registered CRM customers map + indexers
    const customers = [];
    const byCrmId = new Map();
    const byCreditId = new Map();
    const byPhoneKey = new Map();
    const byNameKey = new Map();

    // First load active tenant's CRM customers; also rescue any manually-entered CRM customer with phone from user_id=1 (created before auto-tenant migration, excluding test dummy 'ayse@example.com')
    const sortedCrmDocs = [...crmSnap.docs].sort((a, b) => {
      const aMatch = this._matchesTenant(a.data(), tenantId) ? 0 : 1;
      const bMatch = this._matchesTenant(b.data(), tenantId) ? 0 : 1;
      return aMatch - bMatch;
    });

    for (const doc of sortedCrmDocs) {
      const d = doc.data() || {};
      const isPrimaryTenant = this._matchesTenant(d, tenantId);
      const isRescuedManualCrm = !isPrimaryTenant && Number(this.vault.data.tenantUserId || 0) === 0 && d.source === 'crm' && Boolean(d.phone) && d.email !== 'ayse@example.com';
      if (!isPrimaryTenant && !isRescuedManualCrm) continue;
      if (d.is_active === 0 || d.is_active === false) continue;

      let numericId = d.id != null ? Number(d.id) : null;
      if (!numericId && doc.id.includes('_cust')) {
        numericId = Number(doc.id.split('_cust').pop()) || null;
      }

      const fullName = String(d.full_name || `${d.first_name || ''} ${d.last_name || ''}`).trim();
      if (!fullName) continue;
      const normPhone = normalizePhone(d.phone);
      const pk = phoneKey(normPhone);
      const nk = normalizeNameKey(fullName);

      // Deduplicate if rescued record already exists in active tenant
      if (!isPrimaryTenant && ((pk && byPhoneKey.has(pk)) || byNameKey.has(nk))) {
        continue;
      }

      const parts = fullName.split(/\s+/);
      const tags = Array.isArray(d.tags) ? d.tags.filter(Boolean) : [];
      const linkedCcId = isPrimaryTenant && d.linked_credit_customer_id ? Number(d.linked_credit_customer_id) : null;

      const custObj = {
        doc_id: doc.id,
        id: isPrimaryTenant ? numericId : null,
        is_registered_crm: true,
        user_id: tenantId,
        first_name: String(d.first_name || parts[0] || '').trim(),
        last_name: String(d.last_name || parts.slice(1).join(' ') || '').trim(),
        full_name: fullName,
        phone: normPhone || String(d.phone || '').trim(),
        email: String(d.email || '').trim(),
        custom_title: String(d.custom_title || '').trim(),
        tags,
        note: String(d.note || '').trim(),
        source: String(d.source || 'pos'),
        whatsapp_opt_in: d.whatsapp_opt_in === 0 || d.whatsapp_opt_in === false ? false : true,
        email_opt_in: d.email_opt_in === 0 || d.email_opt_in === false ? false : true,
        linked_credit_customer_id: linkedCcId,
        credit_balance: linkedCcId ? Number(((creditBalancesKurus.get(linkedCcId) || 0) / 100).toFixed(2)) : 0,
        created_at: String(d.created_at || ''),
        updated_at: String(d.updated_at || d.created_at || ''),
        purchases: [],
        total_spent: 0,
        purchase_count: 0,
        last_purchase_at: '',
        days_since_last_purchase: null,
        last_product: '',
        favorite_product: '',
        top_products: []
      };

      customers.push(custObj);
      if (isPrimaryTenant && numericId) byCrmId.set(numericId, custObj);
      if (linkedCcId) byCreditId.set(linkedCcId, custObj);
      if (pk) byPhoneKey.set(pk, custObj);
      byNameKey.set(nk, custObj);
    }

    // 3. Virtual / Legacy unimported Credit & Farm customers on active tenant
    let unimportedLegacyCount = 0;
    for (const doc of creditCustSnap.docs) {
      const d = doc.data() || {};
      if (!this._matchesTenant(d, tenantId)) continue;
      if (d.is_active === 0 || d.is_active === false) continue;
      const ccId = Number(d.id);
      const name = String(d.name || '').trim();
      if (!name) continue;
      const normPhone = normalizePhone(d.phone);
      const pk = phoneKey(normPhone);
      const nk = normalizeNameKey(name);

      const existing = (ccId && byCreditId.get(ccId)) || (pk && byPhoneKey.get(pk)) || byNameKey.get(nk);
      if (existing) {
        if (ccId && !existing.linked_credit_customer_id) {
          existing.linked_credit_customer_id = ccId;
          existing.credit_balance = Number(((creditBalancesKurus.get(ccId) || 0) / 100).toFixed(2));
          byCreditId.set(ccId, existing);
        }
        if (!existing.phone && normPhone) existing.phone = normPhone;
        continue;
      }

      unimportedLegacyCount += 1;
      const parts = name.split(/\s+/);
      const virt = {
        doc_id: `legacy_cc_${ccId || doc.id}`,
        id: null,
        is_registered_crm: false,
        user_id: tenantId,
        first_name: parts[0] || name,
        last_name: parts.slice(1).join(' ') || '',
        full_name: name,
        phone: normPhone || String(d.phone || '').trim(),
        email: '',
        custom_title: '',
        tags: ['Veresiye / Cari'],
        note: String(d.note || '').trim(),
        source: 'veresiye',
        whatsapp_opt_in: true,
        email_opt_in: true,
        linked_credit_customer_id: ccId || null,
        credit_balance: ccId ? Number(((creditBalancesKurus.get(ccId) || 0) / 100).toFixed(2)) : 0,
        created_at: String(d.created_at || ''),
        updated_at: String(d.created_at || ''),
        purchases: [],
        total_spent: 0,
        purchase_count: 0,
        last_purchase_at: '',
        days_since_last_purchase: null,
        last_product: '',
        favorite_product: '',
        top_products: []
      };
      customers.push(virt);
      if (ccId) byCreditId.set(ccId, virt);
      if (pk) byPhoneKey.set(pk, virt);
      byNameKey.set(nk, virt);
    }

    for (const doc of farmCustSnap.docs) {
      const d = doc.data() || {};
      if (!this._matchesTenant(d, tenantId)) continue;
      const name = String(d.name || '').trim();
      if (!name) continue;
      const normPhone = normalizePhone(d.phone);
      const pk = phoneKey(normPhone);
      const nk = normalizeNameKey(name);
      if ((pk && byPhoneKey.get(pk)) || byNameKey.get(nk)) continue;

      unimportedLegacyCount += 1;
      const parts = name.split(/\s+/);
      const virt = {
        doc_id: `legacy_fc_${d.id || doc.id}`,
        id: null,
        is_registered_crm: false,
        user_id: tenantId,
        first_name: parts[0] || name,
        last_name: parts.slice(1).join(' ') || '',
        full_name: name,
        phone: normPhone || String(d.phone || '').trim(),
        email: '',
        custom_title: '',
        tags: ['Çiftlik / Yumurta'],
        note: '',
        source: 'ciftlik',
        whatsapp_opt_in: true,
        email_opt_in: true,
        linked_credit_customer_id: null,
        credit_balance: 0,
        created_at: String(d.created_at || ''),
        updated_at: String(d.created_at || ''),
        purchases: [],
        total_spent: 0,
        purchase_count: 0,
        last_purchase_at: '',
        days_since_last_purchase: null,
        last_product: '',
        favorite_product: '',
        top_products: []
      };
      customers.push(virt);
      if (pk) byPhoneKey.set(pk, virt);
      byNameKey.set(nk, virt);
    }

    // 4. Attach POS Sales (`sales` collection) to matched customers!
    const allProductNamesSet = new Set();
    let totalMatchedSalesCount = 0;

    for (const doc of salesSnap.docs) {
      const s = doc.data() || {};
      if (!this._matchesTenant(s, tenantId)) continue;
      if (String(s.status || 'active').toLowerCase() === 'cancelled') continue;

      const items = Array.isArray(s.items) ? s.items.map((it) => {
        const pName = String(it.product_name || 'Ürün').trim();
        allProductNamesSet.add(pName);
        const qty = Number(it.quantity || 1);
        const uPrice = Number(it.unit_price || 0);
        return {
          product_id: it.product_id || null,
          product_name: pName,
          barcode: String(it.barcode || ''),
          quantity: qty,
          unit: String(it.unit || 'adet'),
          unit_price: uPrice,
          subtotal: Number(it.subtotal != null ? it.subtotal : (qty * uPrice))
        };
      }) : [];

      let targetCust = null;
      if (s.crm_customer_id && byCrmId.has(Number(s.crm_customer_id))) {
        targetCust = byCrmId.get(Number(s.crm_customer_id));
      } else if (s.customer_id && byCreditId.has(Number(s.customer_id))) {
        targetCust = byCreditId.get(Number(s.customer_id));
      } else if (s.customer_phone && phoneKey(s.customer_phone) && byPhoneKey.has(phoneKey(s.customer_phone))) {
        targetCust = byPhoneKey.get(phoneKey(s.customer_phone));
      } else if (s.customer_name && normalizeNameKey(s.customer_name)) {
        targetCust = byNameKey.get(normalizeNameKey(s.customer_name)) || null;
      }

      if (!targetCust) continue;
      totalMatchedSalesCount += 1;
      targetCust.purchases.push({
        sale_id: s.id || doc.id,
        receipt_no: String(s.receipt_no || `#${s.id || ''}`),
        sold_at: String(s.sold_at || s.created_at || ''),
        channel: String(s.channel || 'magaza'),
        payment_method: String(s.payment_method || 'nakit'),
        total_amount: Number(s.total_amount || 0),
        note: String(s.note || ''),
        source_type: 'pos',
        items
      });
    }

    // 5. Attach direct Farm Egg Sales (`farm_egg_sales`, excluding 'Dükkan' auto-mirrored sales)
    for (const doc of eggSalesSnap.docs) {
      const es = doc.data() || {};
      if (!this._matchesTenant(es, tenantId)) continue;
      if (String(es.status || 'active').toLowerCase() === 'cancelled') continue;
      if (String(es.source || '').toLowerCase() === 'dükkan') continue;

      const cName = String(es.customer_name || '').trim();
      if (!cName) continue;
      const targetCust = byNameKey.get(normalizeNameKey(cName));
      if (!targetCust) continue;

      const unitType = String(es.unit_type || 'koli');
      const qty = unitType === 'adet' ? Number(es.piece_count || es.box_count || 1) : Number(es.box_count || 1);
      const prodLabel = `Çiftlik Yumurtası (${unitType})`;
      allProductNamesSet.add('Çiftlik Yumurtası');

      targetCust.purchases.push({
        sale_id: `egg_${es.id || doc.id}`,
        receipt_no: `ÇİFTLİK-${es.id || ''}`,
        sold_at: String(es.sale_date || es.created_at || ''),
        channel: 'ciftlik',
        payment_method: 'nakit',
        total_amount: Number(es.total_amount || 0),
        note: String(es.note || ''),
        source_type: 'ciftlik',
        items: [{
          product_id: null,
          product_name: prodLabel,
          barcode: '',
          quantity: qty,
          unit: unitType,
          unit_price: Number(es.unit_price || 0),
          subtotal: Number(es.total_amount || 0)
        }]
      });
    }

    // 6. Compute per-customer aggregates
    const nowMs = Date.now();
    for (const c of customers) {
      c.purchases.sort((a, b) => String(b.sold_at).localeCompare(String(a.sold_at)));
      c.purchase_count = c.purchases.length;
      c.total_spent = Number(c.purchases.reduce((acc, p) => acc + Number(p.total_amount || 0), 0).toFixed(2));

      if (c.purchases.length > 0) {
        c.last_purchase_at = c.purchases[0].sold_at;
        const firstItems = c.purchases[0].items || [];
        if (firstItems.length > 0) {
          c.last_product = firstItems[0].product_name;
        }
        const parsedDate = new Date(c.last_purchase_at.replace(' ', 'T'));
        if (!Number.isNaN(parsedDate.getTime())) {
          c.days_since_last_purchase = Math.max(0, Math.floor((nowMs - parsedDate.getTime()) / (1000 * 60 * 60 * 24)));
        }

        const prodAgg = new Map();
        for (const pur of c.purchases) {
          for (const it of (pur.items || [])) {
            const key = it.product_name;
            const prev = prodAgg.get(key) || { product_name: key, total_qty: 0, unit: it.unit || 'adet', total_amount: 0, times_bought: 0 };
            prev.total_qty = Number((prev.total_qty + Number(it.quantity || 0)).toFixed(2));
            prev.total_amount = Number((prev.total_amount + Number(it.subtotal || 0)).toFixed(2));
            prev.times_bought += 1;
            prodAgg.set(key, prev);
          }
        }
        c.top_products = Array.from(prodAgg.values())
          .sort((a, b) => (b.times_bought - a.times_bought) || (b.total_amount - a.total_amount))
          .slice(0, 6);
        if (c.top_products.length > 0) {
          c.favorite_product = c.top_products[0].product_name;
        }
      }
    }

    // Sort: customers WITH phone numbers and recent registrations / spending first!
    customers.sort((a, b) => {
      const aHasPhone = a.phone ? 1 : 0;
      const bHasPhone = b.phone ? 1 : 0;
      if (bHasPhone !== aHasPhone) return bHasPhone - aHasPhone;
      if (b.total_spent !== a.total_spent) return b.total_spent - a.total_spent;
      return String(b.created_at || '').localeCompare(String(a.created_at || '')) || a.full_name.localeCompare(b.full_name, 'tr-TR');
    });

    const campaigns = campaignsSnap.docs
      .map((d) => ({ doc_id: d.id, ...(d.data() || {}) }))
      .filter((c) => this._matchesTenant(c, tenantId))
      .sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')))
      .slice(0, 50);

    const summary = {
      total_customers: customers.length,
      registered_crm_count: customers.filter((c) => c.is_registered_crm).length,
      unimported_legacy_count: unimportedLegacyCount,
      with_phone_count: customers.filter((c) => Boolean(c.phone)).length,
      with_email_count: customers.filter((c) => Boolean(c.email)).length,
      total_tracked_revenue: Number(customers.reduce((s, c) => s + c.total_spent, 0).toFixed(2)),
      total_matched_sales: totalMatchedSalesCount
    };

    this._lastSyncAt = formatTurkeyNow();
    this._cache = {
      projectId: this.projectId,
      tenantId,
      activeStore,
      stores,
      lastSyncAt: this._lastSyncAt,
      summary,
      customers,
      campaigns,
      knownProducts: Array.from(allProductNamesSet).sort((a, b) => a.localeCompare(b, 'tr-TR'))
    };

    return { ok: true, ...this._cache };
  }

  async _allocateNextCustomerId(tenantId) {
    const snap = await this.db.collection('crm_customers').get();
    let maxId = 0;
    const prefix = `u${tenantId}_cust`;
    for (const doc of snap.docs) {
      const d = doc.data() || {};
      if (this._matchesTenant(d, tenantId)) {
        const cand = Number(d.id || 0);
        if (cand > maxId) maxId = cand;
      }
      if (doc.id.startsWith(prefix)) {
        const tail = Number(doc.id.slice(prefix.length) || 0);
        if (tail > maxId) maxId = tail;
      }
    }
    return maxId + 1;
  }

  async saveCustomer(payload = {}) {
    const conn = this.connect(false);
    if (!conn.ok || !this.db) return { ok: false, message: conn.error || 'Firebase bağlantısı yok.' };

    const tenantId = await this._resolveActiveTenantId();
    let firstName = String(payload.first_name || '').trim();
    let lastName = String(payload.last_name || '').trim();
    const fullName = String(payload.full_name || `${firstName} ${lastName}`).trim();
    if (!fullName) {
      return { ok: false, message: 'Müşteri adı ve soyadı zorunludur!' };
    }
    if (!firstName) {
      const parts = fullName.split(/\s+/);
      firstName = parts[0] || fullName;
      if (!lastName && parts.length > 1) lastName = parts.slice(1).join(' ');
    }

    const cleanPhone = normalizePhone(payload.phone);
    if (!cleanPhone) {
      return { ok: false, message: 'Geçerli bir telefon numarası giriniz (Örn: 0555 123 45 67)!' };
    }

    const cleanEmail = String(payload.email || '').trim().toLowerCase();
    if (cleanEmail && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(cleanEmail)) {
      return { ok: false, message: 'E-posta adresi formatı geçersiz!' };
    }

    const tags = Array.isArray(payload.tags)
      ? payload.tags.map((t) => String(t).trim()).filter(Boolean).slice(0, 20)
      : [];

    const now = formatTurkeyNow();
    let cid = payload.id ? Number(payload.id) : null;
    let createdAt = now;

    if (!cid) {
      const existingSnap = await this.db.collection('crm_customers').where('phone', '==', cleanPhone).get();
      const dupDoc = existingSnap.docs.find((doc) => this._matchesTenant(doc.data(), tenantId));
      if (dupDoc) {
        const d = dupDoc.data();
        cid = Number(d.id) || Number(dupDoc.id.split('_cust').pop());
        createdAt = d.created_at || now;
      }
    } else {
      const curDoc = await this.db.collection('crm_customers').doc(`u${tenantId}_cust${cid}`).get();
      if (curDoc.exists) {
        createdAt = (curDoc.data() || {}).created_at || now;
      }
    }

    if (!cid) {
      cid = await this._allocateNextCustomerId(tenantId);
    }

    const docId = `u${tenantId}_cust${cid}`;
    const record = {
      id: cid,
      user_id: tenantId,
      first_name: firstName.slice(0, 80),
      last_name: lastName.slice(0, 80),
      full_name: fullName.slice(0, 140),
      phone: cleanPhone,
      email: cleanEmail.slice(0, 160),
      custom_title: String(payload.custom_title || '').trim().slice(0, 120),
      tags,
      note: String(payload.note || '').trim().slice(0, 1000),
      source: String(payload.source || 'crm').slice(0, 40),
      whatsapp_opt_in: payload.whatsapp_opt_in === false ? 0 : 1,
      email_opt_in: payload.email_opt_in === false ? 0 : 1,
      linked_credit_customer_id: payload.linked_credit_customer_id ? Number(payload.linked_credit_customer_id) : null,
      is_active: 1,
      synced_to_cloud: 1,
      created_at: createdAt,
      updated_at: now
    };

    await this.db.collection('crm_customers').doc(docId).set(record, { merge: true });
    this._cache = null;
    return { ok: true, message: `'${fullName}' Firebase bulut rehberine kaydedildi.`, customer: record };
  }

  async archiveCustomer(customerId) {
    const conn = this.connect(false);
    if (!conn.ok || !this.db) return { ok: false, message: conn.error };
    const tenantId = await this._resolveActiveTenantId();
    const cid = Number(customerId);
    if (!cid) return { ok: false, message: 'Geçersiz müşteri ID!' };

    await this.db.collection('crm_customers').doc(`u${tenantId}_cust${cid}`).set({
      is_active: 0,
      updated_at: formatTurkeyNow()
    }, { merge: true });
    this._cache = null;
    return { ok: true, message: 'Müşteri arşivlendi.' };
  }

  async importLegacyCustomers() {
    const dash = await this.fetchFullDashboard(true);
    if (!dash.ok) return dash;

    const tenantId = dash.tenantId || (await this._resolveActiveTenantId());
    const legacyList = dash.customers.filter((c) => !c.is_registered_crm);
    if (legacyList.length === 0) {
      return { ok: true, importedCount: 0, message: 'İçeri aktarılacak yeni Veresiye/Çiftlik müşterisi bulunmuyor.' };
    }

    let nextId = await this._allocateNextCustomerId(tenantId);
    const now = formatTurkeyNow();
    let importedCount = 0;
    const batch = this.db.batch();
    const seenNames = new Set(dash.customers.filter((c) => c.is_registered_crm).map((c) => normalizeNameKey(c.full_name)));

    for (const leg of legacyList) {
      const nk = normalizeNameKey(leg.full_name);
      if (seenNames.has(nk)) continue;
      seenNames.add(nk);

      const cid = nextId++;
      const cleanPhone = normalizePhone(leg.phone) || leg.phone || '';
      const docRef = this.db.collection('crm_customers').doc(`u${tenantId}_cust${cid}`);
      batch.set(docRef, {
        id: cid,
        user_id: tenantId,
        first_name: leg.first_name || leg.full_name,
        last_name: leg.last_name || '',
        full_name: leg.full_name,
        phone: cleanPhone,
        email: '',
        custom_title: '',
        tags: Array.isArray(leg.tags) ? leg.tags : [],
        note: leg.note || '',
        source: leg.source || 'import',
        whatsapp_opt_in: 1,
        email_opt_in: 1,
        linked_credit_customer_id: leg.linked_credit_customer_id || null,
        is_active: 1,
        synced_to_cloud: 1,
        created_at: leg.created_at || now,
        updated_at: now
      });
      importedCount += 1;
    }

    if (importedCount > 0) {
      await batch.commit();
    }
    this._cache = null;
    return {
      ok: true,
      importedCount,
      message: `✅ ${importedCount} mevcut Veresiye/Çiftlik müşterisi CRM rehberine aktarıldı!`
    };
  }

  async logCampaign(entry = {}) {
    const conn = this.connect(false);
    if (!conn.ok || !this.db) return;
    const tenantId = await this._resolveActiveTenantId();
    const now = formatTurkeyNow();
    const docId = `u${tenantId}_camp_${Date.now()}`;
    await this.db.collection('campaign_logs').doc(docId).set({
      user_id: tenantId,
      channel: String(entry.channel || 'whatsapp'),
      title: String(entry.title || 'Kampanya'),
      subject: String(entry.subject || ''),
      template_body: String(entry.template_body || '').slice(0, 2000),
      has_media: Boolean(entry.has_media),
      total_targets: Number(entry.total_targets || 0),
      sent_count: Number(entry.sent_count || 0),
      failed_count: Number(entry.failed_count || 0),
      created_at: now
    });
  }
}

module.exports = {
  FirebaseCrmService,
  normalizePhone,
  renderPersonalizedTemplate
};
