// Shell name drift test: the SHELL_NAMES map in bridge/index.mjs must still
// match the premium set in the vendored ammo table.
//   node --test bridge/tests/shells.test.mjs
// The real check lives in tests/shell_names.py so it reads both files with a
// parser instead of a hand-kept list; this only fails the node suite when it fails.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const ROOT = fileURLToPath(new URL('../../', import.meta.url));

test('shell names in bridge/index.mjs match the vendored ammo table', () => {
  const res = spawnSync('python3', ['tests/shell_names.py'], { cwd: ROOT, encoding: 'utf8' });
  assert.equal(res.status, 0, `${res.stdout}${res.stderr}`);
});
