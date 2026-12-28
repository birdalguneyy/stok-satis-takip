'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');

const { SettingsStore } = require('../services/settings-store');
const { SqliteOfflineStore } = require('../services/sqlite-store');
const { RenderWakeUpService, STATUS } = require('../services/render-wakeup');
const { OfflineSyncWorker } = require('../services/sync-worker');
const { LocalDesktopServer } = require('../services/local-server');
const { HardwareManager } = require('../hardware/hardware-manager');

function makeTempDir(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

test('SettingsStore persists settings, validates Render URL, and encrypts vault secrets', () => {
  const dir = makeTempDir('gm-settings-');
  const store = new SettingsStore(dir);
  assert.ok(store.get('deviceId').startsWith('gm-win-'));
  assert.equal(store.get('heartbeatIntervalSec'), 300);

  // Reject unsafe URL, accept valid HTTPS URL
  store.update({ renderUrl: 'javascript:alert(1)' });
  assert.equal(store.get('renderUrl'), 'https://stok-satis-takip-3g6s.onrender.com');
  store.update({ renderUrl: 'https://stok-satis-takip-3g6s.onrender.com/', heartbeatIntervalSec: 180 });
  assert.equal(store.get('heartbeatIntervalSec'), 180);

  store.setSecret('cam_creds', JSON.stringify({ user: 'admin', pass: 's3cr3t' }));
  const rawVault = fs.readFileSync(path.join(dir, 'secure-vault.json'), 'utf8');
  assert.equal(rawVault.includes('s3cr3t'), false, 'Secret must never be stored in plaintext');
  assert.deepEqual(JSON.parse(store.getSecret('cam_creds')), { user: 'admin', pass: 's3cr3t' });

  fs.rmSync(dir, { recursive: true, force: true });
});

test('SqliteOfflineStore atomically queues sales/collections, deduplicates UUIDs, persists across restart, and locks audit logs', async () => {
  const dir = makeTempDir('gm-sqlite-');
  const dbPath = path.join(dir, 'offline.db');
  const store = new SqliteOfflineStore(dbPath, { deviceId: 'gm-test-1' });
  await store.init();

  store.syncProductsCache([
    { id: 10, name: 'Pro Plan Kedi Maması 15kg', barcode: '8691000', sale_price: 2400, stock_quantity: 5, unit: 'adet' }
  ]);
  store.syncCreditCustomersCache([
    { id: 7, name: 'Ali Yılmaz', phone: '05551112233', balance_kurus: 100000 }
  ]);

  // Queue offline veresiye sale
  const saleRes1 = store.enqueueOfflineSale(
    {
      idempotency_key: 'sale-uuid-001',
      total_amount: 2400,
      payment_method: 'veresiye',
      customer_id: 7,
      credit_amount: 2400,
      items: [{ product_id: 10, quantity: 2, unit_price: 1200 }]
    },
    { 'x-gate-token': 'tok' },
    { name: 'Kasiyer Elif', role: 'calisan' }
  );
  assert.equal(saleRes1.deduplicated, false);

  // Duplicate UUID must NOT double-deduct stock or double-queue
  const saleRes2 = store.enqueueOfflineSale(
    {
      idempotency_key: 'sale-uuid-001',
      total_amount: 2400,
      payment_method: 'veresiye',
      customer_id: 7,
      credit_amount: 2400,
      items: [{ product_id: 10, quantity: 2, unit_price: 1200 }]
    },
    {},
    { name: 'Kasiyer Elif', role: 'calisan' }
  );
  assert.equal(saleRes2.deduplicated, true);

  const prods = store.getLocalProducts();
  assert.equal(prods[0].stock_quantity, 3, 'Stock should be reduced once (5 - 2 = 3)');
  const custs = store.getLocalCreditCustomers();
  assert.equal(custs.customers[0].balance_kurus, 340000, 'Balance should be 1000 + 2400 = 3400 TL');

  // Queue offline collection + dedup
  const col1 = store.enqueueOfflineCollection(
    { idempotency_key: 'col-uuid-001', customer_id: 7, amount: 400, payment_method: 'nakit' },
    {},
    { name: 'Kasiyer Elif', role: 'calisan' }
  );
  assert.equal(col1.deduplicated, false);
  const col2 = store.enqueueOfflineCollection(
    { idempotency_key: 'col-uuid-001', customer_id: 7, amount: 400, payment_method: 'nakit' },
    {},
    { name: 'Kasiyer Elif', role: 'calisan' }
  );
  assert.equal(col2.deduplicated, true);
  assert.equal(store.getLocalCreditCustomers().customers[0].balance_kurus, 300000);

  // Append-only audit log trigger enforcement
  assert.throws(() => {
    store.db.run('DELETE FROM local_audit_logs');
  }, /Local audit logs cannot be deleted/);

  // Close & reopen to prove queue survives app restart
  store.close();
  const store2 = new SqliteOfflineStore(dbPath, { deviceId: 'gm-test-1' });
  await store2.init();
  const counts = store2.getQueueCounts();
  assert.equal(counts.pending, 2);
  store2.close();

  fs.rmSync(dir, { recursive: true, force: true });
});

test('RenderWakeUpService deduplicates concurrent wake calls and transitions states cleanly', async () => {
  let calls = 0;
  const fakeFetch = async () => {
    calls += 1;
    if (calls === 1) {
      return { ok: false, status: 503, json: async () => ({}) };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({ ok: true, online: true, has_firebase: true, hydration_completed: true })
    };
  };

  const svc = new RenderWakeUpService({
    getRenderUrl: () => 'https://stok-satis-takip-3g6s.onrender.com',
    fetchImpl: fakeFetch
  });

  const [r1, r2] = await Promise.all([
    svc.wake('app_start', { maxRetries: 2, backoffMs: [20, 20], timeoutMs: 2000 }),
    svc.wake('user_login', { maxRetries: 2, backoffMs: [20, 20], timeoutMs: 2000 })
  ]);

  assert.equal(r1.status, STATUS.CONNECTED);
  assert.equal(r2.status, STATUS.CONNECTED);
  assert.equal(calls, 2, 'Single-flight wake must prevent parallel duplicate pings');
  svc.stop();
});

test('OfflineSyncWorker replays queued sales with UUID idempotency and surfaces conflicts without silent overwrite', async () => {
  const dir = makeTempDir('gm-sync-');
  const store = new SqliteOfflineStore(path.join(dir, 'sync.db'), { deviceId: 'gm-sync-dev' });
  await store.init();

  store.enqueueOfflineSale(
    { idempotency_key: 'ok-sale-1', total_amount: 100, items: [{ product_id: 1, quantity: 1 }] },
    { 'x-gate-token': 'stale-or-same-token', authorization: 'Bearer old-tok' }
  );
  store.enqueueOfflineSale({ idempotency_key: 'conflict-sale-2', total_amount: 200, items: [{ product_id: 2, quantity: 99 }] });

  const seenKeys = [];
  const fakeFetch = async (url, init) => {
    if (url.endsWith('/api/sales')) {
      // Ensure NO duplicate case-insensitive auth headers (prevents X-Gate-Token comma-join HTTP 401!)
      const gateHeaderKeys = Object.keys(init.headers).filter((k) => k.toLowerCase() === 'x-gate-token');
      assert.equal(gateHeaderKeys.length, 1, 'Must never emit duplicate X-Gate-Token / x-gate-token headers');
      assert.equal(init.headers[gateHeaderKeys[0]], 'demo', 'Fresh defaultAuth token must win over saved lowercase header');
      const key = init.headers['X-Idempotency-Key'];
      seenKeys.push(key);
      if (key === 'ok-sale-1') {
        return { ok: true, status: 200, json: async () => ({ ok: true, sale_id: 123 }) };
      }
      return { ok: false, status: 409, json: async () => ({ ok: false, message: 'Stok çakışması: yetersiz stok' }) };
    }
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };

  const worker = new OfflineSyncWorker({
    store,
    getRenderUrl: () => 'https://stok-satis-takip-3g6s.onrender.com',
    getAuthHeaders: () => ({ 'X-Gate-Token': 'demo' }),
    fetchImpl: fakeFetch
  });

  const summary = await worker.flushAll('test');
  assert.deepEqual(seenKeys, ['ok-sale-1', 'conflict-sale-2']);
  assert.equal(summary.synced, 1);
  assert.equal(summary.conflicts, 1);
  assert.equal(store.getQueueCounts().conflict, 1);
  assert.equal(store.getQueueCounts().synced, 1);

  store.close();
  fs.rmSync(dir, { recursive: true, force: true });
});

test('LocalDesktopServer serves packaged frontend offline, queues sales, and blocks forbidden offline privilege actions', async () => {
  const dir = makeTempDir('gm-server-');
  const distDir = path.join(dir, 'dist');
  fs.mkdirSync(distDir, { recursive: true });
  fs.writeFileSync(path.join(distDir, 'index.html'), '<!doctype html><title>Gallus Test</title>', 'utf8');

  const settings = new SettingsStore(dir);
  const store = new SqliteOfflineStore(path.join(dir, 'srv.db'), { deviceId: settings.get('deviceId') });
  await store.init();
  store.syncProductsCache([{ id: 1, name: 'Test Mama', barcode: '1234', sale_price: 50, stock_quantity: 10, unit: 'adet' }]);

  const server = new LocalDesktopServer({
    distDir,
    store,
    settingsStore: settings,
    preferredPort: 19420,
    fetchImpl: async () => { throw new Error('ECONNREFUSED'); }
  });
  const origin = await server.start();

  try {
    // 1. Packaged HTML loads even when Render is down
    const htmlRes = await fetch(`${origin}/`);
    assert.equal(htmlRes.status, 200);
    assert.ok((await htmlRes.text()).includes('Gallus Test'));

    // 2. Offline product read served from SQLite cache
    const prodRes = await fetch(`${origin}/api/products`);
    assert.equal(prodRes.status, 200);
    const prodJson = await prodRes.json();
    assert.equal(prodJson.offline_cache, true);
    assert.equal(prodJson.products.length, 1);

    // 3. Offline sale queued safely and immediately surfaced in recent_sales & /api/sales/recent
    const saleRes = await fetch(`${origin}/api/sales`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ idempotency_key: 'off-1', total_amount: 50, items: [{ product_id: 1, product_name: 'Test Mama', quantity: 1 }] })
    });
    assert.equal(saleRes.status, 200);
    const saleJson = await saleRes.json();
    assert.equal(saleJson.offline_queued, true);
    assert.equal(saleJson.queued_offline, true);
    assert.ok(Array.isArray(saleJson.recent_sales) && saleJson.recent_sales.length >= 1, 'Offline sale must appear in recent_sales immediately');
    assert.equal(saleJson.recent_sales[0].idempotency_key, 'off-1');

    const recentRes = await fetch(`${origin}/api/sales/recent?limit=5`);
    assert.equal(recentRes.status, 200);
    const recentJson = await recentRes.json();
    assert.ok(Array.isArray(recentJson.sales) && recentJson.sales[0].idempotency_key === 'off-1', 'Queued sale must appear at top of /api/sales/recent');

    // 3b. Cancelling the queued offline sale removes it from /api/sales/recent and restores local stock
    assert.equal(store.getLocalProducts()[0].stock_quantity, 9);
    const cancelRes = await fetch(`${origin}/api/desktop/offline-queue/cancel`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ idempotency_key: 'off-1', reason: 'Test iptal' })
    });
    assert.equal(cancelRes.status, 200);
    const cancelJson = await cancelRes.json();
    assert.equal(cancelJson.cancelled, true);
    assert.equal(store.getLocalProducts()[0].stock_quantity, 10, 'Cancelled offline sale must restore local stock projection');
    const recentAfterCancel = await (await fetch(`${origin}/api/sales/recent?limit=5`)).json();
    assert.equal(recentAfterCancel.sales.length, 0, 'Cancelled offline sale must immediately disappear from /api/sales/recent');

    // 4. Forbidden offline admin action strictly blocked (HTTP 503)
    const regRes = await fetch(`${origin}/api/auth/register`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: 'hacker@test.com' })
    });
    assert.equal(regRes.status, 503);
    const regJson = await regRes.json();
    assert.equal(regJson.offline_blocked, true);
  } finally {
    await server.stop();
    store.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('HardwareManager reports honest unconfigured statuses, enforces LAN-only camera RTSP, and validates AI movement schema', async () => {
  const dir = makeTempDir('gm-hw-');
  const settings = new SettingsStore(dir);
  const hw = new HardwareManager({ settingsStore: settings });

  const statuses = await hw.getAllStatuses();
  assert.equal(statuses.scale.status, 'not_configured');
  assert.equal(statuses.cashDrawer.status, 'not_configured');
  assert.equal(statuses.camera.status, 'not_configured');
  assert.equal(statuses.aiVision.status, 'not_configured');
  assert.equal(statuses.aiVision.safeguards.biometricFaceRecognition, false);
  assert.equal(statuses.aiVision.safeguards.autoStockDeduction, false);

  // Camera must reject public internet hosts
  const badCam = hw.camera.saveCredentials({ host: '8.8.8.8', username: 'u', password: 'p' });
  assert.equal(badCam.ok, false);
  const goodCam = hw.camera.saveCredentials({ host: '192.168.1.55', username: 'tapo', password: 'secret' });
  assert.equal(goodCam.ok, true);

  // AI vision bridge must ignore normal human walking and accept shelf product pickup
  const ignored = hw.aiVision.validateProductMovementEvent({ movement_type: 'human_walking', confidence_score: 0.95 });
  assert.equal(ignored.valid, false);
  assert.equal(ignored.ignored, true);

  const validEvt = hw.aiVision.validateProductMovementEvent({
    movement_type: 'product_taken_from_shelf',
    camera_id: 'tapo-c200-1',
    shelf_zone_id: 'raf-A2',
    confidence_score: 0.62
  });
  assert.equal(validEvt.valid, true);
  assert.equal(validEvt.event.admin_review_status, 'needs_review_low_confidence');

  fs.rmSync(dir, { recursive: true, force: true });
});

test('SqliteOfflineStore blocks test/heartbeat notifications, coalesces repeated hardware alerts, and purges stale alerts on restart', async () => {
  const dir = makeTempDir('gm-notif-');
  const dbPath = path.join(dir, 'notif.db');
  const store = new SqliteOfflineStore(dbPath, { deviceId: 'gm-notif-1' });
  await store.init();

  // 1. Heartbeat / health / test events MUST NOT enter queue
  assert.equal(store.enqueueNotification({ eventType: 'heartbeat', title: 'HB', body: 'ok' }).ignored, true);
  assert.equal(store.enqueueNotification({ eventType: 'credit_sale', title: 'Test Sale', body: 'x', isTest: true }).ignored, true);
  assert.equal(store.getPendingNotifications(20).length, 0);

  // 2. Repeated camera disconnect events coalesce within 5-minute window
  const cam1 = store.enqueueNotification({ eventType: 'camera_disconnected', title: 'Kamera koptu', body: '1', tag: 'tapo-1' });
  const cam2 = store.enqueueNotification({ eventType: 'camera_disconnected', title: 'Kamera koptu', body: '2', tag: 'tapo-1' });
  assert.equal(cam1.coalesced, false);
  assert.equal(cam2.coalesced, true);
  assert.equal(store.getPendingNotifications(20).length, 1);

  // 3. Insert an old (>24h) stale notification and verify startup purge removes it without losing fresh real events
  const oldIso = new Date(Date.now() - 48 * 3600 * 1000).toISOString();
  store.db.run(
    `INSERT INTO notification_queue (event_uuid, event_type, title, body, url, tag, metadata_json, status, created_at)
     VALUES ('old-stale-1', 'credit_sale', 'Eski Satış', 'eski', '/', 'old', '{}', 'pending', ?)`,
    [oldIso]
  );
  store._persist();
  const purged = store.purgeStaleNotificationsOnStartup(24);
  assert.equal(purged, 1);
  assert.equal(store.getPendingNotifications(20).length, 1);

  store.close();
  fs.rmSync(dir, { recursive: true, force: true });
});

test('Gallus login switches to its trusted backup on outage and preserves PIN rejection', async () => {
  const primary = 'https://stok-satis-takip-3g6s.onrender.com';
  const backup = 'https://stok-satis-takip.onrender.com';
  const calls = [];
  const updates = [];
  let primaryStatus = 503;
  const server = new LocalDesktopServer({
    settingsStore: {update: patch => updates.push(patch)},
    fetchImpl: async (url, options) => {
      calls.push({url, options});
      if (url.startsWith(primary)) return new Response('{}', {status: primaryStatus});
      return Response.json({ok: true, token: 'fixture-token'});
    }
  });
  const loginRequest = {method: 'POST', body: '{"pin":"fixture"}'};
  const first = await server._fetchLogin(primary, '/api/gate/verify', loginRequest);
  assert.equal(first.status, 200);
  assert.deepEqual(updates, [{renderUrl: backup}]);
  assert.equal(calls[1].url, backup + '/api/gate/verify');
  assert.equal(calls[1].options.redirect, 'error');
  calls.length = 0;
  primaryStatus = 429;
  const rejected = await server._fetchLogin(primary, '/api/gate/verify', loginRequest);
  assert.equal(rejected.status, 429);
  assert.equal(calls.length, 1);
  calls.length = 0;
  await server._fetchLogin('https://custom.example', '/api/gate/verify', loginRequest);
  assert.equal(calls.length, 1);
  assert.match(calls[0].url, /^https:\/\/custom\.example\//);
});

test('desktop daily archive saves current days locally without downloading an existing copy again', async () => {
  const os = require('os');
  const fs = require('fs');
  const path = require('path');
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'gallus-archive-'));
  try {
    const calls = [];
    const server = new LocalDesktopServer({
      settingsStore: {userDataDir: root, getSecret: () => JSON.stringify({
        admin: {token: 'archive-test', role: 'patron', expiresAt: Date.now() + 60000}
      })},
      fetchImpl: async url => {
        calls.push(url);
        const date = new URL(url).searchParams.get('date');
        return Response.json({ok: true, date, metrics: {revenue: 42}, rows: []});
      }
    });
    const scope = server._dailyArchiveDirectory({headers: {'x-gate-token': 'archive-test'}});
    assert.ok(scope);
    assert.equal(server._dailyArchiveDirectory({headers: {'x-gate-token': 'different'}}), null);
    await server._saveDailyArchives(scope, 'https://example.test', {});
    assert.equal(calls.length, 2);
    assert.equal(fs.readdirSync(scope).length, 2);
    server._archiveAttempts.clear();
    await server._saveDailyArchives(scope, 'https://example.test', {});
    assert.equal(calls.length, 2);
  } finally {
    fs.rmSync(root, {recursive: true, force: true});
  }
});

