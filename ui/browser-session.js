(() => {
  'use strict';

  const token = new URLSearchParams(location.hash.slice(1)).get('token');
  if (!token) return;

  const page = Array.from(crypto.getRandomValues(new Uint8Array(16)),
    value => value.toString(16).padStart(2, '0')).join('');
  let sequence = 0;
  let heartbeat;

  function report(active) {
    return fetch('/api/browser-session', {
      method: 'POST',
      keepalive: true,
      headers: {'Content-Type': 'application/json', 'X-SSH-Manager-Token': token},
      body: JSON.stringify({page, sequence: ++sequence, active}),
    }).then(response => response.ok ? response.json() : null).catch(() => null);
  }

  window.addEventListener('pageshow', () => {
    clearInterval(heartbeat);
    heartbeat = setInterval(() => report(true), 25000);
    report(true).then(session => {
      if (session?.managed === false) clearInterval(heartbeat);
    });
  });

  window.addEventListener('pagehide', () => {
    clearInterval(heartbeat);
    report(false);
  });
})();
