'use strict';

const fs = require('fs');
const path = require('path');

const DEFAULT_TEMPLATES = [
  {
    id: 'tpl_kampanya_genel',
    name: '🎉 Genel İndirim Kampanyası',
    subject: 'Gallus Mama - Size Özel İndirim Fırsatı!',
    body: 'Merhaba {hitap}, Gallus Mama\'da bu haftaya özel mama ve yem ürünlerimizde indirim başladı! Özellikle {favori_urun} alışverişlerinizde geçerli fırsatlarımız için mağazamıza bekleriz. 🐾🐔'
  },
  {
    id: 'tpl_mama_hatirlatma',
    name: '🐾 Mama / Yem Yenileme Hatırlatması',
    subject: 'Gallus Mama - Stoklarınız Azalmış Olabilir',
    body: 'Merhaba {hitap}, en son aldığınız {son_urun} tükenmek üzere olabilir. Taze stoklarımız mağazamıza geldi, sipariş veya bilgi için bu mesaja yanıt verebilirsiniz. İyi günler dileriz!'
  },
  {
    id: 'tpl_yeni_urun',
    name: '🥚 Taze Çiftlik Yumurtası & Yeni Ürün',
    subject: 'Gallus Mama - Günlük Taze Çiftlik Ürünlerimiz Geldi',
    body: 'Merhaba {hitap}, günlük taze çiftlik yumurtalarımız ve yeni sezon yem/mama çeşitlerimiz mağazamıza ulaşmıştır. Sizin için ayırmamızı isterseniz bize yazabilirsiniz!'
  }
];

class SettingsVault {
  constructor(userDataDir, safeStorageRef = null) {
    this.userDataDir = userDataDir;
    this.safeStorage = safeStorageRef;
    this.filePath = path.join(userDataDir, 'gallus-crm-settings.json');
    this.data = this._load();
  }

  _defaults() {
    return {
      // 0 = Auto-detect active store (e.g., GALLUS2 user_id=6 with active POS sales)
      tenantUserId: 0,
      tenantManuallyChosen: false,
      firebaseCredPath: '',
      whatsappDelayMinSec: 8,
      whatsappDelayMaxSec: 15,
      whatsappAutoClickSend: true,
      smtp: {
        host: 'smtp.gmail.com',
        port: 465,
        secure: true,
        user: '',
        senderName: 'Gallus Mama',
        replyTo: ''
      },
      secrets: {},
      templates: DEFAULT_TEMPLATES
    };
  }

  _load() {
    const def = this._defaults();
    try {
      if (fs.existsSync(this.filePath)) {
        const parsed = JSON.parse(fs.readFileSync(this.filePath, 'utf8'));
        // Migrate old default tenantUserId=1 from v1.0.0/1.0.1 to auto-detect (0) unless explicitly chosen
        if (parsed.tenantUserId === 1 && !parsed.tenantManuallyChosen) {
          parsed.tenantUserId = 0;
        }
        return {
          ...def,
          ...parsed,
          smtp: { ...def.smtp, ...(parsed.smtp || {}) },
          secrets: { ...(parsed.secrets || {}) },
          templates: Array.isArray(parsed.templates) && parsed.templates.length > 0
            ? parsed.templates
            : def.templates
        };
      }
    } catch (_) {}
    return def;
  }

