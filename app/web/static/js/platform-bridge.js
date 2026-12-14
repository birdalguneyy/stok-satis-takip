/* Gallus Mama Platform Detection, Render Wake-Up Service & Offline Bridge
 * Works identically on Electron Windows Desktop, Web Browser, and iPhone PWA.
 * Hardware-specific Electron APIs are strictly feature-detected so Web/PWA never throws.
 */
(function () {
  'use strict';

  const isElectronDesktop = Boolean(window.gallusDesktop && window.gallusDesktop.isDesktop === true);
  const isIOS = /iPad|iPhone|iPod/i.test(navigator.userAgent || '');
  const isStandalonePWA = Boolean(
    window.navigator.standalone === true ||
    (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches)
  );

  function escapeHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function generateUuid() {
    if (window.crypto && typeof window.crypto.randomUUID === 'function') {
      return window.crypto.randomUUID();
    }
    return 'gm-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
  }

  function openSafeExternalUrl(url) {
    const clean = String(url || '').trim();
    if (!/^https:\/\//i.test(clean)) return;
    if (isElectronDesktop && window.gallusDesktop.openExternal) {
      window.gallusDesktop.openExternal(clean).catch(() => {});
      return;
    }
    window.open(clean, '_blank', 'noopener,noreferrer');
  }

  // ════════════════════════════════════════════════════════════════════
  // RENDER WAKE-UP SERVICE (WEB/PWA + ELECTRON STATUS MIRROR)
  // States: connected (Bağlı) | waking (Sunucu uyandırılıyor) | waiting (Bağlantı bekleniyor) | offline (Çevrimdışı)
  // ════════════════════════════════════════════════════════════════════
  const STATUS_META = {
    connected: { icon: '🟢', label: 'Bağlı', cls: 'gm-pill-ok' },
    waking: { icon: '🟡', label: 'Sunucu uyandırılıyor', cls: 'gm-pill-warn' },
    waiting: { icon: '🟠', label: 'Bağlantı bekleniyor', cls: 'gm-pill-warn' },
    offline: { icon: '🔴', label: 'Çevrimdışı', cls: 'gm-pill-err' }
  };

  const wakeState = {
    status: navigator.onLine ? 'waiting' : 'offline',
    label: navigator.onLine ? 'Bağlantı bekleniyor' : 'Çevrimdışı',
    firebaseConnected: false,
    lastSyncAt: null,
    pendingQueueCount: 0,
    failedQueueCount: 0,
    lastCheckedAt: null,
    appVersion: '1.0.1'
  };

  let webWakePromise = null;
  let lastWebWakeTs = 0;

  function renderConnectionBadges() {
    const badge = document.getElementById('gm-server-status-badge');
    const banner = document.getElementById('gm-offline-banner');
    const meta = STATUS_META[wakeState.status] || STATUS_META.waiting;

    if (badge) {
      const qSuffix = wakeState.pendingQueueCount > 0 ? ` · ${wakeState.pendingQueueCount} kuyruk` : '';
      badge.textContent = `${meta.icon} ${meta.label}${qSuffix}`;
      badge.title = `Render Sunucu Durumu: ${meta.label} (Detaylar & Sistem Durumu için tıklayın)`;
    }

    if (banner) {
      const isOff = wakeState.status === 'offline' || wakeState.status === 'waking' || wakeState.pendingQueueCount > 0;
      if (isOff && (wakeState.status !== 'connected' || wakeState.pendingQueueCount > 0 || wakeState.failedQueueCount > 0)) {
        const parts = [];
        if (wakeState.status === 'offline') {
          parts.push('⚠️ İnternet / Sunucu bağlantısı yok — stoklar son senkronizasyon anına aittir. Satış ve tahsilatlar yerel SQLite kuyruğuna güvenle alınır.');
        } else if (wakeState.status === 'waking') {
          parts.push('⏳ Render sunucusu arka planda uyandırılıyor — POS satış ekranını kesintisiz kullanabilirsiniz.');
        }
        if (wakeState.pendingQueueCount > 0) {
          parts.push(`📦 Bekleyen yerel işlem: ${wakeState.pendingQueueCount}`);
        }
        if (wakeState.failedQueueCount > 0) {
          parts.push(`🚨 Çakışma/Hatalı işlem: ${wakeState.failedQueueCount}`);
        }
        if (wakeState.lastSyncAt) {
          parts.push(`Son eşitleme: ${String(wakeState.lastSyncAt).slice(0, 19).replace('T', ' ')}`);
        }
        banner.textContent = parts.join(' | ');
        banner.classList.add('visible');
      } else {
        banner.classList.remove('visible');
      }
    }
  }

  async function wakeRenderWeb(trigger) {
    if (isElectronDesktop) {
      try {
        const st = await window.gallusDesktop.wakeRender(trigger || 'ui');
        applyDesktopRenderStatus(st);
        return st;
      } catch (_) {
        return wakeState;
      }
    }

    if (!navigator.onLine) {
      wakeState.status = 'offline';
      wakeState.label = STATUS_META.offline.label;
      renderConnectionBadges();
      return wakeState;
    }

    // Rate-limit Web/PWA wake-up requests (20s cooldown unless manual/login)
    const now = Date.now();
    if (webWakePromise) return webWakePromise;
    if (trigger !== 'manual' && trigger !== 'user_login' && (now - lastWebWakeTs < 20000)) {
      return wakeState;
    }
    lastWebWakeTs = now;

    webWakePromise = (async () => {
      if (wakeState.status !== 'connected') {
        wakeState.status = 'waking';
        wakeState.label = STATUS_META.waking.label;
        renderConnectionBadges();
      }
      const delays = [2500, 5000];
      for (let attempt = 0; attempt <= delays.length; attempt++) {
        const ctrl = new AbortController();
        const t = setTimeout(() => ctrl.abort(), 11000);
        try {
          const res = await fetch('/health', { cache: 'no-store', signal: ctrl.signal });
          clearTimeout(t);
          if (res.ok) {
            const js = await res.json().catch(() => ({}));
            wakeState.status = 'connected';
            wakeState.label = STATUS_META.connected.label;
            wakeState.firebaseConnected = Boolean(js.has_firebase);
            wakeState.appVersion = js.version || wakeState.appVersion;
            wakeState.lastCheckedAt = new Date().toISOString();
            renderConnectionBadges();
            return wakeState;
          }
        } catch (_) {
          clearTimeout(t);
        }
        if (attempt < delays.length) {
          wakeState.status = 'waking';
          wakeState.label = STATUS_META.waking.label;
          renderConnectionBadges();
          await new Promise((r) => setTimeout(r, delays[attempt]));
        }
      }
      wakeState.status = navigator.onLine ? 'waiting' : 'offline';
      wakeState.label = STATUS_META[wakeState.status].label;
      renderConnectionBadges();
      return wakeState;
    })();

    try {
      return await webWakePromise;
    } finally {
      webWakePromise = null;
    }
  }

  function applyDesktopRenderStatus(st) {
    if (!st || typeof st !== 'object') return;
    wakeState.status = st.status || 'waiting';
    wakeState.label = st.label || (STATUS_META[wakeState.status] && STATUS_META[wakeState.status].label) || 'Bağlantı bekleniyor';
    wakeState.firebaseConnected = Boolean(st.firebaseConnected);
    wakeState.lastCheckedAt = st.lastCheckedAt || null;
    renderConnectionBadges();
  }

  function applyDesktopSyncUpdate(payload) {
    if (!payload || !payload.counts) return;
    wakeState.pendingQueueCount = Number(payload.counts.pending || 0);
    wakeState.failedQueueCount = Number(payload.counts.failed || 0) + Number(payload.counts.conflict || 0);
    wakeState.lastSyncAt = payload.counts.lastSyncAt || wakeState.lastSyncAt;
    renderConnectionBadges();
  }

  // Wrap existing fetchWithAuth cleanly to add X-Actor-Name, UUID idempotency_key, and login wake-up
  function enhanceFetchBridge() {
    if (typeof window.fetchWithAuth !== 'function' || window.__gmFetchWrapped) return;
    const origFetchWithAuth = window.fetchWithAuth;
    window.__gmFetchWrapped = true;

    window.fetchWithAuth = async function (url, options = {}) {
      options = options || {};
      options.headers = options.headers || {};

      const actorName = sessionStorage.getItem('gm_actor_name') || localStorage.getItem('gm_actor_name');
      if (actorName && !options.headers['X-Actor-Name']) {
        options.headers['X-Actor-Name'] = actorName;
      }

      const method = String(options.method || 'GET').toUpperCase();
      const urlStr = String(url || '');
      if (method === 'POST' && (urlStr.startsWith('/api/sales') || urlStr.startsWith('/api/credit/collections'))) {
        if (!options.headers['X-Idempotency-Key']) {
          const idem = generateUuid();
          options.headers['X-Idempotency-Key'] = idem;
          if (typeof options.body === 'string' && options.body.startsWith('{')) {
            try {
              const parsed = JSON.parse(options.body);
              if (!parsed.idempotency_key) {
                parsed.idempotency_key = idem;
                options.body = JSON.stringify(parsed);
              }
            } catch (_) {}
          }
        }
      }

      const res = await origFetchWithAuth(url, options);

      try {
        if (res && res.headers) {
          if (res.headers.get('X-Gallus-Offline-Cache') === '1') {
            const ls = res.headers.get('X-Gallus-Last-Sync');
            if (ls) wakeState.lastSyncAt = ls;
            renderConnectionBadges();
          }
        }
        if (res && res.ok && method === 'POST' && (urlStr.startsWith('/api/gate/verify') || urlStr.startsWith('/api/auth/login'))) {
          const clone = res.clone();
          clone.json().then((js) => {
            if (js && js.ok && js.actor_name) {
              sessionStorage.setItem('gm_actor_name', js.actor_name);
            }
            wakeRenderWeb('user_login').catch(() => {});
          }).catch(() => {});
        }
      } catch (_) {}

      return res;
    };
  }

  // Track active POS cart to warn before accidental Electron close (Section 3)
  function startCloseGuardMonitor() {
    if (!isElectronDesktop || !window.gallusDesktop.setBusyGuard) return;
    let lastBusy = false;
    setInterval(() => {
      const hasCart = Array.isArray(window.posCart) && window.posCart.length > 0;
      if (hasCart !== lastBusy) {
        lastBusy = hasCart;
        window.gallusDesktop.setBusyGuard(hasCart, hasCart ? `POS sepetinde ${window.posCart.length} kalem ürün var.` : '').catch(() => {});
      }
    }, 1500);
  }

  function initPlatformBridge() {
    enhanceFetchBridge();

    // Update header brand version badge
    const verEl = document.getElementById('gm-app-version-pill');
    if (verEl) {
      verEl.textContent = isElectronDesktop ? `Desktop v${wakeState.appVersion}` : (isStandalonePWA ? `PWA v${wakeState.appVersion}` : `Web v${wakeState.appVersion}`);
    }

    if (isElectronDesktop) {
      window.gallusDesktop.onRenderStatus(applyDesktopRenderStatus);
      window.gallusDesktop.onSyncUpdate(applyDesktopSyncUpdate);
      window.gallusDesktop.getStatus().then((st) => {
        if (st && st.render) applyDesktopRenderStatus(st.render);
        if (st && st.sqlite) {
          wakeState.pendingQueueCount = Number(st.sqlite.pending || 0);
          wakeState.failedQueueCount = Number(st.sqlite.failed || 0) + Number(st.sqlite.conflict || 0);
          wakeState.lastSyncAt = st.sqlite.lastSyncAt || null;
          wakeState.appVersion = st.appVersion || '1.0.0';
          renderConnectionBadges();
        }
      }).catch(() => {});
      startCloseGuardMonitor();
    } else {
      wakeRenderWeb('app_start').catch(() => {});
    }

    window.addEventListener('online', () => {
      wakeRenderWeb('network_online').catch(() => {});
    });
    window.addEventListener('offline', () => {
      wakeState.status = 'offline';
      wakeState.label = STATUS_META.offline.label;
      renderConnectionBadges();
    });
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') {
        wakeRenderWeb('visibility_resume').catch(() => {});
      }
    });

    renderConnectionBadges();
  }

  window.GallusPlatform = {
    isElectronDesktop,
    isIOS,
    isStandalonePWA,
    isWeb: !isElectronDesktop,
    escapeHtml,
    generateUuid,
    openSafeExternalUrl,
    wakeRender: wakeRenderWeb,
    getWakeState: () => ({ ...wakeState }),
    refreshBadges: renderConnectionBadges
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initPlatformBridge);
  } else {
    initPlatformBridge();
  }
})();
