/* tanktok overlay client: shared by /turn, /roster and /shells.
 *
 * Live: connects to ws(s)://host/game and reads 0x03 STATE frames (protocol.py).
 * Viewer names, credits and badges come from the state's turn_viewer / viewers /
 * shell_menu keys, which the server treats as sticky overlay state. The bundled
 * demo roster is only drawn when no 0x03 frame ever arrived (or ?demo=1), never
 * because a frame happens to carry no viewer fields. ?n=14 lengthens it to 14
 * seated per team.
 */
'use strict';
(() => {
  const params = new URLSearchParams(location.search);
  const page = document.body.dataset.page || '';
  const dec = new TextDecoder();
  let demoMode = true;

  const text = (id, v) => {
    const n = document.getElementById(id);
    if (n) n.textContent = v;
  };
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  /* ---------------------------------------------------------------- demo -- */
  const FIXTURE = {
    0: [
      ['MARCUS', 6, true, false],
      ['NOCTURNE_42', 0, false, false],
      ['HAVOC_BOT', 4, false, true],
      ['xX_dark_matter_sniper_9000_of_doom_XX', 2, false, false],
      ['tamsin', 10, false, false],
      ['little_owl', 1, false, false],
    ],
    1: [
      ['VESPER', 3, false, false],
      ['kilo_actual', 8, false, false],
      ['RUSTLINE', 0, false, false],
      ['mira', 5, false, false],
      ['packrat', 2, false, false],
      ['ghost_of_marrow', 7, false, false],
    ],
  };
  const FILLER = ['ember', 'sparrow', 'quietstorm', 'vandal', 'northwind', 'cinder',
    'bramble', 'tessellate', 'halcyon', 'rustbelt', 'moth', 'signal_loss',
    'glasshouse', 'ferrous', 'lanternfish', 'hollowpoint', 'tin_roof', 'marrow'];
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

  function demoModel(perTeam) {
    const n = clamp(perTeam || 6, 1, 20);
    const teams = [0, 1].map((team) => FIXTURE[team].slice(0, n).map((f, i) => ({
      name: f[0], credits: f[1], follower: f[2], bot: f[3], team, seat: i + 1,
      up: i === 0, alive: true,
    })));
    for (const team of [0, 1]) {
      let i = teams[team].length;
      while (teams[team].length < n) {
        teams[team].push({
          name: FILLER[(i + team * 7) % FILLER.length] + '_' + (i + 1),
          credits: (i * 3 + team) % 11, follower: false, bot: false,
          team, seat: i + 1, up: false, alive: true,
        });
        i++;
      }
    }
    return {
      demo: true,
      round: 3,
      wins: [2, 1],
      modeLabel: 'TWO TEAMS',
      ffa: false,
      phase: 'aiming',
      teams,
      current: teams[0][0],
      aim: 62,
      power: 70,
      hearts: [[3, 3], [2, 3]],
      clock: { seconds: 24, total: 30 },
      shellMenu: {
        gifter: 'MARCUS', team: 0, seconds: 18, total: 20, page: 1,
        shells: SHELLS,
      },
    };
  }

  /* ------------------------------------------------------------ live read -- */
  function normViewer(v, i, team) {
    return {
      name: String(v.name || v.nickname || 'VIEWER'),
      credits: clamp(Number(v.credits || 0) | 0, 0, 10),
      follower: !!(v.follower || v.is_follower),
      bot: !!(v.bot || v.is_bot),
      team, seat: Number(v.seat || i + 1),
      up: !!(v.up || v.current),
    };
  }

  /* ------------------------------------------------------------ clock sync -- */
  /* The bridge stamps every payload with its own epoch clock (now) and, during a
   * turn, an absolute deadline (turn_ends_at). A frame can only ever arrive late,
   * so (now - Date.now()) is never more than the true offset: it is the offset
   * spoiled by however long that frame was in flight or sat in the server's
   * sticky state. The largest value seen is therefore the tightest bound, and it
   * works whatever the browser's clock says. A frame that is fresher than every
   * one before it can only move the estimate forward in time, so the countdown
   * may shorten on a correction but never lengthen.
   *
   * The countdown is always (deadline - serverNow), never a duration copied off
   * a frame, so a repeated, late or dropped frame cannot move it. */
  const clockSync = { offset: null, server: null };
  function serverNow(st) {
    if (st && typeof st.now === 'number') {
      const raw = st.now - Date.now();
      /* A step back of more than 5s is a restart or an NTP step on the server,
       * not flight time: re-seed instead of holding the old offset. */
      if (clockSync.server != null && st.now < clockSync.server - 5000) clockSync.offset = raw;
      else if (clockSync.offset == null || raw > clockSync.offset) clockSync.offset = raw;
      if (clockSync.server == null || st.now > clockSync.server) clockSync.server = st.now;
    }
    return clockSync.offset == null ? Date.now() : Date.now() + clockSync.offset;
  }

  /* The bridge adds viewer fields to the 0x03 JSON; nothing here is required. */
  function fromState(st) {
    const roster = Array.isArray(st.viewers) ? st.viewers
      : Array.isArray(st.roster) ? st.roster : null;
    /* A frame with no viewer fields is still live truth (the bridge has simply
     * published no roster yet), so it must NOT fall back to the demo fixture:
     * only a page that never saw a 0x03 frame uses the demo. */
    const teams = [[], []];
    (roster || []).forEach((v, i) => {
      const raw = v.team;
      const team = raw === 1 || raw === 'B' || raw === 'b' ? 1 : 0;
      teams[team].push(normViewer(v, i, team));
    });
    const current = st.turn_viewer ? normViewer(st.turn_viewer, 0, 0) : null;
    const tanks = Array.isArray(st.tanks) ? st.tanks : [];
    const hearts = [0, 1].map((t) => {
      const tk = tanks.find((x) => Number(x.team) === t || x.index === t);
      return tk ? [Number(tk.hp) || 0, Number(tk.max_hp) || 3] : [0, 0];
    });
    /* null = no turn running (payload absent); 0 = expired and holds at 00.
     * A deadline is skew-proof only once the server's own clock has been
     * measured (`now` in the payload); against an older bridge that sends no
     * `now`, the relative seconds are the only thing that is safe to trust. */
    const serverMs = serverNow(st);
    const synced = clockSync.offset != null && typeof st.now === 'number';
    const endsAt = synced && typeof st.turn_ends_at === 'number' ? st.turn_ends_at : null;
    let seconds = null;
    if (endsAt != null) seconds = (endsAt - serverMs) / 1000;
    else if (typeof st.turn_seconds === 'number') seconds = st.turn_seconds;
    const rawTotal = st.turn_total != null ? st.turn_total
      : st.turn_seconds_total != null ? st.turn_seconds_total
        : st.turn_duration != null ? st.turn_duration : null;
    const total = typeof rawTotal === 'number' && rawTotal > 0 ? rawTotal : 30;
    return {
      demo: false,
      round: Number(st.round) || 0,
      wins: Array.isArray(st.wins) ? st.wins : [0, 0],
      modeLabel: String(st.mode || '').toUpperCase(),
      ffa: !!(st.ffa || st.currency === 'likes'),
      phase: st.paused ? 'paused' : String(st.phase || ''),
      teams,
      current,
      aim: current && current.aim != null ? current.aim : null,
      power: current && current.power != null ? current.power : null,
      hearts,
      clock: { seconds: seconds == null ? null : clamp(seconds, 0, 60), total, endsAt },
      shellMenu: st.shell_menu || null,
      notice: st.notice || null,
    };
  }

  /* -------------------------------------------------------------- drawing -- */
  function hash(s) {
    let h = 2166136261;
    for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
    return h >>> 0;
  }
  function rng(seed) {
    let a = seed || 1;
    return () => {
      a |= 0; a = (a + 0x6d2b79f5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  /* 6x6 mirrored pixel blocks, 12px each: an identicon, not a face. */
  function identicon(canvas, name, team) {
    if (!canvas) return;
    const g = canvas.getContext('2d');
    const S = 72, N = 6, C = S / N;
    const r = rng(hash(name));
    g.imageSmoothingEnabled = false;
    g.fillStyle = team === 1 ? '#1a0f0a' : '#071619';
    g.fillRect(0, 0, S, S);
    const ink = team === 1
      ? ['#5c2f1d', '#c16a43', '#ff965a']
      : ['#1d5d4b', '#40ae90', '#5ae6a0'];
    for (let y = 0; y < N; y++) {
      for (let x = 0; x < N / 2; x++) {
        const v = Math.floor(r() * 7);
        if (!v) continue;
        g.fillStyle = ink[v >= 5 ? 2 : v >= 3 ? 1 : 0];
        g.fillRect(x * C, y * C, C, C);
        g.fillRect((N - 1 - x) * C, y * C, C, C);
      }
    }
    g.fillStyle = ink[1];
    g.fillRect(0, 0, S, 2);
    g.fillRect(0, S - 2, S, 2);
  }

  function heartMarkup(hp, max) {
    const total = Math.max(max || 0, 3);
    let out = '';
    for (let i = 0; i < total; i++) {
      out += i < hp ? '\u2665' : '<span class="lost">\u2665</span>';
    }
    return out;
  }

  function cellsMarkup(n, total, team) {
    let out = '';
    for (let i = 0; i < total; i++) out += `<i class="${i < n ? 'on' : ''}"></i>`;
    return out;
  }

  /* ------------------------------------------------------------- surfaces -- */
  /* endsAt is this page's performance.now() at the turn's deadline. gen counts
   * restarts (new turn, Rose, demo loop): the painted number is held monotone
   * inside one gen and may only jump when gen moves. */
  const clockEl = { endsAt: 0, total: 30, deadline: null, gen: 0, shown: null, shownGen: -1, none: false };
  let lastTurnKey = '';

  function startClock(seconds, total, deadline) {
    clockEl.none = false;
    clockEl.total = total || 30;
    clockEl.endsAt = performance.now() + (seconds == null ? 0 : seconds) * 1000;
    clockEl.deadline = deadline == null ? null : deadline;
    clockEl.gen += 1;
    clockEl.shown = null;
    buildSegments(document.getElementById('segs'), clockEl.total);
  }

  /* Re-anchor onto the latest truth without a restart: the deadline decides how
   * much is left, so this converges instead of accumulating a frame's delay. */
  function syncClock(seconds, total, deadline) {
    if (seconds == null) return;
    clockEl.total = total || clockEl.total;
    if (deadline != null) clockEl.deadline = deadline;
    const want = performance.now() + seconds * 1000;
    if (Math.abs(want - clockEl.endsAt) > 100) clockEl.endsAt = want;
  }

  function buildSegments(bar, total) {
    if (!bar) return;
    if (bar.childElementCount === total) return;
    bar.innerHTML = '';
    for (let i = 0; i < total; i++) bar.appendChild(document.createElement('i'));
  }

  function tickClock() {
    if (page !== 'turn') return;
    const timer = document.getElementById('timer');
    const bar = document.getElementById('segs');
    if (clockEl.none) {                              // no turn running: no clock at all
      text('secs', '--');
      if (timer) { timer.classList.remove('urgent'); timer.style.opacity = '0.45'; }
      if (bar) {
        for (let i = 0; i < bar.childElementCount; i++) bar.children[i].classList.add('off');
      }
      return;
    }
    if (timer) timer.style.opacity = '';
    const left = Math.max(0, (clockEl.endsAt - performance.now()) / 1000);
    /* Inside one turn the number may only fall: a correction, a duplicated or a
     * late frame must never rewind it. A new turn or a Rose bumps gen, and that
     * is the only thing allowed to make it jump up. */
    let shown = Math.ceil(left);
    if (clockEl.shownGen !== clockEl.gen) {
      clockEl.shownGen = clockEl.gen;
      clockEl.shown = shown;
    } else if (clockEl.shown == null || shown < clockEl.shown) {
      clockEl.shown = shown;
    }
    shown = clockEl.shown == null ? 0 : clockEl.shown;
    text('secs', String(shown).padStart(2, '0'));
    const urgent = left <= 10 && left > 0;
    if (timer) timer.classList.toggle('urgent', urgent);
    if (bar) {
      const lit = clockEl.total > 0 ? Math.ceil((left / clockEl.total) * bar.childElementCount) : 0;
      bar.classList.toggle('low', urgent);
      for (let i = 0; i < bar.childElementCount; i++) {
        bar.children[i].classList.toggle('off', i >= lit);
      }
    }
    if (left <= 0 && demoMode) startClock(24, 30);   // demo loops so it stays legible
  }

  function renderTurn(m) {
    const p = m.current;
    const panel = document.querySelector('.panel');
    const team = p ? p.team : 0;
    if (panel) panel.dataset.team = String(team);

    const seated = (m.teams[0] || []).length + (m.teams[1] || []).length;
    const paused = /paus/i.test(m.phase || '');
    if (!p) {
      text('name', paused ? 'PAUSED' : 'WAITING');
      text('turnLabel', paused ? 'PAUSED' : seated ? 'NO TURN' : 'NOBODY SEATED');
      text('phaseLabel', '');
    } else {
      text('name', p.name);
      text('turnLabel', team === 0 ? 'TEAM A' : 'TEAM B');
      text('phaseLabel', (m.phase || '').toUpperCase());
      const eb = document.getElementById('turnLabel');
      if (eb) eb.className = team === 0 ? 'team-a-label' : 'team-b-label';
    }
    const show = (id, on) => {
      const n = document.getElementById(id);
      if (!n) return;
      n.hidden = !on;
      n.style.display = on ? '' : 'none';
    };
    show('follow', !!(p && p.follower));
    show('bot', !!(p && p.bot));
    // In FFA the number is likes, not coins: the label and badge say so.
    const ffa = !!m.ffa;
    text('creditsLabel', ffa ? 'LIKES · FFA' : 'TURN CREDITS');
    show('ffaBadge', ffa);

    text('round', String(m.round));
    const w = m.wins || [0, 0];
    const winsEl = document.getElementById('wins');
    if (winsEl) {
      winsEl.innerHTML = `<span class="t-a">A</span> ${esc(w[0])} <span class="dash">—</span> ${esc(w[1])} <span class="t-b">B</span>`;
    }
    text('aim', m.aim == null ? '\u2014' : m.aim + '\u00b0');
    text('power', m.power == null ? '\u2014' : m.power + '%');

    const hearts = m.hearts[team] || [0, 0];
    const hEl = document.getElementById('hearts');
    if (hEl) hEl.innerHTML = heartMarkup(hearts[0], hearts[1]);

    const credits = p ? p.credits : 0;
    const cEl = document.getElementById('credits');
    if (cEl) cEl.innerHTML = cellsMarkup(credits, 10, team);
    text('creditsNum', String(credits));
    identicon(document.getElementById('avatar'), p ? p.name : 'waiting', team);

    const c = m.clock || { seconds: null, total: 30, endsAt: null };
    const timer = document.getElementById('timer');
    if (c.seconds == null && c.endsAt == null) {
      clockEl.none = true;                 // no turn: draw no clock, not a frozen 30
      clockEl.endsAt = 0;
      clockEl.deadline = null;
      clockEl.total = c.total || 30;
      clockEl.gen += 1;
      clockEl.shown = null;
      lastTurnKey = '';
      if (timer) timer.style.opacity = '0.45';
    } else {
      clockEl.none = false;
      const key = [m.round, m.current ? m.current.name : ''].join('|');
      /* A different deadline is a genuinely different wait: a new turn, or the
       * same turn extended by Roses. Only that (or a new controller/round)
       * restarts the countdown; every other frame just re-anchors it. */
      const restart = key !== lastTurnKey || clockEl.endsAt === 0
        || (c.endsAt != null && c.endsAt !== clockEl.deadline);
      if (restart) {
        lastTurnKey = key;
        startClock(c.seconds, c.total, c.endsAt);
      } else {
        syncClock(c.seconds, c.total, c.endsAt);
      }
    }
    const demoTag = document.getElementById('demoTag');
    if (demoTag) demoTag.style.display = m.demo ? '' : 'none';
  }

  function barMarkup(n) {
    let out = '';
    for (let i = 0; i < 10; i++) out += `<i class="${i < n ? 'on' : ''}"></i>`;
    return out;
  }

  let rosterSig = '';
  function renderRoster(m) {
    text('rRound', 'ROUND ' + m.round);
    const ffa = !!m.ffa;
    text('modeLabel', (m.modeLabel || 'TWO TEAMS') + (ffa ? ' · FFA' : ''));
    // FFA labels: the same badge language, just telling the truth about money.
    const ffaBadge = document.getElementById('ffaBadge');
    if (ffaBadge) { ffaBadge.hidden = !ffa; ffaBadge.style.display = ffa ? '' : 'none'; }
    document.querySelectorAll('.empty .t2').forEach((n) => {
      n.textContent = ffa ? '1 LIKE SEATS YOU' : '1 COIN SEATS YOU';
    });
    document.querySelectorAll('.team-foot > span:first-child').forEach((n) => {
      n.textContent = ffa ? 'LIKES BANKED' : 'BANKED';
    });
    const demoTag = document.getElementById('demoTag');
    if (demoTag) demoTag.style.display = m.demo ? '' : 'none';

    const lists = [document.getElementById('listA'), document.getElementById('listB')];
    const totals = [0, 0];
    const sig = m.teams.map((players) => players.map((p) =>
      [p.name, p.credits, p.up ? 1 : 0, p.follower ? 1 : 0, p.bot ? 1 : 0].join(':')
    ).join(',')).join('|');
    const rebuild = sig !== rosterSig;
    rosterSig = sig;

    [0, 1].forEach((team) => {
      const players = m.teams[team] || [];
      const next = players.find((p) => p.up && p.credits > 0) || players.find((p) => p.up);
      const host = lists[team];
      if (!host) return;
      players.forEach((p) => { totals[team] += p.credits; });
      if (rebuild) {
        const track = host.querySelector('.track');
        if (track) {
          track.innerHTML = players.map((p, i) => {
            const up = next && p.name === next.name;
            const bar = barMarkup(p.credits);
            return `<div class="row${up ? ' up' : ''}${p.credits ? '' : ' off'}">
              <span class="mark">${up ? '\u25b6' : ''}</span>
              <span class="idx">${String(i + 1).padStart(2, '0')}</span>
              <span class="mid">
                <span class="nm"><span class="txt" title="${esc(p.name)}">${esc(p.name)}</span>${
                  p.follower ? '<span class="tick">\u2713</span>' : ''}${
                  p.bot ? '<span class="bot">BOT</span>' : ''}</span>
                <span class="bar">${bar}</span>
              </span>
              <span class="cr${p.credits ? '' : ' zero'}">${p.credits}</span>
            </div>`;
          }).join('');
        }
      }
      const empty = host.querySelector('.empty');
      if (empty) empty.hidden = players.length * 44 > host.clientHeight - 60;
      const count = document.querySelector('.team[data-team="' + team + '"] .tc');
      if (count) count.textContent = players.length + ' SEATED';
      const foot = document.querySelector('.team[data-team="' + team + '"] .tt');
      if (foot) foot.textContent = String(totals[team]);
    });

    const nextPlayer = [0, 1].map((t) => (m.teams[t] || []).find((p) => p.up))[0]
      || m.current || { name: '\u2014', credits: 0, team: 0 };
    text('nextTeam', nextPlayer.team === 1 ? 'B' : 'A');
    const nt = document.getElementById('nextTeam');
    if (nt) nt.className = 'team ' + (nextPlayer.team === 1 ? 't-b' : 't-a');
    text('nextName', nextPlayer.name);
    const unit = ffa ? (nextPlayer.credits === 1 ? ' LIKE' : ' LIKES')
      : (nextPlayer.credits === 1 ? ' TURN' : ' TURNS');
    text('nextCredit', nextPlayer.credits + unit);

    startAutoScroll(lists[0]);
    startAutoScroll(lists[1]);
  }

  const scrollers = new WeakMap();
  function startAutoScroll(box) {
    if (!box || scrollers.has(box)) return;
    let y = 0, dir = 1, hold = 1;
    const id = setInterval(() => {
      const track = box.querySelector('.track');
      if (!track) return;
      const max = track.offsetHeight - box.clientHeight;
      if (max < 44) { track.style.transform = ''; y = 0; dir = 1; return; }
      if (hold > 0) { hold--; return; }
      y += dir * 44;
      if (y >= max) { y = max; dir = -1; hold = 2; }
      else if (y <= 0) { y = 0; dir = 1; hold = 2; }
      track.style.transform = 'translateY(' + (-y) + 'px)';
    }, 1800);
    scrollers.set(box, id);
  }

  let shellKey = '';

  /* A permanent OBS source: with no menu open the page paints nothing at all,
     so it can sit in the scene all stream. The class is the only switch. */
  function setShellsOpen(open) {
    const panel = document.querySelector('.panel.shells');
    if (panel) panel.classList.toggle('on', !!open);
  }

  function renderShells(m) {
    const menu = m.shellMenu;
    const demoTag = document.getElementById('demoTag');
    if (demoTag) demoTag.style.display = m.demo ? '' : 'none';
    if (!menu) {
      setShellsOpen(false);
      shellKey = '';
      shellEndsAt = 0;
      const g = document.getElementById('grid');
      if (g) g.innerHTML = '';
      return;
    }
    const key = [menu.gifter, menu.page || 1, (menu.shells || []).length].join('|');
    setShellsOpen(true);
    if (key === shellKey) return;
    shellKey = key;
    text('gifter', menu.gifter);
    text('loads', 'LOADS ' + (Number(menu.team) === 1 ? 'TEAM B' : 'TEAM A') + ' \u00b7 ONE SHOT');
    const grid = document.getElementById('grid');
    const shells = (menu.shells && menu.shells.length ? menu.shells : SHELLS).slice(0, 9);
    if (grid) {
      grid.innerHTML = shells.map((s, i) => {
        const name = Array.isArray(s) ? s[0] : s.name;
        const glyph = Array.isArray(s) ? s[1] : (s.glyph || '\u25cf');
        const blurb = Array.isArray(s) ? (s[2] || '') : (s.blurb || '');
        return `<div class="shell">
          <span class="gl">${esc(glyph)}</span>
          <span class="txt"><span class="nm">${esc(name)}</span>${
            blurb ? `<span class="bl">${esc(blurb)}</span>` : ''}</span>
          <span class="key">${i + 1}</span>
        </div>`;
      }).join('');
    }
    const bar = document.getElementById('shellSegs');
    buildSegments(bar, menu.total || 20);
    const panel = document.querySelector('.panel');
    if (panel) panel.dataset.team = Number(menu.team) === 1 ? '1' : '0';
    text('shellSecs', String(Math.ceil(menu.seconds)).padStart(2, '0'));
    shellEndsAt = performance.now() + menu.seconds * 1000;
    shellTotal = menu.total || 20;
    setShellsOpen(true);
  }

  let shellEndsAt = 0, shellTotal = 20;
  function tickShells() {
    if (page !== 'shells' || !shellEndsAt) return;
    const left = Math.max(0, (shellEndsAt - performance.now()) / 1000);
    text('shellSecs', String(Math.ceil(left)).padStart(2, '0'));
    const bar = document.getElementById('shellSegs');
    if (bar) {
      const lit = Math.ceil((left / shellTotal) * bar.childElementCount);
      for (let i = 0; i < bar.childElementCount; i++) {
        bar.children[i].classList.toggle('off', i >= lit);
      }
      bar.classList.toggle('low', left <= 5);
    }
    if (left <= 0 && demoMode) shellEndsAt = performance.now() + 18000;
  }

  /* ---------------------------------------------------------------- apply -- */
  /* One short line for a paying viewer's outcome (capped gift, queued steal,
   * refund). Same channel and skin as the rest of the overlay, names the viewer
   * so it is addressed rather than a generic alert. */
  function renderNotice(n) {
    let el = document.getElementById('noticeLine');
    if (!n || !n.text) {
      if (el) {
        if (el.remove) el.remove();
        else if (el.parentNode) el.parentNode.removeChild(el);
      }
      return;
    }
    if (!el) {
      el = document.createElement('div');
      el.id = 'noticeLine';
      el.className = 'notice';
      document.body.appendChild(el);
    }
    el.textContent = n.text;
  }

  let currentModel = null;
  function apply(m) {
    currentModel = m;
    demoMode = !!m.demo;
    /* Notices belong on /turn, the persistent viewer frame. /shells is a
       menu-only broadcast source, so anything it paints outlives the menu: that
       page must never show a notice (passing null also drops a stale one). */
    renderNotice(page === 'turn' ? m.notice : null);
    if (page === 'turn') renderTurn(m);
    else if (page === 'roster') renderRoster(m);
    else if (page === 'shells') renderShells(m);
  }

  function startDemo() {
    /* /shells is a browser source that must stay blank on stream: its demo is
       opt-in (?demo=1) or offline-only, never a fallback when data is missing. */
    if (page === 'shells' && params.get('demo') !== '1' && location.protocol !== 'file:') {
      renderShells({ demo: false, shellMenu: null });
      return;
    }
    const m = demoModel(Number(params.get('n')) || 6);
    if (params.get('bot') === '1') {
      const bot = m.teams[0].concat(m.teams[1]).find((p) => p.bot);
      if (bot) { m.current = bot; m.aim = 44; m.power = 100; }
    }
    if (page === 'shells' && params.get('menu') === '0') m.shellMenu = null;
    apply(m);
  }

  /* ---------------------------------------------------------- live link -- */
  /* Never give up on the socket: a dropped game, nginx blip or OBS hiccup used
   * to freeze the panel for the rest of the stream. Retry forever, 1s -> 10s. */
  let liveEver = false;
  let reconnectMs = 1000;
  let reconnectTimer = null;

  function setStale(on) {
    let chip = document.getElementById('staleChip');
    if (!chip) {
      chip = document.createElement('span');
      chip.id = 'staleChip';
      chip.textContent = 'RECONNECTING';
      chip.style.cssText = 'position:fixed;top:10px;right:10px;z-index:50;'
        + 'font:600 11px/1 ui-monospace,SFMono-Regular,Menlo,monospace;'
        + 'letter-spacing:.12em;color:#f0c05a;background:#231b09;'
        + 'border:1px solid #6b5320;border-radius:3px;padding:5px 8px;';
      document.body.appendChild(chip);
    }
    /* /shells is a permanent broadcast source: a chip over a closed menu is
       noise on air, so it only shows there when a menu is actually up. */
    const shellsPanel = page === 'shells' ? document.querySelector('.panel.shells') : null;
    const chipAllowed = !(page === 'shells' && !(shellsPanel && shellsPanel.classList.contains('on')));
    chip.style.display = on && chipAllowed ? '' : 'none';
    const panel = document.querySelector('.panel');
    if (panel) panel.style.opacity = on ? '0.55' : '';
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    const wait = reconnectMs;
    reconnectMs = Math.min(reconnectMs * 2, 10000);
    reconnectTimer = setTimeout(() => { reconnectTimer = null; tryLive(); }, wait);
  }

  /* The bridge adds shell_menu to the 0x03 state; the rest of that frame is
     not needed here, so /shells must not wait for viewer fields to appear. */
  function shellState(st) {
    return {
      demo: false,
      round: Number(st.round) || 0,
      wins: Array.isArray(st.wins) ? st.wins : [0, 0],
      modeLabel: String(st.mode || '').toUpperCase(),
      ffa: !!(st.ffa || st.currency === 'likes'),
      phase: String(st.phase || ''),
      teams: [[], []],
      current: null,
      hearts: [[0, 0], [0, 0]],
      clock: { seconds: 0, total: 30 },
      shellMenu: st.shell_menu || st.shellMenu || null,
      notice: st.notice || null,
    };
  }

  function tryLive() {
    if (!location.host) { startDemo(); return; }
    let ws;
    try {
      ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://')
        + location.host + '/game');
    } catch (e) { scheduleReconnect(); return; }
    ws.binaryType = 'arraybuffer';
    ws.onmessage = (ev) => {
      if (typeof ev.data === 'string') return;
      const bytes = new Uint8Array(ev.data);
      if (!bytes.length || bytes[0] !== 3) return;
      let st;
      try { st = JSON.parse(dec.decode(bytes.subarray(1))); } catch (e) { return; }
      const m = page === 'shells' ? shellState(st) : fromState(st);
      if (!m) return;
      liveEver = true;
      reconnectMs = 1000;                // healthy link: back to the short wait
      setStale(false);
      apply(m);
    };
    /* onerror is always followed by onclose; handle the drop in one place. */
    ws.onerror = () => {};
    ws.onclose = () => {
      if (liveEver) setStale(true);      // keep the last real frame, marked stale
      else startDemo();                  // nothing ever arrived: fall back to demo
      scheduleReconnect();
    };
    setTimeout(() => { if (!liveEver) startDemo(); }, 1500);
  }

  /* ---------------------------------------------------------------- boot -- */
  if (page) {
    if (params.get('demo') === '1') startDemo();
    else tryLive();
    if (page === 'turn') {
      setInterval(tickClock, 100);
      tickClock();
    }
    if (page === 'shells') setInterval(tickShells, 100);
  }

  /* parse() is exposed for the clock tests: it turns a raw 0x03 state into the
   * model apply() paints, so a test can replay frames without a browser. */
  window.tanktokOverlay = { apply, demoModel, identicon, parse: fromState };
})();
