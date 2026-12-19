'use strict';

/**
 * Gallus Mama POS — Canlı AI Kamera Koruma, Kasiyer Uyarı, Müşteri Çıkış Doğrulama & Müşteri Profilleri Katmanı
 * - 1x BİP: Müşteri dükkandan çıkmadan önce rafa el uzatma / usulsüz hareket uyarısı
 * - 2x BİP BİP: Raf teması sonrası fişsiz çıkış + çalışan müdahale sayacı
 * - 3x BİP BİP BİP: Raftan ürün çalınması / müdahale edilmeyen hırsızlık alarmı
 * - "Müşteri bir şey almadan çıktı, doğru mu?" POS ekranı canlı onay kartı
 * - Müşteri Profilleri & Satış Fişi Eşleşmeleri + Otomatik Kapı/Zemin/Masa/Raf/Ürün Keşfi özeti
 */
(function initGallusPosCameraGuard() {
  const beepedPromptIds = new Set();
  let latestStats = null;
  let activePrompts = [];
  let audioCtx = null;
  let modalOpen = false;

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

      const freq = n === 3 ? 2150 : (n === 2 ? 1820 : 1420);
      const dur = n === 3 ? 0.20 : (n === 2 ? 0.17 : 0.14);
      const gap = 0.11;
      const startBase = audioCtx.currentTime + 0.02;

      for (let i = 0; i < n; i++) {
        const osc = audioCtx.createOscillator();
        const gain = audioCtx.createGain();
        osc.type = n === 3 ? 'square' : 'sine';
        osc.frequency.setValueAtTime(freq, startBase + i * (dur + gap));
        gain.gain.setValueAtTime(0.001, startBase + i * (dur + gap));
        gain.gain.exponentialRampToValueAtTime(n === 3 ? 0.28 : 0.18, startBase + i * (dur + gap) + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.001, startBase + i * (dur + gap) + dur);
        osc.connect(gain);
        gain.connect(audioCtx.destination);
        osc.start(startBase + i * (dur + gap));
        osc.stop(startBase + i * (dur + gap) + dur + 0.02);
      }
    } catch (_) {}
  }

  function ensureStyles() {
    if (document.getElementById('gm-pos-guard-styles')) return;
    const st = document.createElement('style');
    st.id = 'gm-pos-guard-styles';
    st.textContent = `
      #gm-pos-prompt-stack {
        position: fixed;
        top: 66px;
        right: 16px;
        width: min(410px, calc(100vw - 32px));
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
      .gm-guard-actions {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }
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
      .gm-guard-btn:hover { filter: brightness(1.1); }
      .gm-guard-btn.ok { background: #059669; }
      .gm-guard-btn.sale { background: #2563eb; }
      .gm-guard-btn.alarm { background: #dc2626; }
      .gm-guard-snap {
        width: 100%;
        max-height: 132px;
        object-fit: cover;
        border-radius: 8px;
        margin-bottom: 8px;
        border: 1px solid rgba(255,255,255,0.14);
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
        background: rgba(2, 6, 23, 0.68);
        display: none;
        align-items: center;
        justify-content: center;
        padding: 16px;
      }
      #gm-ai-guard-modal.open { display: flex; }
      .gm-ai-dialog {
        background: #0f172a;
        color: #f1f5f9;
        width: min(920px, 100%);
        max-height: 88vh;
        overflow-y: auto;
        border-radius: 14px;
        padding: 18px;
        border: 1px solid #334155;
        font-family: 'Segoe UI', system-ui, sans-serif;
      }
      .gm-ai-kpi-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
        gap: 8px;
        margin: 12px 0;
      }
      .gm-ai-kpi {
        background: #1e293b;
        padding: 10px;
        border-radius: 10px;
        border: 1px solid #334155;
      }
      .gm-ai-kpi b { display: block; font-size: 1.15rem; color: #38bdf8; }
      .gm-ai-kpi span { font-size: 0.73rem; color: #94a3b8; }
    `;
    document.head.appendChild(st);
  }

  function ensureContainers() {
    ensureStyles();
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

  async function resolvePrompt(promptId, decision) {
    try {
      const fetcher = getFetcher();
      const res = await fetcher('/api/camera/pos-prompts/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt_id: promptId, decision })
      });
      const json = await res.json();
      if (decision === 'report_theft') {
        playGuardBeeps(3);
      }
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
      const snapHtml = p.snapshot_rel
        ? `<img class="gm-guard-snap" src="/api/camera/media/${encodeURI(p.snapshot_rel)}" alt="Kamera Anlık Görüntü">`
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
          <button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Ürün Aldı (Alarm)</button>
        `;
      } else if (p.kind === 'exit_intervention_prompt') {
        buttonsHtml = `
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="employee_stopped_ok">🛑 Çalışan Kontrol Etti (OK)</button>
          <button type="button" class="gm-guard-btn sale" data-pid="${escHtml(p.id)}" data-dec="will_enter_sale">🧾 Fişi Kesiliyor</button>
          <button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Durdurulamadı (Hırsızlık!)</button>
        `;
      } else {
        buttonsHtml = `
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="dismiss">👍 Anlaşıldı</button>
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
    const prods = Number(latestStats.detected_products_count || 0);
    const alarms = Number(latestStats.stolen_alarms || latestStats.unpaid_alarms || 0);
    pill.textContent = `🛡️ AI Kamera: Giren ${entries} · Geçen ${passer} · Ürün ${prods}${alarms > 0 ? ` · 🚨 ${alarms}` : ''}`;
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

      for (const p of activePrompts) {
        if (p && p.id && !beepedPromptIds.has(p.id)) {
          beepedPromptIds.add(p.id);
          if (Number(p.beep_count || 0) > 0) {
            playGuardBeeps(Number(p.beep_count));
          }
        }
      }
      renderPromptStack();
      updatePillSummary();
    } catch (_) {}
  }

  function closeGuardDashboardModal() {
    modalOpen = false;
    const modal = document.getElementById('gm-ai-guard-modal');
    if (modal) modal.classList.remove('open');
  }

  async function openGuardDashboardModal() {
    ensureContainers();
    modalOpen = true;
    const modal = document.getElementById('gm-ai-guard-modal');
    if (!modal) return;
    modal.classList.add('open');
    modal.innerHTML = `<div class="gm-ai-dialog">⏳ Kamera analizi ve müşteri profilleri yükleniyor...</div>`;

    try {
      const fetcher = getFetcher();
      const [statsRes, profRes] = await Promise.all([
        fetcher('/api/camera/stats', { cache: 'no-store' }),
        fetcher('/api/camera/customer-profiles?limit=30', { cache: 'no-store' })
      ]);
      const st = statsRes.ok ? await statsRes.json() : {};
      const pf = profRes.ok ? await profRes.json() : { profiles: [] };
      latestStats = st;
      const layout = st.auto_layout || {};
      const clean = layout.cleaning || {};
      const profiles = Array.isArray(pf.profiles) ? pf.profiles : [];

      modal.innerHTML = `
        <div class="gm-ai-dialog">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; border-bottom:1px solid #334155; padding-bottom:10px;">
            <div>
              <div style="font-size:1.05rem; font-weight:800;">🛡️ AI Kamera Güvenlik, Otomatik Reyon/Kapı & Müşteri Profilleri</div>
              <div style="font-size:0.76rem; color:#94a3b8;">Otomatik kapı, zemin, masa, ürün tespiti · 3 kademeli BİP alarmı · Fiş–Müşteri profili eşleştirme</div>
            </div>
            <button type="button" class="gm-guard-btn" id="gm-ai-close-btn">✕ Kapat</button>
          </div>

          <div class="gm-ai-kpi-grid">
            <div class="gm-ai-kpi"><b>${Number(st.passerby_count || 0)}</b><span>Kapı Önü Gelen-Geçen</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.customer_entries || 0)}</b><span>Dükkana Giren Müşteri</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.no_purchase_exits || 0)}</b><span>Almadan Çıkan</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.matched_sales || 0)}</b><span>Fiş Eşleşen Müşteri</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.detected_products_count || 0)}</b><span>Oto. Tespit Ürün</span></div>
            <div class="gm-ai-kpi"><b style="color:#f87171;">${Number(st.stolen_alarms || st.unpaid_alarms || 0)}</b><span>Hırsızlık / Fişsiz Alarm</span></div>
          </div>

          <div style="display:flex; flex-wrap:wrap; gap:8px; margin-bottom:12px;">
            <button type="button" class="gm-guard-btn sale" id="gm-ai-discover-btn">🔍 Kapı, Zemin, Masa & Ürünleri Otomatik Tespit Et</button>
            <button type="button" class="gm-guard-btn ok" id="gm-ai-staff-btn">👤 Kameradaki Kişiyi Çalışan Olarak Öğren</button>
            <button type="button" class="gm-guard-btn" id="gm-ai-beep1-btn">🔔 1x BİP Test</button>
            <button type="button" class="gm-guard-btn" id="gm-ai-beep2-btn">🔔 2x BİP BİP Test</button>
            <button type="button" class="gm-guard-btn alarm" id="gm-ai-beep3-btn">🚨 3x BİP BİP BİP Test</button>
          </div>

          <div style="background:#1e293b; border-radius:10px; padding:10px 12px; margin-bottom:12px; font-size:0.79rem; line-height:1.55;">
            <div><b>🚪 Otomatik Kapı:</b> ${layout.door_zone ? `Konum x=${layout.door_zone.door_line_x} (${layout.door_zone.outside_side === 'right' ? 'Sağ giriş' : 'Sol giriş'})` : 'İlk kare bekleniyor'} ·
                 <b>📦 Raf Reyonları:</b> ${(layout.shelf_zones || []).length} reyon (${Number(layout.detected_products_count || 0)} ürün yuvası)</div>
            <div><b>🧹 Otomatik Zemin & Masa Temizlik Algısı:</b> Zemin %${Number(clean.floor_cleaning_score || 0)} · Masalar %${Number(clean.tables_cleaning_score || 0)} · Dış Giriş %${Number(clean.outside_cleaning_score || 0)}</div>
          </div>

          <div style="font-weight:800; font-size:0.88rem; margin-bottom:6px;">👥 Oluşturulan Müşteri Profilleri & Satış Fişi Eşleşmeleri (${profiles.length})</div>
          <div style="max-height:260px; overflow-y:auto; border:1px solid #334155; border-radius:10px;">
            <table style="width:100%; border-collapse:collapse; font-size:0.77rem;">
              <thead>
                <tr style="background:#1e293b; text-align:left;">
                  <th style="padding:7px 9px;">Profil</th>
                  <th style="padding:7px 9px;">Ziyaret</th>
                  <th style="padding:7px 9px;">Toplam Alışveriş</th>
                  <th style="padding:7px 9px;">Eşleşen Fişler</th>
                  <th style="padding:7px 9px;">Durum</th>
                </tr>
              </thead>
              <tbody>
                ${profiles.length ? profiles.map((pr) => {
                  const recs = (pr.linked_receipts || []).slice(-3).map((r) => `${r.receipt_no || '#' + r.sale_id} (${Number(r.total_amount || 0).toFixed(0)}₺)`).join(', ') || '—';
                  const flags = [];
                  if (pr.no_purchase_exits) flags.push(`Almadan çıkış: ${pr.no_purchase_exits}`);
                  if (pr.suspicious_incidents) flags.push(`⚠️ Şüpheli: ${pr.suspicious_incidents}`);
                  if (pr.theft_alerts) flags.push(`🚨 Hırsızlık: ${pr.theft_alerts}`);
                  return `
                    <tr style="border-top:1px solid #1e293b;">
                      <td style="padding:7px 9px; font-weight:700;">${escHtml(pr.label || pr.id)}</td>
                      <td style="padding:7px 9px;">${Number(pr.visit_count || 1)}</td>
                      <td style="padding:7px 9px; color:#34d399; font-weight:700;">${Number(pr.total_spent || 0).toFixed(2)} ₺ (${Number(pr.receipt_count || 0)} fiş)</td>
                      <td style="padding:7px 9px;">${escHtml(recs)}</td>
                      <td style="padding:7px 9px; color:#cbd5e1;">${escHtml(flags.join(' · ') || 'Normal')}</td>
                    </tr>
                  `;
                }).join('') : '<tr><td colspan="5" style="padding:14px; text-align:center; color:#94a3b8;">Henüz müşteri profili oluşmadı; kameradan müşteri geçtiğinde otomatik oluşturulur.</td></tr>'}
              </tbody>
            </table>
          </div>
        </div>
      `;

      modal.querySelector('#gm-ai-close-btn')?.addEventListener('click', closeGuardDashboardModal);
      modal.querySelector('#gm-ai-discover-btn')?.addEventListener('click', async () => {
        const r = await fetcher('/api/camera/auto-discover', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Otomatik sahne taraması tamamlandı.');
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-staff-btn')?.addEventListener('click', async () => {
        const name = window.prompt('Kameradaki çalışanın adını girin (müşteri sayımından hariç tutulur):', 'Mağaza Personeli');
        if (!name) return;
        const r = await fetcher('/api/camera/staff', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name })
        });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Çalışan profili işlendi.');
      });
      modal.querySelector('#gm-ai-beep1-btn')?.addEventListener('click', () => {
        playGuardBeeps(1);
        fetcher('/api/camera/beep-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repeat: 1 }) }).catch(() => {});
      });
      modal.querySelector('#gm-ai-beep2-btn')?.addEventListener('click', () => {
        playGuardBeeps(2);
        fetcher('/api/camera/beep-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repeat: 2 }) }).catch(() => {});
      });
      modal.querySelector('#gm-ai-beep3-btn')?.addEventListener('click', () => {
        playGuardBeeps(3);
        fetcher('/api/camera/beep-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ repeat: 3 }) }).catch(() => {});
      });
    } catch (err) {
      modal.innerHTML = `<div class="gm-ai-dialog">⚠️ Kamera servisine ulaşılamadı. <button type="button" class="gm-guard-btn" id="gm-ai-close-err">Kapat</button></div>`;
      modal.querySelector('#gm-ai-close-err')?.addEventListener('click', closeGuardDashboardModal);
    }
  }

  window.gallusPosCameraGuard = {
    playGuardBeeps,
    pollPosPrompts,
    openGuardDashboardModal
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      ensureContainers();
      setTimeout(pollPosPrompts, 1800);
      setInterval(pollPosPrompts, 2500);
    });
  } else {
    ensureContainers();
    setTimeout(pollPosPrompts, 1800);
    setInterval(pollPosPrompts, 2500);
  }
})();
