/* tanktok · portrait panes: the state all five panes read.
 *
 * Same wire as the landscape overlay: one WebSocket per browser source to
 * ws(s)://host/game, 0x03 = a UTF-8 JSON state frame (protocol.py). The parse
 * below is copied from web/overlay.js — that file drives the landscape sources
 * and belongs to another lane, so it is not imported or edited — keeping only
 * the fields a portrait pane actually draws.
 *
 * Differences from overlay.js that are deliberate:
 *   - No demo fallback on a silent socket. A pane that shows invented viewer
 *     names on air is worse than a pane that shows nothing. Demo is ?demo=1
 *     only.
 *   - Panes hide completely when their content is absent, so a scene can hold
 *     all five sources and stream for zero pixels.
 *   - state.layout is read here: {force: true, panes: {hud: false, ...}}.
 */
'use strict';
(() => {
  const params = new URLSearchParams(location.search);
  const dec = new TextDecoder();
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const pad2 = (n) => String(Math.max(0, Math.round(n))).padStart(2, '0');

  /* ------------------------------------------------------------ clock sync --
   * The bridge stamps each frame with its own clock (now) and, during a turn,
   * an absolute deadline. A frame only ever arrives late, so now - Date.now()
   * is the true offset spoiled by flight time; the largest value seen is the
   * tightest bound. Countdowns read (deadline - serverNow), never a duration
   * off a frame, so a repeated or dropped frame cannot move them. */
  const sync = { offset: null, server: null };
  function serverNow(st) {
    if (st && typeof st.now === 'number') {
      const raw = st.now - Date.now();
      if (sync.server != null && st.now < sync.server - 5000) sync.offset = raw;
      else if (sync.offset == null || raw > sync.offset) sync.offset = raw;
      sync.server = st.now;
    }
    return sync.offset == null ? Date.now() : Date.now() + sync.offset;
  }

  /* ------------------------------------------------------------------ parse -- */
  function normViewer(v, i, team) {
    return {
      name: String(v.name || v.nickname || 'VIEWER'),
      credits: clamp(Number(v.credits || 0) | 0, 0, 10),
      coins: Math.max(0, Number(v.coins != null ? v.coins : v.wallet) || 0),
      follower: !!(v.follower || v.is_follower),
      bot: !!(v.bot || v.is_bot),
      team, seat: Number(v.seat || i + 1),
      up: !!(v.up || v.current),
    };
  }

  function fromState(st) {
    /* The operator's demo switch rides the state frame as st.layout.demo. Every
       pane then draws the same obviously-fake frame ?demo=1 draws, while the live
       layout toggles are kept so the operator can still arrange sources on it.
       st.demo is still honoured for older frames. */
    const demo = !!(st && (st.demo === true ||
      (st.layout && st.layout.demo === true)));
    if (demo) {
      const layout = st.layout;
      st = demoState();
      if (layout) st.layout = layout;
      st.demo = true;
    }

    const roster = Array.isArray(st.viewers) ? st.viewers
      : Array.isArray(st.roster) ? st.roster : null;
    const teams = [[], []];
    (roster || []).forEach((v, i) => {
      const raw = v.team;
      const team = raw === 1 || raw === 'B' || raw === 'b' ? 1 : 0;
      teams[team].push(normViewer(v, i, team));
    });
    /* Credits decide who is worth a row when the list is full; join order
       breaks ties, and the seat number still reads true. */
    teams.forEach((t) => t.sort((x, y) => y.credits - x.credits || x.seat - y.seat));

    const tv = st.turn_viewer;
    const current = tv ? normViewer(tv, 0,
      tv.team === 1 || tv.team === 'B' || tv.team === 'b' ? 1 : 0) : null;
    /* The turn marker belongs to the player, not to a field the bridge may or
       may not send: match the turn viewer against the roster by name + team. */
    if (current) {
      for (const team of teams) {
        for (const p of team) {
          if (!p.up && p.team === current.team && p.name === current.name) p.up = true;
        }
      }
    }

    const tanks = Array.isArray(st.tanks) ? st.tanks : [];
    const hearts = [0, 1].map((t) => {
      const tk = tanks.find((x) => Number(x.team) === t || x.index === t);
      return tk ? [Number(tk.hp) || 0, Number(tk.max_hp) || 3] : [0, 0];
    });

    /* Wind is signed: positive pushes right. Absent is not calm - it is
       unknown, and the HUD hides the token rather than claiming a still day. */
    /* The shell loaded for this turn. A bare number is accepted so a bridge
       that only knows the index still reaches the panes. */
    const shraw = st.selected_shell != null ? st.selected_shell : st.shell;
    const selectedShell = shraw == null ? null
      : typeof shraw === 'object'
        ? { n: Number(shraw.n != null ? shraw.n : shraw.index) || 0, name: String(shraw.name || '') }
        : { n: Number(shraw) || 0, name: '' };

    const wraw = st.wind != null ? st.wind : st.wind_force;
    const wind = wraw == null || !Number.isFinite(Number(wraw)) ? null : Number(wraw);

    /* The shot on the gun: aim is degrees (integer), power is 0..100. Absent is
       null, never zero - the HUD prints a dim dash rather than inventing a shot. */
    const aim = st.aim == null || !Number.isFinite(Number(st.aim))
      ? null : Math.round(Number(st.aim));
    const power = st.power == null || !Number.isFinite(Number(st.power))
      ? null : Math.round(clamp(Number(st.power), 0, 100));

    /* A banner is the game shouting one thing for a moment ("TARGET
       DESTROYED"). It is not state, so it carries its own text and team. */
    const evraw = st.event || st.banner || null;
    const event = !evraw ? null
      : typeof evraw === 'object' ? {
        text: String(evraw.text || ''), team: evraw.team,
        kind: String(evraw.kind || 'banner'), id: evraw.id != null ? String(evraw.id) : '',
        ms: Number(evraw.ms) || 0,
      }
        : { text: String(evraw), team: null, kind: 'banner', id: '', ms: 0 };

    const serverMs = serverNow(st);
    const synced = sync.offset != null && typeof st.now === 'number';
    const endsAt = synced && typeof st.turn_ends_at === 'number' ? st.turn_ends_at : null;
    let seconds = null;
    if (endsAt != null) seconds = (endsAt - serverMs) / 1000;
    else if (typeof st.turn_seconds === 'number') seconds = st.turn_seconds;

    const rawTotal = st.turn_total != null ? st.turn_total
      : st.turn_seconds_total != null ? st.turn_seconds_total
        : st.turn_duration != null ? st.turn_duration : null;
    const total = typeof rawTotal === 'number' && rawTotal > 0 ? rawTotal : 30;

    /* A notice is {text, ...} from the bridge; a bare string is accepted too so
       a hand-written frame still lands. No notice field clears a stale one. */
    const notice = st.notice && typeof st.notice === 'object' ? st.notice
      : typeof st.notice === 'string' && st.notice ? { text: st.notice } : null;

    return {
      demo,
      round: Number(st.round) || 0,
      wins: Array.isArray(st.wins) ? st.wins : [0, 0],
      modeLabel: String(st.mode || '').toUpperCase(),
      ffa: !!(st.ffa || st.currency === 'likes'),
      phase: st.paused ? 'paused' : String(st.phase || ''),
      teams,
      current,
      hearts,
      wind,
      aim,
      power,
      event,
      selectedShell,
      map: st.map ? String(st.map) : null,
      clock: { seconds: seconds == null ? null : clamp(seconds, 0, 60), total, endsAt },
      shellMenu: st.shell_menu || st.shellMenu || null,
      notice,
      layout: st.layout && typeof st.layout === 'object' ? st.layout : null,
      rules: st.rules && typeof st.rules === 'object' ? st.rules : null,
      /* Two states, not three: true, false, and "the bridge said nothing". The
         ticker is on unless something explicitly mutes it, so an absent flag
         must not read as false. There is no second rules view to open. */
      rulesTicker: st.rules_ticker == null ? null : st.rules_ticker === true,
    };
  }

  /* Seconds left on the turn right now. Deadline when the bridge gave one,
     otherwise the frame's own seconds (frozen, but never wrong). */
  function secsLeft(m) {
    if (!m || !m.clock) return null;
    if (m.clock.endsAt != null) return clamp((m.clock.endsAt - serverNow(null)) / 1000, 0, 60);
    return m.clock.seconds;
  }

  const PHASE = {
    aiming: 'AIMING', firing: 'IN FLIGHT', flight: 'IN FLIGHT',
    resolve: 'LANDING', resolved: 'LANDING', paused: 'PAUSED',
    roundover: 'ROUND OVER', over: 'MATCH OVER', lobby: 'WAITING',
  };
  function phaseLabel(m) {
    if (!m) return '';
    const k = String(m.phase || '').toLowerCase().replace(/[\s_-]/g, '');
    return PHASE[k] || String(m.phase || '').toUpperCase();
  }

  /* ------------------------------------------------------------------- demo -- */
  const SHELLS = [
    ['EVENT HORIZON', '\u25cd', 'drags all in, then collapses'],
    ['PHASE SHIFT', '\u2726', 'blinks across, carpet-bombs'],
    ['ARMAGEDDON', '\u2737', 'twelve shells from the sky'],
    ['TECTONIC FURY', '\u224b', 'a fissure races the land'],
    ['QUANTUM ECHO', '\u25ce', 'six bounces, then a cluster'],
    ['FOXFIRE', '\u2727', 'bursts into nine wisps'],
    ['HARDLIGHT LANCE', '\u2550', 'straight beam, ignores wind'],
    ['PARADOX', '\u2298', 'a mirror twin splits centre'],
    ['ATOMIC BREATH', '\u273a', 'hurls every tank away'],
  ];

  const FIXTURE = {
    0: [['MARCUS', 6], ['NOCTURNE', 0], ['HAVOC_BOT', 4],
      ['xX_dark_matter_sniper_9000_of_doom_XX', 2], ['tamsin', 10], ['little_owl', 1],
      ['moth', 3], ['signal_loss', 0]],
    1: [['VESPER', 3], ['kilo_actual', 8], ['RUSTLINE', 0], ['mira', 5],
      ['packrat', 2], ['ghost_of_marrow', 7], ['ferrous', 1], ['tin_roof', 4]],
  };

  function demoState() {
    /* Four a side seats the eight-row roster the players pane is drawn for. */
    const n = clamp(Number(params.get('n')) || 4, 1, 8);
    const solo = params.get('solo');
    const viewers = [];
    for (const team of [0, 1]) {
      FIXTURE[team].slice(0, n).forEach(([name, credits], i) => {
        viewers.push({ name, credits, coins: 40 + credits * 24 + i * 7, team, seat: i + 1,
          bot: params.get('bot') === '1' && team === 0 && i === 0 });
      });
    }
    const me = viewers[0];

    /* A demo event, so every kind the notice line can take has a still. */
    const ev = params.get('event') || solo;
    const event = ev === 'hit'
      ? { text: 'DIRECT HIT \u00b7 MARCUS \u22121', team: 0, kind: 'hit', id: 'h7', ms: 1400 }
      : ev === 'banner'
        ? { text: 'TARGET DESTROYED', team: 0, kind: 'banner', id: 'b3' }
        : { text: 'ROUND 3 \u00b7 CRATER RUN', team: null, kind: 'intro', id: 'i3', ms: 3000 };

    return {
      round: 3,
      wins: [2, 1],
      mode: 'two teams',
      phase: params.get('phase') || 'aiming',
      viewers,
      turn_viewer: { name: me.name, team: 0, credits: me.credits, bot: me.bot },
      turn_seconds: 24,
      wind: params.get('wind') === 'none' ? null : Number(params.get('wind') || 2),
      /* The demo shot on the gun, so AIM and POWER read filled, not dashed. */
      aim: params.get('aim') === 'none' ? null : Number(params.get('aim') || 38),
      power: params.get('power') === 'none' ? null : Number(params.get('power') || 72),
      /* ?solo=<kind> leaves one source standing, so a still of the notice line
         shows the line it is meant to show. */
      event: !solo || solo === 'hit' || solo === 'banner' || solo === 'intro' ? event : null,
      selected_shell: !solo || solo === 'shell' ? { n: 6, name: 'FOXFIRE' } : null,
      map: !solo || solo === 'intro' ? 'CRATER RUN' : null,
      turn_total: 30,
      tanks: [{ team: 0, hp: 3, max_hp: 3 }, { team: 1, hp: 2, max_hp: 3 }],
      /* A demo frame is live play unless the caller asks for the picker, so
         ?demo=1 shows the panes and ?demo=1&open=1 shows the menu that takes
         their place. */
      shell_menu: params.get('open') === '1' ? {
        gifter: 'MARCUS', team: 0, seconds: 18, total: 20, page: 1,
        shells: SHELLS.map(([name, glyph, blurb]) => ({ name, glyph, blurb })),
      } : null,
      notice: !solo || solo === 'notice' ? { text: '@MARCUS your Future Encounter is queued' } : null,
      rules_ticker: params.get('open') !== '1',
    };
  }

  /* ------------------------------------------------------------------ boot -- */
  let tagEl = null;
  function tagText(page) {
    if (tagEl) tagEl.textContent = page + ' \u00b7 ' + innerWidth + '\u00d7' + innerHeight;
  }

  function boot(page, opts) {
    /* ?empty=1 is the zero-pixel capture: no socket, no render, nothing on
       screen. It exists so the empty state can be proven, not guessed. */
    if (params.get('empty') === '1') return;

    const has = opts.has || (() => true);
    const forceLocal = params.get('layout') === '1';
    const demoOn = params.get('demo') === '1';

    tagEl = document.createElement('div');
    tagEl.className = 'pane-tag';
    document.body.appendChild(tagEl);
    tagText(page);

    let cur = null;

    function view(m) {
      const L = (m && m.layout) || {};
      const allowed = !(L.panes && L.panes[page] === false);
      const frame = allowed && (forceLocal || L.force === true);
      return { frame, on: allowed && (frame || !!has(m)) };
    }

    function paint(m) {
      cur = m;
      const v = view(m);
      document.body.classList.toggle('on', v.on);
      document.body.classList.toggle('is-layout', v.frame);
      tagText(page);
      if (v.on) opts.render(m || {});
    }

    addEventListener('resize', tagText);

    setInterval(() => {
      if (!cur) return;
      /* Visibility is re-asked, not just re-painted: a pane can run out of
         content between frames (a notice past its hold, a menu that expired)
         and must go to zero pixels on its own. */
      const v = view(cur);
      document.body.classList.toggle('on', v.on);
      if (v.on && opts.tick) opts.tick(cur);
    }, 100);

    /* Local layout mode paints its frame and name before any state arrives, so
       an operator arranging sources while the bridge is down can still see what
       each box is. A real frame replaces it the moment one is parsed. */
    if (forceLocal) paint({});

    if (demoOn) {
      const m = fromState(demoState());
      m.demo = true;
      paint(m);
      if (opts.tick) opts.tick(m);
      return;
    }

    let retry = 1000;
    function later() {
      setTimeout(connect, retry);
      retry = Math.min(retry * 2, 10000);
    }
    function connect() {
      if (!location.host) return;
      let ws;
      try {
        ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://')
          + location.host + '/game');
      } catch (e) { later(); return; }
      ws.binaryType = 'arraybuffer';
      ws.onmessage = (ev) => {
        if (typeof ev.data === 'string') return;
        const bytes = new Uint8Array(ev.data);
        if (!bytes.length || bytes[0] !== 0x03) return;
        let st;
        try { st = JSON.parse(dec.decode(bytes.subarray(1))); } catch (e) { return; }
        retry = 1000;
        paint(fromState(st));
        if (opts.tick) opts.tick(cur);
      };
      ws.onerror = () => {};
      ws.onclose = () => { later(); };
    }
    connect();
  }

  window.TankTok = {
    params, esc, clamp, pad2, fromState, secsLeft, phaseLabel, boot,
    SHELLS, serverNow,
  };
})();
