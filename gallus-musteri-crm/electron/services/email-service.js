'use strict';

const fs = require('fs');
const path = require('path');
const nodemailer = require('nodemailer');
const { renderPersonalizedTemplate } = require('./firebase-crm-service');

const IMAGE_EXTS = new Set(['.jpg', '.jpeg', '.png', '.webp', '.gif']);

function escapeHtml(str) {
  return String(str || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function buildBrandedHtmlEmail(subject, plainBody, senderName = 'Gallus Mama', inlineImageCid = '') {
  const paragraphs = String(plainBody || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .map((line) => (line ? `<p style="margin:0 0 12px; line-height:1.6; color:#1e293b; font-size:15px;">${escapeHtml(line)}</p>` : '<div style="height:8px;"></div>'))
    .join('');

  const mediaBlock = inlineImageCid
    ? `<div style="margin:16px 0 8px; text-align:center;">
         <img src="cid:${escapeHtml(inlineImageCid)}" alt="Ürün Görseli" style="max-width:100%; border-radius:12px; border:1px solid #e2e8f0;">
       </div>`
    : '';

  return `<!DOCTYPE html>
<html lang="tr">
<head><meta charset="utf-8"><title>${escapeHtml(subject)}</title></head>
<body style="margin:0; padding:24px; background-color:#f1f5f9; font-family:'Segoe UI', Tahoma, Arial, sans-serif;">
  <div style="max-width:580px; margin:0 auto; background:#ffffff; border-radius:14px; overflow:hidden; border:1px solid #e2e8f0;">
    <div style="background:linear-gradient(135deg,#0f172a,#1e3a8a); padding:20px 24px; color:#ffffff;">
      <h1 style="margin:0; font-size:20px; font-weight:800;">🐾 ${escapeHtml(senderName)}</h1>
      <div style="font-size:13px; opacity:0.85; margin-top:4px;">Size Özel Bilgilendirme ve Kampanya</div>
    </div>
    <div style="padding:24px;">
      ${paragraphs}
      ${mediaBlock}
    </div>
    <div style="padding:14px 24px; background:#f8fafc; border-top:1px solid #e2e8f0; font-size:12px; color:#64748b;">
      Bu e-posta ${escapeHtml(senderName)} müşteri bilgilendirme sistemi üzerinden gönderilmiştir.
    </div>
  </div>
</body>
</html>`;
}

class EmailCampaignService {
  constructor(settingsVault, onProgress = () => {}) {
    this.vault = settingsVault;
    this.onProgress = onProgress;
    this.running = false;
    this.cancelled = false;
  }

  _createTransporter() {
    const smtp = this.vault.data.smtp || {};
    const pass = this.vault.getSecret('smtpPassword');
    if (!smtp.host || !smtp.user || !pass) {
      throw new Error('E-posta göndermek için Ayarlar sekmesinden SMTP sunucu, e-posta adresi ve uygulama şifresini kaydediniz.');
    }
    return nodemailer.createTransport({
      host: smtp.host,
      port: Number(smtp.port || 465),
      secure: Boolean(smtp.secure),
      auth: {
        user: smtp.user,
        pass
      }
    });
  }

  async sendTestEmail(targetEmail) {
    const transporter = this._createTransporter();
    const smtp = this.vault.data.smtp || {};
    const to = String(targetEmail || smtp.user).trim();
    if (!to) throw new Error('Test alıcı e-posta adresi giriniz.');

    await transporter.verify();
    const subject = 'Gallus Mama CRM — SMTP Test E-postası';
    const body = 'Tebrikler! Gallus Mama Müşteri & Kampanya uygulamanızın e-posta gönderim ayarları başarıyla doğrulandı.';
    await transporter.sendMail({
      from: `"${smtp.senderName || 'Gallus Mama'}" <${smtp.user}>`,
      to,
      replyTo: smtp.replyTo || smtp.user,
      subject,
      text: body,
      html: buildBrandedHtmlEmail(subject, body, smtp.senderName)
    });
    return { ok: true, message: `✅ Test e-postası '${to}' adresine başarıyla gönderildi!` };
  }

  cancelActiveQueue() {
    this.cancelled = true;
    return { ok: true };
  }

  async sendBulkCampaign({ recipients = [], subjectTemplate = '', bodyTemplate = '', mediaPath = '', delayMs = 1200 }) {
    if (this.running) {
      return { ok: false, message: 'Şu an devam eden bir e-posta gönderimi var.' };
    }
    const validTargets = recipients.filter((r) => r && r.email && /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(String(r.email).trim()));
    if (validTargets.length === 0) {
      return { ok: false, message: 'Seçili müşteriler arasında geçerli e-posta adresi olan kimse bulunamadı!' };
    }
    if (!String(subjectTemplate || '').trim() || (!String(bodyTemplate || '').trim() && !mediaPath)) {
      return { ok: false, message: 'E-posta konusu ve mesaj metni (veya medya dosyası) boş olamaz!' };
    }

    const cleanMediaPath = String(mediaPath || '').trim();
    let attachments = [];
    let inlineCid = '';
    if (cleanMediaPath && fs.existsSync(cleanMediaPath)) {
      const ext = path.extname(cleanMediaPath).toLowerCase();
      const filename = path.basename(cleanMediaPath);
      if (IMAGE_EXTS.has(ext)) {
        inlineCid = 'gallus_product_media';
        attachments = [{ filename, path: cleanMediaPath, cid: inlineCid }];
      } else {
        attachments = [{ filename, path: cleanMediaPath }];
      }
    }

    let transporter;
    try {
      transporter = this._createTransporter();
    } catch (err) {
      return { ok: false, message: err.message };
    }

    const smtp = this.vault.data.smtp || {};
    this.running = true;
    this.cancelled = false;

    let sentCount = 0;
    let failedCount = 0;
    const results = [];

    try {
      for (let i = 0; i < validTargets.length; i += 1) {
        if (this.cancelled) break;
        const cust = validTargets[i];
        const personalizedSubject = renderPersonalizedTemplate(subjectTemplate, cust);
        const personalizedBody = renderPersonalizedTemplate(bodyTemplate, cust);

        this.onProgress({
          channel: 'email',
          state: 'sending',
          currentIndex: i + 1,
          total: validTargets.length,
          customerName: cust.full_name,
          targetAddress: cust.email,
          sentCount,
          failedCount
        });

        try {
          await transporter.sendMail({
            from: `"${smtp.senderName || 'Gallus Mama'}" <${smtp.user}>`,
            to: String(cust.email).trim(),
            replyTo: smtp.replyTo || smtp.user,
            subject: personalizedSubject,
            text: personalizedBody,
            html: buildBrandedHtmlEmail(personalizedSubject, personalizedBody, smtp.senderName, inlineCid),
            attachments
          });
          sentCount += 1;
          results.push({ customer: cust.full_name, email: cust.email, ok: true });
        } catch (sendErr) {
          failedCount += 1;
          results.push({ customer: cust.full_name, email: cust.email, ok: false, error: sendErr.message });
        }

        if (i < validTargets.length - 1 && !this.cancelled) {
          await new Promise((r) => setTimeout(r, Math.max(300, delayMs)));
        }
      }
    } finally {
      this.running = false;
      this.onProgress({
        channel: 'email',
        state: this.cancelled ? 'cancelled' : 'completed',
        currentIndex: validTargets.length,
        total: validTargets.length,
        sentCount,
        failedCount
      });
    }

    return {
      ok: true,
      sentCount,
      failedCount,
      total: validTargets.length,
      cancelled: this.cancelled,
      results,
      message: `📧 E-posta kampanyası tamamlandı: ${sentCount} başarılı${failedCount > 0 ? `, ${failedCount} hatalı` : ''}.`
    };
  }
}

module.exports = { EmailCampaignService, buildBrandedHtmlEmail };
