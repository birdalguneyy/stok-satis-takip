'use strict';

const fs = require('fs');
const path = require('path');
const { session, shell } = require('electron');
const { renderPersonalizedTemplate, normalizePhone } = require('./firebase-crm-service');

const MODERN_CHROME_UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36';

const MIME_BY_EXT = {
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.png': 'image/png',
  '.webp': 'image/webp',
  '.gif': 'image/gif',
  '.mp4': 'video/mp4',
  '.m4v': 'video/mp4',
  '.mov': 'video/quicktime',
  '.webm': 'video/webm'
};

function toWhatsAppDigits(rawPhone) {
  const norm = normalizePhone(rawPhone);
  return String(norm || rawPhone || '').replace(/\D/g, '');
}

function detectMediaMime(filePath) {
  const ext = path.extname(String(filePath || '')).toLowerCase();
  return MIME_BY_EXT[ext] || 'application/octet-stream';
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

  async openSingleChat({ phone, message = '', mediaPath = '', autoSend = false }) {
    const digits = toWhatsAppDigits(phone);
    if (digits.length < 10) {
      return { ok: false, message: 'Geçerli bir WhatsApp telefon numarası bulunamadı!' };
    }
    const wc = await this._waitForAttachedWebContents(8000);
    if (!wc) {
      return { ok: false, message: 'WhatsApp Web bileşeni yüklenemedi.' };
    }

    const cleanMedia = String(mediaPath || '').trim();
    const hasMedia = Boolean(cleanMedia && fs.existsSync(cleanMedia));

    const url = `https://web.whatsapp.com/send?phone=${digits}&text=${encodeURIComponent(String(message || ''))}`;
    await wc.loadURL(url);

    if (hasMedia) {
      return this._waitForChatAttachMediaAndSend(wc, cleanMedia, String(message || ''), Boolean(autoSend), 32000);
    }

    if (!autoSend) {
      return { ok: true, status: 'opened', message: 'Sohbet ve mesaj WhatsApp Web ekranında hazırlandı.' };
    }

    return this._waitForChatAndClickSend(wc, 26000);
  }

  async _waitForChatReady(webContents, timeoutMs = 26000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (this.queueState.cancelled || this.queueState.skipCurrent) {
        return { ok: false, skipped: true, message: 'Atlandı / İptal edildi.' };
      }
      await new Promise((r) => setTimeout(r, 850));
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
            const mainEl = document.querySelector('#main footer');
            if (mainEl) return { state: 'ready' };
            return { state: 'loading' };
          })();
        `);
        if (probe && probe.state === 'qr_required') {
          return { ok: false, qrRequired: true, message: 'Lütfen önce WhatsApp Web sekmesinden QR kodu telefonunuzla okutunuz!' };
        }
        if (probe && probe.state === 'invalid_phone') {
          return { ok: false, invalidPhone: true, message: 'Bu numara WhatsApp kullanmıyor.' };
        }
        if (probe && probe.state === 'ready') {
          return { ok: true };
        }
      } catch (_) {}
    }
    return { ok: false, timeout: true, message: 'Sohbet ekranı yüklenemedi.' };
  }

  async _attachFileViaCdpOrDrop(webContents, mediaPath) {
    // Method 1: Click Attach (+) button to mount <input type="file"> and use Chromium CDP DOM.setFileInputFiles
    let cdpAttached = false;
    try {
      await webContents.executeJavaScript(`
        (() => {
          const attachSelectors = [
            'button[aria-label="Ekle"]',
            'button[aria-label="Attach"]',
            'div[title="Ekle"]',
            'div[title="Attach"]',
            'span[data-icon="plus-rounded"]',
            'span[data-icon="plus"]',
            'span[data-icon="clip"]'
          ];
          for (const sel of attachSelectors) {
            const el = document.querySelector('#main ' + sel) || document.querySelector(sel);
            if (el) {
              const btn = el.closest('button') || el.closest('[role="button"]') || el;
              btn.click();
              return true;
            }
          }
          return false;
        })();
      `);
      await new Promise((r) => setTimeout(r, 650));

      if (!webContents.debugger.isAttached()) {
        webContents.debugger.attach('1.3');
      }
      const doc = await webContents.debugger.sendCommand('DOM.getDocument', { depth: -1 });
      const qRes = await webContents.debugger.sendCommand('DOM.querySelectorAll', {
        nodeId: doc.root.nodeId,
        selector: 'input[type="file"]'
      });

      if (qRes && Array.isArray(qRes.nodeIds) && qRes.nodeIds.length > 0) {
        let chosenNodeId = qRes.nodeIds[0];
        for (const nid of qRes.nodeIds) {
          const attrsRes = await webContents.debugger.sendCommand('DOM.getAttributes', { nodeId: nid }).catch(() => null);
          const attrs = (attrsRes && attrsRes.attributes) || [];
          const acceptIdx = attrs.indexOf('accept');
          const acceptVal = acceptIdx >= 0 ? String(attrs[acceptIdx + 1] || '') : '';
          if (acceptVal.includes('video') || acceptVal.includes('image/*,video')) {
            chosenNodeId = nid;
            break;
          }
        }
        await webContents.debugger.sendCommand('DOM.setFileInputFiles', {
          nodeId: chosenNodeId,
          files: [mediaPath]
        });
        cdpAttached = true;
      }
    } catch (_) {
      cdpAttached = false;
    } finally {
      try {
        if (webContents.debugger.isAttached()) {
          webContents.debugger.detach();
        }
      } catch (_) {}
    }

    if (cdpAttached) return true;

    // Method 2 Fallback: Paste/Drop File object into #main composer (for files <= 35MB)
    const stat = fs.statSync(mediaPath);
    if (stat.size > 35 * 1024 * 1024) return false;
    const b64 = fs.readFileSync(mediaPath).toString('base64');
    const fileName = path.basename(mediaPath);
    const mimeType = detectMediaMime(mediaPath);

    return webContents.executeJavaScript(`
      (() => {
        try {
          const bin = atob(${JSON.stringify(b64)});
          const bytes = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          const file = new File([bytes], ${JSON.stringify(fileName)}, { type: ${JSON.stringify(mimeType)} });
          const dt = new DataTransfer();
          dt.items.add(file);

          const editor = document.querySelector('#main footer [contenteditable="true"]') || document.querySelector('#main');
          if (!editor) return false;
          editor.focus();
          const pasteEvt = new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt });
          editor.dispatchEvent(pasteEvt);
          return true;
        } catch (e) {
          return false;
        }
      })();
    `);
  }

  async _waitForChatAttachMediaAndSend(webContents, mediaPath, captionText, autoSend, timeoutMs = 32000) {
    const ready = await this._waitForChatReady(webContents, timeoutMs);
    if (!ready.ok) return ready;

    await new Promise((r) => setTimeout(r, 700));
    const attached = await this._attachFileViaCdpOrDrop(webContents, mediaPath);
    if (!attached) {
      return { ok: false, message: 'Görsel/video dosyası WhatsApp sohbetine eklenemedi.' };
    }

    const isVideo = /\.(mp4|mov|webm|m4v)$/i.test(mediaPath);
    // Wait for WhatsApp Media Preview Overlay to open and render thumbnail
    const previewStart = Date.now();
    let mediaSendReady = false;
    while (Date.now() - previewStart < 18000) {
      await new Promise((r) => setTimeout(r, 900));
      const check = await webContents.executeJavaScript(`
        (() => {
          // Media preview send button sits outside #main footer!
          const allSendIcons = Array.from(document.querySelectorAll('span[data-icon="send"], span[data-icon="wds-ic-send-filled"], div[aria-label="Gönder"], div[aria-label="Send"]'));
          const previewSend = allSendIcons.find((el) => !el.closest('#main footer'));
          if (!previewSend) return { ready: false };

          // Ensure caption is populated if WhatsApp didn't carry draft text into media caption input
          const captionTxt = ${JSON.stringify(String(captionText || '').trim())};
          if (captionTxt) {
            const editors = Array.from(document.querySelectorAll('[contenteditable="true"]')).filter((el) => !el.closest('#main footer') && !el.closest('#side'));
            if (editors.length > 0) {
              const capEl = editors[0];
              if (!(capEl.innerText || '').trim()) {
                capEl.focus();
                document.execCommand('insertText', false, captionTxt);
              }
            }
          }
          return { ready: true };
        })();
      `).catch(() => ({ ready: false }));

      if (check && check.ready) {
        mediaSendReady = true;
        break;
      }
    }

    if (!mediaSendReady) {
      return { ok: !autoSend, message: autoSend ? 'Medya önizleme ekranı zamanında açılmadı.' : 'Medya WhatsApp ekranına aktarıldı.' };
    }

    if (!autoSend) {
      return { ok: true, status: 'opened', message: 'Görsel/video ve mesaj WhatsApp Web ekranında hazırlandı.' };
    }

    // Extra settle time for video encoder / thumbnail before clicking send
    await new Promise((r) => setTimeout(r, isVideo ? 2200 : 1000));

    await webContents.executeJavaScript(`
      (() => {
        const allSendIcons = Array.from(document.querySelectorAll('span[data-icon="send"], span[data-icon="wds-ic-send-filled"], div[aria-label="Gönder"], div[aria-label="Send"]'));
        const previewSend = allSendIcons.find((el) => !el.closest('#main footer'));
        if (previewSend) {
          const clickable = previewSend.closest('[role="button"]') || previewSend.closest('button') || previewSend;
          clickable.click();
          return true;
        }
        return false;
      })();
    `);

    await new Promise((r) => setTimeout(r, isVideo ? 4200 : 2200));
    return { ok: true, status: 'sent', message: isVideo ? '🎬 Ürün videosu ve mesaj gönderildi.' : '🖼️ Ürün görseli ve mesaj gönderildi.' };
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

  async runBulkCampaign({ recipients = [], bodyTemplate = '', mediaPath = '', autoClickSend = true, delayMinSec = 8, delayMaxSec = 15 }) {
    if (this.queueState.running) {
      return { ok: false, message: 'Şu an devam eden bir WhatsApp kampanya kuyruğu var!' };
    }
    const validTargets = recipients.filter((r) => r && toWhatsAppDigits(r.phone).length >= 10);
    if (validTargets.length === 0) {
      return { ok: false, message: 'Seçili müşteriler arasında geçerli telefon numarası olan kimse bulunamadı!' };
    }
    if (!String(bodyTemplate || '').trim() && !mediaPath) {
      return { ok: false, message: 'Kampanya mesaj metni veya görsel/video seçmelisiniz!' };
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
        this._emitProgress('sending', `${cust.full_name} (${cust.phone}) gönderiliyor...`);

        const sendRes = await this.openSingleChat({
          phone: cust.phone,
          message: personalizedText,
          mediaPath,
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
