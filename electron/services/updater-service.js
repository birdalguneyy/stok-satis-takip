'use strict';

class UpdaterService {
  constructor(options = {}) {
    this.appVersion = options.appVersion || '1.0.0';
    this.isPackaged = Boolean(options.isPackaged);
    this.autoUpdater = null;
    this.state = {
      available: false,
      feedConfigured: false,
      codeSigned: false,
      codeSigningNote: 'Windows kod imzalama (Authenticode) sertifikası yapılandırılmadı; EXE kurulum paketi imzasız olarak derlendi.',
      currentVersion: this.appVersion,
      status: 'not_configured',
      message: 'Otomatik güncelleme altyapısı (electron-updater + GitHub Releases) hazır; yayın kaynağı/sertifika yapılandırıldığında etkinleşir.',
      lastCheckedAt: null,
      latestVersion: null
    };
  }

  init() {
    if (!this.isPackaged) {
      this.state.status = 'dev_mode';
      this.state.message = 'Geliştirme modunda otomatik güncelleme devre dışı (GitHub Releases yayını paketli sürümde çalışır).';
      return this.getStatus();
    }
    try {
      const { autoUpdater } = require('electron-updater');
      autoUpdater.autoDownload = false;
      autoUpdater.autoInstallOnAppQuit = false;
      this.autoUpdater = autoUpdater;
      // Do NOT create a fake update feed; only check if user explicitly requests check
      this.state.feedConfigured = Boolean(process.env.GALLUS_UPDATE_FEED_ENABLED === '1');
      this.state.status = this.state.feedConfigured ? 'ready' : 'awaiting_release_feed';
      this.state.message = this.state.feedConfigured
        ? 'Güncelleme kaynağı hazır.'
        : 'Web dağıtımı masaüstü uygulamasını otomatik güncellemez. Masaüstü sürümü için ayrı GitHub Release yayını gerekir.';
    } catch (err) {
      this.state.status = 'unavailable';
      this.state.message = 'electron-updater modülü başlatılamadı.';
    }
    return this.getStatus();
  }

  async checkForUpdates() {
    this.state.lastCheckedAt = new Date().toISOString();
    if (!this.autoUpdater || !this.state.feedConfigured) {
      return {
        ok: false,
        ...this.getStatus()
      };
    }
    try {
      const res = await this.autoUpdater.checkForUpdates();
      const ver = res && res.updateInfo ? res.updateInfo.version : null;
      this.state.latestVersion = ver;
      this.state.available = Boolean(ver && ver !== this.appVersion);
      this.state.status = this.state.available ? 'update_available' : 'up_to_date';
      this.state.message = this.state.available
        ? `Yeni masaüstü sürümü mevcut: v${ver}`
        : `Uygulama güncel (v${this.appVersion}).`;
      return { ok: true, ...this.getStatus() };
    } catch (err) {
      this.state.status = 'check_failed';
      this.state.message = `Güncelleme kontrolü yapılamadı: ${String((err && err.message) || err).slice(0, 160)}`;
      return { ok: false, ...this.getStatus() };
    }
  }

  getStatus() {
    return { ...this.state };
  }
}

module.exports = {
  UpdaterService
};
