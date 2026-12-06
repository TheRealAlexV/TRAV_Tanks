// Chat grammar (PLAN.md 5.5): one message from the acting player becomes one
// command object. Angle and power are clamped, never rejected; unknown tokens
// are ignored. Nothing here touches the game or the ledger.

/** Angle clamp range, inclusive. */
export const AIM_MIN = 2;
export const AIM_MAX = 178;

/** Power clamp range, inclusive. */
export const POWER_MIN = 10;
export const POWER_MAX = 100;

/** Clamp `v` into [min, max]. */
export const clamp = (v, min, max) => Math.min(max, Math.max(min, Number(v)));

/** Clamp an angle into 2..178. */
export const clampAim = (v) => clamp(v, AIM_MIN, AIM_MAX);

/** Clamp a power into 10..100. */
export const clampPower = (v) => clamp(v, POWER_MIN, POWER_MAX);

const NUMBER = /^-?\d+(?:\.\d+)?$/;
const INT = /^-?\d+$/;
const SET = /^([ap]):(-?\d+(?:\.\d+)?)$/;

/**
 * Parse one chat message.
 * @param {string} text
 * @returns {{aim?: number, power?: number, fire?: boolean, shell?: number}}
 */
export function parse(text) {
  if (typeof text !== 'string') return {};

  // Any spacing around ':' and between tokens; case does not matter.
  const parts = text
    .toLowerCase()
    .replace(/\s*:\s*/g, ':')
    .trim()
    .split(/\s+/)
    .filter(Boolean);

  // A run of bangs separated from its word by spaces belongs to that word:
  // `Fire !` is `Fire!`. Nothing else is glued on.
  const tokens = [];
  for (const part of parts) {
    if (/^!+$/.test(part) && tokens.length) tokens[tokens.length - 1] += part;
    else tokens.push(part);
  }

  const out = {};
  for (const raw of tokens) {
    // Fire in any capitalisation, with an optional run of bangs only
    // (`fire`, `FIRE!!!`, `Fire !`). Only trailing bangs are stripped, so
    // `fireball`, `fireman`, `ceasefire` and `misfire` never fire, and
    // `fire?`, `fire.`, `fire,`, `fire;` are ordinary words. A bare `f` is an
    // ordinary word. Mirrors ``game/tanktok/operator.py``.
    const token = raw.replace(/!+$/, '');
    if (token === 'fire') {
      out.fire = true;
      continue;
    }
    const set = token.match(SET);
    if (set) {
      const value = Number(set[2]);
      if (!NUMBER.test(set[2])) continue;
      if (set[1] === 'a') out.aim = clampAim(value);
      else out.power = clampPower(value);
      continue;
    }
    // A bare integer is a Shell Menu pick; only meaningful while the menu is
    // open for this player, but parsing does not care.
    if (INT.test(token)) out.shell = Number(token);
  }
  return out;
}

export default parse;
