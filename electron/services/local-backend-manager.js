'use strict';

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

/**
 * Manages the loopback-only Flask + direct Firebase backend sidecar (127.0.0.1:18431).
 * Allows Gallus Mama POS to authenticate and operate directly against Firebase on the PC
 * even when Render cloud hosting is sleeping, suspended, or unreachable.
 */
class LocalBackendManager {
  constructor(options = {}) {
    this.port = Number(options.port || 18431);
    this.origin = `http://127.0.0.1:${this.port}`;
    this.userDataDir = options.userDataDir || '';
    this.fetchImpl = options.fetchImpl || global.fetch;

    this.proc = null;
    this.ready = false;
    this.hasFirebase = false;
    this.hydrationCompleted = false;
    this.pendingCloudSync = 0;
    this.lastError = null;
    this.starting = false;
    this._readyWaiters = [];
    this._monitorTimer = null;
  }

  isLocalReady() {
    return Boolean(this.ready);
  }

  isFirebaseReady() {
    return Boolean(this.ready && this.hasFirebase);
  }

  getActiveOrigin() {
    // Route to local PC backend whenever it is ready (both online Firebase and offline SQLite!)
    return this.isLocalReady() ? this.origin : null;
  }

  getStatus() {
    return {
      origin: this.origin,
      ready: this.ready,
      hasFirebase: this.hasFirebase,
      hydrationCompleted: this.hydrationCompleted,
      pendingCloudSync: this.pendingCloudSync,
      lastError: this.lastError,
      mode: this.isFirebaseReady() ? 'local_firebase' : (this.ready ? 'local_offline' : 'standby')
    };
  }

  _findFirebaseCredsPath() {
    const candidates = [
      path.join(process.env.PROGRAMDATA || 'C:\\ProgramData', 'Gallus Mama POS', 'firebase_credentials.json'),
      process.env.APPDATA ? path.join(process.env.APPDATA, 'Gallus Mama POS', 'firebase_credentials.json') : '',
      this.userDataDir ? path.join(this.userDataDir, 'firebase_credentials.json') : '',
      'E:\\MamaVideo\\GallusCamera\\firebase_credentials.json',
      path.join(path.dirname(process.execPath || ''), 'firebase_credentials.json'),
      path.join(process.cwd(), 'firebase_credentials.json')
    ].filter(Boolean);
    for (const p of candidates) {
      try {
        if (fs.existsSync(p) && fs.statSync(p).isFile()) return p;
      } catch (_) {}
    }
    return null;
  }

  _resolveLaunch() {
    const args = ['--port', String(this.port)];
    const packagedExe = process.resourcesPath
      ? path.join(process.resourcesPath, 'GallusLocalBackend.exe')
      : '';
    if (packagedExe && fs.existsSync(packagedExe)) {
      return { cmd: packagedExe, args };
    }
    const localBuiltExe = path.resolve(__dirname, '..', '..', 'build', 'GallusLocalBackend.exe');
    if (fs.existsSync(localBuiltExe)) {
      return { cmd: localBuiltExe, args };
    }
    const scriptPath = path.resolve(__dirname, '..', '..', 'scripts', 'local_firebase_server.py');
    const pyCandidates = [
      path.resolve(__dirname, '..', '..', '.venv', 'Scripts', 'python.exe'),
      path.join(process.cwd(), '.venv', 'Scripts', 'python.exe'),
      'python'
    ];
    for (const py of pyCandidates) {
      if ((py === 'python' || fs.existsSync(py)) && fs.existsSync(scriptPath)) {
        return { cmd: py, args: [scriptPath, ...args] };
      }
    }
    return null;
  }

  _notifyWaiters() {
    const waiters = this._readyWaiters.splice(0, this._readyWaiters.length);
    for (const fn of waiters) {
      try { fn(this.getStatus()); } catch (_) {}
    }
  }

