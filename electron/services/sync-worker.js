'use strict';

const EventEmitter = require('events');
const crypto = require('crypto');

function mergeHeadersCaseInsensitive(...sources) {
  const map = new Map();
  for (const src of sources) {
    if (!src || typeof src !== 'object') continue;
    for (const [k, v] of Object.entries(src)) {
      if (v == null || v === '') continue;
      const lower = String(k).toLowerCase();
      map.set(lower, [k, String(v)]);
    }
  }
  const out = {};
  for (const [k, v] of map.values()) {
    out[k] = v;
  }
  return out;
}

class OfflineSyncWorker extends EventEmitter {
  constructor(options = {}) {
    super();
    this.store = options.store;
    this.getRenderUrl = options.getRenderUrl;
    this.getDeviceId = options.getDeviceId || (() => 'gm-desktop');
    this.getAuthHeaders = options.getAuthHeaders || (() => ({}));
    this.fetchImpl = options.fetchImpl || global.fetch;

    this._syncing = false;
    this._timer = null;
    this._stopped = false;
  }

  start(intervalMs = 30000) {
    this.stop();
    this._stopped = false;
    this._timer = setInterval(() => {
      if (!this._stopped) {
        this.flushAll('periodic').catch(() => {});
      }
    }, intervalMs);
    if (typeof this._timer.unref === 'function') {
      this._timer.unref();
    }
  }

  stop() {
    this._stopped = true;
    if (this._timer) {
      clearInterval(this._timer);
      this._timer = null;
    }
  }

  async reportOutageRecovered(outageSec) {
    if (!outageSec || outageSec < 30) return;
    const mins = Math.max(1, Math.round(outageSec / 60));
    const counts = this.store.getQueueCounts();
    this.store.enqueueNotification({
      eventUuid: `outage-recovered-${crypto.randomUUID()}`,
      eventType: 'internet_reconnected',
      title: '🌐 Masaüstü POS Bağlantısı Yeniden Sağlandı',
      body: `Kesinti süresi: ~${mins} dk (${outageSec} sn). Bekleyen yerel işlem: ${counts.pending}. Otomatik senkronizasyon başlatıldı.`,
      url: '/?open=system-status',
      tag: 'desktop-reconnected',
      metadata: { outage_seconds: outageSec, pending_count: counts.pending, device_id: this.getDeviceId() }
    });
  }

