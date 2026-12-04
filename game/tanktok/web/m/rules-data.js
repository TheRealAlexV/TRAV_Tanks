/* tanktok · the rules, in one place, in the words web/rules.html already uses.
 *
 * One line each: `head` is the kicker, `fact` is the large half. The portrait
 * ticker is the only reader, and it paints seven seconds of one entry at a
 * time, so nothing here is allowed to need a second line - the moment an entry
 * wants a paragraph, it belongs in chat, not on the picture.
 *
 * Order matches the landscape panel; the index is the number the ticker shows,
 * so "rule 03" means the same thing in both places. The typing cheatsheet and
 * the gift table that used to live here are gone with the scrolling page: a
 * ticker that showed a 5-row table for seven seconds was never readable, and
 * the landscape panel still carries both for anyone who asks.
 */
'use strict';
window.TANKTOK_RULES = [
  { head: 'Join', fact: '1 coin seats you' },
  { head: 'Buy turns', fact: '3 coins = 1 turn' },
  { head: 'Your turn', fact: '30 seconds' },
  { head: 'The clock', fact: 'max 60s' },
  { head: 'Miss it', fact: 'the credit is spent' },
  { head: 'Rounds', fact: '20 seconds later' },
  { head: 'Gifts', fact: 'what each one buys' },
  { head: '1,000 likes', fact: 'special round' },
  { head: 'Steal', fact: 'Future Encounter' },
  { head: 'Your tank', fact: 'teal vs orange' },
];
