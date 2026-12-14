'use strict';

const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const venvWin = path.join(ROOT, '.venv', 'Scripts', 'python.exe');
const venvPosix = path.join(ROOT, '.venv', 'bin', 'python');
const pyBin = fs.existsSync(venvWin) ? venvWin : (fs.existsSync(venvPosix) ? venvPosix : 'python');

console.log(`[dev-web] Starting Gallus Mama Flask Web/PWA server in DEVELOPMENT mode (real push disabled by default) using ${pyBin} wsgi.py ...`);
const child = spawn(pyBin, ['wsgi.py'], {
  cwd: ROOT,
  stdio: 'inherit',
  env: { ...process.env, APP_ENV: process.env.APP_ENV || 'development', PORT: process.env.PORT || '5000' }
});

child.on('exit', (code) => process.exit(code || 0));
