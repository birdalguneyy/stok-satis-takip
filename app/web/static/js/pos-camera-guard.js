'use strict';

/**
 * Gallus Mama POS — Gelişmiş AI Kamera Koruma, Sürekli Hırsızlık Sireni,
 * Kanıt SS, Çalışan Hafızası, 3 Dakika Hareket Kaydı, En Çok Gelen Müşteriler & Ortam Temizliği Katmanı
 */
(function initGallusPosCameraGuard() {
  const beepedPromptIds = new Set();
  let latestStats = null;
  let activePrompts = [];
  let continuousAlarmActive = false;
  let continuousAlarmReason = '';
  let continuousSirenTimer = null;
  let audioCtx = null;

  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function getFetcher() {
    return typeof window.fetchWithAuth === 'function' ? window.fetchWithAuth : window.fetch.bind(window);
  }

  function playGuardBeeps(count) {
    const n = Math.max(1, Math.min(3, Number(count || 1)));
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      if (!audioCtx) audioCtx = new Ctx();
      if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});

      const freq = n === 3 ? 2180 : (n === 2 ? 1820 : 1420);
      const dur = n === 3 ? 0.21 : (n === 2 ? 0.17 : 0.14);
      const gap = 0.10;
      const startBase = audioCtx.currentTime + 0.02;

      for (let i = 0; i < n; i++) {
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = n === 3 ? 'sawtooth' : 'sine';
        osc.frequency.setValueAtTime(freq, startBase + i * (dur + gap));
        gain.gain.setValueAtTime(0.001, startBase + i * (dur + gap));
        gain.gain.exponentialRampToValueAtTime(n === 3 ? 0.30 : 0.18, startBase + i * (dur + gap) + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.001, startBase + i * (dur + gap) + dur);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(startBase + i * (dur + gap));
        osc.stop(startBase + i * (dur + gap) + dur + 0.02);
      }
    } catch (_) {}
  }

  function syncContinuousSirenLoop() {
    if (continuousAlarmActive) {
      if (!continuousSirenTimer) {
        playGuardBeeps(3);
        continuousSirenTimer = setInterval(() => {
          if (continuousAlarmActive) playGuardBeeps(3);
        }, 2200);
      }
    } else if (continuousSirenTimer) {
      clearInterval(continuousSirenTimer);
      continuousSirenTimer = null;
    }
  }

  function ensureStyles() {
    if (document.getElementById('gm-pos-guard-styles')) return;
    const st = document.createElement('style');
    st.id = 'gm-pos-guard-styles';
    st.textContent = `
      #gm-continuous-siren-bar {
        position: fixed;
        top: 0;
        left: 0;
        right: 0;
        z-index: 2147483620;
        background: linear-gradient(90deg, #991b1b, #dc2626, #991b1b);
        color: #fff;
        padding: 10px 18px;
        display: none;
        align-items: center;
        justify-content: space-between;
        gap: 14px;
        font-family: 'Segoe UI', system-ui, sans-serif;
        box-shadow: 0 6px 24px rgba(220, 38, 38, 0.55);
        animation: gmSirenPulse 1s infinite alternate;
      }
      #gm-continuous-siren-bar.active { display: flex; }
      @keyframes gmSirenPulse {
        from { background: #b91c1c; }
        to { background: #ef4444; }
      }
      #gm-pos-prompt-stack {
        position: fixed;
        top: 66px;
        right: 16px;
        width: min(430px, calc(100vw - 32px));
        z-index: 2147483500;
        display: flex;
        flex-direction: column;
        gap: 10px;
        pointer-events: none;
      }
      .gm-guard-card {
        pointer-events: auto;
        background: #0f172a;
        color: #f8fafc;
        border-radius: 12px;
        padding: 13px 14px;
        box-shadow: 0 14px 34px rgba(0, 0, 0, 0.42);
        border-left: 5px solid #38bdf8;
        font-family: 'Segoe UI', system-ui, sans-serif;
        animation: gmGuardSlideIn 0.22s ease-out;
      }
      .gm-guard-card.sev-warning { border-left-color: #f59e0b; background: #1c1917; }
      .gm-guard-card.sev-danger { border-left-color: #ef4444; background: #2a1215; }
      .gm-guard-card.sev-critical {
        border-left-color: #ff2e4c;
        background: #3b0a14;
        box-shadow: 0 0 0 2px #ef4444, 0 16px 38px rgba(239, 68, 68, 0.45);
      }
      @keyframes gmGuardSlideIn {
        from { opacity: 0; transform: translateX(22px); }
        to { opacity: 1; transform: translateX(0); }
      }
      .gm-guard-title {
        font-weight: 800;
        font-size: 0.9rem;
        margin-bottom: 5px;
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
      }
      .gm-guard-q {
        font-size: 0.85rem;
        line-height: 1.42;
        color: #e2e8f0;
        margin-bottom: 10px;
      }
      .gm-guard-actions { display: flex; flex-wrap: wrap; gap: 6px; }
      .gm-guard-btn {
        border: 0;
        border-radius: 7px;
        padding: 6px 10px;
        font-size: 0.76rem;
        font-weight: 700;
        cursor: pointer;
        color: #fff;
        background: #334155;
      }
      .gm-guard-btn:hover { filter: brightness(1.12); }
      .gm-guard-btn.ok { background: #059669; }
      .gm-guard-btn.sale { background: #2563eb; }
      .gm-guard-btn.alarm { background: #dc2626; }
      .gm-guard-ss-row {
        display: flex;
        gap: 6px;
        margin-bottom: 8px;
      }
      .gm-guard-snap {
        flex: 1;
        max-height: 132px;
        object-fit: cover;
        border-radius: 8px;
        border: 1px solid rgba(255,255,255,0.16);
      }
      .gm-guard-crop {
        width: 84px;
        max-height: 132px;
        object-fit: cover;
        border-radius: 8px;
        border: 2px solid #ef4444;
      }
      #gm-ai-guard-pill {
        position: fixed;
        bottom: 5px;
        right: 14px;
        z-index: 2147483490;
        background: #0f3d4c;
        color: #ecfeff;
        border: 1px solid rgba(125, 211, 252, 0.35);
        border-radius: 7px;
        padding: 6px 11px;
        font: 600 12px 'Segoe UI', system-ui, sans-serif;
        cursor: pointer;
        box-shadow: 0 4px 14px rgba(0,0,0,0.25);
      }
      #gm-ai-guard-pill:hover { background: #155e75; }
      #gm-ai-guard-modal {
        position: fixed;
        inset: 0;
        z-index: 2147483550;
        background: rgba(2, 6, 23, 0.72);
        display: none;
        align-items: center;
        justify-content: center;
        padding: 16px;
      }
      #gm-ai-guard-modal.open { display: flex; }
      .gm-ai-dialog {
        background: #0f172a;
        color: #f1f5f9;
        width: min(980px, 100%);
        max-height: 90vh;
        overflow-y: auto;
        border-radius: 14px;
        padding: 18px;
        border: 1px solid #334155;
        font-family: 'Segoe UI', system-ui, sans-serif;
      }
      .gm-ai-kpi-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(125px, 1fr));
        gap: 8px;
        margin: 12px 0;
      }
      .gm-ai-kpi {
        background: #1e293b;
        padding: 10px;
        border-radius: 10px;
        border: 1px solid #334155;
      }
      .gm-ai-kpi b { display: block; font-size: 1.12rem; color: #38bdf8; }
      .gm-ai-kpi span { font-size: 0.72rem; color: #94a3b8; }
      .gm-ai-section {
        background: #1e293b;
        border-radius: 10px;
        padding: 11px 13px;
        margin-bottom: 12px;
        border: 1px solid #334155;
      }
    `;
    document.head.appendChild(st);
  }

  function ensureContainers() {
    ensureStyles();
    let siren = document.getElementById('gm-continuous-siren-bar');
    if (!siren) {
      siren = document.createElement('div');
      siren.id = 'gm-continuous-siren-bar';
      siren.innerHTML = `
        <div style="font-weight:800; font-size:0.95rem;">
          🚨 SÜREKLİ HIRSIZLIK ALARMI ÇALIYOR: <span id="gm-siren-reason"></span>
        </div>
        <button type="button" id="gm-siren-stop-btn" style="background:#fff; color:#991b1b; border:0; border-radius:8px; padding:7px 14px; font-weight:800; cursor:pointer;">
          🔇 ALARMI SUSTUR / KONTROL EDİLDİ
        </button>
      `;
      document.body.appendChild(siren);
      siren.querySelector('#gm-siren-stop-btn')?.addEventListener('click', stopContinuousAlarm);
    }

    let stack = document.getElementById('gm-pos-prompt-stack');
    if (!stack) {
      stack = document.createElement('div');
      stack.id = 'gm-pos-prompt-stack';
      document.body.appendChild(stack);
    }

    let pill = document.getElementById('gm-ai-guard-pill');
    if (!pill) {
      pill = document.createElement('button');
      pill.type = 'button';
      pill.id = 'gm-ai-guard-pill';
      pill.textContent = '🛡️ AI Kamera & Müşteri Profilleri';
      pill.addEventListener('click', openGuardDashboardModal);
      document.body.appendChild(pill);
    }

    let modal = document.getElementById('gm-ai-guard-modal');
    if (!modal) {
      modal = document.createElement('div');
      modal.id = 'gm-ai-guard-modal';
      modal.addEventListener('click', (e) => {
        if (e.target === modal) closeGuardDashboardModal();
      });
      document.body.appendChild(modal);
    }
  }

  async function stopContinuousAlarm() {
    try {
      const fetcher = getFetcher();
      const r = await fetcher('/api/camera/alarm/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolved_by: 'Kasiyer / Çalışan' })
      });
      const j = await r.json().catch(() => ({}));
      continuousAlarmActive = false;
      continuousAlarmReason = '';
      syncContinuousSirenLoop();
      renderSirenBar();
      if (typeof window.showToast === 'function' && j.message) window.showToast(j.message);
    } catch (_) {}
  }

  function renderSirenBar() {
    ensureContainers();
    const bar = document.getElementById('gm-continuous-siren-bar');
    const txt = document.getElementById('gm-siren-reason');
    if (!bar) return;
    if (continuousAlarmActive) {
      bar.classList.add('active');
      if (txt) txt.textContent = continuousAlarmReason || 'Fişsiz çıkış / hırsızlık algılandı — lütfen kontrol edin!';
    } else {
      bar.classList.remove('active');
    }
  }

  async function resolvePrompt(promptId, decision) {
    try {
      const fetcher = getFetcher();
      const res = await fetcher('/api/camera/pos-prompts/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt_id: promptId, decision })
      });
      const json = await res.json();
      if (decision === 'report_theft') playGuardBeeps(3);
      if (typeof window.showToast === 'function' && json && json.message) {
        window.showToast(json.message);
      }
    } catch (_) {}
    await pollPosPrompts();
  }

  function renderPromptStack() {
    ensureContainers();
    const stack = document.getElementById('gm-pos-prompt-stack');
    if (!stack) return;

    const visible = activePrompts.slice(0, 3);
    if (!visible.length) {
      stack.innerHTML = '';
      return;
    }

    const nowSec = Date.now() / 1000;
    stack.innerHTML = visible.map((p) => {
      const sev = escHtml(p.severity || 'info');
      const snapHtml = (p.snapshot_rel || p.person_crop_rel)
        ? `<div class="gm-guard-ss-row">
            ${p.snapshot_rel ? `<img class="gm-guard-snap" src="/api/camera/media/${encodeURI(p.snapshot_rel)}" alt="Kanıt SS">` : ''}
            ${p.person_crop_rel ? `<img class="gm-guard-crop" src="/api/camera/media/${encodeURI(p.person_crop_rel)}" alt="Kişi Yakın Çekim">` : ''}
           </div>`
        : '';
      let countdownHtml = '';
      if (p.deadline_epoch) {
        const rem = Math.max(0, Math.round(Number(p.deadline_epoch) - nowSec));
        countdownHtml = `<div style="font-size:0.75rem; color:#fca5a5; font-weight:700; margin-bottom:7px;">⏱️ Otomatik hırsızlık bildirimine kalan: ${rem} sn</div>`;
      }

      let buttonsHtml = '';
      if (p.kind === 'no_purchase_exit_prompt') {
        buttonsHtml = `
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="confirmed_no_purchase">✅ Evet, Almadan Çıktı</button>
          <button type="button" class="gm-guard-btn sale" data-pid="${escHtml(p.id)}" data-dec="will_enter_sale">🧾 Fiş Kesilecek</button>
          <button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Ürün Aldı (Sürekli Alarm)</button>
        `;
      } else if (p.kind === 'exit_intervention_prompt') {
        buttonsHtml = `
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="employee_stopped_ok">🛑 Kontrol Edildi / Alarmı Sustur</button>
          <button type="button" class="gm-guard-btn sale" data-pid="${escHtml(p.id)}" data-dec="will_enter_sale">🧾 Fişi Kesiliyor</button>
          <button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Hırsızlık Bildir!</button>
        `;
      } else {
        buttonsHtml = `
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="dismiss">🔇 Anlaşıldı / Sustur</button>
          ${p.kind === 'pos_cashier_warning' ? `<button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Hırsızlık Alarmı Çal</button>` : ''}
        `;
      }

      return `
        <div class="gm-guard-card sev-${sev}">
          <div class="gm-guard-title">
            <span>${escHtml(p.title || 'Kamera Bildirimi')}</span>
            <span style="font-size:0.72rem; opacity:0.75;">${escHtml((p.occurred_at || '').slice(-8))}</span>
          </div>
          ${snapHtml}
          <div class="gm-guard-q">${escHtml(p.question || '')}</div>
          ${countdownHtml}
          <div class="gm-guard-actions">${buttonsHtml}</div>
        </div>
      `;
    }).join('');

    stack.querySelectorAll('[data-pid]').forEach((btn) => {
      btn.addEventListener('click', () => {
        resolvePrompt(btn.getAttribute('data-pid'), btn.getAttribute('data-dec'));
      });
    });
  }

  function updatePillSummary() {
    const pill = document.getElementById('gm-ai-guard-pill');
    if (!pill || !latestStats) return;
    const entries = Number(latestStats.customer_entries || 0);
    const passer = Number(latestStats.passerby_count || 0);
    const cleanScore = latestStats.auto_layout?.cleaning?.environment_cleanliness_score;
    const cleanTxt = cleanScore != null ? ` · ✨ %${Math.round(cleanScore)}` : '';
    const alarms = Number(latestStats.stolen_alarms || latestStats.unpaid_alarms || 0);
    pill.textContent = `🛡️ AI Kamera: Giren ${entries} · Geçen ${passer}${cleanTxt}${alarms > 0 ? ` · 🚨 ${alarms}` : ''}`;
  }

  async function pollPosPrompts() {
    try {
      const fetcher = getFetcher();
      const res = await fetcher('/api/camera/pos-prompts', { cache: 'no-store' });
      if (!res || !res.ok) return;
      const json = await res.json();
      if (!json || !json.ok) return;

      latestStats = json.stats || latestStats;
      activePrompts = Array.isArray(json.prompts) ? json.prompts : [];
      continuousAlarmActive = Boolean(json.continuous_alarm_active);
      continuousAlarmReason = String(json.continuous_alarm_reason || '');

      syncContinuousSirenLoop();
      renderSirenBar();

      for (const p of activePrompts) {
        if (p && p.id && !beepedPromptIds.has(p.id)) {
          beepedPromptIds.add(p.id);
          if (Number(p.beep_count || 0) > 0 && !continuousAlarmActive) {
            playGuardBeeps(Number(p.beep_count));
          }
        }
      }
      renderPromptStack();
      updatePillSummary();
    } catch (_) {}
  }

  function closeGuardDashboardModal() {
    const modal = document.getElementById('gm-ai-guard-modal');
    if (modal) modal.classList.remove('open');
  }

  async function openGuardDashboardModal() {
    ensureContainers();
    const modal = document.getElementById('gm-ai-guard-modal');
    if (!modal) return;
    modal.classList.add('open');
    modal.innerHTML = `<div class="gm-ai-dialog">⏳ Kamera analizi, en çok gelen müşteriler, çalışan hafızası ve ortam temizliği yükleniyor...</div>`;

    try {
      const fetcher = getFetcher();
      const [statsRes, topRes, staffRes] = await Promise.all([
        fetcher('/api/camera/stats', { cache: 'no-store' }),
        fetcher('/api/camera/top-customers?limit=15', { cache: 'no-store' }),
        fetcher('/api/camera/staff', { cache: 'no-store' })
      ]);
      const st = statsRes.ok ? await statsRes.json() : {};
      const topJson = topRes.ok ? await topRes.json() : { top_customers: [] };
      const staffJson = staffRes.ok ? await staffRes.json() : { staff: [] };
      latestStats = st;

      const layout = st.auto_layout || {};
      const clean = layout.cleaning || {};
      const zc = clean.zone_cleanliness || {};
      const debris = clean.debris_spots || {};
      const cov = clean.coverage_pct || {};
      const topCustomers = Array.isArray(topJson.top_customers) ? topJson.top_customers : (st.top_customers || []);
      const staffList = Array.isArray(staffJson.staff) ? staffJson.staff : (st.staff_profiles || []);
      const recDir = st.recording_dir || '';
      const recMin = Math.round(Number(st.motion_record_duration_seconds || 180) / 60);

      modal.innerHTML = `
        <div class="gm-ai-dialog">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; border-bottom:1px solid #334155; padding-bottom:10px;">
            <div>
              <div style="font-size:1.05rem; font-weight:800;">🛡️ AI Kamera Güvenlik Merkezi — Sürekli Alarm, Çalışan Hafızası, Top Müşteriler & Ortam Temizliği</div>
              <div style="font-size:0.75rem; color:#94a3b8;">Hareket algılandığında ${recMin} dk kayıt · Kanıt SS · Otomatik kapı/raf/ürün/zemin/masa tespiti</div>
            </div>
            <div style="display:flex; gap:6px;">
              ${st.continuous_alarm_active ? `<button type="button" class="gm-guard-btn alarm" id="gm-ai-stop-siren">🔇 Sürekli Alarmı Sustur</button>` : ''}
              <button type="button" class="gm-guard-btn" id="gm-ai-close-btn">✕ Kapat</button>
            </div>
          </div>

          <div class="gm-ai-kpi-grid">
            <div class="gm-ai-kpi"><b>${Number(st.passerby_count || 0)}</b><span>Kapı Önü Gelen-Geçen</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.customer_entries || 0)}</b><span>Dükkana Giren Müşteri</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.matched_sales || 0)}</b><span>Fiş Eşleşen Müşteri</span></div>
            <div class="gm-ai-kpi"><b style="color:#34d399;">%${Number(clean.environment_cleanliness_score ?? 95).toFixed(0)}</b><span>Ortam Temizlik Puanı</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.detected_products_count || 0)}</b><span>Oto. Tespit Ürün</span></div>
            <div class="gm-ai-kpi"><b style="color:#f87171;">${Number(st.stolen_alarms || st.unpaid_alarms || 0)}</b><span>Hırsızlık / Fişsiz Alarm</span></div>
          </div>

          <div style="display:flex; flex-wrap:wrap; gap:7px; margin-bottom:12px;">
            <button type="button" class="gm-guard-btn sale" id="gm-ai-discover-btn">🔍 Kapı, Zemin, Masa & Ürünleri Tara</button>
            <button type="button" class="gm-guard-btn ok" id="gm-ai-clean-ref-btn">✨ Temiz Ortam Referansı Kaydet</button>
            <button type="button" class="gm-guard-btn" id="gm-ai-manual-ss-btn">📸 Anlık Kanıt SS Al</button>
            <button type="button" class="gm-guard-btn ok" id="gm-ai-staff-btn">🧠 Çalışanı Hafızaya Kaydet</button>
            <button type="button" class="gm-guard-btn alarm" id="gm-ai-beep3-btn">🚨 3x BİP Alarm Testi</button>
          </div>

          <div class="gm-ai-section">
            <div style="font-weight:800; font-size:0.86rem; margin-bottom:6px;">✨ Gelişmiş Ortam Temizliği & Dağınıklık Analizi — <span style="color:#34d399;">${escHtml(clean.environment_grade || '✨ Mükemmel')}</span></div>
            <div style="font-size:0.78rem; line-height:1.6; color:#cbd5e1;">
              • <b>Zemin Temizliği:</b> %${Number(zc.floor ?? 95).toFixed(0)} (Döküntü/leke noktası: ${Number(debris.floor || 0)} · Süpürme kapsamı: %${Number(cov.floor || 0).toFixed(0)})<br>
              • <b>Masa / Tezgâh Temizliği:</b> %${Number(zc.tables ?? 95).toFixed(0)} (Dağınıklık noktası: ${Number(debris.tables || 0)} · Silme kapsamı: %${Number(cov.tables || 0).toFixed(0)})<br>
              • <b>Dış Giriş Temizliği:</b> %${Number(zc.outside ?? 95).toFixed(0)} (Döküntü noktası: ${Number(debris.outside || 0)} · Süpürme kapsamı: %${Number(cov.outside || 0).toFixed(0)})
              ${Array.isArray(clean.environment_alerts) && clean.environment_alerts.length ? `<div style="margin-top:5px; color:#fbbf24; font-weight:700;">⚠️ ${escHtml(clean.environment_alerts.join(' · '))}</div>` : ''}
            </div>
          </div>

          <div class="gm-ai-section">
            <div style="font-weight:800; font-size:0.86rem; margin-bottom:6px;">📹 Hareket Kayıt Konumu (Hareket Algılandığında 3 Dakika / 180 sn Kesintisiz Kayıt)</div>
            <div style="display:flex; gap:8px; align-items:center; flex-wrap:wrap;">
              <input type="text" id="gm-ai-rec-dir" value="${escHtml(recDir)}" placeholder="Örn: E:\\MamaVideo" style="flex:1; min-width:240px; padding:7px 10px; border-radius:7px; border:1px solid #475569; background:#0f172a; color:#f8fafc; font-size:0.8rem;">
              <button type="button" class="gm-guard-btn sale" id="gm-ai-save-dir-btn">💾 Kayıt Konumunu Kaydet (3 Dk)</button>
            </div>
          </div>

          <div class="gm-ai-section">
            <div style="font-weight:800; font-size:0.86rem; margin-bottom:6px;">🧠 Hafızaya Kaydedilen Çalışanlar (${staffList.length}) — Müşteri Sayımından & Hırsızlık Alarmından Hariç</div>
            ${staffList.length ? `
              <div style="display:flex; flex-wrap:wrap; gap:8px;">
                ${staffList.map((sf) => `
                  <div style="display:flex; align-items:center; gap:8px; background:#0f172a; border:1px solid #334155; border-radius:9px; padding:6px 10px;">
                    ${sf.photo_rel ? `<img src="/api/camera/media/${encodeURI(sf.photo_rel)}" style="width:36px; height:36px; border-radius:6px; object-fit:cover;">` : '<span style="font-size:1.2rem;">👤</span>'}
                    <div style="font-size:0.76rem;">
                      <b>${escHtml(sf.name)}</b> <span style="color:#94a3b8;">(${Number(sf.poses_stored || 1)} açı · ${Number(sf.samples || 1)} örnek)</span>
                    </div>
                    <button type="button" class="gm-guard-btn alarm" data-del-staff="${escHtml(sf.id)}" style="padding:3px 7px; font-size:0.7rem;">Sil</button>
                  </div>
                `).join('')}
              </div>
            ` : '<div style="font-size:0.77rem; color:#94a3b8;">Henüz çalışan kaydedilmedi. Çalışanınız kamera önündeyken "Çalışanı Hafızaya Kaydet" butonuna basın.</div>'}
          </div>

          <div style="font-weight:800; font-size:0.88rem; margin-bottom:6px;">🏆 En Çok Gelen Müşteriler & Fiş Eşleşmeleri (${topCustomers.length})</div>
          <div style="max-height:240px; overflow-y:auto; border:1px solid #334155; border-radius:10px;">
            <table style="width:100%; border-collapse:collapse; font-size:0.77rem;">
              <thead>
                <tr style="background:#1e293b; text-align:left;">
                  <th style="padding:7px 9px;">Sıra</th>
                  <th style="padding:7px 9px;">Müşteri Profili</th>
                  <th style="padding:7px 9px;">Geliş Sayısı</th>
                  <th style="padding:7px 9px;">Toplam Harcama</th>
                  <th style="padding:7px 9px;">Son Eşleşen Fişler</th>
                </tr>
              </thead>
              <tbody>
                ${topCustomers.length ? topCustomers.map((pr) => {
                  const recs = (pr.linked_receipts || []).slice(-3).map((r) => `${r.receipt_no || '#' + r.sale_id} (${Number(r.total_amount || 0).toFixed(0)}₺)`).join(', ') || '—';
                  return `
                    <tr style="border-top:1px solid #1e293b;">
                      <td style="padding:7px 9px; font-weight:800;">#${Number(pr.rank || 1)}</td>
                      <td style="padding:7px 9px;">
                        <b>${escHtml(pr.label || pr.id)}</b>
                        <div style="font-size:0.7rem; color:#38bdf8;">${escHtml(pr.loyalty_tier || '')}</div>
                      </td>
                      <td style="padding:7px 9px; font-weight:800; color:#fbbf24;">${Number(pr.visit_count || 1)} ziyaret</td>
                      <td style="padding:7px 9px; color:#34d399; font-weight:700;">${Number(pr.total_spent || 0).toFixed(2)} ₺ (${Number(pr.receipt_count || 0)} fiş)</td>
                      <td style="padding:7px 9px;">${escHtml(recs)}</td>
                    </tr>
                  `;
                }).join('') : '<tr><td colspan="5" style="padding:14px; text-align:center; color:#94a3b8;">Henüz müşteri ziyareti kaydedilmedi; müşteriler geldikçe otomatik sıralanacaktır.</td></tr>'}
              </tbody>
            </table>
          </div>
        </div>
      `;

      modal.querySelector('#gm-ai-close-btn')?.addEventListener('click', closeGuardDashboardModal);
      modal.querySelector('#gm-ai-stop-siren')?.addEventListener('click', async () => {
        await stopContinuousAlarm();
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-discover-btn')?.addEventListener('click', async () => {
        const r = await fetcher('/api/camera/auto-discover', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Otomatik tarama tamamlandı.');
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-clean-ref-btn')?.addEventListener('click', async () => {
        const r = await fetcher('/api/camera/clean-reference', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Temiz referans kaydedildi.');
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-manual-ss-btn')?.addEventListener('click', async () => {
        const r = await fetcher('/api/camera/screenshot', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ label: 'MANUEL KANIT SS' }) });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.ok ? '📸 Kanıt SS başarıyla kaydedildi!' : '⚠️ Henüz kamera karesi alınamadı.');
      });
      modal.querySelector('#gm-ai-staff-btn')?.addEventListener('click', async () => {
        const name = window.prompt('Hafızaya kaydedilecek çalışanın adını girin:', 'Mağaza Personeli');
        if (!name) return;
        const r = await fetcher('/api/camera/staff', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name })
        });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Çalışan hafızaya kaydedildi.');
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-save-dir-btn')?.addEventListener('click', async () => {
        const val = (modal.querySelector('#gm-ai-rec-dir')?.value || '').trim();
        const r = await fetcher('/api/camera/config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ recording_dir: val, motion_record_duration_seconds: 180 })
        });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.ok ? '💾 Kayıt klasörü ve 3 dakikalık kayıt ayarı kaydedildi!' : (j.message || 'Kaydedilemedi.'));
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-beep3-btn')?.addEventListener('click', () => {
        playGuardBeeps(3);
        fetcher('/api/camera/beep-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repeat: 3 }) }).catch(() => {});
      });
      modal.querySelectorAll('[data-del-staff]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const sid = btn.getAttribute('data-del-staff');
          await fetcher(`/api/camera/staff/${encodeURIComponent(sid)}`, { method: 'DELETE' });
          openGuardDashboardModal();
        });
      });
    } catch (err) {
      modal.innerHTML = `<div class="gm-ai-dialog">⚠️ Kamera servisine ulaşılamadı. <button type="button" class="gm-guard-btn" id="gm-ai-close-err">Kapat</button></div>`;
      modal.querySelector('#gm-ai-close-err')?.addEventListener('click', closeGuardDashboardModal);
    }
  }

  window.gallusPosCameraGuard = {
    playGuardBeeps,
    pollPosPrompts,
    stopContinuousAlarm,
    openGuardDashboardModal
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      ensureContainers();
      setTimeout(pollPosPrompts, 1600);
      setInterval(pollPosPrompts, 2200);
    });
  } else {
    ensureContainers();
    setTimeout(pollPosPrompts, 1600);
    setInterval(pollPosPrompts, 2200);
  }
})();
