// GameClient wire tests: the B1 ack contract and the B6 offline outbox.
//   node --test bridge/tests/game.mjs
// Zero dependencies; no socket is opened. command()/outbox paths are exercised
// by driving the client directly.

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { GameClient } from '../game.mjs';

function connectedClient() {
  const sent = [];
  const gc = new GameClient({ url: 'ws://test.local/game', WebSocketImpl: class {} });
  gc.connected = true;
  gc.ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) };
  return { gc, sent };
}

test('B1: aim/power/fire resolve to the game ack {ok,cmd,i}', async () => {
  const { gc, sent } = connectedClient();

  const aim = gc.command({ t: 'aim', i: 0, a: 45 });
  assert.ok(aim instanceof Promise, 'a live aim returns a promise');
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0], { t: 'aim', i: 0, a: 45 });

  // The game refuses: the promise resolves false, not a thrown error.
  gc._text(JSON.stringify({ ok: false, cmd: 'aim', i: 0 }));
  assert.equal(await aim, false);

  // The game accepts a fire.
  const fire = gc.command({ t: 'fire', i: 0, nonce: 1 });
  gc._text(JSON.stringify({ ok: true, cmd: 'fire', i: 0 }));
  assert.equal(await fire, true);
});

test('B1: an ack with the wrong cmd or index does not settle the wrong promise', async () => {
  const { gc } = connectedClient();
  const fire = gc.command({ t: 'fire', i: 0, nonce: 1 });
  gc._text(JSON.stringify({ ok: true, cmd: 'aim', i: 0 })); // different cmd
  gc._text(JSON.stringify({ ok: true, cmd: 'fire', i: 9 })); // different tank
  assert.equal(gc.acks.length, 1, 'still waiting for the real ack');
  gc._text(JSON.stringify({ ok: true, cmd: 'fire', i: 0 }));
  assert.equal(await fire, true);
});

test('B6: control commands offline return false and are never queued', () => {
  const gc = new GameClient({ url: 'ws://test.local/game', WebSocketImpl: class {} });
  for (const t of ['aim', 'power', 'fire']) {
    assert.equal(gc.command({ t, i: 0 }), false, `${t} returns false offline`);
  }
  assert.equal(gc.outbox.length, 0, 'no control command sits in the outbox');
});

test('B6: 50 offline overlays become a single overlay on reconnect', () => {
  const gc = new GameClient({ url: 'ws://test.local/game', WebSocketImpl: class {} });
  for (let n = 0; n < 50; n += 1) gc.command({ t: 'overlay', data: { n } });
  assert.equal(gc.outbox.length, 1, 'only the newest overlay is kept');
  assert.equal(gc.outbox[0].data.n, 49);

  const sent = [];
  gc.connected = true;
  gc.ws = { readyState: 1, send: (s) => sent.push(JSON.parse(s)) };
  const flushed = gc._flushOutbox();
  assert.equal(flushed, 1, 'exactly one frame goes out on reconnect');
  assert.equal(sent.length, 1);
  assert.equal(sent[0].t, 'overlay');
  assert.equal(sent[0].data.n, 49);
});

test('B6: the outbox is capped at 32 and keeps the newest overlay', () => {
  const gc = new GameClient({ url: 'ws://test.local/game', WebSocketImpl: class {} });
  gc.command({ t: 'overlay', data: { n: 'state' } });
  for (let n = 0; n < 40; n += 1) gc.command({ t: 'effect', kind: 'x', n });
  assert.equal(gc.outbox.length, 32);
  assert.equal(gc.outbox.filter((m) => m.t === 'overlay').length, 1, 'snapshot survived the cap');
  assert.equal(gc.outbox.at(-1).n, 39, 'newest effect kept');
});
