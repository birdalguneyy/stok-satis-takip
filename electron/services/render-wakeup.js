'use strict';

const EventEmitter = require('events');
const os = require('os');

const STATUS = {
  CONNECTED: 'connected',
  WAKING: 'waking',
  WAITING: 'waiting',
  OFFLINE: 'offline'
};

const GALLUS_BACKENDS = [
  'https://stok-satis-takip-3g6s.onrender.com',
  'https://stok-satis-takip.onrender.com'
];

const STATUS_LABELS = {
  connected: 'Bağlı',
  waking: 'Sunucu uyandırılıyor',
  waiting: 'Bağlantı bekleniyor',
  offline: 'Çevrimdışı'
};

class RenderWakeUpService extends EventEmitter {
  constructor(options = {}) {
    super();
    this.getRenderUrl = options.getRenderUrl || (() => 'https://stok-satis-takip-3g6s.onrender.com');
    this.getLocalFirebaseOrigin = typeof options.getLocalFirebaseOrigin === 'function' ? options.getLocalFirebaseOrigin : null;
    this.getHeartbeatConfig = options.getHeartbeatConfig || (() => ({ enabled: true, intervalSec: 300 }));
    this.getDeviceMeta = options.getDeviceMeta || (() => ({ deviceId: 'gm-desktop', appVersion: '1.0.0' }));
    this.getQueueSummary = options.getQueueSummary || (() => ({ pending: 0, failed: 0, lastSyncAt: null }));
    this.getHardwareSummary = options.getHardwareSummary || (() => ({}));
    this.getAuthHeaders = options.getAuthHeaders || (() => ({}));
    this.onBackendSwitch = typeof options.onBackendSwitch === 'function' ? options.onBackendSwitch : null;
    this.fetchImpl = options.fetchImpl || global.fetch;

    this.state = {
      status: STATUS.WAITING,
      label: STATUS_LABELS.waiting,
      internetOnline: true,
      firebaseConnected: false,
      hydrationCompleted: false,
      lastCheckedAt: null,
      lastConnectedAt: null,
      lastWakeTrigger: null,
      lastLatencyMs: null,
      lastError: null,
      attemptCount: 0,
      outageStartedAt: null,
      lastOutageDurationSec: 0
    };

    this._activeWakePromise = null;
    this._heartbeatTimer = null;
    this._stopped = false;
  }

  getStatus() {
    return {
      ...this.state,
      renderUrl: this.getRenderUrl(),
      heartbeat: this.getHeartbeatConfig()
    };
  }

  _setStatus(status, extra = {}) {
    const prevStatus = this.state.status;
    this.state = {
      ...this.state,
      ...extra,
      status,
      label: extra.label || STATUS_LABELS[status] || status
    };

    if (status === STATUS.OFFLINE && !this.state.outageStartedAt) {
      this.state.outageStartedAt = new Date().toISOString();
    }

    if (status === STATUS.CONNECTED) {
      let recoveredOutageSec = 0;
      if (this.state.outageStartedAt) {
        recoveredOutageSec = Math.max(0, Math.round((Date.now() - Date.parse(this.state.outageStartedAt)) / 1000));
        this.state.lastOutageDurationSec = recoveredOutageSec;
        this.state.outageStartedAt = null;
      }
      if (prevStatus !== STATUS.CONNECTED) {
        this.emit('connected', { recoveredOutageSec, status: this.getStatus() });
      }
    }

    this.emit('status-changed', this.getStatus());
  }

