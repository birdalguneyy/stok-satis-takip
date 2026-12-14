'use strict';

/**
 * Digital Scale Adapter Interface (USB / RS232 Serial) for open kg mama sales.
 * Reports honest not_configured status when no physical scale is attached.
 */
class ScaleAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.connected = false;
    this.lastWeightKg = null;
    this.lastReadAt = null;
  }

  getStatus() {
    const port = String((this.settingsStore && this.settingsStore.get('scalePort')) || '').trim();
    return {
      id: 'digital_scale',
      label: 'Dijital Terazi (Açık Mama Kg)',
      interface: 'USB / RS232 Serial',
      configuredPort: port || null,
      baudRate: this.settingsStore ? this.settingsStore.get('scaleBaudRate', 9600) : 9600,
      connected: false,
      status: port ? 'disconnected' : 'not_configured',
      statusLabel: port ? 'Bağlı değil' : 'Yapılandırılmadı',
      lastWeightKg: this.lastWeightKg,
      lastReadAt: this.lastReadAt,
      unit: 'kg'
    };
  }
}

module.exports = { ScaleAdapter };
