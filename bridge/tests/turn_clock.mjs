// The /turn countdown is a deadline, not a duration.
//   node --test bridge/tests/turn_clock.mjs
//
// overlay.js is loaded into a fake DOM, so the page's own code paints the number
// while the test controls both clocks: the server's (what the payload says) and
// the page's (performance.now + Date.now). That makes the cases that break a
// countdown cheap to stage: late frames, a frozen sticky payload, dropped frames,
// a reconnect, and a viewer whose clock is five minutes off.
//
// Set TANKTOK_OVERLAY to point the suite at a deployed copy of the page.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = fileURLToPath(new URL('../..', import.meta.url));
const SRC_PATH = process.env.TANKTOK_OVERLAY || `${ROOT}game/tanktok/web/overlay.js`;
const SRC = readFileSync(SRC_PATH, 'utf8');

/** Epoch ms the simulated server started at. Nothing depends on its value. */
const T0 = 1_700_000_000_000;
/** The page paints Math.ceil(left), so a correct clock may read up to 1s high. */
const TOL = 1.05;

const noop = () => {};

class El {
  constructor(tag = 'div') {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.style = {};
    this.dataset = {};
    this.className = '';
    this.hidden = false;
    this.offsetHeight = 0;
    this.clientHeight = 0;
    this._text = '';
    this._classes = new Set();
    const classes = this._classes;
    this.classList = {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)),
      contains: (c) => classes.has(c),
    };
  }
  get childElementCount() { return this.children.length; }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
  set innerHTML(v) { this.children = []; }
  get innerHTML() { return ''; }
  appendChild(c) { this.children.push(c); return c; }
  querySelector() { return null; }
  getContext() { return new Proxy({}, { get: () => noop }); }
  addEventListener() {}
}

/**
 * A /turn page running the real overlay.js in a fake DOM.
 *   skew — milliseconds the browser's Date.now() is off from the server's
 */
function createPage({ skew = 0 } = {}) {
  const els = new Map();
  const el = (id) => {
    if (!els.has(id)) els.set(id, new El());
    return els.get(id);
  };
  let elapsed = 0;
  const timers = [];
  const ctx = {
    console,
    TextDecoder,
    URLSearchParams,
    location: { search: '' },
    document: {
      body: { dataset: { page: 'turn' } },
      getElementById: (id) => el(id),
      querySelector: () => el('#panel'),
      createElement: (t) => new El(t),
    },
    performance: { now: () => elapsed },
    Date: new Proxy(Date, { get: (t, k) => (k === 'now' ? () => T0 + elapsed + skew : t[k]) }),
    setInterval: (fn) => { timers.push(fn); return timers.length; },
    clearInterval: noop,
    setTimeout: () => 0,
    requestAnimationFrame: noop,
    WebSocket: class { constructor() { this.readyState = 0; } addEventListener() {} send() {} close() {} },
    addEventListener: noop,
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  };
  ctx.window = ctx;
  ctx.self = ctx;
  vm.createContext(ctx);
  vm.runInContext(SRC, ctx, { filename: 'overlay.js' });
  const hook = ctx.window.tanktokOverlay;
  assert.ok(hook && hook.parse, 'overlay.js exposes parse() for this suite');

  return {
    apply: (payload) => hook.apply(hook.parse(payload)),
    /** The page's own paint loop is setInterval(tickClock, 100). */
    paint: () => { for (const fn of timers) fn(); },
    shown: () => el('secs').textContent,
    urgent: () => el('timer')._classes.has('urgent'),
    segments: () => el('segs').children.length,
    wait: (ms) => { elapsed += ms; },
  };
}

/** What the bridge publishes: its own clock plus the absolute turn deadline. */
function payload(pubMs, deadlineMs, total = 30) {
  return {
    now: T0 + pubMs,
    turn_ends_at: T0 + deadlineMs,
    turn_seconds: Math.max(0, (deadlineMs - pubMs) / 1000),
    turn_total: total,
    round: 3,
    phase: 'AIMING',
    turn_viewer: { name: 'ADA', team: 0, credits: 2 },
    viewers: [{ name: 'ADA', team: 0, credits: 2 }],
  };
}

/**
 * Play a turn into the page and sample the paint every 100ms.
 *   deadline(t)  absolute deadline in ms after T0 (a later value = a Rose)
 *   age(t)       age of the payload in the arriving frame, ms (a frozen snapshot)
 *   gap(ms)      true while the page receives no frame at all
 */
function play(page, { seconds, deadline, age = () => 20, gap = () => false, total = () => 30, frameMs = 250 }) {
  const samples = [];
  const STEP = 50;
  for (let t = 0; t <= seconds * 1000; t += STEP) {
    if (t % frameMs === 0 && !gap(t)) page.apply(payload(t - age(t), deadline(t), total(t)));
    page.paint();
    if (t % 100 === 0) {
      samples.push({
        t: t / 1000,
        shown: Number(page.shown()),
        truth: Math.max(0, deadline(t) - t) / 1000,
        urgent: page.urgent(),
      });
    }
    page.wait(STEP);
  }
  return samples;
}

