'use strict';

const { execFile } = require('child_process');

/**
 * 80mm Thermal Receipt Printer Adapter (Direct Windows RAW ESC/POS + Electron Spooler Fallback).
 * IMPORTANT: Thermal slips are informational sales receipts, NOT legal fiscal/e-Arşiv receipts.
 */
class PrinterAdapter {
  constructor(options = {}) {
    this.settingsStore = options.settingsStore;
    this.getMainWindow = options.getMainWindow;
    this.lastError = null;
    this.lastPrintedAt = null;
    this._printChain = Promise.resolve();
    this._recentJobs = new Map();
    this._dedupeTtlMs = 15000;
  }

  async listPrinters() {
    const win = this.getMainWindow && this.getMainWindow();
    if (!win || win.isDestroyed() || !win.webContents || typeof win.webContents.getPrintersAsync !== 'function') {
      return [];
    }
    try {
      const printers = await win.webContents.getPrintersAsync();
      return (printers || []).map((p) => ({
        name: p.name,
        displayName: p.displayName || p.name,
        isDefault: Boolean(p.isDefault),
        status: p.status
      }));
    } catch (err) {
      this.lastError = String((err && err.message) || err);
      return [];
    }
  }

  async getStatus() {
    const configured = String(this.settingsStore.get('printerName') || '').trim();
    const printers = await this.listPrinters();
    const matched = configured ? printers.find((p) => p.name === configured) : printers.find((p) => p.isDefault);
    return {
      id: 'thermal_printer',
      label: '80 mm Termal Fiş Yazıcısı',
      protocol: 'ESC/POS / Windows Spooler',
      paperWidthMm: this.settingsStore.get('printerPaperWidthMm', 80),
      configuredName: configured || null,
      detectedCount: printers.length,
      status: matched ? 'ready' : (configured ? 'disconnected' : 'not_configured'),
      statusLabel: matched ? `Hazır (${matched.displayName})` : (configured ? 'Bağlı değil' : 'Yapılandırılmadı'),
      autoPrint: Boolean(this.settingsStore.get('autoPrintReceipt', false)),
      lastPrintedAt: this.lastPrintedAt,
      lastError: this.lastError,
      legalDisclaimer: 'Termal fiş çıktısı bilgi fişidir; yasal mali fiş veya e-Arşiv fatura yerine geçmez.'
    };
  }

  async _resolveTargetPrinterName(explicitName = '') {
    const requested = String(explicitName || this.settingsStore.get('printerName') || '').trim();
    const printers = await this.listPrinters();
    if (requested) {
      const exact = printers.find((p) => p.name === requested) || printers.find((p) => p.name.toLowerCase() === requested.toLowerCase());
      return exact ? exact.name : requested;
    }
    const keywords = ['pos-80', 'pos80', 'xp-80', '80mm', 'thermal', 'receipt', 'pos-', 'tm-t', 'fis', 'fiş'];
    const thermal = printers.find((p) => {
      const low = String(p.name || p.displayName || '').toLowerCase();
      return !low.includes('copy') && !low.includes('kopya') && keywords.some((kw) => low.includes(kw));
    }) || printers.find((p) => {
      const low = String(p.name || p.displayName || '').toLowerCase();
      return keywords.some((kw) => low.includes(kw));
    });
    if (thermal) return thermal.name;
    const def = printers.find((p) => p.isDefault);
    return def ? def.name : '';
  }

