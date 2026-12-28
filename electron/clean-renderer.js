'use strict';

let audioCtx = null;
function playBipBip(count = 2) {
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!audioCtx) audioCtx = new Ctx();
    if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
    const n = Math.max(1, Math.min(4, Number(count) || 2));
    const start = audioCtx.currentTime + 0.02;
    for (let i = 0; i < n; i++) {
      const t0 = start + i * 0.29;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = 'square';
      osc.frequency.setValueAtTime(1850, t0);
      gain.gain.setValueAtTime(0.001, t0);
      gain.gain.exponentialRampToValueAtTime(0.18, t0 + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.001, t0 + 0.18);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start(t0);
      osc.stop(t0 + 0.19);
    }
  } catch (_) {}
}

const okBtn = document.getElementById('ok');
const doBtn = document.getElementById('do');
const closeBtn = document.getElementById('close');
const titleEl = document.getElementById('title');
const descEl = document.getElementById('desc');

closeBtn.onclick = () => clean('close');
okBtn.onclick = () => clean('accept');
doBtn.onclick = () => {
  doBtn.disabled = true;
  okBtn.disabled = true;
  closeBtn.disabled = true;
  playBipBip(2);
  descEl.textContent = 'Bip bip! Lütfen temizliği yapın. 5 dakika sonra tekrar sorulacak.';
  setTimeout(() => clean('remind'), 680);
};

clean('init').then(({name, snoozes = 0, askedAgain = false}) => {
  if (askedAgain) {
    titleEl.textContent = name + ' temizliği yapıldı mı?';
    descEl.textContent = 'Temizlik uyarısı ' + snoozes + ' kez ertelendi. Temizlik tamamlandı mı?';
    closeBtn.textContent = '5 dk sonra tekrar sor';
    playBipBip(3);
  } else {
    titleEl.textContent = name + ' temizliği';
    descEl.textContent = 'Temizliği tamamladığınızda işaretleyin.';
    closeBtn.textContent = '10 dk sonra tekrar sor';
    playBipBip(2);
  }
});