/** The number may only fall, and it must stay within about a second of truth. */
function assertTracks(samples) {
  let prev = Infinity;
  for (const s of samples) {
    assert.ok(Number.isFinite(s.shown), `nothing painted at ${s.t}s`);
    assert.ok(s.shown <= prev, `countdown went up at ${s.t}s: ${prev} -> ${s.shown} (truth ${s.truth.toFixed(2)})`);
    prev = s.shown;
    assert.ok(Math.abs(s.shown - s.truth) <= TOL,
      `at ${s.t}s the page shows ${s.shown}, ${s.truth.toFixed(2)}s is left`);
  }
}

test('ten seconds of heartbeats: monotone, within 1s, ten less at the end', () => {
  const page = createPage();
  const samples = play(page, { seconds: 10, deadline: () => 30_000 });
  assertTracks(samples);
  assert.ok(samples[0].shown >= 30 && samples[0].shown <= 31, `starts at ${samples[0].shown}`);
  assert.ok(samples.at(-1).shown >= 20 && samples.at(-1).shown <= 21, `ends at ${samples.at(-1).shown}`);
});

test('a frozen sticky payload is corrected when truth resumes, not baked in', () => {
  const page = createPage();
  // The first 6s of frames carry a snapshot taken 8s earlier: the bridge->game
  // socket was down, so the server kept re-sending the last overlay it had.
  const samples = play(page, { seconds: 12, deadline: () => 30_000, age: (t) => (t <= 6_000 ? 8_000 : 20) });
  assertTracks(samples.filter((s) => s.t >= 7));
  assert.ok(samples.at(-1).shown >= 18 && samples.at(-1).shown <= 19, `ends at ${samples.at(-1).shown}`);
});

test('browser clock off by five minutes either way: same countdown', () => {
  for (const skew of [300_000, -300_000]) {
    const page = createPage({ skew });
    const samples = play(page, { seconds: 10, deadline: () => 30_000 });
    assertTracks(samples);
    assert.ok(samples.at(-1).shown >= 20 && samples.at(-1).shown <= 21, `skew ${skew}: ends at ${samples.at(-1).shown}`);
  }
});

test('frames dropped for 4s: it keeps counting, and the late frame does not push it up', () => {
  const page = createPage();
  const samples = play(page, {
    seconds: 12,
    deadline: () => 30_000,
    gap: (t) => t >= 4_000 && t < 8_000,
    age: (t) => (t >= 8_000 ? 3_000 : 20),
  });
  assertTracks(samples);
  assert.ok(samples.at(-1).shown >= 18 && samples.at(-1).shown <= 19, `ends at ${samples.at(-1).shown}`);
});

test('urgent for the last ten seconds, then 00 and it stays there', () => {
  const page = createPage();
  const samples = play(page, { seconds: 33, deadline: () => 30_000 });
  assert.equal(page.shown(), '00');
  for (const s of samples.filter((x) => x.truth > 10.5)) assert.ok(!s.urgent, `urgent early at ${s.t}s`);
  for (const s of samples.filter((x) => x.truth < 9.5 && x.truth > 0.5)) assert.ok(s.urgent, `not urgent at ${s.t}s`);
  assert.ok(samples.filter((s) => s.shown === 0).length >= 2, 'it holds at 00 once expired');
});

test('Roses: +10s jumps the clock up by ten, grows the bar, cap included', () => {
  const page = createPage({ skew: 300_000 });   // skew must not affect the jump
  let deadline = 30_000;
  let total = 30;
  const samples = [];
  for (let t = 0; t <= 20_000; t += 50) {
    if (t === 10_000) { deadline += 10_000; total = 40; }        // five Roses
    if (t === 16_000) { deadline = 55_000; total = 55; }         // more Roses, near the cap
    if (t % 250 === 0) page.apply(payload(t, deadline, total));
    page.paint();
    if (t % 100 === 0) samples.push({ t: t / 1000, shown: Number(page.shown()), truth: (deadline - t) / 1000 });
    page.wait(50);
  }
  const at = (t) => samples.find((s) => s.t === t);
  assert.ok(at(10.1).shown - at(9.9).shown >= 9, `Rose jumped ${at(9.9).shown} -> ${at(10.1).shown}`);
  assert.ok(at(16.1).shown - at(15.9).shown >= 9, `second Rose jumped ${at(15.9).shown} -> ${at(16.1).shown}`);
  assert.equal(page.segments(), 55, 'the bar is rebuilt to the new total');
  for (const s of samples) {
    if (Math.abs(s.t - 10) < 0.2 || Math.abs(s.t - 16) < 0.2) continue;   // the restart frames
    assert.ok(Math.abs(s.shown - s.truth) <= TOL, `at ${s.t}s shows ${s.shown}, truth ${s.truth.toFixed(2)}`);
  }
});

test('an older bridge (no server clock) still times the turn from turn_seconds', () => {
  /* Rollout order is free: a page with this code served against the previous
   * bridge must still count down, even for a viewer whose clock is five minutes
   * off, because then the relative seconds are the only safe source. */
  const page = createPage({ skew: -300_000 });
  const samples = [];
  let deadline = 30_000;
  for (let t = 0; t <= 10_000; t += 50) {
    if (t % 250 === 0) {
      const p = payload(t, deadline);
      delete p.now;
      page.apply(p);
    }
    page.paint();
    if (t % 100 === 0) samples.push({ t: t / 1000, shown: Number(page.shown()), truth: (deadline - t) / 1000 });
    page.wait(50);
  }
  assertTracks(samples);
  assert.ok(samples.at(-1).shown >= 20 && samples.at(-1).shown <= 21, `ends at ${samples.at(-1).shown}`);
});
