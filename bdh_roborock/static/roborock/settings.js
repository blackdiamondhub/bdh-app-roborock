/* Roborock account settings: email -> code -> (pick robot) -> signed in.
   The server keeps the state; this page only draws it and posts the steps. */
(function () {
  'use strict';
  var root = document.getElementById('rrs');
  if (!root) return;
  var U = root.dataset, body = document.getElementById('rrs-body');
  var CSRF = (root.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
  var S = JSON.parse(document.getElementById('rrs-initial').textContent);
  var flash = null;   // {kind, html} shown above the current step once
  var timer = null;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function I(p) { return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + p + '</svg>'; }
  var ICO = {
    info: I('<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.01"/>'),
    warn: I('<path d="M12 3.5l9.5 16.5h-19z"/><path d="M12 10v4.5M12 17.5v.01"/>'),
    ok: I('<path d="M5 12.5l4.5 4.5L19 7.5"/>'),
    bad: I('<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>')
  };
  function note(kind, html) { return '<div class="hst-note ' + (kind || '') + '" role="status">' + (ICO[kind] || ICO.info) + '<div>' + html + '</div></div>'; }
  var toastEl = document.getElementById('rr-toast');
  function toast(msg, level) {
    if (window.bdh && window.bdh.embedded && window.bdh.toast) { window.bdh.toast(msg, level); return; }
    toastEl.className = 'rr-toast ' + (level || 'info'); toastEl.textContent = msg; toastEl.hidden = false;
    clearTimeout(toastEl._h); toastEl._h = setTimeout(function () { toastEl.hidden = true; }, 4000);
  }
  window.bdh = window.bdh || {};
  if (!window.bdh.embedded) window.bdh.toast = toast;

  function post(url, data) {
    return fetch(url, {method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': CSRF}, body: JSON.stringify(data || {})})
      .then(function (r) { return r.json().then(function (j) { j._ok = r.ok; return j; }); })
      .catch(function () { return {_ok: false, error: 'unreachable'}; });
  }

  var ERR = {
    bad_email: ['', 'Enter the email you use in the Roborock app.'],
    no_account: ['bad', 'Not sent: Roborock has no account with that email. Check it matches the Roborock app.'],
    unreachable: ['bad', 'Roborock didn\'t answer. Nothing changed. Try again in a minute.'],
    wrong: ['bad', 'Not signed in: Roborock didn\'t accept that code. Check you used the newest email, then try again.'],
    bad_code: ['bad', 'Enter the 6-digit code from the email.'],
    expired: ['', 'That code has expired (codes last about 10 minutes). Nothing changed. Send a new code to sign in.'],
    attempts: ['bad', 'Too many tries with that code. Nothing changed. Send a new code to sign in.'],
    unsupported: ['warn', 'Signed in, but this account\'s robot isn\'t one the hub can control yet.'],
    no_robot: ['warn', 'Signed in, but there\'s no robot vacuum on this Roborock account.']
  };
  function errFlash(j) {
    if (j.error === 'wait') return {kind: '', html: 'Not sent: Roborock asked the hub to wait before sending another code. Try again after ' + esc(j.retry_text) + '.'};
    var e = ERR[j.error] || ERR.unreachable;
    return {kind: e[0], html: e[1]};
  }

  function emailRow(prefill, disabled) {
    var wait = S.next_send && S.next_send * 1000 > Date.now();
    return '<div class="hst-row"><div class="lbl"><b>Roborock email</b><small>The email you use in the Roborock app. Roborock emails a one-time code; the hub never asks for your Roborock password.</small></div>' +
      '<div class="ctl"><input class="hst-in txt" type="email" id="em" autocomplete="email" inputmode="email" placeholder="name@example.com" aria-label="Roborock email" value="' + esc(prefill || '') + '"' + (disabled ? ' disabled' : '') + '>' +
      '<button type="button" class="hst-btn" id="send"' + (disabled || wait ? ' disabled' : '') + '>' + (S.step === 'notready' ? 'Allow local network first' : wait ? 'Send code at ' + esc(S.next_send_text) : 'Send code') + '</button></div></div>';
  }
  function codeRow() {
    return '<div class="hst-row"><div class="lbl"><b>Code from the email</b><small>Sent to ' + esc(S.email) + '. It works until <span class="rrs-em">' + esc(S.expires_text) + '</span>.</small></div>' +
      '<div class="ctl"><input class="hst-in code" id="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" placeholder="••••••" aria-label="Code from the email"><button type="button" class="hst-btn" id="signin" disabled>Sign in</button></div></div>' +
      '<div class="hst-row"><div class="ctl"><button type="button" class="hst-btn ghost" id="resend" disabled>Send a new code</button><button type="button" class="hst-btn ghost" id="other">Use a different email</button></div></div>';
  }
  function robotCard() {
    var link = {local: ['ok', '✓ Connected'], cloud: ['amb', '⚠ Only through Roborock\'s cloud'], unreachable: ['amb', '⚠ Can\'t reach the robot'], unknown: ['', 'Checking…']}[S.link] || ['', 'Checking…'];
    var cloud = S.step === 'reauth' ? ['amb', '⚠ Sign-in needed · map only'] : S.step === 'checking' ? ['', 'Checking…'] : ['ok', '✓ Connected · used for the map'];
    return '<section class="hst-card"><h3>Robot</h3><div class="hst-kv"><span>Robot</span><span>' + esc(S.robot) + (S.model && S.model !== S.robot ? ' · ' + esc(S.model) : '') + '</span>' +
      '<span>Map</span><span>' + (S.rooms ? S.rooms + ' rooms' : 'Not loaded yet') + (S.map_at ? ' · from ' + esc(S.map_at) : '') + '</span>' +
      '<span>Home network</span><span class="' + link[0] + '">' + link[1] + '</span>' +
      '<span>Roborock cloud</span><span class="' + cloud[0] + '">' + cloud[1] + '</span></div>' +
      (S.rooms ? note('', 'Room names come from the robot. To rename a room, rename it in the Roborock app; the new name shows here within a few minutes.' +
        (S.areas ? ' The map also shows ' + (S.areas === 1 ? 'a grey “Unnamed area”: the robot doesn’t treat it as a room, so it can’t be chosen.'
                                                          : S.areas + ' grey “Unnamed areas”: the robot doesn’t treat them as rooms, so they can’t be chosen.') : '')) : '') +
      '</section>' + readyCard() +
      '<section class="hst-card"><h3>Who can use it</h3><div class="hst-kv"><span>Everyone on this hub</span><span>See status and the map, clean rooms, pause, resume and send the robot home</span>' +
      '<span>Admins only</span><span>The Roborock sign-in, this page</span></div></section>';
  }
  var HELP_AUTO = '3 hours before each clean. If that falls between 9 PM and 8 AM, it\'s sent at 8 PM the evening before instead, so it never wakes you.';
  var HELP_FIXED = 'Once a day at this time, for any scheduled clean in the next 24 hours. Sent at this time even at night.';
  function readyCard() {
    var R = S.ready;
    if (!R) return '';
    var foot = R.last_text ? '<p class="rrs-foot">' + esc(R.last_text) + '</p>' : '';
    if (!R.routines) {
      return '<section class="hst-card rrs-ready"><h3>Scheduled cleans</h3>' +
        note('', 'No Roborock Routines are switched on, so there\'s nothing to check. Schedules are set in the Roborock app.') + foot + '</section>';
    }
    var off = !R.warn, fixed = R.mode === 'fixed';
    function seg(mode, label) {
      var on = R.mode === mode;
      return '<button type="button" role="radio" class="' + (on ? 'on' : '') + '" data-mode="' + mode + '" aria-checked="' + on + '"' +
        (off ? ' disabled' : '') + (on ? '' : ' tabindex="-1"') + '>' + label + '</button>';
    }
    return '<section class="hst-card rrs-ready"><h3>Scheduled cleans</h3>' +
      '<div class="hst-row rrs-sw"><div class="lbl"><b id="rrs-warn-l">Warn me if a scheduled clean can\'t run</b><small>Sends a phone notification before a scheduled Roborock Routine when something would stop it, like a full or empty tank, a missing part, or the robot needing help. At most one per clean. The Clean page and the home tile show the problem whether this is on or off.</small></div>' +
      '<div class="ctl"><span class="hst-tog"><input type="checkbox" role="switch" id="rrs-warn" aria-labelledby="rrs-warn-l"' + (R.warn ? ' checked' : '') + '><span></span></span></div></div>' +
      '<div class="hst-row rrs-when' + (off ? ' off' : '') + '"><div class="lbl"><b id="rrs-when-l">When</b><small id="rrs-when-h">' +
      (off ? 'Turn on the warning to choose when.' : fixed ? HELP_FIXED : HELP_AUTO) + '</small></div>' +
      '<div class="ctl"><div class="rrs-seg" role="radiogroup" aria-labelledby="rrs-when-l">' + seg('auto', 'Automatic') + seg('fixed', 'At a set time') + '</div></div>' +
      (fixed ? '<div class="hst-full rrs-at"><input type="time" class="hst-in time" id="rrs-at" step="60" aria-label="Check at" value="' + esc(R.at_value) + '"' + (off ? ' disabled' : '') + '></div>' : '') +
      '</div>' + foot + '</section>';
  }
  // One save in flight at a time; taps made meanwhile collapse into one save of the
  // latest choice, sent after it. Each save carries the whole setting, so the last
  // tap is what the hub keeps, and the card never jumps back to an older answer.
  var saving = false, queued = null, confirmed = null;
  function saveReady(next) {
    if (!saving && !queued) confirmed = S.ready;
    S.ready = Object.assign({}, S.ready, next);
    draw();
    queued = {warn: S.ready.warn, mode: S.ready.mode, at: S.ready.at};
    if (!saving) sendReady();
  }
  function sendReady() {
    var body = queued;
    queued = null; saving = true;
    post(U.readyUrl, body).then(function (j) {
      saving = false;
      if (j._ok) confirmed = j.ready;
      if (queued) {                         // a newer tap: keep showing it and send it
        if (j._ok) { var mine = S.ready; S = j; S.ready = mine; }
        sendReady();
        return;
      }
      if (j._ok) { S = j; draw(); return; }
      S.ready = confirmed; draw();
      toast('Not saved. ' + (j.kept || 'Nothing changed.'), 'error');
      refresh();
    });
  }
  function signOutRow() {
    return '<div class="hst-row"><div class="lbl"><small style="margin:0">Signing out stops the map and controls here until someone signs in again. Nothing changes in the Roborock app or on the robot.</small></div>' +
      '<div class="ctl"><button type="button" class="hst-btn rrs-danger" id="signout">Sign out of Roborock</button></div></div>';
  }
  function draw() {
    clearInterval(timer);
    var f = flash ? note(flash.kind, flash.html) : '', b = '';
    var step = S.step;
    if (step === 'notready') {
      b = '<section class="hst-card"><h3>Before you sign in</h3>' + note('', 'Roborock needs “Local network” access to talk to the robot. Allow it in <a href="#" data-bdh-nav="hub_settings_app" data-bdh-args=\'["roborock"]\'>Settings → Apps → Roborock → Manage ›</a>') + emailRow('', true) + '</section>';
    } else if (step === 'signedout') {
      b = '<section class="hst-card"><h3>Roborock account</h3>' + (f || note('', 'Not signed in. Sign in with the account the robot is set up in.')) + emailRow(S.last_email || '', false) + '</section>';
    } else if (step === 'expired') {
      b = '<section class="hst-card"><h3>Roborock account</h3>' + (f || note('', ERR.expired[1])) + emailRow(S.email, false) + '</section>';
    } else if (step === 'code') {
      b = '<section class="hst-card"><h3>Roborock account</h3>' + (f || note('ok', 'Code sent. Check ' + esc(S.email) + ' (and its spam folder).')) + codeRow() + '</section>';
    } else if (step === 'choose') {
      b = '<section class="hst-card"><h3>Pick the robot</h3>' + note('', 'This Roborock account has more than one robot. Pick the one this hub should control; the others are never connected.') +
        '<div class="rrs-robot">' + S.robots.map(function (r) {
          return '<button type="button" class="rrs-pick" data-robot="' + esc(r.id) + '"><span class="nm"><b>' + esc(r.name) + '</b>' + (r.model ? '<small>' + esc(r.model) + '</small>' : '') + '</span><span class="chev" aria-hidden="true">›</span></button>';
        }).join('') + '</div><div class="hst-row"><div class="ctl"><button type="button" class="hst-btn ghost" id="other">Cancel</button></div></div></section>';
    } else {
      if (step === 'reauth') {
        b = '<section class="hst-card"><h3>Roborock account</h3>' + (f || note('warn', 'Roborock signed the hub out. The robot still answers over the home network, but the map won\'t update until you sign in again.')) + emailRow(S.email, false) + signOutRow() + '</section>';
      } else if (step === 'checking') {
        b = '<section class="hst-card"><h3>Roborock account</h3>' + note('', 'Checking the Roborock sign-in… Roborock didn\'t answer, so the hub is trying again. Cleaning from the hub still works meanwhile. If it keeps failing this will ask you to sign in again.') +
          '<div class="hst-row"><div class="lbl"><b>Signed in as ' + esc(S.email) + '</b></div></div>' + signOutRow() + '</section>';
      } else {
        b = '<section class="hst-card"><h3>Roborock account</h3>' + f + '<div class="hst-row"><div class="lbl"><b>Signed in as ' + esc(S.email) + '</b>' + (S.since_text ? '<small>Since ' + esc(S.since_text) + '</small>' : '') + '</div></div>' +
          signOutRow() + '</section>';
      }
      b += robotCard();
    }
    flash = null;
    body.innerHTML = b;
    wire();
  }
  function apply(j) {
    if (j._ok) { S = j; } else { flash = errFlash(j); refresh(); return; }
    draw();
  }
  function refresh() {
    fetch(U.stateUrl, {credentials: 'same-origin'}).then(function (r) { return r.json(); }).then(function (j) { S = j; draw(); }).catch(draw);
  }
  function wire() {
    var send = document.getElementById('send'), em = document.getElementById('em');
    if (send && em) {
      var go = function () {
        if (!/.+@.+\..+/.test(em.value)) { em.focus(); toast('Enter the email you use in the Roborock app.', 'info'); return; }
        send.disabled = true; send.textContent = 'Sending…';
        S.last_email = em.value;
        post(U.sendUrl, {email: em.value}).then(function (j) { var last = S.last_email; apply(j); S.last_email = last; });
      };
      send.addEventListener('click', go);
      em.addEventListener('keydown', function (e) { if (e.key === 'Enter') go(); });
    }
    var code = document.getElementById('code'), si = document.getElementById('signin');
    if (code) {
      code.addEventListener('input', function () { code.value = code.value.replace(/\D/g, ''); si.disabled = code.value.length !== 6; });
      var verify = function () {
        if (si.disabled) return;
        si.disabled = true; si.textContent = 'Signing in…';
        post(U.verifyUrl, {code: code.value}).then(function (j) {
          if (j._ok) toast('Signed in to Roborock', 'success');
          apply(j);
        });
      };
      si.addEventListener('click', verify);
      code.addEventListener('keydown', function (e) { if (e.key === 'Enter') verify(); });
      code.focus();
      var rs = document.getElementById('resend');
      var tick = function () {
        var left = Math.round((S.next_send || 0) - Date.now() / 1000);
        if (left <= 0) { rs.disabled = false; rs.textContent = 'Send a new code'; clearInterval(timer); return; }
        rs.disabled = true;
        rs.innerHTML = left > 3600 ? 'Send a new code at ' + esc(S.next_send_text)
          : 'Send a new code in <span class="hst-timer">' + Math.floor(left / 60) + ':' + ('0' + left % 60).slice(-2) + '</span>';
      };
      tick(); timer = setInterval(tick, 1000);
      rs.addEventListener('click', function () { rs.disabled = true; post(U.sendUrl, {email: S.email}).then(apply); });
    }
    var other = document.getElementById('other');
    if (other) other.addEventListener('click', function () { post(U.cancelUrl).then(apply); });
    document.querySelectorAll('[data-robot]').forEach(function (b) {
      b.addEventListener('click', function () { b.disabled = true; post(U.chooseUrl, {robot: b.dataset.robot}).then(apply); });
    });
    var so = document.getElementById('signout');
    var warn = document.getElementById('rrs-warn');
    if (warn) warn.addEventListener('change', function () { saveReady({warn: warn.checked}); });
    document.querySelectorAll('.rrs-seg [data-mode]').forEach(function (b) {
      b.addEventListener('click', function () { if (S.ready.mode !== b.dataset.mode) saveReady({mode: b.dataset.mode}); });
      b.addEventListener('keydown', function (e) {
        if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].indexOf(e.key) < 0) return;
        e.preventDefault();
        var mode = S.ready.mode === 'auto' ? 'fixed' : 'auto';
        saveReady({mode: mode});
        var nb = document.querySelector('.rrs-seg [data-mode="' + mode + '"]');
        if (nb) nb.focus();
      });
    });
    var at = document.getElementById('rrs-at');
    if (at) at.addEventListener('change', function () {
      var m = /^(\d\d):(\d\d)/.exec(at.value);
      if (!m) { toast('Not saved. ' + S.ready.kept, 'error'); at.value = S.ready.at_value; return; }
      saveReady({at: +m[1] * 60 + +m[2], at_value: m[1] + ':' + m[2]});
    });
    if (so) {
      so.addEventListener('click', function () {
        var ask = window.bdh.confirm ? window.bdh.confirm(
          'The hub forgets the Roborock sign-in and the robot\'s key. The map, status and cleaning from the hub stop until an admin signs in again. Nothing changes in the Roborock app or on the robot.',
          {title: 'Sign out of Roborock?', ok: 'Sign out', danger: true}) : Promise.resolve(false);
        ask.then(function (yes) {
          if (!yes) return;
          so.disabled = true;
          post(U.signoutUrl).then(function (j) {
            if (!j._ok) { so.disabled = false; toast('Not signed out. Try again.', 'error'); return; }
            toast('Signed out of Roborock', 'success');
            apply(j);
          });
        });
      });
    }
  }
  draw();
})();
