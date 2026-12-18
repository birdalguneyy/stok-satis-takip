'use strict';

const { WebContentsView, shell } = require('electron');
const { renderPersonalizedTemplate, normalizePhone } = require('./firebase-crm-service');

// Modern desktop Chrome UA required by WhatsApp Web
const MODERN_CHROME_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36';

function toWhatsAppDigits(rawPhone) {
  const norm = normalizePhone(rawPhone);
  return String(norm || rawPhone || '').replace(/\D/g, '');
}

class WhatsAppWebController {
  constructor({ mainWindow, settingsVault, onProgress = () => {} }) {
    this.mainWindow = mainWindow;
    this.vault = settingsVault;
    this.onProgress = onProgress;
    this.view = null;
    this.visible = false;
    this.bounds = { x: 260, y: 76, width: 900, height: 640 };

    this.queueState = {
      running: false,
      paused: false,
      cancelled: false,
      skipCurrent: false,
      currentIndex: 0,
      total: 0,
      sentCount: 0,
      failedCount: 0,
      currentCustomer: '',
      statusText: 'Hazır'
    };
  }

  ensureView() {
    if (this.view && this.view.webContents && !this.view.webContents.isDestroyed()) {
      return this.view;
    }

    this.view = new WebContentsView({
      webPreferences: {
        partition: 'persist:gallus-whatsapp',
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        spellcheck: true
      }
    });

    this.view.webContents.setUserAgent(MODERN_CHROME_UA);

    // Prevent WhatsApp external links from hijacking the view
    this.view.webContents.setWindowOpenHandler(({ url }) => {
      try {
        const u = new URL(url);
        if (u.protocol === 'https:' || u.protocol === 'http:') {
          shell.openExternal(url).catch(() => {});
        }
      } catch (_) {}
      return { action: 'deny' };
    });

    this.view.webContents.loadURL('https://web.whatsapp.com/');
    return this.view;
  }

  setPanelVisible(visible, rect = null) {
    const view = this.ensureView();
    if (!this.mainWindow || this.mainWindow.isDestroyed()) return { ok: false };

    if (rect && typeof rect.x === 'number' && rect.width > 50 && rect.height > 50) {
      this.bounds = {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        width: Math.round(rect.width),
        height: Math.round(rect.height)
      };
    }

    if (visible) {
      if (!this.visible) {
        this.mainWindow.contentView.addChildView(view);
        this.visible = true;
      }
      view.setBounds(this.bounds);
    } else if (this.visible) {
      try {
        this.mainWindow.contentView.removeChildView(view);
      } catch (_) {}
      this.visible = false;
    }

    return { ok: true, visible: this.visible, bounds: this.bounds };
  }

  updateBounds(rect) {
    if (!rect || rect.width <= 40 || rect.height <= 40) return;
    this.bounds = {
      x: Math.round(rect.x),
      y: Math.round(rect.y),
      width: Math.round(rect.width),
      height: Math.round(rect.height)
    };
    if (this.visible && this.view) {
      this.view.setBounds(this.bounds);
    }
  }

  async reloadWhatsApp() {
    const view = this.ensureView();
    await view.webContents.loadURL('https://web.whatsapp.com/');
    return { ok: true };
  }

  async logoutWhatsAppSession() {
    const view = this.ensureView();
    await view.webContents.session.clearStorageData();
    await view.webContents.loadURL('https://web.whatsapp.com/');
    return { ok: true, message: 'WhatsApp Web oturumu sıfırlandı. Yeni QR kodu okutabilirsiniz.' };
  }

  async openSingleChat({ phone, message, autoSend = false }) {
    const digits = toWhatsAppDigits(phone);
    if (digits.length < 10) {
      return { ok: false, message: 'Geçerli bir WhatsApp telefon numarası bulunamadı!' };
    }
    const view = this.ensureView();
    const url = `https://web.whatsapp.com/send?phone=${digits}&text=${encodeURIComponent(String(message || ''))}`;
    await view.webContents.loadURL(url);

    if (!autoSend) {
      return { ok: true, status: 'opened', message: 'Sohbet ve mesaj WhatsApp Web ekranında hazırlandı.' };
    }

    const res = await this._waitForChatAndClickSend(view.webContents, 26000);
    return res;
  }

