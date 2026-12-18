'use strict';

(function initGallusCrmApp() {
  const api = window.gallusCrm;

  let activeTab = 'customers';
  let allCustomers = [];
  let knownProducts = [];
  let availableStores = [];
  let appSettings = null;
  let selectedCustomerKey = null;
  let selectedCampaignRecipients = new Set();
  let quickMsgContext = null;

  // Selected media state for Single Customer dialog & Bulk Campaign tab
  let quickSelectedMedia = null;
  let campaignSelectedMedia = null;

  if (!('closedBy' in HTMLDialogElement.prototype)) {
    const outside = (e, dlg) => {
      const r = dlg.getBoundingClientRect();
      return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
    };
    for (const dlg of document.querySelectorAll('dialog[closedby="any"]')) {
      let pressedOutside = false;
      dlg.addEventListener('pointerdown', (e) => { pressedOutside = outside(e, dlg); });
      dlg.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e, dlg)) dlg.close(); });
    }
  }

  for (const dlg of document.querySelectorAll('dialog')) {
    dlg.addEventListener('close', () => {
      dlg.returnValue = '';
    });
  }

  function esc(str) {
    const div = document.createElement('div');
    div.textContent = String(str ?? '');
    return div.innerHTML;
  }

  function formatSizeMb(bytes) {
    const mb = Number(bytes || 0) / (1024 * 1024);
    return mb >= 1 ? `${mb.toFixed(1)} MB` : `${Math.max(1, Math.round(Number(bytes || 0) / 1024))} KB`;
  }

  let toastTimer = null;
  function showToast(msg, durationMs = 3800) {
    const el = document.getElementById('toast-container');
    if (!el) return;
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, durationMs);
  }

  function renderTemplateLocal(tpl, cust = {}) {
    const fullName = String(cust.full_name || '').trim() || 'Değerli Müşterimiz';
    const parts = fullName.split(/\s+/);
    const firstName = String(cust.first_name || parts[0] || fullName).trim();
    const lastName = String(cust.last_name || parts.slice(1).join(' ') || '').trim();
    const hitap = String(cust.custom_title || '').trim() || firstName || fullName;
    const lastProd = String(cust.last_product || 'mama ve yem ürünlerimiz').trim();
    const favProd = String(cust.favorite_product || cust.last_product || 'Gallus Mama ürünlerimiz').trim();
    return String(tpl || '')
      .replace(/\{hitap\}/gi, hitap)
      .replace(/\{ad\}/gi, firstName)
      .replace(/\{soyad\}/gi, lastName)
      .replace(/\{tam_ad\}/gi, fullName)
      .replace(/\{telefon\}/gi, cust.phone || '')
      .replace(/\{son_urun\}/gi, lastProd)
      .replace(/\{favori_urun\}/gi, favProd);
  }

  function switchTab(tabId) {
    activeTab = tabId;
    document.querySelectorAll('.nav-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === tabId);
    });
    ['customers', 'campaigns', 'whatsapp', 'settings'].forEach((t) => {
      const pane = document.getElementById(`tab-${t}`);
      if (pane) pane.hidden = t !== tabId;
    });
    if (tabId === 'campaigns') {
      refreshCampaignAudienceList();
    }
  }

  document.querySelectorAll('.nav-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  // ── MEDIA PICKER UI HELPERS ──
  function updateMediaPreviewUI(prefix, mediaObj) {
    const thumb = document.getElementById(`${prefix}-media-thumb`);
    const label = document.getElementById(`${prefix}-media-label`);
    const sub = document.getElementById(`${prefix}-media-sub`);
    const clr = document.getElementById(`btn-${prefix}-clear-media`);

    if (!mediaObj) {
      if (thumb) { thumb.hidden = true; thumb.src = ''; }
      if (label) label.textContent = '🖼️ Ürün Görseli veya 🎬 Videosu Ekle';
      if (sub) sub.textContent = 'Fotoğraf (.jpg, .png, .webp) veya video (.mp4, .mov) seçebilirsiniz.';
      if (clr) clr.hidden = true;
      return;
    }

    if (clr) clr.hidden = false;
    const icon = mediaObj.kind === 'video' ? '🎬 Video Seçildi:' : '🖼️ Görsel Seçildi:';
    if (label) label.textContent = `${icon} ${mediaObj.fileName}`;
    if (sub) sub.textContent = `Boyut: ${formatSizeMb(mediaObj.sizeBytes)} • Mesajla birlikte gönderilecek`;
    if (thumb) {
      if (mediaObj.kind === 'image' && mediaObj.previewDataUrl) {
        thumb.src = mediaObj.previewDataUrl;
        thumb.hidden = false;
      } else {
        thumb.hidden = true;
        thumb.src = '';
      }
    }
  }

  document.getElementById('btn-quick-pick-media')?.addEventListener('click', async () => {
    const res = await api.pickMediaFile();
    if (res && res.ok) {
      quickSelectedMedia = res;
      updateMediaPreviewUI('quick', quickSelectedMedia);
    }
  });
  document.getElementById('btn-quick-clear-media')?.addEventListener('click', () => {
    quickSelectedMedia = null;
    updateMediaPreviewUI('quick', null);
  });

  document.getElementById('btn-camp-pick-media')?.addEventListener('click', async () => {
    const res = await api.pickMediaFile();
    if (res && res.ok) {
      campaignSelectedMedia = res;
      updateMediaPreviewUI('camp', campaignSelectedMedia);
    }
  });
  document.getElementById('btn-camp-clear-media')?.addEventListener('click', () => {
    campaignSelectedMedia = null;
    updateMediaPreviewUI('camp', null);
  });

  // ── DATA LOADING FROM FIREBASE ──
  async function loadDashboardData(force = true) {
    const pill = document.getElementById('firebase-status-pill');
    const refreshBtn = document.getElementById('btn-refresh-cloud');
    if (refreshBtn) refreshBtn.disabled = true;

    try {
      const res = await api.fetchDashboard(force);
      if (!res || !res.ok) {
        if (pill) {
          pill.className = 'status-pill offline';
          pill.textContent = '🔴 Firebase Bağlantı Hatası';
        }
        showToast(res?.error || 'Firebase verileri okunamadı.');
        return;
      }

      allCustomers = Array.isArray(res.customers) ? res.customers : [];
      knownProducts = Array.isArray(res.knownProducts) ? res.knownProducts : [];
      availableStores = Array.isArray(res.stores) ? res.stores : [];

      const storeLabel = res.activeStore?.company_name ? `${res.activeStore.company_name} • ` : '';
      if (pill) {
        pill.className = 'status-pill';
        pill.textContent = `🟢 ${storeLabel}Firebase Aktif`;
      }
      const syncLbl = document.getElementById('sync-time-label');
      if (syncLbl) syncLbl.textContent = `Son eşitleme: ${res.lastSyncAt || '-'}`;

      // Populate store dropdown in Settings
      const storeSel = document.getElementById('tenant-store-select');
      if (storeSel) {
        const curSetting = Number(appSettings?.tenantUserId || 0);
        const autoName = res.activeStore ? `${res.activeStore.company_name} (#${res.tenantId})` : `#${res.tenantId}`;
        storeSel.innerHTML = `<option value="0">✨ Otomatik Algıla (${esc(autoName)})</option>` +
          availableStores.map((st) => `<option value="${st.id}">🏪 ${esc(st.company_name)} (${esc(st.email || 'ID: ' + st.id)})</option>`).join('');
        storeSel.value = String(curSetting);
      }

      const s = res.summary || {};
      document.getElementById('kpi-total-customers').textContent = String(s.total_customers || 0);
      document.getElementById('kpi-phone-customers').textContent = String(s.with_phone_count || 0);
      document.getElementById('kpi-email-customers').textContent = String(s.with_email_count || 0);
      document.getElementById('kpi-tracked-revenue').textContent = `${Number(s.total_tracked_revenue || 0).toLocaleString('tr-TR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₺`;

      const legBtn = document.getElementById('btn-import-legacy');
      const legSpan = document.getElementById('legacy-count-span');
      if (legBtn && legSpan) {
        const cnt = Number(s.unimported_legacy_count || 0);
        legSpan.textContent = String(cnt);
        legBtn.hidden = cnt <= 0;
      }

      const dl = document.getElementById('known-products-datalist');
      if (dl) {
        dl.innerHTML = knownProducts.map((p) => `<option value="${esc(p)}"></option>`).join('');
      }

      renderCustomersTable();
      if (selectedCustomerKey) {
        const found = allCustomers.find((c) => c.doc_id === selectedCustomerKey);
        if (found) renderCustomerDetail(found);
      }
      if (activeTab === 'campaigns') {
        refreshCampaignAudienceList();
      }
    } finally {
      if (refreshBtn) refreshBtn.disabled = false;
    }
  }

  // ── CUSTOMER FILTERING (INCLUDING "SADECE NUMARASI OLANLAR") ──
  function getFilteredCustomers() {
    const q = (document.getElementById('filter-q')?.value || '').trim().toLocaleLowerCase('tr-TR');
    const qDigits = q.replace(/\D/g, '');
    const tag = document.getElementById('filter-tag')?.value || '';
    const contactMode = document.getElementById('filter-contact')?.value || 'all';

    return allCustomers.filter((c) => {
      if (contactMode === 'has_phone' && !c.phone) return false;
      if (contactMode === 'has_email' && !c.email) return false;
      if (tag && !(c.tags || []).includes(tag)) return false;
      if (!q) return true;
      const prodNames = (c.top_products || []).map((p) => p.product_name).join(' ');
      const hay = `${c.full_name} ${c.phone} ${c.email} ${c.custom_title} ${c.note} ${(c.tags || []).join(' ')} ${prodNames}`.toLocaleLowerCase('tr-TR');
      const cDigits = String(c.phone || '').replace(/\D/g, '');
      return hay.includes(q) || (qDigits.length >= 3 && cDigits.includes(qDigits));
    });
  }

  function syncPhoneToggleButtonUI() {
    const contactSel = document.getElementById('filter-contact');
    const btn = document.getElementById('btn-toggle-only-phone');
    if (!contactSel || !btn) return;
    const active = contactSel.value === 'has_phone';
    btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    btn.className = active ? 'btn' : 'btn btn-secondary';
    btn.textContent = active ? '✅ Sadece Numaralılar Açık' : '📞 Sadece Numaralılar';
  }

  document.getElementById('btn-toggle-only-phone')?.addEventListener('click', () => {
    const contactSel = document.getElementById('filter-contact');
    if (!contactSel) return;
    contactSel.value = contactSel.value === 'has_phone' ? 'all' : 'has_phone';
    syncPhoneToggleButtonUI();
    renderCustomersTable();
  });

  document.getElementById('filter-contact')?.addEventListener('change', () => {
    syncPhoneToggleButtonUI();
    renderCustomersTable();
  });

  function renderCustomersTable() {
    const tbody = document.getElementById('customers-tbody');
    if (!tbody) return;
    const list = getFilteredCustomers();

    if (list.length === 0) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; padding:28px; color:var(--text-muted);">Seçili filtreyle eşleşen müşteri bulunamadı.</td></tr>`;
      return;
    }

    tbody.innerHTML = '';
    for (const c of list) {
      const tr = document.createElement('tr');
      if (c.doc_id === selectedCustomerKey) tr.classList.add('selected-row');

      const tagsHtml = (c.tags || []).length
        ? c.tags.map((t) => `<span class="tag-badge">${esc(t)}</span>`).join('')
        : '<span style="color:var(--text-muted); font-size:0.76rem;">—</span>';

      const lastInfo = c.purchase_count > 0
        ? `<div><b>${c.purchase_count}</b> işlem</div><div style="font-size:0.73rem; color:var(--text-muted);">Son: ${esc(c.last_purchase_at.slice(0, 10))}</div>`
        : '<span style="color:var(--text-muted); font-size:0.78rem;">Henüz satış yok</span>';

      tr.innerHTML = `
        <th scope="row">
          <div>${esc(c.full_name)}</div>
          ${c.custom_title ? `<div style="font-size:0.73rem; color:#38bdf8; font-weight:600;">Hitap: ${esc(c.custom_title)}</div>` : ''}
          ${!c.is_registered_crm ? `<div style="font-size:0.7rem; color:#fbbf24;">📒 POS Cari/Çiftlik Kaydı</div>` : ''}
        </th>
        <td>
          <div>${c.phone ? '📞 ' + esc(c.phone) : '<span style="color:#f87171; font-size:0.76rem;">Telefon eklenmemiş</span>'}</div>
          ${c.email ? `<div style="font-size:0.75rem; color:var(--text-muted);">✉️ ${esc(c.email)}</div>` : ''}
        </td>
        <td>${tagsHtml}</td>
        <td>${lastInfo}</td>
        <td style="font-weight:800; color:#4ade80;">
          ${c.total_spent.toLocaleString('tr-TR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₺
          ${c.credit_balance > 0 ? `<div style="font-size:0.72rem; color:#f87171;">Veresiye: ${c.credit_balance.toFixed(2)} ₺</div>` : ''}
        </td>
        <td>
          <div style="display:flex; gap:5px;">
            <button type="button" class="btn btn-whatsapp btn-sm act-wa" ${!c.phone ? 'disabled title="Telefon numarası yok"' : 'title="WhatsApp mesajı gönder"'}>💬</button>
            <button type="button" class="btn btn-secondary btn-sm act-media" ${!c.phone ? 'disabled title="Telefon numarası yok"' : 'title="Ürün görseli veya videosu gönder"'}>🖼️</button>
            <button type="button" class="btn btn-secondary btn-sm act-edit" title="Müşteriyi düzenle / özelleştir">✏️</button>
          </div>
        </td>
      `;

      tr.addEventListener('click', (e) => {
        if (e.target.closest('button')) return;
        selectedCustomerKey = c.doc_id;
        renderCustomersTable();
        renderCustomerDetail(c);
      });

      tr.querySelector('.act-wa')?.addEventListener('click', (e) => {
        e.stopPropagation();
        openQuickMessageDialog(c, 'whatsapp', false);
      });

      tr.querySelector('.act-media')?.addEventListener('click', (e) => {
        e.stopPropagation();
        openQuickMessageDialog(c, 'whatsapp', true);
      });

      tr.querySelector('.act-edit')?.addEventListener('click', (e) => {
        e.stopPropagation();
        openCustomerEditDialog(c);
      });

      tbody.appendChild(tr);
    }
  }

  // ── CUSTOMER DETAIL & ITEMIZED PURCHASE HISTORY + MEDIA SEND BUTTON ──
  function renderCustomerDetail(c) {
    const panel = document.getElementById('customer-detail-card');
    if (!panel || !c) return;

    const topProdsHtml = (c.top_products && c.top_products.length > 0)
      ? `<div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:6px;">
          ${c.top_products.map((p) => `<span class="tag-badge" style="background:rgba(34,197,94,0.14); border-color:rgba(34,197,94,0.35); color:#86efac;">${esc(p.product_name)} (${p.total_qty} ${esc(p.unit)} • ${p.total_amount.toFixed(2)} ₺)</span>`).join('')}
         </div>`
      : '<div style="font-size:0.8rem; color:var(--text-muted); margin-top:4px;">Henüz ürün kaydı bulunmuyor.</div>';

    const purchasesHtml = (c.purchases && c.purchases.length > 0)
      ? c.purchases.map((pur) => {
          const itemsLi = (pur.items || []).length > 0
            ? `<ul class="receipt-items-list">
                ${pur.items.map((it) => `<li><b>${esc(it.product_name)}</b> — ${it.quantity} ${esc(it.unit)} &times; ${Number(it.unit_price).toFixed(2)} ₺ = <b>${Number(it.subtotal).toFixed(2)} ₺</b></li>`).join('')}
               </ul>`
            : `<div style="font-size:0.78rem; color:var(--text-muted); margin-top:4px;">Not: ${esc(pur.note || 'Detaysız satış')}</div>`;

          return `
            <div class="purchase-receipt-card">
              <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
                <span style="font-size:0.8rem; font-weight:800; color:#93c5fd;">🧾 Fiş ${esc(pur.receipt_no)} • ${esc(pur.sold_at.slice(0, 16))}</span>
                <span style="font-weight:800; color:#4ade80;">${Number(pur.total_amount).toFixed(2)} ₺</span>
              </div>
              <div style="font-size:0.73rem; color:var(--text-muted); margin-top:2px;">Ödeme: ${esc(pur.payment_method.toUpperCase())} • Kanal: ${esc(pur.channel)}</div>
              ${itemsLi}
            </div>
          `;
        }).join('')
      : `<div style="padding:18px; text-align:center; color:var(--text-muted); font-size:0.83rem; border:1px dashed var(--border); border-radius:10px;">Bu müşteriye ait eşleşen satış fişi henüz yok. POS satış ekranında Satışı Tamamla diyerek bu müşteriyi seçtiğinizde yaptığı alışverişler anında burada listelenir.</div>`;

    panel.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:flex-start; gap:10px; border-bottom:1px solid var(--border); padding-bottom:12px;">
        <div>
          <h2 style="margin:0; font-size:1.15rem;">👤 ${esc(c.full_name)}</h2>
          <div style="font-size:0.82rem; color:var(--text-muted); margin-top:4px;">
            ${c.phone ? `📞 ${esc(c.phone)}` : '⚠️ Telefon yok'}
            ${c.email ? ` • ✉️ ${esc(c.email)}` : ''}
          </div>
          ${c.custom_title ? `<div style="font-size:0.8rem; color:#38bdf8; margin-top:3px;">Özel Hitap: <b>${esc(c.custom_title)}</b></div>` : ''}
        </div>
        <button type="button" id="detail-edit-btn" class="btn btn-secondary btn-sm">✏️ Özelleştir</button>
      </div>

      ${c.note ? `<div style="margin-top:10px; padding:9px 12px; border-radius:9px; background:rgba(245,158,11,0.12); border:1px solid rgba(245,158,11,0.35); font-size:0.81rem; color:#fde68a;">📝 <b>Özel Not:</b> ${esc(c.note)}</div>` : ''}

      <div style="display:flex; gap:8px; margin-top:12px; flex-wrap:wrap;">
        <button type="button" id="detail-wa-btn" class="btn btn-whatsapp btn-sm" style="flex:1;" ${!c.phone ? 'disabled' : ''}>💬 WhatsApp Mesaj</button>
        <button type="button" id="detail-media-btn" class="btn btn-secondary btn-sm" style="flex:1.15; border-color:#38bdf8; color:#93c5fd;" ${!c.phone ? 'disabled' : ''}>🖼️🎬 Ürün Görseli / Video Gönder</button>
        <button type="button" id="detail-email-btn" class="btn btn-sm" style="flex:0.85;" ${!c.email ? 'disabled' : ''}>📧 E-posta</button>
      </div>

      <div style="margin-top:14px;">
        <div style="font-size:0.8rem; font-weight:800; color:var(--text-muted);">⭐ En Çok Satın Aldığı Ürünler:</div>
        ${topProdsHtml}
      </div>

      <div style="margin-top:16px;">
        <div style="font-size:0.84rem; font-weight:800; margin-bottom:8px;">🛍️ Tüm Alışveriş Fişleri (${c.purchase_count} İşlem • ${c.total_spent.toFixed(2)} ₺)</div>
        ${purchasesHtml}
      </div>
    `;

    panel.querySelector('#detail-edit-btn')?.addEventListener('click', () => openCustomerEditDialog(c));
    panel.querySelector('#detail-wa-btn')?.addEventListener('click', () => openQuickMessageDialog(c, 'whatsapp', false));
    panel.querySelector('#detail-media-btn')?.addEventListener('click', () => openQuickMessageDialog(c, 'whatsapp', true));
    panel.querySelector('#detail-email-btn')?.addEventListener('click', () => openQuickMessageDialog(c, 'email', false));
  }

  // ── CUSTOMER ADD / EDIT DIALOG ──
  const custDialog = document.getElementById('customer-dialog');
  const custForm = document.getElementById('customer-form');

  function openCustomerEditDialog(cust = null) {
    custForm.reset();
    document.getElementById('cust-form-error').textContent = '';
    custForm.querySelectorAll('[aria-invalid]').forEach((el) => el.removeAttribute('aria-invalid'));

    document.getElementById('customer-dialog-title').textContent = cust
      ? `✏️ ${cust.full_name} — Müşteri Özelleştirme`
      : '👤 Yeni Müşteri Kaydı';

    document.getElementById('cust-id').value = cust?.id || '';
    document.getElementById('cust-linked-cc-id').value = cust?.linked_credit_customer_id || '';
    document.getElementById('cust-first-name').value = cust?.first_name || '';
    document.getElementById('cust-last-name').value = cust?.last_name || '';
    document.getElementById('cust-phone').value = cust?.phone || '';
    document.getElementById('cust-email').value = cust?.email || '';
    document.getElementById('cust-title').value = cust?.custom_title || '';
    document.getElementById('cust-note').value = cust?.note || '';

    const tags = new Set(cust?.tags || []);
    custForm.querySelectorAll('input[name="tags"]').forEach((cb) => {
      cb.checked = tags.has(cb.value);
    });

    custDialog.showModal();
  }

  document.getElementById('btn-open-new-customer')?.addEventListener('click', () => openCustomerEditDialog(null));
  document.getElementById('btn-close-customer-dlg')?.addEventListener('click', () => custDialog.close());
  document.getElementById('btn-cancel-customer-dlg')?.addEventListener('click', () => custDialog.close());

  custForm.querySelectorAll('input, textarea').forEach((inp) => {
    inp.addEventListener('input', () => {
      inp.removeAttribute('aria-invalid');
      document.getElementById('cust-form-error').textContent = '';
    });
  });

  custForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const errEl = document.getElementById('cust-form-error');
    const fName = document.getElementById('cust-first-name');
    const lName = document.getElementById('cust-last-name');
    const phone = document.getElementById('cust-phone');
    const email = document.getElementById('cust-email');

    if (!fName.value.trim()) {
      fName.setAttribute('aria-invalid', 'true');
      errEl.textContent = 'Lütfen müşterinin adını giriniz.';
      fName.focus();
      return;
    }
    if (!lName.value.trim()) {
      lName.setAttribute('aria-invalid', 'true');
      errEl.textContent = 'Lütfen müşterinin soyadını giriniz.';
      lName.focus();
      return;
    }
    if (phone.value.replace(/\D/g, '').length < 10) {
      phone.setAttribute('aria-invalid', 'true');
      errEl.textContent = 'Lütfen geçerli bir telefon numarası giriniz (Örn: 0555 123 45 67).';
      phone.focus();
      return;
    }
    if (email.value.trim() && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.value.trim())) {
      email.setAttribute('aria-invalid', 'true');
      errEl.textContent = 'Geçerli bir e-posta adresi giriniz veya boş bırakınız.';
      email.focus();
      return;
    }

    const saveBtn = document.getElementById('btn-save-customer-dlg');
    saveBtn.disabled = true;
    try {
      const checkedTags = Array.from(custForm.querySelectorAll('input[name="tags"]:checked')).map((c) => c.value);
      const res = await api.saveCustomer({
        id: document.getElementById('cust-id').value || null,
        linked_credit_customer_id: document.getElementById('cust-linked-cc-id').value || null,
        first_name: fName.value.trim(),
        last_name: lName.value.trim(),
        full_name: `${fName.value.trim()} ${lName.value.trim()}`.trim(),
        phone: phone.value.trim(),
        email: email.value.trim(),
        custom_title: document.getElementById('cust-title').value.trim(),
        tags: checkedTags,
        note: document.getElementById('cust-note').value.trim(),
        source: 'crm'
      });

      if (res && res.ok) {
        custDialog.close('saved');
        showToast(`✅ ${res.message}`);
        if (res.customer && res.customer.id) {
          selectedCustomerKey = `u${res.customer.user_id}_cust${res.customer.id}`;
        }
        await loadDashboardData(true);
      } else {
        errEl.textContent = res?.message || 'Müşteri kaydedilemedi.';
      }
    } finally {
      saveBtn.disabled = false;
    }
  });

  // ── QUICK SINGLE WHATSAPP / EMAIL + MEDIA DIALOG ──
  const quickDialog = document.getElementById('quick-msg-dialog');
  const quickForm = document.getElementById('quick-msg-form');

  async function openQuickMessageDialog(cust, channel, promptMediaImmediately = false) {
    quickMsgContext = { cust, channel };
    quickSelectedMedia = null;
    updateMediaPreviewUI('quick', null);

    document.getElementById('quick-msg-title').textContent = channel === 'whatsapp'
      ? `💬 WhatsApp & Görsel/Video — ${cust.full_name}`
      : `📧 Özel E-posta & Görsel — ${cust.full_name}`;
    document.getElementById('quick-msg-target-info').textContent = channel === 'whatsapp'
      ? `Alıcı WhatsApp: ${cust.phone}`
      : `Alıcı E-posta: ${cust.email}`;
    document.getElementById('quick-msg-subject-wrap').hidden = channel !== 'email';

    const defaultMsg = cust.last_product
      ? renderTemplateLocal('Merhaba {hitap}, en son aldığınız {son_urun} ürünümüzle ilgili memnuniyetinizi sormak ve yeni ürünümüzü paylaşmak istedik. Mağazamıza bekleriz! 🐾', cust)
      : renderTemplateLocal('Merhaba {hitap}, Gallus Mama\'da size özel yeni ürün ve indirimlerimiz başladı! Mağazamıza bekleriz. 🐾', cust);

    document.getElementById('quick-msg-body').value = defaultMsg;
    const submitBtn = document.getElementById('btn-submit-quick-msg');
    submitBtn.className = channel === 'whatsapp' ? 'btn btn-whatsapp' : 'btn';
    submitBtn.textContent = channel === 'whatsapp' ? '💬 WhatsApp Web ile Gönder' : '📧 E-postayı Gönder';

    quickDialog.showModal();

    if (promptMediaImmediately) {
      const picked = await api.pickMediaFile();
      if (picked && picked.ok) {
        quickSelectedMedia = picked;
        updateMediaPreviewUI('quick', quickSelectedMedia);
      }
    }
  }

  document.getElementById('btn-close-quick-msg')?.addEventListener('click', () => quickDialog.close());
  document.getElementById('btn-cancel-quick-msg')?.addEventListener('click', () => quickDialog.close());

  quickForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!quickMsgContext) return;
    const { cust, channel } = quickMsgContext;
    const bodyText = document.getElementById('quick-msg-body').value.trim();
    const mediaPath = quickSelectedMedia?.filePath || '';

    if (!bodyText && !mediaPath) {
      showToast('⚠️ Lütfen bir mesaj yazın veya ürün görseli/videosu seçin.');
      return;
    }

    const btn = document.getElementById('btn-submit-quick-msg');
    btn.disabled = true;
    try {
      if (channel === 'whatsapp') {
        quickDialog.close('sent');
        switchTab('whatsapp');
        showToast(mediaPath ? '🖼️🎬 Görsel/video WhatsApp sohbetine ekleniyor...' : '💬 WhatsApp sohbeti açılıyor...', 5000);
        const autoSend = appSettings?.whatsappAutoClickSend !== false;
        const res = await api.sendSingleWhatsApp({
          phone: cust.phone,
          message: bodyText,
          mediaPath,
          autoSend
        });
        showToast(res?.message || 'WhatsApp gönderimi tamamlandı.', 4800);
      } else {
        const subjectText = document.getElementById('quick-msg-subject').value.trim() || 'Gallus Mama Bilgilendirme';
        const res = await api.startBulkEmail({
          title: `Tekli E-posta: ${cust.full_name}`,
          recipients: [cust],
          subjectTemplate: subjectText,
          bodyTemplate: bodyText,
          mediaPath
        });
        if (res && res.ok) {
          quickDialog.close('sent');
        }
        showToast(res?.message || 'E-posta işlemi tamamlandı.');
      }
    } finally {
      btn.disabled = false;
    }
  });

  // ── CAMPAIGN AUDIENCE & BULK DISPATCH ──
  function getCampaignFilteredCandidates() {
    const onlyPhone = document.getElementById('camp-only-with-phone')?.checked;
    const tag = document.getElementById('camp-filter-tag')?.value || '';
    const prod = (document.getElementById('camp-filter-product')?.value || '').trim().toLocaleLowerCase('tr-TR');
    const inact = Number(document.getElementById('camp-filter-inactive-days')?.value || 0);

    return allCustomers.filter((c) => {
      if (onlyPhone && !c.phone) return false;
      if (tag) {
        const hasTag = (c.tags || []).includes(tag);
        const boughtMatchingCat = (c.top_products || []).some((p) => p.product_name.toLocaleLowerCase('tr-TR').includes(tag.split(' ')[0].toLocaleLowerCase('tr-TR')));
        if (!hasTag && !boughtMatchingCat) return false;
      }
      if (prod) {
        const boughtProd = (c.top_products || []).some((p) => p.product_name.toLocaleLowerCase('tr-TR').includes(prod));
        if (!boughtProd) return false;
      }
      if (inact === -1 && c.purchase_count < 1) return false;
      if (inact > 0) {
        if (c.days_since_last_purchase == null || c.days_since_last_purchase < inact) return false;
      }
      return true;
    });
  }

  function refreshCampaignAudienceList(autoCheckAll = true) {
    const box = document.getElementById('camp-recipients-checklist');
    if (!box) return;
    const candidates = getCampaignFilteredCandidates();
    if (autoCheckAll) {
      selectedCampaignRecipients = new Set(candidates.map((c) => c.doc_id));
    }

    box.innerHTML = '';
    for (const c of candidates) {
      const row = document.createElement('div');
      row.style.cssText = 'display:flex; align-items:center; gap:8px; padding:6px 8px; border-radius:8px; background:rgba(15,23,42,0.55); font-size:0.82rem;';
      const chkId = `camp_chk_${c.doc_id.replace(/\W+/g, '_')}`;
      const checked = selectedCampaignRecipients.has(c.doc_id);
      row.innerHTML = `
        <input type="checkbox" id="${chkId}" ${checked ? 'checked' : ''} style="accent-color:#22c55e; width:16px; height:16px;">
        <label for="${chkId}" style="flex:1; cursor:pointer; display:flex; justify-content:space-between; gap:8px;">
          <span><b>${esc(c.full_name)}</b> ${c.phone ? `<span style="color:#4ade80; font-size:0.74rem;">(${esc(c.phone)})</span>` : ''}</span>
          <span style="color:var(--text-muted); font-size:0.75rem;">${c.phone ? '💬' : ''} ${c.email ? '📧' : ''}</span>
        </label>
      `;
      const input = row.querySelector('input');
      input.addEventListener('change', () => {
        if (input.checked) selectedCampaignRecipients.add(c.doc_id);
        else selectedCampaignRecipients.delete(c.doc_id);
        updateCampaignSummaryAndPreview();
      });
      box.appendChild(row);
    }
    updateCampaignSummaryAndPreview();
  }

  function getSelectedCampaignCustomerObjects() {
    return allCustomers.filter((c) => selectedCampaignRecipients.has(c.doc_id));
  }

  function updateCampaignSummaryAndPreview() {
    const selected = getSelectedCampaignCustomerObjects();
    const waCount = selected.filter((c) => Boolean(c.phone)).length;
    const emCount = selected.filter((c) => Boolean(c.email)).length;
    const sumEl = document.getElementById('camp-selected-summary');
    if (sumEl) {
      sumEl.textContent = `${selected.length} müşteri seçili (💬 ${waCount} WhatsApp • 📧 ${emCount} E-posta)`;
    }

    const previewEl = document.getElementById('camp-live-preview');
    const bodyTpl = document.getElementById('camp-body')?.value || '';
    if (previewEl) {
      const sampleCust = selected[0] || allCustomers[0] || { full_name: 'Ahmet Yılmaz', first_name: 'Ahmet', custom_title: 'Ahmet Bey', favorite_product: 'Yetişkin Kedi Maması 15 Kg', last_product: 'Kedi Kumu 10 Lt' };
      previewEl.textContent = bodyTpl.trim()
        ? renderTemplateLocal(bodyTpl, sampleCust)
        : 'Mesaj şablonu seçin veya mesajınızı yukarıya yazın...';
    }
  }

  ['camp-only-with-phone', 'camp-filter-tag', 'camp-filter-product', 'camp-filter-inactive-days'].forEach((id) => {
    document.getElementById(id)?.addEventListener('input', () => refreshCampaignAudienceList(true));
    document.getElementById(id)?.addEventListener('change', () => refreshCampaignAudienceList(true));
  });

  document.getElementById('btn-camp-select-all')?.addEventListener('click', () => refreshCampaignAudienceList(true));
  document.getElementById('btn-camp-clear-all')?.addEventListener('click', () => {
    selectedCampaignRecipients.clear();
    refreshCampaignAudienceList(false);
  });

  document.getElementById('btn-send-filtered-campaign')?.addEventListener('click', () => {
    const filtered = getFilteredCustomers();
    if (filtered.some((c) => !c.phone)) {
      const onlyPh = document.getElementById('camp-only-with-phone');
      if (onlyPh) onlyPh.checked = false;
    }
    selectedCampaignRecipients = new Set(filtered.map((c) => c.doc_id));
    switchTab('campaigns');
    refreshCampaignAudienceList(false);
  });

  document.getElementById('camp-body')?.addEventListener('input', updateCampaignSummaryAndPreview);

  document.querySelectorAll('.var-chip').forEach((chip) => {
    chip.addEventListener('click', () => {
      const ta = document.getElementById('camp-body');
      if (!ta) return;
      const token = chip.dataset.insert || '';
      const start = ta.selectionStart || 0;
      const end = ta.selectionEnd || 0;
      ta.value = ta.value.slice(0, start) + token + ta.value.slice(end);
      ta.focus();
      ta.selectionStart = ta.selectionEnd = start + token.length;
      updateCampaignSummaryAndPreview();
    });
  });

  // Launch Bulk WhatsApp (Text + Optional Image/Video!)
  document.getElementById('btn-launch-whatsapp-bulk')?.addEventListener('click', async () => {
    const recipients = getSelectedCampaignCustomerObjects().filter((c) => Boolean(c.phone));
    const bodyTemplate = document.getElementById('camp-body')?.value || '';
    const mediaPath = campaignSelectedMedia?.filePath || '';
    if (recipients.length === 0) {
      showToast('⚠️ Seçili müşteriler arasında telefon numarası kayıtlı kimse yok!');
      return;
    }
    if (!bodyTemplate.trim() && !mediaPath) {
      showToast('⚠️ Lütfen kampanya mesaj metnini yazın veya ürün görseli/videosu seçin!');
      return;
    }

    document.getElementById('campaign-progress-box').hidden = false;
    const res = await api.startBulkWhatsApp({
      title: 'WhatsApp Toplu Kampanya',
      recipients,
      bodyTemplate,
      mediaPath,
      autoClickSend: appSettings?.whatsappAutoClickSend !== false
    });
    if (res?.qrRequired) {
      showToast(res.message, 5000);
      switchTab('whatsapp');
      return;
    }
    showToast(res?.message || 'WhatsApp kampanyası tamamlandı.', 5000);
  });

  // Launch Bulk Email (Text + Optional Image/Video!)
  document.getElementById('btn-launch-email-bulk')?.addEventListener('click', async () => {
    const recipients = getSelectedCampaignCustomerObjects().filter((c) => Boolean(c.email));
    const subjectTemplate = document.getElementById('camp-subject')?.value || '';
    const bodyTemplate = document.getElementById('camp-body')?.value || '';
    const mediaPath = campaignSelectedMedia?.filePath || '';
    if (recipients.length === 0) {
      showToast('⚠️ Seçili müşteriler arasında e-posta adresi kayıtlı kimse yok!');
      return;
    }
    if (!subjectTemplate.trim() || (!bodyTemplate.trim() && !mediaPath)) {
      showToast('⚠️ E-posta gönderimi için konu başlığı ve mesaj/medya gereklidir!');
      return;
    }

    document.getElementById('campaign-progress-box').hidden = false;
    const res = await api.startBulkEmail({
      title: subjectTemplate,
      recipients,
      subjectTemplate,
      bodyTemplate,
      mediaPath
    });
    showToast(res?.message || 'E-posta kampanyası tamamlandı.', 5000);
  });

  // Queue Controls
  document.getElementById('btn-prog-pause')?.addEventListener('click', () => {
    api.pauseWhatsAppQueue();
    document.getElementById('btn-prog-pause').hidden = true;
    document.getElementById('btn-prog-resume').hidden = false;
  });
  document.getElementById('btn-prog-resume')?.addEventListener('click', () => {
    api.resumeWhatsAppQueue();
    document.getElementById('btn-prog-resume').hidden = true;
    document.getElementById('btn-prog-pause').hidden = false;
  });
  document.getElementById('btn-prog-skip')?.addEventListener('click', () => api.skipWhatsAppCurrent());
  document.getElementById('btn-prog-cancel')?.addEventListener('click', () => {
    api.cancelWhatsAppQueue();
    api.cancelEmailQueue();
  });

  api.onCampaignProgress((data) => {
    const box = document.getElementById('campaign-progress-box');
    if (!box) return;
    box.hidden = false;
    const pct = data.total > 0 ? Math.min(100, Math.round((data.currentIndex / data.total) * 100)) : 0;
    document.getElementById('prog-title').textContent = data.channel === 'whatsapp'
      ? '💬 WhatsApp Kampanya Kuyruğu'
      : '📧 Toplu E-posta Gönderimi';
    document.getElementById('prog-counts').textContent = `${data.currentIndex || 0} / ${data.total || 0} (✅ ${data.sentCount || 0})`;
    document.getElementById('prog-bar').style.width = `${pct}%`;
    document.getElementById('prog-status-text').textContent = data.statusText || `${data.customerName || ''} gönderiliyor...`;
  });

  // ── SETTINGS & TOPBAR BUTTONS ──
  async function loadSettingsIntoForms() {
    appSettings = await api.getSettings();
    const smtp = appSettings.smtp || {};
    document.getElementById('smtp-host').value = smtp.host || 'smtp.gmail.com';
    document.getElementById('smtp-port').value = String(smtp.port || 465);
    document.getElementById('smtp-sender-name').value = smtp.senderName || 'Gallus Mama';
    document.getElementById('smtp-user').value = smtp.user || '';
    document.getElementById('smtp-pass').placeholder = appSettings.hasSmtpPassword
      ? '•••••••• (Şifre şifreli kasada kayıtlı — değiştirmek için yeni şifre yazın)'
      : '16 haneli Gmail Uygulama Şifresi veya SMTP şifresi';

    document.getElementById('wa-delay-min').value = String(appSettings.whatsappDelayMinSec || 8);
    document.getElementById('wa-delay-max').value = String(appSettings.whatsappDelayMaxSec || 15);
    document.getElementById('wa-auto-send').checked = appSettings.whatsappAutoClickSend !== false;
    document.getElementById('cred-path-display').textContent = appSettings.resolvedFirebaseCredPath || 'Bulunamadı — lütfen dosya seçin.';

    const tplPicker = document.getElementById('camp-template-picker');
    if (tplPicker && Array.isArray(appSettings.templates)) {
      tplPicker.innerHTML = appSettings.templates.map((t, idx) => `<option value="${idx}">${esc(t.name)}</option>`).join('');
      const applyTpl = (idx) => {
        const chosen = appSettings.templates[idx];
        if (!chosen) return;
        document.getElementById('camp-subject').value = chosen.subject || '';
        document.getElementById('camp-body').value = chosen.body || '';
        updateCampaignSummaryAndPreview();
      };
      tplPicker.onchange = () => applyTpl(Number(tplPicker.value));
      applyTpl(0);
    }
  }

  document.getElementById('smtp-settings-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const portNum = Number(document.getElementById('smtp-port').value || 465);
    appSettings = await api.updateSettings({
      smtp: {
        host: document.getElementById('smtp-host').value.trim(),
        port: portNum,
        secure: portNum === 465,
        senderName: document.getElementById('smtp-sender-name').value.trim(),
        user: document.getElementById('smtp-user').value.trim(),
        password: document.getElementById('smtp-pass').value
      }
    });
    document.getElementById('smtp-pass').value = '';
    await loadSettingsIntoForms();
    showToast('✅ E-posta (SMTP) ayarları güvenle kaydedildi.');
  });

  document.getElementById('btn-test-smtp')?.addEventListener('click', async () => {
    const target = document.getElementById('smtp-user').value.trim();
    showToast('⏳ Test e-postası gönderiliyor...');
    const res = await api.testSmtpEmail(target);
    showToast(res?.message || 'Test tamamlandı.', 5000);
  });

  document.getElementById('general-settings-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const chosenStore = Number(document.getElementById('tenant-store-select')?.value || 0);
    appSettings = await api.updateSettings({
      tenantUserId: chosenStore,
      whatsappDelayMinSec: Number(document.getElementById('wa-delay-min').value || 8),
      whatsappDelayMaxSec: Number(document.getElementById('wa-delay-max').value || 15),
      whatsappAutoClickSend: document.getElementById('wa-auto-send').checked
    });
    showToast('✅ Mağaza ve gönderim ayarları kaydedildi.');
    await loadDashboardData(true);
  });

  document.getElementById('btn-pick-cred')?.addEventListener('click', async () => {
    const res = await api.pickFirebaseCredFile();
    if (res && !res.canceled) {
      await loadSettingsIntoForms();
      await loadDashboardData(true);
    }
  });

  document.getElementById('btn-refresh-cloud')?.addEventListener('click', () => loadDashboardData(true));

  document.getElementById('btn-import-legacy')?.addEventListener('click', async () => {
    const res = await api.importLegacyCustomers();
    showToast(res?.message || 'İçeri aktarma tamamlandı.');
    await loadDashboardData(true);
  });

  document.getElementById('btn-wa-reload')?.addEventListener('click', () => api.reloadWhatsApp());
  document.getElementById('btn-wa-logout')?.addEventListener('click', async () => {
    const res = await api.logoutWhatsApp();
    showToast(res?.message || 'WhatsApp oturumu sıfırlandı.');
  });

  document.getElementById('filter-q')?.addEventListener('input', renderCustomersTable);
  document.getElementById('filter-tag')?.addEventListener('change', renderCustomersTable);
  document.getElementById('customer-filter-form')?.addEventListener('submit', (e) => {
    e.preventDefault();
    renderCustomersTable();
  });

  (async function boot() {
    await loadSettingsIntoForms();
    await loadDashboardData(true);
  })();
})();
