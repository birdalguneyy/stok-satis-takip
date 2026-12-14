'use strict';

/**
 * 80mm Thermal Receipt Printer Adapter (ESC/POS + Windows Print Spooler).
 * IMPORTANT: Thermal slips are informational sales receipts, NOT legal fiscal/e-Arşiv receipts.
 */
class PrinterAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.getMainWindow = options.getMainWindow;
    this.lastError = null;
    this.lastPrintedAt = null;
  }

  async listPrinters() {
    const win = this.getMainWindow && this.getMainWindow();
    if (!win || win.isDestroyed() || !win.webContents || typeof win.webContents.getPrintersAsync !== 'function') {
      return [];
    }
    try {
      const printers = await win.webContents.getPrintersAsync();
      return (printers || []).map((p) => ({
        name: p.name,
        displayName: p.displayName || p.name,
        isDefault: Boolean(p.isDefault),
        status: p.status
      }));
    } catch (err) {
      this.lastError = String((err && err.message) || err);
      return [];
    }
  }

  async getStatus() {
    const configured = String(this.settingsStore.get('printerName') || '').trim();
    const printers = await this.listPrinters();
    const matched = configured ? printers.find((p) => p.name === configured) : printers.find((p) => p.isDefault);
    return {
      id: 'thermal_printer',
      label: '80 mm Termal Fiş Yazıcısı',
      protocol: 'ESC/POS / Windows Spooler',
      paperWidthMm: this.settingsStore.get('printerPaperWidthMm', 80),
      configuredName: configured || null,
      detectedCount: printers.length,
      status: matched ? 'ready' : (configured ? 'disconnected' : 'not_configured'),
      statusLabel: matched ? `Hazır (${matched.displayName})` : (configured ? 'Bağlı değil' : 'Yapılandırılmadı'),
      autoPrint: Boolean(this.settingsStore.get('autoPrintReceipt', false)),
      lastPrintedAt: this.lastPrintedAt,
      lastError: this.lastError,
      legalDisclaimer: 'Termal fiş çıktısı bilgi fişidir; yasal mali fiş veya e-Arşiv fatura yerine geçmez.'
    };
  }

  async printCurrentPage(options = {}) {
    const win = this.getMainWindow && this.getMainWindow();
    if (!win || win.isDestroyed()) {
      return { ok: false, message: 'Yazdırma penceresi hazır değil.' };
    }
    const configured = String(options.printerName || this.settingsStore.get('printerName') || '').trim();
    return new Promise((resolve) => {
      try {
        win.webContents.print(
          {
            silent: Boolean(options.silent),
            printBackground: true,
            deviceName: configured || undefined,
            margins: { marginType: 'none' }
          },
          (success, failureReason) => {
            if (success) {
              this.lastPrintedAt = new Date().toISOString();
              this.lastError = null;
              resolve({ ok: true, message: 'Bilgi fişi yazıcıya gönderildi.' });
            } else {
              this.lastError = failureReason || 'Yazdırma iptal edildi veya başarısız oldu.';
              resolve({ ok: false, message: this.lastError });
            }
          }
        );
      } catch (err) {
        this.lastError = String((err && err.message) || err);
        resolve({ ok: false, message: this.lastError });
      }
    });
  }
}

module.exports = { PrinterAdapter };
