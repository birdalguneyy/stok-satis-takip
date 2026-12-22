'use strict';
const fs = require('fs');
const path = require('path');
const labels = ['Açılış', 'Öğle', 'Kapanış'];
const defaultTimes = ['09:00', '12:00', '18:50'];

function due(now, times, rounds) {
  const stamp = new Date(now + 10800000).toISOString();
  const day = stamp.slice(0, 10);
  return times.flatMap((time, i) => {
    const id = day + '-' + i;
    if (stamp.slice(11, 16) === time && !rounds[id]) {
      rounds[id] = {name: labels[i], at: Date.parse(day + 'T' + time + ':00+03:00') / 1000, next: 0};
    }
    const round = rounds[id];
    return round && !complete(round) && round.next <= now ? [{...round, id}] : [];
  });
}

function complete(round) {
  return Boolean(round.accepted);
}

function snooze(round, now) {
  round.next = now + 15 * 60000;
}

function readFile(directory, name, fallback) {
  try { return JSON.parse(fs.readFileSync(path.join(directory, name), 'utf8')); }
  catch { return fallback; }
}

function listConfirmations(directory, date = '') {
  return Object.entries(readFile(directory, 'rounds.json', {}))
    .filter(([id, round]) => /^\d{4}-\d{2}-\d{2}-[0-2]$/.test(id) && complete(round) && id.startsWith(date))
    .map(([id, round]) => ({id, name: round.name, acceptedAt: round.accepted.at}))
    .sort((a, b) => b.acceptedAt - a.acceptedAt)
    .slice(0, 150);
}

function start(main, directory) {
  const {BrowserWindow, ipcMain, screen} = require('electron');
  const file = path.join(directory, 'rounds.json');
  const rounds = readFile(directory, 'rounds.json', {});
  const save = () => {
    fs.writeFileSync(file + '.tmp', JSON.stringify(rounds));
    fs.renameSync(file + '.tmp', file);
  };
  let window;
  let active;

  function tick() {
    if (main.isDestroyed() || window) return;
    const times = readFile(directory, 'temizlik.json', {times: defaultTimes}).times;
    const count = Object.keys(rounds).length;
    const next = due(Date.now(), Array.isArray(times) ? times : defaultTimes, rounds)[0];
    if (count !== Object.keys(rounds).length) save();
    if (!next) return;
    active = next.id;
    const area = screen.getDisplayMatching(main.getBounds()).workArea;
    const width = Math.min(area.width, 440);
    const height = Math.min(area.height, 240);
    window = new BrowserWindow({
      parent: main, modal: false, width, height, x: area.x + area.width - width,
      y: area.y + area.height - height, autoHideMenuBar: true, show: false,
      webPreferences: {
        preload: path.join(__dirname, 'clean-preload.js'), sandbox: true,
        contextIsolation: true, nodeIntegration: false,
      },
    });
    window.webContents.setWindowOpenHandler(() => ({action: 'deny'}));
    window.webContents.on('will-navigate', event => event.preventDefault());
    window.once('ready-to-show', () => window?.showInactive());
    window.once('closed', () => {
      if (active && !complete(rounds[active])) {
        snooze(rounds[active], Date.now());
        save();
      }
      window = null;
    });
    window.loadFile(path.join(__dirname, 'clean.html'));
  }

  ipcMain.removeHandler('gallus-clean');
  ipcMain.handle('gallus-clean', (event, action) => {
    if (!window || event.sender !== window.webContents || event.senderFrame !== window.webContents.mainFrame) return;
    const round = rounds[active];
    if (action === 'init') return {name: round.name};
    if (action === 'accept') {
      round.accepted = {at: Date.now()};
      save();
      window.close();
      return;
    }
    if (action === 'close') window.close();
  });
  tick();
  const timer = setInterval(tick, 1000);
  main.once('closed', () => clearInterval(timer));
}

module.exports = {due, complete, snooze, listConfirmations, start};
