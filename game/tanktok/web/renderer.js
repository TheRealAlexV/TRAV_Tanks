'use strict';
/*
 * tanktok panel renderer: a character-cell grid painted on a canvas with
 * square pixels. Ported from CanvasTerm (terminaltanks-site play.html,
 * lines 1264-1617), trimmed to the parts the game uses: half-block and
 * shape glyphs, no ANSI, no font loading, no external assets.
 *
 * The grid is whatever the 0x01 frame header says it is: cells are 6x12 px,
 * landscape is 120x33 (720x396, letterboxed 4 px at the top of the 720x405
 * browser source), and a portrait client is sent the battlefield only, 120x27
 * (720x324). There is no pinned row count; a full frame resizes the canvas and
 * the cell buffers. See web/index.html for the letterbox.
 */
(() => {
  const CW = 6, CHH = 12;
  const FONT = '10px monospace';
  const T = 1;                                  // line thickness at 6px cells
  const BLACK = 0x000000;

  const canvas = document.getElementById('panel');
  const ctx = canvas.getContext('2d', { alpha: false });

  let COLS = 0, ROWS = 0, W = 0, H = 0, cellCount = 0;
  let cp = new Uint32Array(0);
  let fg = new Uint32Array(0);
  let bg = new Uint32Array(0);
  let dirty = new Uint8Array(0);
  let anyDirty = false;
  let raf = 0;

  // The header's row count is the contract. Landscape keeps its 4 px top
  // letterbox inside the 405-px source; a 27-row portrait canvas is 324 px and
  // fills its own source, so it carries no offset.
  function resize(cols, rows) {
    if (cols === COLS && rows === ROWS) return;
    COLS = cols; ROWS = rows;
    W = cols * CW; H = rows * CHH; cellCount = cols * rows;
    canvas.width = W;
    canvas.height = H;
    canvas.style.marginTop = rows === 33 ? '4px' : '0px';
    ctx.imageSmoothingEnabled = false;        // a resize resets the context
    cp = new Uint32Array(cellCount).fill(32);
    fg = new Uint32Array(cellCount).fill(0);
    bg = new Uint32Array(cellCount).fill(BLACK);
    dirty = new Uint8Array(cellCount).fill(0);
    anyDirty = false;
    ctx.fillStyle = colour(BLACK);
    ctx.fillRect(0, 0, W, H);
  }

  const css = new Map();
  function colour(n) {
    let v = css.get(n);
    if (v === undefined) {
      if (css.size > 8000) css.clear();
      v = '#' + (n | 0x1000000).toString(16).slice(1);
      css.set(n, v);
    }
    return v;
  }
  function mix(a, b, t) {
    const r = (((a >> 16) & 255) * (1 - t) + ((b >> 16) & 255) * t) | 0;
    const g = (((a >> 8) & 255) * (1 - t) + ((b >> 8) & 255) * t) | 0;
    const bl = ((a & 255) * (1 - t) + (b & 255) * t) | 0;
    return (r << 16) | (g << 8) | bl;
  }

  // ---- wire decoding ---------------------------------------------------
  // 0x01 full: u8 cols, u8 rows, then 14-byte records.
  // 0x02 delta: 14-byte records from byte 1.
  // 0x03 state: UTF-8 JSON; the panel does not draw it.
  function applyRecords(dv, start, end) {
    const first = start;
    for (let p = first; p + 14 <= end; p += 14) {
      const x = dv.getUint16(p, true);
      const y = dv.getUint16(p + 2, true);
      if (x >= COLS || y >= ROWS) continue;
      const k = y * COLS + x;
      cp[k] = dv.getUint32(p + 4, true);
      fg[k] = (dv.getUint8(p + 8) << 16) | (dv.getUint8(p + 9) << 8) | dv.getUint8(p + 10);
      bg[k] = (dv.getUint8(p + 11) << 16) | (dv.getUint8(p + 12) << 8) | dv.getUint8(p + 13);
      dirty[k] = 1;
    }
    anyDirty = true;
  }

  // ---- sound effects ---------------------------------------------------
  // Every voice is built here from oscillators and a noise buffer: the page
  // carries no audio asset and the engine's null audio client is untouched.
  // Sounds are driven by transitions in the 0x03 state frames, never by a
  // timer, so an idle stream is silent.  The master gain pins the peak and a
  // hard four-voice cap drops a burst instead of letting it clip.
  const MASTER_GAIN = 0.25;
  const MAX_VOICES = 4;
  const MUTE_KEY = 'tanktok.sfx.muted';
  const dec = new TextDecoder();

  const sfx = (() => {
    let ctx = null, master = null, analyser = null, noise = null, buf = null;
    let muted = false;
    try { muted = localStorage.getItem(MUTE_KEY) === '1'; } catch (e) { muted = false; }
    let active = 0, peak = 0;
    // Opt-in measurement channel for the headless audio test: no production
    // path reads a query flag, and the title is only touched with ?sfxdebug=1.
    const DEBUG = typeof location !== 'undefined' &&
      /(?:^|[?&])sfxdebug=1(?:&|$)/.test(location.search || '');
    const BEAT = (() => {
      try {
        const url = new URLSearchParams(location.search).get('sfxbeat') || '';
        return /^https?:\/\//.test(url) ? url : '';
      } catch (e) { return ''; }
    })();
    const dbg = { sounds: {}, counts: {}, frames: 0, phase: '', captures: [] };
    function publish() {
      if (!DEBUG) return;
      const payload = {
        state: ctx ? ctx.state : 'none',
        peak: Number(peak.toFixed(4)),
        sounds: dbg.sounds,
        counts: dbg.counts,
        frames: dbg.frames,
        phase: dbg.phase,
      };
      try { document.title = JSON.stringify(payload); } catch (e) { /* ignore */ }
      if (BEAT) {
        try {
          fetch(BEAT, { method: 'POST', mode: 'no-cors',
                        body: JSON.stringify(payload) }).catch(() => {});
        } catch (e) { /* ignore */ }
      }
    }
    if (DEBUG && typeof setInterval === 'function') setInterval(publish, 100);

    function ensure() {
      if (ctx) return ctx;
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return null;
      try {
        ctx = new AC();
        master = ctx.createGain();
        master.gain.value = muted ? 0 : MASTER_GAIN;
        analyser = ctx.createAnalyser();
        analyser.fftSize = 2048;
        buf = new Float32Array(analyser.fftSize);
        master.connect(analyser);
        analyser.connect(ctx.destination);
        noise = ctx.createBuffer(1, Math.floor(ctx.sampleRate * 0.5), ctx.sampleRate);
        const data = noise.getChannelData(0);
        for (let i = 0; i < data.length; i++) data[i] = Math.random() * 2 - 1;
      } catch (e) {
        ctx = null;
        return null;
      }
      return ctx;
    }

    function resume() {
      const c = ensure();
      if (!c) return;
      if (c.state !== 'running') { try { c.resume(); } catch (e) { /* ignore */ } }
    }

    // A voice is one oscillator or one noise source.  Beyond four, the new
    // sound is dropped: overlapping state changes must not sum into a clip.
    function claim() {
      if (!ctx || active >= MAX_VOICES) return false;
      active += 1;
      return true;
    }
    function release() { if (active > 0) active -= 1; }

    function tone(type, f0, f1, t0, dur, level) {
      if (!claim()) return;
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = type;
      o.frequency.setValueAtTime(f0, t0);
      if (f1 !== f0) o.frequency.exponentialRampToValueAtTime(Math.max(1, f1), t0 + dur);
      g.gain.setValueAtTime(0.0001, t0);
      g.gain.exponentialRampToValueAtTime(Math.max(0.001, level), t0 + 0.008);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
      o.connect(g); g.connect(master);
      o.onended = release;
      o.start(t0); o.stop(t0 + dur + 0.02);
    }

    function burst(t0, dur, level, type, f0, f1) {
      if (!claim()) return;
      const s = ctx.createBufferSource();
      const f = ctx.createBiquadFilter();
      const g = ctx.createGain();
      s.buffer = noise; s.loop = true;
      f.type = type;
      f.frequency.setValueAtTime(f0, t0);
      f.frequency.exponentialRampToValueAtTime(Math.max(40, f1), t0 + dur);
      g.gain.setValueAtTime(Math.max(0.001, level), t0);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + dur);
      s.connect(f); f.connect(g); g.connect(master);
      s.onended = release;
      s.start(t0); s.stop(t0 + dur + 0.02);
    }

    function play(name, scale) {
      if (muted) return;
      const c = ensure();
      if (!c) return;
      if (c.state !== 'running') { resume(); return; }   // never queue behind a locked context
      if (DEBUG) {
        dbg.counts[name] = (dbg.counts[name] || 0) + 1;
        dbg.captures.push({ name, max: 0, end: Date.now() + 520 });
      }
      const t = c.currentTime + 0.005;
      if (name === 'fire') {
        tone('triangle', 130, 42, t, 0.26, 0.85);
        burst(t, 0.08, 0.5, 'highpass', 1200, 260);
      } else if (name === 'impact') {
        const k = Math.max(0.35, Math.min(1.4, Number(scale) || 1));
        burst(t, 0.26, 0.45 * k, 'lowpass', 1700, 180);
        tone('sine', 190, 45, t, 0.3, 0.7 * k);
      } else if (name === 'settle') {
        tone('triangle', 523.25, 523.25, t, 0.16, 0.32);
        tone('triangle', 783.99, 783.99, t + 0.17, 0.24, 0.28);
      } else if (name === 'gift') {
        const notes = [523.25, 659.25, 783.99, 1046.5];
        for (let i = 0; i < notes.length; i++) {
          tone('square', notes[i], notes[i], t + i * 0.07, 0.12, 0.16);
        }
      } else if (name === 'turn') {
        tone('sine', 920, 760, t, 0.045, 0.12);
      }
    }

    function setMuted(value) {
      muted = !!value;
      try { localStorage.setItem(MUTE_KEY, muted ? '1' : '0'); } catch (e) { /* ignore */ }
      if (master) master.gain.value = muted ? 0 : MASTER_GAIN;
      const btn = document.getElementById('sfx-toggle');
      if (btn) {
        btn.textContent = muted ? 'SFX OFF' : 'SFX ON';
        btn.setAttribute('aria-pressed', muted ? 'true' : 'false');
      }
    }

    function monitor() {
      if (!analyser) return;
      let framePeak = 0;
      try {
        analyser.getFloatTimeDomainData(buf);
        for (let i = 0; i < buf.length; i++) {
          const v = buf[i] < 0 ? -buf[i] : buf[i];
          if (v > framePeak) framePeak = v;
        }
      } catch (e) { return; }
      if (framePeak > peak) peak = framePeak;
      if (DEBUG && dbg.captures.length) {
        const now = Date.now();
        for (let i = dbg.captures.length - 1; i >= 0; i--) {
          const cap = dbg.captures[i];
          if (framePeak > cap.max) cap.max = framePeak;
          if (now >= cap.end) {
            dbg.sounds[cap.name] = Number(cap.max.toFixed(4));
            dbg.captures.splice(i, 1);
            if (!dbg.captures.length) peak = 0;   // quiet again since the last sound
            publish();
          }
        }
      }
    }
    // Measurement only: no production path reads the analyser, so the timer
    // does not run in OBS.  A timer, not requestAnimationFrame: a self-re-arming
    // rAF callback can starve the page in headless WebAudio clients.
    if (DEBUG && typeof setInterval === 'function') setInterval(monitor, 30);

    return {
      play, resume, setMuted,
      debug: DEBUG,
      isMuted: () => muted,
      peak: () => peak,
      debugFrame: (phase) => { if (DEBUG) { dbg.frames += 1; dbg.phase = String(phase || ''); publish(); } },
      clearPeak: () => { peak = 0; },
      state: () => (ctx ? ctx.state : 'none'),
      analyser: () => analyser,
      // A locked context is the only thing a browser autoplay policy can do;
      // the first pointer/key event and the first state frame both try.
      unlock: resume,
    };
  })();

  // The mute button is a debug affordance, not part of the broadcast: the
  // stream page is an OBS browser source, so a fixed button at the bottom
  // right would paint on the canvas (and inside the notice strip). Only
  // ?sfxdebug=1 draws it.
  const toggle = sfx.debug ? document.createElement('button') : null;
  if (toggle) {
    toggle.type = 'button';
    toggle.id = 'sfx-toggle';
    toggle.textContent = sfx.isMuted() ? 'SFX OFF' : 'SFX ON';
    toggle.setAttribute('aria-pressed', sfx.isMuted() ? 'true' : 'false');
    toggle.setAttribute('aria-label', 'sound effects');
    toggle.style.cssText =
      'position:fixed;right:6px;bottom:6px;z-index:20;margin:0;padding:2px 6px;' +
      'font:10px/1.2 monospace;color:#8fd6c8;background:rgba(0,0,0,.55);' +
      'border:1px solid #2b4a44;border-radius:3px;opacity:.4;cursor:pointer;' +
      'letter-spacing:.04em;';
    toggle.addEventListener('pointerenter', () => { toggle.style.opacity = '.9'; });
    toggle.addEventListener('pointerleave', () => { toggle.style.opacity = '.4'; });
    toggle.addEventListener('click', (e) => { e.stopPropagation(); sfx.setMuted(!sfx.isMuted()); });
    document.body.appendChild(toggle);
  }

  window.addEventListener('pointerdown', sfx.unlock, true);
  window.addEventListener('keydown', sfx.unlock, true);

  // State transitions: only a change between frames makes a sound, so the
  // 4 Hz heartbeat with identical state stays silent.  Every read is guarded;
  // a missing or malformed field must never throw out of the message handler.
  let prevState = null, lastEventId = '', lastTurnKey = '', lastChimeAt = 0;
  const GIFT_KINDS = { gift: 1, special: 1, shell: 1, effect: 1 };

  function observe(st) {
    const phase = typeof st.phase === 'string' ? st.phase : null;
    const turn = st.turn != null && Number.isFinite(Number(st.turn)) ? Number(st.turn) : null;
    const round = st.round != null && Number.isFinite(Number(st.round)) ? Number(st.round) : null;
    const finished = st.finished === true;
    const ev = st.event && typeof st.event === 'object' ? st.event : null;
    const evId = ev && ev.id != null ? String(ev.id) : '';
    const cur = { phase, turn, round, finished };

    if (!prevState) { prevState = cur; lastEventId = evId; return; }

    const power = Number(st.power);
    const effect = ev ? Number(ev.effect) : NaN;
    const shotScale = Number.isFinite(effect) ? (effect > 1 ? effect / 100 : effect)
      : Number.isFinite(power) ? power / 100 : 1;

    if (phase && phase !== prevState.phase) {
      if (phase === 'FLIGHT') sfx.play('fire');
      else if (phase === 'IMPACT') sfx.play('impact', shotScale);
      else if (phase === 'SETTLE') { chime(); }
      else if ((phase === 'RESULT' || phase === 'INTERLUDE') && prevState.phase !== 'SETTLE') {
        chime();
      }
    }
    if (finished && !prevState.finished) chime();

    if (ev && evId && evId !== lastEventId) {
      if (GIFT_KINDS[String(ev.kind || '').toLowerCase()]) sfx.play('gift');
    }
    if (evId && evId !== lastEventId) lastEventId = evId;

    // One soft tick per aiming change.  A repeated AIMING frame with the same
    // turn/round is not a change and makes no sound.
    if (turn != null && (phase === 'AIMING' || phase === 'AI_THINKING')) {
      const key = String(round) + '|' + String(turn) + '|' + phase;
      if (key !== lastTurnKey && (phase !== prevState.phase || turn !== prevState.turn)) {
        lastTurnKey = key;
        sfx.play('turn');
      }
    }
    prevState = cur;
  }

  function chime() {
    const now = Date.now();
    if (now - lastChimeAt < 700) return;   // SETTLE -> RESULT -> finished is one event
    lastChimeAt = now;
    sfx.play('settle');
  }

  function onState(bytes) {
    sfx.resume();                            // OBS/CEF allows this without a gesture
    let st;
    try { st = JSON.parse(dec.decode(bytes)); } catch (e) { return; }
    if (!st || typeof st !== 'object') return;
    try { sfx.debugFrame(st.phase); } catch (e) { /* ignore */ }
    try { observe(st); } catch (e) { /* a missing field must never silence the panel */ }
  }

  // Test/introspection handle: no consumer in the stream path reads it, and
  // the analyser measures the exact signal sent to the destination.
  window.TankTokSFX = sfx;

  function onMessage(ev) {
    if (!(ev.data instanceof ArrayBuffer)) return;
    const dv = new DataView(ev.data);
    if (dv.byteLength < 1) return;
    const type = dv.getUint8(0);
    if (type === 0x03) {
      onState(new Uint8Array(ev.data, 1));
      return;
    }
    if (type === 0x01) {
      if (dv.byteLength < 3) return;
      const cols = dv.getUint8(1), rows = dv.getUint8(2);
      if (!cols || !rows) return;
      resize(cols, rows);
      // Full repaint: every cell is in the record list, and the background is
      // wiped first so nothing from a previous frame survives.
      ctx.fillStyle = colour(BLACK);
      ctx.fillRect(0, 0, W, H);
      cp.fill(32); fg.fill(0); bg.fill(BLACK);
      applyRecords(dv, 3, dv.byteLength);
    } else if (type === 0x02) {
      if (!cellCount) return;                 // wait for the first full frame
      applyRecords(dv, 1, dv.byteLength);
    }
    schedule();
  }

  // ---- painting --------------------------------------------------------
  function schedule() {
    if (cellCount && !raf) raf = requestAnimationFrame(draw);
  }

  function draw() {
    raf = 0;
    if (!anyDirty) return;
    for (let k = 0; k < cellCount; k++) {
      if (dirty[k]) { dirty[k] = 0; paint(k); }
    }
    anyDirty = false;
  }

  function paint(k) {
    const x = (k % COLS) * CW;
    const y = ((k / COLS) | 0) * CHH;
    const c = cp[k], f = fg[k], b = bg[k];
    ctx.fillStyle = colour(b);
    ctx.fillRect(x, y, CW, CHH);
    if (c === 32 || c === 0) return;
    if (c === 0x2580) { ctx.fillStyle = colour(f); ctx.fillRect(x, y, CW, CHH >> 1); return; }
    if (c >= 0x2580 && c <= 0x259f) { block(c, x, y, f, b); return; }
    const box = BOX[c];
    if (box !== undefined) { boxGlyph(box, x, y, f); return; }
    if (shape(c, x, y, f)) return;
    ctx.fillStyle = colour(f);
    ctx.font = FONT;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'alphabetic';
    ctx.fillText(String.fromCodePoint(c), x + CW / 2, y + CHH * 0.76);
  }

  function block(c, x, y, f, b) {
    ctx.fillStyle = colour(f);
    if (c === 0x2588) ctx.fillRect(x, y, CW, CHH);
    else if (c === 0x2584) ctx.fillRect(x, y + (CHH >> 1), CW, CHH >> 1);
    else if (c >= 0x2581 && c <= 0x2587) { const h = Math.round(CHH * (c - 0x2580) / 8); ctx.fillRect(x, y + CHH - h, CW, h); }
    else if (c >= 0x2589 && c <= 0x258f) ctx.fillRect(x, y, Math.max(1, Math.round(CW * (0x2590 - c) / 8)), CHH);
    else if (c === 0x2590) ctx.fillRect(x + (CW >> 1), y, CW - (CW >> 1), CHH);
    else if (c === 0x2594) ctx.fillRect(x, y, CW, Math.max(1, CHH >> 3));
    else if (c === 0x2595) ctx.fillRect(x + CW - Math.max(1, CW >> 3), y, Math.max(1, CW >> 3), CHH);
    else if (c >= 0x2591 && c <= 0x2593) { ctx.fillStyle = colour(mix(b, f, (c - 0x2590) * 0.25)); ctx.fillRect(x, y, CW, CHH); }
    else if (c >= 0x2596 && c <= 0x259f) {
      const q = QUAD[c - 0x2596], hw = CW >> 1, hh = CHH >> 1;
      if (q & 1) ctx.fillRect(x, y, hw, hh);
      if (q & 2) ctx.fillRect(x + hw, y, CW - hw, hh);
      if (q & 4) ctx.fillRect(x, y + hh, hw, CHH - hh);
      if (q & 8) ctx.fillRect(x + hw, y + hh, CW - hw, CHH - hh);
    }
  }

  function boxGlyph(spec, x, y, f) {
    ctx.fillStyle = colour(f);
    if (spec === 'X') {
      ctx.strokeStyle = colour(f);
      ctx.lineWidth = T;
      ctx.beginPath();
      ctx.moveTo(x + 1, y + 1); ctx.lineTo(x + CW - 1, y + CHH - 1);
      ctx.moveTo(x + CW - 1, y + 1); ctx.lineTo(x + 1, y + CHH - 1);
      ctx.stroke();
      return;
    }
    const cx = x + (CW >> 1), cy = y + (CHH >> 1);
    const [l, r, u, d] = spec;
    const seg = (dir, w) => {
      if (!w) return;
      const th = w === 2 ? Math.max(2, T * 2) : T;
      const offs = w === 3 ? [-T, T] : [0];
      for (const o of offs) {
        if (dir === 'l') ctx.fillRect(x, cy - (th >> 1) + o, cx - x + (th >> 1) + 1, th);
        else if (dir === 'r') ctx.fillRect(cx - (th >> 1), cy - (th >> 1) + o, x + CW - cx + (th >> 1), th);
        else if (dir === 'u') ctx.fillRect(cx - (th >> 1) + o, y, th, cy - y + (th >> 1) + 1);
        else ctx.fillRect(cx - (th >> 1) + o, cy - (th >> 1), th, y + CHH - cy + (th >> 1));
      }
    };
    seg('l', l); seg('r', r); seg('u', u); seg('d', d);
  }

  function shape(c, x, y, f) {
    const cx = x + CW / 2, cy = y + CHH / 2, r = CW * 0.42;
    ctx.fillStyle = colour(f);
    ctx.strokeStyle = colour(f);
    ctx.lineWidth = Math.max(1, T);
    const poly = (pts, fill = true) => {
      ctx.beginPath();
      pts.forEach(([px, py], i) => (i ? ctx.lineTo(px, py) : ctx.moveTo(px, py)));
      ctx.closePath();
      fill ? ctx.fill() : ctx.stroke();
    };
    switch (c) {
      case 0x25cf: ctx.beginPath(); ctx.arc(cx, cy, r, 0, 6.2832); ctx.fill(); return true;
      case 0x25cb: ctx.beginPath(); ctx.arc(cx, cy, r - T / 2, 0, 6.2832); ctx.stroke(); return true;
      case 0x00b7: case 0x2022: ctx.beginPath(); ctx.arc(cx, cy, Math.max(1, CW * 0.14), 0, 6.2832); ctx.fill(); return true;
      case 0x25c6: poly([[cx, cy - r * 1.35], [cx + r, cy], [cx, cy + r * 1.35], [cx - r, cy]]); return true;
      case 0x25b2: poly([[cx, cy - r * 0.9], [cx + r, cy + r * 0.8], [cx - r, cy + r * 0.8]]); return true;
      case 0x25bc: poly([[cx, cy + r * 0.9], [cx + r, cy - r * 0.8], [cx - r, cy - r * 0.8]]); return true;
      case 0x25b6: case 0x25ba: poly([[cx + r, cy], [cx - r * 0.8, cy - r * 1.05], [cx - r * 0.8, cy + r * 1.05]]); return true;
      case 0x25c0: case 0x25c4: poly([[cx - r, cy], [cx + r * 0.8, cy - r * 1.05], [cx + r * 0.8, cy + r * 1.05]]); return true;
      case 0x2665: case 0x2661: {
        const s = CW * 0.9, hx = cx, hy = cy - s * 0.42;
        ctx.beginPath();
        ctx.moveTo(hx, hy + s * 0.34);
        ctx.bezierCurveTo(hx - s * 0.62, hy - s * 0.12, hx - s * 0.36, hy - s * 0.62, hx, hy - s * 0.18);
        ctx.bezierCurveTo(hx + s * 0.36, hy - s * 0.62, hx + s * 0.62, hy - s * 0.12, hx, hy + s * 0.34);
        ctx.translate(0, s * 0.62);
        c === 0x2665 ? ctx.fill() : ctx.stroke();
        ctx.setTransform(1, 0, 0, 1, 0, 0);
        return true;
      }
      case 0x2713:
        ctx.lineWidth = Math.max(1.5, T * 1.4);
        ctx.beginPath();
        ctx.moveTo(cx - r * 0.8, cy); ctx.lineTo(cx - r * 0.2, cy + r * 0.7); ctx.lineTo(cx + r * 0.9, cy - r * 0.8);
        ctx.stroke();
        return true;
      case 0x2605: {
        const pts = [];
        for (let i = 0; i < 10; i++) {
          const a = -Math.PI / 2 + i * Math.PI / 5, rr = i % 2 ? r * 0.45 : r * 1.1;
          pts.push([cx + Math.cos(a) * rr, cy + Math.sin(a) * rr * 1.05]);
        }
        poly(pts);
        return true;
      }
      case 0x2014: case 0x2013:
        ctx.fillRect(x, cy - (T >> 1), CW, Math.max(1, T));
        return true;
    }
    return false;
  }

  const QUAD = [4, 8, 1, 13, 9, 7, 11, 2, 6, 14];
  const BOX = (() => {
    const t = {};
    const L = (l, r, u, d) => [l, r, u, d];
    t[0x2500] = L(1, 1, 0, 0); t[0x254c] = L(1, 1, 0, 0); t[0x2501] = L(2, 2, 0, 0);
    t[0x2502] = L(0, 0, 1, 1); t[0x2503] = L(0, 0, 2, 2);
    t[0x250c] = L(0, 1, 0, 1); t[0x2510] = L(1, 0, 0, 1); t[0x2514] = L(0, 1, 1, 0); t[0x2518] = L(1, 0, 1, 0);
    t[0x251c] = L(0, 1, 1, 1); t[0x2524] = L(1, 0, 1, 1); t[0x252c] = L(1, 1, 0, 1); t[0x2534] = L(1, 1, 1, 0); t[0x253c] = L(1, 1, 1, 1);
    t[0x250f] = L(0, 2, 0, 2); t[0x2513] = L(2, 0, 0, 2); t[0x2517] = L(0, 2, 2, 0); t[0x251b] = L(2, 0, 2, 0);
    t[0x2550] = L(3, 3, 0, 0); t[0x2551] = L(0, 0, 3, 3); t[0x2554] = L(0, 3, 0, 3); t[0x2557] = L(3, 0, 0, 3);
    t[0x255a] = L(0, 3, 3, 0); t[0x255d] = L(3, 0, 3, 0);
    t[0x2560] = L(0, 3, 3, 3); t[0x2563] = L(3, 0, 3, 3); t[0x2566] = L(3, 3, 0, 3); t[0x2569] = L(3, 3, 3, 0); t[0x256c] = L(3, 3, 3, 3);
    t[0x256d] = L(0, 1, 0, 1); t[0x256e] = L(1, 0, 0, 1); t[0x2570] = L(0, 1, 1, 0); t[0x256f] = L(1, 0, 1, 0); t[0x2573] = 'X';
    return t;
  })();

  // ---- connection ------------------------------------------------------
  // Full repaint on every connect: OBS reloads the browser source when a scene
  // activates, and the server answers every connection with a 0x01 snapshot.
  // The render mode is per client and comes from the browser source URL:
  // /game is landscape, /game?portrait=1 gets the same live cells with text
  // blanked. Only portrait travels on the upgrade, never an operator token.
  // While retrying, the canvas keeps the last painted frame (never blanked).
  let backoff = 250;
  function connect() {
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const portrait = new URLSearchParams(location.search).get('portrait');
    const query = portrait === null ? '' : '?portrait=' + encodeURIComponent(portrait);
    const ws = new WebSocket(scheme + '//' + location.host + '/game' + query);
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => {
      backoff = 250;
      try { ws.send(JSON.stringify({ t: 'state' })); } catch (e) { /* ignore */ }
    };
    ws.onmessage = onMessage;
    ws.onclose = () => {
      const wait = backoff;
      backoff = Math.min(backoff * 2, 4000);
      setTimeout(connect, wait);
    };
    ws.onerror = () => { try { ws.close(); } catch (e) { /* ignore */ } };
  }

  // Paint the opaque background immediately so the first composited frame is
  // black, not transparent.
  ctx.fillStyle = colour(BLACK);
  ctx.fillRect(0, 0, W, H);
  connect();
})();
