/* Roborock clean page. Draws the state from api/state (polled) and the map
   from api/map (fetched when its revision changes). Room choice stays in the
   page; every command goes to api/command and the server decides. */
(function () {
  'use strict';
  var root = document.getElementById('rr');
  if (!root) return;
  var URLS = {state: root.dataset.stateUrl, map: root.dataset.mapUrl, command: root.dataset.commandUrl,
              settings: root.dataset.settingsUrl};
  var ADMIN = root.dataset.admin === '1';
  var CSRF = (document.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
  var phoneMQ = matchMedia('(max-width:700px)');
  var POLL = 3000;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function I(p) { return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + p + '</svg>'; }
  var IC = {
    robot: I('<circle cx="12" cy="12" r="9"/><circle cx="12" cy="9" r="2.4"/><path d="M6.5 15.5c3.2 2 7.8 2 11 0"/>'),
    clean: I('<circle cx="12" cy="12" r="9"/><circle cx="12" cy="9" r="2.4"/><path d="M6.5 15.5c3.2 2 7.8 2 11 0"/>'),
    home: I('<path d="M4 11l8-7 8 7v8.5a1 1 0 0 1-1 1h-4.5v-6h-5v6H5a1 1 0 0 1-1-1z"/>'),
    pause: I('<path d="M9 5v14M15 5v14"/>'),
    play: I('<path d="M7 4.5l12 7.5-12 7.5z"/>'),
    check: I('<path d="M5 12.5l4.5 4.5L19 7.5"/>'),
    warn: I('<path d="M12 3.5l9.5 16.5h-19z"/><path d="M12 10v4.5M12 17.5v.01"/>'),
    info: I('<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.01"/>'),
    clock: I('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>'),
    bin: I('<path d="M5 7h14l-1.3 12.2a1.5 1.5 0 0 1-1.5 1.3H7.8a1.5 1.5 0 0 1-1.5-1.3z"/><path d="M9 7V4.5h6V7"/>'),
    drop: I('<path d="M12 3.5s6 6.6 6 10.5a6 6 0 0 1-12 0c0-3.9 6-10.5 6-10.5z"/>'),
    sun: I('<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4"/>'),
    wifioff: I('<path d="M3 3l18 18"/><path d="M8.6 16a5 5 0 0 1 6.8 0M5.5 12.5a9.5 9.5 0 0 1 4-2.3M2.5 9a14 14 0 0 1 4.2-2.7M14 10.3a9.5 9.5 0 0 1 4.5 2.2M17 6.6A14 14 0 0 1 21.5 9M12 19.5v.01"/>'),
    lock: I('<rect x="5" y="10.5" width="14" height="10" rx="2"/><path d="M8 10.5V7.5a4 4 0 0 1 8 0v3"/>'),
    house: I('<path d="M3.5 11.5L12 4l8.5 7.5"/><path d="M6 10v10h12V10"/>'),
    mapoff: I('<path d="M3 3l18 18"/><path d="M9 4.5l6 2 5.5-2v12.5M15 19.5l-6-2-5.5 2V7"/>'),
    spin: I('<path d="M12 3a9 9 0 1 0 9 9"/>')
  };
  function batt(p) {
    var w = Math.max(1, Math.round(16 * p / 100));
    return '<svg viewBox="0 0 28 16" aria-hidden="true"><rect x="1" y="1.5" width="22" height="13" rx="3" fill="none" stroke="currentColor" stroke-width="2"/><rect x="24.5" y="5.5" width="2.5" height="5" rx="1" fill="currentColor"/><rect x="4" y="4.5" width="' + w + '" height="7" rx="1.5" fill="' + (p < 20 ? '#ff9a9a' : 'currentColor') + '"/></svg>';
  }
  var STALE = '<span class="rr-stale" title="Not updated recently" aria-label="Not updated recently">' + IC.clock + '</span>';

  /* ── toast: the hub's when embedded, else our own ── */
  var toastEl = document.getElementById('rr-toast');
  function toast(msg, level) {
    if (window.bdh && window.bdh.embedded && window.bdh.toast) { window.bdh.toast(msg, level); return; }
    toastEl.className = 'rr-toast ' + (level || 'info'); toastEl.textContent = msg; toastEl.hidden = false;
    // On phones the hold bar is pinned to the bottom; sit above it so the result on the bar stays readable.
    var bar = document.getElementById('actbar');
    toastEl.style.bottom = bar && getComputedStyle(bar).position === 'fixed' ? bar.getBoundingClientRect().height + 'px' : '';
    clearTimeout(toastEl._h); toastEl._h = setTimeout(function () { toastEl.hidden = true; }, 4000);
  }
  window.bdh = window.bdh || {};
  if (!window.bdh.embedded) window.bdh.toast = toast;

  /* ── state ── */
  var S = null, MAP = null, mapKey = null, mapSeq = 0, mapWant = null;
  // selRev: the room binding the current selection was made on. If the server's
  // binding changes, the selection is dropped rather than sent against new ids.
  var sel = {}, selRev = null, whole = false, passes = 1, holding = false;
  var signature = '';

  /* ── night theme (the hub's rule: 18:00-06:00 local) ── */
  function theme() { var h = new Date().getHours(); document.body.classList.toggle('theme-night', h >= 18 || h < 6); }
  theme(); setInterval(theme, 60000);

  // A write's reply. Only the server's documented answers count:
  //   200 {result:'ok', reason:null} | {result:'maybe'|'not_sent', reason:<string>}
  //   400 {result:'not_sent', reason:<string>}
  // Anything else (another status, an unknown result, ok with a reason, not
  // JSON, no answer) means the request may have reached the robot: "Not
  // confirmed", never "Started" or "Not sent".
  var BAD = {result: 'maybe', reason: 'bad_reply'};
  function decode(status, j) {
    if (!j || typeof j !== 'object' || Array.isArray(j)) return BAD;
    var str = typeof j.reason === 'string' && j.reason.length > 0;
    if (status === 200) {
      if (j.result === 'ok' && j.reason === null) return {result: 'ok', reason: null};
      if ((j.result === 'maybe' || j.result === 'not_sent') && str) return {result: j.result, reason: j.reason};
      return BAD;
    }
    if (status === 400 && j.result === 'not_sent' && str) return {result: 'not_sent', reason: j.reason};
    return BAD;
  }
  function post(url, body) {
    return fetch(url, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': CSRF}, body: JSON.stringify(body)})
      .then(function (r) {
        return r.json().then(function (j) { return decode(r.status, j); }, function () { return BAD; });
      }, function () { return {result: 'maybe', reason: 'network'}; });
  }

  function byName() { var o = {}; (S.rooms || []).forEach(function (r) { o[r.seg] = r; }); return o; }
  function locked() { var r = S.robot || {}; return !!(S.job || r.disabled || r.dockbusy); }
  function roomsLocked() { return locked() || !S.rooms_ok; }
  function selIds() { return (S.rooms || []).filter(function (r) { return sel[r.seg]; }).map(function (r) { return r.seg; }); }
  function names(ids) { var b = byName(); return ids.map(function (id) { return b[id] ? b[id].name : 'Room'; }); }
  function clearSel() { sel = {}; selRev = null; }
  function pruneSel() {
    var b = byName();
    Object.keys(sel).forEach(function (k) { if (!b[k]) delete sel[k]; });
    if (roomsLocked()) clearSel();
    if (!Object.keys(sel).length) selRev = null;
    if (locked()) whole = false;
  }
  // What a hold would send right now: the action, rooms, binding, passes and
  // the link (account + robot) the page was drawn for. Captured when the hold
  // starts and compared when it completes.
  function intent() {
    if (whole) return {action: 'whole', gen: drawnGen};
    return {action: 'rooms', segments: selIds(), rev: selRev, passes: passes, gen: drawnGen};
  }

  /* ── map ── */
  function mapSvg() {
    var M = MAP, r = S.robot || {}, job = S.job, lockedMap = roomsLocked();
    var anySel = !whole && Object.keys(sel).length > 0;
    var tags = {};
    if (job && job.rooms) job.rooms.forEach(function (c) { tags[c.seg] = c.tag; });
    // Markers and labels are drawn for a map about 316 units wide; scale them to this one.
    var k = Math.max(M.w, M.h * 316 / 455) / 316;
    function n(v) { return Math.round(v * k * 100) / 100; }
    var h = '<svg class="rr-map' + (anySel && !job ? ' has-sel' : '') + (lockedMap ? ' locked' : '') + '" viewBox="0 0 ' + M.w + ' ' + M.h + '" style="--k:' + n(1) + '" role="group" aria-label="Map">';
    if (M.floor) h += '<path class="floor" d="' + M.floor + '"/>';
    if (M.grey) h += '<path class="grey" d="' + M.grey + '"/>';
    M.rooms.forEach(function (room) {
      var cls = 'room' + (M.boxes ? ' box' : '');
      if (job) { if (tags[room.seg] === 'done') cls += ' done'; else if (tags[room.seg] === 'now') cls += ' now'; }
      else if (sel[room.seg] || whole) cls += ' sel';
      // Display only: rooms are chosen from the list (see ui.map_json).
      h += '<path class="' + cls + '" data-seg="' + room.seg + '" fill="' + esc(room.color) + '" d="' + room.d + '"><title>' + esc(room.name) + '</title></path>';
    });
    if (M.walls) h += '<path class="walls" d="' + M.walls + '" pointer-events="none"/>';
    M.rooms.forEach(function (room) {
      if (!room.name) return;
      h += '<text class="' + (/^Unnamed room/.test(room.name) ? 'un' : '') + '" x="' + room.lx + '" y="' + (room.ly + n(4)) + '" style="font-size:calc(var(--lfs) * ' + n(1) + ')">' + esc(room.name) + '</text>';
    });
    if (M.dock) h += '<g pointer-events="none"><rect x="' + (M.dock[0] - n(6)) + '" y="' + (M.dock[1] - n(3)) + '" width="' + n(12) + '" height="' + n(6) + '" rx="' + n(2) + '" fill="#0B0D10" stroke="#fff" stroke-width="' + n(1.2) + '"/></g>';
    // On the dock the robot is drawn on the dock: its last map position is
    // wherever it stopped before it docked.
    var at = r.docked && M.dock ? M.dock : M.robot;
    if (at) {
      h += '<g class="robot" transform="translate(' + at[0] + ' ' + at[1] + ') scale(' + n(1) + ')">' +
        (r.tone === 'bad' ? '<circle r="13" fill="#b91c1c" opacity=".35"/>' : '') +
        '<circle r="7.5" fill="#fff" stroke="#0B0D10" stroke-width="1.5"/><circle r="2.6" cy="-2" fill="none" stroke="#0B0D10" stroke-width="1.3"/></g>';
    }
    return h + '</svg>';
  }
  // Fetch the drawing when its key changes. Replies are numbered: one that
  // arrives after a newer request, or for a key that's no longer current,
  // is dropped.
  function loadMap() {
    if (!S.map || !S.map.available) { if (MAP && !MAP.off) { MAP = null; mapKey = null; } return; }
    if (S.map.rev === mapKey || S.map.rev === mapWant) return;
    var seq = ++mapSeq; mapWant = S.map.rev;
    fetch(URLS.map, {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (m) {
      if (seq !== mapSeq) return;
      mapWant = null;
      if (m.key !== S.map.rev) return;   // the map moved on while this was in flight; the next poll asks again
      MAP = m.off ? {off: m.off} : m; mapKey = m.key; render(true);
    }).catch(function () { if (seq === mapSeq) mapWant = null; });
  }

  /* ── status strip ── */
  function ctlButtons() {
    var r = S.robot || {};
    if (!r.ctl || !r.ctl.length) return '';
    var off = r.ctlOff ? ' disabled' : '';
    return '<div class="rr-ctl">' + r.ctl.map(function (c) {
      if (c === 'pause') return '<button type="button" class="rr-btn" data-act="pause"' + off + '>' + IC.pause + 'Pause</button>';
      if (c === 'resume') return '<button type="button" class="rr-btn pri" data-act="resume"' + off + '>' + IC.play + 'Resume</button>';
      return '<button type="button" class="rr-btn" data-act="home"' + off + '>' + IC.home + 'Send home</button>';
    }).join('') + '</div>';
  }
  function statusStrip() {
    var r = S.robot, tone = r.tone === 'slate' ? '' : r.tone;
    var h = '<section class="rr-card rr-strip' + (r.stale ? ' is-stale' : '') + '"><div class="rr-status"><div class="rr-sico ' + tone + '">' + (IC[r.ico] || IC.robot) + '</div><div class="rr-sinfo">';
    h += '<div class="rr-stitle">' + (r.stale ? STALE : '') + '<span>' + esc(r.t) + '</span>' +
      (r.pill ? '<span class="rr-pill ' + r.pill[0] + '">' + IC[r.pill[1]] + esc(r.pill[2]) + '</span>' : '') +
      (r.unreach ? '<span class="rr-pill slate">' + IC.clock + 'Not updating</span>' : '') +
      (r.batt != null ? '<span class="rr-batt" aria-label="Battery ' + r.batt + ' percent">' + (r.stale ? STALE : '') + batt(r.batt) + r.batt + '%</span>' : '') + '</div>';
    h += '<div class="rr-facts"><span class="f">' + esc(r.sub) + '</span>';
    if (r.facts2) h += '<span class="f">' + IC.clock + '<span>' + esc(r.facts2) + '</span></span>';
    h += '</div></div>' + ctlButtons() + '</div>';
    if (r.prog != null) h += '<div class="rr-prog" role="progressbar" aria-label="This clean" aria-valuenow="' + r.prog + '" aria-valuemin="0" aria-valuemax="100"><i style="width:' + r.prog + '%"></i></div>';
    return h + '</section>';
  }
  function notes() {
    var h = '', r = S.robot || {};
    if (S.link === 'unreachable') h += '<div class="rr-note">' + IC.info + '<div>Can\'t reach the robot on the home network. Check that it\'s switched on and in Wi-Fi range. This page keeps trying by itself.</div></div>';
    if (S.link === 'stale') h += '<div class="rr-note small">' + IC.clock + '<div>No update from the robot for a minute. Still trying; the buttons work if it answers.</div></div>';
    if (S.reauth) h += '<div class="rr-note warn">' + IC.warn + '<div>' + (ADMIN
      ? 'Roborock signed the hub out. Cleaning still works over the home network, but the map won\'t update until you sign in again. <a class="lnk" href="' + esc(URLS.settings) + '" data-bdh-nav="hub_settings_app" data-bdh-args=\'["roborock"]\'>Sign in again ›</a>'
      : 'An admin needs to sign in to Roborock again. Cleaning still works; the map won\'t update until then.') + '</div></div>';
    if (S.checking && ADMIN) h += '<div class="rr-note small">' + IC.spin + '<div>Checking the Roborock sign-in… Cleaning works meanwhile.</div></div>';
    if (!S.rooms_ok && S.link !== 'unreachable' && !r.dockbusy && !r.disabled && !S.job) h += '<div class="rr-note">' + IC.mapoff + '<div>' +
      (S.rooms_off === 'floors' ? 'This robot has more than one saved floor, so choosing rooms is off. “Whole home” still works.'
                                : 'The hub can\'t check the robot\'s rooms right now. Choosing rooms is off until it can; “Whole home” still works.') + '</div></div>';
    if (S.state === 'error') h += '<div class="rr-note bad">' + IC.warn + '<div>Once the robot is free, press its power button to carry on, or tap Send home.</div></div>';
    return h;
  }

  /* ── room picker ── */
  function roomChip(r) {
    var on = !!(sel[r.seg] || whole);
    var cls = 'rr-room' + (r.unnamed ? ' un' : '') + (on ? ' sel' : '');
    return '<button type="button" class="' + cls + '" data-seg="' + r.seg + '" aria-pressed="' + on + '"' + (roomsLocked() ? ' aria-disabled="true"' : '') + '>' +
      '<span class="sw" style="background:' + esc(r.color) + '"></span><span class="nm">' + esc(r.name) + '</span><span class="ck">' + IC.check + '</span></button>';
  }
  function jobChip(c) {
    var tag = c.tag === 'done' ? '<span class="tag done">' + IC.check + 'Done</span>'
      : '<span class="tag ' + (c.tag === 'now' ? 'now' : 'next') + '">' + {now: 'Now', next: 'Next', skipped: 'Skipped', stopped: 'Stopped', lastseen: 'Last seen'}[c.tag] + '</span>';
    return '<button type="button" class="rr-room job" data-seg="' + c.seg + '" aria-disabled="true"><span class="sw" style="background:' + esc(c.color) + '"></span><span class="nm">' + esc(c.name) + '</span>' + tag + '</button>';
  }
  function holdLabel() {
    var r = S.robot || {};
    if (r.disabled) return {dis: r.disabled};
    if (r.dockbusy) return {dis: 'Dock busy · try in a minute'};
    var px = passes > 1 ? ' · ' + passes + ' passes' : '';
    if (whole) return {lbl: 'Clean whole home', sub: 'Every room, including unnamed ones'};
    if (!S.rooms_ok) return {dis: 'Rooms unavailable', sub: S.rooms_off === 'floors' ? 'More than one saved floor' : 'The robot\'s rooms can\'t be checked right now'};
    var ids = selIds(), n = ids.length;
    if (!n) return {dis: 'Choose rooms first'};
    var nm = names(ids), joined = nm.join(' + '), max = phoneMQ.matches ? 24 : 44;
    if (n <= 3 && joined.length <= max) return {lbl: 'Clean ' + joined + px};
    return {lbl: 'Clean ' + n + ' rooms' + px, sub: nm.length > 4 ? nm.slice(0, 3).join(', ') + ' and ' + (nm.length - 3) + ' more' : nm.join(', ')};
  }
  function coreCard() {
    var h, job = S.job;
    if (job) {
      h = '<section class="rr-card rr-core" id="rooms"><div class="rr-h"><h2>This clean</h2></div>';
      if (job.rooms && job.rooms.length) h += '<div class="rr-rooms job">' + job.rooms.map(jobChip).join('') + '</div>';
      h += '<div class="rr-note small" style="margin-top:' + (job.rooms && job.rooms.length ? 18 : 12) + 'px">' + IC.info + '<div>' +
        (job.returning ? 'The rest of this clean was cancelled.' : S.state === 'charging' ? 'It carries on by itself once charged.'
          : (S.robot || {}).noresume ? 'This clean stopped and can\'t be resumed from the hub. Send the robot home, then start a new clean.'
          : 'To clean other rooms, send the robot home first.') + '</div></div></section>';
      return h;
    }
    var dis = locked();
    h = '<section class="rr-card rr-core" id="rooms"><div class="rr-h"><h2>Choose rooms to clean</h2><span class="grow"></span>' +
      '<button type="button" class="rr-ghost" data-clear' + (Object.keys(sel).length || whole ? '' : ' disabled') + '>Clear</button></div>';
    h += '<div class="rr-picker"><button type="button" class="rr-home' + (whole ? ' on' : '') + '" data-whole aria-pressed="' + whole + '"' + (dis ? ' disabled' : '') + '>' + IC.house + 'Whole home</button></div>';
    h += '<div class="rr-rooms">' + (S.rooms || []).map(roomChip).join('') + '</div>';
    h += '<div class="rr-opts">';
    h += '<span class="lbl">Passes</span><div class="rr-seg" role="radiogroup" aria-label="Passes">' +
      [1, 2, 3].map(function (n) { return '<button type="button" role="radio" aria-checked="' + (passes === n) + '" class="' + (passes === n ? 'on' : '') + '" data-pass="' + n + '"' + (dis || whole ? ' disabled' : '') + '>' + n + '</button>'; }).join('') + '</div>';
    h += '<span class="rr-optnote">' + IC.info + 'Each room uses its own saved suction and mop settings.</span></div>';
    var hl = holdLabel();
    h += '<div class="rr-actbar dock" id="actbar"><button type="button" class="bdh-hold" data-bdh-hold id="clean-hold" data-hold-pending="Starting"' + (hl.dis ? ' disabled' : '') + '>' +
      '<span class="lbl">' + esc(hl.dis || hl.lbl) + '</span><span class="sub">' + esc(hl.sub || '') + '</span></button></div>';
    return h + '</section>';
  }
  function mapCard() {
    var r = S.robot || {};
    var h = '<section class="rr-card rr-mapcard"><div class="rr-maphd"><span class="floor">Map</span><span class="grow"></span></div>';
    if (!S.map || !S.map.available || !MAP || MAP.off) {
      var loading = S.map && S.map.available && !MAP;
      var off = MAP && MAP.off === 'unsupported'
        ? '<b>This map can\'t be drawn here</b><span>Choose rooms from the list.</span>'
        : '<b>Map unavailable</b><span>It comes back when Roborock\'s cloud answers.</span>';
      return h + '<div class="rr-mapwrap">' + (loading ? '<div class="rr-skel rr-skmap"></div>' :
        '<div class="rr-mapoff">' + IC.mapoff + off + '</div>') + '</div></section>';
    }
    var stale = S.map.stale || r.stale;
    h += '<div class="rr-mapwrap">' + mapSvg() +
      (stale ? '<div class="rr-mapstale">' + IC.clock + 'Map from ' + esc(S.map.at) + (r.unreach || S.reauth ? ' · Not updating' : '') + '</div>' : '') + '</div>' +
      '<div class="rr-legend"><span><svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="7" fill="#fff" stroke="#0B0D10" stroke-width="1.5"/></svg>Robot</span>' +
      '<span><svg viewBox="0 0 20 20"><rect x="3" y="6" width="14" height="8" rx="2" fill="none" stroke="#fff" stroke-width="1.6"/></svg>Dock</span></div></section>';
    return h;
  }
  function connecting() {
    var sk = ''; for (var i = 0; i < 12; i++) sk += '<div class="rr-skel rr-skroom"></div>';
    return '<div class="rr-pg rr-cleanpg"><section class="rr-card rr-strip"><div class="rr-status"><div class="rr-sico busy">' + IC.robot + '</div><div class="rr-sinfo"><div class="rr-stitle">Connecting to the robot…</div>' +
      '<div class="rr-facts"><span class="f">Usually takes a few seconds.</span></div></div></div></section><div class="rr-row">' +
      '<section class="rr-card rr-core"><div class="rr-h"><h2>Choose rooms to clean</h2></div><div class="rr-rooms">' + sk +
      '</div><div class="rr-actbar"><button type="button" class="bdh-hold" data-bdh-hold disabled><span class="lbl">Connecting…</span><span class="sub"></span></button></div></section>' +
      '<section class="rr-card rr-mapcard"><div class="rr-maphd"><span class="floor">Map</span></div><div class="rr-mapwrap"><div class="rr-skel rr-skmap"></div></div></section></div></div>';
  }
  function fullNote() {
    var h, link = '<a class="rr-btn pri" href="' + esc(URLS.settings) + '" data-bdh-nav="hub_settings_app" data-bdh-args=\'["roborock"]\'>';
    if (S.state === 'signedout') {
      h = '<div class="rr-empty">' + IC.robot + '<b>Roborock isn\'t connected yet</b><p>' +
        (ADMIN ? 'Sign in with the Roborock account the robot uses. You\'ll get a code by email.' : 'An admin can connect it in Settings.') + '</p>' +
        (ADMIN ? link + 'Sign in to Roborock ›</a>' : '') + '</div>';
    } else {
      h = '<div class="rr-empty">' + IC.lock + '<b>Roborock isn\'t ready yet</b><p>' +
        (ADMIN ? 'It needs local network access to talk to the robot. Allow it in Settings → Apps → Roborock → Manage.'
               : 'It needs an admin to finish setting it up in Settings.') + '</p>' +
        (ADMIN ? link + 'Open Roborock in Settings ›</a>' : '') + '</div>';
    }
    return '<div class="rr-center"><section class="rr-card">' + h + '</section></div>';
  }
  function view() {
    if (S.state === 'signedout' || S.state === 'notready') return fullNote();
    if (S.state === 'connecting') return connecting();
    return '<div class="rr-pg rr-cleanpg' + (!S.job ? ' has-dockbar' : '') + '">' + statusStrip() + notes() +
      '<div class="rr-row">' + coreCard() + mapCard() + '</div></div>';
  }

  /* ── render & wire ── */
  function render(force) {
    if (!S) return;
    pruneSel();
    var sig = JSON.stringify([S, mapKey, !!MAP, phoneMQ.matches]);
    if (!force && sig === signature) return;
    // Never rebuild under a finger: replacing the button would cancel the hold.
    if (holding || document.querySelector('.bdh-hold[data-hold="holding"],.bdh-hold[data-hold="pending"]')) return;
    signature = sig;
    // What the controls on screen were drawn for. S may move on while a
    // re-render is held back (a hold in progress); every control acts only
    // for the link and room binding it was drawn with.
    drawnGen = S.gen; drawnRev = S.rev;
    document.documentElement.style.setProperty('--lfs', phoneMQ.matches ? '14px' : '11px');
    var main = document.getElementById('rr-main'), scroll = main.firstElementChild ? main.firstElementChild.scrollTop : 0;
    main.innerHTML = view();
    if (main.firstElementChild) main.firstElementChild.scrollTop = scroll;
    wire();
  }
  function toggle(seg) {
    if (roomsLocked()) {
      var r = S.robot || {};
      toast(S.job ? 'Send the robot home first to choose other rooms.' : !S.rooms_ok && !locked() ? 'Rooms unavailable - the robot\'s rooms can\'t be checked right now.' : (r.disabled || 'The dock is busy.'), 'info');
      return;
    }
    if (whole) { whole = false; (S.rooms || []).forEach(function (r) { sel[r.seg] = 1; }); }
    if (sel[seg]) delete sel[seg]; else sel[seg] = 1;
    selRev = Object.keys(sel).length ? (selRev || drawnRev) : null;
    refreshSel();
  }
  function refreshSel() {
    document.querySelectorAll('.rr-core .rr-room:not(.job)').forEach(function (b) { var on = !!(sel[b.dataset.seg] || whole); b.classList.toggle('sel', on); b.setAttribute('aria-pressed', on); });
    var svg = document.querySelector('.rr-map');
    if (svg && !S.job) {
      svg.classList.toggle('has-sel', !whole && Object.keys(sel).length > 0);
      svg.querySelectorAll('.room').forEach(function (p) { p.classList.toggle('sel', !!(sel[p.dataset.seg] || whole)); });
    }
    var w = document.querySelector('[data-whole]'); if (w) { w.classList.toggle('on', whole); w.setAttribute('aria-pressed', whole); }
    document.querySelectorAll('[data-pass]').forEach(function (b) { b.disabled = locked() || whole; });
    var none = document.querySelector('[data-clear]'); if (none) none.disabled = !(whole || Object.keys(sel).length);
    var hb = document.getElementById('clean-hold');
    if (hb) {
      var hl = holdLabel();
      hb.disabled = !!hl.dis;
      if (window.bdh.hold && window.bdh.hold.label) window.bdh.hold.label(hb, hl.dis || hl.lbl, hl.sub || '');
    }
    signature = '';
  }
  var NOT_SENT = {
    map_changed: 'The map changed. Choose the rooms again.',
    map_unverified: 'The map can\'t be checked. Try again.',
    busy: 'Another command is running. Try again.',
    busy_robot: 'The robot is busy right now.',
    robot_error: 'The robot needs help first.',
    robot_refused: 'The robot said no. Check the robot.',
    floors: 'This robot has more than one floor. Use Whole home.',
    not_running: 'The robot isn\'t cleaning.',
    not_paused: 'There\'s nothing to resume.',
    already_home: 'The robot is already home.',
    timeout: 'The robot took too long to answer. Try again.',
    unsupported: 'This robot doesn\'t support that.',
    signedout: 'The Roborock account changed. Reload the page.',
    relinked: 'The robot changed. Choose again.',
    recovering: 'The hub is still closing the old connection. Try again in a minute.',
    changed: 'The choice changed during the hold. Hold again.',
    notready: 'The app isn\'t ready yet.'
  };
  // Only a confirmed 'ok' is "Started" and only 'not_sent' is "Not sent";
  // anything else is "Not confirmed".
  function outcome(res, okSub) {
    if (res && res.result === 'ok') return {state: 'ok', label: 'Started', sub: okSub, toast: 'Started' + (okSub ? ' · ' + okSub : '')};
    if (res && res.result === 'not_sent') {
      var why = NOT_SENT[res.reason] || 'Can\'t reach the robot. Try again.';
      return {state: 'err', label: 'Not sent', sub: why, toast: 'Not sent: ' + why.charAt(0).toLowerCase() + why.slice(1)};
    }
    return {state: 'maybe', label: 'Not confirmed', sub: 'Check the robot', toast: 'Not confirmed - check the robot.'};
  }
  window.bdhRoborock = {decode: decode, outcome: outcome};
  // The intent captured when the current hold started (see intent()).
  var held = null;
  function wire() {
    document.querySelectorAll('.rr-core .rr-room:not(.job)').forEach(function (b) { b.addEventListener('click', function () { toggle(+b.dataset.seg); }); });
    var w = document.querySelector('[data-whole]');
    if (w) w.addEventListener('click', function () { whole = !whole; clearSel(); refreshSel(); });
    var c = document.querySelector('[data-clear]');
    if (c) c.addEventListener('click', function () { whole = false; clearSel(); refreshSel(); });
    document.querySelectorAll('[data-pass]').forEach(function (b) {
      b.addEventListener('click', function () { passes = +b.dataset.pass; document.querySelectorAll('[data-pass]').forEach(function (x) { x.classList.toggle('on', x === b); x.setAttribute('aria-checked', x === b); }); refreshSel(); });
    });
    document.querySelectorAll('[data-act]').forEach(function (b) {
      var g = drawnGen;   // the link this button was drawn for, not whatever S says at click time
      b.addEventListener('click', function () {
        var a = b.dataset.act; b.disabled = true;
        toast(a === 'pause' ? 'Pausing…' : a === 'resume' ? 'Resuming…' : 'Sending the robot home…', 'info');
        post(URLS.command, {action: a, gen: g}).then(function (res) {
          var o = outcome(res, '');
          var done = {pause: 'Paused', resume: 'Resumed', home: 'Going home'}[a];
          toast(o.state === 'ok' ? done : o.toast, o.state === 'ok' ? 'success' : o.state === 'maybe' ? 'warning' : 'error');
        }).then(function () { b.disabled = false; poll(true); });
      });
    });
    var hb = document.getElementById('clean-hold');
    // Bound even while disabled: choosing a room enables it without a re-render.
    if (hb && window.bdh.hold) {
      hb.addEventListener('bdh:holdstart', function () { held = intent(); });
      window.bdh.hold(hb, function () {
        holding = true;
        // Send exactly what was chosen when the finger went down. If anything
        // changed since (rooms, passes, the binding, or the linked robot),
        // send nothing.
        var want = held, now = intent(); held = null;
        var p;
        if (!want || JSON.stringify(want) !== JSON.stringify(now)) {
          p = Promise.resolve({result: 'not_sent', reason: 'changed'});
        } else {
          p = post(URLS.command, want);
        }
        var what = want && want.action === 'whole' ? 'Whole home' : names((want && want.segments) || []).join(' + ');
        return p.then(function (res) {
          if (res.result === 'ok') { clearSel(); whole = false; passes = 1; }
          var o = outcome(res, what);
          delete o.toast;   // the result shows on the hold button itself
          return o;
        }).then(function (o) { setTimeout(function () { holding = false; poll(true); }, 2500); return o; });
      });
    }
  }

  /* ── polling ── */
  var timer = null, seenGen, drawnGen, drawnRev;
  function poll(now) {
    clearTimeout(timer);
    fetch(URLS.state, {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (s) {
      var relinked = seenGen !== undefined && s.gen !== seenGen;
      S = s; seenGen = S.gen;
      if (relinked) {
        // Another account or robot: nothing chosen on the old one carries over.
        if (window.bdh.hold && window.bdh.hold.cancel) window.bdh.hold.cancel();
        clearSel(); whole = false; passes = 1; held = null;
        toast('The robot changed. Choose again.', 'info');
        render(true);
      } else if (selRev && S.rev !== selRev && !holding) {
        // The room ids changed under the selection: never send it.
        if (window.bdh.hold && window.bdh.hold.cancel) window.bdh.hold.cancel();
        clearSel(); holding = false;
        toast('The rooms changed. Choose again.', 'info');
        render(true);
      } else render(false);
      loadMap();
    }).catch(function () {}).then(function () {
      timer = setTimeout(poll, document.hidden ? POLL * 10 : POLL);
    });
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) poll(true); });
  var lastPhone = phoneMQ.matches;
  window.addEventListener('resize', function () { if (phoneMQ.matches !== lastPhone) { lastPhone = phoneMQ.matches; render(true); } });
  try { S = JSON.parse(document.getElementById('rr-initial').textContent); } catch (e) { S = null; }
  if (S) seenGen = S.gen;
  render(true);
  if (S) loadMap();
  poll();
})();
