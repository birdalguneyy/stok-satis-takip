'use strict';

const fs = require('fs');
const path = require('path');
const {
  app,
  BrowserWindow,
  ipcMain,
  dialog,
  safeStorage,
  Menu
} = require('electron');

const { SettingsVault } = require('./services/settings-vault');
const { FirebaseCrmService } = require('./services/firebase-crm-service');
const { EmailCampaignService } = require('./services/email-service');
const { WhatsAppWebController } = require('./services/whatsapp-controller');

const APP_TITLE = 'Gallus Müşteri & Kampanya CRM';
app.setName(APP_TITLE);

const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
  process.exit(0);
}

let mainWindow = null;
let settingsVault = null;
let firebaseService = null;
let emailService = null;
let whatsappController = null;

const IMAGE_EXTS = new Set(['.jpg', '.jpeg', '.png', '.webp', '.gif']);

function resolveIconPath() {
  const candidates = [
    path.join(app.getAppPath(), 'assets', 'gallus_mama.ico'),
    path.join(__dirname, '..', 'assets', 'gallus_mama.ico')
  ];
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  return undefined;
}

function sendProgress(payload) {
  if (mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents) {
    mainWindow.webContents.send('crm:campaign-progress', payload);
  }
}

function registerIpcHandlers() {
  ipcMain.handle('crm:get-status', () => firebaseService.getStatus());

  ipcMain.handle('crm:fetch-dashboard', async (_e, payload = {}) => {
    return firebaseService.fetchFullDashboard(payload.force !== false);
  });

  ipcMain.handle('crm:save-customer', async (_e, payload = {}) => {
    return firebaseService.saveCustomer(payload);
  });

  ipcMain.handle('crm:archive-customer', async (_e, payload = {}) => {
    return firebaseService.archiveCustomer(payload.id);
  });

  ipcMain.handle('crm:import-legacy', async () => {
    return firebaseService.importLegacyCustomers();
  });

  ipcMain.handle('crm:get-settings', () => settingsVault.getPublicSettings());

  ipcMain.handle('crm:update-settings', (_e, patch = {}) => {
    const updated = settingsVault.updateSettings(patch);
    if (patch.firebaseCredPath !== undefined) {
      firebaseService.connect(true);
    }
    if (patch.tenantUserId !== undefined) {
      firebaseService._cache = null;
    }
    return updated;
  });

  ipcMain.handle('crm:pick-firebase-cred', async () => {
    const res = await dialog.showOpenDialog(mainWindow, {
      title: 'Firebase Kimlik Dosyasını (firebase_credentials.json) Seçin',
      filters: [{ name: 'JSON', extensions: ['json'] }],
      properties: ['openFile']
    });
    if (res.canceled || !res.filePaths || !res.filePaths[0]) {
      return { ok: false, canceled: true };
    }
    const chosen = res.filePaths[0];
    settingsVault.updateSettings({ firebaseCredPath: chosen });
    const conn = firebaseService.connect(true);
    return { ...conn, credPath: chosen };
  });

  ipcMain.handle('crm:pick-media', async () => {
    const res = await dialog.showOpenDialog(mainWindow, {
      title: 'Gönderilecek Ürün Görseli veya Videosu Seçin',
      filters: [
        { name: 'Görsel ve Video Dosyaları', extensions: ['jpg', 'jpeg', 'png', 'webp', 'gif', 'mp4', 'mov', 'webm', 'm4v'] },
        { name: 'Görseller', extensions: ['jpg', 'jpeg', 'png', 'webp', 'gif'] },
        { name: 'Videolar', extensions: ['mp4', 'mov', 'webm', 'm4v'] }
      ],
      properties: ['openFile']
    });
    if (res.canceled || !res.filePaths || !res.filePaths[0]) {
      return { ok: false, canceled: true };
    }
    const filePath = res.filePaths[0];
    const stat = fs.statSync(filePath);
    const ext = path.extname(filePath).toLowerCase();
    const isImage = IMAGE_EXTS.has(ext);
    let previewDataUrl = '';
    if (isImage && stat.size <= 8 * 1024 * 1024) {
      const mime = ext === '.png' ? 'image/png' : (ext === '.webp' ? 'image/webp' : (ext === '.gif' ? 'image/gif' : 'image/jpeg'));
      previewDataUrl = `data:${mime};base64,${fs.readFileSync(filePath).toString('base64')}`;
    }
    return {
      ok: true,
      filePath,
      fileName: path.basename(filePath),
      kind: isImage ? 'image' : 'video',
      sizeBytes: stat.size,
      previewDataUrl
    };
  });

  // WhatsApp Web Embedded Panel & Queue
  ipcMain.handle('wa:set-panel', (_e, payload = {}) => {
    return whatsappController.setPanelVisible(Boolean(payload.visible), payload.rect || null);
  });

  ipcMain.handle('wa:update-bounds', (_e, payload = {}) => {
    whatsappController.updateBounds(payload.rect || null);
    return { ok: true };
  });

  ipcMain.handle('wa:reload', () => whatsappController.reloadWhatsApp());
  ipcMain.handle('wa:logout', () => whatsappController.logoutWhatsAppSession());

  ipcMain.handle('wa:send-single', async (_e, payload = {}) => {
    return whatsappController.openSingleChat(payload);
  });

  ipcMain.handle('wa:start-bulk', async (_e, payload = {}) => {
    const res = await whatsappController.runBulkCampaign({
      recipients: payload.recipients || [],
      bodyTemplate: payload.bodyTemplate || '',
      mediaPath: payload.mediaPath || '',
      autoClickSend: payload.autoClickSend !== false,
      delayMinSec: settingsVault.data.whatsappDelayMinSec,
      delayMaxSec: settingsVault.data.whatsappDelayMaxSec
    });
    if (res.ok && res.sentCount > 0) {
      await firebaseService.logCampaign({
        channel: 'whatsapp',
        title: payload.title || 'WhatsApp Kampanyası',
        template_body: payload.bodyTemplate || '',
        has_media: Boolean(payload.mediaPath),
        total_targets: res.total,
        sent_count: res.sentCount,
        failed_count: res.failedCount
      }).catch(() => {});
    }
    return res;
  });

  ipcMain.handle('wa:pause', () => whatsappController.pauseQueue());
  ipcMain.handle('wa:resume', () => whatsappController.resumeQueue());
  ipcMain.handle('wa:skip', () => whatsappController.skipCurrentInQueue());
  ipcMain.handle('wa:cancel', () => whatsappController.cancelQueue());

  // Email SMTP & Bulk Campaign
  ipcMain.handle('email:test-smtp', async (_e, payload = {}) => {
    try {
      return await emailService.sendTestEmail(payload.targetEmail);
    } catch (err) {
      return { ok: false, message: `SMTP Hatası: ${err.message}` };
    }
  });

  ipcMain.handle('email:start-bulk', async (_e, payload = {}) => {
    const res = await emailService.sendBulkCampaign({
      recipients: payload.recipients || [],
      subjectTemplate: payload.subjectTemplate || '',
      bodyTemplate: payload.bodyTemplate || '',
      mediaPath: payload.mediaPath || '',
      delayMs: 1100
    });
    if (res.ok && res.sentCount > 0) {
      await firebaseService.logCampaign({
        channel: 'email',
        title: payload.title || 'E-posta Kampanyası',
        subject: payload.subjectTemplate || '',
        template_body: payload.bodyTemplate || '',
        has_media: Boolean(payload.mediaPath),
        total_targets: res.total,
        sent_count: res.sentCount,
        failed_count: res.failedCount
      }).catch(() => {});
    }
    return res;
  });

  ipcMain.handle('email:cancel', () => emailService.cancelActiveQueue());
}