  save() {
    fs.mkdirSync(path.dirname(this.filePath), { recursive: true });
    const tmp = `${this.filePath}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(this.data, null, 2), 'utf8');
    fs.renameSync(tmp, this.filePath);
  }

  getPublicSettings() {
    const { secrets, ...rest } = this.data;
    return {
      ...rest,
      hasSmtpPassword: Boolean(this.getSecret('smtpPassword')),
      resolvedFirebaseCredPath: this.resolveFirebaseCredPath()
    };
  }

  updateSettings(patch = {}) {
    if (patch.tenantUserId !== undefined) {
      const val = Number(patch.tenantUserId) || 0;
      this.data.tenantUserId = val >= 0 ? val : 0;
      this.data.tenantManuallyChosen = val > 0;
    }
    if (typeof patch.firebaseCredPath === 'string') {
      this.data.firebaseCredPath = patch.firebaseCredPath.trim();
    }
    if (patch.whatsappDelayMinSec != null) {
      this.data.whatsappDelayMinSec = Math.max(4, Math.min(120, Number(patch.whatsappDelayMinSec) || 8));
    }
    if (patch.whatsappDelayMaxSec != null) {
      this.data.whatsappDelayMaxSec = Math.max(this.data.whatsappDelayMinSec, Math.min(180, Number(patch.whatsappDelayMaxSec) || 15));
    }
    if (typeof patch.whatsappAutoClickSend === 'boolean') {
      this.data.whatsappAutoClickSend = patch.whatsappAutoClickSend;
    }
    if (patch.smtp && typeof patch.smtp === 'object') {
      this.data.smtp = {
        ...this.data.smtp,
        host: String(patch.smtp.host ?? this.data.smtp.host).trim(),
        port: Number(patch.smtp.port || this.data.smtp.port || 465),
        secure: patch.smtp.secure !== undefined ? Boolean(patch.smtp.secure) : Boolean(this.data.smtp.secure),
        user: String(patch.smtp.user ?? this.data.smtp.user).trim(),
        senderName: String(patch.smtp.senderName ?? this.data.smtp.senderName).trim() || 'Gallus Mama',
        replyTo: String(patch.smtp.replyTo ?? this.data.smtp.replyTo).trim()
      };
      if (typeof patch.smtp.password === 'string' && patch.smtp.password.trim() !== '') {
        this.setSecret('smtpPassword', patch.smtp.password.trim());
      }
    }
    if (Array.isArray(patch.templates)) {
      this.data.templates = patch.templates;
    }
    this.save();
    return this.getPublicSettings();
  }

  setSecret(key, plainText) {
    if (!plainText) {
      delete this.data.secrets[key];
      this.save();
      return;
    }
    if (this.safeStorage && typeof this.safeStorage.isEncryptionAvailable === 'function' && this.safeStorage.isEncryptionAvailable()) {
      const enc = this.safeStorage.encryptString(String(plainText));
      this.data.secrets[key] = `enc:${enc.toString('base64')}`;
    } else {
      this.data.secrets[key] = `b64:${Buffer.from(String(plainText), 'utf8').toString('base64')}`;
    }
    this.save();
  }

  getSecret(key) {
    const raw = this.data.secrets && this.data.secrets[key];
    if (!raw) return '';
    try {
      if (raw.startsWith('enc:') && this.safeStorage && this.safeStorage.isEncryptionAvailable()) {
        return this.safeStorage.decryptString(Buffer.from(raw.slice(4), 'base64'));
      }
      if (raw.startsWith('b64:')) {
        return Buffer.from(raw.slice(4), 'base64').toString('utf8');
      }
    } catch (_) {}
    return '';
  }

  resolveFirebaseCredPath() {
    const home = process.env.USERPROFILE || process.env.HOME || '';
    const portableDir = process.env.PORTABLE_EXECUTABLE_DIR || '';
    const candidates = [
      this.data.firebaseCredPath,
      process.env.GOOGLE_APPLICATION_CREDENTIALS || '',
      portableDir ? path.join(portableDir, 'firebase_credentials.json') : '',
      path.join(this.userDataDir, 'firebase_credentials.json'),
      path.resolve(__dirname, '..', '..', 'firebase_credentials.json'),
      path.join(home, 'Projects', 'stok-satis-takip', 'firebase_credentials.json'),
      path.join(home, 'OneDrive', 'Masaüstü', 'gallus mama', 'firebase_credentials.json'),
      path.join(home, 'Desktop', 'gallus mama', 'firebase_credentials.json')
    ].filter(Boolean);

    for (const p of candidates) {
      try {
        if (fs.existsSync(p) && fs.statSync(p).isFile()) {
          return p;
        }
      } catch (_) {}
    }
    return '';
  }
}

module.exports = { SettingsVault, DEFAULT_TEMPLATES };