  async _waitForChatAndClickSend(webContents, timeoutMs = 26000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (this.queueState.cancelled || this.queueState.skipCurrent) {
        return { ok: false, skipped: true, message: 'Atlandı / İptal edildi.' };
      }
      await new Promise((r) => setTimeout(r, 900));
      if (webContents.isDestroyed()) {
        return { ok: false, message: 'WhatsApp ekranı kapatıldı.' };
      }

      try {
        const probe = await webContents.executeJavaScript(`
          (() => {
            const bodyText = (document.body && document.body.innerText) || '';
            // QR login detection
            if (document.querySelector('canvas[aria-label*="Scan"], canvas[aria-label*="tara"], [data-testid="qrcode"]')) {
              return { state: 'qr_required' };
            }
            // Invalid phone modal detection
            const dialogEl = document.querySelector('[role="dialog"], [data-animate-modal-popup="true"]');
            if (dialogEl) {
              const dTxt = (dialogEl.innerText || '').toLowerCase();
              if (
                dTxt.includes('invalid') ||
                dTxt.includes('geçersiz') ||
                dTxt.includes('kullanılmıyor') ||
                dTxt.includes('whatsapp üzerinde değil') ||
                dTxt.includes('url yoluyla paylaşılan telefon')
              ) {
                const okBtn = dialogEl.querySelector('button');
                if (okBtn) okBtn.click();
                return { state: 'invalid_phone' };
              }
            }
            // Send button detection across WhatsApp Web versions
            const sendSelectors = [
              'button[aria-label="Gönder"]',
              'button[aria-label="Send"]',
              'button[data-tab="11"]',
              'span[data-icon="send"]',
              'span[data-icon="wds-ic-send-filled"]'
            ];
            for (const sel of sendSelectors) {
              const el = document.querySelector(sel);
              if (el) {
                const btn = el.tagName === 'BUTTON' ? el : (el.closest('button') || el);
                btn.click();
                return { state: 'sent_clicked' };
              }
            }
            return { state: 'loading' };
          })();
        `);

        if (probe && probe.state === 'qr_required') {
          return { ok: false, qrRequired: true, message: 'Lütfen önce WhatsApp Web sekmesinden QR kodu telefonunuzla okutunuz!' };
        }
        if (probe && probe.state === 'invalid_phone') {
          return { ok: false, invalidPhone: true, message: 'Bu numara WhatsApp kullanmıyor.' };
        }
        if (probe && probe.state === 'sent_clicked') {
          // Give WhatsApp Web 1.2s to dispatch the message bubble before navigating away
          await new Promise((r) => setTimeout(r, 1200));
          return { ok: true, status: 'sent', message: 'Mesaj gönderildi.' };
        }
      } catch (_) {
        // Page may still be navigating; keep polling until timeout
      }
    }

