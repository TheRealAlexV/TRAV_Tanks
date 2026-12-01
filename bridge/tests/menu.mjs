// Shell Menu tests. Zero dependencies: node:test / node:assert.
//   node --test bridge/tests/menu.mjs
// Deterministic: fake clock advanced by hand, seeded RNG.

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { ShellMenu, PREMIUM_KEYS, MENU_MS, PAGE_SIZE } from '../menu.mjs';

const rig = (random = () => 0) => {
  const clock = { t: 1_000_000 };
  const events = [];
  const menu = new ShellMenu({
    now: () => clock.t,
    random,
    onEvent: (name, payload) => events.push({ name, ...payload }),
  });
  return { clock, events, menu };
};

const names = (events) => events.map((e) => e.name);

test('page 0 lists nine numbered premium shells in game order', () => {
  const { menu, events, clock } = rig();
  menu.open('alice');
  const view = menu.pendingFor('alice');

  assert.equal(view.page, 0);
  assert.equal(view.numbers.length, PAGE_SIZE);
  assert.deepEqual(
    view.numbers.map((x) => x.n),
    [1, 2, 3, 4, 5, 6, 7, 8, 9],
  );
  assert.deepEqual(view.numbers.map((x) => x.key), PREMIUM_KEYS.slice(0, 9));
  assert.equal(view.expiresAt, clock.t + MENU_MS);
  assert.deepEqual(names(events), ['shell_menu']);
  assert.equal(events[0].page, 0);
});

test('0 pages forward and wraps after the last page', () => {
  const { menu } = rig();
  menu.open('alice');
  const pages = Math.ceil(PREMIUM_KEYS.length / PAGE_SIZE);

  menu.choose('alice', 0);
  assert.equal(menu.pendingFor('alice').page, 1);
  const last = menu.pendingFor('alice').numbers;
  assert.equal(last.length, PREMIUM_KEYS.length - PAGE_SIZE);
  assert.equal(last[0].key, PREMIUM_KEYS[PAGE_SIZE]);

  for (let i = 1; i < pages; i += 1) menu.choose('alice', 0);
  assert.equal(menu.pendingFor('alice').page, 0, 'wraps back to page 0');
  assert.equal(menu.pendingFor('alice').numbers[0].key, PREMIUM_KEYS[0]);
});

test('a valid choice returns that shell and emits how:"choice"', () => {
  const { menu, events } = rig();
  menu.open('alice');
  menu.choose('alice', 0); // page 1
  const key = menu.choose('alice', 3);

  assert.equal(key, PREMIUM_KEYS[PAGE_SIZE + 2]);
  assert.equal(menu.pendingFor('alice'), null, 'menu resolved');
  const sel = events.at(-1);
  assert.equal(sel.name, 'shell_selected');
  assert.equal(sel.viewer, 'alice');
  assert.equal(sel.key, key);
  assert.equal(sel.how, 'choice');
  assert.equal(sel.page, 1);
});

test('expiry at exactly 20s picks from the whole premium set', () => {
  const { menu, events, clock } = rig(() => 0.5);
  menu.open('alice');
  clock.t += MENU_MS - 1;
  menu.tick();
  assert.equal(menu.pendingFor('alice').page, 0, 'still open at 19.999s');

  clock.t += 1;
  menu.tick();
  assert.equal(menu.pendingFor('alice'), null);
  const sel = events.at(-1);
  assert.equal(sel.name, 'shell_selected');
  assert.equal(sel.how, 'expired');
  assert.ok(PREMIUM_KEYS.includes(sel.key));
  assert.equal(sel.key, PREMIUM_KEYS[Math.floor(0.5 * PREMIUM_KEYS.length)]);
});

test('a second gift is queued and opens only after the first resolves', () => {
  const { menu, events } = rig();
  assert.ok(menu.open('alice'), 'first opens');
  assert.equal(menu.open('bob'), null, 'second queues');
  assert.deepEqual(names(events), ['shell_menu', 'menu_queued']);
  assert.equal(events[1].viewer, 'bob');
  assert.equal(menu.pendingFor('bob'), null);

  menu.choose('bob', 1); // not his menu
  assert.equal(menu.pendingFor('alice').viewer, 'alice');

  menu.choose('alice', 1);
  assert.equal(menu.pendingFor('alice'), null);
  assert.equal(menu.pendingFor('bob').viewer, 'bob');
  assert.equal(menu.pendingFor('bob').page, 0);
  assert.deepEqual(names(events), ['shell_menu', 'menu_queued', 'shell_selected', 'shell_menu']);
});

test('a choice from another viewer is ignored and resolves nothing', () => {
  const { menu, events } = rig();
  menu.open('alice');
  assert.equal(menu.choose('bob', 4), null);
  assert.equal(menu.ignored, 1);
  assert.equal(menu.pendingFor('alice').numbers[3].key, PREMIUM_KEYS[3]);
  assert.deepEqual(names(events), ['shell_menu']);
});

test('out-of-range numbers and a late choice are refused', () => {
  const { menu, events, clock } = rig();
  menu.open('alice');

  menu.choose('alice', 10);
  menu.choose('alice', -1);
  menu.choose('alice', 2.5);
  assert.equal(menu.pendingFor('alice').page, 0, 'refusals change nothing');
  assert.equal(menu.ignored, 3);

  clock.t += MENU_MS;
  assert.equal(menu.choose('alice', 1), null, 'window closed');
  assert.equal(events.at(-1).how, 'expired', 'late choice settles the expiry first');
  assert.equal(menu.pendingFor('alice'), null);
});

test('successive menus do not leak the previous page index', () => {
  const { menu, events } = rig();
  menu.open('alice');
  menu.choose('alice', 0);
  assert.equal(menu.pendingFor('alice').page, 1);
  menu.choose('alice', 1);

  menu.open('bob');
  assert.equal(menu.pendingFor('bob').page, 0, 'fresh menu starts on page 0');
  assert.equal(events.at(-1).name, 'shell_menu');
  assert.equal(events.at(-1).page, 0);

  // A queued gift also keeps its own page.
  menu.open('carol', { page: 1 });
  assert.equal(menu.open('dave'), null);
  menu.choose('bob', 1);
  assert.equal(menu.pendingFor('carol').page, 1, 'queued gift keeps its page');
});

test('B3: blessing is not for sale (it is an instant kill upstream)', () => {
  assert.equal(PREMIUM_KEYS.includes('blessing'), false);
  assert.equal(PREMIUM_KEYS.length, 16);

  const { menu } = rig();
  menu.open('alice');
  const offered = [menu.pendingFor('alice').numbers];
  menu.choose('alice', 0);
  offered.push(menu.pendingFor('alice').numbers);
  const keys = offered.flat().map((x) => x.key);
  assert.equal(keys.includes('blessing'), false, 'never appears on any page');
});
