'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { PrinterAdapter } = require('../hardware/printer-adapter');

function makeAdapter() {
  const settings = { printerName: 'POS-80', printerPaperWidthMm: 80, autoPrintReceipt: true };
  return new PrinterAdapter({
    settingsStore: { get: (k, d) => (k in settings ? settings[k] : d) },
    getMainWindow: () => ({
      isDestroyed: () => false,
      webContents: {
        getPrintersAsync: async () => [{ name: 'POS-80', displayName: 'POS-80', isDefault: true, status: 0 }],
        print: () => { throw new Error('BrowserWindow fallback must not be called'); }
      }
    })
  });
}

test('PrinterAdapter deduplicates repeated non-forced jobs within 15s', async () => {
  const adapter = makeAdapter();
  let calls = 0;
  adapter._executePrintJob = async () => {
    calls += 1;
    return { ok: true, printer: 'POS-80', message: 'OK' };
  };

  const job = { receiptData: { receiptNo: '141201', totalAmount: 120 }, silent: true };
  const r1 = await adapter.printCurrentPage(job);
  const r2 = await adapter.printCurrentPage(job);
  assert.equal(r1.ok, true);
  assert.equal(r2.ok, true);
  assert.equal(r2.deduplicated, true);
  assert.equal(calls, 1);
});

test('PrinterAdapter skips BrowserWindow fallback when Windows RAW spooler timed out', async () => {
  if (process.platform !== 'win32') return;
  const adapter = makeAdapter();
  let browserFallbackCalled = false;
  adapter._printWithDriverSafeRetry = async () => {
    browserFallbackCalled = true;
    return { ok: true, printer: 'POS-80' };
  };
  adapter._sendWindowsRawEscPos = async () => ({
    ok: false,
    timedOut: true,
    message: 'Spooler timeout after submitting job'
  });

  const res = await adapter.printCurrentPage({
    receiptData: { receiptNo: '141299', totalAmount: 85, items: [] },
    html: '<html><body>Test</body></html>',
    silent: true
  });
  assert.equal(res.ok, false);
  assert.equal(res.timedOut, true);
  assert.equal(browserFallbackCalled, false);
});
