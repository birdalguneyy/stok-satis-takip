'use strict';

/**
 * Tapo C200 Camera Adapter Interface (RTSP / ONVIF / FFmpeg local ring buffer).
 * SECURITY RULES (Section 12 & 17):
 * - NEVER embed camera usernames/passwords in source code.
 * - Store credentials strictly in OS-encrypted safeStorage vault.
 * - NEVER expose RTSP stream directly to the public internet.
 * - NEVER upload video files into Firestore documents.
 */
class CameraAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.connected = false;
  }

  saveCredentials({ host, rtspPort = 554, username, password, streamPath = '/stream1' }) {
    if (!this.settingsStore) return { ok: false, message: 'Ayar deposu hazır değil.' };
    const cleanHost = String(host || '').trim();
    if (cleanHost && !/^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.|127\.0\.0\.1|localhost|[a-z0-9.-]+\.local)/i.test(cleanHost)) {
      return { ok: false, message: 'Güvenlik politikası: Kamera RTSP adresi yalnızca yerel ağ (LAN) adresi olabilir.' };
    }
    this.settingsStore.update({ cameraHost: cleanHost });
    this.settingsStore.setSecret('tapo_camera_credentials', JSON.stringify({
      host: cleanHost,
      rtspPort: Number(rtspPort || 554),
      username: String(username || '').trim(),
      password: String(password || ''),
      streamPath: String(streamPath || '/stream1')
    }));
    return { ok: true, message: 'Kamera erişim bilgileri işletim sistemi güvenli kasasına (DPAPI) şifrelenerek kaydedildi.' };
  }

  clearCredentials() {
    if (this.settingsStore) {
      this.settingsStore.deleteSecret('tapo_camera_credentials');
      this.settingsStore.update({ cameraHost: '' });
    }
    return { ok: true };
  }

  getStatus() {
    const host = String((this.settingsStore && this.settingsStore.get('cameraHost')) || '').trim();
    const hasCreds = Boolean(this.settingsStore && this.settingsStore.hasSecret('tapo_camera_credentials'));
    return {
      id: 'tapo_c200_camera',
      label: (this.settingsStore && this.settingsStore.get('cameraName')) || 'Tapo C200 Kamera',
      protocols: ['RTSP (LAN)', 'ONVIF', 'FFmpeg Yerel Tampon'],
      configuredHost: host || null,
      credentialsStoredSecurely: hasCreds,
      connected: false,
      status: host ? 'disconnected' : 'not_configured',
      statusLabel: host ? 'Bağlı değil (yerel kayıt servisi pasif)' : 'Yapılandırılmadı',
      clockSyncRequired: true,
      localTimeIso: new Date().toISOString(),
      internetExposureBlocked: true
    };
  }
}

module.exports = { CameraAdapter };
