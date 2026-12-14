'use strict';

const { contextBridge, ipcRenderer } = require('electron');

// Strict allowlists for IPC security (Section 17)
const INVOKE_CHANNELS = new Set([
  'desktop:get-info',
  'desktop:get-status',
  'desktop:get-settings',
  'desktop:update-settings',
  'desktop:wake-render',
  'desktop:sync-now',
  'desktop:get-queue',
  'desktop:retry-queue-item',
  'desktop:dismiss-conflict',
  'desktop:cancel-queue-item',
  'desktop:get-local-audits',
  'desktop:toggle-fullscreen',
  'desktop:toggle-kiosk',
  'desktop:set-busy-guard',
  'desktop:open-external',
  'desktop:check-updates',
  'hardware:get-status',
  'hardware:list-printers',
  'hardware:print-receipt',
  'hardware:set-barcode-mode',
  'hardware:save-camera-creds',
  'hardware:clear-camera-creds',
  'desktop:dispatch-event'
]);

const EVENT_CHANNELS = new Set([
  'desktop:render-status',
  'desktop:sync-update',
  'desktop:window-state'
]);

function safeInvoke(channel, payload) {
  if (!INVOKE_CHANNELS.has(channel)) {
    return Promise.reject(new Error(`Unauthorized IPC channel: ${channel}`));
  }
  return ipcRenderer.invoke(channel, payload);
}

function safeOn(channel, listener) {
  if (!EVENT_CHANNELS.has(channel) || typeof listener !== 'function') {
    return () => {};
  }
  const wrapped = (_event, data) => listener(data);
  ipcRenderer.on(channel, wrapped);
  return () => ipcRenderer.removeListener(channel, wrapped);
}

contextBridge.exposeInMainWorld('gallusDesktop', Object.freeze({
  isDesktop: true,
  platform: process.platform,
  getInfo: () => safeInvoke('desktop:get-info'),
  getStatus: () => safeInvoke('desktop:get-status'),
  getSettings: () => safeInvoke('desktop:get-settings'),
  updateSettings: (patch) => safeInvoke('desktop:update-settings', patch),
  wakeRender: (trigger) => safeInvoke('desktop:wake-render', { trigger }),
  syncNow: () => safeInvoke('desktop:sync-now'),
  getQueue: () => safeInvoke('desktop:get-queue'),
  retryQueueItem: (id) => safeInvoke('desktop:retry-queue-item', { id }),
  dismissConflict: (id, reason) => safeInvoke('desktop:dismiss-conflict', { id, reason }),
  cancelQueueItem: (keyOrId, reason) => safeInvoke('desktop:cancel-queue-item', { idempotency_key: String(keyOrId || ''), reason }),
  getLocalAudits: () => safeInvoke('desktop:get-local-audits'),
  toggleFullscreen: () => safeInvoke('desktop:toggle-fullscreen'),
  toggleKiosk: (enabled) => safeInvoke('desktop:toggle-kiosk', { enabled }),
  setBusyGuard: (active, reason) => safeInvoke('desktop:set-busy-guard', { active: Boolean(active), reason: String(reason || '') }),
  openExternal: (url) => safeInvoke('desktop:open-external', { url }),
  checkUpdates: () => safeInvoke('desktop:check-updates'),
  dispatchEvent: (eventPayload) => safeInvoke('desktop:dispatch-event', eventPayload),
  hardware: Object.freeze({
    getStatus: () => safeInvoke('hardware:get-status'),
    listPrinters: () => safeInvoke('hardware:list-printers'),
    printReceipt: (options) => safeInvoke('hardware:print-receipt', options),
    setBarcodeMode: (mode) => safeInvoke('hardware:set-barcode-mode', { mode }),
    saveCameraCredentials: (creds) => safeInvoke('hardware:save-camera-creds', creds),
    clearCameraCredentials: () => safeInvoke('hardware:clear-camera-creds')
  }),
  onRenderStatus: (cb) => safeOn('desktop:render-status', cb),
  onSyncUpdate: (cb) => safeOn('desktop:sync-update', cb),
  onWindowState: (cb) => safeOn('desktop:window-state', cb)
}));
