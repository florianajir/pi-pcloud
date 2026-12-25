'use strict';

const connection = document.getElementById('connection');

if (connection) {
  const again = document.getElementById('check');
  const join = document.getElementById('join');
  let known;

  const show = (state) => {
    for (const message of connection.querySelectorAll('[data-state]')) {
      message.hidden = message.dataset.state !== state;
    }
  };

  // Traefik answers /inside only to an address it would let into a service.
  const check = async () => {
    let state = 'outside';
    try {
      const answer = await fetch('/inside', { cache: 'no-store', signal: AbortSignal.timeout?.(5000) });
      if (answer.status === 204) state = 'inside';
    } catch { /* No answer at all: not inside. */ }
    show(state);
    // Only on a change, so that it never closes steps someone has just opened.
    if (state !== known) {
      // Hiding the focused button would send the keyboard back to the top.
      if (document.activeElement === again) join.querySelector('summary').focus();
      join.open = state === 'outside';
      for (const element of connection.querySelectorAll('[data-away]')) {
        element.hidden = state === 'inside';
      }
    }
    known = state;
  };

  again.addEventListener('click', () => {
    show('checking');
    check();
  });
  // Back from the Tailscale app.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) check();
  });
  join.open = false;
  show('checking');
  check();
}

if (navigator.clipboard) {
  for (const button of document.querySelectorAll('[data-copy]')) {
    const [copy, copied] = button.children;
    button.hidden = false;
    button.addEventListener('click', async () => {
      await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent);
      copy.hidden = true;
      copied.hidden = false;
      setTimeout(() => {
        copy.hidden = false;
        copied.hidden = true;
      }, 2000);
    });
  }
}
