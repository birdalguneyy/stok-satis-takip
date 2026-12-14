'use strict';

/**
 * USB / Wireless HID Keyboard-Wedge Barcode Scanner Adapter.
 * Separates POS sales scan mode vs blind stock-count scan mode cleanly.
 */
class BarcodeAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.mode = (options.settingsStore && options.settingsStore.get('barcodeMode', 'sales')) || 'sales';
    this.lastScan = null;
  }

  setMode(mode) {
    if (mode !== 'sales' && mode !== 'stock_count') return this.getStatus();
    this.mode = mode;
    if (this.settingsStore) this.settingsStore.update({ barcodeMode: mode });
    return this.getStatus();
  }

  recordScan(barcode) {
    this.lastScan = {
      barcode: String(barcode || '').trim(),
      mode: this.mode,
      scannedAt: new Date().toISOString()
    };
    return this.lastScan;
  }

  getStatus() {
    return {
      id: 'barcode_scanner',
      label: 'USB / Kablosuz Barkod Okuyucu',
      interface: 'HID Keyboard Wedge',
      mode: this.mode,
      modeLabel: this.mode === 'stock_count' ? 'Stok Sayım Modu' : 'Hızlı Satış Modu',
      minLength: this.settingsStore ? this.settingsStore.get('barcodeMinLength', 4) : 4,
      maxInterKeyMs: this.settingsStore ? this.settingsStore.get('barcodeMaxInterKeyMs', 55) : 55,
      status: 'ready_hid',
      statusLabel: 'HID Klavye Modu Hazır',
      lastScan: this.lastScan
    };
  }
}

module.exports = { BarcodeAdapter };
