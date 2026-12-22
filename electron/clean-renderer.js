'use strict';

document.getElementById('close').onclick = () => clean('close');
document.getElementById('ok').onclick = () => clean('accept');
clean('init').then(({name}) => {
  document.getElementById('title').textContent = name + ' temizliği';
});
