'use strict';
/*
 * Test-play driver for /play.
 *
 * One page, two sockets: /renderer.js keeps painting the arena from its own
 * read-only viewer socket (unchanged, exactly what OBS uses), and this script
 * opens a second socket as the operator so it can takeover / aim / power /
 * fire. Nothing here is a second renderer and nothing here touches the ledger:
 * takeover, aim, power, fire and release never reach the coin path, so a test
 * shot costs nothing.
 *
 * Credentials, in order:
 *   1. ?op=<token> on the page URL, the same token the console accepts. It is
 *      read once and stripped from the address bar before /renderer.js is even
 *      parsed, so it never lands in a referer or in history.
 *   2. the Google session, when the page is opened from the console's link:
 *      GET /control?format=json (OAuth-gated, mints a single-use ticket per
 *      session) and claim the one it offers.
 * Both are sent as the socket's first frame, never on the upgrade URL, so the
 * token never reaches an access log.
 */
(() => {
  const $ = (id) => document.getElementById(id);

  // ---- credential -------------------------------------------------------
  const query = new URLSearchParams(location.search);
  // The token may arrive in the fragment instead (?op= from the console's
  // test-play link), which keeps it out of the request line, Referer and logs.
  const fragment = new URLSearchParams(location.hash.replace(/^#/, ''));
  const TOKEN = query.get('op') || fragment.get('op') || '';
  let TICKET = null;                                  // {id, ticket} once claimed
  if (TOKEN) {
    try { history.replaceState(null, '', location.pathname); } catch (e) { /* file:// */ }
  }

  const TANKS = ['A', 'B'];
  const NOTICE_MS = 4000;

  let ws = null;
  let open = () => ws !== null && ws.readyState === WebSocket.OPEN;
  let role = 'viewer';
  let state = {};                                     // last 0x03 frame
  let mine = null;                                    // tank this page drives
  let mineSetAt = 0;                                  // when the takeover reply landed
  let notice = { text: '', kind: 'note', until: 0 };
  let sendTimer = null, queued = null;
  let lastLocal = 0, dragging = false;
  let retry = 0;

  // ---- controls ---------------------------------------------------------
  const aimInput = $('aim'), powerInput = $('power');
  const aimOut = $('aim-out'), powerOut = $('power-out');

  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const aimValue = () => clamp(Math.round(Number(aimInput.value) || 90), 2, 178);
  const powerValue = () => clamp(Math.round(Number(powerInput.value) || 55), 10, 100);

  const driving = () =>
    mine !== null && state.takeover === mine && !state.paused && !state.finished;
  const myTurn = () =>
    driving() && state.phase === 'AIMING' && state.turn === mine;
  const other = () => (mine === 1 ? 0 : 1);
  const tankName = (i) => (i === 1 ? 'B' : 'A');

  /* Why a control would do nothing, in the operator's words. The game's own
     refusal reason is shown by the reply handler instead; this is only the
     reason this page knows before sending anything. */
  function hint() {
    if (!open()) return 'not connected to the game yet';
    if (role !== 'operator') return 'this page is not an operator socket';
    if (state.paused) return 'the operator paused the match';
    if (state.finished) return 'the match is over';
    if (mine === null) return 'pick tank A or B to drive it';
    if (state.takeover !== mine) {
      return typeof state.takeover === 'number'
        ? 'tank ' + tankName(state.takeover) + ' is held elsewhere'
        : 'not driving: press tank A or B';
    }
    if (state.phase !== 'AIMING') return 'waiting for the round (' + (state.phase || '?') + ')';
    if (typeof state.turn === 'number' && state.turn !== mine) {
      return 'waiting for tank ' + tankName(other());
    }
    return 'ready: aim, set power, fire';
  }

  function say(text, kind) {
    notice = { text: text, kind: kind || 'note', until: performance.now() + NOTICE_MS };
    render();
  }

  // ---- socket -----------------------------------------------------------
  function connect() {
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    try { ws = new WebSocket(scheme + '//' + location.host + '/game'); } catch (e) {
      render();
      return;
    }
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => {
      retry = 0;
      if (TOKEN) {
        ws.send(JSON.stringify({ t: 'auth', token: TOKEN }));
      } else if (TICKET) {
        ws.send(JSON.stringify({ t: 'auth', session: TICKET.id, ticket: TICKET.ticket }));
        TICKET = null;                                 // single use: never resend
      } else {
        claimSession();
      }
      render();
    };
    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') { onReply(ev.data); return; }
      const buf = new Uint8Array(ev.data);
      if (buf.length && buf[0] === 0x03) onState(buf.subarray(1));
    };
    ws.onclose = () => {
      ws = null;
      render();
      const wait = Math.min(250 * Math.pow(2, retry++), 4000);
      setTimeout(connect, wait);
    };
    ws.onerror = () => { try { ws.close(); } catch (e) { /* ignore */ } };
  }

  /* The console's own path: the server mints a one-time ticket for a signed-in
     session, and this page claims the one it is offered. No secret is ever put
     in the URL, the page or storage. */
  function claimSession() {
    fetch('/control?format=json', { headers: { Accept: 'application/json' }, credentials: 'same-origin' })
      .then((res) => res.json())
      .then((body) => {
        const list = (body && body.sessions) || [];
        if (!list.length) { say('no session offered: open /play?op=<token>', 'refused'); return; }
        TICKET = { id: list[0].id, ticket: list[0].ticket };
        if (open()) ws.send(JSON.stringify({ t: 'auth', session: TICKET.id, ticket: TICKET.ticket }));
        TICKET = null;
      })
      .catch(() => say('not signed in: open /play?op=<token>', 'refused'));
  }

  function onReply(text) {
    let msg = null;
    try { msg = JSON.parse(text); } catch (e) { return; }
    if (!msg || typeof msg !== 'object') return;
    if (typeof msg.operator === 'boolean') {           // auth answer
      role = msg.operator ? 'operator' : 'viewer';
      if (role !== 'operator') {
        say(msg.ok ? 'socket is a viewer, not an operator' : 'operator token refused', 'refused');
      }
      render();
      return;
    }
    if (msg.ok === false) {
      // The game's exact reason, never a silent no-op: "refused:not-aiming".
      say('refused:' + (msg.reason || 'unknown') +
          (msg.phase ? ' · phase ' + msg.phase : '') +
          (typeof msg.turn === 'number' ? ' · turn ' + tankName(msg.turn) : ''), 'refused');
      if (msg.cmd === 'takeover') { mine = null; render(); }
      return;
    }
    // Operator replies carry no "cmd" for takeover/release (they are the
    // console's own commands), so their shape is the discriminator.
    if (typeof msg.takeover === 'number') {            // takeover accepted
      mine = msg.takeover;
      mineSetAt = performance.now();
      clearNotice();
      adoptLiveValues();
      render();
      return;
    }
    if (Object.prototype.hasOwnProperty.call(msg, 'takeover') && msg.takeover === null) {
      mine = null;                                     // release accepted (or match restart)
      clearNotice();
      render();
      return;
    }
    if (msg.cmd === 'fire') { say('fired ' + aimValue() + '° / ' + powerValue() + '%', 'note'); return; }
    if (msg.cmd === 'aim' || msg.cmd === 'power') clearNotice();
  }

  function clearNotice() { notice = { text: '', kind: 'note', until: 0 }; }

  function onState(bytes) {
    let next = null;
    try { next = JSON.parse(new TextDecoder().decode(bytes)); } catch (e) { return; }
    if (!next || typeof next !== 'object') return;
    state = next;
    // The server is the truth about who holds the seat: if a match restarted or
    // another console released the tank, this page stops claiming it. A frame
    // already in flight when the takeover landed must not undo it, hence the
    // short grace window.
    if (mine !== null && state.takeover !== mine &&
        performance.now() - mineSetAt > 800) mine = null;
    render();
  }

  // ---- commands ---------------------------------------------------------
  function send(payload) {
    if (!open()) { say('not connected to the game yet', 'refused'); return false; }
    if (role !== 'operator') { say('this page is not an operator socket', 'refused'); return false; }
    ws.send(JSON.stringify(payload));
    return true;
  }

  function sendControl(kind) {
    if (!driving()) { say(hint(), 'note'); return; }
    // Fire is the one command this page refuses to send out of turn: a shot for
    // the wrong tank is unrecoverable. Aim and power are harmless — the game
    // answers "refused:not-aiming" and stages nothing — so they still go out and
    // their refusal is shown, which is how an operator learns why the dials are
    // dead.
    if (kind === 'fire' && !myTurn()) { say(hint(), 'note'); return; }
    const msg = { t: kind, i: mine };
    if (kind === 'aim' || kind === 'power' || kind === 'fire') {
      msg.a = aimValue();
      msg.p = powerValue();
    }
    lastLocal = performance.now();
    send(msg);
  }

  /* A drag emits dozens of input events per second; the game takes one aim per
     frame, so the page coalesces them and sends the last one. */
  function queueControl(kind) {
    queued = kind;
    if (sendTimer) return;
    sendTimer = setTimeout(() => {
      sendTimer = null;
      const kind2 = queued;
      queued = null;
      if (kind2) sendControl(kind2);
    }, 120);
  }

  function fire() {
    // Requirement: never send fire for the wrong tank and never fire when the
    // game is not waiting on this one. The reason is shown, not swallowed.
    if (!myTurn()) { say(hint(), 'note'); return; }
    sendControl('fire');
  }

  function take(index) {
    if (!open() || role !== 'operator') { say(hint(), 'refused'); return; }
    send({ t: 'takeover', i: index });
  }

  function release() {
    if (!open()) { say('not connected', 'refused'); return; }
    if (mine === null && typeof state.takeover !== 'number') {
      say('nothing to release', 'note'); return;
    }
    send({ t: 'release' });
  }

  function adoptLiveValues() {
    if (typeof state.aim === 'number') aimInput.value = String(state.aim);
    if (typeof state.power === 'number') powerInput.value = String(state.power);
    lastLocal = 0;
  }

  // ---- drawing ----------------------------------------------------------
  function render() {
    const liveAim = typeof state.aim === 'number' && mine !== null && state.turn === mine;
    const livePower = typeof state.power === 'number' && mine !== null && state.turn === mine;

    $('s-phase').textContent = state.phase || '-';
    $('s-turn').textContent = typeof state.turn === 'number' ? 'tank ' + tankName(state.turn) : '-';
    $('s-bots').textContent = Array.isArray(state.bots)
      ? state.bots.map((on, i) => tankName(i) + ' ' + (on ? 'bot' : 'human')).join(' · ')
      : '-';
    $('s-aim').textContent = liveAim ? state.aim + '°' : '-';
    $('s-power').textContent = livePower ? state.power + '%' : '-';

    aimOut.textContent = (liveAim ? state.aim : aimValue()) + '°';
    aimOut.dataset.live = liveAim ? 'true' : 'false';
    powerOut.textContent = (livePower ? state.power : powerValue()) + '%';
    powerOut.dataset.live = livePower ? 'true' : 'false';

    // The link flag is read off the socket at paint time, never carried in a
    // separate variable: a socket that closed between frames must not leave the
    // page claiming it is connected.
    const up = open();
    document.body.dataset.link = up ? 'up' : 'down';

    const banner = $('banner');
    if (!up) {
      banner.dataset.driving = 'off';
      banner.textContent = 'test play · reconnecting to the game';
    } else if (mine !== null && state.takeover === mine) {
      banner.dataset.driving = 'true';
      banner.textContent = 'test play · you are driving tank ' + tankName(mine) + ' · no coins spent';
    } else {
      banner.dataset.driving = 'false';
      banner.textContent = 'test play · watching · press tank A or B to drive';
    }

    $('take-a').setAttribute('aria-pressed', mine === 0 ? 'true' : 'false');
    $('take-b').setAttribute('aria-pressed', mine === 1 ? 'true' : 'false');

    const msgEl = $('s-msg');
    const fresh = notice.text && performance.now() < notice.until;
    msgEl.textContent = fresh ? notice.text : hint();
    msgEl.dataset.kind = fresh ? notice.kind : 'note';

    const canOperate = open() && role === 'operator';
    const ready = canOperate && myTurn();
    $('fire').disabled = !ready;
    $('release').disabled = !canOperate;
    $('take-a').disabled = !canOperate;
    $('take-b').disabled = !canOperate;

    // Keep the slider on the tank's own aim while the player is not moving it.
    if (liveAim && !dragging && !sendTimer && performance.now() - lastLocal > 500) {
      aimInput.value = String(state.aim);
      powerInput.value = String(state.power);
    }
  }

  // ---- wiring -----------------------------------------------------------
  $('take-a').addEventListener('click', () => take(0));
  $('take-b').addEventListener('click', () => take(1));
  $('release').addEventListener('click', release);
  $('fire').addEventListener('click', fire);

  for (const dir of ['aim-down', 'aim-up']) {
    $(dir).addEventListener('click', () => {
      const step = Number($(dir).dataset.step);
      aimInput.value = String(clamp(aimValue() + step, 2, 178));
      queueControl('aim');
      render();
    });
  }
  for (const dir of ['power-down', 'power-up']) {
    $(dir).addEventListener('click', () => {
      const step = Number($(dir).dataset.step);
      powerInput.value = String(clamp(powerValue() + step, 10, 100));
      queueControl('power');
      render();
    });
  }

  for (const el of [aimInput, powerInput]) {
    el.addEventListener('pointerdown', () => { dragging = true; });
    el.addEventListener('pointerup', () => { dragging = false; });
    el.addEventListener('change', () => { dragging = false; });
    el.addEventListener('input', () => {
      lastLocal = performance.now();
      queueControl(el === aimInput ? 'aim' : 'power');
      render();
    });
  }

  // Arrow keys: left/right walk the aim a degree, up/down move power by 5. The
  // native range stepping is suppressed so one key press is exactly one step.
  document.addEventListener('keydown', (ev) => {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    const t = ev.target;
    if (t && (t.tagName === 'INPUT' && t.type !== 'range' || t.tagName === 'TEXTAREA')) return;
    let el = null, delta = 0;
    if (ev.key === 'ArrowLeft') { el = aimInput; delta = -1; }
    else if (ev.key === 'ArrowRight') { el = aimInput; delta = 1; }
    else if (ev.key === 'ArrowUp') { el = powerInput; delta = 5; }
    else if (ev.key === 'ArrowDown') { el = powerInput; delta = -5; }
    else return;
    ev.preventDefault();
    const lo = el === aimInput ? 2 : 10, hi = el === aimInput ? 178 : 100;
    el.value = String(clamp((Number(el.value) || (el === aimInput ? 90 : 55)) + delta, lo, hi));
    queueControl(el === aimInput ? 'aim' : 'power');
    render();
  });

  render();
  connect();
})();
