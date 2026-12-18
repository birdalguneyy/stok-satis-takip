'use strict';

const { session, shell } = require('electron');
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
    this.waContents = null;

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

    this._configurePartitionSession();
  }

  _configurePartitionSession() {
    try {
      const waSession = session.fromPartition('persist:gallus-whatsapp');
      waSession.setUserAgent(MODERN_CHROME_UA);
      // Clean Electron token from Client Hints so WhatsApp Web always treats it as standard Chrome
      waSession.webRequest.onBeforeSendHeaders((details, callback) => {
        const headers = { ...details.requestHeaders };
        headers['User-Agent'] = MODERN_CHROME_UA;
        headers['Sec-CH-UA'] = '"Chromium";v="134", "Google Chrome";v="134", "Not:A-Brand";v="24"';
        headers['Sec-CH-UA-Mobile'] = '?0';
        headers['Sec-CH-UA-Platform'] = '"Windows"';
        callback({ requestHeaders: headers });
      });
    } catch (_) {}
  }

  attachWebContents(contents) {
    if (!contents || contents.isDestroyed()) return;
    this.waContents = contents;
    contents.setUserAgent(MODERN_CHROME_UA);
    contents.setWindowOpenHandler(({ url }) => {
      try {
        const u = new URL(url);
        if (u.protocol === 'https:' || u.protocol === 'http:') {
          shell.openExternal(url).catch(() => {});
        }
      } catch (_) {}
      return { action: 'deny' };
    });
  }

  async _waitForAttachedWebContents(timeoutMs = 8000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (this.waContents && !this.waContents.isDestroyed()) {
        return this.waContents;
      }
      await new Promise((r) => setTimeout(r, 200));
    }
    return null;
  }

  setPanelVisible() {
    return { ok: true };
  }

  updateBounds() {
    return { ok: true };
  }

  async reloadWhatsApp() {
    const wc = await this._waitForAttachedWebContents(4000);
    if (!wc) return { ok: false, message: 'WhatsApp ekranı henüz hazır değil.' };
    await wc.loadURL('https://web.whatsapp.com/');
    return { ok: true };
  }

  async logoutWhatsAppSession() {
    const waSession = session.fromPartition('persist:gallus-whatsapp');
    await waSession.clearStorageData();
    const wc = await this._waitForAttachedWebContents(4000);
    if (wc) {
      await wc.loadURL('https://web.whatsapp.com/');
    }
    return { ok: true, message: 'WhatsApp Web oturumu sıfırlandı. Yeni QR kodu okutabilirsiniz.' };
  }

  async openSingleChat({ phone, message, autoSend = false }) {
    const digits = toWhatsAppDigits(phone);
    if (digits.length < 10) {
      return { ok: false, message: 'Geçerli bir WhatsApp telefon numarası bulunamadı!' };
    }
    const wc = await this._waitForAttachedWebContents(8000);
    if (!wc) {
      return { ok: false, message: 'WhatsApp Web bileşeni yüklenemedi.' };
    }
    const url = `https://web.whatsapp.com/send?phone=${digits}&text=${encodeURIComponent(String(message || ''))}`;
    await wc.loadURL(url);

    if (!autoSend) {
      return { ok: true, status: 'opened', message: 'Sohbet ve mesaj WhatsApp Web ekranında hazırlandı.' };
    }

    return this._waitForChatAndClickSend(wc, 26000);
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
            if (document.querySelector('canvas[aria-label*="Scan"], canvas[aria-label*="tara"], [data-testid="qrcode"]')) {
              return { state: 'qr_required' };
            }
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
          await new Promise((r) => setTimeout(r, 1200));
          return { ok: true, status: 'sent', message: 'Mesaj gönderildi.' };
        }
      } catch (_) {}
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

module.exports = { WhatsAppWebController, toWhatsAppDigits, MODERN_CHROME_UA };
