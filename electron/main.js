'use strict';

const fs = require('fs');
const path = require('path');
const {
  app,
  BrowserWindow,
  ipcMain,
  dialog,
  shell,
  powerMonitor,
  safeStorage,
  Menu
} = require('electron');

const { SettingsStore, DEFAULT_RENDER_URL } = require('./services/settings-store');
const { SqliteOfflineStore } = require('./services/sqlite-store');
const { RenderWakeUpService } = require('./services/render-wakeup');
const { OfflineSyncWorker } = require('./services/sync-worker');
const { LocalDesktopServer } = require('./services/local-server');
const { LocalBackendManager } = require('./services/local-backend-manager');
const { UpdaterService } = require('./services/updater-service');
const { HardwareManager } = require('./hardware/hardware-manager');

const APP_TITLE = 'Gallus Mama POS';
app.setName(APP_TITLE);
const PKG_VERSION = app.getVersion() || '1.0.0';

// Enforce single instance (Section 3)
const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
  process.exit(0);
}

let mainWindow = null;
let settingsStore = null;
let sqliteStore = null;
let wakeUpService = null;
let syncWorker = null;
let localServer = null;
let localBackendManager = null;
let updaterService = null;
let hardwareManager = null;
let allowedOrigin = null;
let rendererBusyGuard = { active: false, reason: '' };
let forceQuitting = false;

function resolveDistDir() {
  const packaged = path.join(app.getAppPath(), 'desktop-dist');
  if (fs.existsSync(packaged)) return packaged;
  const localDev = path.join(__dirname, '..', 'desktop-dist');
  if (fs.existsSync(localDev)) return localDev;
  return path.join(__dirname, '..', 'app', 'web', 'static');
}

function resolveIconPath() {
  const candidates = [
    path.join(app.getAppPath(), 'assets', 'icons', 'gallus_mama.ico'),
    path.join(__dirname, '..', 'assets', 'icons', 'gallus_mama.ico'),
    path.join(__dirname, '..', 'app', 'web', 'static', 'icon-512.png')
  ];
  for (const p of candidates) {
    if (fs.existsSync(p)) return p;
  }
  return undefined;
}

function detectManifestRenderUrl(distDir) {
  try {
    const mPath = path.join(distDir, 'desktop-build-manifest.json');
    if (fs.existsSync(mPath)) {
      const m = JSON.parse(fs.readFileSync(mPath, 'utf8'));
      if (m && m.defaultRenderUrl) return m.defaultRenderUrl;
    }
  } catch (_) {}
  return DEFAULT_RENDER_URL;
}

function isTrustedSender(event) {
  try {
    if (!allowedOrigin || !event || !event.senderFrame) return false;
    const frameUrl = new URL(event.senderFrame.url);
    return frameUrl.origin === allowedOrigin;
  } catch (_) {
    return false;
  }
}

function isAllowedExternalUrl(rawUrl) {
  try {
    const u = new URL(String(rawUrl || ''));
    if (u.protocol !== 'https:') return false;
    const allowedHosts = new Set([
      'wa.me',
      'api.whatsapp.com',
      'web.whatsapp.com',
      'drive.google.com',
      'docs.google.com',
      'stok-satis-takip-3g6s.onrender.com',
      'github.com'
    ]);
    return allowedHosts.has(u.hostname.toLowerCase());
  } catch (_) {
    return false;
  }
}

function sendToRenderer(channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed() && mainWindow.webContents) {
    mainWindow.webContents.send(channel, payload);
  }
}

function applyAutoLaunchSetting(enabled) {
  if (!app.isPackaged) return;
  try {
    app.setLoginItemSettings({
      openAtLogin: Boolean(enabled),
      path: process.execPath,
      args: ['--autostart']
    });
  } catch (_) {}
}