  async flushAll(reason = 'manual') {
    if (this._syncing || !this.store || !this.store.ready) {
      return { skipped: true, reason: 'busy_or_not_ready' };
    }
    this._syncing = true;
    const summary = { reason, processed: 0, synced: 0, conflicts: 0, failed: 0, notificationsSent: 0 };

    try {
      const baseUrl = String(this.getRenderUrl() || '').replace(/\/+$/, '');
      const defaultAuth = this.getAuthHeaders() || {};
      const pendingOps = this.store.getPendingQueueItems(50);

      for (const op of pendingOps) {
        summary.processed += 1;
        let savedHeaders = {};
        try { savedHeaders = JSON.parse(op.headers_json || '{}'); } catch (_) {}
        // Deduplicate case-insensitive header keys (prevents X-Gate-Token + x-gate-token comma-join HTTP 401!)
        // Fresh defaultAuth wins over stale savedHeaders so re-login fixes expired sessions.
        const mergedHeaders = mergeHeadersCaseInsensitive(
          {
            'Content-Type': 'application/json',
            'User-Agent': 'GallusMamaDesktop/1.0.2',
            'X-Device-Id': this.getDeviceId(),
            'X-Device-Timestamp': op.device_timestamp || op.created_at,
            'X-Offline-Sync': '1',
            'X-Idempotency-Key': op.op_uuid
          },
          savedHeaders,
          defaultAuth
        );

        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 15000);
        try {
          const res = await this.fetchImpl(`${baseUrl}${op.endpoint}`, {
            method: op.method || 'POST',
            headers: mergedHeaders,
            body: op.payload_json,
            signal: controller.signal
          });
          clearTimeout(timer);

          const resJson = await res.json().catch(() => ({}));
          if (res.ok && (resJson.ok !== false)) {
            this.store.markQueueSynced(op.id);
            summary.synced += 1;
            continue;
          }

          // Idempotent cash-day operations: if midday/open/close was already completed on server, mark synced!
          const serverMsg = String(resJson.message || '').toLowerCase();
          if (
            (res.status === 400 || res.status === 409) &&
            String(op.endpoint || '').startsWith('/api/cash-day/') &&
            (serverMsg.includes('zaten tamamlan') || serverMsg.includes('zaten açıl') || serverMsg.includes('zaten kapatıl'))
          ) {
            this.store.markQueueSynced(op.id);
            summary.synced += 1;
            continue;
          }

          // Detect conflicts or permission rejections without silent overwrite
          if (res.status === 409 || res.status === 400 || res.status === 403 || res.status === 422) {
            const msg = resJson.message || `Sunucu işlemi reddetti (HTTP ${res.status})`;
            this.store.markQueueConflict(op.id, msg, {
              httpStatus: res.status,
              serverResponse: resJson,
              detectedAt: new Date().toISOString()
            });
            summary.conflicts += 1;

            this.store.enqueueNotification({
              eventUuid: `sync-conflict-${op.op_uuid}`,
              eventType: 'sync_error',
              title: '⚠️ Senkronizasyon Çakışması Tespit Edildi',
              body: `İşlem (${op.op_type}): ${msg}. Yönetici incelemesi gerekiyor.`,
              url: '/?open=system-status',
              tag: `sync-conflict-${op.id}`,
              metadata: { op_uuid: op.op_uuid, op_type: op.op_type, http_status: res.status }
            });
            continue;
          }

          // 401 auth error: pause without burning permanent failure; user login will refresh token & flush
          if (res.status === 401) {
            const errMsg = resJson.message || 'Oturum doğrulaması gerekiyor (HTTP 401)';
            this.store.markQueueRetry(op.id, Number(op.retry_count || 0), errMsg, 30000);
            break;
          }

          // Transient error -> exponential backoff retry (max 6 retries)
          const nextRetryCount = Number(op.retry_count || 0) + 1;
          const errMsg = resJson.message || `Geçici sunucu hatası (HTTP ${res.status})`;
          if (nextRetryCount >= 6) {
            this.store.markQueueFailed(op.id, nextRetryCount, errMsg);
            summary.failed += 1;
          } else {
            const backoffMs = Math.min(300000, 5000 * Math.pow(2, nextRetryCount - 1));
            this.store.markQueueRetry(op.id, nextRetryCount, errMsg, backoffMs);
          }
        } catch (err) {
          clearTimeout(timer);
          // Network unreachable: stop loop immediately, keep remaining ops pending without inflating retries
          const nextRetryCount = Number(op.retry_count || 0) + 1;
          const backoffMs = Math.min(180000, 10000 * Math.pow(2, Math.min(nextRetryCount - 1, 4)));
          this.store.markQueueRetry(op.id, nextRetryCount, String((err && err.message) || err), backoffMs);
          break;
        }
      }

      // Flush pending desktop notifications to Render Web Push service
      const pendingNotifs = this.store.getPendingNotifications(30);
      for (const n of pendingNotifs) {
        if (!defaultAuth['X-Gate-Token'] && !defaultAuth.Authorization) break;
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 12000);
        try {
          const res = await this.fetchImpl(`${baseUrl}/api/notifications/dispatch`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'User-Agent': 'GallusMamaDesktop/1.0.1',
              'X-Device-Id': this.getDeviceId(),
              'X-Idempotency-Key': n.event_uuid,
              ...defaultAuth
            },
            body: JSON.stringify({
              event_uuid: n.event_uuid,
              event_type: n.event_type,
              title: n.title,
              body: n.body,
              url: n.url || '/',
              tag: n.tag || 'desktop-event',
              metadata: (() => { try { return JSON.parse(n.metadata_json || '{}'); } catch (_) { return {}; } })(),
              device_timestamp: n.created_at
            }),
            signal: controller.signal
          });
          clearTimeout(timer);
          if (res.ok) {
            const nj = await res.json().catch(() => ({}));
            this.store.markNotificationSent(n.id);
            if (!nj.deduplicated && !nj.coalesced && !nj.blocked_test_event && !nj.ignored) {
              summary.notificationsSent += 1;
            }
          } else {
            this.store.markNotificationFailed(n.id, Number(n.retry_count || 0) + 1, `HTTP ${res.status}`);
          }
        } catch (err) {
          clearTimeout(timer);
          this.store.markNotificationFailed(n.id, Number(n.retry_count || 0) + 1, String((err && err.message) || err));
          break;
        }
      }

      this.emit('sync-complete', { summary, counts: this.store.getQueueCounts() });
      return summary;
    } finally {
      this._syncing = false;
    }
  }
}

module.exports = {
  OfflineSyncWorker
};
