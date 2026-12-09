/* tanktok · players pane — the one renderer for players.html and its
 * single-team variants (players-a.html, players-b.html).
 *
 * The pane is a list of columns, one per team, each carrying data-team="0|1".
 * A page narrows to one team two ways, both through this file:
 *   - ?team=a|b (or ?team=0|1) on any players page, including players.html;
 *   - <body data-team="0|1"> for a page whose URL is already the variant.
 * With neither, both teams are drawn exactly as before: players.html keeps its
 * old behaviour bit for bit, including the "a team with no seats paints
 * nothing" rule in the layout-panes switch.
 *
 * Narrowing removes the other column from the grid rather than hiding it, so a
 * variant cannot leave an empty track or a stray header behind. The team the
 * page is bound to paints 0 when it has no seats, which is the ?empty=1 path
 * and an empty roster alike.
 */
'use strict';
(() => {
  const T = window.TankTok;
  /* Eight seated is the budget: four a side, four rows in a 181px box. A ninth
     viewer is not dropped from the match, only from this pane - the count in the
     team's head keeps saying the true number, so a full team never looks short. */
  const MAX = 4;

  const pick = (raw) => {
    const v = String(raw == null ? '' : raw).toLowerCase();
    if (v === 'a' || v === '0') return 0;
    if (v === 'b' || v === '1') return 1;
    return null;
  };
  /* ?team wins over the page's own binding, so players.html?team=b is the same
     page as players-b.html. null means "both teams", the legacy behaviour. */
  const bound = pick(document.body.dataset.team);
  const asked = pick(T.params.get('team'));
  const TEAM = asked === null ? bound : asked;

  const all = [...document.querySelectorAll('.col[data-team]')];
  const cols = all
    .map((el) => ({ el, t: Number(el.dataset.team) === 1 ? 1 : 0 }))
    .filter((c) => TEAM === null || c.t === TEAM);

  if (TEAM !== null) {
    /* One team is one track: the other column leaves the grid, not just its
       ink, so a narrowed players.html has no empty half either. */
    all.forEach((el) => {
      if (!cols.some((c) => c.el === el)) el.remove();
    });
    const grid = document.querySelector('.cols');
    if (grid) grid.style.gridTemplateColumns = '1fr';
  }

  let sig = '';
  let firstDone = false;

  function pips(hp, max) {
    if (!max) return '';
    let out = '';
    for (let k = 0; k < Math.min(max, 6); k++) {
      out += '<i class="' + (k < hp ? 'full' : 'empty') + '"></i>';
    }
    return out;
  }

  function row(p, i) {
    const up = p.up ? ' on' : '';
    const cr = p.credits ? '' : ' zero';
    return '<div class="row' + up + '" style="--i:' + i + '">'
      + '<span class="nm">' + T.esc(p.name) + '</span>'
      + '<span class="cr fig' + cr + '"><b>' + (Number(p.credits) || 0) + '</b></span>'
      + '<span class="coin"><small>&#162;</small><b>' + (Number(p.coins) || 0) + '</b></span>'
      + '</div>';
  }

  function render(m) {
    const teams = (m && m.teams) || [[], []];
    const hearts = (m && m.hearts) || [[0, 0], [0, 0]];
    const wins = (m && m.wins) || [0, 0];
    const P = (m && m.layout && m.layout.panes) || {};
    const next = teams.map((t) => t.map((p) => p.name + p.credits + p.coins + (p.up ? 1 : 0)).join(','))
      .join('|') + '#' + hearts.map((h) => h.join('/')).join('|')
      + '#' + (Number(wins[0]) || 0) + ',' + (Number(wins[1]) || 0)
      + '#' + (P.teamA === false ? 0 : 1) + (P.teamB === false ? 0 : 1);
    if (next === sig) return;
    sig = next;

    if (!firstDone) {
      firstDone = true;
      document.body.classList.add('first');
      setTimeout(() => document.body.classList.remove('first'), 1100);
    }

    cols.forEach(({ el: col, t }) => {
      const list = teams[t] || [];
      const hp = hearts[t] || [0, 0];
      const hpEl = col.querySelector('[data-hp]');
      hpEl.innerHTML = pips(hp[0], hp[1]);
      hpEl.style.display = hp[1] ? '' : 'none';
      col.querySelector('[data-count]').textContent = String(list.length);
      col.querySelector('[data-wins]').textContent = String(Number(wins[t]) || 0);
      col.querySelector('[data-rows]').innerHTML = list.slice(0, MAX)
        .map((p, i) => row(p, i)).join('');
      /* An empty team, or a team switched off in layout.panes, is not a column
         with a head and nothing under it: it paints nothing. */
      const off = P[t === 0 ? 'teamA' : 'teamB'] === false;
      col.style.display = (list.length && !off) ? '' : 'none';
    });
  }

  T.boot('players', {
    /* The picker takes this block's slot; see hud.html. A narrowed page asks
       only about its own team, so the other team being empty cannot blank it. */
    has: (m) => !!(m && !m.shellMenu && m.teams
      && (TEAM === null ? (m.teams[0].length || m.teams[1].length) : m.teams[TEAM].length)),
    render,
  });
})();