  async _pingHealthOnce(timeoutMs = 20000, overrideBaseUrl = null) {
    const baseUrl = String(overrideBaseUrl || this.getRenderUrl() || '').replace(/\/+$/, '');
    const url = `${baseUrl}/health`;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const t0 = Date.now();
    try {
      const res = await this.fetchImpl(url, {
        method: 'GET',
        headers: {
          'Accept': 'application/json',
          'Cache-Control': 'no-cache',
          'User-Agent': 'GallusMamaDesktop/1.0.1'
        },
        signal: controller.signal
      });
      const latencyMs = Date.now() - t0;
      if (!res.ok) {
        return { ok: false, httpStatus: res.status, latencyMs, error: `HTTP ${res.status}` };
      }
      const json = await res.json().catch(() => ({}));
      return {
        ok: Boolean(json && (json.ok || json.online)),
        httpStatus: res.status,
        latencyMs,
        hasFirebase: Boolean(json.has_firebase),
        hydrationCompleted: Boolean(json.hydration_completed),
        serverTime: json.server_time || null
      };
    } catch (err) {
      return {
        ok: false,
        httpStatus: 0,
        latencyMs: Date.now() - t0,
        error: err && err.name === 'AbortError' ? 'Zaman aşımı (Render uyanıyor olabilir)' : String((err && err.message) || err)
      };
    } finally {
      clearTimeout(timer);
    }
  }

  async wake(trigger = 'manual', options = {}) {
    if (this._stopped) return this.getStatus();
    // Single-flight deduplication: prevent concurrent duplicate wake-up requests
    if (this._activeWakePromise) {
      return this._activeWakePromise;
    }

    const maxRetries = Number.isInteger(options.maxRetries) ? options.maxRetries : 3;
    const backoffSchedule = options.backoffMs || [2500, 5000, 10000];
    const timeoutMs = options.timeoutMs || 20000;

    this._activeWakePromise = (async () => {
      this._setStatus(this.state.status === STATUS.CONNECTED ? STATUS.CONNECTED : STATUS.WAKING, {
        lastWakeTrigger: trigger,
        attemptCount: 0,
        lastError: null
      });

      for (let attempt = 0; attempt <= maxRetries; attempt++) {
        if (this._stopped) break;
        const localOrigin = this.getLocalFirebaseOrigin ? this.getLocalFirebaseOrigin() : null;
        if (localOrigin) {
          const localRes = await this._pingHealthOnce(4000, localOrigin);
          if (localRes.ok && localRes.hasFirebase) {
            const nowLocal = new Date().toISOString();
            this._setStatus(STATUS.CONNECTED, {
              label: 'Bağlı (Doğrudan Firebase)',
              internetOnline: true,
              firebaseConnected: true,
              hydrationCompleted: localRes.hydrationCompleted,
              localSqliteReady: true,
              backendMode: 'local_firebase',
              lastCheckedAt: nowLocal,
              lastConnectedAt: nowLocal,
              lastLatencyMs: localRes.latencyMs,
              lastError: null,
              attemptCount: attempt + 1
            });
            this.state.label = 'Bağlı (Doğrudan Firebase)';
            return this.getStatus();
          }
          if (localRes.ok && !localRes.hasFirebase) {
            const nowOff = new Date().toISOString();
            this._setStatus(STATUS.OFFLINE, {
              label: 'Çevrimdışı (Yerel PC · İnternet gelince Firebase senkronize edilir)',
              internetOnline: false,
              firebaseConnected: false,
              hydrationCompleted: false,
              localSqliteReady: true,
              backendMode: 'local_offline',
              lastCheckedAt: nowOff,
              lastLatencyMs: localRes.latencyMs,
              lastError: null,
              attemptCount: attempt + 1
            });
            this.state.label = 'Çevrimdışı (Yerel PC · İnternet gelince Firebase senkronize edilir)';
            return this.getStatus();
          }
        }
        const result = await this._pingHealthOnce(timeoutMs);
        const nowIso = new Date().toISOString();

        if (result.ok) {
          this._setStatus(STATUS.CONNECTED, {
            internetOnline: true,
            firebaseConnected: result.hasFirebase,
            hydrationCompleted: result.hydrationCompleted,
            lastCheckedAt: nowIso,
            lastConnectedAt: nowIso,
            lastLatencyMs: result.latencyMs,
            lastError: null,
            attemptCount: attempt + 1
          });
          // Send non-blocking desktop telemetry heartbeat if credentials exist
          this.sendDesktopHeartbeat().catch(() => {});
          return this.getStatus();
        }

        const currentBase = String(this.getRenderUrl() || '').replace(/\/+$/, '');
        const isUnavailable = [502, 503, 504].includes(result.httpStatus) || result.httpStatus === 0;
        if (isUnavailable && GALLUS_BACKENDS.includes(currentBase) && this.onBackendSwitch) {
          const altBase = GALLUS_BACKENDS.find((u) => u !== currentBase);
          if (altBase) {
            const altRes = await this._pingHealthOnce(Math.min(timeoutMs, 6000), altBase);
            if (altRes.ok) {
              try { this.onBackendSwitch(altBase); } catch (_) {}
              this._setStatus(STATUS.CONNECTED, {
                internetOnline: true,
                firebaseConnected: altRes.hasFirebase,
                hydrationCompleted: altRes.hydrationCompleted,
                lastCheckedAt: new Date().toISOString(),
                lastConnectedAt: new Date().toISOString(),
                lastLatencyMs: altRes.latencyMs,
                lastError: null,
                attemptCount: attempt + 1
              });
              this.sendDesktopHeartbeat().catch(() => {});
              return this.getStatus();
            }
          }
        }

        const isWakingHttp = [502, 503, 504].includes(result.httpStatus) || String(result.error || '').includes('Zaman aşımı');
        const nextStatus = attempt < maxRetries ? (isWakingHttp ? STATUS.WAKING : STATUS.WAITING) : STATUS.OFFLINE;
        this._setStatus(nextStatus, {
          internetOnline: result.httpStatus > 0,
          lastCheckedAt: nowIso,
          lastLatencyMs: result.latencyMs,
          lastError: result.error,
          attemptCount: attempt + 1
        });

        if (attempt < maxRetries) {
          const waitMs = backoffSchedule[Math.min(attempt, backoffSchedule.length - 1)];
          await new Promise((r) => setTimeout(r, waitMs));
        }
      }

      return this.getStatus();
    })();

    try {
      return await this._activeWakePromise;
    } finally {
      this._activeWakePromise = null;
    }
  }

