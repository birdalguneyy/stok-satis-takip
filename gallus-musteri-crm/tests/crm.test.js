'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { SettingsVault } = require('../electron/services/settings-vault');
const {
  FirebaseCrmService,
  normalizePhone,
  renderPersonalizedTemplate
} = require('../electron/services/firebase-crm-service');
const { buildBrandedHtmlEmail } = require('../electron/services/email-service');

test('normalizePhone normalizes Turkish and international numbers cleanly', () => {
  assert.equal(normalizePhone('0555 123 45 67'), '+905551234567');
  assert.equal(normalizePhone('5329876543'), '+905329876543');
  assert.equal(normalizePhone('90 544 111 22 33'), '+905441112233');
  assert.equal(normalizePhone('+49 151 23456789'), '+4915123456789');
  assert.equal(normalizePhone('123'), '');
});

test('renderPersonalizedTemplate replaces customer variables and falls back gracefully', () => {
  const cust = {
    first_name: 'Ahmet',
    last_name: 'Yılmaz',
    full_name: 'Ahmet Yılmaz',
    custom_title: 'Ahmet Abi',
    phone: '+905551234567',
    last_product: 'Kedi Maması 15 Kg',
    favorite_product: 'Tavuk Yemi 50 Kg',
    total_spent: 1450.5
  };
  const msg = renderPersonalizedTemplate(
    'Merhaba {hitap} ({ad} {soyad}), son aldığınız {son_urun} ve favoriniz {favori_urun} indirimde! Toplam: {toplam_alisveris}',
    cust
  );
  assert.match(msg, /Merhaba Ahmet Abi \(Ahmet Yılmaz\)/);
  assert.match(msg, /Kedi Maması 15 Kg/);
  assert.match(msg, /Tavuk Yemi 50 Kg/);
  assert.match(msg, /1450\.50 ₺/);
});

test('SettingsVault persists settings and buildBrandedHtmlEmail escapes HTML safely', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gallus-crm-test-'));
  const vault = new SettingsVault(tmpDir, null);
  vault.updateSettings({
    whatsappDelayMinSec: 10,
    whatsappDelayMaxSec: 18,
    smtp: { host: 'smtp.gmail.com', port: 465, user: 'test@gallus.com', password: 'secret-app-password' }
  });

  const reloaded = new SettingsVault(tmpDir, null);
  assert.equal(reloaded.data.whatsappDelayMinSec, 10);
  assert.equal(reloaded.data.whatsappDelayMaxSec, 18);
  assert.equal(reloaded.getSecret('smtpPassword'), 'secret-app-password');
  assert.equal(reloaded.getPublicSettings().hasSmtpPassword, true);

  const html = buildBrandedHtmlEmail('Kampanya <Test>', 'Merhaba <script>alert(1)</script>\nİkinci satır', 'Gallus Mama');
  assert.ok(!html.includes('<script>'));
  assert.ok(html.includes('&lt;script&gt;'));
});

test('FirebaseCrmService connects to shared stoktakip-1fe40 Firestore and aggregates customer sales', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'gallus-crm-fb-'));
  const vault = new SettingsVault(tmpDir, null);
  const service = new FirebaseCrmService(vault);
  const status = service.getStatus();
  assert.equal(status.ok, true, `Expected Firebase credentials auto-detected, got: ${status.error}`);
  assert.equal(status.projectId, 'stoktakip-1fe40');

  const dash = await service.fetchFullDashboard(true);
  assert.equal(dash.ok, true);
  assert.equal(dash.tenantId, 6, 'Expected auto-detected active POS store GALLUS2 (user_id=6)');
  assert.ok(Array.isArray(dash.customers));
  assert.ok(dash.customers.some((c) => c.full_name.toLowerCase().includes('emirhan')), 'Expected POS-saved customer emirhan to appear in CRM');
  assert.ok(dash.customers.some((c) => c.full_name.toLowerCase().includes('birdal')), 'Expected POS-saved customer birdal to appear in CRM');
  assert.equal(typeof dash.summary.total_customers, 'number');

  const htmlInline = buildBrandedHtmlEmail('Ürün', 'Açıklama', 'Gallus Mama', 'gallus_product_media');
  assert.ok(htmlInline.includes('cid:gallus_product_media'));
});
