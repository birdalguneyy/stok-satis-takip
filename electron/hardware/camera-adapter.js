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
    this.sidecarStarting = false;
    this.storageDir = path.win32.resolve('E:/MamaVideo/GallusCamera');
    this.sidecarError = '';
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

  async clearCredentials() {
    try {
      const response = await fetch(`${this.sidecarOrigin}/api/camera/config`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, signal: AbortSignal.timeout(3000),
        body: JSON.stringify({forget_shared_credentials: true})
      });
      if (!response.ok) return {ok: false, message: 'Paylaşılan kamera hesabı kaldırılamadı.'};
    } catch (_) {
      return {ok: false, message: 'Paylaşılan kamera hesabını kaldırmak için yerel işçi çalışmalıdır.'};
    }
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

  _readLegacyF8DpapiCreds() {
    try {
      const { safeStorage } = require('electron');
      if (!safeStorage || !safeStorage.isEncryptionAvailable()) return null;
      const legacyFile = path.join(process.env.LOCALAPPDATA || '', 'MamaTakip', 'gallus-camera.dpapi');
      if (!fs.existsSync(legacyFile)) return null;
      const parsed = JSON.parse(safeStorage.decryptString(fs.readFileSync(legacyFile)));
      if (parsed && parsed.host && parsed.pass) {
        return {
          host: String(parsed.host).trim(),
          rtspPort: 554,
          username: String(parsed.user || '').trim(),
          password: String(parsed.pass || ''),
          streamPath: '/' + String(parsed.stream || 'stream1').replace(/^\/+/, ''),
        };
      }
    } catch (_) {}
    return null;
  }

  async _pushVaultCredsToSidecar() {
    if (!this.sidecarReady) return;
    let creds = null;
    if (this.settingsStore) {
      const raw = this.settingsStore.getSecret('tapo_camera_credentials');
      if (raw) {
        try { creds = JSON.parse(raw); } catch (_) {}
      }
    }
    if (!creds || !creds.host) {
      creds = this._readLegacyF8DpapiCreds();
    }
    if (!creds || !creds.host) return;
    try {
      await fetch(`${this.sidecarOrigin}/api/camera/config`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled: true,
          host: creds.host,
          rtsp_port: creds.rtspPort || 554,
          username: creds.username || '',
          password: creds.password || '',
          record_stream: creds.streamPath || '/stream1',
          analysis_stream: '/stream2',
          camera_model: 'Tapo TC71',
          camera_name: (this.settingsStore && this.settingsStore.get('cameraName')) || 'Tapo Kamera'
        })
      });
      this.connected = true;
    } catch (_) {}
  }

  async _primeSharedCredentials() {
    const response = await fetch(`${this.sidecarOrigin}/health`, {signal: AbortSignal.timeout(2000)});
    if (response.ok && !(await response.json()).shared_camera_ready) await this._pushVaultCredsToSidecar();
  }

  _resolveSidecarLaunch(recDir) {
    const args = ['--port', String(this.sidecarPort), '--storage-dir', recDir];
    const packagedExe = process.resourcesPath
      ? path.join(process.resourcesPath, 'TapoGuardianWorker.exe')
      : '';
    if (packagedExe && fs.existsSync(packagedExe)) {
      return { cmd: packagedExe, args };
    }
    const localBuiltExe = path.resolve(__dirname, '..', '..', 'build', 'TapoGuardianWorker.exe');
    if (fs.existsSync(localBuiltExe)) {
      return { cmd: localBuiltExe, args };
    }
    const workerScript = path.resolve(__dirname, '..', '..', 'scripts', 'tapo_guardian_worker.py');
    const pyExe = this._findPythonExecutable();
    if (pyExe && fs.existsSync(workerScript)) {
      return { cmd: pyExe, args: [workerScript, ...args] };
    }
    return null;
  }

  async startSidecar() {
    if (this.sidecarProc || this.sidecarStarting || this.sidecarReady) return;
    this.sidecarStarting = true;
    try {
      const existing = await fetch(`${this.sidecarOrigin}/health`, {signal: AbortSignal.timeout(700)});
      const state = await existing.json();
      if (existing.ok && state.ok && state.recording_dir === this.storageDir) {
        this.sidecarReady = true;
        this.connected = Boolean(state.connected);
        if (!state.shared_camera_ready) await this._pushVaultCredsToSidecar();
        return;
      }
    } catch (_) {
      // No reusable worker was reachable in this Windows session.
    } finally {
      this.sidecarStarting = false;
    }
    try {
      if (!fs.existsSync('E:/')) throw new Error('E: diski bağlı değil. Kamera kaydı başlatılmadı.');
      fs.mkdirSync(this.storageDir, {recursive: true});
      if (!fs.realpathSync(this.storageDir).toUpperCase().startsWith('E:')) {
        throw new Error('Kamera klasörü E: diskinde olmalıdır.');
      }
      this.sidecarError = '';
    } catch (error) {
      this.sidecarError = error.message;
      return;
    }
    const launchSpec = this._resolveSidecarLaunch(this.storageDir);
    if (!launchSpec) {
      this.sidecarError = 'Yerel kamera bileşeni bulunamadı.';
      return;
    }

    try {
      const proc = spawn(launchSpec.cmd, launchSpec.args, {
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
            this._primeSharedCredentials().catch(() => {});
          } else if (line.startsWith('TAPO_ALERT_JSON:')) {
            try {
              const ev = JSON.parse(line.slice('TAPO_ALERT_JSON:'.length));
              this._handleSidecarTheftAlert(ev);
            } catch (_) {}
          }
        }
      });
      proc.on('error', () => {
        this.sidecarProc = null;
        this.sidecarReady = false;
      });
      proc.on('exit', () => {
        this.sidecarProc = null;
        this.sidecarReady = false;
        this.connected = false;
      });
      // Stdout tamponlansa bile /health yoklayarak kamera bilgilerini mutlaka ilet
      let tries = 0;
      const syncTimer = setInterval(async () => {
        tries += 1;
        if (!this.sidecarProc || tries > 15) {
          clearInterval(syncTimer);
          return;
        }
        try {
          const r = await fetch(`${this.sidecarOrigin}/health`);
          if (r && r.ok) {
            this.sidecarReady = true;
            if (!(await r.json()).shared_camera_ready) await this._pushVaultCredsToSidecar();
            clearInterval(syncTimer);
          }
        } catch (_) {}
      }, 2000);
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
    if (!isSystemOpened && ev?.confirmed_by_staff !== true) return;
    if (this.store && typeof this.store.enqueueNotification === 'function') {
      const eventType = isSystemOpened ? 'system_started' : 'product_stolen_alarm';
      const title = isSystemOpened ? 'Kamera sistemi açıldı' : 'Çalışan tarafından bildirilen güvenlik olayı';
      this.store.enqueueNotification({
        eventUuid: `tapo-${kind || 'theft'}-${ev.event_uuid || ev.id || Date.now()}`,
        eventType,
        title,
        body: ev.summary || title,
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
