// Gift-catalogue guard. A gift id that no longer exists (removed, region-gated,
// or simply wrong) fails silently on stream: no error, no log, a paid gift that
// does nothing. This checks the ids the bridge keys on against a committed
// snapshot and reports a re-priced gift once per id. It is a guard, not an
// economy: it never changes what a gift does.

import { readFileSync } from 'node:fs';

export const CATALOGUE = JSON.parse(
  readFileSync(new URL('./gift-catalogue.json', import.meta.url), 'utf8')
);

const byId = new Map(CATALOGUE.gifts.map((g) => [Number(g.id), g]));
const reported = new Set();

/**
 * Verify the gift ids the bridge keys on.
 * @param {Array<{name: string, id: number}>} configured
 * @param {(line: string) => void} log
 * @returns {{missing: string[]}} configured names absent from the snapshot
 */
export function verifyGiftIds(configured, log = () => {}) {
  const missing = [];
  for (const { name, id } of configured) {
    const entry = byId.get(Number(id));
    if (entry) {
      log(`gift id ${id} (${name}) resolved: ${entry.name}, ${entry.diamonds} diamonds`);
    } else {
      missing.push(`${name} (${id})`);
      log(
        `gift id ${id} UNRESOLVED in catalogue snapshot of ${CATALOGUE.snapshot_date}` +
          ` — this gift will do nothing`
      );
    }
  }
  return { missing };
}

/**
 * Cross-check the diamond count an event carries against the snapshot. A gift
 * id arriving with a different price is a signal (re-priced or mis-keyed), not
 * a crash. Logs once per id so a live stream cannot spam.
 */
export function checkGiftDiamonds(giftId, diamonds, log = () => {}) {
  if (diamonds == null || !Number.isFinite(Number(diamonds))) return;
  const entry = byId.get(Number(giftId));
  if (!entry || Number(entry.diamonds) === Number(diamonds)) return;
  if (reported.has(Number(giftId))) return;
  reported.add(Number(giftId));
  log(
    `gift id ${giftId} diamond_count ${diamonds} disagrees with snapshot` +
      ` (${entry.diamonds}) — re-priced or wrong id`
  );
}
