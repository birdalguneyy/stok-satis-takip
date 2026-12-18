'use strict';

const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('gallusCrm', {
  getStatus: () => ipcRenderer.invoke('crm:get-status'),
  fetchDashboard: (force = true) => ipcRenderer.invoke('crm:fetch-dashboard', { force }),
  saveCustomer: (payload) => ipcRenderer.invoke('crm:save-customer', payload),
  archiveCustomer: (id) => ipcRenderer.invoke('crm:archive-customer', { id }),
  importLegacyCustomers: () => ipcRenderer.invoke('crm:import-legacy'),

  getSettings: () => ipcRenderer.invoke('crm:get-settings'),
  updateSettings: (patch) => ipcRenderer.invoke('crm:update-settings', patch),
  pickFirebaseCredFile: () => ipcRenderer.invoke('crm:pick-firebase-cred'),
  pickMediaFile: () => ipcRenderer.invoke('crm:pick-media'),

  // WhatsApp Web Embedded Panel & Queue Controls
  setWhatsAppPanel: (visible, rect) => ipcRenderer.invoke('wa:set-panel', { visible, rect }),
  updateWhatsAppBounds: (rect) => ipcRenderer.invoke('wa:update-bounds', { rect }),
  reloadWhatsApp: () => ipcRenderer.invoke('wa:reload'),
  logoutWhatsApp: () => ipcRenderer.invoke('wa:logout'),
  sendSingleWhatsApp: (payload) => ipcRenderer.invoke('wa:send-single', payload),
  startBulkWhatsApp: (payload) => ipcRenderer.invoke('wa:start-bulk', payload),
  pauseWhatsAppQueue: () => ipcRenderer.invoke('wa:pause'),
  resumeWhatsAppQueue: () => ipcRenderer.invoke('wa:resume'),
  skipWhatsAppCurrent: () => ipcRenderer.invoke('wa:skip'),
  cancelWhatsAppQueue: () => ipcRenderer.invoke('wa:cancel'),

  // Email SMTP & Bulk Campaign
  testSmtpEmail: (targetEmail) => ipcRenderer.invoke('email:test-smtp', { targetEmail }),
  startBulkEmail: (payload) => ipcRenderer.invoke('email:start-bulk', payload),
  cancelEmailQueue: () => ipcRenderer.invoke('email:cancel'),

  // Progress event listener
  onCampaignProgress: (callback) => {
    const handler = (_event, data) => callback(data);
    ipcRenderer.on('crm:campaign-progress', handler);
    return () => ipcRenderer.removeListener('crm:campaign-progress', handler);
  }
});
