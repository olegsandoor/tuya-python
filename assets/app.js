'use strict';

(() => {
  const el = id => document.getElementById(id);
  const fragment = new URLSearchParams(location.hash.slice(1));
  const tokenPattern = /^[a-f0-9]{64}$/i;
  const seedNumber = value => {
    if (typeof value !== 'string' || !/^\d{1,8}$/.test(value)) return null;
    const number = Number(value);
    return number <= 0xffffff ? number : null;
  };
  const launchedToken = fragment.get('token');
  let token = tokenPattern.test(launchedToken ?? '') ? launchedToken : null;
  let seed = token ? seedNumber(fragment.get('seed')) : null;

  try {
    if (token) {
      sessionStorage.setItem('tuya-python-token', token);
      sessionStorage.removeItem('tuya-python-seed');
      if (seed !== null) sessionStorage.setItem('tuya-python-seed', String(seed));
    } else {
      const saved = sessionStorage.getItem('tuya-python-token');
      if (tokenPattern.test(saved ?? '')) {
        token = saved;
        seed = seedNumber(sessionStorage.getItem('tuya-python-seed'));
      }
    }
  } catch (_) {
    // The launcher fragment still authorizes the current page if storage is unavailable.
  }
  if (location.hash) history.replaceState(null, '', location.pathname + location.search);

  let state = {
    connected: false, unlocked: false, switching: false,
    message: 'Подключите адаптер ASUS.', error: false, keyMessage: '',
  };
  let reachable = false;
  let connecting = false;
  let changingKey = false;
  let localError = null;
  let revision = 0;
  let pending = 0;
  let actions = Promise.resolve();
  let pageClosed = false;
  let pollTimer;
  let pageGeneration = 0;
  const controls = document.querySelectorAll('[data-command], #brightness');
  const lampStatus = {
    waiting: 'Ждём сигнал лампы.',
    seen: 'Лампа в эфире.',
    silent: 'Нет свежего сигнала лампы.',
  };

  function writeText(element, text) {
    if (element.textContent !== text) element.textContent = text;
  }

  function render() {
    const switching = connecting || state.switching;
    const badge = el('connection-status');
    writeText(badge, state.connected ? 'ASUS подключён' : 'ASUS не подключён');
    badge.dataset.state = state.connected ? 'ready' : '';
    el('connect-usb').hidden = state.connected;
    el('connect-usb').disabled = !reachable || switching;
    el('disconnect-usb').hidden = !state.connected;
    el('disconnect-usb').disabled = !reachable || switching;
    el('key').disabled = !reachable || state.unlocked || changingKey;
    el('prepare').disabled = el('key').disabled;
    el('forget').disabled = !reachable || !state.unlocked || changingKey;
    for (const control of controls) {
      control.disabled = !reachable || !state.connected || !state.unlocked || switching;
    }
    const keyStatus = el('key-status');
    const status = el('status');
    const keyError = localError?.location === 'key';
    const statusError = localError?.location === 'status';
    writeText(keyStatus, keyError ? localError.text : state.keyMessage);
    keyStatus.classList.toggle('error', keyError);
    writeText(status, statusError ? localError.text : state.message);
    status.classList.toggle('error', statusError || state.error);
    writeText(el('lamp-status'), reachable ? lampStatus[state.availability] ?? '' : '');
  }

  async function request(action, body, keepalive = false) {
    const headers = {Authorization: 'Bearer ' + token};
    const options = {headers, cache: 'no-store', credentials: 'omit', keepalive};
    if (body !== undefined) {
      headers['Content-Type'] = 'application/json';
      options.method = 'POST';
      options.body = JSON.stringify(body);
    }

    let response, result;
    try {
      response = await fetch('/api/' + action, options);
      result = await response.json();
    } catch (_) {
      throw new Error('Помощник Python недоступен.');
    }
    if (!response.ok) throw new Error(result.error || 'Помощник не выполнил запрос.');
    return result;
  }

  function mutate(action, body, errorLocation = 'status') {
    revision++;
    pending++;
    const operation = actions.then(async () => {
      if (pageClosed) return false;
      localError = null;
      try {
        state = await request(action, body);
        reachable = true;
        return true;
      } catch (error) {
        localError = {location: errorLocation, text: error.message};
        return false;
      }
    });
    actions = operation.finally(() => {
      pending--;
      if (!pageClosed) render();
    });
    return actions;
  }

  async function poll() {
    if (pageClosed) return;
    const generation = pageGeneration;
    if (!pending) {
      const snapshotRevision = revision;
      try {
        const snapshot = await request('status');
        if (revision === snapshotRevision) {
          state = snapshot;
          reachable = true;
        }
      } catch (error) {
        if (revision === snapshotRevision) {
          reachable = false;
          localError = {location: 'status', text: error.message, polling: true};
        }
      }
      if (reachable && localError?.polling) localError = null;
      if (!pageClosed) render();
    }
    if (!pageClosed && generation === pageGeneration) pollTimer = setTimeout(poll, 250);
  }

  async function changeConnection(connect) {
    connecting = true;
    render();
    const done = await mutate(connect ? 'connect' : 'disconnect', connect ? {seed} : {});
    if (done && connect && state.connected) {
      seed = null;
      try { sessionStorage.removeItem('tuya-python-seed'); } catch (_) {}
    }
    connecting = false;
    render();
  }

  async function unlock() {
    if (el('prepare').disabled) return;
    const field = el('key');
    const value = field.value;
    field.value = '';
    changingKey = true;
    render();
    await mutate('key', {key: value}, 'key');
    changingKey = false;
    render();
  }

  el('connect-usb').addEventListener('click', () => changeConnection(true));
  el('disconnect-usb').addEventListener('click', () => changeConnection(false));
  el('prepare').addEventListener('click', unlock);
  el('key').addEventListener('keydown', event => { if (event.key === 'Enter') unlock(); });
  el('forget').addEventListener('click', async () => {
    el('key').value = '';
    changingKey = true;
    render();
    await mutate('forget', {});
    changingKey = false;
    render();
  });
  document.querySelectorAll('[data-command]').forEach(button => {
    button.addEventListener('click', () => void mutate('send', {kind: button.dataset.command}));
  });
  const brightness = el('brightness');
  brightness.addEventListener('input', () => { el('brightness-value').value = brightness.value + '%'; });
  brightness.addEventListener('change', () => void mutate('send', {
    kind: 'brightness', percent: Number(brightness.value),
  }));
  window.addEventListener('pagehide', () => {
    pageClosed = true;
    pageGeneration++;
    revision++;
    clearTimeout(pollTimer);
    if (token) void request('close-panel', {}, true).catch(() => {});
  });
  window.addEventListener('pageshow', event => {
    if (event.persisted && pageClosed && token) {
      pageClosed = false;
      void poll();
    }
  });
  if (token) void poll();
  else localError = {location: 'status', text: 'Откройте панель через помощник Python.'};
  render();
})();