function registerSecureIpc() {
  const handle = (channel, fn) => {
    ipcMain.handle(channel, async (event, payload) => {
      if (!isTrustedSender(event)) {
        throw new Error('Unauthorized IPC sender origin');
      }
      return fn(payload || {});
    });
  };

  handle('desktop:get-info', () => ({
    appName: APP_TITLE,
    version: PKG_VERSION,
    electronVersion: process.versions.electron,
    nodeVersion: process.versions.node,
    platform: process.platform,
    arch: process.arch,
    isPackaged: app.isPackaged,
    deviceId: settingsStore.get('deviceId'),
    userDataDir: app.getPath('userData'),
    localOrigin: allowedOrigin,
    renderUrl: settingsStore.get('renderUrl')
  }));

  handle('desktop:get-status', async () => {
    const render = wakeUpService.getStatus();
    const queue = sqliteStore.getQueueCounts();
    if (hardwareManager && hardwareManager.camera && typeof hardwareManager.camera.probeHealth === 'function') {
      await hardwareManager.camera.probeHealth(900).catch(() => {});
    }
    const hardware = await hardwareManager.getAllStatuses();
    const updater = updaterService.getStatus();
    return {
      ok: true,
      appVersion: PKG_VERSION,
      deviceId: settingsStore.get('deviceId'),
      render,
      sqlite: {
        ready: sqliteStore.ready,
        dbPath: sqliteStore.dbPath,
        ...queue
      },
      notifications: {
        pending: queue.pendingNotifications,
        status: render.status === 'connected' ? 'ready' : 'queued_offline'
      },
      hardware,
      updater,
      window: mainWindow && !mainWindow.isDestroyed() ? {
        isFullScreen: mainWindow.isFullScreen(),
        isKiosk: mainWindow.isKiosk(),
        isMaximized: mainWindow.isMaximized()
      } : {}
    };
  });

  handle('desktop:get-settings', () => settingsStore.getAll());

  handle('desktop:update-settings', (patch) => {
    const updated = settingsStore.update(patch);
    wakeUpService.reconfigureHeartbeat();
    applyAutoLaunchSetting(updated.autoLaunch);
    if (mainWindow && !mainWindow.isDestroyed() && typeof patch.kioskMode === 'boolean') {
      mainWindow.setKiosk(patch.kioskMode);
    }
    return updated;
  });

  handle('desktop:wake-render', async (payload) => {
    const trigger = String(payload.trigger || 'manual').slice(0, 40);
    return wakeUpService.wake(trigger);
  });

  handle('desktop:sync-now', async () => {
    const wakeRes = await wakeUpService.wake('manual_sync', { maxRetries: 1 });
    const syncRes = await syncWorker.flushAll('manual');
    return { wake: wakeRes, sync: syncRes, counts: sqliteStore.getQueueCounts() };
  });

  handle('desktop:get-queue', () => ({
    counts: sqliteStore.getQueueCounts(),
    items: sqliteStore.listQueueItems(120)
  }));

  handle('desktop:retry-queue-item', async (payload) => {
    const id = Number(payload.id || 0);
    if (id > 0) {
      sqliteStore.retryQueueItem(id);
      await syncWorker.flushAll('manual_retry');
    }
    return { counts: sqliteStore.getQueueCounts(), items: sqliteStore.listQueueItems(120) };
  });

  handle('desktop:dismiss-conflict', (payload) => {
    const id = Number(payload.id || 0);
    const reason = String(payload.reason || 'Yönetici tarafından çözüldü').slice(0, 200);
    const ok = id > 0 ? sqliteStore.dismissConflictItem(id, { name: 'Patron', role: 'patron' }, reason) : false;
    return { ok, counts: sqliteStore.getQueueCounts(), items: sqliteStore.listQueueItems(120) };
  });

  handle('desktop:cancel-queue-item', (payload) => {
    const keyOrId = payload.idempotency_key || payload.op_uuid || payload.id || '';
    const reason = String(payload.reason || 'Kullanıcı tarafından iptal edildi').slice(0, 200);
    const res = keyOrId ? sqliteStore.cancelQueueItemByUuidOrId(keyOrId, { name: 'Kullanıcı', role: 'patron' }, reason) : { ok: false, cancelled: false };
    return { ...res, counts: sqliteStore.getQueueCounts(), items: sqliteStore.listQueueItems(120) };
  });

  handle('desktop:get-local-audits', () => sqliteStore.getLocalAuditLogs(150));

  handle('desktop:toggle-fullscreen', () => {
    if (!mainWindow || mainWindow.isDestroyed()) return { isFullScreen: false };
    const next = !mainWindow.isFullScreen();
    mainWindow.setFullScreen(next);
    return { isFullScreen: next };
  });

  handle('desktop:toggle-kiosk', (payload) => {
    if (!mainWindow || mainWindow.isDestroyed()) return { isKiosk: false };
    const next = typeof payload.enabled === 'boolean' ? payload.enabled : !mainWindow.isKiosk();
    mainWindow.setKiosk(next);
    settingsStore.update({ kioskMode: next });
    return { isKiosk: next };
  });

  handle('desktop:set-busy-guard', (payload) => {
    rendererBusyGuard = {
      active: Boolean(payload.active),
      reason: String(payload.reason || '').slice(0, 200)
    };
    return rendererBusyGuard;
  });

  handle('desktop:open-external', async (payload) => {
    const rawUrl = String(payload.url || '');
    if (!isAllowedExternalUrl(rawUrl)) {
      return { ok: false, message: 'Güvenlik politikası: Bu harici bağlantı adresine izin verilmiyor.' };
    }
    await shell.openExternal(rawUrl);
    return { ok: true };
  });

  handle('desktop:check-updates', () => updaterService.checkForUpdates());

  handle('desktop:dispatch-event', async (payload) => {
    const queued = sqliteStore.enqueueNotification({
      eventUuid: payload.event_uuid,
      eventType: String(payload.event_type || 'desktop_event').slice(0, 60),
      title: String(payload.title || 'Gallus Mama POS').slice(0, 140),
      body: String(payload.body || '').slice(0, 600),
      url: String(payload.url || '/').slice(0, 200),
      tag: String(payload.tag || 'desktop-event').slice(0, 60),
      metadata: payload.metadata && typeof payload.metadata === 'object' ? payload.metadata : {}
    });
    // Trigger wake-up and flush in background (never blocks POS UI)
    wakeUpService.wake('critical_notification', { maxRetries: 1 }).then(() => {
      syncWorker.flushAll('notification_dispatch').catch(() => {});
    }).catch(() => {});
    return { ok: true, ...queued };
  });

  handle('hardware:get-status', () => hardwareManager.getAllStatuses());
  handle('hardware:list-printers', () => hardwareManager.printer.listPrinters());
  handle('hardware:print-receipt', (payload) => hardwareManager.printer.printCurrentPage(payload));
  handle('hardware:set-barcode-mode', (payload) => hardwareManager.barcode.setMode(payload.mode));
  handle('hardware:save-camera-creds', (payload) => hardwareManager.camera.saveCredentials(payload));
  handle('hardware:clear-camera-creds', () => hardwareManager.camera.clearCredentials());
}