  async sendDesktopHeartbeat() {
    const authHeaders = this.getAuthHeaders() || {};
    if (!authHeaders['X-Gate-Token'] && !authHeaders.Authorization) {
      return false;
    }
    const baseUrl = String(this.getRenderUrl() || '').replace(/\/+$/, '');
    const meta = this.getDeviceMeta();
    const queue = this.getQueueSummary();
    const hw = this.getHardwareSummary();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const res = await this.fetchImpl(`${baseUrl}/api/desktop/heartbeat`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'User-Agent': 'GallusMamaDesktop/1.0.1',
          ...authHeaders
        },
        body: JSON.stringify({
          device_id: meta.deviceId,
          hostname: os.hostname(),
          app_version: meta.appVersion,
          last_sync_at: queue.lastSyncAt || null,
          pending_queue_count: Number(queue.pending || 0),
          failed_queue_count: Number(queue.failed || 0) + Number(queue.conflict || 0),
          hardware_status: hw
        }),
        signal: controller.signal
      });
      return res.ok;
    } catch (_) {
      return false;
    } finally {
      clearTimeout(timer);
    }
  }

  startHeartbeat() {
    this.stopHeartbeat();
    const cfg = this.getHeartbeatConfig();
    if (!cfg || !cfg.enabled) return;
    const intervalMs = Math.max(60, Number(cfg.intervalSec || 300)) * 1000;
    this._heartbeatTimer = setInterval(() => {
      if (!this._stopped) {
        this.wake('heartbeat', { maxRetries: 1, backoffMs: [3000], timeoutMs: 10000 }).catch(() => {});
      }
    }, intervalMs);
    if (typeof this._heartbeatTimer.unref === 'function') {
      this._heartbeatTimer.unref();
    }
  }

  stopHeartbeat() {
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
  }

  reconfigureHeartbeat() {
    this.startHeartbeat();
  }

  stop() {
    this._stopped = true;
    this.stopHeartbeat();
  }
}

module.exports = {
  RenderWakeUpService,
  STATUS,
  STATUS_LABELS
};
