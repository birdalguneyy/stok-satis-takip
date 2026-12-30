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
    this._lastHealth = null;
    this._watchdogTimer = null;
  }

  _normalizeWinPath(p) {
    return path.win32.resolve(String(p || '')).replace(/[\\/]+$/, '').toLowerCase();
  }

  updateHealthSnapshot(state) {
    if (!state || typeof state !== 'object') return;
    this._lastHealth = state;
    this.sidecarReady = true;
    this.connected = Boolean(state.connected);
    if (state.last_error && !state.connected) {
      this.sidecarError = String(state.last_error);
    } else if (state.connected) {
      this.sidecarError = '';
    }
  }

  async probeHealth(timeoutMs = 2000) {
    try {
      const existing = await fetch(`${this.sidecarOrigin}/health`, { signal: AbortSignal.timeout(timeoutMs) });
      if (!existing.ok) return null;
      const state = await existing.json();
      if (state && state.ok && this._normalizeWinPath(state.recording_dir) === this._normalizeWinPath(this.storageDir)) {
        this.updateHealthSnapshot(state);
        return state;
      }
    } catch (_) {
      this.sidecarReady = false;
      this.connected = false;
    }
    return null;
  }

  startWatchdog(intervalMs = 15000) {
    if (this._watchdogTimer) return;
    this._watchdogTimer = setInterval(async () => {
      if (this.sidecarStarting) return;
      const state = await this.probeHealth(2500);
      if (state) {
        if (!state.shared_camera_ready) {
          await this._pushVaultCredsToSidecar().catch(() => {});
        }
        return;
      }
      if (!this.sidecarProc && !this.sidecarStarting) {
        this.startSidecar().catch(() => {});
      }
    }, Math.max(5000, intervalMs));
    if (typeof this._watchdogTimer.unref === 'function') this._watchdogTimer.unref();
  }

  stopWatchdog() {
    if (this._watchdogTimer) {
      clearInterval(this._watchdogTimer);
      this._watchdogTimer = null;
    }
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
      path.win32.resolve('E:/GallusVision/venv/Scripts/python.exe'),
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

  _resolveVisionRuntimeWorker() {
    const candidates = [
      process.resourcesPath ? path.join(process.resourcesPath, 'vision_runtime', 'scripts', 'tapo_guardian_worker.py') : '',
      path.resolve(__dirname, '..', '..', 'scripts', 'tapo_guardian_worker.py')
    ].filter(Boolean);
    for (const c of candidates) {
      if (fs.existsSync(c)) return c;
    }
    return null;
  }

  _resolveSidecarLaunch(recDir) {
    const args = ['--port', String(this.sidecarPort), '--storage-dir', recDir];
    // Prefer GTX 1070 GPU Python runtime (E:\GallusVision\venv) when installed on this PC
    const gpuPy = path.win32.resolve('E:/GallusVision/venv/Scripts/python.exe');
    const workerScript = this._resolveVisionRuntimeWorker();
    if (fs.existsSync(gpuPy) && workerScript) {
      return { cmd: gpuPy, args: [workerScript, ...args], mode: 'gpu_python' };
    }
    const packagedExe = process.resourcesPath
      ? path.join(process.resourcesPath, 'TapoGuardianWorker.exe')
      : '';
    if (packagedExe && fs.existsSync(packagedExe)) {
      return { cmd: packagedExe, args, mode: 'packaged_exe' };
    }
    const localBuiltExe = path.resolve(__dirname, '..', '..', 'build', 'TapoGuardianWorker.exe');
    if (fs.existsSync(localBuiltExe)) {
      return { cmd: localBuiltExe, args, mode: 'local_exe' };
    }
    const pyExe = this._findPythonExecutable();
    if (pyExe && workerScript) {
      return { cmd: pyExe, args: [workerScript, ...args], mode: 'cpu_python' };
    }
    return null;
  }

  async startSidecar() {
    if (this.sidecarProc || this.sidecarStarting || this.sidecarReady) return;
    this.sidecarStarting = true;
    try {
      const state = await this.probeHealth(2500);
      if (state) {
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
          } else if (line.startsWith('TAPO_WORKER_ALREADY_RUNNING:')) {
            this.probeHealth(2500).catch(() => {});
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
          const r = await fetch(`${this.sidecarOrigin}/health`, { signal: AbortSignal.timeout(2500) });
          if (r && r.ok) {
            const state = await r.json();
            this.updateHealthSnapshot(state);
            if (!state.shared_camera_ready) await this._pushVaultCredsToSidecar();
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
    this.stopWatchdog();
    if (this.sidecarProc) {
      try { this.sidecarProc.kill(); } catch (_) {}
      this.sidecarProc = null;
      this.sidecarReady = false;
      this.connected = false;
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
    const localHost = String((this.settingsStore && this.settingsStore.get('cameraHost')) || '').trim();
    const h = this._lastHealth && typeof this._lastHealth === 'object' ? this._lastHealth : null;
    const sharedHost = String((h && h.config && h.config.host) || '').trim();
    const host = localHost || sharedHost;
    const hasLocalCreds = Boolean(this.settingsStore && this.settingsStore.hasSecret('tapo_camera_credentials'));
    const hasSharedCreds = Boolean(h && h.shared_camera_ready);
    const configured = Boolean(host || (h && h.configured) || hasSharedCreds);
    const workerReady = Boolean(this.sidecarReady || (h && h.worker_running));
    const isConnected = Boolean((h ? h.connected : this.connected) && workerReady);
    const label = (h && h.camera_name) || (this.settingsStore && this.settingsStore.get('cameraName')) || 'Tapo TC71 Kamera';
    let status = 'not_configured';
    let statusLabel = 'Yapılandırılmadı';
    if (isConnected) {
      status = 'ready';
      statusLabel = 'Tapo TC71 Aktif & Kaydediyor (Paylaşılan Yerel Servis)';
    } else if (configured && workerReady) {
      status = 'ready';
      statusLabel = 'Tapo TC71 Servis Hazır (Kamera bağlantısı bekleniyor)';
    } else if (configured) {
      status = 'disconnected';
      statusLabel = 'Bağlı değil (yerel kayıt servisi pasif)';
    }
    return {
      id: 'tapo_c200_camera',
      label,
      protocols: ['RTSP (LAN)', 'ONVIF', 'OpenCV Yerel MP4 & Raf Koruma'],
      configuredHost: host || null,
      credentialsStoredSecurely: hasLocalCreds || hasSharedCreds,
      sharedCameraReady: hasSharedCreds,
      recordingDir: (h && h.recording_dir) || this.storageDir,
      lastFrameAt: (h && h.last_frame_at) || null,
      lastError: (h && h.last_error) || this.sidecarError || '',
      sidecarReady: workerReady,
      connected: isConnected,
      status,
      statusLabel,
      clockSyncRequired: true,
      localTimeIso: new Date().toISOString(),
      internetExposureBlocked: true
    };
  }
}

module.exports = { CameraAdapter };
