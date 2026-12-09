/* Roborock History tab (#15). Reads only the app's own store: the robot is
   asked once when the tab opens (the server's job, at most once a minute) and
   the list is re-read every 2 s only while that job runs (and never past 130 s:
   the server's job ends within 120 s). No timers otherwise. */
(function () {
  'use strict';
  var root = document.getElementById('rr'), H = document.getElementById('rr-hist'), R = window.bdhRoborock;
  if (!root || !H || !R) return;
  var IC = R.IC, esc = R.esc, URLS = {
    data: root.dataset.historyUrl, refresh: root.dataset.historyRefreshUrl, map: root.dataset.historyMapUrl
  };
  var D = null, failed = false, open = null, maps = {}, timer = null, showing = false, asked = false;
  var pollFrom = 0, overdue = false, POLL_MAX = 130000;
  var sideMQ = matchMedia('(min-width:1280px)');
  // "Go to Clean" wears the Clean tab's own icon.
  var tabClean = document.querySelector('.rr-tab[data-tab="clean"] svg');
  var CLEAN_IC = tabClean ? tabClean.outerHTML : IC.clean;

  function shown(on) {
    showing = on;
    clearTimeout(timer);
    if (!on) return;
    draw();
    refresh();
  }
  // Ask the hub to read the robot's records (it decides whether it is due), then read the list.
  function refresh() {
    if (asked) return;
    asked = true;
    fetch(URLS.refresh, {method: 'POST', credentials: 'same-origin', headers: {'X-CSRFToken': R.CSRF}})
      .catch(function () {}).then(function () { asked = false; load(); });
  }
  function load() {
    clearTimeout(timer);
    fetch(URLS.data, {credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) throw new Error(r.status);
      return r.json();
    }).then(function (d) {
      D = d; failed = false;
      R.setDot(!!d.needs_help, !!d.dock_attention);
      var busy = !!(d.job && d.job.running);
      if (!busy) { pollFrom = 0; overdue = false; } else if (!pollFrom) pollFrom = Date.now();
      // The job never runs past 120 s: still "running" at 130 s means something went wrong.
      if (busy && Date.now() - pollFrom > POLL_MAX) overdue = true;
      // A run that gained its map since: drop the cached "not kept yet".
      Object.keys(maps).forEach(function (k) { if (maps[k] && maps[k].off === 'pending') delete maps[k]; });
      pick();
      draw();
      if (showing && busy && !overdue) timer = setTimeout(load, 2000);
    }).catch(function () { failed = true; draw(); });
  }

  /* ── pieces ── */
  var VERDICT = {completed: ['ok', 'check'], failed: ['bad', 'cross'], stopped: ['slate', 'info']};
  function running() { return !!(D && D.job && D.job.running) && !overdue; }
  function trouble() { return failed || overdue || !!(D && D.job && D.job.result === 'error'); }
  function rows() { var out = []; (D && D.groups || []).forEach(function (g) { out = out.concat(g.rows); }); return out; }
  function find(id) { return rows().filter(function (r) { return r.id === id; })[0] || null; }
  // Side by side (1280 px and wider) a run is always open: the newest unless one was chosen.
  function pick() {
    if (!sideMQ.matches || !D) return;
    if (open === null || !find(open)) { var all = rows(); open = all.length ? all[0].id : null; }
  }
  function errorBox() {
    return '<div class="rr-herr"><div class="rr-note bad">' + IC.warn + '<div>Couldn\'t get the run history from the robot. It may be offline or asleep.</div></div>' +
      '<button type="button" class="rr-btn sm rr-retry" data-retry>' + IC.refresh + 'Try again</button></div>';
  }

  function header() {
    var busy = running(), any = D && D.count > 0;
    var upd = D && D.job && D.job.updated ? 'Updated ' + esc(D.job.updated) : '';
    var sub = '<span>Last 2 weeks</span>' + (upd ? '<span class="u2"><span class="dot">·</span><span class="upd' + (trouble() && any ? ' warn' : '') + '">' + upd + '</span></span>' : '');
    return '<div class="rr-hhead"><div class="grow"><h2>History</h2><div class="rr-hsub">' + sub + '</div></div>' +
      '<button type="button" class="rr-btn sm rr-hrefresh" data-href aria-label="' + (busy ? 'Checking for new runs' : 'Refresh history') + '"' + (busy ? ' disabled' : '') + '>' +
      IC.refresh + '<span class="w">' + (busy ? 'Checking…' : 'Refresh') + '</span></button></div>';
  }
  function skeleton(label) {
    var g = '';
    for (var i = 0; i < 2; i++) {
      g += '<div class="rr-hday"><i class="rr-skel" style="width:140px;height:20px"></i></div>';
      for (var j = 0; j < 2; j++) g += '<div class="rr-hrow sk"><i class="rr-skel" style="width:46%;height:22px"></i><i class="rr-skel" style="width:30%;height:18px"></i><i class="rr-skel" style="width:60%;height:18px"></i></div>';
    }
    return '<p class="rr-hwait" role="status">' + esc(label) + '</p>' + g;
  }
  function goClean(label) { return '<a class="rr-btn pri" href="#clean">' + CLEAN_IC + esc(label) + '</a>'; }
  // "38 min · 28 m²": a number never wraps away from its unit.
  function meta(text) { return esc(text).replace(/(\d) /g, '$1&nbsp;'); }
  function roomsLine(r) {
    var parts = [];
    if (r.rooms_state === 'loading') parts.push('<i class="rr-skel rr-hsk" aria-label="Getting rooms"></i>');
    else if (r.rooms_state === 'pending') parts.push('<span class="dim">Rooms load on next refresh</span>');
    else if (r.rooms_state === 'failed') parts.push('<span class="dim">Rooms not recorded</span>');
    else if (r.rooms) parts.push(esc(r.rooms));
    if (r.meta) parts.push(meta(r.meta));
    return parts.join('<span class="dot"> · </span>');
  }
  function row(r) {
    var v = VERDICT[r.verdict] || VERDICT.stopped, on = open === r.id;
    var h = '<button type="button" class="rr-hrow ' + r.verdict + (on ? ' open' : '') + '" data-run="' + r.id + '" aria-expanded="' + on + '">' +
      '<span class="l1"><span class="t">' + esc(r.span) + '</span><span class="v ' + v[0] + '">' + IC[v[1]] + esc(r.result) + '</span></span>' +
      '<span class="l2">' + (IC[r.start.icon] || IC.hand) + esc(r.start.text) + '</span>' +
      '<span class="l3">' + roomsLine(r) + '</span></button>';
    if (on && !sideMQ.matches) h += '<div class="rr-hdet inline">' + detail(r) + '</div>';
    return h;
  }
  function list() {
    var h = '';
    if (D.cleaning) {
      h += '<a class="rr-hrow now" href="#clean">' + '<span class="l1"><span class="v busy">' + IC.clean + 'Cleaning now</span>' +
        (D.cleaning.since ? '<span class="t2">since ' + esc(D.cleaning.since) + '</span>' : '') + '</span>' +
        '<span class="l2">Open Clean to follow it ›</span></a>';
    }
    D.groups.forEach(function (g) {
      h += '<h3 class="rr-hday">' + esc(g.day) + '</h3>';
      g.rows.forEach(function (r) { h += row(r); });
    });
    return h;
  }
  function body() {
    if (!D && !failed) return skeleton('Getting runs from the robot…');
    if (!D) return errorBox();
    if (D.state === 'signedout' || D.state === 'notready') {
      return '<div class="rr-empty">' + IC.robot + '<b>Roborock isn\'t set up yet.</b><p>The Clean tab shows what to do next.</p>' + goClean('Go to Clean') + '</div>';
    }
    var any = D.count > 0, h = '';
    if (!any && running()) return skeleton('Getting runs from the robot…');
    if (!any && trouble()) return errorBox();
    if (any && trouble()) h += '<div class="rr-note warn small">' + IC.warn + '<div>Couldn\'t reach the robot, so newer runs may be missing.</div></div>';
    if (!any) {
      return h + (D.cleaning ? list() : '') + '<div class="rr-empty">' + IC.history + '<b>No cleans in the last 2 weeks.</b><p>Start one from the Clean tab.</p>' + goClean('Go to Clean') + '</div>';
    }
    return h + list();
  }

  /* ── detail ── */
  function detail(r) {
    var v = VERDICT[r.verdict] || VERDICT.stopped;
    var h = '<div class="rr-dhead"><h3>' + esc(r.head) + '</h3>' +
      '<div class="v ' + v[0] + '">' + IC[v[1]] + esc(r.result) + '</div>' +
      '<div class="st">' + (IC[r.start.icon] || IC.hand) + esc(r.start.text) + '</div>' +
      (r.meta ? '<div class="mt">' + meta(r.meta) + '</div>' : '') + '</div>';
    if (r.chips && r.chips.length) {
      h += '<ul class="rr-chips" aria-label="Rooms cleaned">' + r.chips.map(function (c) {
        return '<li class="' + (c.area ? 'area' : '') + '"><i style="background:' + esc(c.color) + '"></i>' + esc(c.name) + '</li>';
      }).join('') + '</ul>';
    }
    if (r.note) h += '<div class="rr-note small">' + IC.info + '<div>' + esc(r.note) + '</div></div>';
    h += '<div class="rr-dmap">' + mapPart(r) + '</div>';
    return h;
  }
  function mapPart(r) {
    var m = maps[r.id];
    if (r.map === 'failed') return off('This run\'s map wasn\'t kept.');
    if (r.map === 'none') return off(running() ? 'Getting the map…' : 'This run\'s map loads on next refresh.');
    if (!m) { getMap(r.id); return off('Getting the map…', true); }
    if (m === 'loading') return off('Getting the map…', true);
    if (m.off) return off(m.off === 'pending' ? 'This run\'s map loads on next refresh.' : m.off === 'net' ? 'Couldn\'t load this map. Tap the run again to retry.' : 'This run\'s map wasn\'t kept.');
    return svg(m);
  }
  function off(text, busy) {
    return '<div class="rr-mapoff' + (busy ? ' busy' : '') + '" role="status">' + (busy ? '' : IC.history) + '<span>' + esc(text) + '</span></div>';
  }
  function getMap(id) {
    maps[id] = 'loading';
    fetch(URLS.map + '?id=' + encodeURIComponent(id), {credentials: 'same-origin'}).then(function (r) { return r.json(); })
      .then(function (m) { maps[id] = m; }, function () { maps[id] = {off: 'net'}; })
      .then(function () { if (open === id) draw(); });
  }
  function svg(M) {
    var rot = M.named ? R.rot() : 0, landS = rot === 90 || rot === 270;
    var vw = landS ? M.h : M.w, vh = landS ? M.w : M.h;
    var tf = rot === 90 ? 'translate(' + M.h + ' 0) rotate(90)' : rot === 180 ? 'translate(' + M.w + ' ' + M.h + ') rotate(180)' : rot === 270 ? 'translate(0 ' + M.w + ') rotate(270)' : '';
    function rp(x, y) {
      if (rot === 90) return [M.h - y, x];
      if (rot === 180) return [M.w - x, M.h - y];
      if (rot === 270) return [y, M.w - x];
      return [x, y];
    }
    // Markers and the path are sized in screen px once the drawing's real scale is known (fitMap).
    var px = Math.max(vw, vh) / (R.phoneMQ.matches ? 340 : 600), mr = R.phoneMQ.matches ? 13 : 16;
    var h = '<svg class="rr-map rr-hmap locked" viewBox="0 0 ' + vw + ' ' + vh + '" role="img" aria-label="Map of this run' + (M.end === 'stopped' ? ', with where it stopped' : '') + '">' +
      '<g transform="' + tf + '">';
    if (M.floor) h += '<path class="floor" d="' + M.floor + '"/>';
    if (M.grey) h += '<path class="grey" d="' + M.grey + '"/>';
    (M.rooms || []).forEach(function (room) {
      h += '<path class="room' + (room.covered ? ' cov' : ' unc') + '" fill="' + (room.covered ? esc(room.color) : '#4a515c') + '" d="' + room.d + '">' +
        (room.name ? '<title>' + esc(room.name) + '</title>' : '') + '</path>';
    });
    if (M.walls) h += '<path class="walls" d="' + M.walls + '"/>';
    if (M.path && M.path.length > 1) {
      h += '<polyline class="rr-path" data-w="' + (R.phoneMQ.matches ? 3 : 4) + '" points="' + M.path.map(function (p) { return p[0] + ',' + p[1]; }).join(' ') + '" style="stroke-width:' + ((R.phoneMQ.matches ? 1.5 : 2) * px) + 'px"/>';
    }
    h += '</g>';
    if (M.dock) {
      var dq = rp(M.dock[0], M.dock[1]);
      // As on Clean: 1.5 map px per screen px.
      h += '<g class="dock" data-at="' + dq[0] + ' ' + dq[1] + '" data-k="1.5" transform="translate(' + dq[0] + ' ' + dq[1] + ') scale(' + px + ')"><rect x="-9" y="-5.5" width="18" height="11" rx="3" fill="#0B0D10" stroke="#fff" stroke-width="1.8"/></g>';
    }
    var last = M.path && M.path.length > 1 ? M.path[M.path.length - 1] : null, end = last && M.end;
    if (end) {
      // Screen px, as the Clean tab's marker: 32 px across on the wall, 26 on a phone (white edge).
      var q = rp(last[0], last[1]);
      h += '<g class="rr-end ' + M.end + '" data-at="' + q[0] + ' ' + q[1] + '" data-k="1" transform="translate(' + q[0] + ' ' + q[1] + ') scale(' + (px / 1.5) + ')">' +
        (M.end === 'stopped'
          ? '<circle class="ed" r="' + (mr + 2) + '"/><circle class="ew" r="' + mr + '"/><circle class="ec" r="' + (mr - 3) + '"/>' +
            '<text y="' + (mr * 0.36) + '" text-anchor="middle" style="font-size:' + Math.round(mr * 1.15) + 'px">!</text>'
          : '<circle r="' + (mr - 3) + '" class="ring"/>') + '</g>';
    }
    h += '</svg>';
    var legend = '';
    if (!end) legend = '';
    else if (M.end === 'stopped') legend = '<span><svg viewBox="-12 -12 24 24" aria-hidden="true"><circle r="11" fill="#dc2626"/></svg>Stopped here</span>';
    else if (M.end === 'ended') legend = '<span><svg viewBox="-12 -12 24 24" aria-hidden="true"><circle r="9" class="ring"/></svg>Ended here</span>';
    return h + (legend ? '<div class="rr-legend rr-hleg">' + legend + '</div>' : '');
  }

  /* ── page ── */
  function draw() {
    if (!showing) return;
    var pg = H.querySelector('.rr-hpg'), top = pg ? pg.scrollTop : 0;
    var r = open !== null && D ? find(open) : null;
    var side = sideMQ.matches && r;
    H.innerHTML = '<div class="rr-pg rr-hpg' + (side ? ' split' : '') + '"><div class="rr-card rr-hlist">' + header() + body() + '</div>' +
      (side ? '<aside class="rr-card rr-hdet side" aria-label="Run details">' + detail(r) + '</aside>' : '') + '</div>';
    pg = H.querySelector('.rr-hpg');
    if (pg) pg.scrollTop = top;
    fitMap();
  }
  // The drawing scales to its box; markers and the path keep their size on screen.
  function fitMap() {
    var svg = H.querySelector('svg.rr-hmap');
    if (!svg) return;
    var box = svg.getBoundingClientRect(), vb = svg.viewBox.baseVal;
    var s = vb && vb.width ? Math.min(box.width / vb.width, box.height / vb.height) : 0;
    if (!s) return;
    svg.querySelectorAll('[data-at]').forEach(function (g) {
      g.setAttribute('transform', 'translate(' + g.dataset.at + ') scale(' + (+g.dataset.k / s) + ')');
    });
    var line = svg.querySelector('.rr-path[data-w]');
    if (line) line.style.strokeWidth = (+line.dataset.w / s) + 'px';
  }
  H.addEventListener('click', function (ev) {
    var t = ev.target;
    if (t.closest('[data-href]') || t.closest('[data-retry]')) { failed = false; overdue = false; pollFrom = 0; if (!D) draw(); refresh(); return; }
    var b = t.closest('.rr-hrow[data-run]');
    if (b) {
      var id = +b.dataset.run;
      if (maps[id] && maps[id].off === 'net') delete maps[id];
      open = open === id && !sideMQ.matches ? null : id;
      draw();
      var el = H.querySelector('.rr-hrow[data-run="' + id + '"]');
      if (el && !sideMQ.matches && open === id) el.scrollIntoView({block: 'nearest'});
    }
  });
  sideMQ.addEventListener('change', function () { pick(); draw(); });
  window.addEventListener('resize', function () { if (showing) fitMap(); });
  window.bdhRoborockHistory = {
    shown: shown,
    select: function (id) { if (id) open = id; }
  };
  // Opened straight on #history (app.js ran first and found no History script yet).
  if (location.hash === '#history' && root.dataset.overlay !== '1') shown(true);
})();
