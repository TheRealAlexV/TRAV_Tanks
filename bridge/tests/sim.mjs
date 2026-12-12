// M20++ simulator unit tests: the envelope a fake event fabricates.
//
//   node --test tests/sim.mjs
//
// No sockets and no game process: a real bridge (store, ledger, seats, the
// live onEvent handler) with `game.command` stubbed, because these checks are
// about the envelope and the ledger row, not the wire.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, rmSync } from 'node:fs';
import { join } from 'node:path';

import { createBridge } from '../index.mjs';
import {
  buildEnvelope,
  simUserId,
  MAX_FILL,
  FILL_CREDITS,
  SIM_NAMES,
} from '../sim.mjs';
import { normaliseEvent } from '../tikbox.mjs';

const ROOT = '/tmp/opencode/tanktok-tests';
mkdirSync(ROOT, { recursive: true });

function freshBridge(extra = {}) {
  const dir = mkdtempSync(join(ROOT, 'sim-'));
  const bridge = createBridge({
    dbPath: join(dir, 'tanktok.db'),
    streamId: 'default',
    log: () => {},
    WebSocketImpl: class {},        // never dials out
    ...extra,
  });
  bridge.game.command = () => {};   // no game in a unit test
  return {
    bridge,
    cleanup: () => {
      bridge.close();
      rmSync(dir, { recursive: true, force: true });
    },
    // detail is stored as JSON text, as the diag reader expects.
    simRows: () => bridge.store.listEvents(50).map((r) => ({
      ...r,
      detail: r.detail == null ? null : JSON.parse(r.detail),
    })),
  };
}

const gift = { t: 'sim', action: 'gift', user: 'alice', gift: 'Rose', giftId: 5655, coins: 1, repeat: 1 };

test('1. every event action builds a real TikBox envelope', () => {
  const cases = [
    ['gift', { ...gift }, 'gift'],
    ['chat', { t: 'sim', action: 'chat', user: 'alice', text: 'a:45 p:70' }, 'chat'],
    ['like', { t: 'sim', action: 'like', user: 'alice', count: 100 }, 'like'],
    ['follow', { t: 'sim', action: 'follow', user: 'alice' }, 'follow'],
    ['join', { t: 'sim', action: 'join', user: 'alice' }, 'join'],
    ['share', { t: 'sim', action: 'share', user: 'alice' }, 'share'],
    ['subscribe', { t: 'sim', action: 'subscribe', user: 'alice' }, 'subscribe'],
  ];

  for (const [action, msg, eventType] of cases) {
    const env = buildEnvelope(msg, { streamId: 'default' });
    assert.match(env.id, /^sim-[0-9a-f-]{36}$/, `${action}: id`);
    assert.equal(env.event_type, eventType, `${action}: event_type`);
    assert.equal(env.user_id, 'sim-alice', `${action}: user_id`);
    assert.equal(env.username, 'alice', `${action}: username`);
    assert.equal(env.display_name, 'alice', `${action}: display_name`);
    assert.equal(env.is_simulated, true, `${action}: is_simulated`);
    assert.equal(env.stream_id, 'default', `${action}: stream_id`);
    assert.equal(env.profile_picture_url, null);
    assert.equal(typeof env.timestamp, 'number');
    // TikBox timestamps are unix SECONDS, not milliseconds.
    assert.ok(env.timestamp < 1e11, `${action}: seconds, not ms`);
    assert.equal(typeof env.data, 'object');
  }
});

test('2. gift data is TikBox wire shape, credit-shaped through the normaliser', () => {
  const env = buildEnvelope(gift, { streamId: 'default' });
  assert.equal(env.data.gift_id, 5655);
  assert.equal(env.data.gift_name, 'Rose');
  assert.equal(env.data.diamond_count, 1);
  assert.equal(env.data.repeat_count, 1);
  // aliases the written contract names
  assert.equal(env.data.giftId, 5655);
  assert.equal(env.data.giftName, 'Rose');

  const ev = normaliseEvent(env, { streamId: 'default' });
  assert.equal(ev.kind, 'gift');
  assert.equal(ev.giftId, 5655);
  assert.equal(ev.giftName, 'Rose');
  assert.equal(ev.diamondCount, 1);
  assert.equal(ev.coins, 1);
  assert.equal(ev.repeat, 1);
  assert.equal(ev.simulated, true);
  assert.equal(ev.userId, 'sim-alice');
});