function createMainWindow() {
  Menu.setApplicationMenu(null);

  mainWindow = new BrowserWindow({
    title: APP_TITLE,
    width: 1420,
    height: 880,
    minWidth: 1080,
    minHeight: 680,
    backgroundColor: '#0b1120',
    icon: resolveIconPath(),
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webviewTag: true,
      spellcheck: false
    }
  });

  whatsappController = new WhatsAppWebController({
    mainWindow,
    settingsVault,
    onProgress: sendProgress
  });

  mainWindow.webContents.on('will-attach-webview', (event, webPreferences, params) => {
    delete webPreferences.preload;
    webPreferences.nodeIntegration = false;
    webPreferences.contextIsolation = true;
    webPreferences.sandbox = true;
    try {
      const u = new URL(params.src || '');
      if (!u.hostname.endsWith('whatsapp.com')) {
        event.preventDefault();
      }
    } catch (_) {
      event.preventDefault();
    }
  });

  mainWindow.loadFile(path.join(__dirname, '..', 'ui', 'index.html'));
}

app.on('web-contents-created', (_event, contents) => {
  if (contents.getType() === 'webview' && whatsappController) {
    whatsappController.attachWebContents(contents);
  }
});

app.on('second-instance', () => {
  if (mainWindow && !mainWindow.isDestroyed()) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  }
});

app.whenReady().then(() => {
  settingsVault = new SettingsVault(app.getPath('userData'), safeStorage);
  firebaseService = new FirebaseCrmService(settingsVault);
  emailService = new EmailCampaignService(settingsVault, sendProgress);
  firebaseService.connect(false);

  registerIpcHandlers();
  createMainWindow();
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit();
});