function createMainWindow() {
  const savedBounds = settingsStore.get('windowBounds') || {};
  const iconPath = resolveIconPath();

  const winOpts = {
    title: `${APP_TITLE} v${PKG_VERSION}`,
    width: Math.max(1024, Number(savedBounds.width || 1360)),
    height: Math.max(680, Number(savedBounds.height || 860)),
    minWidth: 960,
    minHeight: 640,
    backgroundColor: '#0F141C',
    show: false,
    icon: iconPath,
    autoHideMenuBar: true,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      allowRunningInsecureContent: false,
      devTools: !app.isPackaged
    }
  };

  if (Number.isFinite(savedBounds.x) && Number.isFinite(savedBounds.y)) {
    winOpts.x = savedBounds.x;
    winOpts.y = savedBounds.y;
  }

  mainWindow = new BrowserWindow(winOpts);

  if (app.isPackaged) {
    Menu.setApplicationMenu(null);
  }

  // Block untrusted navigations & popup windows (Section 17)
  mainWindow.webContents.on('will-navigate', (event, targetUrl) => {
    try {
      const parsed = new URL(targetUrl);
      if (parsed.origin !== allowedOrigin) {
        event.preventDefault();
        if (isAllowedExternalUrl(targetUrl)) {
          shell.openExternal(targetUrl).catch(() => {});
        }
      }
    } catch (_) {
      event.preventDefault();
    }
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (isAllowedExternalUrl(url)) {
      shell.openExternal(url).catch(() => {});
    }
    return { action: 'deny' };
  });

  // Allow local PC webcam access (video only) solely for trusted local desktop origin
  mainWindow.webContents.session.setPermissionRequestHandler((webContents, permission, callback, details) => {
    try {
      const reqUrl = (details && details.requestingUrl) || (webContents && webContents.getURL()) || '';
      const isTrusted = allowedOrigin && new URL(reqUrl).origin === allowedOrigin;
      const types = (details && Array.isArray(details.mediaTypes)) ? details.mediaTypes : [];
      const videoOnly = types.length === 0 || types.every((t) => t === 'video');
      if (isTrusted && permission === 'media' && videoOnly) {
        callback(true);
        return;
      }
    } catch (_) {}
    callback(false);
  });

  mainWindow.once('ready-to-show', () => {
    if (savedBounds.isMaximized) mainWindow.maximize();
    if (settingsStore.get('startFullscreen')) mainWindow.setFullScreen(true);
    if (settingsStore.get('kioskMode')) mainWindow.setKiosk(true);
    mainWindow.show();
  });

  let saveBoundsTimer = null;
  const scheduleBoundsSave = () => {
    if (!mainWindow || mainWindow.isDestroyed()) return;
    clearTimeout(saveBoundsTimer);
    saveBoundsTimer = setTimeout(() => {
      if (!mainWindow || mainWindow.isDestroyed()) return;
      const isMax = mainWindow.isMaximized();
      const b = isMax ? mainWindow.getNormalBounds() : mainWindow.getBounds();
      settingsStore.update({
        windowBounds: { x: b.x, y: b.y, width: b.width, height: b.height, isMaximized: isMax }
      });
    }, 400);
  };
  mainWindow.on('resize', scheduleBoundsSave);
  mainWindow.on('move', scheduleBoundsSave);
  mainWindow.on('maximize', () => {
    scheduleBoundsSave();
    sendToRenderer('desktop:window-state', { isMaximized: true, isFullScreen: mainWindow.isFullScreen(), isKiosk: mainWindow.isKiosk() });
  });
  mainWindow.on('enter-full-screen', () => {
    sendToRenderer('desktop:window-state', { isFullScreen: true, isKiosk: mainWindow.isKiosk() });
  });
  mainWindow.on('leave-full-screen', () => {
    sendToRenderer('desktop:window-state', { isFullScreen: false, isKiosk: mainWindow.isKiosk() });
  });

  // Close guard during active POS operations or unsynced critical queue (Section 3)
  mainWindow.on('close', (event) => {
    if (forceQuitting) return;
    const counts = sqliteStore ? sqliteStore.getQueueCounts() : { pending: 0, conflict: 0 };
    const hasPending = counts.pending > 0 || counts.conflict > 0;
    if (rendererBusyGuard.active || hasPending) {
      event.preventDefault();
      const lines = [];
      if (rendererBusyGuard.active) {
        lines.push(`• Devam eden işlem: ${rendererBusyGuard.reason || 'Sepette tamamlanmamış satış/işlem var.'}`);
      }
      if (hasPending) {
        lines.push(`• Bekleyen çevrimdışı işlem sayısı: ${counts.pending} (Çakışma: ${counts.conflict})`);
        lines.push('  (Kapatılsa bile yerel SQLite kuyruğu SİLİNMEZ, yeniden açıldığında senkronize edilir.)');
      }
      const choice = dialog.showMessageBoxSync(mainWindow, {
        type: 'warning',
        buttons: ['Uygulamada Kal', 'Güvenle Kapat'],
        defaultId: 0,
        cancelId: 0,
        title: 'Gallus Mama POS — Kapatma Onayı',
        message: 'Aktif işlem veya bekleyen senkronizasyon var.',
        detail: lines.join('\n')
      });
      if (choice === 1) {
        forceQuitting = true;
        mainWindow.close();
      }
    }
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  require('./mama-bridge').watch(mainWindow, allowedOrigin, dialog);
  mainWindow.loadURL(`${allowedOrigin}/`);
}

app.on('second-instance', () => {
  if (mainWindow) {
    if (mainWindow.isMinimized()) mainWindow.restore();
    mainWindow.focus();
  }
});

async function bootstrap() {
  app.setName(APP_TITLE);
  const userDataDir = app.getPath('userData');
  const distDir = resolveDistDir();
  const defaultRenderUrl = detectManifestRenderUrl(distDir);

  settingsStore = new SettingsStore(userDataDir, {
    safeStorage,
    defaultRenderUrl
  });

  sqliteStore = new SqliteOfflineStore(path.join(userDataDir, 'gallus_desktop_offline.db'), {
    deviceId: settingsStore.get('deviceId')
  });
  await sqliteStore.init();
  // Prevent replaying stale (>24h) or old test notifications on Electron restart
  sqliteStore.purgeStaleNotificationsOnStartup(24);

  hardwareManager = new HardwareManager({
    settingsStore,
    store: sqliteStore,
    getMainWindow: () => mainWindow,
    onTheftAlert: () => {
      if (wakeUpService && syncWorker) {
        wakeUpService.wake('tapo_theft_alert', { maxRetries: 1 })
          .then(() => syncWorker.flushAll('tapo_theft_alert'))
          .catch(() => {});
      }
    }
  });
  hardwareManager.camera.startSidecar();
  hardwareManager.camera.startWatchdog(15000);

  localBackendManager = new LocalBackendManager({ port: 18431, userDataDir });
  localBackendManager.start().catch(() => {});
  localBackendManager.startHealthMonitor(20000);
  await localBackendManager.waitUntilReady(4500).catch(() => {});

  updaterService = new UpdaterService({
    appVersion: PKG_VERSION,
    isPackaged: app.isPackaged
  });
  updaterService.init();

  let serverRef = null;

  wakeUpService = new RenderWakeUpService({
    getRenderUrl: () => settingsStore.get('renderUrl'),
    getLocalFirebaseOrigin: () => (localBackendManager ? localBackendManager.getActiveOrigin() : null),
    getHeartbeatConfig: () => ({
      enabled: Boolean(settingsStore.get('heartbeatEnabled', true)),
      intervalSec: Number(settingsStore.get('heartbeatIntervalSec', 300))
    }),
    getDeviceMeta: () => ({
      deviceId: settingsStore.get('deviceId'),
      appVersion: PKG_VERSION
    }),
    getQueueSummary: () => sqliteStore.getQueueCounts(),
    getHardwareSummary: () => hardwareManager.getCompactSummary(),
    getAuthHeaders: () => (serverRef ? serverRef.getAuthHeaders() : {}),
    onBackendSwitch: (nextUrl) => {
      if (settingsStore) settingsStore.update({ renderUrl: nextUrl });
    }
  });

  syncWorker = new OfflineSyncWorker({
    store: sqliteStore,
    getRenderUrl: () => (localBackendManager && localBackendManager.getActiveOrigin()) || settingsStore.get('renderUrl'),
    getDeviceId: () => settingsStore.get('deviceId'),
    getAuthHeaders: () => (serverRef ? serverRef.getAuthHeaders() : {})
  });

  localServer = new LocalDesktopServer({
    distDir,
    store: sqliteStore,
    settingsStore,
    wakeUpService,
    syncWorker,
    hardwareManager,
    localBackendManager,
    sharedOfflineSessionsPath: process.platform === 'win32'
      ? path.join(process.env.PROGRAMDATA || 'C:\\ProgramData', 'Gallus Mama POS', 'shared-offline-sessions.json')
      : null,
    isDev: !app.isPackaged
  });
  serverRef = localServer;

  allowedOrigin = await localServer.start();

  // Wire Render wake-up events -> UI status & auto-sync flush
  wakeUpService.on('status-changed', (status) => {
    sendToRenderer('desktop:render-status', status);
  });

  wakeUpService.on('connected', ({ recoveredOutageSec }) => {
    if (recoveredOutageSec >= 30) {
      syncWorker.reportOutageRecovered(recoveredOutageSec).catch(() => {});
    }
    syncWorker.flushAll('render_connected').catch(() => {});
  });

  syncWorker.on('sync-complete', (payload) => {
    sendToRenderer('desktop:sync-update', payload);
  });

  // Wake Render on Windows resume / screen unlock (Section 6)
  powerMonitor.on('resume', () => {
    wakeUpService.wake('system_resume').catch(() => {});
  });
  powerMonitor.on('unlock-screen', () => {
    wakeUpService.wake('screen_unlock', { maxRetries: 1 }).catch(() => {});
  });

  registerSecureIpc();
  createMainWindow();

  // Non-blocking background startup wake-up + periodic heartbeat + sync loop
  try {
    const openedNow = new Date();
    const timeStr = openedNow.toLocaleTimeString('tr-TR', {
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      timeZone: 'Europe/Istanbul'
    });
    const dateStr = openedNow.toLocaleDateString('tr-TR', { timeZone: 'Europe/Istanbul' });
    const deviceLabel = settingsStore.get('deviceName') || 'Mağaza Bilgisayarı';
    sqliteStore.enqueueNotification({
      eventUuid: `system-started-${settingsStore.get('deviceId') || 'pos'}-${openedNow.toISOString().slice(0, 16)}`,
      eventType: 'system_started',
      title: '🟢 Sistem / Uygulama Açıldı',
      body: `${deviceLabel} ${dateStr} saat ${timeStr} itibarıyla açıldı ve çalışmaya başladı.`,
      url: '/?open=camera-security',
      tag: `system-started-${dateStr}`,
      metadata: {
        device_id: settingsStore.get('deviceId'),
        opened_at_iso: openedNow.toISOString(),
        opened_at_tr: `${dateStr} ${timeStr}`
      }
    });
  } catch (_) {}
  wakeUpService.wake('app_start', { maxRetries: 4, timeoutMs: 30000 }).catch(() => {});
  wakeUpService.startHeartbeat();
  syncWorker.start(30000);
}

app.whenReady().then(bootstrap).catch((err) => {
  dialog.showErrorBox('Gallus Mama POS Başlatma Hatası', String((err && err.message) || err));
  app.quit();
});

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

app.on('before-quit', async () => {
  forceQuitting = true;
  if (hardwareManager && hardwareManager.camera) hardwareManager.camera.stopSidecar();
  if (localBackendManager) localBackendManager.stop();
  if (wakeUpService) wakeUpService.stop();
  if (syncWorker) syncWorker.stop();
  if (localServer) await localServer.stop().catch(() => {});
  if (sqliteStore) sqliteStore.close();
});
