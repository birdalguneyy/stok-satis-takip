'use strict';

/**
 * Gallus Mama POS — Birleşik Alt Barlı AI Kamera Güvenlik Merkezi (v1.3.0)
 * - Tam genişlikte temiz alt bar: AI Kamera · Giren Kişi Sayısı · Geçen Kişi Sayısı · Temizlik Yüzdesi · Siren
 * - Süpürge / paspas tanıma -> temizlik sırasında yanlış alarmı engeller
 * - Hırsızlık / fişsiz çıkış bildirimine tıklayınca o anın MP4 kaydını ve HD kanıt SS'lerini anında oynatır
 * - Sadık / En Çok Gelen Müşteriler listesinde her müşterinin kendi görseli (portre) yer alır
 * - Çalışan hafızası görselleriyle kaydedilir ve girip çıktığında müşteri olarak sayılmaz
 */
(function initGallusPosCameraGuard() {
  if (window.gallusDesktop?.isDesktop !== true) return;
  let latestStats = null;
  let activePrompts = [];
  let continuousAlarmActive = false;
  let continuousAlarmReason = '';
  let audioCtx = null;

  function escHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function cameraFetch(url, options) {
    // Yerel Electron/Flask kamera uç noktalarına doğrudan eriş (PIN/bulut auth engelini aşmadan anında bildirim al!)
    return window.fetch(url, Object.assign({ credentials: 'same-origin' }, options || {}));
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

  function ensureStyles() {
    if (document.getElementById('gm-pos-guard-styles')) return;
    const st = document.createElement('style');
    st.id = 'gm-pos-guard-styles';
    st.textContent = `
      body { padding-bottom: 44px !important; }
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
      #gm-ai-bottom-bar {
        position: fixed;
        bottom: 0;
        left: 0;
        right: 0;
        height: 40px;
        z-index: 2147483495;
        background: linear-gradient(90deg, #0b192c, #0f2942 45%, #0b192c);
        color: #e2e8f0;
        border-top: 1px solid rgba(56, 189, 248, 0.35);
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 0 14px;
        gap: 10px;
        font-family: 'Segoe UI', system-ui, sans-serif;
        font-size: 0.8rem;
        box-shadow: 0 -4px 18px rgba(0, 0, 0, 0.32);
      }
      .gm-bar-group {
        display: flex;
        align-items: center;
        gap: 12px;
        min-width: 0;
        overflow: hidden;
      }
      .gm-bar-chip {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: rgba(15, 23, 42, 0.72);
        border: 1px solid rgba(148, 163, 184, 0.25);
        border-radius: 999px;
        padding: 4px 10px;
        white-space: nowrap;
        font-weight: 600;
      }
      .gm-bar-chip b { color: #38bdf8; font-weight: 800; }
      .gm-bar-clean-good b { color: #34d399; }
      .gm-bar-clean-warn b { color: #fbbf24; }
      .gm-bar-clean-bad b { color: #f87171; }
      .gm-bar-btn {
        border: 0;
        border-radius: 7px;
        padding: 5px 11px;
        font-size: 0.76rem;
        font-weight: 700;
        cursor: pointer;
        color: #fff;
        background: #0284c7;
        white-space: nowrap;
      }
      .gm-bar-btn:hover { filter: brightness(1.12); }
      .gm-bar-btn.siren-on {
        background: #dc2626;
        animation: gmSirenPulse 0.9s infinite alternate;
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
      .gm-guard-btn.play { background: #7c3aed; }
      .gm-guard-ss-row {
        display: flex;
        gap: 6px;
        margin-bottom: 8px;
        cursor: pointer;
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
      #gm-ai-guard-modal, #gm-evidence-player-modal {
        position: fixed;
        inset: 0;
        z-index: 2147483560;
        background: rgba(2, 6, 23, 0.76);
        display: none;
        align-items: center;
        justify-content: center;
        padding: 16px;
      }
      #gm-evidence-player-modal { z-index: 2147483610; }
      #gm-ai-guard-modal.open, #gm-evidence-player-modal.open { display: flex; }
      .gm-ai-dialog {
        background: #0f172a;
        color: #f1f5f9;
        width: min(1020px, 100%);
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
      .gm-avatar-thumb {
        width: 44px;
        height: 44px;
        border-radius: 8px;
        object-fit: cover;
        border: 1px solid #475569;
        cursor: pointer;
        background: #0f172a;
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
        <div style="font-weight:800; font-size:0.95rem; cursor:pointer;" id="gm-siren-play-link" title="O anın kaydını izlemek için tıklayın">
          🚨 SÜREKLİ HIRSIZLIK ALARMI ÇALIYOR: <span id="gm-siren-reason"></span> <span style="text-decoration:underline; margin-left:6px;">🎬 Kaydı İzle</span>
        </div>
        <button type="button" id="gm-siren-stop-btn" style="background:#fff; color:#991b1b; border:0; border-radius:8px; padding:7px 14px; font-weight:800; cursor:pointer;">
          🔇 ALARMI SUSTUR / KONTROL EDİLDİ
        </button>
      `;
      document.body.appendChild(siren);
      siren.querySelector('#gm-siren-stop-btn')?.addEventListener('click', stopContinuousAlarm);
      siren.querySelector('#gm-siren-play-link')?.addEventListener('click', () => {
        const latestAlarm = activePrompts.find((p) => p.clip_rel || p.snapshot_rel);
        if (latestAlarm) {
          openEvidencePlayer({
            title: latestAlarm.title || 'Hırsızlık Kaydı',
            subtitle: latestAlarm.question || continuousAlarmReason,
            clipRel: latestAlarm.clip_rel,
            snapshotRel: latestAlarm.snapshot_rel,
            cropRel: latestAlarm.person_crop_rel
          });
        } else {
          openGuardDashboardModal();
        }
      });
    }

    let bottomBar = document.getElementById('gm-ai-bottom-bar');
    if (!bottomBar) {
      bottomBar = document.createElement('div');
      bottomBar.id = 'gm-ai-bottom-bar';
      bottomBar.innerHTML = `
        <div class="gm-bar-group">
          <span style="font-weight:800; color:#7dd3fc; white-space:nowrap;">🛡️ AI Kamera</span>
          <span class="gm-bar-chip" id="gm-bar-gpu-chip" style="display:none; border-color:#38bdf8; color:#7dd3fc;">⚡ GPU</span>
          <span class="gm-bar-chip">🟢 Giren: <b id="gm-bar-entries">0</b></span>
          <span class="gm-bar-chip">🚶 Geçen: <b id="gm-bar-passerby">0</b></span>
          <span class="gm-bar-chip" id="gm-bar-unrcpt-chip">🧾 Fişsiz: <b id="gm-bar-unrcpt">%0</b></span>
          <span class="gm-bar-chip gm-bar-clean-good" id="gm-bar-clean-chip">✨ Temizlik: <b id="gm-bar-clean">%95</b></span>
          <span class="gm-bar-chip" id="gm-bar-broom-chip" style="display:none; border-color:#34d399; color:#6ee7b7;">🧹 Süpürge Algılandı (Temizlik Modu)</span>
        </div>
        <div class="gm-bar-group">
          <button type="button" class="gm-bar-btn" id="gm-bar-staff-enroll" style="background:#059669;">👤+ Çalışan Kaydı</button>
          <button type="button" class="gm-bar-btn" id="gm-bar-siren-btn" style="background:#334155;">🔔 Siren: Sakin</button>
          <button type="button" class="gm-bar-btn" id="gm-bar-open-panel">📊 AI Kamera Paneli</button>
        </div>
      `;
      document.body.appendChild(bottomBar);
      bottomBar.querySelector('#gm-bar-staff-enroll')?.addEventListener('click', openStaffEnrollModal);
      bottomBar.querySelector('#gm-bar-open-panel')?.addEventListener('click', openGuardDashboardModal);
      bottomBar.querySelector('#gm-bar-siren-btn')?.addEventListener('click', () => {
        stopContinuousAlarm();
      });
    }

    let stack = document.getElementById('gm-pos-prompt-stack');
    if (!stack) {
      stack = document.createElement('div');
      stack.id = 'gm-pos-prompt-stack';
      document.body.appendChild(stack);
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

    let playerModal = document.getElementById('gm-evidence-player-modal');
    if (!playerModal) {
      playerModal = document.createElement('div');
      playerModal.id = 'gm-evidence-player-modal';
      playerModal.addEventListener('click', (e) => {
        if (e.target === playerModal) closeEvidencePlayer();
      });
      document.body.appendChild(playerModal);
    }
  }

  function closeEvidencePlayer() {
    const pm = document.getElementById('gm-evidence-player-modal');
    if (pm) {
      pm.classList.remove('open');
      pm.innerHTML = '';
    }
  }

  function openEvidencePlayer({ title, subtitle, clipRel, snapshotRel, cropRel }) {
    ensureContainers();
    const pm = document.getElementById('gm-evidence-player-modal');
    if (!pm) return;
    pm.classList.add('open');

    const videoHtml = clipRel
      ? `<video controls autoplay playsinline style="width:100%; max-height:420px; border-radius:10px; background:#000; border:1px solid #475569;" src="/api/camera/media/${encodeURI(clipRel)}"></video>`
      : `<div style="padding:18px; background:#1e293b; border-radius:10px; text-align:center; color:#cbd5e1; font-size:0.84rem;">📹 Olay klibi hazırlanıyor veya yalnızca anlık kanıt görselleri mevcut.</div>`;

    const imgsHtml = (snapshotRel || cropRel)
      ? `<div style="display:flex; gap:10px; margin-top:10px; flex-wrap:wrap; align-items:flex-start;">
          ${snapshotRel ? `<div style="flex:1; min-width:240px;"><div style="font-size:0.74rem; color:#94a3b8; margin-bottom:4px;">📸 Olay Anı HD Kanıt SS</div><img src="/api/camera/media/${encodeURI(snapshotRel)}" style="width:100%; max-height:240px; object-fit:contain; border-radius:8px; border:1px solid #475569; background:#020617;"></div>` : ''}
          ${cropRel ? `<div style="width:180px;"><div style="font-size:0.74rem; color:#fca5a5; margin-bottom:4px;">🔍 Kişi Yakın Çekim</div><img src="/api/camera/media/${encodeURI(cropRel)}" style="width:100%; max-height:240px; object-fit:contain; border-radius:8px; border:2px solid #ef4444; background:#020617;"></div>` : ''}
         </div>`
      : '';

    pm.innerHTML = `
      <div class="gm-ai-dialog" style="width:min(780px, 100%);">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px;">
          <div>
            <div style="font-weight:800; font-size:1rem;">🎬 ${escHtml(title || 'Olay Kaydı & Kanıt Görüntüsü')}</div>
            <div style="font-size:0.78rem; color:#94a3b8;">${escHtml(subtitle || '')}</div>
          </div>
          <button type="button" class="gm-guard-btn" id="gm-ev-player-close">✕ Kapat</button>
        </div>
        ${videoHtml}
        ${imgsHtml}
      </div>
    `;
    pm.querySelector('#gm-ev-player-close')?.addEventListener('click', closeEvidencePlayer);
  }

  let staffLiveTimer = null;
  let staffEnrollRunning = false;
  let staffWebcamStream = null;

  function stopStaffWebcam() {
    if (staffWebcamStream) {
      try {
        staffWebcamStream.getTracks().forEach((t) => t.stop());
      } catch (_) {}
      staffWebcamStream = null;
    }
  }

  function closeStaffEnrollModal() {
    if (staffLiveTimer) {
      clearInterval(staffLiveTimer);
      staffLiveTimer = null;
    }
    stopStaffWebcam();
    staffEnrollRunning = false;
    const pm = document.getElementById('gm-evidence-player-modal');
    if (pm) {
      pm.classList.remove('open');
      pm.innerHTML = '';
    }
  }

  function openStaffEnrollModal(opts) {
    const init = (opts && typeof opts === 'object') ? opts : {};
    ensureContainers();
    if (staffLiveTimer) {
      clearInterval(staffLiveTimer);
      staffLiveTimer = null;
    }
    stopStaffWebcam();
    staffEnrollRunning = false;
    const pm = document.getElementById('gm-evidence-player-modal');
    if (!pm) return;
    pm.classList.add('open');

    const canWebcam = Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
    let activeSource = init.initialSource || (canWebcam ? 'webcam' : 'tapo');
    let activeStaffId = init.initialStaffId || null;

    pm.innerHTML = `
      <div class="gm-ai-dialog" style="width:min(820px, 100%);">
        <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; border-bottom:1px solid #334155; padding-bottom:10px; margin-bottom:12px;">
          <div>
            <div style="font-weight:800; font-size:1.05rem;">👤+ Yüz & Kişi Hafızası (Web Kamera + Tapo + Otomatik Gelişim)</div>
            <div style="font-size:0.77rem; color:#94a3b8;">Sahip/çalışan (ör. Birdal, Emirhan, Ömer), sohbet misafiri veya sık gelen müşteri — web kameradan yakın yüz, Tapo'dan vücut/kıyafet açısı kaydedin. Sistem eşleştikçe kütüphaneyi otomatik geliştirir.</div>
          </div>
          <button type="button" class="gm-guard-btn" id="gm-staff-modal-close">✕ Kapat</button>
        </div>

        <div style="display:flex; gap:8px; margin-bottom:12px; flex-wrap:wrap;">
          <button type="button" class="gm-guard-btn ${activeSource === 'webcam' ? 'ok' : ''}" id="gm-src-webcam">💻 PC Web Kamerası (Yakın Yüz Kaydı)</button>
          <button type="button" class="gm-guard-btn ${activeSource === 'tapo' ? 'ok' : ''}" id="gm-src-tapo">📹 Mağaza Kamerası (Tapo — Vücut & Kıyafet)</button>
        </div>

        <div style="display:grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap:14px; align-items:start;">
          <div>
            <div style="position:relative; background:#020617; border-radius:10px; overflow:hidden; border:2px solid #0ea5e9; aspect-ratio:16/9; display:grid; place-items:center;">
              <video id="gm-staff-webcam-video" autoplay playsinline muted style="width:100%; height:100%; object-fit:cover; transform:scaleX(-1); display:${activeSource === 'webcam' ? 'block' : 'none'};"></video>
              <img id="gm-staff-live-img" src="/api/camera/snapshot?t=${Date.now()}" alt="Canlı Kamera" style="width:100%; height:100%; object-fit:cover; display:${activeSource === 'tapo' ? 'block' : 'none'};">
              <div id="gm-staff-guide-oval" style="position:absolute; ${activeSource === 'webcam' ? 'inset:12% 31% 10% 31%; border-radius:50%;' : 'inset:10% 24% 8% 24%; border-radius:10px;'} border:2px dashed rgba(52, 211, 153, 0.9); pointer-events:none;"></div>
              <div id="gm-staff-guide-lbl" style="position:absolute; bottom:6px; left:8px; background:rgba(2,6,23,0.8); color:#6ee7b7; font-size:0.72rem; padding:3px 8px; border-radius:6px; font-weight:700;">
                ${activeSource === 'webcam' ? '💻 Yüzünüzü yeşil çemberin içinde tutun' : '📹 Kişi yeşil çerçevenin içinde dursun'}
              </div>
            </div>
            <div id="gm-webcam-device-row" style="margin-top:8px; display:${activeSource === 'webcam' ? 'block' : 'none'};">
              <select id="gm-webcam-select" style="width:100%; padding:7px 9px; border-radius:8px; border:1px solid #334155; background:#020617; color:#cbd5e1; font-size:0.78rem;">
                <option value="">Varsayılan Bilgisayar Web Kamerası</option>
              </select>
            </div>
          </div>

          <div style="display:flex; flex-direction:column; gap:9px;">
            <div>
              <label style="display:block; font-size:0.77rem; color:#cbd5e1; margin-bottom:4px; font-weight:700;">Kayıt Türü</label>
              <select id="gm-staff-type-input"
                style="width:100%; padding:8px 10px; border-radius:8px; border:1px solid #475569; background:#020617; color:#fff; font-size:0.84rem;">
                <option value="staff">🛡️ Sahip / Çalışan (Müşteri sayılmaz)</option>
                <option value="guest">☕ Sık Gelen / Sohbet Misafiri (İsimle tanınır)</option>
                <option value="customer">⭐ Kayıtlı Müşteri (Sadık profil)</option>
              </select>
            </div>
            <div>
              <label style="display:block; font-size:0.77rem; color:#cbd5e1; margin-bottom:4px; font-weight:700;">İsim / Ad Soyad</label>
              <input type="text" id="gm-staff-name-input" value="${escHtml(init.initialName || '')}" placeholder="Örn: Birdal, Emirhan, Ömer" autocomplete="off"
                style="width:100%; padding:9px 11px; border-radius:8px; border:1px solid #475569; background:#020617; color:#fff; font-size:0.9rem;">
            </div>
            <div id="gm-staff-role-wrap">
              <label style="display:block; font-size:0.77rem; color:#cbd5e1; margin-bottom:4px; font-weight:700;">Görev / Not</label>
              <select id="gm-staff-role-input"
                style="width:100%; padding:8px 10px; border-radius:8px; border:1px solid #475569; background:#020617; color:#fff; font-size:0.84rem;">
                <option value="sahip">İşletme Sahibi</option>
                <option value="personel" selected>Mağaza Personeli / Kasiyer</option>
                <option value="yonetici">Mağaza Yöneticisi</option>
                <option value="temizlik">Temizlik Görevlisi</option>
                <option value="misafir">Sohbet Misafiri</option>
                <option value="musteri">Sık Gelen Müşteri</option>
              </select>
            </div>

            <button type="button" class="gm-guard-btn ok" id="gm-staff-start-btn" style="padding:11px 14px; font-size:0.87rem;">
              ${activeSource === 'webcam' ? '💻 Web Kameradan 5 Açı Yüz Kaydet' : '🎥 Tapo Kameradan 5 Açı Kaydet'}
            </button>

            <label class="gm-guard-btn sale" style="text-align:center; padding:8px 12px; cursor:pointer;">
              📁 Alternatif: Bilgisayardan Fotoğraf Seç
              <input type="file" id="gm-staff-file-input" accept="image/*" style="display:none;">
            </label>

            <div style="background:#1e293b; border-radius:8px; padding:10px; border:1px solid #334155;">
              <div style="height:8px; background:#0f172a; border-radius:99px; overflow:hidden; margin-bottom:7px;">
                <div id="gm-staff-prog-bar" style="width:0%; height:100%; background:#10b981; transition:width 0.3s;"></div>
              </div>
              <div id="gm-staff-status-txt" style="font-size:0.78rem; color:#cbd5e1; font-weight:600;">
                Kamera hazırlanıyor...
              </div>
            </div>
          </div>
        </div>
      </div>
    `;

    const videoEl = pm.querySelector('#gm-staff-webcam-video');
    const imgEl = pm.querySelector('#gm-staff-live-img');
    const guideOval = pm.querySelector('#gm-staff-guide-oval');
    const guideLbl = pm.querySelector('#gm-staff-guide-lbl');
    const devRow = pm.querySelector('#gm-webcam-device-row');
    const devSelect = pm.querySelector('#gm-webcam-select');
    const btnWebcam = pm.querySelector('#gm-src-webcam');
    const btnTapo = pm.querySelector('#gm-src-tapo');
    const typeSel = pm.querySelector('#gm-staff-type-input');
    const roleSel = pm.querySelector('#gm-staff-role-input');
    const startBtn = pm.querySelector('#gm-staff-start-btn');
    const progBar = pm.querySelector('#gm-staff-prog-bar');
    const statusTxt = pm.querySelector('#gm-staff-status-txt');
    const fileInput = pm.querySelector('#gm-staff-file-input');

    if (init.initialProfileType && typeSel) typeSel.value = init.initialProfileType;
    if (init.initialRole && roleSel) roleSel.value = init.initialRole;

    typeSel?.addEventListener('change', () => {
      if (!roleSel) return;
      if (typeSel.value === 'guest') roleSel.value = 'misafir';
      else if (typeSel.value === 'customer') roleSel.value = 'musteri';
      else if (roleSel.value === 'misafir' || roleSel.value === 'musteri') roleSel.value = 'personel';
    });

    async function startWebcamPreview(deviceId) {
      stopStaffWebcam();
      if (!canWebcam) {
        if (statusTxt) statusTxt.innerHTML = '<span style="color:#fbbf24;">⚠️ Bu ortamda PC web kamerası API\'si yok. Tapo veya fotoğraf seçin.</span>';
        return false;
      }
      try {
        const constraints = {
          audio: false,
          video: deviceId
            ? { deviceId: { exact: deviceId }, width: { ideal: 640 }, height: { ideal: 480 } }
            : { facingMode: 'user', width: { ideal: 640 }, height: { ideal: 480 } }
        };
        const stream = await navigator.mediaDevices.getUserMedia(constraints);
        if (!document.body.contains(videoEl) || activeSource !== 'webcam') {
          stream.getTracks().forEach((t) => t.stop());
          return false;
        }
        staffWebcamStream = stream;
        if (videoEl) videoEl.srcObject = stream;
        if (statusTxt) statusTxt.innerHTML = '<span style="color:#34d399;">✅ Web kamera aktif! İsim yazıp "5 Açı Yüz Kaydet" butonuna basın.</span>';
        if (navigator.mediaDevices.enumerateDevices) {
          const devs = await navigator.mediaDevices.enumerateDevices();
          const cams = devs.filter((d) => d.kind === 'videoinput');
          if (devSelect && cams.length) {
            const cur = devSelect.value;
            devSelect.innerHTML = cams.map((c, idx) => `<option value="${escHtml(c.deviceId)}">${escHtml(c.label || `Kamera ${idx + 1}`)}</option>`).join('');
            if (cur) devSelect.value = cur;
          }
        }
        return true;
      } catch (err) {
        if (statusTxt) statusTxt.innerHTML = `<span style="color:#f87171;">⚠️ Web kamerası açılamadı: ${escHtml(err?.message || 'İzin reddedildi veya kamera yok')}</span>`;
        return false;
      }
    }

    function startTapoPreview() {
      if (staffLiveTimer) clearInterval(staffLiveTimer);
      staffLiveTimer = setInterval(() => {
        if (imgEl && document.body.contains(imgEl) && activeSource === 'tapo') {
          imgEl.src = `/api/camera/snapshot?t=${Date.now()}`;
        }
      }, 550);
      cameraFetch('/api/camera/status', { cache: 'no-store' })
        .then((r) => r.json())
        .then((st) => {
          if (!statusTxt || activeSource !== 'tapo') return;
          if (st && (st.connected || st.last_frame_at)) {
            statusTxt.innerHTML = '<span style="color:#34d399;">✅ Tapo kamera canlı! Kişi çerçeve içindeyken butona basın.</span>';
          } else if (st && st.configured) {
            statusTxt.innerHTML = `<span style="color:#fbbf24;">⏳ Tapo (${escHtml(st.config?.host || '')}) bağlanıyor — butona basınca kare çekmeyi dener.</span>`;
          } else {
            statusTxt.innerHTML = '<span style="color:#f87171;">⚠️ Tapo IP henüz kayıtlı değil (PC Web Kamerası veya fotoğraf seçin).</span>';
          }
        })
        .catch(() => {
          if (statusTxt && activeSource === 'tapo') statusTxt.innerHTML = '<span style="color:#fbbf24;">ℹ️ Hazır — PC Web Kamerası veya fotoğraf seçerek de kaydedebilirsiniz.</span>';
        });
    }

    function switchSource(src) {
      if (staffEnrollRunning) return;
      activeSource = src;
      if (staffLiveTimer) { clearInterval(staffLiveTimer); staffLiveTimer = null; }
      stopStaffWebcam();
      if (btnWebcam) btnWebcam.className = 'gm-guard-btn ' + (src === 'webcam' ? 'ok' : '');
      if (btnTapo) btnTapo.className = 'gm-guard-btn ' + (src === 'tapo' ? 'ok' : '');
      if (videoEl) videoEl.style.display = src === 'webcam' ? 'block' : 'none';
      if (imgEl) imgEl.style.display = src === 'tapo' ? 'block' : 'none';
      if (devRow) devRow.style.display = src === 'webcam' ? 'block' : 'none';
      if (guideOval) guideOval.style.cssText = src === 'webcam'
        ? 'position:absolute; inset:12% 31% 10% 31%; border-radius:50%; border:2px dashed rgba(52,211,153,0.9); pointer-events:none;'
        : 'position:absolute; inset:10% 24% 8% 24%; border-radius:10px; border:2px dashed rgba(52,211,153,0.9); pointer-events:none;';
      if (guideLbl) guideLbl.textContent = src === 'webcam'
        ? '💻 Yüzünüzü yeşil çemberin içinde tutun'
        : '📹 Kişi yeşil çerçevenin içinde dursun';
      if (startBtn) startBtn.textContent = src === 'webcam'
        ? '💻 Web Kameradan 5 Açı Yüz Kaydet'
        : '🎥 Tapo Kameradan 5 Açı Kaydet';
      if (src === 'webcam') startWebcamPreview(devSelect?.value || '');
      else startTapoPreview();
    }

    btnWebcam?.addEventListener('click', () => switchSource('webcam'));
    btnTapo?.addEventListener('click', () => switchSource('tapo'));
    devSelect?.addEventListener('change', () => {
      if (activeSource === 'webcam') startWebcamPreview(devSelect.value);
    });
    pm.querySelector('#gm-staff-modal-close')?.addEventListener('click', closeStaffEnrollModal);
    pm.querySelector('#gm-staff-name-input')?.focus();

    if (activeSource === 'webcam') startWebcamPreview('');
    else startTapoPreview();

    function captureWebcamBase64() {
      if (!videoEl || videoEl.videoWidth < 64 || videoEl.videoHeight < 64) return null;
      const canvas = document.createElement('canvas');
      canvas.width = videoEl.videoWidth;
      canvas.height = videoEl.videoHeight;
      const ctx = canvas.getContext('2d');
      ctx.drawImage(videoEl, 0, 0, canvas.width, canvas.height);
      return canvas.toDataURL('image/jpeg', 0.9);
    }

    // Fotoğraf dosyasından kaydetme
    fileInput?.addEventListener('change', async () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) return;
      const name = (pm.querySelector('#gm-staff-name-input')?.value || '').trim();
      const role = roleSel?.value || 'personel';
      const profile_type = typeSel?.value || 'staff';
      if (!name) {
        if (statusTxt) statusTxt.innerHTML = '<span style="color:#f87171;">⚠️ Lütfen önce ismi yazın.</span>';
        fileInput.value = '';
        return;
      }
      const reader = new FileReader();
      reader.onload = async () => {
        try {
          if (statusTxt) statusTxt.textContent = '⏳ Fotoğraftan kaydediliyor...';
          const r = await cameraFetch('/api/camera/staff', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, role, profile_type, staff_id: activeStaffId, image_base64: String(reader.result || '') })
          });
          const j = await r.json().catch(() => ({}));
          if (j && j.ok) {
            if (j.staff?.id) activeStaffId = j.staff.id;
            if (progBar) progBar.style.width = '100%';
            if (statusTxt) statusTxt.innerHTML = `<span style="color:#34d399;">✅ ${escHtml(j.message || `${name} hafızaya kaydedildi!`)}</span>`;
            window.showToast?.(`✅ ${name} hafızaya kaydedildi!`);
          } else if (statusTxt) {
            statusTxt.innerHTML = `<span style="color:#f87171;">⚠️ ${escHtml((j && j.message) || 'Fotoğraf kaydedilemedi.')}</span>`;
          }
        } catch (_) {
          if (statusTxt) statusTxt.innerHTML = '<span style="color:#f87171;">⚠️ Kamera servisine ulaşılamadı.</span>';
        }
      };
      reader.readAsDataURL(f);
    });

    startBtn?.addEventListener('click', async () => {
      if (staffEnrollRunning) return;
      const name = (pm.querySelector('#gm-staff-name-input')?.value || '').trim();
      const role = roleSel?.value || 'personel';
      const profile_type = typeSel?.value || 'staff';
      if (!name) {
        if (statusTxt) statusTxt.innerHTML = '<span style="color:#f87171;">⚠️ Lütfen önce ismi yazın (ör. Birdal, Emirhan, Ömer).</span>';
        pm.querySelector('#gm-staff-name-input')?.focus();
        return;
      }

      staffEnrollRunning = true;
      startBtn.disabled = true;
      startBtn.textContent = '⏳ Kaydediliyor... Lütfen sabit durun';

      const steps = activeSource === 'webcam'
        ? [
            '📸 Açı 1/5 — Web kameraya düz bakın...',
            '📸 Açı 2/5 — Başınızı hafif sağa çevirin...',
            '📸 Açı 3/5 — Başınızı hafif sola çevirin...',
            '📸 Açı 4/5 — Hafif yukarı bakın...',
            '📸 Açı 5/5 — Hafif aşağı / doğal gülümseme...'
          ]
        : [
            '📸 Açı 1/5 — Tapo kameraya düz bakın...',
            '📸 Açı 2/5 — Hafifçe sağa dönün...',
            '📸 Açı 3/5 — Hafifçe sola dönün...',
            '📸 Açı 4/5 — Bir adım hareket edin...',
            '📸 Açı 5/5 — Son vücut/kıyafet açısı...'
          ];

      let successCount = 0;
      let lastErr = '';
      for (let i = 0; i < steps.length; i++) {
        if (!staffEnrollRunning) break;
        if (statusTxt) statusTxt.textContent = steps[i];
        if (progBar) progBar.style.width = `${Math.round(((i + 0.4) / steps.length) * 100)}%`;
        try {
          let r;
          if (activeSource === 'webcam') {
            const b64 = captureWebcamBase64();
            if (!b64) {
              lastErr = 'Web kameradan kare henüz hazır değil';
              continue;
            }
            r = await cameraFetch('/api/camera/staff', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ name, role, profile_type, source: 'webcam', staff_id: activeStaffId, image_base64: b64 })
            });
          } else {
            r = await cameraFetch('/api/camera/staff/capture', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ name, role, staff_id: activeStaffId })
            });
          }
          const j = await r.json().catch(() => ({}));
          if (j && j.ok) {
            successCount++;
            if (j.staff?.id) activeStaffId = j.staff.id;
          } else {
            lastErr = (j && j.message) || 'Kare alınamadı';
          }
        } catch (err) {
          lastErr = 'Kamera servisine ulaşılamadı';
        }
        if (progBar) progBar.style.width = `${Math.round(((i + 1) / steps.length) * 100)}%`;
        if (i < steps.length - 1) {
          await new Promise((res) => setTimeout(res, 950));
        }
      }

      staffEnrollRunning = false;
      startBtn.disabled = false;
      startBtn.textContent = activeSource === 'webcam'
        ? '💻 Web Kameradan 5 Açı Yüz Kaydet'
        : '🎥 Tapo Kameradan 5 Açı Kaydet';

      if (successCount > 0) {
        if (statusTxt) {
          const extra = activeSource === 'webcam'
            ? (profile_type === 'staff'
                ? 'Yüz eşleştiğinde müşteri sayılmaz ve vücut açınız otomatik geliştirilir!'
                : 'Artık isimle tanınır; sistem gördükçe profili otomatik zenginleştirir.')
            : 'Vücut/kıyafet açıları kaydedildi.';
          statusTxt.innerHTML = `<span style="color:#34d399;">✅ "${escHtml(name)}" ${successCount}/5 açı ile kaydedildi! ${extra}</span>`;
        }
        window.showToast?.(`✅ ${name} hafızaya kaydedildi (${successCount} açı)!`);
      } else if (statusTxt) {
        statusTxt.innerHTML = `<span style="color:#f87171;">⚠️ Kayıt başarısız: ${escHtml(lastErr || 'Görüntü alınamadı.')}</span>`;
      }
    });
  }

  async function stopContinuousAlarm() {
    try {
      const r = await cameraFetch('/api/camera/alarm/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolved_by: 'Kasiyer / Çalışan' })
      });
      const j = await r.json().catch(() => ({}));
      continuousAlarmActive = false;
      continuousAlarmReason = '';
        renderSirenBar();
      updateBottomBar();
      await pollPosPrompts();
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
      const res = await cameraFetch('/api/camera/pos-prompts/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt_id: promptId, decision })
      });
      const json = await res.json();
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

    let seenReceipt = false;
    const visible = activePrompts.filter((p) => {
      if (p.kind === 'receipt_check_prompt') {
        if (seenReceipt) return false;
        seenReceipt = true;
      }
      return true;
    }).slice(0, 3);
    if (!visible.length) {
      stack.innerHTML = '';
      return;
    }

    const nowSec = Date.now() / 1000;
    stack.innerHTML = visible.map((p, idx) => {
      const sev = escHtml(p.severity || 'info');
      const snapHtml = (p.snapshot_rel || p.person_crop_rel)
        ? `<div class="gm-guard-ss-row" data-play-idx="${idx}" title="O anın kaydını oynatmak için tıklayın">
            ${p.snapshot_rel ? `<img class="gm-guard-snap" src="/api/camera/media/${encodeURI(p.snapshot_rel)}" alt="Kanıt SS">` : ''}
            ${p.person_crop_rel ? `<img class="gm-guard-crop" src="/api/camera/media/${encodeURI(p.person_crop_rel)}" alt="Kişi Yakın Çekim">` : ''}
           </div>`
        : '';
      let countdownHtml = '';
      if (p.deadline_epoch) {
        const rem = Math.max(0, Math.round(Number(p.deadline_epoch) - nowSec));
        countdownHtml = `<div style="font-size:0.75rem; color:#fca5a5; font-weight:700; margin-bottom:7px;">⏱️ Otomatik hırsızlık bildirimine kalan: ${rem} sn</div>`;
      }

      const playBtnHtml = (p.clip_rel || p.snapshot_rel)
        ? `<button type="button" class="gm-guard-btn play" data-play-idx="${idx}">🎬 Kaydı Oynat</button>`
        : '';

      let buttonsHtml = '';
      if (p.kind === 'receipt_check_prompt') {
        buttonsHtml = `
          ${playBtnHtml}
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="will_enter_sale">✅ Fiş Kesildi</button>
          <button type="button" class="gm-guard-btn" data-pid="${escHtml(p.id)}" data-dec="confirmed_no_purchase">👋 Almadan Çıktı</button>
        `;
      } else if (p.kind === 'no_purchase_exit_prompt') {
        buttonsHtml = `
          ${playBtnHtml}
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="confirmed_no_purchase">✅ Evet, Almadan Çıktı</button>
          <button type="button" class="gm-guard-btn sale" data-pid="${escHtml(p.id)}" data-dec="will_enter_sale">🧾 Fiş Kesilecek</button>
          <button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Ürün Aldı (Alarm)</button>
        `;
      } else if (p.kind === 'exit_intervention_prompt') {
        buttonsHtml = `
          ${playBtnHtml}
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="employee_stopped_ok">🛑 Kontrol Edildi / Sustur</button>
          <button type="button" class="gm-guard-btn sale" data-pid="${escHtml(p.id)}" data-dec="will_enter_sale">🧾 Fişi Kesiliyor</button>
          <button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Hırsızlık Bildir!</button>
        `;
      } else {
        buttonsHtml = `
          ${playBtnHtml}
          <button type="button" class="gm-guard-btn ok" data-pid="${escHtml(p.id)}" data-dec="dismiss">🔇 Anlaşıldı / Sustur</button>
          ${p.kind === 'pos_cashier_warning' ? `<button type="button" class="gm-guard-btn alarm" data-pid="${escHtml(p.id)}" data-dec="report_theft">🚨 Hırsızlık Alarmı Çal</button>` : ''}
        `;
      }

      return `
        <div class="gm-guard-card sev-${sev}">
          <div class="gm-guard-title" data-play-idx="${idx}" style="cursor:pointer;" title="O anın kaydını izlemek için tıklayın">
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
    stack.querySelectorAll('[data-play-idx]').forEach((el) => {
      el.addEventListener('click', () => {
        const p = visible[Number(el.getAttribute('data-play-idx'))];
        if (!p) return;
        openEvidencePlayer({
          title: p.title || 'Olay Kaydı',
          subtitle: p.question || '',
          clipRel: p.clip_rel,
          snapshotRel: p.snapshot_rel,
          cropRel: p.person_crop_rel
        });
      });
    });
  }

  function updateBottomBar() {
    if (!latestStats) return;
    const entries = Number(latestStats.customer_entries || 0);
    const passer = Number(latestStats.passerby_count || 0);
    const cleanScore = Math.round(Number(latestStats.auto_layout?.cleaning?.environment_cleanliness_score ?? 95));
    const alarms = Number(latestStats.stolen_alarms || latestStats.unpaid_alarms || 0);
    const broomOn = Boolean(latestStats.broom_cleaning_active);
    const toolMap = {
      broom: '🧹 Süpürge Algılandı (Temizlik Modu)',
      mop: '🧽 Paspas Algılandı (Temizlik Modu)',
      sweeping_motion: '🧹 Süpürme Algılandı (Temizlik Modu)',
      wiping: '🧽 Silme Algılandı (Temizlik Modu)'
    };
    const toolLabel = toolMap[latestStats.active_cleaning_tool] || '🧹 Süpürge / Temizlik Algılandı';

    const elEntries = document.getElementById('gm-bar-entries');
    const elPasser = document.getElementById('gm-bar-passerby');
    const elClean = document.getElementById('gm-bar-clean');
    const elCleanChip = document.getElementById('gm-bar-clean-chip');
    const elBroom = document.getElementById('gm-bar-broom-chip');
    const elSiren = document.getElementById('gm-bar-siren-btn');
    const elGpu = document.getElementById('gm-bar-gpu-chip');
    const elUnrcpt = document.getElementById('gm-bar-unrcpt');
    const elUnrcptChip = document.getElementById('gm-bar-unrcpt-chip');
    const unrcptRate = Number(latestStats.unreceipted_exit_rate_pct || 0);
    const gpuOn = Boolean(latestStats.gpu_active);
    const gpuFps = Number(latestStats.gpu_fps || 0);

    if (elEntries) elEntries.textContent = String(entries);
    if (elPasser) elPasser.textContent = String(passer);
    if (elClean) elClean.textContent = `%${cleanScore}`;
    if (elGpu) {
      elGpu.style.display = gpuOn ? 'inline-flex' : 'none';
      if (gpuOn) elGpu.textContent = gpuFps > 0 ? `⚡ GPU ${Math.round(gpuFps)} FPS` : '⚡ GPU';
    }
    if (elUnrcpt) elUnrcpt.textContent = `%${Math.round(unrcptRate)}`;
    if (elUnrcptChip) {
      elUnrcptChip.className = 'gm-bar-chip ' + (unrcptRate <= 0 ? 'gm-bar-clean-good' : (unrcptRate < 15 ? 'gm-bar-clean-warn' : 'gm-bar-clean-bad'));
    }
    if (elCleanChip) {
      elCleanChip.className = 'gm-bar-chip ' + (cleanScore >= 75 ? 'gm-bar-clean-good' : (cleanScore >= 55 ? 'gm-bar-clean-warn' : 'gm-bar-clean-bad'));
    }
    if (elBroom) {
      elBroom.style.display = broomOn ? 'inline-flex' : 'none';
      if (broomOn) elBroom.textContent = toolLabel;
    }
    if (elSiren) {
      if (continuousAlarmActive) {
        elSiren.className = 'gm-bar-btn siren-on';
        elSiren.textContent = '🔇 SİREN ÇALIYOR — SUSTUR';
      } else {
        elSiren.className = 'gm-bar-btn';
        elSiren.style.background = alarms > 0 ? '#b91c1c' : '#334155';
        elSiren.textContent = alarms > 0 ? `🔇 Sustur (${alarms} Alarm)` : '🔇 Alarmı Sustur';
      }
    }
  }

  async function pollPosPrompts() {
    try {
      const res = await cameraFetch('/api/camera/pos-prompts', { cache: 'no-store' });
      if (!res || !res.ok) return;
      const json = await res.json();
      if (!json || !json.ok) return;

      latestStats = json.stats || latestStats;
      activePrompts = Array.isArray(json.prompts) ? json.prompts : [];
      continuousAlarmActive = Boolean(json.continuous_alarm_active);
      continuousAlarmReason = String(json.continuous_alarm_reason || '');

        renderSirenBar();

      for (const p of activePrompts) {

      }
      renderPromptStack();
      updateBottomBar();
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
    modal.innerHTML = `<div class="gm-ai-dialog">⏳ Kamera analizi, sadık müşteriler, çalışan görselleri ve hırsızlık kayıtları yükleniyor...</div>`;

    try {
      const [statsRes, topRes, staffRes, evRes] = await Promise.all([
        cameraFetch('/api/camera/stats', { cache: 'no-store' }),
        cameraFetch('/api/camera/top-customers?limit=20', { cache: 'no-store' }),
        cameraFetch('/api/camera/staff', { cache: 'no-store' }),
        cameraFetch('/api/camera/events?limit=25', { cache: 'no-store' })
      ]);
      const st = await statsRes.json();
      if (!statsRes.ok) throw new Error(st.message || 'Yerel kamera kullanılamıyor.');
      const topJson = topRes.ok ? await topRes.json() : { top_customers: [] };
      const staffJson = staffRes.ok ? await staffRes.json() : { staff: [] };
      const evJson = evRes.ok ? await evRes.json() : { events: [] };
      latestStats = st;

      const layout = st.auto_layout || {};
      const clean = layout.cleaning || {};
      const zc = clean.zone_cleanliness || {};
      const debris = clean.debris_spots || {};
      const cov = clean.coverage_pct || {};
      const topCustomers = Array.isArray(topJson.top_customers) ? topJson.top_customers : (st.top_customers || []);
      const staffList = Array.isArray(staffJson.staff) ? staffJson.staff : (st.staff_profiles || []);
      const alarmEvents = (Array.isArray(evJson.events) ? evJson.events : []).filter(
        (e) => ['product_stolen_alarm', 'unpaid_exit_alarm', 'shelf_pickup'].includes(e.kind) || e.status === 'theft_alert_sent'
      ).slice(0, 8);
      const recDir = st.recording_dir || '';


      modal.innerHTML = `
        <div class="gm-ai-dialog">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; border-bottom:1px solid #334155; padding-bottom:10px;">
            <div>
              <div style="font-size:1.05rem; font-weight:800;">🛡️ AI Kamera Güvenlik Merkezi — Sadık Müşteriler, Çalışan Hafızası & Ortam Temizliği</div>
              <div style="font-size:0.75rem; color:#94a3b8;">Motor: ${escHtml(st.vision_engine || 'CPU Tapo Tracker')} · Hedef: %0 Fişsiz Çıkış · Sessiz kontrol</div>
            </div>
            <div style="display:flex; gap:6px;">
              ${st.continuous_alarm_active ? `<button type="button" class="gm-guard-btn alarm" id="gm-ai-stop-siren">🔇 Sürekli Alarmı Sustur</button>` : ''}
              <button type="button" class="gm-guard-btn" id="gm-ai-close-btn">✕ Kapat</button>
            </div>
          </div>

          <div class="gm-ai-kpi-grid">
            <div class="gm-ai-kpi"><b>${Number(st.customer_entries || 0)}</b><span>Giren Kişi Sayısı</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.passerby_count || 0)}</b><span>Geçen Kişi Sayısı</span></div>
            <div class="gm-ai-kpi"><b style="color:#34d399;">%${Number(clean.environment_cleanliness_score ?? 95).toFixed(0)}</b><span>Temizlik Yüzdesi</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.matched_sales || 0)}</b><span>Fiş Eşleşen Müşteri</span></div>
            <div class="gm-ai-kpi"><b>${Number(st.detected_products_count || 0)}</b><span>Oto. Tespit Ürün</span></div>
            <div class="gm-ai-kpi"><b style="color:${Number(st.unreceipted_exit_rate_pct || 0) <= 0 ? '#34d399' : '#fbbf24'};">%${Number(st.unreceipted_exit_rate_pct || 0).toFixed(0)}</b><span>Fişsiz Çıkış Oranı</span></div>
            <div class="gm-ai-kpi"><b style="color:#f87171;">${Number(st.stolen_alarms || st.unpaid_alarms || 0)}</b><span>Hırsızlık / Fişsiz Alarm</span></div>
          </div>

          <div style="display:flex; flex-wrap:wrap; gap:7px; margin-bottom:12px;">
            <button type="button" class="gm-guard-btn sale" id="gm-ai-discover-btn">🔍 Kapı, Zemin, Masa & Ürünleri Tara</button>
            <button type="button" class="gm-guard-btn" id="gm-ai-cleaning-reports">Temizlik Raporları</button>
            <button type="button" class="gm-guard-btn ok" id="gm-ai-clean-ref-btn">✨ Temiz Ortam Referansı Kaydet</button>
            <button type="button" class="gm-guard-btn" id="gm-ai-manual-ss-btn">📸 Anlık Kanıt SS Al</button>
            <button type="button" class="gm-guard-btn ok" id="gm-ai-staff-btn">🧠 Çalışanı Görseliyle Hafızaya Kaydet</button>
            <button type="button" class="gm-guard-btn" id="gm-ai-bag-review-btn">🛍️ Poşet Onay Paneli</button>
            <button type="button" class="gm-guard-btn alarm" id="gm-ai-beep3-btn">🚨 3x BİP Alarm Testi</button>
          </div>

          <div class="gm-ai-section">
            <div style="font-weight:800; font-size:0.86rem; margin-bottom:6px;">✨ Ortam Temizliği & Süpürge Algılama — <span style="color:#34d399;">${escHtml(clean.environment_grade || '✨ Mükemmel')}</span></div>
            <div style="font-size:0.78rem; line-height:1.6; color:#cbd5e1;">
              • <b>Zemin:</b> %${Number(zc.floor ?? 95).toFixed(0)} (Döküntü: ${Number(debris.floor || 0)} · Süpürme kapsamı: %${Number(cov.floor || 0).toFixed(0)}) &nbsp;|&nbsp;
                <b>Masalar:</b> %${Number(zc.tables ?? 95).toFixed(0)} (Dağınıklık: ${Number(debris.tables || 0)}) &nbsp;|&nbsp;
                <b>Dış Giriş:</b> %${Number(zc.outside ?? 95).toFixed(0)}<br>
              • <b>İçerideki Yoğunluk:</b> ${escHtml(st.live_crowd?.crowd_level || 'Sakin')} (Müşteri: ${Number(st.live_crowd?.customers || 0)} · Çalışan: ${Number(st.live_crowd?.staff || 0)}) &nbsp;|&nbsp;
                <b>Işık Kalitesi:</b> ${escHtml(st.frame_quality?.lighting_quality || 'İyi')}
              ${st.frame_quality?.tamper_suspected ? '<div style="margin-top:4px; color:#f87171; font-weight:700;">🚨 Kamera lensi kapalı veya görüntü aşırı karanlık!</div>' : ''}
              ${st.broom_cleaning_active ? '<div style="margin-top:4px; color:#6ee7b7; font-weight:700;">🧹 Süpürge/paspas/silme algılandı — temizlik doğrulanıyor ve yanlış alarmlar sessizde.</div>' : ''}
              ${Array.isArray(clean.environment_alerts) && clean.environment_alerts.length ? `<div style="margin-top:4px; color:#fbbf24; font-weight:700;">⚠️ ${escHtml(clean.environment_alerts.join(' · '))}</div>` : ''}
            </div>
          </div>

          ${alarmEvents.length ? `
            <div class="gm-ai-section">
              <div style="font-weight:800; font-size:0.86rem; margin-bottom:6px;">🚨 Son Hırsızlık / Fişsiz Çıkış Kayıtları (Oynatmak için Tıklayın)</div>
              <div style="display:flex; flex-direction:column; gap:6px;">
                ${alarmEvents.map((ev, i) => `
                  <div data-ev-play="${i}" style="display:flex; align-items:center; justify-content:space-between; gap:10px; background:#0f172a; border:1px solid #475569; border-radius:8px; padding:7px 10px; cursor:pointer;">
                    <div style="display:flex; align-items:center; gap:9px; min-width:0;">
                      ${ev.snapshot_rel ? `<img src="/api/camera/media/${encodeURI(ev.snapshot_rel)}" class="gm-avatar-thumb">` : '<span>🚨</span>'}
                      <div style="font-size:0.76rem; overflow:hidden; text-overflow:ellipsis;">
                        <b>${escHtml((ev.occurred_at || '').slice(-8))}</b> — ${escHtml(ev.summary || ev.kind)}
                      </div>
                    </div>
                    <button type="button" class="gm-guard-btn play" style="flex-shrink:0;">🎬 Oynat</button>
                  </div>
                `).join('')}
              </div>
            </div>
          ` : ''}

          <div class="gm-ai-section">
            <div>Hareket kayıtları · 3 gün saklama</div>
            <div style="color:#94a3b8;">${escHtml(recDir)}</div>
          </div>

          <div class="gm-ai-section">
            <div style="font-weight:800; font-size:0.86rem; margin-bottom:6px;">🧠 Kayıtlı Kişi & Yüz Hafızası (${staffList.length}) — Otomatik Gelişen Kütüphane</div>
            ${staffList.length ? `
              <div style="display:flex; flex-wrap:wrap; gap:8px;">
                ${staffList.map((sf) => {
                  const pt = sf.profile_type === 'guest' ? '☕ Misafir' : (sf.profile_type === 'customer' ? '⭐ Müşteri' : '🛡️ Çalışan/Sahip');
                  const faceBadge = sf.face_enrolled ? ` · 🧠 Yüz x${Number(sf.face_poses_stored || 1)}` : '';
                  const bodyBadge = Number(sf.body_poses_stored || 0) > 0 ? ` · 🧍 Vücut x${Number(sf.body_poses_stored)}` : '';
                  const autoBadge = Number(sf.auto_enriched_count || 0) > 0 ? ` · ♻ Oto +${Number(sf.auto_enriched_count)}` : '';
                  return `
                  <div style="display:flex; align-items:center; gap:8px; background:#0f172a; border:1px solid #334155; border-radius:9px; padding:6px 10px;">
                    ${sf.photo_rel ? `<img src="/api/camera/media/${encodeURI(sf.photo_rel)}" class="gm-avatar-thumb" data-zoom-img="${escHtml(sf.photo_rel)}" data-zoom-title="${escHtml(sf.name)}">` : '<span style="font-size:1.3rem;">👤</span>'}
                    <div style="font-size:0.75rem;">
                      <b>${escHtml(sf.name)}</b> <span style="color:#38bdf8;">[${pt}]</span>
                      <div style="color:#94a3b8; font-size:0.7rem;">${escHtml(sf.role || '')}${faceBadge}${bodyBadge}${autoBadge}</div>
                    </div>
                    <button type="button" class="gm-guard-btn sale" data-enrich-tapo="${escHtml(sf.id)}" data-enrich-name="${escHtml(sf.name)}" data-enrich-role="${escHtml(sf.role || 'personel')}" data-enrich-type="${escHtml(sf.profile_type || 'staff')}" style="padding:3px 7px; font-size:0.69rem;">+ Tapo Açı</button>
                    <button type="button" class="gm-guard-btn alarm" data-del-staff="${escHtml(sf.id)}" style="padding:3px 7px; font-size:0.7rem;">Sil</button>
                  </div>`;
                }).join('')}
              </div>
            ` : '<div style="font-size:0.77rem; color:#94a3b8;">Henüz kişi kaydedilmedi. PC web kamerası veya Tapo ile kendinizi (ör. Birdal), çalışanları (Emirhan, Ömer) ve sohbet misafirlerini kaydedebilirsiniz.</div>'}
          </div>

          <div style="font-weight:800; font-size:0.88rem; margin-bottom:6px;">🏆 Sadık & En Çok Gelen Müşteriler — Görselleri ve Fiş Eşleşmeleri (${topCustomers.length})</div>
          <div style="max-height:260px; overflow-y:auto; border:1px solid #334155; border-radius:10px;">
            <table style="width:100%; border-collapse:collapse; font-size:0.77rem;">
              <thead>
                <tr style="background:#1e293b; text-align:left;">
                  <th style="padding:7px 9px;">Görsel</th>
                  <th style="padding:7px 9px;">Sıra & Müşteri</th>
                  <th style="padding:7px 9px;">Geliş Sayısı</th>
                  <th style="padding:7px 9px;">Toplam Harcama</th>
                  <th style="padding:7px 9px;">Son Eşleşen Fişler</th>
                </tr>
              </thead>
              <tbody>
                ${topCustomers.length ? topCustomers.map((pr) => {
                  const imgRel = pr.photo_rel || pr.latest_snapshot_rel || '';
                  const recs = (pr.linked_receipts || []).slice(-3).map((r) => `${r.receipt_no || '#' + r.sale_id} (${Number(r.total_amount || 0).toFixed(0)}₺)`).join(', ') || '—';
                  return `
                    <tr style="border-top:1px solid #1e293b;">
                      <td style="padding:6px 9px; width:56px;">
                        ${imgRel
                          ? `<img src="/api/camera/media/${encodeURI(imgRel)}" class="gm-avatar-thumb" data-zoom-img="${escHtml(imgRel)}" data-zoom-title="${escHtml(pr.label || pr.id)}" title="Büyütmek için tıklayın">`
                          : `<div class="gm-avatar-thumb" style="display:grid; place-items:center; color:#64748b;">👤</div>`}
                      </td>
                      <td style="padding:7px 9px;">
                        <b>#${Number(pr.rank || 1)} · ${escHtml(pr.label || pr.id)}</b>
                        <div style="font-size:0.7rem; color:#38bdf8;">${escHtml(pr.loyalty_tier || '')}</div>
                      </td>
                      <td style="padding:7px 9px; font-weight:800; color:#fbbf24;">${Number(pr.visit_count || 1)} ziyaret</td>
                      <td style="padding:7px 9px; color:#34d399; font-weight:700;">${Number(pr.total_spent || 0).toFixed(2)} ₺ (${Number(pr.receipt_count || 0)} fiş)</td>
                      <td style="padding:7px 9px;">${escHtml(recs)}</td>
                    </tr>
                  `;
                }).join('') : '<tr><td colspan="5" style="padding:14px; text-align:center; color:#94a3b8;">Henüz müşteri ziyareti kaydedilmedi; müşteriler geldikçe görselleriyle birlikte otomatik sıralanacaktır.</td></tr>'}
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
        const r = await cameraFetch('/api/camera/auto-discover', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Otomatik tarama tamamlandı.');
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-clean-ref-btn')?.addEventListener('click', async () => {
        const r = await cameraFetch('/api/camera/clean-reference', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.message || 'Temiz referans kaydedildi.');
        openGuardDashboardModal();
      });
      modal.querySelector('#gm-ai-manual-ss-btn')?.addEventListener('click', async () => {
        const r = await cameraFetch('/api/camera/screenshot', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ label: 'MANUEL KANIT SS' }) });
        const j = await r.json().catch(() => ({}));
        if (typeof window.showToast === 'function') window.showToast(j.ok ? '📸 Kanıt SS başarıyla kaydedildi!' : '⚠️ Henüz kamera karesi alınamadı.');
      });
      modal.querySelector('#gm-ai-staff-btn')?.addEventListener('click', () => {
        closeGuardDashboardModal();
        openStaffEnrollModal();
      });
      modal.querySelector('#gm-ai-bag-review-btn')?.addEventListener('click', () => {
        closeGuardDashboardModal();
        openBagReviewModal();
      });
      modal.querySelector('#gm-ai-cleaning-reports')?.addEventListener('click', () => {
        closeGuardDashboardModal();
        if (window.currentUserRole === 'calisan') {
          window.showToast?.('Temizlik Raporları patron ekranında görüntülenir.');
          return;
        }
        switchTab('reports', document.getElementById('nav-reports'));
        window.ReportingCenter?.open('cleaning');
      });
      modal.querySelector('#gm-ai-beep3-btn')?.addEventListener('click', () => {
        playGuardBeeps(3);

      });
      modal.querySelectorAll('[data-enrich-tapo]').forEach((btn) => {
        btn.addEventListener('click', () => {
          closeGuardDashboardModal();
          openStaffEnrollModal({
            initialSource: 'tapo',
            initialStaffId: btn.getAttribute('data-enrich-tapo'),
            initialName: btn.getAttribute('data-enrich-name'),
            initialRole: btn.getAttribute('data-enrich-role'),
            initialProfileType: btn.getAttribute('data-enrich-type')
          });
        });
      });
      modal.querySelectorAll('[data-del-staff]').forEach((btn) => {
        btn.addEventListener('click', async () => {
          const sid = btn.getAttribute('data-del-staff');
          await cameraFetch(`/api/camera/staff/${encodeURIComponent(sid)}`, { method: 'DELETE' });
          openGuardDashboardModal();
        });
      });
      modal.querySelectorAll('[data-ev-play]').forEach((row) => {
        row.addEventListener('click', () => {
          const ev = alarmEvents[Number(row.getAttribute('data-ev-play'))];
          if (!ev) return;
          openEvidencePlayer({
            title: `Olay Kaydı (${(ev.occurred_at || '').slice(-8)})`,
            subtitle: ev.summary || '',
            clipRel: ev.clip_rel,
            snapshotRel: ev.snapshot_rel || ev.evidence_annotated_rel,
            cropRel: ev.person_crop_rel
          });
        });
      });
      modal.querySelectorAll('[data-zoom-img]').forEach((img) => {
        img.addEventListener('click', () => {
          openEvidencePlayer({
            title: img.getAttribute('data-zoom-title') || 'Profil Görseli',
            subtitle: 'Kayıtlı kamera portresi',
            clipRel: null,
            snapshotRel: img.getAttribute('data-zoom-img'),
            cropRel: null
          });
        });
      });
    } catch (err) {
      modal.innerHTML = `<div class="gm-ai-dialog">${escHtml(err.message || "Kamera servisine ulaşılamadı.")} <button type="button" class="gm-guard-btn" id="gm-ai-close-err">Kapat</button></div>`;
      modal.querySelector('#gm-ai-close-err')?.addEventListener('click', closeGuardDashboardModal);
    }
  }

  async function openBagReviewModal() {
    ensureContainers();
    const modal = document.getElementById('gm-ai-guard-modal');
    if (!modal) return;
    modal.classList.add('open');
    modal.innerHTML = `<div class="gm-ai-dialog">⏳ Poşet onay paneli yükleniyor...</div>`;
    try {
      const r = await cameraFetch('/api/camera/bag-dataset/summary', { cache: 'no-store' });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) throw new Error(data.message || 'Poşet onay servisi hazır değil.');
      const sum = data.summary || {};
      const pending = Array.isArray(data.pending) ? data.pending : [];
      const cur = pending[0] || null;
      modal.innerHTML = `
        <div class="gm-ai-dialog">
          <div style="display:flex; justify-content:space-between; align-items:center; gap:10px; border-bottom:1px solid #334155; padding-bottom:10px;">
            <div>
              <div style="font-size:1.02rem; font-weight:800;">🛍️ Poşet Görsel Onay & GTX 1070 Eğitim Paneli</div>
              <div style="font-size:0.75rem; color:#94a3b8;">Otomatik yakalanan aday görselleri onaylayın; yeterli sayıya ulaşınca özel modeli eğitin.</div>
            </div>
            <button type="button" class="gm-guard-btn" id="gm-bag-close">✕ Kapat</button>
          </div>
          <div class="gm-ai-kpi-grid">
            <div class="gm-ai-kpi"><b>${Number(sum.pending_count || 0)}</b><span>Bekleyen Aday</span></div>
            <div class="gm-ai-kpi"><b style="color:#34d399;">${Number(sum.approved_count || 0)}</b><span>Onaylanan</span></div>
            <div class="gm-ai-kpi"><b style="color:#f87171;">${Number(sum.rejected_count || 0)}</b><span>Reddedilen</span></div>
            <div class="gm-ai-kpi"><b>${escHtml(sum.training_status || 'idle')}</b><span>Eğitim Durumu</span></div>
          </div>
          ${cur ? `
            <div class="gm-ai-section" style="text-align:center;">
              <img src="/api/camera/bag-dataset/image/${encodeURIComponent(cur.candidate_id)}?t=${Date.now()}" style="max-width:100%; max-height:360px; border-radius:10px; border:1px solid #475569;">
              <div style="margin-top:8px; font-size:0.76rem; color:#cbd5e1;">${escHtml(cur.candidate_id)} · ${Number((cur.boxes || []).length)} kutu · kaynak: ${escHtml(cur.source || 'auto')}</div>
              <div style="display:flex; flex-wrap:wrap; justify-content:center; gap:8px; margin-top:12px;">
                <button type="button" class="gm-guard-btn ok" id="gm-bag-approve">✅ Poşet Doğru</button>
                <button type="button" class="gm-guard-btn alarm" id="gm-bag-reject">❌ Poşet Değil (Sil)</button>
                <button type="button" class="gm-guard-btn" id="gm-bag-skip">⏭ Atla</button>
              </div>
            </div>
          ` : `
            <div class="gm-ai-section" style="text-align:center; padding:24px; color:#94a3b8;">
              Bekleyen aday görsel yok. Canlı kameradan örnek eklemek için aşağıdaki butonu kullanın.
            </div>
          `}
          <div style="display:flex; flex-wrap:wrap; gap:8px; justify-content:space-between; align-items:center; margin-top:10px;">
            <div style="display:flex; gap:8px; flex-wrap:wrap;">
              <button type="button" class="gm-guard-btn sale" id="gm-bag-capture">📸 Canlı Kareden Aday Ekle</button>
              <button type="button" class="gm-guard-btn ok" id="gm-bag-train">🚀 GTX 1070'te Eğit (min ${Number(sum.min_required_for_train || 40)})</button>
            </div>
            <div style="font-size:0.75rem; color:#94a3b8;">${escHtml(sum.training_message || '')}</div>
          </div>
        </div>`;

      modal.querySelector('#gm-bag-close')?.addEventListener('click', closeGuardDashboardModal);
      const sendReview = async (decision) => {
        if (!cur) return;
        await cameraFetch('/api/camera/bag-dataset/review', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ candidate_id: cur.candidate_id, decision })
        });
        openBagReviewModal();
      };
      modal.querySelector('#gm-bag-approve')?.addEventListener('click', () => sendReview('approve'));
      modal.querySelector('#gm-bag-reject')?.addEventListener('click', () => sendReview('reject'));
      modal.querySelector('#gm-bag-skip')?.addEventListener('click', () => sendReview('skip'));
      modal.querySelector('#gm-bag-capture')?.addEventListener('click', async () => {
        const cr = await cameraFetch('/api/camera/bag-dataset/capture', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
        });
        const cj = await cr.json().catch(() => ({}));
        window.showToast?.(cj.ok ? '📸 Aday kare eklendi.' : (cj.message || 'Kare alınamadı.'));
        openBagReviewModal();
      });
      modal.querySelector('#gm-bag-train')?.addEventListener('click', async () => {
        const tr = await cameraFetch('/api/camera/bag-dataset/train', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ epochs: 40 })
        });
        const tj = await tr.json().catch(() => ({}));
        window.showToast?.(tj.message || 'Eğitim durumu güncellendi.');
        openBagReviewModal();
      });
    } catch (err) {
      modal.innerHTML = `<div class="gm-ai-dialog"><div>⚠️ ${escHtml(err.message || err)}</div><div style="margin-top:10px;"><button type="button" class="gm-guard-btn" id="gm-bag-close-err">Kapat</button></div></div>`;
      modal.querySelector('#gm-bag-close-err')?.addEventListener('click', closeGuardDashboardModal);
    }
  }

  window.gallusPosCameraGuard = {
    playGuardBeeps,
    pollPosPrompts,
    stopContinuousAlarm,
    openGuardDashboardModal,
    openStaffEnrollModal,
    openBagReviewModal,
    openEvidencePlayer
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      ensureContainers();
      setTimeout(pollPosPrompts, 1400);
      setInterval(pollPosPrompts, 2200);
    });
  } else {
    ensureContainers();
    setTimeout(pollPosPrompts, 1400);
    setInterval(pollPosPrompts, 2200);
  }
})();