test('3. chat/like/follow data lands in the normalised event', () => {
  const chat = normaliseEvent(
    buildEnvelope({ action: 'chat', user: 'bob', text: 'x' }, { streamId: '*' }));
  assert.equal(chat.kind, 'chat');
  assert.equal(chat.text, 'x');

  const like = normaliseEvent(
    buildEnvelope({ action: 'like', user: 'bob', count: 100 }, { streamId: '*' }));
  assert.equal(like.kind, 'like');
  assert.equal(like.likeCount, 100);

  const follow = normaliseEvent(
    buildEnvelope({ action: 'follow', user: 'bob' }, { streamId: '*' }));
  assert.equal(follow.kind, 'follow');
  assert.equal(follow.followRole, 0);

  // A wildcard filter is spelled `default` on the wire, so it still passes.
  assert.equal(like.streamId, 'default');
});

test('4. a simulated gift seats and credits exactly like a live one', () => {
  const h = freshBridge();
  try {
    const reply = h.bridge.sim.handle(gift);
    assert.equal(reply.ok, true, JSON.stringify(reply));
    assert.equal(reply.action, 'gift');
    assert.match(reply.event, /^sim-/);

    const row = h.bridge.ledger.get('sim-alice');
    assert.ok(['A', 'B'].includes(row.team), 'seated on a team');
    assert.equal(h.bridge.ledger.balance('sim-alice'), 1, 'one coin = one turn credit');

    const [diag] = h.simRows();
    assert.equal(diag.kind, 'gift');
    assert.equal(diag.outcome, 'applied');
    assert.equal(diag.detail.sim, true, 'diagnostics row carries the badge');
    assert.equal(diag.detail.gift, 'Rose');
  } finally {
    h.cleanup();
  }
});

test('5. a simulated chat from a non-controller is ignored, not-controller', () => {
  const h = freshBridge();
  try {
    h.bridge.sim.handle(gift);
    const reply = h.bridge.sim.handle({ action: 'chat', user: 'bob', text: 'fire!' });
    assert.equal(reply.ok, true, JSON.stringify(reply));
    const [diag] = h.simRows();
    assert.equal(diag.kind, 'chat');
    assert.equal(diag.outcome, 'ignored');
    assert.equal(diag.reason, 'not-controller');
    assert.equal(diag.detail.sim, true);
  } finally {
    h.cleanup();
  }
});

test('6. join/share/subscribe/follow/like are recorded, badged, no crash', () => {
  const h = freshBridge();
  try {
    for (const [action, msg] of [
      ['follow', { action: 'follow', user: 'carol' }],
      ['join', { action: 'join', user: 'dan' }],
      ['share', { action: 'share', user: 'erin' }],
      ['subscribe', { action: 'subscribe', user: 'fay' }],
      ['like', { action: 'like', user: 'gus', count: 100 }],
    ]) {
      const reply = h.bridge.sim.handle(msg);
      assert.equal(reply.ok, true, `${action}: ${JSON.stringify(reply)}`);
      assert.equal(reply.action, action);
    }
    const rows = h.simRows();
    assert.equal(rows.length, 5);
    for (const row of rows) assert.equal(row.detail.sim, true);
    const like = rows.find((r) => r.kind === 'like');
    assert.equal(like.detail.count, 100);
  } finally {
    h.cleanup();
  }
});

test('7. fill seats N viewers with 10 credits and balanced teams', () => {
  const h = freshBridge();
  try {
    const reply = h.bridge.sim.handle({ action: 'fill', count: 3, team: 'any', prefix: 'sim' });
    assert.equal(reply.ok, true, JSON.stringify(reply));
    assert.equal(reply.count, 3);
    assert.equal(reply.seated.length, 3);
    assert.deepEqual(reply.seated.map((s) => s.id), ['sim-sim-1', 'sim-sim-2', 'sim-sim-3']);
    assert.deepEqual(reply.seated.map((s) => s.name),
      SIM_NAMES.slice(0, 3));
    const teams = reply.seated.map((s) => s.team);
    assert.deepEqual(teams, ['A', 'B', 'A'], 'any = balanced');
    for (const s of reply.seated) {
      assert.equal(h.bridge.ledger.balance(s.id), FILL_CREDITS);
      assert.equal(h.bridge.store.displayName(s.id), s.name);
    }
    const roster = h.bridge.seats.roster().filter((r) => r.user_id.startsWith('sim-'));
    assert.equal(roster.length, 3);
  } finally {
    h.cleanup();
  }
});

