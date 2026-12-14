'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');

const ROOT = path.resolve(__dirname, '..');
const SRC_STATIC = path.join(ROOT, 'app', 'web', 'static');
const DEST_DIR = path.join(ROOT, 'desktop-dist');
const PKG = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));

// Never copy secrets, databases, or private keys into desktop bundle
const FORBIDDEN_PATTERNS = [
  /firebase.*cred/i,
  /serviceaccount/i,
  /vapid/i,
  /\.env/i,
  /\.pem$/i,
  /\.key$/i,
  /\.db(-wal|-shm|-journal)?$/i,
  /\.sqlite/i,
  /gemini_key/i,
  /camera_secrets/i
];

function isForbidden(relPath) {
  return FORBIDDEN_PATTERNS.some((rx) => rx.test(relPath));
}

function copyDirRecursive(srcDir, destDir, relBase = '', manifest = {}) {
  fs.mkdirSync(destDir, { recursive: true });
  const entries = fs.readdirSync(srcDir, { withFileTypes: true });
  for (const entry of entries) {
    const srcPath = path.join(srcDir, entry.name);
    const relPath = relBase ? `${relBase}/${entry.name}` : entry.name;
    if (isForbidden(relPath)) {
      console.warn(`[build-desktop-assets] Skipping forbidden asset: ${relPath}`);
      continue;
    }
    const destPath = path.join(destDir, entry.name);
    if (entry.isDirectory()) {
      copyDirRecursive(srcPath, destPath, relPath, manifest);
    } else if (entry.isFile()) {
      const buf = fs.readFileSync(srcPath);
      fs.writeFileSync(destPath, buf);
      manifest[relPath] = {
        size: buf.length,
        sha256: crypto.createHash('sha256').update(buf).digest('hex')
      };
    }
  }
  return manifest;
}

function main() {
  if (!fs.existsSync(SRC_STATIC)) {
    console.error(`[build-desktop-assets] Source static directory not found: ${SRC_STATIC}`);
    process.exit(1);
  }

  // Extract default Render backend URL from existing project config (never fabricated)
  let detectedRenderUrl = 'https://stok-satis-takip-3g6s.onrender.com';
  const wranglerPath = path.join(ROOT, 'wrangler.jsonc');
  if (fs.existsSync(wranglerPath)) {
    const wranglerRaw = fs.readFileSync(wranglerPath, 'utf8');
    const m = wranglerRaw.match(/"BACKEND_URL"\s*:\s*"(https:\/\/[^"]+)"/);
    if (m && m[1]) {
      detectedRenderUrl = m[1].replace(/\/+$/, '');
    }
  }

  fs.rmSync(DEST_DIR, { recursive: true, force: true });
  const manifest = copyDirRecursive(SRC_STATIC, DEST_DIR);

  const meta = {
    appName: 'Gallus Mama POS',
    version: PKG.version,
    builtAt: new Date().toISOString(),
    defaultRenderUrl: detectedRenderUrl,
    assetCount: Object.keys(manifest).length,
    assets: manifest
  };
  fs.writeFileSync(path.join(DEST_DIR, 'desktop-build-manifest.json'), JSON.stringify(meta, null, 2), 'utf8');
  console.log(`[build-desktop-assets] Packaged ${meta.assetCount} local frontend assets for v${meta.version} (Render: ${meta.defaultRenderUrl})`);
}

main();
