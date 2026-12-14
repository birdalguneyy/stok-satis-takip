'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const DEFAULT_RENDER_URL = 'https://stok-satis-takip-3g6s.onrender.com';

const DEFAULT_SETTINGS = {
  renderUrl: DEFAULT_RENDER_URL,
  heartbeatEnabled: true,
  heartbeatIntervalSec: 300,
  autoLaunch: false,
  kioskMode: false,
  startFullscreen: false,
  printerName: '',
  printerPaperWidthMm: 80,
  autoPrintReceipt: false,
  barcodeMode: 'sales',
  barcodeMinLength: 4,
  barcodeMaxInterKeyMs: 55,
  scaleEnabled: false,
  scalePort: '',
  scaleBaudRate: 9600,
  drawerEnabled: false,
  drawerPort: '',
  cameraEnabled: false,
  cameraName: 'Tapo C200',
  cameraHost: '',
  cameraRtspPort: 554,
  aiVisionEnabled: false,
  windowBounds: {
    width: 1360,
    height: 860,
    x: null,
    y: null,
    isMaximized: false
  }
};

function atomicWriteJson(filePath, data) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const tmpPath = `${filePath}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmpPath, JSON.stringify(data, null, 2), 'utf8');
  fs.renameSync(tmpPath, filePath);
}

class SettingsStore {
  constructor(userDataDir, options = {}) {
    this.userDataDir = userDataDir;
    this.settingsPath = path.join(userDataDir, 'desktop-settings.json');
    this.vaultPath = path.join(userDataDir, 'secure-vault.json');
    this.safeStorage = options.safeStorage || null;
    this.defaultRenderUrl = options.defaultRenderUrl || DEFAULT_RENDER_URL;
    this._settings = this._loadSettings();
    this._vault = this._loadVault();
  }

  _loadSettings() {
    let loaded = {};
    if (fs.existsSync(this.settingsPath)) {
      try {
        loaded = JSON.parse(fs.readFileSync(this.settingsPath, 'utf8')) || {};
      } catch (_) {
        loaded = {};
      }
    }
    const merged = {
      ...DEFAULT_SETTINGS,
      renderUrl: this.defaultRenderUrl,
      ...loaded,
      windowBounds: {
        ...DEFAULT_SETTINGS.windowBounds,
        ...(loaded.windowBounds || {})
      }
    };
    if (!merged.deviceId || typeof merged.deviceId !== 'string') {
      merged.deviceId = `gm-win-${crypto.randomUUID()}`;
      try {
        atomicWriteJson(this.settingsPath, merged);
      } catch (_) {}
    }
    return merged;
  }

  _loadVault() {
    if (!fs.existsSync(this.vaultPath)) return {};
    try {
      return JSON.parse(fs.readFileSync(this.vaultPath, 'utf8')) || {};
    } catch (_) {
      return {};
    }
  }

  getAll() {
    return JSON.parse(JSON.stringify(this._settings));
  }

  get(key, fallback = undefined) {
    return Object.prototype.hasOwnProperty.call(this._settings, key)
      ? this._settings[key]
      : fallback;
  }

  update(patch) {
    if (!patch || typeof patch !== 'object') return this.getAll();
    const next = { ...this._settings };

    if (typeof patch.renderUrl === 'string' && patch.renderUrl.trim()) {
      const clean = patch.renderUrl.trim().replace(/\/+$/, '');
      if (/^https:\/\/[a-z0-9.-]+(:\d+)?$/i.test(clean) || /^http:\/\/(127\.0\.0\.1|localhost)(:\d+)?$/i.test(clean)) {
        next.renderUrl = clean;
      }
    }
    if (typeof patch.heartbeatEnabled === 'boolean') next.heartbeatEnabled = patch.heartbeatEnabled;
    if (patch.heartbeatIntervalSec !== undefined) {
      const sec = Number(patch.heartbeatIntervalSec);
      if (Number.isFinite(sec) && sec >= 60 && sec <= 3600) {
        next.heartbeatIntervalSec = Math.round(sec);
      }
    }
    if (typeof patch.autoLaunch === 'boolean') next.autoLaunch = patch.autoLaunch;
    if (typeof patch.kioskMode === 'boolean') next.kioskMode = patch.kioskMode;
    if (typeof patch.startFullscreen === 'boolean') next.startFullscreen = patch.startFullscreen;
    if (typeof patch.printerName === 'string') next.printerName = patch.printerName.slice(0, 140);
    if (typeof patch.autoPrintReceipt === 'boolean') next.autoPrintReceipt = patch.autoPrintReceipt;
    if (patch.barcodeMode === 'sales' || patch.barcodeMode === 'stock_count') next.barcodeMode = patch.barcodeMode;
    if (typeof patch.scalePort === 'string') next.scalePort = patch.scalePort.slice(0, 40);
    if (typeof patch.drawerPort === 'string') next.drawerPort = patch.drawerPort.slice(0, 40);
    if (typeof patch.cameraName === 'string') next.cameraName = patch.cameraName.slice(0, 80);
    if (typeof patch.cameraHost === 'string') next.cameraHost = patch.cameraHost.slice(0, 120);
    if (patch.windowBounds && typeof patch.windowBounds === 'object') {
      next.windowBounds = {
        ...next.windowBounds,
        ...patch.windowBounds
      };
    }

    this._settings = next;
    atomicWriteJson(this.settingsPath, this._settings);
    return this.getAll();
  }

  _canUseSafeStorage() {
    return Boolean(this.safeStorage && typeof this.safeStorage.isEncryptionAvailable === 'function' && this.safeStorage.isEncryptionAvailable());
  }

  setSecret(key, value) {
    if (!key || typeof key !== 'string') return false;
    const strVal = typeof value === 'string' ? value : JSON.stringify(value);
    if (this._canUseSafeStorage()) {
      const enc = this.safeStorage.encryptString(strVal).toString('base64');
      this._vault[key] = { mode: 'dpapi', payload: enc, updatedAt: new Date().toISOString() };
    } else {
      // Fallback encryption keyed by machine-bound deviceId hash (still never raw plaintext on disk)
      const iv = crypto.randomBytes(12);
      const cipherKey = crypto.createHash('sha256').update(`${this._settings.deviceId}:gm-vault-v1`).digest();
      const cipher = crypto.createCipheriv('aes-256-gcm', cipherKey, iv);
      const enc = Buffer.concat([cipher.update(strVal, 'utf8'), cipher.final()]);
      const tag = cipher.getAuthTag();
      this._vault[key] = {
        mode: 'aes-gcm-fallback',
        iv: iv.toString('base64'),
        tag: tag.toString('base64'),
        payload: enc.toString('base64'),
        updatedAt: new Date().toISOString()
      };
    }
    atomicWriteJson(this.vaultPath, this._vault);
    return true;
  }

  getSecret(key) {
    const entry = this._vault[key];
    if (!entry) return null;
    try {
      if (entry.mode === 'dpapi' && this._canUseSafeStorage()) {
        return this.safeStorage.decryptString(Buffer.from(entry.payload, 'base64'));
      }
      if (entry.mode === 'aes-gcm-fallback') {
        const cipherKey = crypto.createHash('sha256').update(`${this._settings.deviceId}:gm-vault-v1`).digest();
        const decipher = crypto.createDecipheriv('aes-256-gcm', cipherKey, Buffer.from(entry.iv, 'base64'));
        decipher.setAuthTag(Buffer.from(entry.tag, 'base64'));
        const dec = Buffer.concat([decipher.update(Buffer.from(entry.payload, 'base64')), decipher.final()]);
        return dec.toString('utf8');
      }
    } catch (_) {
      return null;
    }
    return null;
  }

  deleteSecret(key) {
    if (Object.prototype.hasOwnProperty.call(this._vault, key)) {
      delete this._vault[key];
      atomicWriteJson(this.vaultPath, this._vault);
    }
  }

  hasSecret(key) {
    return Boolean(this._vault[key]);
  }
}

module.exports = {
  SettingsStore,
  DEFAULT_RENDER_URL,
  DEFAULT_SETTINGS
};