    return { ok: false, timeout: true, message: 'Sohbet yükleme süresi aşıldı (internet hızını veya WhatsApp oturumunu kontrol edin).' };
  }

  pauseQueue() {
    this.queueState.paused = true;
    this._emitProgress('paused', 'Duraklatıldı');
    return { ok: true, state: this.queueState };
  }

  resumeQueue() {
    this.queueState.paused = false;
    this._emitProgress('running', 'Devam ediyor...');
    return { ok: true, state: this.queueState };
  }

  skipCurrentInQueue() {
    this.queueState.skipCurrent = true;
    return { ok: true };
  }

  cancelQueue() {
    this.queueState.cancelled = true;
    this.queueState.paused = false;
    return { ok: true };
  }

  _emitProgress(stateName, statusText, extra = {}) {
    this.queueState.statusText = statusText;
    this.onProgress({
      channel: 'whatsapp',
      state: stateName,
      ...this.queueState,
      ...extra
    });
  }

  async runBulkCampaign({ recipients = [], bodyTemplate = '', autoClickSend = true, delayMinSec = 8, delayMaxSec = 15 }) {
    if (this.queueState.running) {
      return { ok: false, message: 'Şu an devam eden bir WhatsApp kampanya kuyruğu var!' };
    }
    const validTargets = recipients.filter((r) => r && toWhatsAppDigits(r.phone).length >= 10);
    if (validTargets.length === 0) {
      return { ok: false, message: 'Seçili müşteriler arasında geçerli telefon numarası olan kimse bulunamadı!' };
    }
    if (!String(bodyTemplate || '').trim()) {
      return { ok: false, message: 'Kampanya mesaj metni boş olamaz!' };
    }

    const view = this.ensureView();
    const minS = Math.max(4, Number(delayMinSec) || 8);
    const maxS = Math.max(minS, Number(delayMaxSec) || 15);

    this.queueState = {
      running: true,
      paused: false,
      cancelled: false,
      skipCurrent: false,
      currentIndex: 0,
      total: validTargets.length,
      sentCount: 0,
      failedCount: 0,
      currentCustomer: '',
      statusText: 'Kampanya başlatılıyor...'
    };

    const results = [];

    try {
      for (let i = 0; i < validTargets.length; i += 1) {
        if (this.queueState.cancelled) break;

        while (this.queueState.paused && !this.queueState.cancelled) {
          await new Promise((r) => setTimeout(r, 500));
        }
        if (this.queueState.cancelled) break;

        this.queueState.skipCurrent = false;
        this.queueState.currentIndex = i + 1;
        const cust = validTargets[i];
        this.queueState.currentCustomer = cust.full_name;

        const personalizedText = renderPersonalizedTemplate(bodyTemplate, cust);
        this._emitProgress('sending', `${cust.full_name} (${cust.phone}) mesajı gönderiliyor...`);

        const sendRes = await this.openSingleChat({
          phone: cust.phone,
          message: personalizedText,
          autoSend: Boolean(autoClickSend)
        });

        if (sendRes.qrRequired) {
          this.queueState.cancelled = true;
          this._emitProgress('qr_required', sendRes.message);
          return { ok: false, qrRequired: true, message: sendRes.message };
        }

        if (sendRes.ok) {
          this.queueState.sentCount += 1;
          results.push({ customer: cust.full_name, phone: cust.phone, ok: true });
        } else {
          this.queueState.failedCount += 1;
          results.push({ customer: cust.full_name, phone: cust.phone, ok: false, reason: sendRes.message });
        }

        // Wait safe anti-spam interval before next customer
        if (i < validTargets.length - 1 && !this.queueState.cancelled) {
          const waitSec = Math.floor(minS + Math.random() * (maxS - minS + 1));
          for (let rem = waitSec; rem > 0; rem -= 1) {
            if (this.queueState.cancelled || this.queueState.skipCurrent) break;
            while (this.queueState.paused && !this.queueState.cancelled) {
              await new Promise((r) => setTimeout(r, 500));
            }
            this._emitProgress('waiting', `Güvenli gönderim aralığı: Sıradaki mesaj için ${rem} sn bekleniyor...`);
            await new Promise((r) => setTimeout(r, 1000));
          }
        }
      }
    } finally {
      const wasCancelled = this.queueState.cancelled;
      this.queueState.running = false;
      this._emitProgress(
        wasCancelled ? 'cancelled' : 'completed',
        wasCancelled
          ? `Kampanya durduruldu (${this.queueState.sentCount} gönderildi).`
          : `✅ Tamamlandı: ${this.queueState.sentCount} mesaj gönderildi${this.queueState.failedCount ? `, ${this.queueState.failedCount} başarısız` : ''}.`
      );
    }

    return {
      ok: true,
      sentCount: this.queueState.sentCount,
      failedCount: this.queueState.failedCount,
      total: validTargets.length,
      results,
      message: `💬 WhatsApp kampanyası tamamlandı: ${this.queueState.sentCount} gönderildi${this.queueState.failedCount ? `, ${this.queueState.failedCount} atlandı/hatalı` : ''}.`
    };
  }
}

module.exports = { WhatsAppWebController, toWhatsAppDigits };
