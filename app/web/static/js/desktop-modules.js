/* Gallus Mama Desktop & Web/PWA Shared Interactive Modules
 * - System Status, Offline Queue & Hardware Diagnostics
 * - Enhanced Veresiye Admin Dashboard, Ledger Adjustments, Merge/Archive & WhatsApp Reminder
 * - Blind Stock Count & Closed Bag -> Open Kg Conversion
 * - Admin Control Center (Approvals, 18-Event Notification Prefs, Staff Accounts, Audit CSV, Hardware/AI Events)
 */
(function () {
  'use strict';

  const P = () => window.GallusPlatform || {
    isElectronDesktop: false,
    escapeHtml: (s) => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'),
    openSafeExternalUrl: (u) => window.open(u, '_blank', 'noopener,noreferrer'),
    wakeRender: () => Promise.resolve({}),
    getWakeState: () => ({ status: 'waiting', label: 'Bağlantı bekleniyor' })
  };

  const esc = (s) => P().escapeHtml(s);
  const fmtTl = (v) => `${Number(v || 0).toLocaleString('tr-TR', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₺`;
  const toast = (m) => { if (typeof window.showToast === 'function') window.showToast(m); else console.info(m); };
  const isPatron = () => (window.currentUserRole !== 'calisan') && (sessionStorage.getItem('user_role') !== 'personnel');

  // Native <dialog> factory with Safari/iOS light-dismiss fallback (modern-web-guidance: dialog)
  function ensureDialog(id, titleText) {
    let dlg = document.getElementById(id);
    if (dlg) return dlg;
    dlg = document.createElement('dialog');
    dlg.id = id;
    dlg.className = 'gm-dialog';
    dlg.setAttribute('closedby', 'any');
    dlg.setAttribute('aria-labelledby', `${id}-title`);
    dlg.innerHTML = `
      <div class="gm-dialog-header">
        <h1 id="${id}-title" class="gm-dialog-title">${esc(titleText)}</h1>
        <button type="button" class="gm-close-btn" aria-label="Kapat" data-gm-close>&times;</button>
      </div>
      <div class="gm-dialog-body" id="${id}-body"></div>
    `;
    document.body.appendChild(dlg);

    dlg.querySelector('[data-gm-close]').addEventListener('click', () => dlg.close('close'));
    dlg.addEventListener('close', () => {
      dlg.returnValue = '';
      if (id === 'gm-stock-count-dialog' && P().isElectronDesktop && window.gallusDesktop.hardware) {
        window.gallusDesktop.hardware.setBarcodeMode('sales').catch(() => {});
      }
    });

    // Progressive fallback for browsers lacking <dialog closedby="any"> (e.g. Safari/iOS)
    if (!('closedBy' in HTMLDialogElement.prototype)) {
      const outside = (e) => {
        const r = dlg.getBoundingClientRect();
        return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
      };
      let pressedOutside = false;
      dlg.addEventListener('pointerdown', (e) => { pressedOutside = outside(e); });
      dlg.addEventListener('pointerup', (e) => { if (pressedOutside && outside(e)) dlg.close('backdrop'); });
    }
    return dlg;
  }

  function showModal(id, title) {
    const dlg = ensureDialog(id, title);
    if (!dlg.open) dlg.showModal();
    return document.getElementById(`${id}-body`);
  }

  async function apiJson(url, opts = {}) {
    const fn = typeof window.apiFetch === 'function' ? window.apiFetch : (typeof window.fetchWithAuth === 'function' ? window.fetchWithAuth : fetch);
    const res = await fn(url, opts);
    const data = await res.json().catch(() => ({ ok: false, message: `HTTP ${res.status}` }));
    return { res, data };
  }

  // ════════════════════════════════════════════════════════════════════
  // 1. SİSTEM DURUMU, ÇEVRİMDIŞI KUYRUK & DONANIM TANILAMA MODALI
  // ════════════════════════════════════════════════════════════════════
  let _statusTab = 'overview';

  async function openSystemStatusDialog(initialTab = 'overview') {
    _statusTab = initialTab || 'overview';
    const body = showModal('gm-system-status-dialog', '🖥️ Sistem Durumu, Senkronizasyon & Donanım');
    body.textContent = 'Durum bilgileri yükleniyor...';
    await renderSystemStatusBody(body);
  }

  async function renderSystemStatusBody(body) {
    const isDesktop = P().isElectronDesktop;
    const wake = P().getWakeState();

    let desktopStatus = null;
    let desktopSettings = null;
    let desktopQueue = null;
    let remoteDesktopHeartbeat = null;
    let healthData = null;

    if (isDesktop) {
      [desktopStatus, desktopSettings, desktopQueue] = await Promise.all([
        window.gallusDesktop.getStatus().catch(() => null),
        window.gallusDesktop.getSettings().catch(() => null),
        window.gallusDesktop.getQueue().catch(() => null)
      ]);
    } else {
      const [hRes, dRes] = await Promise.all([
        fetch('/health', { cache: 'no-store' }).then((r) => r.json()).catch(() => null),
        apiJson('/api/desktop/status').then((r) => r.data).catch(() => null)
      ]);
      healthData = hRes;
      remoteDesktopHeartbeat = dRes;
    }

    const renderSt = (desktopStatus && desktopStatus.render) || wake;
    const renderPillCls = renderSt.status === 'connected' ? 'gm-pill-ok' : (renderSt.status === 'offline' ? 'gm-pill-err' : 'gm-pill-warn');
    const sqlite = (desktopStatus && desktopStatus.sqlite) || null;
    const hw = (desktopStatus && desktopStatus.hardware) || null;
    const upd = (desktopStatus && desktopStatus.updater) || null;

    const tabsHtml = `
      <div class="gm-tabs">
        <button type="button" class="gm-tab-btn ${_statusTab === 'overview' ? 'active' : ''}" data-st-tab="overview">📡 Bağlantı & Durum</button>
        ${isDesktop ? `<button type="button" class="gm-tab-btn ${_statusTab === 'queue' ? 'active' : ''}" data-st-tab="queue">📦 Çevrimdışı Kuyruk (${sqlite ? (sqlite.pending + sqlite.conflict + sqlite.failed) : 0})</button>` : ''}
        <button type="button" class="gm-tab-btn ${_statusTab === 'hardware' ? 'active' : ''}" data-st-tab="hardware">🔌 Donanım & AI Hazırlık</button>
        ${isDesktop ? `<button type="button" class="gm-tab-btn ${_statusTab === 'settings' ? 'active' : ''}" data-st-tab="settings">⚙️ Masaüstü Ayarları</button>` : ''}
      </div>
    `;

    let contentHtml = '';

    if (_statusTab === 'overview') {
      const fbOk = isDesktop ? Boolean(renderSt.firebaseConnected) : Boolean(healthData && healthData.has_firebase);
      const ver = (desktopStatus && desktopStatus.appVersion) || (healthData && healthData.version) || '1.0.0';
      contentHtml = `
        <div class="gm-status-grid">
          <div class="gm-status-card">
            <div class="gm-kpi-label">İnternet Bağlantısı</div>
            <span class="gm-pill ${navigator.onLine ? 'gm-pill-ok' : 'gm-pill-err'}">${navigator.onLine ? '🟢 Çevrimiçi' : '🔴 Çevrimdışı'}</span>
          </div>
          <div class="gm-status-card">
            <div class="gm-kpi-label">Render Sunucu Durumu</div>
            <span class="gm-pill ${renderPillCls}">${esc(renderSt.label || renderSt.status)}</span>
            ${renderSt.lastLatencyMs ? `<div style="font-size:0.72rem; color:var(--text-muted);">Gecikme: ${renderSt.lastLatencyMs} ms</div>` : ''}
          </div>
          <div class="gm-status-card">
            <div class="gm-kpi-label">Firebase / Firestore</div>
            <span class="gm-pill ${fbOk ? 'gm-pill-ok' : 'gm-pill-warn'}">${fbOk ? '🟢 Bağlı' : '🟡 Doğrulanıyor / Çevrimdışı'}</span>
          </div>
          <div class="gm-status-card">
            <div class="gm-kpi-label">Bildirim Servisi</div>
            <span class="gm-pill ${renderSt.status === 'connected' ? 'gm-pill-ok' : 'gm-pill-warn'}">${renderSt.status === 'connected' ? '🟢 Web Push Hazır' : '🟡 Kuyrukta Bekliyor'}</span>
          </div>
          <div class="gm-status-card">
            <div class="gm-kpi-label">Platform & Sürüm</div>
            <span class="gm-pill gm-pill-muted">${isDesktop ? '🖥️ Gallus Mama Desktop' : (P().isStandalonePWA ? '📱 iPhone / Mobil PWA' : '🌐 Web Tarayıcı')} · v${esc(ver)}</span>
          </div>
          ${sqlite ? `
            <div class="gm-status-card">
              <div class="gm-kpi-label">Yerel SQLite Önbellek & Kuyruk</div>
              <span class="gm-pill ${sqlite.ready ? 'gm-pill-ok' : 'gm-pill-err'}">${sqlite.ready ? '🟢 Aktif' : '🔴 Hata'}</span>
              <div style="font-size:0.73rem; color:var(--text-muted);">
                Ürün: ${sqlite.cachedProducts || 0} · Bekleyen: <b>${sqlite.pending || 0}</b> · Hata/Çakışma: <b>${(sqlite.failed || 0) + (sqlite.conflict || 0)}</b>
              </div>
              <div style="font-size:0.7rem; color:var(--text-muted);">Son eşitleme: ${esc(sqlite.lastSyncAt ? String(sqlite.lastSyncAt).slice(0, 19).replace('T', ' ') : 'Henüz yapılmadı')}</div>
            </div>
          ` : ''}
        </div>

        <div style="display:flex; gap:8px; flex-wrap:wrap; margin-bottom:14px;">
          <button type="button" class="gm-btn-sm gm-btn-primary" id="gm-btn-wake-now">⚡ Render Sunucusunu Uyandır / Kontrol Et</button>
          ${isDesktop ? '<button type="button" class="gm-btn-sm gm-btn-success" id="gm-btn-sync-now">🔄 Şimdi Senkronize Et</button>' : ''}
          ${isDesktop ? '<button type="button" class="gm-btn-sm" id="gm-btn-toggle-fs">⛶ Tam Ekran (F11)</button>' : ''}
        </div>
      `;

      // Web/PWA: show Store Desktop PC last heartbeat honestly (Section 16)
      if (!isDesktop && remoteDesktopHeartbeat) {
        const dev = remoteDesktopHeartbeat.primary_device;
        contentHtml += `
          <div class="gm-section-box">
            <div style="font-weight:800; font-size:0.88rem; margin-bottom:6px;">🖥️ Mağaza Masaüstü Bilgisayar Durumu (Son Heartbeat)</div>
            ${dev ? `
              <div style="display:flex; flex-direction:column; gap:5px; font-size:0.8rem;">
                <div><b>Cihaz:</b> ${esc(dev.hostname)} (${esc(dev.device_id)}) · v${esc(dev.app_version)}</div>
                <div><b>Durum:</b> <span class="gm-pill ${dev.connection_state === 'online' ? 'gm-pill-ok' : 'gm-pill-warn'}">${esc(dev.status_label)}</span></div>
                <div><b>Son Heartbeat:</b> ${esc(dev.last_seen_at)} (${dev.seconds_since_last_seen != null ? `${dev.seconds_since_last_seen} sn önce` : '-'})</div>
                <div><b>Son Başarılı Senkronizasyon:</b> ${esc(dev.last_sync_at || '-')} · Bekleyen Kuyruk: <b>${dev.pending_queue_count}</b> · Hatalı: <b>${dev.failed_queue_count}</b></div>
              </div>
            ` : `<div style="font-size:0.8rem; color:var(--text-muted);">Henüz bir Gallus Mama Desktop cihazından heartbeat alınmadı. Masaüstü uygulaması açıldığında burada otomatik görünecektir.</div>`}
          </div>
        `;
      }
    } else if (_statusTab === 'queue' && isDesktop) {
      const items = (desktopQueue && desktopQueue.items) || [];
      contentHtml = `
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
          <div style="font-size:0.8rem; color:var(--text-muted);">
            Çevrimdışı işlemler benzersiz UUID ile saklanır; uygulama kapansa bile silinmez. Çakışmalar sessizce üzerine yazılmaz.
          </div>
          <button type="button" class="gm-btn-sm gm-btn-success" id="gm-btn-sync-now">🔄 Kuyruğu Gönder</button>
        </div>
        <div tabindex="0" role="region" aria-label="Çevrimdışı işlem kuyruğu" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead>
              <tr><th>ID</th><th>Tür</th><th>Durum</th><th>Kullanıcı</th><th>Cihaz Zamanı</th><th>Hata / Not</th><th>İşlem</th></tr>
            </thead>
            <tbody>
              ${items.length ? items.map((it) => {
                const stCls = it.status === 'synced' ? 'gm-pill-ok' : (it.status === 'pending' ? 'gm-pill-warn' : 'gm-pill-err');
                return `
                  <tr>
                    <td data-label="ID">#${it.id}</td>
                    <td data-label="Tür"><b>${esc(it.op_type)}</b><div style="font-size:0.68rem; color:var(--text-muted);">${esc(it.op_uuid.slice(0, 8))}</div></td>
                    <td data-label="Durum"><span class="gm-pill ${stCls}">${esc(it.status)}</span></td>
                    <td data-label="Kullanıcı">${esc(it.actor_name || '-')}</td>
                    <td data-label="Zaman">${esc(String(it.device_timestamp || '').slice(0, 19).replace('T', ' '))}</td>
                    <td data-label="Hata">${esc(it.last_error || '—')}</td>
                    <td data-label="İşlem">
                      ${(it.status === 'failed' || it.status === 'conflict' || it.status === 'pending') ? `
                        ${(it.status === 'failed' || it.status === 'conflict') ? `<button type="button" class="gm-btn-sm gm-btn-primary" data-retry-q="${it.id}">Tekrar Dene</button>` : ''}
                        <button type="button" class="gm-btn-sm gm-btn-danger" data-cancel-q="${it.id}">✖ İptal Et</button>
                      ` : '—'}
                    </td>
                  </tr>
                `;
              }).join('') : '<tr><td colspan="7" style="text-align:center; padding:18px; color:var(--text-muted);">Bekleyen veya çakışan yerel işlem yok.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    } else if (_statusTab === 'hardware') {
      const cards = hw ? [hw.printer, hw.barcode, hw.scale, hw.cashDrawer, hw.camera, hw.aiVision] : [
        { label: '80 mm Termal Fiş Yazıcısı', status: 'not_configured', statusLabel: 'Tarayıcı yazdırma (window.print)' },
        { label: 'USB / Kablosuz Barkod Okuyucu', status: 'ready_hid', statusLabel: 'HID Klavye Modu' },
        { label: 'Dijital Terazi (USB/RS232)', status: 'not_configured', statusLabel: 'Yapılandırılmadı' },
        { label: 'Elektronik Para Çekmecesi (ESP32)', status: 'not_configured', statusLabel: 'Yapılandırılmadı' },
        { label: 'Tapo C200 Kamera (RTSP/ONVIF)', status: 'not_configured', statusLabel: 'Yapılandırılmadı' },
        { label: 'Yerel Yapay Zekâ Ürün Hareketi', status: 'not_configured', statusLabel: 'Yapılandırılmadı (Gelecek Faz)' }
      ];
      contentHtml = `
        <div class="gm-status-grid">
          ${cards.map((c) => {
            const cls = (c.status === 'ready' || c.status === 'ready_hid') ? 'gm-pill-ok' : 'gm-pill-muted';
            return `
              <div class="gm-status-card">
                <div style="font-weight:800; font-size:0.84rem;">${esc(c.label)}</div>
                <span class="gm-pill ${cls}">${esc(c.statusLabel)}</span>
                ${c.lastFrameAt ? `<div style="font-size:0.7rem; color:var(--text-muted); margin-top:4px;">Son kare: ${esc(c.lastFrameAt)}</div>` : ''}
                ${c.lastError && c.status !== 'ready' ? `<div style="font-size:0.7rem; color:#f87171; margin-top:4px;">⚠️ ${esc(c.lastError)}</div>` : ''}
                ${c.legalDisclaimer ? `<div style="font-size:0.7rem; color:var(--text-muted); margin-top:4px;">ℹ️ ${esc(c.legalDisclaimer)}</div>` : ''}
              </div>
            `;
          }).join('')}
        </div>
        ${isDesktop ? `
          <div class="gm-section-box">
            <div style="font-weight:800; font-size:0.84rem; margin-bottom:8px;">🖨️ Masaüstü Yazıcı & Barkod Modu</div>
            <div class="gm-form-row">
              <select id="gm-hw-printer-sel" class="gm-select"><option value="">Varsayılan Windows Yazıcısı</option></select>
              <select id="gm-hw-barcode-mode" class="gm-select">
                <option value="sales" ${hw && hw.barcode.mode === 'sales' ? 'selected' : ''}>Barkod Modu: Hızlı Satış</option>
                <option value="stock_count" ${hw && hw.barcode.mode === 'stock_count' ? 'selected' : ''}>Barkod Modu: Kör Stok Sayımı</option>
              </select>
              <button type="button" class="gm-btn-sm gm-btn-primary" id="gm-hw-save-btn">💾 Donanım Ayarını Kaydet</button>
            </div>
            <div style="font-size:0.73rem; color:var(--text-muted);">
              Bağlı olmayan donanımlar (terazi, ESP32 çekmece, kamera) hata olarak gösterilmez ve POS satışını asla engellemez.
            </div>
          </div>
          ${isPatron() ? `
            <div class="gm-section-box">
              <div style="font-weight:800; font-size:0.84rem; margin-bottom:6px;">📹 Tapo C200 Yerel Ağ (LAN) Kamera Kasası (DPAPI Şifreli)</div>
              <div style="font-size:0.73rem; color:var(--text-muted); margin-bottom:8px;">RTSP erişimi yalnızca yerel ağ (192.168.x.x / 10.x.x.x) için kabul edilir; internete açılmaz ve şifreler kaynak koda yazılmaz.</div>
              <form id="gm-cam-creds-form" class="gm-form-row">
                <input type="text" id="gm-cam-host" class="gm-input" placeholder="Kamera LAN IP (örn. 192.168.1.50)" value="${esc((desktopSettings && desktopSettings.cameraHost) || (hw && hw.camera && hw.camera.configuredHost) || '')}">
                <input type="text" id="gm-cam-user" class="gm-input" placeholder="RTSP Kullanıcı Adı">
                <input type="password" id="gm-cam-pass" class="gm-input" placeholder="RTSP Şifre (DPAPI ile şifrelenir)">
                <button type="submit" class="gm-btn-sm gm-btn-primary">🔐 Kasaya Kaydet</button>
              </form>
            </div>
          ` : ''}
        ` : ''}
      `;
    } else if (_statusTab === 'settings' && isDesktop && desktopSettings) {
      contentHtml = `
        <form id="gm-desktop-settings-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.86rem; margin-bottom:10px;">⚙️ Gallus Mama Desktop Ayarları</div>
          <div class="gm-form-row">
            <div>
              <label style="font-size:0.74rem; color:var(--text-muted);">Render Backend Adresi</label>
              <input type="url" id="gm-set-render-url" class="gm-input" value="${esc(desktopSettings.renderUrl)}" ${isPatron() ? '' : 'disabled'}>
            </div>
            <div>
              <label style="font-size:0.74rem; color:var(--text-muted);">Heartbeat Aralığı (saniye, varsayılan 300)</label>
              <input type="number" id="gm-set-hb-sec" class="gm-input" min="60" max="3600" value="${Number(desktopSettings.heartbeatIntervalSec || 300)}" ${isPatron() ? '' : 'disabled'}>
            </div>
          </div>
          <div style="display:flex; flex-direction:column; gap:8px; margin:10px 0; font-size:0.84rem;">
            <label style="display:flex; gap:8px; align-items:center;"><input type="checkbox" id="gm-set-hb-en" ${desktopSettings.heartbeatEnabled ? 'checked' : ''} ${isPatron() ? '' : 'disabled'}> Render otomatik uyandırma & Heartbeat aktif</label>
            <label style="display:flex; gap:8px; align-items:center;"><input type="checkbox" id="gm-set-autolaunch" ${desktopSettings.autoLaunch ? 'checked' : ''}> Windows başlangıcında otomatik aç</label>
            <label style="display:flex; gap:8px; align-items:center;"><input type="checkbox" id="gm-set-kiosk" ${desktopSettings.kioskMode ? 'checked' : ''}> Kiosk modu (Tam ekran kilitli pencere)</label>
          </div>
          <button type="submit" class="gm-btn-sm gm-btn-primary">💾 Masaüstü Ayarlarını Kaydet</button>
        </form>
        <div class="gm-section-box">
          <div style="font-weight:800; font-size:0.84rem; margin-bottom:6px;">🔄 Otomatik Güncelleme & Kod İmzalama Durumu</div>
          <div style="font-size:0.78rem; color:var(--text-muted); line-height:1.5;">
            <div><b>Mevcut Sürüm:</b> v${esc((upd && upd.currentVersion) || '1.0.0')}</div>
            <div><b>Güncelleme Altyapısı:</b> ${esc((upd && upd.message) || 'electron-updater hazır')}</div>
            <div><b>Kod İmzalama:</b> ${esc((upd && upd.codeSigningNote) || 'Sertifika yapılandırılmadı')}</div>
          </div>
          <button type="button" class="gm-btn-sm" id="gm-btn-check-upd" style="margin-top:8px;">🔍 Güncelleme Durumunu Kontrol Et</button>
        </div>
      `;
    }

    body.innerHTML = tabsHtml + contentHtml;

    body.querySelectorAll('[data-st-tab]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        _statusTab = btn.getAttribute('data-st-tab');
        await renderSystemStatusBody(body);
      });
    });

    const wakeBtn = body.querySelector('#gm-btn-wake-now');
    if (wakeBtn) {
      wakeBtn.addEventListener('click', async () => {
        wakeBtn.disabled = true;
        wakeBtn.textContent = '⏳ Uyandırılıyor...';
        await P().wakeRender('manual');
        await renderSystemStatusBody(body);
      });
    }

    const syncBtn = body.querySelector('#gm-btn-sync-now');
    if (syncBtn && isDesktop) {
      syncBtn.addEventListener('click', async () => {
        syncBtn.disabled = true;
        syncBtn.textContent = '⏳ Senkronize ediliyor...';
        await window.gallusDesktop.syncNow();
        toast('✅ Senkronizasyon kontrolü tamamlandı.');
        await renderSystemStatusBody(body);
      });
    }

    const fsBtn = body.querySelector('#gm-btn-toggle-fs');
    if (fsBtn && isDesktop) {
      fsBtn.addEventListener('click', () => window.gallusDesktop.toggleFullscreen());
    }

    body.querySelectorAll('[data-retry-q]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        await window.gallusDesktop.retryQueueItem(Number(btn.getAttribute('data-retry-q')));
        await renderSystemStatusBody(body);
      });
    });
    body.querySelectorAll('[data-dismiss-q]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const reason = await window.askUniversalPrompt('⚠️ Çakışmayı Kapat', 'Çakışmayı kapatma nedeni:', 'Yönetici incelemesi sonrası kapatıldı', { acceptText: '✅ Kapat' });
        if (!reason) return;
        await window.gallusDesktop.dismissConflict(Number(btn.getAttribute('data-dismiss-q')), reason);
        await renderSystemStatusBody(body);
      });
    });
    body.querySelectorAll('[data-cancel-q]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const qId = Number(btn.getAttribute('data-cancel-q'));
        if (!await window.askUniversalConfirm('🗑️ Yerel İşlem İptali', `#${qId} numaralı bekleyen yerel işlemi iptal etmek istiyor musunuz?`, '🗑️ Evet, İptal Et')) return;
        await window.gallusDesktop.cancelQueueItem(qId, 'Sistem Durumu ekranından iptal edildi');
        toast('✅ Bekleyen yerel işlem iptal edildi.');
        if (typeof window.loadRecentPOSSales === 'function') window.loadRecentPOSSales();
        await renderSystemStatusBody(body);
      });
    });

    if (_statusTab === 'hardware' && isDesktop) {
      const sel = body.querySelector('#gm-hw-printer-sel');
      if (sel) {
        const printers = await window.gallusDesktop.hardware.listPrinters().catch(() => []);
        const cfgName = (desktopSettings && desktopSettings.printerName) || '';
        printers.forEach((pr) => {
          const opt = document.createElement('option');
          opt.value = pr.name;
          opt.textContent = `${pr.displayName}${pr.isDefault ? ' (Varsayılan)' : ''}`;
          if (pr.name === cfgName) opt.selected = true;
          sel.appendChild(opt);
        });
      }
      const saveHw = body.querySelector('#gm-hw-save-btn');
      if (saveHw) {
        saveHw.addEventListener('click', async () => {
          const printerName = body.querySelector('#gm-hw-printer-sel')?.value || '';
          const barcodeMode = body.querySelector('#gm-hw-barcode-mode')?.value || 'sales';
          await window.gallusDesktop.updateSettings({ printerName, barcodeMode });
          await window.gallusDesktop.hardware.setBarcodeMode(barcodeMode);
          toast('✅ Donanım ayarları kaydedildi.');
          await renderSystemStatusBody(body);
        });
      }
      const camForm = body.querySelector('#gm-cam-creds-form');
      if (camForm) {
        camForm.addEventListener('submit', async (ev) => {
          ev.preventDefault();
          const r = await window.gallusDesktop.hardware.saveCameraCredentials({
            host: body.querySelector('#gm-cam-host')?.value || '',
            username: body.querySelector('#gm-cam-user')?.value || '',
            password: body.querySelector('#gm-cam-pass')?.value || ''
          });
          toast(r.message || (r.ok ? 'Kaydedildi' : 'Hata'));
          if (r.ok) await renderSystemStatusBody(body);
        });
      }
    }

    const setForm = body.querySelector('#gm-desktop-settings-form');
    if (setForm && isDesktop) {
      setForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const patch = {
          autoLaunch: Boolean(body.querySelector('#gm-set-autolaunch')?.checked),
          kioskMode: Boolean(body.querySelector('#gm-set-kiosk')?.checked)
        };
        if (isPatron()) {
          patch.renderUrl = body.querySelector('#gm-set-render-url')?.value || '';
          patch.heartbeatEnabled = Boolean(body.querySelector('#gm-set-hb-en')?.checked);
          patch.heartbeatIntervalSec = Number(body.querySelector('#gm-set-hb-sec')?.value || 300);
        }
        await window.gallusDesktop.updateSettings(patch);
        toast('✅ Masaüstü ayarları güncellendi.');
        await renderSystemStatusBody(body);
      });
    }

    const updBtn = body.querySelector('#gm-btn-check-upd');
    if (updBtn && isDesktop) {
      updBtn.addEventListener('click', async () => {
        const res = await window.gallusDesktop.checkUpdates();
        toast(res.message || 'Kontrol tamamlandı.');
      });
    }
  }

  // ════════════════════════════════════════════════════════════════════
  // 2. GELİŞMİŞ VERESİYE YÖNETİM PANELİ (BÖLÜM 9 — DESKTOP & iPHONE PWA)
  // ════════════════════════════════════════════════════════════════════
  const verState = { search: '', filter: 'all', sort: 'balance_desc', activeCustomerId: null, customersCache: [] };

  async function openEnhancedVeresiyeDialog(customerId = null) {
    verState.activeCustomerId = customerId ? Number(customerId) : null;
    const body = showModal('gm-veresiye-dialog', '📒 Gelişmiş Veresiye Yönetimi & Tahsilat');
    body.textContent = 'Veresiye verileri yükleniyor...';
    if (verState.activeCustomerId) {
      await renderVeresiyeCustomerDetail(body, verState.activeCustomerId);
    } else {
      await renderVeresiyeDashboard(body);
    }
  }

  async function renderVeresiyeDashboard(body) {
    verState.activeCustomerId = null;
    const qs = new URLSearchParams({ search: verState.search, filter: verState.filter, sort: verState.sort }).toString();
    const { data } = await apiJson(`/api/credit/reports/summary?${qs}`);
    if (!data || !data.ok) {
      // Fallback to existing simple list if offline cache only
      const fb = await apiJson('/api/credit/customers');
      if (fb.data && fb.data.ok) {
        renderVeresiyeOfflineList(body, fb.data);
        return;
      }
      body.textContent = (data && data.message) || 'Veresiye bilgileri yüklenemedi.';
      return;
    }

    const sm = data.summary || {};
    const customers = data.customers || [];
    verState.customersCache = customers;
    const patron = isPatron();

    body.innerHTML = `
      <div class="gm-kpi-grid">
        <div class="gm-kpi-card"><div class="gm-kpi-label">Toplam Veresiye Alacağı</div><div class="gm-kpi-val" style="color:var(--danger);">${fmtTl(sm.total_receivable)}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Bugünkü Tahsilat</div><div class="gm-kpi-val" style="color:var(--success);">${fmtTl(sm.today_collections)}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Bu Haftaki Tahsilat</div><div class="gm-kpi-val" style="color:var(--success);">${fmtTl(sm.week_collections)}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Bu Ayki Tahsilat</div><div class="gm-kpi-val" style="color:var(--success);">${fmtTl(sm.month_collections)}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Vadesi Geçmiş Borç</div><div class="gm-kpi-val" style="color:var(--warning);">${fmtTl(sm.overdue_total)} (${sm.overdue_count || 0})</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Aktif Borçlu Müşteri</div><div class="gm-kpi-val">${sm.debtor_count || 0} / ${sm.customer_count || 0}</div></div>
      </div>

      <!-- HIZLI TAHSİLAT (Personel + Patron) -->
      <form id="gm-ver-collect-form" class="gm-section-box">
        <div style="font-weight:800; font-size:0.84rem; color:var(--success); margin-bottom:8px;">💵 Hızlı Tahsilat Al (Kasaya Yansır)</div>
        <div class="gm-form-row">
          <select id="gm-ver-col-cust" class="gm-select" required>
            <option value="">Müşteri seçiniz *</option>
            ${customers.filter((c) => c.is_active).map((c) => `<option value="${c.id}">${esc(c.name)} (${fmtTl(c.balance)})</option>`).join('')}
          </select>
          <input type="number" id="gm-ver-col-amt" class="gm-input" step="0.01" min="0.01" placeholder="Tutar (₺) *" required>
          <select id="gm-ver-col-pm" class="gm-select">
            <option value="nakit">💵 Nakit (Kasaya Giriş)</option>
            <option value="kart">💳 POS / Kart</option>
            <option value="havale">🏦 Havale / EFT</option>
          </select>
          <input type="text" id="gm-ver-col-note" class="gm-input" placeholder="Açıklama / Not">
          <button type="submit" class="gm-btn-sm gm-btn-success">✅ Tahsilat Kaydet</button>
        </div>
      </form>

      <!-- YENİ MÜŞTERİ + FİLTRE / SIRALAMA / CSV -->
      <div class="gm-section-box">
        <form id="gm-ver-newcust-form" class="gm-form-row" style="margin-bottom:8px;">
          <input type="text" id="gm-ver-new-name" class="gm-input" placeholder="Yeni müşteri adı soyadı *" required>
          <input type="text" id="gm-ver-new-phone" class="gm-input" placeholder="Telefon (05xx...)">
          <input type="text" id="gm-ver-new-note" class="gm-input" placeholder="Müşteri notu">
          <button type="submit" class="gm-btn-sm gm-btn-primary">➕ Yeni Müşteri</button>
        </form>
        <div class="gm-form-row" style="margin-bottom:0;">
          <input type="search" id="gm-ver-search" class="gm-input" placeholder="İsim, telefon veya not ara..." value="${esc(verState.search)}">
          <select id="gm-ver-filter" class="gm-select">
            <option value="all" ${verState.filter === 'all' ? 'selected' : ''}>Tüm Aktif Müşteriler</option>
            <option value="debtors" ${verState.filter === 'debtors' ? 'selected' : ''}>Sadece Borçlular</option>
            <option value="overdue" ${verState.filter === 'overdue' ? 'selected' : ''}>Vadesi Geçmişler</option>
            ${patron ? `<option value="archived" ${verState.filter === 'archived' ? 'selected' : ''}>Arşivlenen Hesaplar</option>` : ''}
          </select>
          <select id="gm-ver-sort" class="gm-select">
            <option value="balance_desc" ${verState.sort === 'balance_desc' ? 'selected' : ''}>Sırala: En Yüksek Borç</option>
            <option value="balance_asc" ${verState.sort === 'balance_asc' ? 'selected' : ''}>Sırala: En Düşük Borç</option>
            <option value="name_asc" ${verState.sort === 'name_asc' ? 'selected' : ''}>Sırala: İsme Göre (A-Z)</option>
            <option value="due_date_asc" ${verState.sort === 'due_date_asc' ? 'selected' : ''}>Sırala: Vade Tarihi</option>
            <option value="last_tx_desc" ${verState.sort === 'last_tx_desc' ? 'selected' : ''}>Sırala: Son İşlem</option>
          </select>
          ${patron ? '<button type="button" class="gm-btn-sm" id="gm-ver-export-csv">📥 Raporu Dışa Aktar (CSV)</button>' : ''}
        </div>
      </div>

      <!-- MÜŞTERİ TABLOSU (Responsive Stacked on iPhone) -->
      <div tabindex="0" role="region" aria-label="Veresiye müşteri listesi" class="gm-table-wrapper">
        <table class="gm-table gm-stackable">
          <thead>
            <tr><th>Müşteri</th><th>Telefon</th><th>Vade</th><th>Son Ödeme</th><th>Bakiye</th><th>İşlem</th></tr>
          </thead>
          <tbody>
            ${customers.length ? customers.map((c) => `
              <tr>
                <td data-label="Müşteri">
                  <b>${esc(c.name)}</b>
                  ${c.is_overdue ? '<span class="gm-pill gm-pill-err" style="margin-left:4px;">Vadesi Geçti</span>' : ''}
                  ${c.note ? `<div style="font-size:0.72rem; color:var(--text-muted);">${esc(c.note)}</div>` : ''}
                </td>
                <td data-label="Telefon">${esc(c.phone || '—')}</td>
                <td data-label="Vade">${esc(c.due_date || '—')}</td>
                <td data-label="Son Ödeme">${esc(c.last_payment_date ? String(c.last_payment_date).slice(0, 10) : '—')}</td>
                <td data-label="Bakiye" style="font-weight:800; color:${c.balance > 0 ? 'var(--danger)' : 'var(--success)'};">${fmtTl(c.balance)}</td>
                <td data-label="İşlem"><button type="button" class="gm-btn-sm gm-btn-primary" data-ver-detail="${c.id}">📋 Detay & Yönet</button></td>
              </tr>
            `).join('') : '<tr><td colspan="6" style="text-align:center; padding:18px; color:var(--text-muted);">Kriterlere uygun müşteri bulunamadı.</td></tr>'}
          </tbody>
        </table>
      </div>
    `;

    body.querySelector('#gm-ver-collect-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const { data: r } = await apiJson('/api/credit/collections', {
        method: 'POST',
        body: JSON.stringify({
          customer_id: Number(body.querySelector('#gm-ver-col-cust').value),
          amount: Number(body.querySelector('#gm-ver-col-amt').value),
          payment_method: body.querySelector('#gm-ver-col-pm').value,
          note: body.querySelector('#gm-ver-col-note').value
        })
      });
      toast(r.message || 'İşlem tamamlandı.');
      if (r.ok) {
        await renderVeresiyeDashboard(body);
        if (typeof window.loadTodayCashSummary === 'function') window.loadTodayCashSummary();
      }
    });

    body.querySelector('#gm-ver-newcust-form').addEventListener('submit', async (ev) => {
      ev.preventDefault();
      const { data: r } = await apiJson('/api/credit/customers', {
        method: 'POST',
        body: JSON.stringify({
          name: body.querySelector('#gm-ver-new-name').value.trim(),
          phone: body.querySelector('#gm-ver-new-phone').value.trim(),
          note: body.querySelector('#gm-ver-new-note').value.trim()
        })
      });
      toast(r.message || 'Müşteri eklendi.');
      if (r.ok) await renderVeresiyeDashboard(body);
    });

    let searchTimer = null;
    body.querySelector('#gm-ver-search').addEventListener('input', (ev) => {
      verState.search = ev.target.value;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => renderVeresiyeDashboard(body), 250);
    });
    body.querySelector('#gm-ver-filter').addEventListener('change', (ev) => { verState.filter = ev.target.value; renderVeresiyeDashboard(body); });
    body.querySelector('#gm-ver-sort').addEventListener('change', (ev) => { verState.sort = ev.target.value; renderVeresiyeDashboard(body); });

    const expBtn = body.querySelector('#gm-ver-export-csv');
    if (expBtn) {
      expBtn.addEventListener('click', () => downloadAuthenticatedFile('/api/credit/reports/export', 'gallus_veresiye_raporu.csv'));
    }

    body.querySelectorAll('[data-ver-detail]').forEach((btn) => {
      btn.addEventListener('click', () => renderVeresiyeCustomerDetail(body, Number(btn.getAttribute('data-ver-detail'))));
    });
  }

  function renderVeresiyeOfflineList(body, payload) {
    const customers = payload.customers || [];
    body.innerHTML = `
      <div class="gm-section-box" style="border-color:var(--warning);">
        ⚠️ Çevrimdışı yerel önbellek gösteriliyor (Son eşitleme: ${esc(payload.last_sync_at || '-')}).
      </div>
      <div tabindex="0" role="region" aria-label="Çevrimdışı veresiye listesi" class="gm-table-wrapper">
        <table class="gm-table gm-stackable">
          <thead><tr><th>Müşteri</th><th>Telefon</th><th>Bakiye</th></tr></thead>
          <tbody>
            ${customers.map((c) => `<tr><td data-label="Müşteri"><b>${esc(c.name)}</b></td><td data-label="Telefon">${esc(c.phone || '—')}</td><td data-label="Bakiye">${fmtTl(c.balance)}</td></tr>`).join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  async function renderVeresiyeCustomerDetail(body, customerId) {
    verState.activeCustomerId = customerId;
    const [{ data }, waResp] = await Promise.all([
      apiJson(`/api/credit/customers/${customerId}`),
      apiJson(`/api/credit/customers/${customerId}/whatsapp-message`).catch(() => ({ data: null }))
    ]);
    if (!data || !data.ok) {
      toast((data && data.message) || 'Müşteri detayı yüklenemedi.');
      await renderVeresiyeDashboard(body);
      return;
    }

    const c = data.customer;
    const txs = data.transactions || [];
    const wa = (waResp && waResp.data && waResp.data.whatsapp) || {};
    const patron = isPatron();
    const otherActive = verState.customersCache.filter((x) => x.id !== c.id && x.is_active);

    body.innerHTML = `
      <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
        <button type="button" class="gm-btn-sm" id="gm-ver-back">← Müşteri Listesine Dön</button>
        <div style="display:flex; gap:6px; flex-wrap:wrap;">
          <button type="button" class="gm-btn-sm" id="gm-ver-stmt-csv">📄 Hesap Ekstresi (CSV)</button>
          <button type="button" class="gm-btn-sm" id="gm-ver-stmt-print">🖨️ Ekstreyi Yazdır</button>
        </div>
      </div>

      <div class="gm-kpi-grid">
        <div class="gm-kpi-card"><div class="gm-kpi-label">Müşteri</div><div class="gm-kpi-val" style="font-size:0.95rem;">${esc(c.name)}</div><div style="font-size:0.74rem; color:var(--text-muted);">${esc(c.phone || 'Telefon yok')}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Güncel Bakiye</div><div class="gm-kpi-val" style="color:${c.balance > 0 ? 'var(--danger)' : 'var(--success)'};">${fmtTl(c.balance)}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Toplam Borç</div><div class="gm-kpi-val">${fmtTl(c.total_debt)}</div></div>
        <div class="gm-kpi-card"><div class="gm-kpi-label">Toplam Ödenen</div><div class="gm-kpi-val" style="color:var(--success);">${fmtTl(c.total_paid)}</div></div>
      </div>

      <!-- WHATSAPP ÖDEME HATIRLATMA (Asla otomatik gönderilmez!) -->
      <div class="gm-section-box" style="border-color:rgba(16,185,129,0.4);">
        <div style="font-weight:800; font-size:0.84rem; color:var(--success); margin-bottom:6px;">💬 WhatsApp Ödeme Hatırlatma (Yönetici Onaylı wa.me)</div>
        <textarea id="gm-wa-msg" class="gm-textarea">${esc(wa.message || '')}</textarea>
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-top:6px;">
          <span style="font-size:0.72rem; color:var(--text-muted);">Mesaj otomatik gönderilmez; butona bastığınızda WhatsApp önizleme ekranında açılır.</span>
          <button type="button" class="gm-btn-sm gm-btn-success" id="gm-wa-open-btn">📲 WhatsApp'ta Hazırla & Aç</button>
        </div>
      </div>

      ${patron ? `
        <!-- PATRON BORÇ DÜZENLEME (Kasa & Stoğa DOKUNMAZ!) -->
        <form id="gm-ver-adjust-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.84rem; color:var(--accent); margin-bottom:6px;">✏️ Yönetici Borç Düzenleme (Satışlara, Kasaya ve Stoğa Yansımaz)</div>
          <div class="gm-form-row">
            <select id="gm-adj-type" class="gm-select" required>
              <option value="set_balance">🎯 Bakiyeyi Doğrudan Belirle</option>
              <option value="manual_debt">➕ Manuel Borç Ekle</option>
              <option value="debt_decrease">➖ Borç Azalt / Düzelt</option>
              <option value="discount">🏷️ İskonto Uygula</option>
              <option value="debt_writeoff">🧹 Borç Sil / Vazgeç</option>
            </select>
            <input type="number" id="gm-adj-amt" class="gm-input" step="0.01" min="0" placeholder="Yeni Bakiye / Tutar (₺) *" required>
            <input type="date" id="gm-adj-due" class="gm-input" title="Yeni Vade Tarihi (opsiyonel)">
            <input type="text" id="gm-adj-reason" class="gm-input" placeholder="Düzenleme nedeni (zorunlu) *" minlength="3" required>
            <button type="submit" class="gm-btn-sm gm-btn-primary">💾 Hareketi Kaydet</button>
          </div>
        </form>

        <!-- PATRON PROFİL, VADE, ARŞİV & BİRLEŞTİRME -->
        <form id="gm-ver-profile-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.84rem; margin-bottom:6px;">👤 Müşteri Profili, Vade & Hesap Yönetimi</div>
          <div class="gm-form-row">
            <input type="text" id="gm-prof-name" class="gm-input" value="${esc(c.name)}" placeholder="Ad Soyad" required>
            <input type="text" id="gm-prof-phone" class="gm-input" value="${esc(c.phone || '')}" placeholder="Telefon">
            <input type="date" id="gm-prof-due" class="gm-input" value="${esc(wa.due_date || '')}" title="Ödeme Vadesi">
            <input type="text" id="gm-prof-note" class="gm-input" value="${esc(c.note || '')}" placeholder="Müşteri notu">
            <button type="submit" class="gm-btn-sm gm-btn-primary">💾 Profili Güncelle</button>
          </div>
          <div style="display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:8px;">
            <button type="button" class="gm-btn-sm gm-btn-danger" id="gm-prof-archive">🗄️ Hesabı Arşivle</button>
            ${otherActive.length ? `
              <select id="gm-merge-target" class="gm-select" style="max-width:220px;">
                <option value="">Birleştirilecek hedef hesap...</option>
                ${otherActive.map((o) => `<option value="${o.id}">${esc(o.name)} (${fmtTl(o.balance)})</option>`).join('')}
              </select>
              <button type="button" class="gm-btn-sm" id="gm-prof-merge">🔗 Bu Hesabı Hedefe Birleştir</button>
            ` : ''}
          </div>
        </form>
      ` : ''}

      <!-- HAREKET GEÇMİŞİ -->
      <div style="font-weight:800; font-size:0.85rem; margin-bottom:6px;">📜 Alışveriş, Ödeme ve Düzeltme Hareketleri (Kayıtlar Silinmez)</div>
      <div tabindex="0" role="region" aria-label="Müşteri hareket dökümü" class="gm-table-wrapper">
        <table class="gm-table gm-stackable">
          <thead>
            <tr><th>Tarih</th><th>Açıklama</th><th>Tür / Yöntem</th><th>Tutar</th><th>Yürüyen Bakiye</th><th>İşlem</th></tr>
          </thead>
          <tbody>
            ${txs.length ? txs.map((t) => {
              const isCanc = t.status === 'cancelled';
              const style = isCanc ? 'opacity:0.5; text-decoration:line-through;' : '';
              return `
                <tr style="${style}">
                  <td data-label="Tarih">${esc(String(t.tx_date || '').slice(0, 16))}</td>
                  <td data-label="Açıklama"><b>${esc(t.description)}</b>${t.product_summary ? `<div style="font-size:0.72rem; color:var(--text-muted);">${esc(t.product_summary)}</div>` : ''}</td>
                  <td data-label="Tür">${esc(t.tx_type)} / ${esc(t.payment_method || '-')}</td>
                  <td data-label="Tutar" style="font-weight:800; color:${t.signed_kurus > 0 ? 'var(--danger)' : 'var(--success)'};">${t.signed_kurus > 0 ? '+' : '-'}${fmtTl(t.amount)}</td>
                  <td data-label="Bakiye" style="font-weight:800;">${fmtTl(t.running_balance)}</td>
                  <td data-label="İşlem">
                    ${(!isCanc && patron) ? `<button type="button" class="gm-btn-sm" data-edit-tx-date="${t.id}" data-cur-date="${esc(t.tx_date || '')}">🕒 Tarih</button>` : (isCanc ? 'İPTAL' : '—')}
                  </td>
                </tr>
              `;
            }).join('') : '<tr><td colspan="6" style="text-align:center; padding:16px; color:var(--text-muted);">Henüz hareket kaydı yok.</td></tr>'}
          </tbody>
        </table>
      </div>
    `;

    body.querySelector('#gm-ver-back').addEventListener('click', () => renderVeresiyeDashboard(body));
    body.querySelector('#gm-ver-stmt-csv').addEventListener('click', () => downloadAuthenticatedFile(`/api/credit/customers/${customerId}/statement?format=csv`, `ekstre_${customerId}.csv`));
    body.querySelector('#gm-ver-stmt-print').addEventListener('click', () => window.print());

    body.querySelector('#gm-wa-open-btn').addEventListener('click', async () => {
      const msgText = body.querySelector('#gm-wa-msg').value.trim();
      const { data: r } = await apiJson(`/api/credit/customers/${customerId}/whatsapp-message`, {
        method: 'POST',
        body: JSON.stringify({ message: msgText })
      });
      if (r && r.ok && r.whatsapp && r.whatsapp.wa_url) {
        P().openSafeExternalUrl(r.whatsapp.wa_url);
      }
    });

    if (patron) {
      body.querySelector('#gm-ver-adjust-form').addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const { data: r } = await apiJson(`/api/credit/customers/${customerId}/adjust`, {
          method: 'POST',
          body: JSON.stringify({
            adjustment_type: body.querySelector('#gm-adj-type').value,
            amount: Number(body.querySelector('#gm-adj-amt').value),
            due_date: body.querySelector('#gm-adj-due').value || null,
            reason: body.querySelector('#gm-adj-reason').value.trim()
          })
        });
        toast(r.message || 'Düzenleme işlendi.');
        if (r.ok) await renderVeresiyeCustomerDetail(body, customerId);
      });

      body.querySelector('#gm-ver-profile-form').addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const { data: r } = await apiJson(`/api/credit/customers/${customerId}`, {
          method: 'PUT',
          body: JSON.stringify({
            name: body.querySelector('#gm-prof-name').value.trim(),
            phone: body.querySelector('#gm-prof-phone').value.trim(),
            due_date: body.querySelector('#gm-prof-due').value || null,
            note: body.querySelector('#gm-prof-note').value.trim()
          })
        });
        toast(r.message || 'Profil güncellendi.');
        if (r.ok) await renderVeresiyeCustomerDetail(body, customerId);
      });

      body.querySelector('#gm-prof-archive').addEventListener('click', async () => {
        const reason = await window.askUniversalPrompt('🗄️ Hesabı Arşivle', 'Arşivleme nedeni (geçmiş kayıtlar silinmez):', 'Hesap kapatıldı', { acceptText: '🗄️ Arşivle' });
        if (reason === null) return;
        const { data: r } = await apiJson(`/api/credit/customers/${customerId}/archive`, {
          method: 'POST',
          body: JSON.stringify({ archive: true, reason })
        });
        toast(r.message || 'Arşivlendi.');
        if (r.ok) await renderVeresiyeDashboard(body);
      });

      const mergeBtn = body.querySelector('#gm-prof-merge');
      if (mergeBtn) {
        mergeBtn.addEventListener('click', async () => {
          const targetId = Number(body.querySelector('#gm-merge-target')?.value || 0);
          if (!targetId) { toast('⚠️ Lütfen hedef hesabı seçiniz.'); return; }
          const reason = await window.askUniversalPrompt('🔗 Hesapları Birleştir', 'Hesap birleştirme nedeni:', 'Aynı müşterinin mükerrer hesabı', { acceptText: '🔗 Birleştir' });
          if (!reason) return;
          const { data: r } = await apiJson('/api/credit/customers/merge', {
            method: 'POST',
            body: JSON.stringify({ source_customer_id: customerId, target_customer_id: targetId, reason })
          });
          toast(r.message || 'Birleştirildi.');
          if (r.ok) await renderVeresiyeCustomerDetail(body, targetId);
        });
      }

      body.querySelectorAll('[data-edit-tx-date]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const txId = Number(btn.getAttribute('data-edit-tx-date'));
          const curDt = btn.getAttribute('data-cur-date') || '';
          const newDate = await window.askUniversalPrompt('📅 İşlem Tarihini Düzenle', 'Yeni işlem tarihi (YYYY-AA-GG SS:DD:SN):', curDt, { acceptText: 'Devam' });
          if (!newDate) return;
          const reason = await window.askUniversalPrompt('📝 Tarih Düzenleme Nedeni', 'Tarih düzenleme nedeni (orijinal kayıt zamanı korunur):', 'Hatalı tarih düzeltmesi', { acceptText: '💾 Kaydet' });
          if (!reason) return;
          const { data: r } = await apiJson(`/api/credit/transactions/${txId}`, {
            method: 'PUT',
            body: JSON.stringify({ tx_date: newDate, reason })
          });
          toast(r.message || 'Güncellendi.');
          if (r.ok) await renderVeresiyeCustomerDetail(body, customerId);
        });
      });
    }
  }

  // ════════════════════════════════════════════════════════════════════
  // 3. KÖR STOK SAYIMI & KAPALI ÇUVAL -> AÇIK MAMA (KG) MODALI (BÖLÜM 11)
  // ════════════════════════════════════════════════════════════════════
  let _scTab = 'count';
  let _scMode = 'full';

  async function openBlindStockCountDialog(initialTab = 'count') {
    _scTab = initialTab || 'count';
    if (P().isElectronDesktop && window.gallusDesktop.hardware) {
      window.gallusDesktop.hardware.setBarcodeMode('stock_count').catch(() => {});
    }
    const body = showModal('gm-stock-count-dialog', '📦 Kör Stok Sayımı & Çuval → Açık Mama (Kg)');
    body.textContent = 'Stok sayım modülü yükleniyor...';
    await renderStockCountBody(body);
  }

  async function renderStockCountBody(body) {
    const patron = isPatron();
    const tabsHtml = `
      <div class="gm-tabs">
        <button type="button" class="gm-tab-btn ${_scTab === 'count' ? 'active' : ''}" data-sc-tab="count">📋 Kör Sayım Yap</button>
        ${patron ? `<button type="button" class="gm-tab-btn ${_scTab === 'review' ? 'active' : ''}" data-sc-tab="review">🔍 Sayım Farkları & Onay</button>` : ''}
        <button type="button" class="gm-tab-btn ${_scTab === 'bag' ? 'active' : ''}" data-sc-tab="bag">🔄 Kapalı Çuval → Açık Mama (Kg)</button>
      </div>
    `;

    let inner = '';

    if (_scTab === 'count') {
      const { data } = await apiJson(`/api/stock-counts/products?mode=${encodeURIComponent(_scMode)}&sample_size=15`);
      const prods = (data && data.products) || [];
      inner = `
        <div class="gm-section-box">
          <div style="font-size:0.8rem; color:var(--text-muted); margin-bottom:8px;">
            🔒 <b>Kör Sayım Modu:</b> Sistemdeki beklenen stok miktarı personele gösterilmez. Boş bırakılan ürünler <b>0 sayılmaz</b>, "Sayılmadı" durumunda kalır. Gönderilen sayım kilitlenir ve gerçek stoğu otomatik değiştirmez.
          </div>
          <div class="gm-form-row" style="margin-bottom:0;">
            <select id="gm-sc-mode" class="gm-select">
              <option value="full" ${_scMode === 'full' ? 'selected' : ''}>Tüm Aktif Ürünler</option>
              <option value="random" ${_scMode === 'random' ? 'selected' : ''}>Rastgele Denetim (15 Ürün)</option>
            </select>
            <input type="search" id="gm-sc-barcode-jump" class="gm-input" placeholder="Barkod okut / ürün adı ara...">
            <input type="text" id="gm-sc-notes" class="gm-input" placeholder="Sayım notu (opsiyonel)">
          </div>
        </div>
        <div tabindex="0" role="region" aria-label="Kör stok sayım listesi" class="gm-table-wrapper">
          <table class="gm-table gm-stackable" id="gm-sc-table">
            <thead><tr><th>Ürün</th><th>Barkod</th><th>Birim</th><th>Fiziksel Sayılan Miktar</th></tr></thead>
            <tbody>
              ${prods.map((p) => `
                <tr data-search="${esc((p.name + ' ' + p.barcode).toLowerCase())}">
                  <td data-label="Ürün"><b>${esc(p.name)}</b><div style="font-size:0.7rem; color:var(--text-muted);">${esc(p.category_name)}</div></td>
                  <td data-label="Barkod">${esc(p.barcode)}</td>
                  <td data-label="Birim">${esc(p.unit)}</td>
                  <td data-label="Sayılan">
                    <input type="number" class="gm-input" style="max-width:130px;" step="${p.unit === 'kg' ? '0.01' : '1'}" min="0" placeholder="Sayılmadı" data-sc-pid="${p.id}">
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
        <div style="margin-top:12px; display:flex; justify-content:flex-end;">
          <button type="button" class="gm-btn-sm gm-btn-success" id="gm-sc-submit-btn">✅ Kör Sayımı Gönder & Kilitle</button>
        </div>
      `;
    } else if (_scTab === 'review' && patron) {
      const { data } = await apiJson('/api/stock-counts');
      const counts = (data && data.counts) || [];
      inner = `
        <div id="gm-sc-review-detail"></div>
        <div tabindex="0" role="region" aria-label="Stok sayım geçmişi" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead><tr><th>#</th><th>Tarih</th><th>Sayan</th><th>Farklı Ürün</th><th>Sayılmayan</th><th>Fark Tutarı</th><th>Durum</th><th>İşlem</th></tr></thead>
            <tbody>
              ${counts.length ? counts.map((c) => `
                <tr>
                  <td data-label="#">#${c.id}</td>
                  <td data-label="Tarih">${esc(String(c.submitted_at || '').slice(0, 16))}</td>
                  <td data-label="Sayan">${esc(c.counted_by)}</td>
                  <td data-label="Farklı" style="font-weight:800; color:${c.discrepancy_count > 0 ? 'var(--danger)' : 'var(--success)'};">${c.discrepancy_count || 0}</td>
                  <td data-label="Sayılmayan">${c.not_counted_count || 0}</td>
                  <td data-label="Fark Tutarı">${fmtTl(c.total_abs_diff_tl)}</td>
                  <td data-label="Durum"><span class="gm-pill gm-pill-muted">${esc(c.status)}</span></td>
                  <td data-label="İşlem"><button type="button" class="gm-btn-sm gm-btn-primary" data-sc-open="${c.id}">İncele</button></td>
                </tr>
              `).join('') : '<tr><td colspan="8" style="text-align:center; padding:18px; color:var(--text-muted);">Henüz gönderilmiş kör stok sayımı yok.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    } else if (_scTab === 'bag') {
      const { data } = await apiJson('/api/products');
      const prods = (data && data.products) || [];
      inner = `
        <form id="gm-bag-conv-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.86rem; margin-bottom:8px;">🔄 Kapalı Mama Çuvalı → Açık Mama (Kg) Dönüşümü</div>
          <div style="font-size:0.78rem; color:var(--text-muted); margin-bottom:10px;">
            Kapalı çuval açıldığında kapalı stoktan (adet) otomatik düşülür ve açık mama stoğuna (kg) eklenir. İşlem denetim kaydına yazılır.
          </div>
          <div class="gm-form-row">
            <div>
              <label style="font-size:0.74rem; color:var(--text-muted);">Kapalı Çuval Ürünü (Adet)</label>
              <select id="gm-bag-closed" class="gm-select" required>
                <option value="">Kapalı çuval seçiniz *</option>
                ${prods.map((p) => `<option value="${p.id}">${esc(p.name)} (${p.stock_quantity} ${esc(p.unit)})</option>`).join('')}
              </select>
            </div>
            <div>
              <label style="font-size:0.74rem; color:var(--text-muted);">Hedef Açık Mama Ürünü (Kg)</label>
              <select id="gm-bag-open" class="gm-select" required>
                <option value="">Açık mama (kg) seçiniz *</option>
                ${prods.map((p) => `<option value="${p.id}">${esc(p.name)} (${p.stock_quantity} ${esc(p.unit)})</option>`).join('')}
              </select>
            </div>
          </div>
          <div class="gm-form-row">
            <input type="number" id="gm-bag-count" class="gm-input" min="1" step="1" value="1" placeholder="Açılan Çuval Adedi *" required>
            <input type="number" id="gm-bag-kg" class="gm-input" min="0.5" step="0.5" value="15" placeholder="Çuval Başına Kg (örn. 15) *" required>
            <input type="text" id="gm-bag-note" class="gm-input" placeholder="Not (opsiyonel)">
            <button type="submit" class="gm-btn-sm gm-btn-success">✅ Dönüşümü Kaydet</button>
          </div>
        </form>
      `;
    }

    body.innerHTML = tabsHtml + inner;

    body.querySelectorAll('[data-sc-tab]').forEach((btn) => {
      btn.addEventListener('click', () => { _scTab = btn.getAttribute('data-sc-tab'); renderStockCountBody(body); });
    });

    const modeSel = body.querySelector('#gm-sc-mode');
    if (modeSel) modeSel.addEventListener('change', (ev) => { _scMode = ev.target.value; renderStockCountBody(body); });

    const jumpInp = body.querySelector('#gm-sc-barcode-jump');
    if (jumpInp) {
      jumpInp.addEventListener('input', (ev) => {
        const q = ev.target.value.trim().toLowerCase();
        body.querySelectorAll('#gm-sc-table tbody tr').forEach((tr) => {
          tr.style.display = (!q || (tr.getAttribute('data-search') || '').includes(q)) ? '' : 'none';
        });
      });
    }

    const subBtn = body.querySelector('#gm-sc-submit-btn');
    if (subBtn) {
      subBtn.addEventListener('click', async () => {
        const items = [];
        body.querySelectorAll('[data-sc-pid]').forEach((inp) => {
          const val = inp.value.trim();
          items.push({
            product_id: Number(inp.getAttribute('data-sc-pid')),
            counted_stock: val === '' ? null : Number(val)
          });
        });
        if (!items.some((i) => i.counted_stock !== null)) {
          toast('⚠️ En az bir ürün için sayılan miktar giriniz.');
          return;
        }
        subBtn.disabled = true;
        const { data: r } = await apiJson('/api/stock-counts/submit', {
          method: 'POST',
          body: JSON.stringify({
            mode: _scMode,
            items,
            notes: body.querySelector('#gm-sc-notes')?.value || '',
            idempotency_key: P().generateUuid()
          })
        });
        toast(r.message || 'Sayım gönderildi.');
        if (r.ok) {
          if (patron) { _scTab = 'review'; await renderStockCountBody(body); }
          else document.getElementById('gm-stock-count-dialog').close();
        } else {
          subBtn.disabled = false;
        }
      });
    }

    body.querySelectorAll('[data-sc-open]').forEach((btn) => {
      btn.addEventListener('click', () => loadStockCountDetail(body, Number(btn.getAttribute('data-sc-open'))));
    });

    const bagForm = body.querySelector('#gm-bag-conv-form');
    if (bagForm) {
      bagForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const { data: r } = await apiJson('/api/products/bag-conversion', {
          method: 'POST',
          body: JSON.stringify({
            closed_product_id: Number(body.querySelector('#gm-bag-closed').value),
            open_product_id: Number(body.querySelector('#gm-bag-open').value),
            bags_opened: Number(body.querySelector('#gm-bag-count').value),
            kg_per_bag: Number(body.querySelector('#gm-bag-kg').value),
            note: body.querySelector('#gm-bag-note').value.trim()
          })
        });
        toast(r.message || 'Dönüşüm tamamlandı.');
        if (r.ok) {
          if (typeof window.loadProducts === 'function') window.loadProducts();
          await renderStockCountBody(body);
        }
      });
    }
  }

  async function loadStockCountDetail(body, countId) {
    const box = body.querySelector('#gm-sc-review-detail');
    if (!box) return;
    const { data } = await apiJson(`/api/stock-counts/${countId}`);
    if (!data || !data.ok) return;
    const items = data.items || [];
    box.innerHTML = `
      <div class="gm-section-box" style="border-color:var(--accent); margin-bottom:12px;">
        <div style="font-weight:800; font-size:0.86rem; margin-bottom:8px;">📊 Sayım #${countId} Detayı (Sayan: ${esc(data.count.counted_by)} · ${esc(data.count.submitted_at)})</div>
        <div tabindex="0" role="region" aria-label="Sayım fark detayı" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Ürün</th><th>Beklenen</th><th>Sayılan</th><th>Fark</th><th>Parasal Fark</th><th>Durum</th><th>Patron Kararı</th></tr></thead>
            <tbody>
              ${items.map((it) => `
                <tr>
                  <td data-label="Ürün"><b>${esc(it.product_name)}</b></td>
                  <td data-label="Beklenen">${it.expected_stock} ${esc(it.unit)}</td>
                  <td data-label="Sayılan">${it.counted_stock == null ? '<i>Sayılmadı</i>' : `${it.counted_stock} ${esc(it.unit)}`}</td>
                  <td data-label="Fark" style="font-weight:800; color:${it.diff_qty ? 'var(--danger)' : 'var(--success)'};">${it.diff_qty == null ? '—' : it.diff_qty}</td>
                  <td data-label="Parasal">${it.diff_qty == null ? '—' : fmtTl(it.diff_value_tl)}</td>
                  <td data-label="Durum"><span class="gm-pill gm-pill-muted">${esc(it.item_status)}</span></td>
                  <td data-label="Karar">
                    ${it.item_status === 'discrepancy' ? `
                      <button type="button" class="gm-btn-sm gm-btn-success" data-sc-resolve="approve_adjust" data-item-id="${it.id}">✅ Stoğa Uygula</button>
                      <button type="button" class="gm-btn-sm gm-btn-danger" data-sc-resolve="request_recount" data-item-id="${it.id}">🔄 Yeniden Sayım</button>
                    ` : '—'}
                  </td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      </div>
    `;
    box.querySelectorAll('[data-sc-resolve]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const action = btn.getAttribute('data-sc-resolve');
        const itemId = Number(btn.getAttribute('data-item-id'));
        const { data: r } = await apiJson(`/api/stock-counts/${countId}/resolve`, {
          method: 'POST',
          body: JSON.stringify({ item_id: itemId, action })
        });
        toast(r.message || 'İşlendi.');
        if (r.ok) {
          if (typeof window.loadProducts === 'function') window.loadProducts();
          await loadStockCountDetail(body, countId);
        }
      });
    });
  }

  // ════════════════════════════════════════════════════════════════════
  // 4. YÖNETİCİ MERKEZİ: ONAYLAR, BİLDİRİM TERCİHLERİ, PERSONEL & DENETİM
  // ════════════════════════════════════════════════════════════════════
  let _admTab = 'approvals';

  async function openAdminControlDialog(initialTab = 'approvals') {
    _admTab = initialTab || 'approvals';
    const body = showModal('gm-admin-control-dialog', '🛡️ Yönetici Onay, Personel, Bildirim & Denetim Merkezi');
    body.textContent = 'Yükleniyor...';
    await renderAdminControlBody(body);
  }

  async function renderAdminControlBody(body) {
    const patron = isPatron();
    const tabsHtml = `
      <div class="gm-tabs">
        <button type="button" class="gm-tab-btn ${_admTab === 'approvals' ? 'active' : ''}" data-adm-tab="approvals">✅ Yönetici Onayları</button>
        ${patron ? `<button type="button" class="gm-tab-btn ${_admTab === 'veresiye' ? 'active' : ''}" data-adm-tab="veresiye">📒 Veresiye Düzelt</button>` : ''}
        ${patron ? `<button type="button" class="gm-tab-btn ${_admTab === 'notifs' ? 'active' : ''}" data-adm-tab="notifs">🔔 Bildirim Tercihleri</button>` : ''}
        ${patron ? `<button type="button" class="gm-tab-btn ${_admTab === 'staff' ? 'active' : ''}" data-adm-tab="staff">👥 Personel & Oturumlar</button>` : ''}
        ${patron ? `<button type="button" class="gm-tab-btn ${_admTab === 'audit' ? 'active' : ''}" data-adm-tab="audit">📜 Denetim & Donanım/AI Olayları</button>` : ''}
      </div>
    `;

    let inner = '';

    if (_admTab === 'approvals') {
      const { data } = await apiJson('/api/approvals');
      const list = (data && data.approvals) || [];
      inner = `
        <form id="gm-apr-create-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.84rem; margin-bottom:8px;">📨 Yönetici Onayı Talep Et (Patron PWA'ya Anında Bildirim Gider)</div>
          <div class="gm-form-row">
            <select id="gm-apr-type" class="gm-select">
              <option value="sale_cancel">Satış İptali</option>
              <option value="sale_return">İade İşlemi</option>
              <option value="price_change">Manuel Fiyat Değişikliği</option>
              <option value="stock_adjustment">Stok Düzeltmesi</option>
              <option value="debt_writeoff">Veresiye Borç Silme</option>
            </select>
            <input type="text" id="gm-apr-title" class="gm-input" placeholder="İşlem özeti (örn. #104 Fiş İadesi) *" required>
            <input type="text" id="gm-apr-reason" class="gm-input" placeholder="Açıklama / Neden *" minlength="3" required>
            <button type="submit" class="gm-btn-sm gm-btn-primary">📤 Onay Talebi Gönder</button>
          </div>
        </form>
        <div tabindex="0" role="region" aria-label="Onay talepleri" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Tarih</th><th>Talep Eden</th><th>İşlem</th><th>Neden</th><th>Durum</th><th>Karar</th></tr></thead>
            <tbody>
              ${list.length ? list.map((a) => `
                <tr>
                  <td data-label="Tarih">${esc(String(a.created_at || '').slice(0, 16))}</td>
                  <td data-label="Talep Eden"><b>${esc(a.requested_by)}</b></td>
                  <td data-label="İşlem">${esc(a.title)}<div style="font-size:0.7rem; color:var(--text-muted);">${esc(a.action_type)}</div></td>
                  <td data-label="Neden">${esc(a.reason)}</td>
                  <td data-label="Durum"><span class="gm-pill ${a.status === 'approved' ? 'gm-pill-ok' : (a.status === 'rejected' ? 'gm-pill-err' : 'gm-pill-warn')}">${esc(a.status)}</span></td>
                  <td data-label="Karar">
                    ${(a.status === 'pending' && patron) ? `
                      <button type="button" class="gm-btn-sm gm-btn-success" data-apr-dec="approved" data-apr-id="${a.id}">✅ Onayla</button>
                      <button type="button" class="gm-btn-sm gm-btn-danger" data-apr-dec="rejected" data-apr-id="${a.id}">❌ Reddet</button>
                    ` : esc(a.decided_by || '—')}
                  </td>
                </tr>
              `).join('') : '<tr><td colspan="6" style="text-align:center; padding:18px; color:var(--text-muted);">Henüz onay talebi yok.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    } else if (_admTab === 'veresiye' && patron) {
      const { data } = await apiJson('/api/credit/customers');
      const customers = (data && data.customers) || [];
      inner = `
        <div class="gm-section-box" style="border-left:4px solid var(--accent);">
          <div style="font-weight:800; font-size:0.86rem; color:var(--text);">📒 Yönetici Veresiye Bakiye Düzeltme</div>
          <div style="font-size:0.76rem; color:var(--text-muted); margin-top:3px;">
            Buradan yapılan bakiye düzeltmeleri yalnızca cari deftere <b>Düzeltme</b> kaydı olarak işlenir; <b>günlük satışlara, ciroya, kasaya ve stoklara kesinlikle yansımaz.</b>
          </div>
        </div>
        <div tabindex="0" role="region" aria-label="Veresiye düzeltme listesi" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Müşteri</th><th>Telefon</th><th>Mevcut Bakiye</th><th>İşlemler</th></tr></thead>
            <tbody>
              ${customers.length ? customers.map((c) => `
                <tr>
                  <td data-label="Müşteri"><b>${esc(c.name)}</b></td>
                  <td data-label="Telefon">${esc(c.phone || '—')}</td>
                  <td data-label="Mevcut Bakiye">
                    <span class="gm-pill ${Number(c.balance || 0) > 0 ? 'gm-pill-warn' : 'gm-pill-ok'}">${fmtTl(c.balance)}</span>
                  </td>
                  <td data-label="İşlemler" style="display:flex; gap:6px; flex-wrap:wrap;">
                    <button type="button" class="gm-btn-sm gm-btn-primary" data-adm-ver-set="${c.id}" data-adm-ver-name="${esc(c.name)}" data-adm-ver-bal="${Number(c.balance || 0).toFixed(2)}">✏️ Bakiyeyi Düzelt</button>
                    <button type="button" class="gm-btn-sm" data-adm-ver-detail="${c.id}">📋 Ekstre</button>
                  </td>
                </tr>
              `).join('') : '<tr><td colspan="4" style="text-align:center; padding:18px; color:var(--text-muted);">Kayıtlı veresiye müşterisi bulunamadı.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    } else if (_admTab === 'notifs' && patron) {
      const [{ data: prefRes }, { data: histRes }] = await Promise.all([
        apiJson('/api/notifications/preferences'),
        apiJson('/api/notifications/history?limit=25')
      ]);
      const prefs = Object.values((prefRes && prefRes.preferences) || {});
      const events = (histRes && histRes.events) || [];
      inner = `
        <form id="gm-notif-prefs-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.86rem; margin-bottom:8px;">🔔 Hangi Olaylarda iPhone PWA / Web Push Bildirimi Gelsin?</div>
          <div style="display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:8px; margin-bottom:10px; font-size:0.8rem;">
            ${prefs.map((p) => `
              <label style="display:flex; gap:8px; align-items:center; background:var(--card); padding:7px 9px; border-radius:8px; border:1px solid var(--border); cursor:pointer;">
                <input type="checkbox" data-notif-key="${esc(p.event_type)}" ${p.enabled ? 'checked' : ''}>
                <span>${esc(p.label)}</span>
              </label>
            `).join('')}
          </div>
          <button type="submit" class="gm-btn-sm gm-btn-primary">💾 Bildirim Tercihlerini Kaydet</button>
        </form>
        <div style="font-weight:800; font-size:0.84rem; margin-bottom:6px;">📬 Son Gönderilen / Kuyruklanan Bildirimler</div>
        <div tabindex="0" role="region" aria-label="Bildirim geçmişi" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Zaman</th><th>Olay</th><th>Başlık</th><th>İçerik</th></tr></thead>
            <tbody>
              ${events.length ? events.map((e) => `
                <tr>
                  <td data-label="Zaman">${esc(String(e.created_at || '').slice(0, 16))}</td>
                  <td data-label="Olay"><span class="gm-pill gm-pill-muted">${esc(e.event_type)}</span></td>
                  <td data-label="Başlık"><b>${esc(e.title)}</b></td>
                  <td data-label="İçerik">${esc(e.body)}</td>
                </tr>
              `).join('') : '<tr><td colspan="4" style="text-align:center; padding:16px; color:var(--text-muted);">Henüz olay bildirimi kaydı yok.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    } else if (_admTab === 'staff' && patron) {
      const { data } = await apiJson('/api/staff/accounts');
      const accts = (data && data.accounts) || [];
      const sess = (data && data.sessions) || [];
      const disallowShared = Boolean(data && data.disallow_shared_staff_login);
      inner = `
        <div class="gm-section-box">
          <label style="display:flex; align-items:center; gap:10px; font-weight:700; font-size:0.84rem; cursor:pointer;">
            <input type="checkbox" id="gm-disallow-shared" ${disallowShared ? 'checked' : ''}>
            <span>🔒 Ortak Çalışan PIN'ini Kapat (Her personel yalnızca kendi kişisel PIN koduyla giriş yapabilsin)</span>
          </label>
        </div>
        <form id="gm-staff-create-form" class="gm-section-box">
          <div style="font-weight:800; font-size:0.84rem; margin-bottom:8px;">➕ Yeni Bireysel Personel Hesabı Oluştur</div>
          <div class="gm-form-row">
            <input type="text" id="gm-st-name" class="gm-input" placeholder="Ad Soyad *" required>
            <input type="text" id="gm-st-user" class="gm-input" placeholder="Kullanıcı adı (örn. elif) *" required>
            <input type="password" id="gm-st-pin" class="gm-input" placeholder="Kişisel PIN (en az 4 rakam) *" pattern="[0-9]{4,10}" required>
            <select id="gm-st-role" class="gm-select">
              <option value="calisan">Çalışan (Kasiyer)</option>
              <option value="patron">Yönetici (Patron)</option>
            </select>
            <button type="submit" class="gm-btn-sm gm-btn-primary">👤 Hesap Oluştur</button>
          </div>
        </form>
        <div tabindex="0" role="region" aria-label="Personel hesapları" class="gm-table-wrapper" style="margin-bottom:12px;">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Ad Soyad</th><th>Kullanıcı Adı</th><th>Rol</th><th>Son Giriş</th><th>Son Çıkış</th></tr></thead>
            <tbody>
              ${accts.length ? accts.map((a) => `
                <tr>
                  <td data-label="Ad"><b>${esc(a.full_name)}</b></td>
                  <td data-label="Kullanıcı">${esc(a.username)}</td>
                  <td data-label="Rol"><span class="gm-pill gm-pill-muted">${esc(a.role)}</span></td>
                  <td data-label="Son Giriş">${esc(a.last_login_at || '—')}</td>
                  <td data-label="Son Çıkış">${esc(a.last_logout_at || '—')}</td>
                </tr>
              `).join('') : '<tr><td colspan="5" style="text-align:center; padding:14px; color:var(--text-muted);">Henüz bireysel personel hesabı eklenmemiş.</td></tr>'}
            </tbody>
          </table>
        </div>
        <div style="font-weight:800; font-size:0.84rem; margin-bottom:6px;">🕒 Son Personel Giriş / Çıkış Oturumları</div>
        <div tabindex="0" role="region" aria-label="Personel oturumları" class="gm-table-wrapper">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Personel</th><th>Rol</th><th>Giriş</th><th>Çıkış</th><th>Cihaz</th></tr></thead>
            <tbody>
              ${sess.length ? sess.map((s) => `
                <tr>
                  <td data-label="Personel"><b>${esc(s.staff_name)}</b></td>
                  <td data-label="Rol">${esc(s.role)}</td>
                  <td data-label="Giriş">${esc(s.login_at)}</td>
                  <td data-label="Çıkış">${esc(s.logout_at || 'Aktif')}</td>
                  <td data-label="Cihaz">${esc(s.device_id || 'Web/PWA')}</td>
                </tr>
              `).join('') : '<tr><td colspan="5" style="text-align:center; padding:14px; color:var(--text-muted);">Henüz oturum kaydı yok.</td></tr>'}
            </tbody>
          </table>
        </div>
      `;
    } else if (_admTab === 'audit' && patron) {
      const [{ data: audRes }, { data: hwRes }] = await Promise.all([
        apiJson('/api/audit-logs?limit=60'),
        apiJson('/api/hardware/events')
      ]);
      const logs = (audRes && audRes.logs) || [];
      const hwEvts = (hwRes && hwRes.hardware_events) || [];
      const aiEvts = (hwRes && hwRes.ai_product_movements) || [];
      inner = `
        <div style="display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;">
          <div style="font-size:0.8rem; color:var(--text-muted);">Denetim kayıtları değişmez (append-only) olarak saklanır.</div>
          <button type="button" class="gm-btn-sm gm-btn-primary" id="gm-audit-csv-btn">📥 Denetim Kayıtlarını Dışa Aktar (CSV)</button>
        </div>
        <div tabindex="0" role="region" aria-label="Denetim kayıtları" class="gm-table-wrapper" style="margin-bottom:12px;">
          <table class="gm-table gm-stackable">
            <thead><tr><th>Sunucu Zamanı</th><th>Kullanıcı</th><th>İşlem</th><th>Varlık</th><th>Neden</th></tr></thead>
            <tbody>
              ${logs.length ? logs.map((l) => `
                <tr>
                  <td data-label="Zaman">${esc(String(l.created_at || '').slice(0, 19))}</td>
                  <td data-label="Kullanıcı"><b>${esc(l.actor_name)}</b> (${esc(l.actor_role)})</td>
                  <td data-label="İşlem"><span class="gm-pill gm-pill-muted">${esc(l.action)}</span></td>
                  <td data-label="Varlık">${esc(l.entity_type)} #${esc(l.entity_id || '-')}</td>
                  <td data-label="Neden">${esc(l.reason || '—')}</td>
                </tr>
              `).join('') : '<tr><td colspan="5" style="text-align:center; padding:16px; color:var(--text-muted);">Kayıt yok.</td></tr>'}
            </tbody>
          </table>
        </div>
        <div class="gm-section-box">
          <div style="font-weight:800; font-size:0.84rem; margin-bottom:4px;">📹 Gelecek Donanım & Yerel AI Ürün Hareketi Olayları</div>
          <div style="font-size:0.76rem; color:var(--text-muted);">
            Elektronik para çekmecesi (ESP32) ve yerel kamera AI analiz servisi şu an yapılandırılmadı. Bağlandığında olaylar burada listelenecektir (Kayıtlı donanım olayı: ${hwEvts.length}, AI hareketi: ${aiEvts.length}).
          </div>
        </div>
      `;
    }

    body.innerHTML = tabsHtml + inner;

    body.querySelectorAll('[data-adm-tab]').forEach((btn) => {
      btn.addEventListener('click', () => { _admTab = btn.getAttribute('data-adm-tab'); renderAdminControlBody(body); });
    });

    body.querySelectorAll('[data-adm-ver-set]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const cid = Number(btn.getAttribute('data-adm-ver-set'));
        const cname = btn.getAttribute('data-adm-ver-name') || 'Müşteri';
        const curBal = btn.getAttribute('data-adm-ver-bal') || '0.00';
        const rawVal = await window.askUniversalPrompt(
          '✏️ Veresiye Bakiyesini Düzelt',
          `${cname} için yeni hedef borç bakiyesini (₺) girin.\n(Mevcut Bakiye: ${curBal} ₺ — Satışlara ve kasaya yansımaz)`,
          curBal,
          { numeric: true, placeholder: '0.00', acceptText: 'Devam' }
        );
        if (rawVal === null) return;
        const parsedVal = Math.round(parseFloat(String(rawVal).replace(',', '.').trim()) * 100) / 100;
        if (isNaN(parsedVal) || parsedVal < 0) {
          toast('❌ Geçersiz tutar!');
          return;
        }
        const reason = await window.askUniversalPrompt(
          '📝 Düzeltme Nedeni',
          `${cname} bakiyesi ${curBal} ₺ → ${parsedVal.toFixed(2)} ₺ olarak güncellenecek.\nDenetim kaydı için neden giriniz:`,
          'Yönetici bakiye düzeltmesi',
          { acceptText: '💾 Kaydet' }
        );
        if (!reason || !reason.trim()) return;
        const { data: r } = await apiJson(`/api/credit/customers/${cid}/adjust`, {
          method: 'POST',
          body: JSON.stringify({
            adjustment_type: 'set_balance',
            amount: parsedVal,
            reason: reason.trim()
          })
        });
        toast((r && r.message) || 'Veresiye bakiyesi güncellendi.');
        if (r && r.ok) {
          if (typeof window.loadCreditCustomers === 'function') window.loadCreditCustomers();
          await renderAdminControlBody(body);
        }
      });
    });

    body.querySelectorAll('[data-adm-ver-detail]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cid = Number(btn.getAttribute('data-adm-ver-detail'));
        openVeresiyeAdminDialog(cid);
      });
    });

    const aprForm = body.querySelector('#gm-apr-create-form');
    if (aprForm) {
      aprForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const { data: r } = await apiJson('/api/approvals', {
          method: 'POST',
          body: JSON.stringify({
            action_type: body.querySelector('#gm-apr-type').value,
            entity_type: 'pos_operation',
            title: body.querySelector('#gm-apr-title').value.trim(),
            reason: body.querySelector('#gm-apr-reason').value.trim()
          })
        });
        toast(r.message || 'Talep gönderildi.');
        if (r.ok) await renderAdminControlBody(body);
      });
    }

    body.querySelectorAll('[data-apr-dec]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const decision = btn.getAttribute('data-apr-dec');
        const id = Number(btn.getAttribute('data-apr-id'));
        const note = await window.askUniversalPrompt(
          decision === 'approved' ? '✅ Talebi Onayla' : '❌ Talebi Reddet',
          decision === 'approved' ? 'Onay notu (opsiyonel):' : 'Ret nedeni:',
          '',
          { acceptText: decision === 'approved' ? '✅ Onayla' : '❌ Reddet' }
        );
        if (note === null) return;
        const { data: r } = await apiJson(`/api/approvals/${id}/decide`, {
          method: 'POST',
          body: JSON.stringify({ decision, note })
        });
        toast(r.message || 'Karar kaydedildi.');
        if (r.ok) await renderAdminControlBody(body);
      });
    });

    const prefForm = body.querySelector('#gm-notif-prefs-form');
    if (prefForm) {
      prefForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const prefs = {};
        body.querySelectorAll('[data-notif-key]').forEach((chk) => {
          prefs[chk.getAttribute('data-notif-key')] = chk.checked;
        });
        const { data: r } = await apiJson('/api/notifications/preferences', {
          method: 'POST',
          body: JSON.stringify({ preferences: prefs })
        });
        toast(r.message || 'Tercihler kaydedildi.');
      });
    }

    const disallowChk = body.querySelector('#gm-disallow-shared');
    if (disallowChk) {
      disallowChk.addEventListener('change', async () => {
        const { data: r } = await apiJson('/api/staff/accounts', {
          method: 'POST',
          body: JSON.stringify({ disallow_shared_staff_login: disallowChk.checked })
        });
        toast(r.message || 'Güvenlik politikası güncellendi.');
      });
    }

    const stForm = body.querySelector('#gm-staff-create-form');
    if (stForm) {
      stForm.addEventListener('submit', async (ev) => {
        ev.preventDefault();
        const { data: r } = await apiJson('/api/staff/accounts', {
          method: 'POST',
          body: JSON.stringify({
            full_name: body.querySelector('#gm-st-name').value.trim(),
            username: body.querySelector('#gm-st-user').value.trim(),
            pin: body.querySelector('#gm-st-pin').value.trim(),
            role: body.querySelector('#gm-st-role').value
          })
        });
        toast(r.message || 'Personel oluşturuldu.');
        if (r.ok) await renderAdminControlBody(body);
      });
    }

    const auditCsvBtn = body.querySelector('#gm-audit-csv-btn');
    if (auditCsvBtn) {
      auditCsvBtn.addEventListener('click', () => downloadAuthenticatedFile('/api/audit-logs/export', 'gallus_denetim_kayitlari.csv'));
    }
  }

  async function downloadAuthenticatedFile(url, filename) {
    try {
      const fn = typeof window.fetchWithAuth === 'function' ? window.fetchWithAuth : fetch;
      const res = await fn(url);
      if (!res.ok) { toast('⚠️ Dosya indirilemedi.'); return; }
      const blob = await res.blob();
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = objUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objUrl), 2000);
    } catch (_) {
      toast('⚠️ Dışa aktarma hatası.');
    }
  }

  // Deep-link dispatcher for Push Notification clicks (Section 8)
  function handleDeepLinks() {
    const params = new URLSearchParams(window.location.search);
    const open = params.get('open');
    if (!open) return;
    setTimeout(() => {
      if (open === 'credit') openEnhancedVeresiyeDialog(params.get('customer_id'));
      else if (open === 'approvals') openAdminControlDialog('approvals');
      else if (open === 'stock-counts') openBlindStockCountDialog(isPatron() ? 'review' : 'count');
      else if (open === 'system-status') openSystemStatusDialog('overview');
      else if (open === 'audit' || open === 'hardware-events') openAdminControlDialog('audit');
    }, 900);
  }

  // Expose clean global hooks and upgrade existing Veresiye button cleanly
  window.GallusModules = {
    openSystemStatusDialog,
    openEnhancedVeresiyeDialog,
    openBlindStockCountDialog,
    openAdminControlDialog
  };

  window.addEventListener('DOMContentLoaded', () => {
    // Wire existing Veresiye header button cleanly to our enhanced Veresiye Admin & Staff dialog
    const verBtn = document.getElementById('credit-header-badge');
    if (verBtn) {
      verBtn.onclick = () => openEnhancedVeresiyeDialog();
    }
    handleDeepLinks();
  });
})();
