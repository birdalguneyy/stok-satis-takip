'use strict';
const fs = require('fs');
const path = require('path');
const labels = ['Açılış', 'Öğle', 'Kapanış'];
const defaultTimes = ['09:00', '12:00', '18:50'];

function due(now, times, rounds) {
  const stamp = new Date(now + 10800000).toISOString();
  const day = stamp.slice(0, 10);
  const hhmm = stamp.slice(11, 16);
  let exactMatched = false;
  let latestPassedIdx = -1;
  times.forEach((time, i) => {
    const id = day + '-' + i;
    if (hhmm === time) {
      exactMatched = true;
      if (!rounds[id]) {
        rounds[id] = {name: labels[i], at: Date.parse(day + 'T' + time + ':00+03:00') / 1000, next: 0, snoozes: 0};
      }
    } else if (hhmm > time) {
      latestPassedIdx = i;
    }
  });
  if (!exactMatched && latestPassedIdx >= 0) {
    const id = day + '-' + latestPassedIdx;
    if (!rounds[id]) {
      const time = times[latestPassedIdx];
      rounds[id] = {name: labels[latestPassedIdx], at: Date.parse(day + 'T' + time + ':00+03:00') / 1000, next: 0, snoozes: 0};
    }
  }
  return times.flatMap((time, i) => {
    const id = day + '-' + i;
    const round = rounds[id];
    return round && !complete(round) && round.next <= now ? [{...round, id}] : [];
  });
}

function complete(round) {
  return Boolean(round.accepted);
}

function snooze(round, now, minutes) {
  const prior = Number(round.snoozes || 0);
  const delayMin = Number.isFinite(minutes) ? minutes : (prior >= 1 ? 5 : 10);
  round.snoozes = prior + 1;
  round.askedAgain = true;
  round.next = now + delayMin * 60000;
  return delayMin;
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
  const {BrowserWindow, ipcMain, screen, shell} = require('electron');
  const file = path.join(directory, 'rounds.json');
  const rounds = readFile(directory, 'rounds.json', {});
  const save = () => {
    fs.writeFileSync(file + '.tmp', JSON.stringify(rounds));
    fs.renameSync(file + '.tmp', file);
  };
  let window;
  let active;
  let handledClose = false;

  function tick() {
    if (main.isDestroyed() || window) return;
    const times = readFile(directory, 'temizlik.json', {times: defaultTimes}).times;
    const count = Object.keys(rounds).length;
    const next = due(Date.now(), Array.isArray(times) ? times : defaultTimes, rounds)[0];
    if (count !== Object.keys(rounds).length) save();
    if (!next) return;
    active = next.id;
    handledClose = false;
    const area = screen.getDisplayMatching(main.getBounds()).workArea;
    const width = Math.min(area.width, 460);
    const height = Math.min(area.height, 260);
    window = new BrowserWindow({
      parent: main, modal: false, alwaysOnTop: true, width, height, x: area.x + area.width - width,
      y: area.y + area.height - height, autoHideMenuBar: true, show: false,
      webPreferences: {
        preload: path.join(__dirname, 'clean-preload.js'), sandbox: true,
        contextIsolation: true, nodeIntegration: false,
      },
    });
    window.webContents.setWindowOpenHandler(() => ({action: 'deny'}));
    window.webContents.on('will-navigate', event => event.preventDefault());
    window.once('ready-to-show', () => {
      if (!window) return;
      if (Number(next.snoozes || 0) > 0) window.show();
      else window.showInactive();
      try { shell.beep(); } catch (_) {}
    });
    window.once('closed', () => {
      if (!handledClose && active && rounds[active] && !complete(rounds[active])) {
        snooze(rounds[active], Date.now());
        save();
      }
      window = null;
      handledClose = false;
    });
    window.loadFile(path.join(__dirname, 'clean.html'));
  }

  ipcMain.removeHandler('gallus-clean');
  ipcMain.handle('gallus-clean', (event, action) => {
    if (!window || event.sender !== window.webContents || event.senderFrame !== window.webContents.mainFrame) return;
    const round = rounds[active];
    if (!round) return;
    if (action === 'init') {
      const snoozes = Number(round.snoozes || 0);
      return {name: round.name, snoozes, askedAgain: snoozes > 0};
    }
    if (action === 'accept') {
      round.accepted = {at: Date.now()};
      handledClose = true;
      save();
      window.close();
      return;
    }
    if (action === 'remind') {
      round.remindedAt = Date.now();
      const minutes = snooze(round, Date.now(), 5);
      handledClose = true;
      save();
      try { shell.beep(); } catch (_) {}
      setTimeout(() => { try { window?.close(); } catch (_) {} }, 60);
      return {minutes};
    }
    if (action === 'beep') {
      try { shell.beep(); } catch (_) {}
      return {ok: true};
    }
    if (action === 'close') {
      const minutes = snooze(round, Date.now());
      handledClose = true;
      save();
      window.close();
      return {minutes};
    }
  });
  tick();
  const timer = setInterval(tick, 1000);
  main.once('closed', () => clearInterval(timer));
}

module.exports = {due, complete, snooze, listConfirmations, start};
