'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { LocalBackendManager } = require('../services/local-backend-manager');
const { RenderWakeUpService, STATUS } = require('../services/render-wakeup');

test('LocalBackendManager stays active in local_offline mode when internet/Firebase is unavailable', async () => {
  const mgr = new LocalBackendManager({
    port: 18431,
    fetchImpl: async () => ({
      ok: true,
      json: async () => ({ ok: true, online: true, has_firebase: false, hydration_completed: false, pending_cloud_sync: 4 })
    })
  });
  const st = await mgr.probeHealth(500);
  assert.equal(st.ready, true);
  assert.equal(st.hasFirebase, false);
  assert.equal(st.mode, 'local_offline');
  assert.equal(st.pendingCloudSync, 4);
  assert.equal(mgr.isLocalReady(), true);
  assert.equal(mgr.getActiveOrigin(), 'http://127.0.0.1:18431');
});

test('RenderWakeUpService returns instant local_offline status when local backend has no internet, then switches to Firebase on reconnect', async () => {
  let onlineFlag = false;
  const svc = new RenderWakeUpService({
    getRenderUrl: () => 'https://unreachable.example.invalid',
    getLocalFirebaseOrigin: () => 'http://127.0.0.1:18431',
    fetchImpl: async (url) => {
      if (url.startsWith('http://127.0.0.1:18431')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, online: true, has_firebase: onlineFlag, hydration_completed: onlineFlag })
        };
      }
      throw new Error('Should not wait on remote Render when local PC backend responds');
    }
  });

  const sOff = await svc.wake('boot', { maxRetries: 1, backoffMs: [10] });
  assert.equal(sOff.status, STATUS.OFFLINE);
  assert.equal(sOff.backendMode, 'local_offline');
  assert.equal(sOff.localSqliteReady, true);

  onlineFlag = true;
  const sOn = await svc.wake('reconnect', { maxRetries: 1, backoffMs: [10] });
  assert.equal(sOn.status, STATUS.CONNECTED);
  assert.equal(sOn.backendMode, 'local_firebase');
  assert.equal(sOn.firebaseConnected, true);
  assert.ok(sOn.label.includes('Firebase'));
});
