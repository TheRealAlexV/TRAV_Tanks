/* tanktok · the rules, in one place, in the words web/rules.html already uses.
 *
 * Both rules presentations read this array: the idle ticker takes `head` +
 * `fact` (the <em> the landscape panel bolds), the scroll view adds `body` (the
 * <p>), so no viewer ever reads a phrasing in the ticker that is missing from
 * the scroll. Order matches the landscape panel; the index is the number the
 * ticker shows, so "rule 03" means the same thing in both.
 *
 * `gram` is the typing cheatsheet from "Your turn"; `gift` is that panel's gift
 * table. Both are copied, not rewritten.
 */
'use strict';
window.TANKTOK_RULES = [
  {
    head: 'Join',
    fact: '1 coin seats you',
    body: 'Send any gift. <b>1 coin seats you</b> and buys your first turn. '
      + 'You land on the team with fewer players, and you stay there all stream.',
  },
  {
    head: 'Buy turns',
    fact: '3 coins = 1 turn',
    body: 'Every <b>3 coins</b> you gift adds a turn. <b>Heart Me</b> adds two. '
      + 'Bank up to <b>10</b>; credits carry across rounds, matches and restarts.',
  },
  {
    head: 'Your turn',
    fact: '30 seconds',
    body: 'While it is your turn, only your messages are read. Type the angle, '
      + 'the power, then fire:',
    gram: [
      ['a:78', 'angle 78\u00b0'],
      ['p:80', 'power 80%'],
      ['a:78 p:80', 'both, any order'],
      ['fire!', 'fire at <b>current</b> aim'],
      ['3', 'shell 3, menu open only'],
    ],
  },
  {
    head: 'The clock',
    fact: 'max 60s',
    body: '<b>5 Roses add 10 seconds.</b> Every Rose adds 2. '
      + 'A turn never runs past 60s.',
  },
  {
    head: 'Miss it',
    fact: 'the credit is spent',
    body: 'A timeout still costs your turn. Three passes and a forfeit shot '
      + 'ends it for you.',
  },
  {
    head: 'Rounds',
    fact: '20 seconds later',
    body: 'Knock out the enemy tank and the round is yours. '
      + '<b>20 seconds later</b> the next round starts, both tanks whole again.',
  },
  {
    head: 'Gifts',
    fact: 'what each one buys',
    gift: [
      ['Rose', '1 coin', '+2s clock, 5 Roses = 10s'],
      ['TikTok', '1 coin', 'same as Rose, no clock'],
      ['Finger Heart', '5 coins', 'seats you, 1 turn'],
      ['Hat and Mustache', '99 coins', 'seats you, 3 turns'],
      ['Heart Me', '199 coins', 'seats you, 2 turns + 9 shells'],
      ['Future Encounter', '299 coins', 'steals the next enemy turn'],
    ],
  },
  {
    head: '1,000 likes',
    fact: 'special round',
    body: 'Every 1,000 likes, both tanks reload with a <b>random premium '
      + 'shell</b> at the same time. It applies at the next turn, so it never '
      + 'interrupts a shot in flight.',
  },
  {
    head: 'Steal',
    fact: 'Future Encounter',
    body: '<b>On the enemy\u2019s turn</b> you choose the angle, and the shot '
      + 'fires at <b>100% power</b>. <b>On a teammate\u2019s turn</b> you take '
      + 'the whole shot yourself. Three steals per player per match. '
      + 'Whoever you take from keeps their credit.',
  },
  {
    head: 'Your tank',
    fact: 'teal vs orange',
    body: '<span class="ta">Team A is teal</span>, '
      + '<span class="tb">Team B pale orange</span>. Lose every heart and your '
      + 'tank is out for the round.',
  },
];
