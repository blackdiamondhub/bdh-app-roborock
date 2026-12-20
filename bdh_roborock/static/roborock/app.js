/* Roborock clean page. Draws the state from api/state (polled) and the map
   from api/map (fetched when its revision changes). Room choice stays in the
   page; every command goes to api/command and the server decides. */
(function () {
  'use strict';
  var root = document.getElementById('rr');
  if (!root) return;
  var URLS = {state: root.dataset.stateUrl, map: root.dataset.mapUrl, command: root.dataset.commandUrl,
              settings: root.dataset.settingsUrl, seen: root.dataset.seenUrl, rotation: root.dataset.rotationUrl};
  var ADMIN = root.dataset.admin === '1';
  var SHOW = root.dataset.show || '';
  var OVERLAY = root.dataset.overlay === '1';
  // The tab is in the URL (#history); the hub's overlay only ever shows Clean.
  function tabNow() { return !OVERLAY && location.hash === '#history' ? 'history' : 'clean'; }
  var TAB = tabNow();
  var CSRF = (document.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
  var phoneMQ = matchMedia('(max-width:700px)');
  // The overlay and the phone: while the robot needs help, the map moves up under the header.
  var narrowMQ = matchMedia('(max-width:1100px)');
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
    cross: I('<path d="M6 6l12 12M18 6L6 18"/>'),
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
    spin: I('<path d="M12 3a9 9 0 1 0 9 9"/>'),
    rotate: I('<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4.5V11h-6.5"/><rect x="9" y="9" width="6" height="6" rx="1"/>'),
    history: I('<path d="M3.5 12a8.5 8.5 0 1 0 2.5-6"/><path d="M3 4v4.5h4.5"/><path d="M12 7.5V12l3 2"/>'),
    voice: I('<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>'),
    hub: I('<rect x="3" y="4.5" width="18" height="12" rx="2"/><path d="M8.5 20h7M12 16.5V20"/>'),
    routine: I('<rect x="3.5" y="5" width="17" height="15" rx="2"/><path d="M3.5 10h17M8 3v4M16 3v4"/>'),
    hand: I('<path d="M8 13V5.5a1.5 1.5 0 0 1 3 0V12M11 11V4.5a1.5 1.5 0 0 1 3 0V12M14 11.5V6a1.5 1.5 0 0 1 3 0v7.5a6.5 6.5 0 0 1-6.5 6.5h-.6a6 6 0 0 1-4.8-2.4L3.6 15a1.5 1.5 0 0 1 2.3-1.9L8 15"/>'),
    refresh: I('<path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4.5V11h-6.5"/>')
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
  // drawnMap: the drawing the SVG on screen was built from. MAP may move on
  // while a re-render is held back (a hold in progress); taps, hit tests and
  // resizes use only what is drawn.
  var drawnMap = null;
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

  /* ── map ──
     Rotation: quarter turns, saved on the hub per robot map (S.map_id, stable
     across restarts) and handed back in every state reply as S.map_rot (null:
     the hub has none), so all screens share it and a kiosk that loses its
     storage keeps it (#27). Browser storage is only read once, to move an
     older screen's turn to the hub, and still written with the hub's confirmed
     turn so an older version shows the same turn. ?rot= is a preview: never saved.
     The drawing turns inside a
     <g>; labels, the dock and the robot are placed at turned points but drawn
     upright at a constant on-screen size.
     Taps: a room shape may select the same chip as the list, and only while
     the drawing was proven against the binding the page shows (MAP.bind ===
     the rev and MAP.gen === the gen the controls were drawn for). The server
     checks again at send time. */
  var Q = new URLSearchParams(location.search);
  var ROT_PREFIX = 'roborock.rot.';
  var PREVIEW = Q.has('rot');
  var rot = 0, rotFor, mapScale = 0;
  // Saves from this screen go one at a time, so the last tap is the last
  // write: rotBusy is the one in flight, rotWant the newest turn waiting
  // behind it (earlier waiting taps are dropped). rotHub is the hub's
  // confirmed turn for rotFor (null: none, shown upright); a save that fails
  // goes back to it. Only confirmed turns are mirrored to browser storage, so
  // a failed one can't be moved up later as an older screen's turn.
  // rotEpoch moves when a save starts and ends: a state reply asked for
  // before the latest save finished may carry the old turn, so poll() drops
  // its map_rot.
  var rotBusy = false, rotWant = null, rotHub = null, rotEpoch = 0;
  function rotSaving() { return (rotBusy ? 1 : 0) + (rotWant ? 1 : 0); }
  function okRot(v) { return typeof v === 'number' && [0, 90, 180, 270].indexOf(v) >= 0; }
  function localRot(id) {
    try { var v = localStorage.getItem(ROT_PREFIX + id); return v === null ? null : +v; } catch (e) { return null; }
  }
  function mirrorRot(id, v) {
    try { if (localRot(id) !== v) localStorage.setItem(ROT_PREFIX + id, String(v)); } catch (e) { /* storage off */ }
  }
  function setRot(v) {
    if (v === rot) return;
    rot = v; mapScale = 0;
  }
  function saveRot(id, v, migrate) {
    if (!URLS.rotation) return;
    rotWant = {id: id, rot: v, migrate: !!migrate};
    if (!rotBusy) sendRot();
  }
  function sendRot() {
    var w = rotWant; rotWant = null;
    rotBusy = true; rotEpoch++;
    var body = {map_id: w.id, rot: w.rot}; if (w.migrate) body.migrate = true;
    fetch(URLS.rotation, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': CSRF}, body: JSON.stringify(body)})
      .then(function (r) { return r.ok ? r.json() : null; })
      .catch(function () { return null; })
      .then(function (j) {
        rotBusy = false; rotEpoch++;
        if (S) delete S.map_rot;   // the state on hand is older than this save: wait for the next poll
        if (w.id !== rotFor) { if (rotWant) sendRot(); return; }   // the map changed meanwhile
        // The hub's answer is the turn in force (a migration may find one already there).
        var ok = j && j.map_id === w.id && okRot(j.rot);
        if (ok) { rotHub = j.rot; mirrorRot(w.id, j.rot); }
        if (rotWant) { sendRot(); return; }   // a later tap: it decides what shows
        var v = okRot(rotHub) ? rotHub : 0;
        if (v !== rot) { setRot(v); render(true); }
      });
  }
  function syncRot() {
    var id = S ? S.map_id || null : null;
    if (PREVIEW) {
      if (id !== rotFor) { rotFor = id; var p = +Q.get('rot'); setRot(okRot(p) ? p : 0); }
      return;
    }
    var hub = S ? S.map_rot : undefined;
    if (id !== rotFor) {
      rotFor = id; rotWant = null; rotHub = okRot(hub) ? hub : null;
      setRot(okRot(hub) ? hub : 0);
      if (!id) return;
      if (hub === null) {
        // The hub has none yet: an older version kept this screen's turn in the browser. Move it once.
        var old = localRot(id);
        if (okRot(old) && old) { setRot(old); saveRot(id, old, true); }
      } else if (okRot(hub)) mirrorRot(id, hub);
      return;
    }
    // Same map: follow the hub (another screen may have turned it; none is
    // upright). Last write wins. undefined: a reply poll() didn't trust.
    if (!id || hub === undefined || rotSaving()) return;
    if (okRot(hub)) { rotHub = hub; mirrorRot(id, hub); } else if (hub === null) rotHub = null; else return;
    setRot(okRot(rotHub) ? rotHub : 0);
  }
  function land() { return rot === 90 || rot === 270; }
  function rp(x, y) {   // a drawing point -> its point in the turned view
    var M = drawnMap;
    if (rot === 90) return [M.h - y, x];
    if (rot === 180) return [M.w - x, M.h - y];
    if (rot === 270) return [y, M.w - x];
    return [x, y];
  }
  function rgTransform() {
    var M = drawnMap;
    if (rot === 90) return 'translate(' + M.h + ' 0) rotate(90)';
    if (rot === 180) return 'translate(' + M.w + ' ' + M.h + ') rotate(180)';
    if (rot === 270) return 'translate(0 ' + M.w + ') rotate(270)';
    return '';
  }
  // A trailing number stays with the word before it ("Unnamed / room 1",
  // never "Unnamed room / 1").
  var NBSP = '\u00a0';
  function keepNumber(name) { return String(name).replace(/ (\d+)$/, NBSP + '$1'); }
  function nameHtml(name) { return esc(keepNumber(name)).replace(/\u00a0/g, '&nbsp;'); }
  // A label too wide for its room breaks at the space nearest its middle
  // (never the one before a trailing number). Returns 1 or 2 lines.
  // A label's width in em, measured in the font the map draws it in (app.css .rr-map text).
  var measureCtx = null;
  function labelEm(text, style) {
    try {
      measureCtx = measureCtx || document.createElement('canvas').getContext('2d');
      measureCtx.font = style + ' 100px system-ui,"Segoe UI",Roboto,Arial,sans-serif';
      return measureCtx.measureText(text).width / 100;
    } catch (e) { return text.length * 0.62; }
  }
  function labelLines(name, fits) {
    var s = keepNumber(name);
    if (fits(s)) return [s];
    var best = null;
    for (var i = 0; i < s.length; i++) {
      if (s[i] !== ' ') continue;
      var a = s.slice(0, i), b = s.slice(i + 1);
      if (!best || Math.max(a.length, b.length) < Math.max(best[0].length, best[1].length)) best = [a, b];
    }
    return best || [s];
  }
  function mapDrawn() { return !!(S.map && S.map.available && drawnMap && !drawnMap.off); }
  function unmatched() { return !!(drawnMap && drawnMap.match === 'unmatched'); }
  // The drawing on screen must be the one the latest state calls current and
  // proven (S.map.rev names the drawing and its match): as soon as a state
  // reply rejects it, taps stop, even while the new map is still on its way.
  function tapOK() {
    return !!(MAP && MAP === drawnMap && !MAP.off && MAP.match === 'ok' &&
      S.map && S.map.available && S.map.match === 'ok' && MAP.key === S.map.rev &&
      MAP.bind && MAP.bind === S.rev && MAP.bind === drawnRev &&
      MAP.gen === S.gen && MAP.gen === drawnGen && S.rooms_ok);
  }
  function tappable() { return tapOK() && !roomsLocked(); }
  // The marker is "where it is now" only on the drawing the state vouched for:
  // while a newer drawing is on its way, the old one shows the hollow last-known ring.
  function markerNow() {
    var mk = (S.robot || {}).marker;
    return !!(mk && mk.current && drawnMap && !drawnMap.off && S.map && drawnMap.key === S.map.rev && drawnMap.gen === S.gen);
  }
  function rectsOf(d) {   // "M x y h w v h h-w z" ... -> [[x, y, w, h]]
    var out = [], re = /M(-?[\d.]+) (-?[\d.]+)h(-?[\d.]+)v(-?[\d.]+)h-?[\d.]+z/g, m;
    while ((m = re.exec(d || ''))) out.push([+m[1], +m[2], +m[3], +m[4]]);
    return out;
  }
  function screenScale() {   // screen px per map unit (measured; estimated before the first draw)
    if (mapScale) return mapScale;
    return phoneMQ.matches ? 1.1 : 1.5;
  }
  function discs() {   // rooms too small to hit get a 48 px disc at their label point (view coords)
    var s = screenScale(), out = [];
    if (!tappable()) return out;
    drawnMap.rooms.forEach(function (room) {
      if (!room.tap || room.kind !== 'room') return;
      var b = room.box, bw = (b[2] - b[0]) * s, bh = (b[3] - b[1]) * s;
      if (bw >= 48 && bh >= 48) return;
      var q = rp(room.lx, room.ly);
      out.push({room: room, x: q[0], y: q[1], r: 24 / s});
    });
    return out;
  }
  function mapSvg() {
    var M = drawnMap, r = S.robot || {}, job = S.job, s = screenScale(), un = unmatched(), canTap = tappable();
    var anySel = !whole && Object.keys(sel).length > 0;
    var tags = {};
    if (job && job.rooms) job.rooms.forEach(function (c) { tags[c.seg] = c.tag; });
    var vw = land() ? M.h : M.w, vh = land() ? M.w : M.h;
    var fs = (phoneMQ.matches ? 14 : 17) / s;
    var h = '<svg class="rr-map' + (anySel && !job ? ' has-sel' : '') + (canTap ? '' : ' locked') + (un ? ' unbound-all' : '') +
      '" viewBox="0 0 ' + vw + ' ' + vh + '" data-rot="' + rot + '" role="group" aria-label="Map' + (rot ? ', turned ' + rot + ' degrees' : '') + '">';
    // Not a room: flat grey with a fine hatch (never a status colour).
    h += '<defs><pattern id="rr-hatch" width="' + (8 / s) + '" height="' + (8 / s) + '" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">' +
      '<rect width="' + (8 / s) + '" height="' + (8 / s) + '" fill="#3a404a"/><rect width="' + (2 / s) + '" height="' + (8 / s) + '" fill="#4d5562"/></pattern>' +
      // The chosen rooms' ring: about 3 screen px, whatever the zoom.
      '<filter id="rr-selo" x="-50%" y="-50%" width="200%" height="200%"><feMorphology in="SourceAlpha" operator="dilate" radius="' + (3 / s) + '" result="m"/>' +
      // The copies are see-through at night: the ring is solid either way.
      '<feComponentTransfer in="m" result="d"><feFuncA type="linear" slope="4"/></feComponentTransfer>' +
      '<feFlood class="selo-c"/><feComposite in2="d" operator="in" result="ring"/><feMerge><feMergeNode in="ring"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>';
    h += '<g class="rr-draw" transform="' + rgTransform() + '">';
    if (M.floor) h += '<path class="floor" d="' + M.floor + '"/>';
    if (M.grey) h += '<path class="grey" d="' + M.grey + '"/>';
    M.rooms.forEach(function (room) {
      var area = room.kind === 'area', cls = 'room' + (M.boxes ? ' box' : '') + (area ? ' area unbound' : un ? ' unbound' : '');
      if (job) { if (tags[room.seg] === 'done') cls += ' done'; else if (tags[room.seg] === 'now') cls += ' now'; }
      else if (!area && !un && (sel[room.seg] || whole)) cls += ' sel';
      h += '<path class="' + cls + '" data-seg="' + room.seg + '" fill="' + (area || un ? 'url(#rr-hatch)' : esc(room.color)) + '" d="' + room.d + '" style="stroke-width:' + (2.4 / s) + 'px">' +
        (room.name && !area ? '<title>' + esc(room.name) + '</title>' : '') + '</path>';
    });
    if (M.walls) h += '<path class="walls" d="' + M.walls + '" pointer-events="none"/>';
    h += '<g class="selo" filter="url(#rr-selo)">' + selOutline() + '</g>';
    h += '</g>';
    discs().forEach(function (c) {
      h += '<circle class="hit" data-seg="' + c.room.seg + '" cx="' + c.x + '" cy="' + c.y + '" r="' + c.r + '"/>';
    });
    // On the dock the robot is drawn on the dock: its last map position is
    // wherever it stopped before it docked.
    var at = r.docked && M.dock ? M.dock : M.robot, rq = at && !r.docked ? rp(at[0], at[1]) : null, rr = 13 * 1.5 / s;
    // Stuck or needing help: a red marker where it stopped (UX: 32 px core on
    // the wall, 26 px on the phone). It blinks only when the drawing is newer
    // than the error; otherwise it is the hollow "Last known position" ring.
    var mk = r.marker || null, mr = phoneMQ.matches ? 13 : 16, mkNow = markerNow();
    if (mk && M.robot) { at = M.robot; rq = rp(at[0], at[1]); rr = (mr + 2) / s; }
    // Labels stay upright and never overlap: rooms before areas, bigger
    // first; one that would collide yields (its room still matches its chip
    // by colour). A label under the robot moves just below it. An unmatched
    // map gets no labels.
    if (!un) {
      var placed = [];
      M.rooms.filter(function (room) { return room.name; }).sort(function (a, b) {
        var ua = a.kind === 'area' ? 1 : 0, ub = b.kind === 'area' ? 1 : 0;
        var aa = (a.box[2] - a.box[0]) * (a.box[3] - a.box[1]), ab = (b.box[2] - b.box[0]) * (b.box[3] - b.box[1]);
        return (ua - ub) || (!!sel[b.seg] - !!sel[a.seg]) || (ab - aa) || (a.seg - b.seg);
      }).forEach(function (room) {
        var area = room.kind === 'area', f = area ? fs * 0.85 : fs, q = rp(room.lx, room.ly), b = room.box;
        // The room's extent on screen (turned a quarter, width and height swap).
        var rw = land() ? b[3] - b[1] : b[2] - b[0], rh = land() ? b[2] - b[0] : b[3] - b[1];
        var style = area ? 'italic 500' : /^Unnamed room/.test(room.name) ? 'italic 600' : '600', lh = f * 1.15;
        // Measured width plus the outline and a little air on each side.
        var lw = function (l) { return labelEm(l, style) * f + 6 / s; };
        var lines = labelLines(room.name, function (l) { return lw(l) <= rw; });
        var w = Math.max.apply(null, lines.map(lw)), ht = lh * lines.length;
        // Still too wide for its room (or two lines too tall): it yields.
        if (w > rw || (lines.length > 1 && ht > rh)) return;
        var box = [q[0] - w / 2, q[1] - ht / 2, q[0] + w / 2, q[1] + ht / 2];
        if (rq && box[0] < rq[0] + rr && box[2] > rq[0] - rr && box[1] < rq[1] + rr && box[3] > rq[1] - rr) {
          q = [q[0], rq[1] + rr + ht / 2 + 1]; box = [q[0] - w / 2, q[1] - ht / 2, q[0] + w / 2, q[1] + ht / 2];
        }
        if (placed.some(function (o) { return box[0] < o[2] && box[2] > o[0] && box[1] < o[3] && box[3] > o[1]; })) return;
        placed.push(box);
        var cls = area ? 'area' : /^Unnamed room/.test(room.name) ? 'un' : '';
        var y0 = q[1] - ht / 2 + lh / 2 + f * 0.35;
        h += '<text class="' + cls + '" data-seg="' + room.seg + '" x="' + q[0] + '" y="' + y0 + '" style="font-size:' + f + 'px;stroke-width:' + (2.6 / s) + 'px">' +
          (lines.length === 1 ? nameHtml(lines[0]) : lines.map(function (l, i) {
            return '<tspan x="' + q[0] + '" y="' + (y0 + i * lh) + '">' + nameHtml(l) + '</tspan>';
          }).join('')) + '</text>';
      });
    }
    // Markers keep a constant on-screen size and stay upright (they sit
    // outside the turned drawing). The dock is drawn as the legend shows it;
    // a docked robot sits just above it so both stay visible.
    var k = 1.5 / s, dq = M.dock ? rp(M.dock[0], M.dock[1]) : null;
    if (dq) {
      h += '<g class="dock" pointer-events="none" transform="translate(' + dq[0] + ' ' + dq[1] + ') scale(' + k + ')"><rect x="-9" y="-5.5" width="18" height="11" rx="3" fill="#0B0D10" stroke="#fff" stroke-width="1.8"/></g>';
    }
    if (at && mk && M.robot) {
      var mp = rp(at[0], at[1]), u = 1 / s;   // marker units are screen px
      h += '<g class="stuck ' + (mkNow ? 'current' : 'lastknown') + '" pointer-events="none" data-r="' + mr + '" transform="translate(' + mp[0] + ' ' + mp[1] + ') scale(' + u + ')">' +
        (mkNow
          ? '<circle class="pulse" r="' + mr + '"/><circle class="edge-d" r="' + (mr + 2) + '"/><circle class="edge-w" r="' + mr + '"/><circle class="core" r="' + (mr - 3) + '"/>' +
            '<text class="bang" y="' + (mr * 0.36) + '" style="font-size:' + Math.round(mr * 1.15) + 'px">!</text>'
          : '<circle class="ring-d" r="' + (mr - 1.5) + '"/><circle class="hollow" r="' + (mr - 1.5) + '"/>' +
            '<text class="bang hollow" y="' + (mr * 0.36) + '" style="font-size:' + Math.round(mr * 1.05) + 'px">!</text>') + '</g>';
    } else if (at) {
      var p = r.docked && dq ? [dq[0], dq[1] - 14.5 * k] : rp(at[0], at[1]);
      h += '<g class="robot" pointer-events="none" transform="translate(' + p[0] + ' ' + p[1] + ') scale(' + k + ')">' +
        (r.tone === 'bad' ? '<circle r="13" fill="#b91c1c" opacity=".35"/>' : '') +
        '<circle r="7.5" fill="#fff" stroke="#0B0D10" stroke-width="1.5"/><circle r="2.6" cy="-2" fill="none" stroke="#0B0D10" stroke-width="1.3"/></g>';
    }
    return h + '</svg>';
  }
  // Copies of the chosen rooms, drawn over the walls inside the ring filter.
  function selOutline() {
    var M = drawnMap;
    if (!M || M.off || S.job || unmatched()) return '';
    return M.rooms.filter(function (room) { return room.kind !== 'area' && (whole || sel[room.seg]); }).map(function (room) {
      return '<path data-seg="' + room.seg + '" fill="' + esc(room.color) + '" d="' + room.d + '"/>';
    }).join('');
  }
  // Redraw the map at its measured size (labels and tap discs are sized in screen px).
  function fitMap() {
    var svg = document.querySelector('.rr-map');
    if (!svg || !mapDrawn()) return;
    var box = svg.getBoundingClientRect(), vw = land() ? drawnMap.h : drawnMap.w, vh = land() ? drawnMap.w : drawnMap.h;
    var sc = Math.min(box.width / vw, box.height / vh);
    if (!sc || Math.abs(sc - mapScale) < 0.01) return;
    mapScale = sc;
    var tmp = document.createElement('div');
    tmp.innerHTML = mapSvg();
    svg.parentNode.replaceChild(tmp.firstChild, svg);
  }
  // Which room a screen point is on: the room shape under it wins; only off
  // every shape does a small room's 48 px disc count, and only if exactly one
  // disc covers the point. Returns the map room or null.
  function hitAt(clientX, clientY) {
    var svg = document.querySelector('.rr-map'), g = svg && svg.querySelector('.rr-draw');
    var M = drawnMap;
    if (!svg || !g || !M || M.off) return null;
    var pt = svg.createSVGPoint(); pt.x = clientX; pt.y = clientY;
    var d = pt.matrixTransform(g.getScreenCTM().inverse()), v = pt.matrixTransform(svg.getScreenCTM().inverse());
    for (var i = 0; i < M.rooms.length; i++) {
      var room = M.rooms[i], rects = room._rects || (room._rects = rectsOf(room.d));
      for (var j = 0; j < rects.length; j++) {
        var q = rects[j];
        if (d.x >= q[0] && d.x < q[0] + q[2] && d.y >= q[1] && d.y < q[1] + q[3]) return room;
      }
    }
    var on = discs().filter(function (c) { return Math.pow(v.x - c.x, 2) + Math.pow(v.y - c.y, 2) <= c.r * c.r; });
    return on.length === 1 ? on[0].room : null;
  }
  // A map tap selects exactly the chip for the same segment, nothing else.
  function mapTap(ev) {
    var room = hitAt(ev.clientX, ev.clientY);
    if (!room || S.job) return;
    if (unmatched()) { toast('This map doesn\'t match the robot\'s rooms right now. Choose rooms from the list.', 'info'); return; }
    if (room.kind === 'area') { toast('Unnamed area can\'t be chosen. Choose rooms from the list.', 'info'); return; }
    if (roomsLocked()) { toggle(room.seg); return; }   // explains why nothing can be chosen
    if (!tapOK() || !room.tap || !byName()[room.seg]) return;
    toggle(room.seg);
  }
  function rotateMap() {
    setRot((rot + 90) % 360);
    // Saved on the hub for every screen; the turn shows at once, whatever the reply.
    if (rotFor && !PREVIEW) saveRot(rotFor, rot, false);
    render(true);
    var b = document.querySelector('[data-rotate]'); if (b) b.focus();
    var lv = document.getElementById('rot-live'); if (lv) lv.textContent = rot ? 'Map turned ' + rot + ' degrees' : 'Map back to its usual way up';
  }
  // Fetch the drawing when its key or the link changes (a restart or
  // idle-stop mints a new link for the very same drawing, and a drawing
  // checked for the old link never enables taps). Replies are numbered: one
  // that arrives after a newer request, or for a key or link that's no longer
  // current, is dropped.
  function mapWanted() { return S.gen + '|' + S.map.rev; }
  function loadMap() {
    if (!S.map || !S.map.available) { if (MAP && !MAP.off) { MAP = null; mapKey = null; } return; }
    var want = mapWanted();
    if (want === mapKey || want === mapWant) return;
    var seq = ++mapSeq; mapWant = want;
    fetch(URLS.map, {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (m) {
      if (seq !== mapSeq) return;
      mapWant = null;
      // The map or the link moved on while this was in flight; the next poll asks again.
      if (!S.map || want !== mapWanted() || m.key !== S.map.rev || (!m.off && m.gen !== S.gen)) return;
      MAP = m.off ? {off: m.off} : m; mapKey = want; mapScale = 0; render(true);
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
    if (S.state === 'error') h += '<div class="rr-note bad">' + IC.warn + '<div>' + esc(r.note || 'Once the robot is free, press its power button to carry on, or tap Send home.') + '</div></div>';
    return h;
  }

  /* ── room picker ── */
  function roomChip(r) {
    var on = !!(sel[r.seg] || whole);
    var cls = 'rr-room' + (r.unnamed ? ' un' : '') + (on ? ' sel' : '');
    return '<button type="button" class="' + cls + '" data-seg="' + r.seg + '" aria-pressed="' + on + '"' + (roomsLocked() ? ' aria-disabled="true"' : '') + '>' +
      '<span class="sw" style="background:' + esc(r.color) + '"></span><span class="nm">' + nameHtml(r.name) + '</span><span class="ck">' + IC.check + '</span></button>';
  }
  function jobChip(c) {
    var tag = c.tag === 'done' ? '<span class="tag done">' + IC.check + 'Done</span>'
      : '<span class="tag ' + (c.tag === 'now' ? 'now' : 'next') + '">' + {now: 'Now', next: 'Next', skipped: 'Skipped', stopped: 'Stopped', lastseen: 'Last seen'}[c.tag] + '</span>';
    return '<button type="button" class="rr-room job" data-seg="' + c.seg + '" aria-disabled="true"><span class="sw" style="background:' + esc(c.color) + '"></span><span class="nm">' + nameHtml(c.name) + '</span>' + tag + '</button>';
  }
  function holdLabel() {
    var r = S.robot || {};
    if (r.disabled) return {dis: r.disabled};
    if (r.dockbusy) return {dis: 'Dock busy · try in a minute'};
    var px = passes > 1 ? ' · ' + passes + ' passes' : '';
    if (whole) return {lbl: 'Clean whole home', sub: 'Starts the robot\'s full clean'};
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
  function mapCard(top) {
    var r = S.robot || {}, drawn = mapDrawn();
    var h = '<section class="rr-card rr-mapcard' + (top ? ' top' : '') + (drawn && land() ? ' land' : '') + '" id="map"><div class="rr-maphd"><span class="floor">Map</span><span class="grow"></span>' +
      (drawn && tappable() ? '<span class="hint">' + (phoneMQ.matches ? 'Tap rooms to choose' : 'Tap rooms on the map too') + '</span>' : '') +
      (drawn ? '<button type="button" class="rr-rotbtn" data-rotate aria-label="Rotate map a quarter turn" title="Rotate map">' + IC.rotate + '<span>Rotate</span></button>' : '') +
      '</div>';
    if (!S.map || !S.map.available || !drawnMap || drawnMap.off) {
      var loading = S.map && S.map.available && !drawnMap;
      var off = drawnMap && drawnMap.off === 'unsupported'
        ? '<b>This map can\'t be drawn here</b><span>Choose rooms from the list.</span>'
        : '<b>Map unavailable</b><span>It comes back when Roborock\'s cloud answers.</span>';
      return h + '<div class="rr-mapwrap">' + (loading ? '<div class="rr-skel rr-skmap"></div>' :
        '<div class="rr-mapoff">' + IC.mapoff + off + '</div>') + '</div></section>';
    }
    var stale = S.map.stale || r.stale, un = unmatched();
    var areas = !un && drawnMap.rooms.some(function (room) { return room.kind === 'area'; });
    var mk = r.marker, robotDrawn = r.docked && drawnMap.dock ? drawnMap.dock : drawnMap.robot;
    var legendRobot = mk && drawnMap.robot
      ? (markerNow()
        ? '<span class="lg-stuck"><svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8.5" fill="#dc2626" stroke="#fff" stroke-width="2"/></svg>' + (mk.stuck === false ? 'Stopped here' : 'Stuck here') + '</span>'
        : '<span class="lg-last"><svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="7.5" fill="none" stroke="#dc2626" stroke-width="3"/></svg>Last known position</span>')
      // A saved drawing (#19) carries no robot until a live status puts it on the dock.
      : robotDrawn ? '<span><svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="7" fill="#fff" stroke="#0B0D10" stroke-width="1.5"/></svg>Robot</span>' : '';
    h += (un ? '<div class="rr-note small rr-mapnote">' + IC.info + '<div>This map doesn\'t match the robot\'s rooms right now, so it can\'t be tapped. Choose rooms from the list.</div></div>' : '') +
      '<div class="rr-mapwrap">' + mapSvg() +
      (stale ? '<div class="rr-mapstale">' + IC.clock + 'Map from ' + esc(S.map.at) + (r.unreach || S.reauth ? ' · Not updating' : '') + '</div>' : '') + '</div>' +
      '<div class="rr-legend">' + legendRobot +
      '<span><svg viewBox="0 0 20 20"><rect x="3" y="5.5" width="14" height="9" rx="2.5" fill="#0B0D10" stroke="#fff" stroke-width="1.6"/></svg>Dock</span>' +
      (areas ? '<span><svg viewBox="0 0 20 20"><defs><pattern id="lg-h" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="5" height="5" fill="#3a404a"/><rect width="1.4" height="5" fill="#5d6675"/></pattern></defs><rect x="2" y="2" width="16" height="16" rx="3" fill="url(#lg-h)"/></svg>Not a room</span>' : '') +
      '</div><div class="rr-sr" aria-live="polite" id="rot-live"></div></section>';
    return h;
  }
  function connecting() {
    var sk = ''; for (var i = 0; i < 12; i++) sk += '<div class="rr-skel rr-skroom"></div>';
    // The map saved at the last stop (#19) shows straight away; otherwise the skeleton.
    var map = S.map && S.map.available ? mapCard()
      : '<section class="rr-card rr-mapcard"><div class="rr-maphd"><span class="floor">Map</span></div><div class="rr-mapwrap"><div class="rr-skel rr-skmap"></div></div></section>';
    return '<div class="rr-pg rr-cleanpg"><section class="rr-card rr-strip"><div class="rr-status"><div class="rr-sico busy">' + IC.robot + '</div><div class="rr-sinfo"><div class="rr-stitle">Connecting to the robot…</div>' +
      '<div class="rr-facts"><span class="f">Usually takes a few seconds.</span></div></div></div></section><div class="rr-row' + (mapDrawn() && land() ? ' land' : '') + '">' +
      '<section class="rr-card rr-core"><div class="rr-h"><h2>Choose rooms to clean</h2></div><div class="rr-rooms">' + sk +
      '</div><div class="rr-actbar"><button type="button" class="bdh-hold" data-bdh-hold disabled><span class="lbl">Connecting…</span><span class="sub"></span></button></div></section>' +
      map + '</div></div>';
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
  /* ── the last clean ── */
  function lastCard() {
    var L = S.last;
    if (!L) return '';
    var head;
    if (L.verdict === 'completed') head = '<span class="v ok">' + IC.check + 'Completed</span>';
    else if (L.verdict === 'failed') head = '<span class="v bad">' + IC.cross + (L.reason ? 'Didn\'t finish: ' + esc(L.reason) : 'Didn\'t finish') + '</span>';
    else head = '<span class="v slate">' + IC.info + 'Stopped early</span>';
    var line2 = L.rooms ? esc(L.rooms) + (L.stop ? ' · ' + esc(L.stop) : '') : esc(L.summary || '');
    return '<section class="rr-card rr-last' + (L.verdict === 'failed' ? ' failed' : '') + '" id="last"><div class="rr-lbody"><h2>Last clean</h2>' +
      '<div class="rr-l1">' + head + '<span class="when"><span class="dot">· </span>' + esc(L.day) + ' ' + esc(L.span) + '</span></div>' +
      (line2 ? '<div class="rr-l2">' + line2 + '</div>' : '') + '</div>' +
      ((L.seen || !OVERLAY) ? '<div class="rr-lacts">' +
        (L.seen ? '<button type="button" class="rr-btn rr-seen" data-seen>Mark as seen</button>' : '') +
        (OVERLAY ? '' : '<a class="rr-btn rr-tohist" href="#history" data-run="' + esc(L.begin) + '">History ›</a>') + '</div>' : '') +
      '</section>';
  }
  /* ── the dock (#23) ── */
  function dockCard() {
    var D = S.dock;
    if (!D || !D.items || !D.items.length) return '';
    // From an old sample: the same "not updated recently" clock as the header.
    var stale = S.robot && S.robot.stale ? STALE : '';
    var h = '<section class="rr-card rr-dock" id="dock" role="status"><div class="rr-dhd">' + IC.warn + '<h2>' + stale + 'Dock needs attention</h2></div><ul class="rr-dlist">';
    h += D.items.map(function (it) {
      return '<li><b>' + esc(it.name) + '</b><span class="sep" aria-hidden="true"> · </span><span class="act">' + esc(it.action) + '</span></li>';
    }).join('');
    h += '</ul>';
    // Overlay: the footer only when it names tonight's clean (keeps the card short).
    if (D.footer && (!OVERLAY || D.timed)) h += '<div class="rr-dfoot">' + esc(D.footer) + '</div>';
    return h + '</section>';
  }
  function view() {
    if (S.state === 'signedout' || S.state === 'notready') return fullNote();
    if (S.state === 'connecting') return connecting();
    var pg = '<div class="rr-pg rr-cleanpg' + (!S.job ? ' has-dockbar' : '') + '">';
    // Phone and overlay: while it needs help, the red note and then the map (and its marker) sit right under the header.
    if (S.state === 'error' && narrowMQ.matches) {
      return pg + statusStrip() + notes() + mapCard(true) + dockCard() + '<div class="rr-row"><div class="rr-col">' + lastCard() + coreCard() + '</div></div></div>';
    }
    // Wide and in error: the dock waits at the top of the left column, under the red note.
    if (S.state === 'error') {
      return pg + statusStrip() + notes() +
        '<div class="rr-row' + (mapDrawn() && land() ? ' land' : '') + '"><div class="rr-col">' + dockCard() + lastCard() + coreCard() + '</div>' + mapCard() + '</div></div>';
    }
    return pg + statusStrip() + notes() + dockCard() +
      '<div class="rr-row' + (mapDrawn() && land() ? ' land' : '') + '"><div class="rr-col">' + lastCard() + coreCard() + '</div>' + mapCard() + '</div></div>';
  }

  /* ── render & wire ── */
  function render(force) {
    if (!S) return;
    pruneSel();
    syncRot();
    var sig = JSON.stringify([S, mapKey, !!MAP, phoneMQ.matches, narrowMQ.matches, rot]);
    if (!force && sig === signature) return;
    // Never rebuild under a finger: replacing the button would cancel the hold.
    if (holding || document.querySelector('.bdh-hold[data-hold="holding"],.bdh-hold[data-hold="pending"]')) return;
    signature = sig;
    // What the controls on screen were drawn for. S may move on while a
    // re-render is held back (a hold in progress); every control acts only
    // for the link and room binding it was drawn with.
    drawnGen = S.gen; drawnRev = S.rev; drawnMap = MAP;
    var main = document.getElementById('rr-main'), scroll = main.firstElementChild ? main.firstElementChild.scrollTop : 0;
    main.innerHTML = view();
    if (main.firstElementChild) main.firstElementChild.scrollTop = scroll;
    wire();
    fitMap();
    showOnce();
  }
  // Opened from the phone push (?show=last): bring the stuck map, or else the
  // Last clean card, into view once. ?show=dock (#23): the dock card, if it's still there.
  var shown = SHOW !== 'last' && SHOW !== 'dock';
  function showOnce() {
    if (shown) return;
    var target = SHOW === 'dock' ? document.getElementById('dock')
      : S.state === 'error' ? document.getElementById('map') : document.getElementById('last');
    if (!target) { if (S.state !== 'connecting') shown = true; return; }
    shown = true;
    try { target.scrollIntoView({block: 'start'}); } catch (e) { target.scrollIntoView(); }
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
      svg.querySelectorAll('.room:not(.unbound)').forEach(function (p) { p.classList.toggle('sel', !!(sel[p.dataset.seg] || whole)); });
      var ring = svg.querySelector('.selo'); if (ring) ring.innerHTML = selOutline();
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
    room_hidden: 'That room isn\'t on the map. Choose the rooms again.',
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
    restart: 'Restart the Roborock app to send commands.',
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
  window.bdhRoborock = {decode: decode, outcome: outcome, IC: IC, esc: esc, toast: toast, CSRF: CSRF, phoneMQ: phoneMQ,
    rot: function () { syncRot(); return rot; },   // the turn for the map shown now (saved on the hub)
    setDot: setDot,
    // For the page tests: which room a screen point resolves to, and whether taps are live.
    hitAt: function (x, y) { var room = hitAt(x, y); return room ? room.seg : null; },
    tapOK: function () { return tapOK(); }, rotation: function () { return rot; },
    rotSaving: rotSaving,
    mapCurrent: function () { return !!MAP && MAP === drawnMap; }};
  // The intent captured when the current hold started (see intent()).
  var held = null;
  function wire() {
    var mw = document.querySelector('.rr-mapwrap');
    if (mw && mapDrawn()) mw.addEventListener('click', mapTap);
    var rb = document.querySelector('[data-rotate]');
    if (rb) rb.addEventListener('click', rotateMap);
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
    var sb = document.querySelector('[data-seen]');
    if (sb) sb.addEventListener('click', function () {
      sb.disabled = true;
      fetch(URLS.seen, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/json', 'X-CSRFToken': CSRF}, body: '{}'})
        .then(function (r) { return r.json().catch(function () { return {}; }); }, function () { return {}; })
        .then(function (j) {
          if (!j.ok && j.reason === 'busy') toast('The robot is busy. Try again once it\'s back on the dock.', 'info');
          else if (!j.ok && j.ok !== false) toast('Couldn\'t reach the hub. Try again.', 'error');
          poll(true);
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
  // State replies are numbered too: a reply that arrives after a newer
  // request was sent is dropped (it could bring back taps or rooms the newer
  // one took away), and only the newest request schedules the next poll.
  var timer = null, seenGen, drawnGen, drawnRev, stateSeq = 0;
  function poll(now) {
    clearTimeout(timer);
    var seq = ++stateSeq, ep = rotEpoch;
    fetch(URLS.state, {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (s) {
      if (seq !== stateSeq) return;
      // Asked for before this screen's latest turn was saved: its map_rot may be the old one.
      if (s && (ep !== rotEpoch || rotSaving())) delete s.map_rot;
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
      dot();
      loadMap();
    }).catch(function () {}).then(function () {
      if (seq === stateSeq && TAB === 'clean') timer = setTimeout(poll, document.hidden ? POLL * 10 : POLL);
    });
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden && TAB === 'clean') poll(true); });
  /* ── tabs ── */
  // The Clean tab's dot: red while the robot needs help, amber while the dock needs attention (#23); red wins.
  function setDot(help, dock) {
    var d = document.querySelector('.rr-tab[data-tab="clean"] .rr-dot');
    if (!d) return;
    d.hidden = !help && !dock;
    d.classList.toggle('amber', !help && !!dock);
    d.parentNode.setAttribute('aria-label', help ? 'Clean, robot needs help' : dock ? 'Clean, dock needs attention' : 'Clean');
  }
  function dot() {
    setDot(!!(S && S.state === 'error'), !!(S && S.dock && S.dock.items && S.dock.items.length));
  }
  function showTab(initial) {
    TAB = tabNow();
    document.getElementById('rr-main').hidden = TAB !== 'clean';
    var hist = document.getElementById('rr-hist'); if (hist) hist.hidden = TAB !== 'history';
    document.querySelectorAll('.rr-tab').forEach(function (a) {
      var on = a.dataset.tab === TAB; a.classList.toggle('on', on);
      if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    if (TAB !== 'clean') clearTimeout(timer);
    else if (initial !== true) { clearTimeout(timer); poll(true); render(true); }
    if (window.bdhRoborockHistory) window.bdhRoborockHistory.shown(TAB === 'history');
  }
  window.addEventListener('hashchange', showTab);
  document.addEventListener('click', function (ev) {
    var a = ev.target.closest && ev.target.closest('.rr-tohist');
    if (a && window.bdhRoborockHistory) window.bdhRoborockHistory.select(+a.dataset.run);
  });
  var lastPhone = phoneMQ.matches, lastNarrow = narrowMQ.matches;
  window.addEventListener('resize', function () {
    if (phoneMQ.matches !== lastPhone || narrowMQ.matches !== lastNarrow) {
      lastPhone = phoneMQ.matches; lastNarrow = narrowMQ.matches; render(true); return;
    }
    fitMap();
  });
  try { S = JSON.parse(document.getElementById('rr-initial').textContent); } catch (e) { S = null; }
  if (S) seenGen = S.gen;
  render(true);
  if (S) loadMap();
  dot();
  if (TAB === 'clean') poll();
  // history.js loads after this file and picks the tab up from the hash itself.
  showTab(true);
})();