  _buildPrintableHtml(rawHtml) {
    const htmlStr = String(rawHtml || '').trim();
    if (!htmlStr) return '';
    // POS-80 Windows spooler drivers reject Chromium custom `@page { size: 80mm auto; }` with "invalid printer settings".
    // Keep clean 0mm margin and let the POS-80 driver apply its native 80mm roll paper size.
    return htmlStr.replace(/@page\s*\{[^}]*\}/gi, '@page { margin: 0; }');
  }

  _runWebContentsPrint(webContents, printOpts) {
    return new Promise((resolve) => {
      try {
        webContents.print(printOpts, (success, failureReason) => {
          resolve({ success: Boolean(success), failureReason: failureReason || '' });
        });
      } catch (err) {
        resolve({ success: false, failureReason: String((err && err.message) || err) });
      }
    });
  }

  async _printWithDriverSafeRetry(webContents, resolvedName, useSilent) {
    const primaryOpts = resolvedName
      ? { silent: useSilent, printBackground: true, deviceName: resolvedName }
      : { silent: useSilent, printBackground: true };
    const first = await this._runWebContentsPrint(webContents, primaryOpts);
    if (first.success) {
      return { ok: true, printer: resolvedName || 'Varsayılan' };
    }
    const reason = String(first.failureReason || 'Yazdırma iptal edildi veya başarısız oldu.');
    const low = reason.toLowerCase();
    // Only fall back to default system printer when named device is invalid; never blindly retry cancelled/timeout jobs.
    if (resolvedName && (low.includes('invalid') || low.includes('not found') || low.includes('unknown'))) {
      const fb = await this._runWebContentsPrint(webContents, { silent: useSilent, printBackground: true });
      if (fb.success) {
        return { ok: true, printer: 'Varsayılan' };
      }
      return { ok: false, message: fb.failureReason || reason };
    }
    return { ok: false, message: reason };
  }

  _toAsciiTr(text) {
    return String(text || '')
      .replace(/Ğ/g, 'G').replace(/ğ/g, 'g')
      .replace(/Ü/g, 'U').replace(/ü/g, 'u')
      .replace(/Ş/g, 'S').replace(/ş/g, 's')
      .replace(/İ/g, 'I').replace(/ı/g, 'i')
      .replace(/Ö/g, 'O').replace(/ö/g, 'o')
      .replace(/Ç/g, 'C').replace(/ç/g, 'c')
      .replace(/₺/g, 'TL')
      .replace(/[^\x20-\x7E]/g, ' ');
  }

  _padLR(left, right, width = 48) {
    const l = this._toAsciiTr(left);
    const r = this._toAsciiTr(right);
    const space = width - l.length - r.length;
    if (space >= 1) return l + ' '.repeat(space) + r;
    const maxL = Math.max(1, width - r.length - 1);
    return l.slice(0, maxL) + ' ' + r;
  }

  _buildEscPosReceiptBuffer(data) {
    const W = 48;
    const chunks = [];
    const pushBytes = (...arr) => chunks.push(Buffer.from(arr));
    const pushLine = (s = '') => chunks.push(Buffer.from(this._toAsciiTr(s) + '\n', 'ascii'));

    // ESC @ (Init printer)
    pushBytes(0x1b, 0x40);

    if (data.isVeresiye) {
      // Center + inverted + double size
      pushBytes(0x1b, 0x61, 0x01, 0x1d, 0x42, 0x01, 0x1d, 0x21, 0x11, 0x1b, 0x45, 0x01);
      pushLine('  VERESIYE  ');
      pushBytes(0x1b, 0x45, 0x00, 0x1d, 0x21, 0x00, 0x1d, 0x42, 0x00);
    }

    // Center bold title
    pushBytes(0x1b, 0x61, 0x01, 0x1b, 0x45, 0x01, 0x1d, 0x21, 0x01);
    pushLine(data.title || 'SIPARIS BILGI FISI');
    pushBytes(0x1d, 0x21, 0x00);
    if (data.channelText) {
      pushLine(`[ ${data.channelText} ]`);
    }
    pushBytes(0x1b, 0x45, 0x00, 0x1b, 0x61, 0x00);

    pushLine(this._padLR(data.saleId ? `Fis No: #${data.saleId}` : 'Siparis Fisi', data.dateStr || '', W));
    if (data.customerName) pushLine(`Musteri: ${data.customerName}`);
    if (data.noteText) pushLine(`Not: ${data.noteText}`);
    pushLine('='.repeat(W));
    pushBytes(0x1b, 0x45, 0x01);
    pushLine(this._padLR('URUN', 'TUTAR', W));
    pushBytes(0x1b, 0x45, 0x00);
    pushLine('-'.repeat(W));

    const items = Array.isArray(data.items) ? data.items : [];
    for (const it of items) {
      const name = String(it.product_name || 'Urun').trim() || 'Urun';
      const qty = Number(it.quantity || 1);
      const qtyStr = Number.isInteger(qty) ? String(qty) : qty.toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
      const unit = String(it.unit || 'adet').trim() || 'adet';
      const unitPrice = Number(it.unit_price || 0).toFixed(2);
      const sub = Number(it.subtotal != null ? it.subtotal : Math.round(qty * Number(it.unit_price || 0) * 100) / 100).toFixed(2);
      pushBytes(0x1b, 0x45, 0x01);
      pushLine(name.slice(0, W));
      pushBytes(0x1b, 0x45, 0x00);
      pushLine(this._padLR(`  ${qtyStr} ${unit} x ${unitPrice} TL`, `${sub} TL`, W));
    }

    pushLine('='.repeat(W));
    const totalQty = Number(data.totalQty || items.length);
    const tQtyStr = Number.isInteger(totalQty) ? String(totalQty) : totalQty.toFixed(2);
    pushLine(`Toplam Kalem: ${items.length} (${tQtyStr} birim)`);
    if (data.hasDiff) {
      pushLine(this._padLR('Ara Toplam:', `${Number(data.calcTotal || 0).toFixed(2)} TL`, W));
      pushLine(this._padLR(Number(data.diff || 0) < 0 ? 'Indirim:' : 'Fark:', `${Number(data.diff || 0).toFixed(2)} TL`, W));
    }

    // Bold double-height total
    pushBytes(0x1b, 0x45, 0x01, 0x1d, 0x21, 0x01);
    pushLine(this._padLR('GENEL TOPLAM', `${Number(data.totalAmount || 0).toFixed(2)} TL`, W));
    pushBytes(0x1d, 0x21, 0x00, 0x1b, 0x45, 0x00);

    pushLine('-'.repeat(W));
    pushBytes(0x1b, 0x61, 0x01);
    pushLine('Bilgi fisidir, mali degeri yoktur.');
    pushLine('');
    pushLine('');
    pushLine('');
    pushLine('');
    pushBytes(0x1b, 0x61, 0x00);
    // GS V 66 0 (Partial cut)
    pushBytes(0x1d, 0x56, 0x42, 0x00);

    return Buffer.concat(chunks);
  }

  _sendWindowsRawEscPos(printerName, rawBuffer) {
    return new Promise((resolve) => {
      if (process.platform !== 'win32') {
        resolve({ ok: false, message: 'Windows dışı ortam' });
        return;
      }
      const b64 = rawBuffer.toString('base64');
      const safePrinter = String(printerName || '').replace(/'/g, "''");
      const psScript = `
$ErrorActionPreference = 'Stop'
$code = @"
using System;
using System.Runtime.InteropServices;
public class GmRawPrint {
  [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
  public class DOCINFOA {
    [MarshalAs(UnmanagedType.LPWStr)] public string pDocName;
    [MarshalAs(UnmanagedType.LPWStr)] public string pOutputFile;
    [MarshalAs(UnmanagedType.LPWStr)] public string pDataType;
  }
  [DllImport("winspool.drv", EntryPoint = "OpenPrinterW", SetLastError = true, CharSet = CharSet.Unicode)]
  public static extern bool OpenPrinter(string szPrinter, out IntPtr hPrinter, IntPtr pd);
  [DllImport("winspool.drv", EntryPoint = "ClosePrinter", SetLastError = true)]
  public static extern bool ClosePrinter(IntPtr hPrinter);
  [DllImport("winspool.drv", EntryPoint = "StartDocPrinterW", SetLastError = true, CharSet = CharSet.Unicode)]
  public static extern bool StartDocPrinter(IntPtr hPrinter, int level, [In] DOCINFOA di);
  [DllImport("winspool.drv", EntryPoint = "EndDocPrinter", SetLastError = true)]
  public static extern bool EndDocPrinter(IntPtr hPrinter);
  [DllImport("winspool.drv", EntryPoint = "StartPagePrinter", SetLastError = true)]
  public static extern bool StartPagePrinter(IntPtr hPrinter);
  [DllImport("winspool.drv", EntryPoint = "EndPagePrinter", SetLastError = true)]
  public static extern bool EndPagePrinter(IntPtr hPrinter);
  [DllImport("winspool.drv", EntryPoint = "WritePrinter", SetLastError = true)]
  public static extern bool WritePrinter(IntPtr hPrinter, IntPtr pBytes, int dwCount, out int dwWritten);
  public static string SendBytes(string printerName, byte[] data) {
    IntPtr hPrinter = IntPtr.Zero;
    if (!OpenPrinter(printerName, out hPrinter, IntPtr.Zero)) {
      return "ERR:OpenPrinter:" + Marshal.GetLastWin32Error();
    }
    try {
      DOCINFOA di = new DOCINFOA();
      di.pDocName = "Gallus Mama Fis";
      di.pDataType = "RAW";
      if (!StartDocPrinter(hPrinter, 1, di)) return "ERR:StartDoc:" + Marshal.GetLastWin32Error();
      try {
        if (!StartPagePrinter(hPrinter)) return "ERR:StartPage:" + Marshal.GetLastWin32Error();
        try {
          IntPtr pUnmanaged = Marshal.AllocCoTaskMem(data.Length);
          try {
            Marshal.Copy(data, 0, pUnmanaged, data.Length);
            int written = 0;
            if (!WritePrinter(hPrinter, pUnmanaged, data.Length, out written)) {
              return "ERR:WritePrinter:" + Marshal.GetLastWin32Error();
            }
            return "OK:" + written;
          } finally { Marshal.FreeCoTaskMem(pUnmanaged); }
        } finally { EndPagePrinter(hPrinter); }
      } finally { EndDocPrinter(hPrinter); }
    } finally { ClosePrinter(hPrinter); }
  }
}
"@
Add-Type -TypeDefinition $code -Language CSharp
$bytes = [Convert]::FromBase64String('${b64}')
$res = [GmRawPrint]::SendBytes('${safePrinter}', $bytes)
Write-Output $res
`;
      execFile(
        'powershell.exe',
        ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command', psScript],
        { windowsHide: true, timeout: 15000 },
        (err, stdout, stderr) => {
          const out = String(stdout || '').trim();
          if (!err && out.startsWith('OK:')) {
            resolve({ ok: true, printer: printerName, message: `Bilgi fişi doğrudan yazdırıldı (${printerName}).` });
          } else {
            const timedOut = Boolean(err && (err.killed || err.code === 'ETIMEDOUT' || /timed? ?out/i.test(String(err.message || ''))));
            resolve({ ok: false, timedOut, message: out || String(stderr || (err && err.message) || 'RAW yazdırma hatası') });
          }
        }
      );
    });
  }

  _jobDedupeKey(options = {}) {
    const rd = options.receiptData;
    if (!rd || typeof rd !== 'object') return '';
    const rec = String(rd.receiptNo || rd.receipt_no || '').trim();
    const sid = String(rd.saleId || rd.sale_id || rd.id || '').trim();
    if (rec) return `rec:${rec}`;
    if (sid) return `id:${sid}`;
    return '';
  }

  async printCurrentPage(options = {}) {
    const force = Boolean(options.force);
    const dedupeKey = force ? '' : this._jobDedupeKey(options);
    if (dedupeKey) {
      const now = Date.now();
      for (const [k, ts] of this._recentJobs.entries()) {
        if (now - ts > this._dedupeTtlMs) this._recentJobs.delete(k);
      }
      if (this._recentJobs.has(dedupeKey)) {
        return { ok: true, deduplicated: true, message: 'Bu fiş zaten yazdırıldı (çift yazdırma engellendi).' };
      }
      this._recentJobs.set(dedupeKey, now);
    }

    const run = async () => {
      const res = await this._executePrintJob(options);
      if (!res.ok && !res.timedOut && dedupeKey) {
        this._recentJobs.delete(dedupeKey);
      }
      return res;
    };
    const next = this._printChain.then(run, run);
    this._printChain = next.catch(() => {});
    return next;
  }

  async _executePrintJob(options = {}) {
    const win = this.getMainWindow && this.getMainWindow();
    if (!win || win.isDestroyed()) {
      return { ok: false, message: 'Yazdırma penceresi hazır değil.' };
    }
    const resolvedName = await this._resolveTargetPrinterName(options.printerName || '');
    const useSilent = options.silent !== false;

    // On Windows with a thermal receipt printer (POS-80 etc.) and structured receiptData,
    // send RAW ESC/POS bytes directly to Windows Print Spooler (bypasses Chromium "invalid printer settings").
    if (process.platform === 'win32' && resolvedName && options.receiptData) {
      const lowName = resolvedName.toLowerCase();
      const isVirtualPdf = lowName.includes('pdf') || lowName.includes('xps') || lowName.includes('onenote') || lowName.includes('fax');
      if (!isVirtualPdf) {
        const rawBuf = this._buildEscPosReceiptBuffer(options.receiptData);
        const rawRes = await this._sendWindowsRawEscPos(resolvedName, rawBuf);
        if (rawRes.ok) {
          this.lastPrintedAt = new Date().toISOString();
          this.lastError = null;
          return rawRes;
        }
        this.lastError = rawRes.message;
        // If PowerShell/Spooler timed out AFTER submitting the job, never fall back to BrowserWindow.print() (avoids double prints).
        if (rawRes.timedOut) {
          return rawRes;
        }
      }
    }

    const receiptHtml = this._buildPrintableHtml(options.html || '');

    // Prefer an isolated hidden 80mm BrowserWindow when receipt HTML is supplied so main app CSS/page-size never causes "invalid printer settings" on POS-80.
    let electronMod = null;
    try {
      electronMod = require('electron');
    } catch (_) {
      electronMod = null;
    }

    if (receiptHtml && electronMod && electronMod.BrowserWindow) {
      let printWin = null;
      try {
        printWin = new electronMod.BrowserWindow({
          show: false,
          width: 310,
          height: 600,
          backgroundColor: '#ffffff',
          webPreferences: {
            sandbox: true,
            contextIsolation: true,
            nodeIntegration: false
          }
        });
        await printWin.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(receiptHtml)}`);
        await new Promise((r) => setTimeout(r, 80));
        const outcome = await this._printWithDriverSafeRetry(printWin.webContents, resolvedName, useSilent);
        if (outcome.ok) {
          this.lastPrintedAt = new Date().toISOString();
          this.lastError = null;
          return { ok: true, printer: outcome.printer, message: `Bilgi fişi yazıcıya doğrudan gönderildi (${outcome.printer}).` };
        }
        this.lastError = outcome.message;
        return { ok: false, message: this.lastError };
      } catch (err) {
        this.lastError = String((err && err.message) || err);
        return { ok: false, message: this.lastError };
      } finally {
        if (printWin && !printWin.isDestroyed()) {
          try { printWin.close(); } catch (_) {}
        }
      }
    }

    const outcome = await this._printWithDriverSafeRetry(win.webContents, resolvedName, useSilent);
    if (outcome.ok) {
      this.lastPrintedAt = new Date().toISOString();
      this.lastError = null;
      return { ok: true, printer: outcome.printer, message: `Bilgi fişi yazıcıya doğrudan gönderildi (${outcome.printer}).` };
    }
    this.lastError = outcome.message;
    return { ok: false, message: this.lastError };
  }
}

module.exports = { PrinterAdapter };
