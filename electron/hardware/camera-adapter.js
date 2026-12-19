'use strict';

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

/**
 * Tapo TC71 / C200 Camera Adapter Interface (RTSP / ONVIF / Local PC MP4 & Shelf Guardian Sidecar).
 * SECURITY RULES (Section 12 & 17):
 * - NEVER embed camera usernames/passwords in source code.
 * - Store credentials strictly in OS-encrypted safeStorage vault.
 * - NEVER expose RTSP stream directly to the public internet.
 * - NEVER upload video files into Firestore documents.
 */
class CameraAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.store = options.store || null;
    this.onTheftAlert = options.onTheftAlert || null;
    this.connected = false;
    this.sidecarPort = options.sidecarPort || 18429;
    this.sidecarOrigin = `http://127.0.0.1:${this.sidecarPort}`;
    this.sidecarProc = null;
    this.sidecarReady = false;
  }

  saveCredentials({ host, rtspPort = 554, username, password, streamPath = '/stream1', cameraName = 'Tapo TC71' }) {
    if (!this.settingsStore) return { ok: false, message: 'Ayar deposu hazır değil.' };
    const cleanHost = String(host || '').trim();
    if (cleanHost && !/^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.|127\.0\.0\.1|localhost|[a-z0-9.-]+\.local)/i.test(cleanHost)) {
      return { ok: false, message: 'Güvenlik politikası: Kamera RTSP adresi yalnızca yerel ağ (LAN) adresi olabilir.' };
    }
    this.settingsStore.update({ cameraHost: cleanHost, cameraName: String(cameraName || 'Tapo TC71') });
    this.settingsStore.setSecret('tapo_camera_credentials', JSON.stringify({
      host: cleanHost,
      rtspPort: Number(rtspPort || 554),
      username: String(username || '').trim(),
      password: String(password || ''),
      streamPath: String(streamPath || '/stream1')
    }));
    if (this.sidecarReady) {
      this._pushVaultCredsToSidecar().catch(() => {});
    }
    return { ok: true, message: 'Tapo TC71 kamera erişim bilgileri işletim sistemi güvenli kasasına (DPAPI) şifrelenerek kaydedildi.' };
  }

  clearCredentials() {
    if (this.settingsStore) {
      this.settingsStore.deleteSecret('tapo_camera_credentials');
      this.settingsStore.update({ cameraHost: '', cameraEnabled: false });
    }
    return { ok: true };
  }

  _findPythonExecutable() {
    const rootDir = path.resolve(__dirname, '..', '..');
    const candidates = [
      path.join(rootDir, '.venv', 'Scripts', 'python.exe'),
      path.join(process.cwd(), '.venv', 'Scripts', 'python.exe'),
      'python'
    ];
    for (const c of candidates) {
      if (c === 'python' || fs.existsSync(c)) return c;
    }
    return null;
  }

  async _pushVaultCredsToSidecar() {
    if (!this.sidecarReady || !this.settingsStore) return;
    const raw = this.settingsStore.getSecret('tapo_camera_credentials');
    if (!raw) return;
    try {
      const creds = JSON.parse(raw);
      await fetch(`${this.sidecarOrigin}/api/camera/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          host: creds.host,
          rtsp_port: creds.rtspPort || 554,
          username: creds.username || '',
          password: creds.password || '',
          camera_model: 'Tapo TC71',
          camera_name: this.settingsStore.get('cameraName') || 'Tapo TC71'
        })
      });
    } catch (_) {}
  }

  startSidecar(storageDir) {
    if (this.sidecarProc) return;
    const workerScript = path.resolve(__dirname, '..', '..', 'scripts', 'tapo_guardian_worker.py');
    if (!fs.existsSync(workerScript)) return;
    const pyExe = this._findPythonExecutable();
    if (!pyExe) return;

    const recDir = storageDir || path.join(this.settingsStore ? this.settingsStore.userDataDir : process.cwd(), 'camera_recordings');
    try {
      const proc = spawn(pyExe, [workerScript, '--port', String(this.sidecarPort), '--storage-dir', recDir], {
        stdio: ['ignore', 'pipe', 'ignore'],
        windowsHide: true
      });
      this.sidecarProc = proc;
      let buf = '';
      proc.stdout.on('data', (chunk) => {
        buf += chunk.toString('utf8');
        const lines = buf.split(/\r?\n/);
        buf = lines.pop() || '';
        for (const line of lines) {
          if (line.startsWith('TAPO_WORKER_READY:')) {
            this.sidecarReady = true;
            this._pushVaultCredsToSidecar().catch(() => {});
          } else if (line.startsWith('TAPO_ALERT_JSON:')) {
            try {
              const ev = JSON.parse(line.slice('TAPO_ALERT_JSON:'.length));
              this._handleSidecarTheftAlert(ev);
            } catch (_) {}
          }
        }
      });
      proc.on('exit', () => {
        this.sidecarProc = null;
        this.sidecarReady = false;
        this.connected = false;
      });
    } catch (_) {
      this.sidecarProc = null;
      this.sidecarReady = false;
    }
  }

  stopSidecar() {
    if (this.sidecarProc) {
      try { this.sidecarProc.kill(); } catch (_) {}
      this.sidecarProc = null;
      this.sidecarReady = false;
    }
  }

  _handleSidecarTheftAlert(ev) {
    const kind = String((ev && ev.kind) || '');
    const isSystemOpened = kind === 'system_started';
    const isUnpaidExit = kind === 'unpaid_exit_alarm';

    if (isUnpaidExit) {
      try {
        const { shell } = require('electron');
        if (shell && typeof shell.beep === 'function') {
          shell.beep();
          setTimeout(() => { try { shell.beep(); } catch (_) {} }, 260);
        }
      } catch (_) {}
    }

    if (this.store && typeof this.store.enqueueNotification === 'function') {
      const eventType = isSystemOpened
        ? 'system_started'
        : (isUnpaidExit ? 'unpaid_exit_alarm' : 'shelf_theft_alert');
      const title = isSystemOpened
        ? '🟢 Sistem / Uygulama Açıldı'
        : (isUnpaidExit
            ? `🚨 BİP BİP! Fişsiz / Ödemesiz Çıkış (${ev.camera_model || 'Tapo TC71'})`
            : `🚨 Hırsızlık / Fişsiz Çıkış Uyarısı (${ev.camera_model || 'Tapo TC71'})`);
      this.store.enqueueNotification({
        eventUuid: `tapo-${kind || 'theft'}-${ev.event_uuid || ev.id || Date.now()}`,
        eventType,
        title,
        body: ev.summary || 'Raftan ürün eksilmesi algılandı, müşteri çıkışından sonraki 5 dk içinde fiş kesilmedi!',
        url: '/?open=camera-security',
        tag: `tapo-${kind || 'theft'}-${ev.id || 'alert'}`,
        metadata: ev
      });
    }
    if (typeof this.onTheftAlert === 'function') {
      try { this.onTheftAlert(ev); } catch (_) {}
    }
  }

  async notifySale(salePayload) {
    if (!this.sidecarReady) return;
    try {
      await fetch(`${this.sidecarOrigin}/api/camera/notify-sale`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(salePayload || {})
      });
    } catch (_) {}
  }

  getStatus() {
    const host = String((this.settingsStore && this.settingsStore.get('cameraHost')) || '').trim();
    const hasCreds = Boolean(this.settingsStore && this.settingsStore.hasSecret('tapo_camera_credentials'));
    return {
      id: 'tapo_c200_camera',
      label: (this.settingsStore && this.settingsStore.get('cameraName')) || 'Tapo TC71 Kamera',
      protocols: ['RTSP (LAN)', 'ONVIF', 'OpenCV Yerel MP4 & Raf Koruma'],
      configuredHost: host || null,
      credentialsStoredSecurely: hasCreds,
      sidecarReady: this.sidecarReady,
      connected: Boolean(this.connected && this.sidecarReady),
      status: host ? (this.sidecarReady ? 'ready' : 'disconnected') : 'not_configured',
      statusLabel: host
        ? (this.sidecarReady ? 'Tapo TC71 Yerel Kayıt & Raf Koruma Hazır' : 'Bağlı değil (yerel kayıt servisi pasif)')
        : 'Yapılandırılmadı',
      clockSyncRequired: true,
      localTimeIso: new Date().toISOString(),
      internetExposureBlocked: true
    };
  }
}

module.exports = { CameraAdapter };