test('RenderWakeUpService self-heals from a 503 backup backend back to healthy primary', async () => {
  const switched = [];
  const svc = new RenderWakeUpService({
    getRenderUrl: () => 'https://stok-satis-takip.onrender.com',
    onBackendSwitch: (url) => switched.push(url),
    fetchImpl: async (url) => {
      if (url.startsWith('https://stok-satis-takip.onrender.com/')) {
        return { ok: false, status: 503, json: async () => ({}) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({ ok: true, online: true, has_firebase: true, hydration_completed: true })
      };
    }
  });
  const res = await svc.wake('app_start', { maxRetries: 1, backoffMs: [10], timeoutMs: 1000 });
  assert.equal(res.status, STATUS.CONNECTED);
  assert.deepEqual(switched, ['https://stok-satis-takip-3g6s.onrender.com']);
  svc.stop();
});

test('CameraAdapter reports ready using shared sidecar health for another Windows user', () => {
  const dir = makeTempDir('gm-cam-shared-');
  const settings = new SettingsStore(dir);
  const hw = new HardwareManager({ settingsStore: settings });
  assert.equal(hw.camera.getStatus().status, 'not_configured');
  hw.camera.updateHealthSnapshot({
    ok: true,
    configured: true,
    enabled: true,
    worker_running: true,
    connected: true,
    shared_camera_ready: true,
    recording_dir: 'E:\\MamaVideo\\GallusCamera',
    last_frame_at: '2026-12-28 18:30:00',
    config: { host: '192.168.1.2' }
  });
  const st = hw.camera.getStatus();
  assert.equal(st.status, 'ready');
  assert.equal(st.connected, true);
  assert.equal(st.configuredHost, '192.168.1.2');
  assert.equal(st.credentialsStoredSecurely, true);
  fs.rmSync(dir, { recursive: true, force: true });
});

test('LocalDesktopServer serves cleaning-confirmations without throwing ReferenceError', async () => {
  const dir = makeTempDir('gm-clean-api-');
  const distDir = path.join(dir, 'dist');
  fs.mkdirSync(distDir, { recursive: true });
  fs.writeFileSync(path.join(distDir, 'index.html'), '<!doctype html>', 'utf8');
  const settings = new SettingsStore(dir);
  const store = new SqliteOfflineStore(path.join(dir, 'c.db'), { deviceId: settings.get('deviceId') });
  await store.init();
  const server = new LocalDesktopServer({ distDir, store, settingsStore: settings, preferredPort: 19425 });
  const origin = await server.start();
  try {
    const res = await fetch(`${origin}/api/camera/cleaning-confirmations`);
    assert.equal(res.status, 200);
    const json = await res.json();
    assert.equal(json.ok, true);
    assert.ok(Array.isArray(json.confirmations));
  } finally {
    await server.stop();
    store.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('sharedOfflineSessionsPath allows another Windows user offline PIN login with restricted perms and _fetchLogin retries primary once', async () => {
  const dirA = makeTempDir('gm-user-a-');
  const dirB = makeTempDir('gm-user-b-');
  const sharedPath = path.join(dirA, 'shared-offline-sessions.json');
  try {
    const settingsA = new SettingsStore(dirA);
    const settingsB = new SettingsStore(dirB);
    const serverA = new LocalDesktopServer({
      settingsStore: settingsA,
      sharedOfflineSessionsPath: sharedPath
    });
    serverA._saveOfflinePinSession('4321', {
      ok: true,
      token: 'tok-shared-test',
      role: 'patron',
      actor_name: 'Birdal',
      is_master: true,
      permissions: ['pos:sell', 'users:manage', 'settings:manage']
    });

    // Simulate a second Windows profile with empty per-user SettingsStore
    const serverB = new LocalDesktopServer({
      settingsStore: settingsB,
      sharedOfflineSessionsPath: sharedPath
    });
    const ok = serverB._verifyOfflinePin('4321');
    assert.ok(ok);
    assert.equal(ok.offline_auth, true);
    assert.equal(ok.actor_name, 'Birdal');
    assert.ok(ok.permissions.includes('pos:sell'));
    assert.ok(!ok.permissions.includes('users:manage'));
    assert.equal(serverB._verifyOfflinePin('9999'), null);

    // Expire the mirrored entry and verify it is rejected
    const expired = JSON.parse(fs.readFileSync(sharedPath, 'utf8'));
    for (const entry of Object.values(expired)) {
      entry.expiresAt = Date.now() - 1000;
    }
    fs.writeFileSync(sharedPath, JSON.stringify(expired), 'utf8');
    assert.equal(serverB._verifyOfflinePin('4321'), null);

    // Verify _fetchLogin retries primary once when both primary and backup return 503
    const primary = 'https://stok-satis-takip-3g6s.onrender.com';
    const backup = 'https://stok-satis-takip.onrender.com';
    const calls = [];
    let primaryHits = 0;
    const retryServer = new LocalDesktopServer({
      settingsStore: settingsA,
      fetchImpl: async (url) => {
        calls.push(url);
        if (url.startsWith(primary)) {
          primaryHits++;
          return primaryHits === 1
            ? new Response('{}', { status: 503 })
            : Response.json({ ok: true, token: 'recovered-tok' });
        }
        return new Response('{}', { status: 503 });
      }
    });
    const res = await retryServer._fetchLogin(primary, '/api/gate/verify', { method: 'POST', body: '{}' });
    assert.equal(res.status, 200);
    assert.deepEqual(calls, [
      primary + '/api/gate/verify',
      backup + '/api/gate/verify',
      primary + '/api/gate/verify'
    ]);
  } finally {
    fs.rmSync(dirA, { recursive: true, force: true });
    fs.rmSync(dirB, { recursive: true, force: true });
  }
});

test('Local direct-Firebase backend bypasses Render for wake-up and login when Firebase is ready', async () => {
  const localOrigin = 'http://127.0.0.1:18431';
  const wakeSvc = new RenderWakeUpService({
    getRenderUrl: () => 'https://stok-satis-takip-3g6s.onrender.com',
    getLocalFirebaseOrigin: () => localOrigin,
    fetchImpl: async (url) => {
      if (url === `${localOrigin}/health`) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ ok: true, has_firebase: true, hydration_completed: true })
        };
      }
      return { ok: false, status: 503, json: async () => ({}) };
    }
  });
  const wakeRes = await wakeSvc.wake('app_start', { maxRetries: 1, timeoutMs: 1000 });
  assert.equal(wakeRes.status, STATUS.CONNECTED);
  assert.equal(wakeRes.firebaseConnected, true);
  assert.equal(wakeRes.backendMode, 'local_firebase');
  assert.equal(wakeRes.label, 'Bağlı (Doğrudan Firebase)');
  wakeSvc.stop();

  const dir = makeTempDir('gm-local-fb-');
  const distDir = path.join(dir, 'dist');
  fs.mkdirSync(distDir, { recursive: true });
  fs.writeFileSync(path.join(distDir, 'index.html'), '<!doctype html>', 'utf8');
  const settings = new SettingsStore(dir);
  const store = new SqliteOfflineStore(path.join(dir, 'fb.db'), { deviceId: settings.get('deviceId') });
  await store.init();
  const seenUrls = [];
  const server = new LocalDesktopServer({
    distDir,
    store,
    settingsStore: settings,
    preferredPort: 19431,
    localBackendManager: {
      isFirebaseReady: () => true,
      getActiveOrigin: () => localOrigin,
      waitUntilReady: async () => {},
      probeHealth: async () => {},
      getStatus: () => ({ ready: true, hasFirebase: true, mode: 'local_firebase', origin: localOrigin })
    },
    fetchImpl: async (url) => {
      seenUrls.push(url);
      if (url.startsWith(localOrigin)) {
        return Response.json({ ok: true, token: 'local-fb-tok', role: 'patron', actor_name: 'Birdal', is_master: true });
      }
      throw new Error('Should not call Render when local Firebase backend is active!');
    }
  });
  const origin = await server.start();
  try {
    const res = await fetch(`${origin}/api/gate/verify`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pin: '2805' })
    });
    assert.equal(res.status, 200);
    const json = await res.json();
    assert.equal(json.ok, true);
    assert.equal(json.token, 'local-fb-tok');
    assert.deepEqual(seenUrls, [`${localOrigin}/api/gate/verify`]);
  } finally {
    await server.stop();
    store.close();
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