test('8. fill honours an explicit team', () => {
  const h = freshBridge();
  try {
    const reply = h.bridge.sim.handle({ action: 'fill', count: 2, team: 'B', prefix: 'x' });
    assert.deepEqual(reply.seated.map((s) => s.id), ['sim-x-1', 'sim-x-2']);
    assert.deepEqual(reply.seated.map((s) => s.team), ['B', 'B']);
    const views = h.bridge.overlayPayload().viewers.filter((v) => v.id.startsWith('sim-'));
    assert.equal(views.length, 2);
    for (const v of views) {
      assert.equal(v.credits, 10);
      assert.equal(v.team, 1);       // team index on the wire
    }
  } finally {
    h.cleanup();
  }
});

test('9. bad count refuses with no partial effect', () => {
  const h = freshBridge();
  try {
    h.bridge.sim.handle({ action: 'fill', count: 2, prefix: 'keep' });
    const before = h.bridge.store.allBalances().length;
    for (const count of [0, 41, MAX_FILL + 1, 'abc', null, -3, 2.5]) {
      const reply = h.bridge.sim.handle({ action: 'fill', count, team: 'any' });
      assert.equal(reply.ok, false, `count=${count}: ${JSON.stringify(reply)}`);
      assert.equal(reply.reason, 'bad-field:count');
    }
    assert.equal(h.bridge.store.allBalances().length, before, 'nobody was seated');
    const badTeam = h.bridge.sim.handle({ action: 'fill', count: 2, team: 'C' });
    assert.equal(badTeam.reason, 'bad-field:team');
  } finally {
    h.cleanup();
  }
});

test('10. clear removes every sim- viewer and leaves real ones', () => {
  const h = freshBridge();
  try {
    // A real viewer: a gift from a name that does not start sim-.
    h.bridge.ledger.applyGift({ id: 'real-1', user_id: 'viewer7', gift_id: 5655, coins: 3 });
    h.bridge.seats.join('viewer7');
    h.bridge.store.putName('viewer7', 'Real Person');
    const before = h.bridge.store.getBalance('viewer7');

    h.bridge.sim.handle(gift);
    h.bridge.sim.handle({ action: 'fill', count: 4, prefix: 'sim' });
    assert.equal(h.bridge.store.allBalances().filter((r) => r.user_id.startsWith('sim-')).length, 5);

    const reply = h.bridge.sim.handle({ action: 'clear' });
    assert.equal(reply.ok, true);
    assert.equal(reply.removed, 5);
    assert.equal(h.bridge.store.allBalances().filter((r) => r.user_id.startsWith('sim-')).length, 0);
    // The real viewer keeps balance and seat.
    const real = h.bridge.store.getBalance('viewer7');
    assert.equal(real.coins, before.coins);
    assert.equal(real.team, before.team);
    // ...and a second clear is a no-op, not an error.
    assert.equal(h.bridge.sim.handle({ action: 'clear' }).removed, 0);
  } finally {
    h.cleanup();
  }
});

test('11. simUserId slugs a display name safely', () => {
  assert.equal(simUserId('alice'), 'sim-alice');
  assert.equal(simUserId('A B!'), 'sim-a-b');
  assert.equal(simUserId('  '), 'sim-viewer');
});

test('12. a missing user or text is a refusal, not an event', () => {
  const h = freshBridge();
  try {
    assert.equal(h.bridge.sim.handle({ action: 'gift' }).reason, 'bad-field:user');
    assert.equal(h.bridge.sim.handle({ action: 'chat', user: 'a' }).reason, 'bad-field:text');
    assert.equal(h.bridge.sim.handle({ action: 'like', user: 'a' }).reason, 'bad-field:count');
    assert.equal(h.bridge.sim.handle({ action: 'nope' }).reason, 'bad-field:action');
    assert.equal(h.simRows().length, 0, 'no event, no row');
  } finally {
    h.cleanup();
  }
});