  async probeHealth(timeoutMs = 2000) {
    try {
      const res = await this.fetchImpl(`${this.origin}/health`, {
        method: 'GET',
        signal: AbortSignal.timeout(timeoutMs)
      });
      if (!res.ok) return null;
      const json = await res.json().catch(() => null);
      if (json && (json.ok || json.online)) {
        this.ready = true;
        this.hasFirebase = Boolean(json.has_firebase);
        this.hydrationCompleted = Boolean(json.hydration_completed);
        this.pendingCloudSync = Number(json.pending_cloud_sync || 0);
        this.lastError = null;
        this._notifyWaiters();
        return this.getStatus();
      }
    } catch (_) {
      this.ready = false;
      this.hasFirebase = false;
    }
    return null;
  }

  async start() {
    if (this.proc || this.starting || this.ready) return this.getStatus();
    this.starting = true;
    try {
      const existing = await this.probeHealth(1200);
      if (existing) return existing;

      const launch = this._resolveLaunch();
      if (!launch) {
        this.lastError = 'Yerel Firebase arka ucu (GallusLocalBackend.exe) bulunamadı.';
        return this.getStatus();
      }

      const env = { ...process.env };
      const credsPath = this._findFirebaseCredsPath();
      if (credsPath && !env.GOOGLE_APPLICATION_CREDENTIALS && !env.FIREBASE_CREDENTIALS_JSON) {
        env.GOOGLE_APPLICATION_CREDENTIALS = credsPath;
      }

      this.lastError = null;
      const child = spawn(launch.cmd, launch.args, {
        env,
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true
      });
      this.proc = child;

      let stdoutBuf = '';
      child.stdout.on('data', (chunk) => {
        stdoutBuf += chunk.toString('utf8');
        const lines = stdoutBuf.split(/\r?\n/);
        stdoutBuf = lines.pop() || '';
        for (const line of lines) {
          if (line.startsWith('GALLUS_LOCAL_BACKEND_READY:')) {
            this.ready = true;
            this.hasFirebase = line.includes('firebase=1');
            this.lastError = null;
            this._notifyWaiters();
            this.probeHealth(2000).catch(() => {});
          } else if (line.startsWith('GALLUS_LOCAL_BACKEND_ALREADY_RUNNING:')) {
            this.probeHealth(2000).catch(() => {});
          }
        }
      });

      child.stderr.on('data', (chunk) => {
        const msg = chunk.toString('utf8').trim();
        if (msg && !this.ready) {
          this.lastError = msg.slice(0, 240);
        }
      });

      child.on('exit', () => {
        if (this.proc === child) this.proc = null;
        this.ready = false;
        this.hasFirebase = false;
        this._notifyWaiters();
      });

      child.on('error', (err) => {
        this.lastError = String((err && err.message) || err);
        if (this.proc === child) this.proc = null;
        this._notifyWaiters();
      });
    } finally {
      this.starting = false;
    }
    return this.getStatus();
  }

  waitUntilReady(timeoutMs = 6000) {
    if (this.ready) return Promise.resolve(this.getStatus());
    return new Promise((resolve) => {
      let done = false;
      const finish = (st) => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        resolve(st || this.getStatus());
      };
      const timer = setTimeout(() => {
        this.probeHealth(1200).then((st) => finish(st || this.getStatus())).catch(() => finish(this.getStatus()));
      }, timeoutMs);
      this._readyWaiters.push(finish);
    });
  }

  startHealthMonitor(intervalMs = 20000) {
    this.stopHealthMonitor();
    this._monitorTimer = setInterval(async () => {
      try {
        const st = await this.probeHealth(2000);
        if (!st && !this.proc && !this.starting) {
          await this.start();
        }
      } catch (_) {}
    }, Math.max(5000, Number(intervalMs || 20000)));
    if (typeof this._monitorTimer.unref === 'function') {
      this._monitorTimer.unref();
    }
  }

  stopHealthMonitor() {
    if (this._monitorTimer) {
      clearInterval(this._monitorTimer);
      this._monitorTimer = null;
    }
  }

  stop() {
    this.stopHealthMonitor();
    if (this.proc) {
      try { this.proc.kill(); } catch (_) {}
      this.proc = null;
    }
    this.ready = false;
    this.hasFirebase = false;
  }
}

module.exports = { LocalBackendManager };
