'use strict';

(() => {
  const params = new URLSearchParams(location.hash.slice(1));
  const port = params.get('port') ?? '';
  const token = params.get('token') ?? '';
  if (!/^\d{1,5}$/.test(port) || Number(port) < 1 || Number(port) > 65535
      || !/^[a-f0-9]{64}$/i.test(token)) {
    document.getElementById('status').textContent = 'Запустите помощник Python, чтобы открыть панель.';
    return;
  }

  let done = false;
  function openPanel(seed) {
    if (done) return;
    done = true;
    clearTimeout(deadline);
    const fragment = new URLSearchParams({token});
    if (seed !== undefined) fragment.set('seed', String(seed));
    location.replace('http://127.0.0.1:' + Number(port) + '/#' + fragment);
  }

  const deadline = setTimeout(openPanel, 1000);
  try {
    const request = indexedDB.open('tuya-lamp-webusb-v1');
    request.onupgradeneeded = () => {
      request.transaction.abort();
      openPanel();
    };
    request.onerror = request.onblocked = () => openPanel();
    request.onsuccess = () => {
      const db = request.result;
      try {
        if (done || !db.objectStoreNames.contains('state')) {
          openPanel();
          return;
        }
        const saved = db.transaction('state', 'readonly').objectStore('state').get('lamp-counter');
        saved.onerror = () => openPanel();
        saved.onsuccess = () => {
          const value = saved.result;
          const counter = value?.lastCounter;
          const valid = value?.counterInitialized === true && Number.isInteger(counter)
            && counter >= 0 && counter <= 0xffffff;
          openPanel(valid ? counter : undefined);
        };
      } catch (_) {
        openPanel();
      } finally {
        db.close();
      }
    };
  } catch (_) {
    openPanel();
  }
})();
