// Browser2ONVIF dashboard (vanilla JS, no dependencies).
// Keyed card updates (no preview flicker) and safe DOM text handling (textContent only).
(() => {
  'use strict';

  // ---------- appearance (runs before first paint; app.js is loaded in <head>) ----------
  const THEME_KEY = 'b2o_theme';
  const THEMES = ['system', 'dark', 'light'];
  function readTheme() {
    // The native shell injects its saved choice: localStorage does not survive relaunches there
    // because the server port (and so the web origin) changes every launch.
    let mode = window.__B2O_NATIVE_THEME;
    try { mode = mode || localStorage.getItem(THEME_KEY); } catch (_) { /* storage blocked */ }
    return THEMES.includes(mode) ? mode : 'system';
  }
  function applyTheme(mode, notifyNative) {
    if (!THEMES.includes(mode)) mode = 'system';
    const root = document.documentElement;
    if (mode === 'system') root.removeAttribute('data-theme'); else root.setAttribute('data-theme', mode);
    try { localStorage.setItem(THEME_KEY, mode); } catch (_) { /* ignore */ }
    const bridge = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.theme;
    if (bridge && notifyNative !== false) { try { bridge.postMessage(mode); } catch (_) { /* ignore */ } }
    document.querySelectorAll('[data-theme-choice]').forEach((b) => {
      const on = b.dataset.themeChoice === mode;
      b.classList.toggle('active', on);
      b.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    return mode;
  }
  applyTheme(readTheme());

  // ---------- token & API ----------
  const params = new URLSearchParams(location.search);
  let token = params.get('token') || sessionStorage.getItem('b2o-token') || '';
  if (params.get('token')) {
    sessionStorage.setItem('b2o-token', token);
    history.replaceState(null, '', location.pathname); // keep the token out of the visible URL
  }

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  async function api(path, { method = 'GET', body } = {}) {
    const opts = { method, headers: { 'X-Auth-Token': token } };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    } else if (method !== 'GET') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = '{}';
    }
    const res = await fetch(path, opts);
    let data = null;
    const text = await res.text();
    if (text) { try { data = JSON.parse(text); } catch (_) { data = { error: text }; } }
    if (!res.ok) throw new Error((data && data.error) || res.status + ' ' + res.statusText);
    return data;
  }

  // Docker: a browser signed in with B2O_UI_PASSWORD (HTTP Basic) gets the token from /api/session; otherwise ask
  // for the access token once (it lives in /data/ui-token). The desktop apps always pass ?token= and skip this.
  async function ensureToken() {
    if (token) return true;
    try {
      const res = await fetch('/api/session', { credentials: 'same-origin' });
      if (res.ok) {
        const data = await res.json();
        if (data && data.token) { token = data.token; sessionStorage.setItem('b2o-token', token); return true; }
      }
      if (res.status !== 401) return false;
    } catch (_) { return false; }
    const typed = (window.prompt('Enter the Browser2ONVIF access token (docker exec browser2onvif cat /data/ui-token):') || '').trim();
    if (!typed) return false;
    token = typed;
    sessionStorage.setItem('b2o-token', token);
    return true;
  }

  const snapshotUrl = (id) => '/api/cameras/' + encodeURIComponent(id) + '/snapshot?token=' +
    encodeURIComponent(token) + '&t=' + Date.now();

  // ---------- state ----------
  const state = { cameras: [], settings: {}, unifi: {}, blueiris: {}, onvifCreds: {}, buildExpiry: {}, live: 0 };
  const logs = [];
  const MAX_LOGS = 1000;
  let editingId = null;

  // ---------- remembered open-screen settings ----------
  // Saved on the server (<support dir>/ui_state.json) because the desktop apps listen on a new random port every
  // launch, so localStorage (scoped to host:port) alone would reset. localStorage is only the instant fallback.
  // Only whitelisted, non-sensitive choices: view, NVR tab/camera, theme, log filter, auto-scroll, update-feed panel.
  const UI_STATE_KEY = 'b2o_ui_state';
  const UI_STATE_KEYS = ['view', 'nvr_tab', 'nvr_camera', 'theme', 'log_filter', 'auto_scroll', 'update_feed_open'];
  let uiState = {};
  let uiPending = {};
  let uiSaveTimer = 0;
  let uiRestoring = false;

  function pickUiState(obj) {
    const out = {};
    if (obj && typeof obj === 'object') UI_STATE_KEYS.forEach((k) => { if (k in obj) out[k] = obj[k]; });
    return out;
  }

  function readLocalUiState() {
    try { return pickUiState(JSON.parse(localStorage.getItem(UI_STATE_KEY) || '{}')); } catch (_) { return {}; }
  }

  function flushUiState() {
    clearTimeout(uiSaveTimer);
    uiSaveTimer = 0;
    const patch = uiPending;
    uiPending = {};
    if (!Object.keys(patch).length || !token) return Promise.resolve();
    return api('/api/ui-state', { method: 'PUT', body: patch }).catch(() => { /* remembered settings are best effort */ });
  }

  function saveUiState(patch) {
    if (uiRestoring) return;
    Object.assign(uiState, pickUiState(patch));
    Object.assign(uiPending, pickUiState(patch));
    try { localStorage.setItem(UI_STATE_KEY, JSON.stringify(uiState)); } catch (_) { /* storage blocked */ }
    clearTimeout(uiSaveTimer);
    uiSaveTimer = setTimeout(flushUiState, 400);
  }

  async function loadUiState() {
    uiState = readLocalUiState();
    try { Object.assign(uiState, pickUiState(await api('/api/ui-state'))); } catch (_) { /* keep the local copy */ }
    return uiState;
  }

  function restoreUiState(saved) {
    uiRestoring = true;
    try {
      if (['unifi', 'blueiris', 'generic'].includes(saved.nvr_tab)) setNvrTab(saved.nvr_tab);
      if (typeof saved.nvr_camera === 'string') nvr.selected = saved.nvr_camera;
      if (['all', 'errors', 'camera'].includes(saved.log_filter)) $('#logFilter').value = saved.log_filter;
      if (typeof saved.auto_scroll === 'boolean') $('#autoScroll').checked = saved.auto_scroll;
      if (saved.update_feed_open === true) $('#updFeedDetails').open = true;
      if (THEMES.includes(saved.theme)) applyTheme(saved.theme);
      showView(['cameras', 'nvrs', 'logs', 'settings'].includes(saved.view) ? saved.view : 'cameras');
    } finally {
      uiRestoring = false;
    }
  }

  window.addEventListener('pagehide', () => { flushUiState(); });

  // ---------- helpers ----------
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  let toastTimer = 0;
  function toast(message, kind) {
    const t = $('#toast');
    if (!t) return;
    t.textContent = message;
    t.className = 'toast show' + (kind ? ' ' + kind : '');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.className = 'toast'; }, 2400);
  }

  async function copyText(text, label) {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
    } catch (_) {
      const ta = el('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand('copy'); } catch (_) { /* ignore */ }
      ta.remove();
    }
    toast((label || 'Text') + ' copied');
  }

  async function run(action, okMessage) {
    try {
      const result = await action();
      if (okMessage) toast(okMessage);
      return result;
    } catch (err) {
      toast(err.message || String(err), 'error');
      return undefined;
    }
  }

  const SOURCE_LABEL = { webpage: 'Webpage', window: 'App Window', display: 'Display' };
  const STATE_LABEL = { running: 'Live', starting: 'Starting', error: 'Error', stopped: 'Offline' };
  const isActive = (cam) => cam.state === 'running' || cam.state === 'starting';

  // ---------- navigation ----------
  function showView(name) {
    $$('[data-view]').forEach((b) => b.classList.toggle('active', b.dataset.view === name));
    $$('main section[id^="view-"], section.view').forEach((s) => s.classList.toggle('active', s.id === 'view-' + name));
    if (name === 'logs') renderLogs(true);
    if (name === 'nvrs') loadNvrConfigs(true);
    saveUiState({ view: name });
  }

  // ---------- cameras ----------
  function cameraActions(cam) {
    return {
      toggle: () => run(() => api('/api/cameras/' + cam.id + '/' + (isActive(cam) ? 'stop' : 'start'), { method: 'POST' }),
        (isActive(cam) ? 'Stopping ' : 'Starting ') + cam.name),
      restart: () => run(() => api('/api/cameras/' + cam.id + '/restart', { method: 'POST' }), 'Restarting ' + cam.name),
      edit: () => openModal(cam),
      adopt: (button) => adoptCamera(cam, button),
      remove: () => {
        if (!confirm('Remove ' + cam.name + '? Its saved settings will be deleted.')) return;
        run(() => api('/api/cameras/' + cam.id, { method: 'DELETE' }), 'Removed ' + cam.name).then(refresh);
      },
    };
  }

  function buildCard(cam) {
    const card = el('article', 'card');
    card.dataset.id = cam.id;

    const preview = el('div', 'card-preview');
    const img = el('img');
    img.alt = '';
    img.decoding = 'async';
    img.draggable = false;
    img.addEventListener('load', () => preview.classList.add('has-frame'));
    img.addEventListener('error', () => preview.classList.remove('has-frame'));
    const offline = el('div', 'offline');
    offline.append(el('span', 'offline-icon', '\u25CE'), el('span', 'offline-text', 'Offline'));
    const live = el('span', 'badge live-badge', 'LIVE');
    const hint = el('span', 'expand-hint', 'Click to expand');
    preview.append(img, offline, live, hint);
    preview.title = 'Open a larger live preview';
    preview.addEventListener('click', () => {
      const current = state.cameras.find((c) => c.id === cam.id);
      if (current && current.state === 'running') openPreview(cam.id);
    });

    const body = el('div', 'card-body');
    const head = el('div', 'card-head');
    const titleWrap = el('div', 'card-title');
    const protectBadge = el('span', 'protect-badge');   // like Protect's "AI" pill: shown once Protect has the camera
    const NS = 'http://www.w3.org/2000/svg';
    const shield = document.createElementNS(NS, 'svg');
    shield.setAttribute('viewBox', '0 0 16 16');
    shield.setAttribute('aria-hidden', 'true');
    const shieldPath = document.createElementNS(NS, 'path');
    shieldPath.setAttribute('d', 'M8 1.2 2.6 3.3v4.2c0 3.3 2.3 6.1 5.4 7.3 3.1-1.2 5.4-4 5.4-7.3V3.3z');
    shieldPath.setAttribute('fill', 'currentColor');
    shield.append(shieldPath);
    protectBadge.append(shield, el('span', '', 'Protect'));
    protectBadge.hidden = true;
    const audioBadge = el('span', 'audio-badge', 'Audio');   // shown for cameras with "Include audio" on
    audioBadge.hidden = true;
    titleWrap.append(el('span', 'status-dot'), el('h3', 'card-name'), protectBadge, audioBadge);
    const stateLabel = el('span', 'card-state');
    head.append(titleWrap, stateLabel);

    const meta = el('div', 'card-meta');
    meta.append(el('span', 'pill ip-pill'), el('span', 'badge src-badge'), el('span', 'badge mode-badge'), el('span', 'badge res-badge'));

    const page = el('div', 'card-url');

    const urls = el('div', 'card-urls');
    for (const kind of ['onvif', 'rtsp']) {
      const row = el('div', 'url-row');
      row.dataset.kind = kind;
      const label = el('span', 'url-label', kind.toUpperCase());
      const value = el('code', 'url-value');
      const copy = el('button', 'copy-btn', 'Copy');
      copy.type = 'button';
      copy.addEventListener('click', () => {
        const current = state.cameras.find((c) => c.id === cam.id);
        if (current) copyText(kind === 'onvif' ? current.onvif_url : current.rtsp_url, kind.toUpperCase() + ' URL');
      });
      row.append(label, value, copy);
      urls.append(row);
    }

    const detail = el('div', 'card-detail');
    const refreshNote = el('div', 'card-refresh');
    refreshNote.hidden = true;

    const actions = el('div', 'card-actions');
    const toggle = el('button', 'btn btn-success toggle-btn');
    const restart = el('button', 'btn btn-secondary restart-btn', 'Restart');
    const edit = el('button', 'btn btn-secondary edit-btn', 'Edit');
    const adopt = el('button', 'btn btn-adopt adopt-btn', 'Checking Protect\u2026');
    adopt.title = 'Add this camera to UniFi Protect by its IP address and ONVIF port';
    const remove = el('button', 'btn btn-danger remove-btn', 'Remove');
    [toggle, restart, edit, adopt, remove].forEach((b) => { b.type = 'button'; });
    restart.title = 'Stop and start this camera, keeping its address and ports';
    const current = () => state.cameras.find((c) => c.id === cam.id) || cam;
    toggle.addEventListener('click', () => cameraActions(current()).toggle());
    restart.addEventListener('click', () => cameraActions(current()).restart());
    edit.addEventListener('click', () => cameraActions(current()).edit());
    adopt.addEventListener('click', () => cameraActions(current()).adopt(adopt));
    remove.addEventListener('click', () => cameraActions(current()).remove());
    actions.append(toggle, restart, edit, adopt, remove);

    body.append(head, meta, page, urls, detail, refreshNote, actions);
    card.append(preview, body);
    return card;
  }

  // "3:42 PM" today, "Dec 12, 3:42 PM" on another day (the server sends epoch seconds).
  function formatRefreshTime(seconds) {
    if (!seconds) return '';
    const when = new Date(seconds * 1000);
    const time = when.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    return when.toDateString() === new Date().toDateString()
      ? time : when.toLocaleDateString([], { month: 'short', day: 'numeric' }) + ', ' + time;
  }

  function fillAutoRefresh(cam) {
    const ar = (cam && cam.auto_refresh) || {};
    $('#camArCrash').checked = ar.auto_refresh_crash !== false;
    $('#camArFrozen').checked = !!ar.auto_refresh_frozen;
    $('#camArFrozenMin').value = ar.auto_refresh_frozen_minutes || 10;
    $('#camArTimed').checked = !!ar.auto_refresh_timed;
    $('#camArTimedMin').value = ar.auto_refresh_timed_minutes || 60;
    syncAutoRefresh();
  }

  function syncAutoRefresh() {
    $('#camArFrozenMin').disabled = !$('#camArFrozen').checked;
    $('#camArTimedMin').disabled = !$('#camArTimed').checked;
  }

  function autoRefreshBody() {
    const minutes = (sel, label) => {
      const value = Number($(sel).value);
      if (!Number.isInteger(value) || value < 1 || value > 1440) throw new Error(label + ' minutes must be a whole number from 1 to 1440.');
      return value;
    };
    return {
      auto_refresh_crash: $('#camArCrash').checked,
      auto_refresh_frozen: $('#camArFrozen').checked,
      auto_refresh_frozen_minutes: minutes('#camArFrozenMin', 'Frozen-picture'),
      auto_refresh_timed: $('#camArTimed').checked,
      auto_refresh_timed_minutes: minutes('#camArTimedMin', 'Timed-refresh'),
    };
  }

  function updateCard(card, cam) {
    card.dataset.state = cam.state;
    const dot = $('.status-dot', card);
    dot.className = 'status-dot ' + cam.state;
    $('.card-name', card).textContent = cam.name;
    const audioBadge = $('.audio-badge', card);
    if (audioBadge) {
      audioBadge.hidden = !cam.audio;
      const bad = cam.audio_state === 'error' || cam.audio_state === 'unavailable';
      audioBadge.classList.toggle('warn', bad);
      audioBadge.title = bad ? ('Audio: ' + (cam.audio_detail || 'not available') + ' Video is not affected.')
        : (cam.audio_state === 'running' ? 'Audio is streaming' : 'Audio is on for this camera');
    }
    const stateLabel = $('.card-state', card);
    stateLabel.textContent = STATE_LABEL[cam.state] || cam.state;
    stateLabel.className = 'card-state ' + cam.state;
    const ip = $('.ip-pill', card);
    ip.textContent = cam.ip ? cam.ip + (cam.shared_ip ? ' \u00B7 shared' : '') : (cam.dedicated_ip ? 'Dedicated IP' : 'Shared IP');
    ip.classList.toggle('muted', !cam.ip);
    const kind = cam.source_type || 'webpage';
    const src = $('.src-badge', card);
    src.textContent = cam.source_label || SOURCE_LABEL[kind] || 'Webpage';
    src.className = 'badge src-badge src-' + kind;
    $('.mode-badge', card).textContent = cam.mode;
    $('.res-badge', card).textContent = cam.width && cam.height ? cam.width + '\u00d7' + cam.height + ' @ ' + cam.fps + ' fps' : '';
    $('.res-badge', card).hidden = !(cam.width && cam.height);
    const target = cam.target || cam.url || '';
    $('.card-url', card).textContent = target;
    $('.card-url', card).title = target;
    for (const row of $$('.url-row', card)) {
      const value = row.dataset.kind === 'onvif' ? cam.onvif_url : cam.rtsp_url;
      $('.url-value', row).textContent = value || (row.dataset.kind === 'onvif'
        ? 'Port ' + cam.ports.onvif + ' \u2014 start to publish' : 'Port ' + cam.ports.rtsp + ' \u2014 start to publish');
      $('.copy-btn', row).disabled = !value;
      row.classList.toggle('muted', !value);
    }
    const detail = $('.card-detail', card);
    const showDetail = cam.state === 'error' && cam.detail;
    detail.textContent = showDetail ? cam.detail : '';
    detail.hidden = !showDetail;
    const refreshNote = $('.card-refresh', card);
    const ar = cam.auto_refresh;
    if (ar && ar.count > 0) {
      refreshNote.textContent = 'Auto-refreshed ' + ar.count + (ar.count === 1 ? ' time' : ' times') +
        ' · last ' + formatRefreshTime(ar.last_at) + ' (' + ar.last_reason + ')';
    }
    refreshNote.hidden = !(ar && ar.count > 0);
    const toggle = $('.toggle-btn', card);
    toggle.textContent = isActive(cam) ? 'Stop' : 'Start';
    toggle.classList.toggle('btn-success', !isActive(cam));   // green Start while stopped
    toggle.classList.toggle('btn-stop', isActive(cam));       // red Stop while running
    $('.edit-btn', card).disabled = false;   // a running camera can have its resolution / frame rate / fit / overlays edited
    const restartBtn = $('.restart-btn', card);
    restartBtn.hidden = cam.state !== 'running' && cam.state !== 'error';
    $('.adopt-btn', card).hidden = cam.state !== 'running';
    applyAdoptButton($('.adopt-btn', card), cam);
    applyProtectBadge($('.protect-badge', card), cam);
    const preview = $('.card-preview', card);
    preview.classList.toggle('is-live', cam.state === 'running');
    if (cam.state !== 'running') {
      preview.classList.remove('has-frame');
      $('.offline-text', card).textContent = cam.state === 'starting' ? 'Starting\u2026' : cam.state === 'error' ? 'Reconnecting\u2026' : 'Offline';
    }
  }

  // ---------- Adopt flow: Checking Protect… -> Adopting… -> Verifying… Ns -> ✓ In Protect (or Not confirmed yet) ----------
  // The pure part (between the markers) is unit-tested with node by tests/test_unifi_adopt_verifying.py.
  /* adopt-flow:begin */
  const VERIFY_MS = 45000;       // how long "Verifying… Ns" waits for Protect to confirm an adoption
  const RECHECK_MS = 15000;      // "Check again" after a timeout
  const VERIFY_POLL_MS = 3000;   // /api/unifi/adoption-status?refresh=1 cadence while verifying
  const FLASH_MS = 1600;         // brief success flash once Protect confirms
  const ADOPT_BUSY_PHASES = { adopting: true, verifying: true };
  const ADOPTION_VIEW = {
    adopted: ['\u2713 In Protect', 'adopt-in'],
    adopted_offline: ['In Protect \u00B7 Offline', 'adopt-offline'],
    pending: ['Needs Adoption', 'adopt-needed'],
    not_adopted: ['Adopt in Protect', 'adopt-needed'],
    unknown: ['Adopt in Protect', 'adopt-unknown'],
  };
  const TIMEOUT_TITLE = 'Protect has not confirmed this camera yet. It can take up to a minute. ' +
    'Check Protect\u2019s device list before adopting again. Click to check again.';

  // No double submits: clicks do nothing while a camera is Adopting… or Verifying….
  function adoptClickAllowed(flow, now) {
    if (!flow) return true;
    if (flow.phase === 'verifying' && now >= flow.until) return true;   // countdown over: "Check again"
    return !ADOPT_BUSY_PHASES[flow.phase];
  }

  function adoptStateTitle(info) {
    const name = info.protect_name ? ' as \u201C' + info.protect_name + '\u201D' : '';
    return {
      adopted: 'In UniFi Protect' + name + ' and connected. Click to adopt it again.',
      adopted_offline: 'In UniFi Protect' + name + ', but Protect shows it disconnected. Click to adopt it again.',
      pending: 'Protect has discovered this camera but it is not adopted yet. Click to adopt it by IP and ONVIF port.',
      not_adopted: 'Not in UniFi Protect yet. Click to add it by its IP address and ONVIF port.',
      unknown: (info.reason || 'Adoption status unknown.') + ' Click to adopt it anyway.',
    }[info.state] || '';
  }

  // What a card's Adopt button shows. info: this camera's adoption row; flow: its adopt flow (or undefined);
  // loaded: whether Protect has answered for this camera yet. Returns {key, label, cls, busy, spinner, progress, title}.
  function adoptView(info, flow, now, loaded) {
    const v = (key, label, cls, busy, spinner, progress, title) => ({ key, label, cls, busy, spinner, progress, title });
    if (flow && flow.phase === 'adopting') {
      return v('adopting', 'Adopting\u2026', 'adopt-busy', true, true, null, 'Sending the camera to UniFi Protect\u2026');
    }
    if (flow && flow.phase === 'verifying' && now < flow.until) {
      const total = Math.max(1, flow.until - flow.started);
      const left = flow.until - now;
      return v('verifying', 'Verifying\u2026 ' + Math.ceil(left / 1000) + 's', 'adopt-busy', true, true,
        Math.max(0, Math.min(1, left / total)),
        'Waiting for UniFi Protect to confirm the camera. This can take up to a minute; no need to click Adopt again.');
    }
    if (flow && (flow.phase === 'timeout' || flow.phase === 'verifying')) {
      return v('timeout', 'Not confirmed yet \u00B7 Check again', 'adopt-timeout', false, false, null, TIMEOUT_TITLE);
    }
    if (flow && flow.phase === 'success' && now < flow.until) {
      return v('success', ADOPTION_VIEW.adopted[0], 'adopt-in adopt-flash', false, false, null, adoptStateTitle({ state: 'adopted' }));
    }
    if (!loaded) {
      return v('checking', 'Checking Protect\u2026', 'adopt-checking', true, true, null, 'Asking UniFi Protect whether it already has this camera\u2026');
    }
    const state = ADOPTION_VIEW[info && info.state] ? info.state : 'unknown';
    const [label, cls] = ADOPTION_VIEW[state];
    return v(state, label, cls, false, false, null, adoptStateTitle(Object.assign({}, info, { state })));
  }
  /* adopt-flow:end */

  // Per-camera adopt flows survive card re-renders and the 30 s status poll (id -> {phase, started, until, rechecked}).
  const adoptFlows = {};
  let adoptAll = null;          // {ids, started, until} while "Adopt Running Cameras" verifies
  let adoptAllPosting = false;
  let adoptTicker = 0;
  let adoptPollAt = 0;
  let adoptionFailed = false;

  function adoptionLoaded(cam) {
    if (adoptionFailed) return true;   // could not ask Protect: fall back to "Adopt in Protect" (unknown)
    if (!adoption) return false;
    if (!adoption.cameras) return true;
    return !!adoption.cameras[cam.id];
  }

  function adoptRow(id) { return adoption && adoption.cameras && adoption.cameras[id]; }
  function inProtect(id) { const r = adoptRow(id); return !!r && (r.state === 'adopted' || r.state === 'adopted_offline'); }

  function ensureAdoptTicker() { if (!adoptTicker) adoptTicker = setInterval(adoptTick, 1000); }

  function startVerifying(id, ms) {
    const now = Date.now();
    adoptFlows[id] = { phase: 'verifying', started: now, until: now + ms, rechecked: ms !== VERIFY_MS };
    adoptPollAt = 0;
    ensureAdoptTicker();
  }

  // Move flows along from the latest Protect status (no network here).
  function reconcileAdoptFlows(now) {
    Object.keys(adoptFlows).forEach((id) => {
      const flow = adoptFlows[id];
      const cam = (state.cameras || []).find((c) => c.id === id);
      if (!cam || cam.state !== 'running') { delete adoptFlows[id]; return; }
      const row = adoptRow(id);
      if (flow.phase === 'verifying' || flow.phase === 'timeout') {
        if (row && row.state === 'adopted') {
          adoptFlows[id] = { phase: 'success', started: now, until: now + FLASH_MS };
          toast('Adopted in UniFi Protect \u00B7 ' + cam.name);
        }
        else if (row && row.state === 'adopted_offline') delete adoptFlows[id];   // amber "In Protect · Offline"
        else if (flow.phase === 'verifying' && now >= flow.until) {
          if (flow.rechecked) {
            delete adoptFlows[id];   // second miss: offer Adopt again
            toast(cam.name + ': Protect still has not confirmed it. Check Protect\u2019s device list before adopting again.', 'error');
          } else {
            flow.phase = 'timeout';
          }
        }
      } else if (flow.phase === 'success' && now >= flow.until) {
        delete adoptFlows[id];
      }
    });
    if (adoptAll && (now >= adoptAll.until || adoptAll.ids.every(inProtect))) adoptAll = null;
  }

  function adoptTick() {
    const now = Date.now();
    const verifying = Object.keys(adoptFlows).some((id) => adoptFlows[id].phase === 'verifying') || !!adoptAll;
    if (verifying && now - adoptPollAt >= VERIFY_POLL_MS) { adoptPollAt = now; loadAdoption(true); }
    applyAdoption();
    if (!Object.keys(adoptFlows).length && !adoptAll && !adoptAllPosting) { clearInterval(adoptTicker); adoptTicker = 0; }
  }

  // Spinner + label + thin progress bar inside a button; built once so the spinner never restarts on a tick.
  function adoptParts(button) {
    let label = button.querySelector(':scope > .adopt-label');
    if (!label) {
      button.textContent = '';
      const progress = el('span', 'adopt-progress');
      progress.append(el('i'));
      label = el('span', 'adopt-label');
      button.append(el('span', 'adopt-spin'), label, progress);
    }
    return { spin: button.querySelector(':scope > .adopt-spin'), label, progress: button.querySelector(':scope > .adopt-progress') };
  }

  function paintAdoptButton(button, view) {
    const parts = adoptParts(button);
    parts.spin.hidden = !view.spinner;
    parts.label.textContent = view.label;
    parts.progress.hidden = view.progress === null;
    if (view.progress !== null) parts.progress.firstChild.style.width = (view.progress * 100).toFixed(1) + '%';
    button.disabled = view.busy;
    button.setAttribute('aria-busy', view.busy ? 'true' : 'false');
    button.title = view.title;
    button.setAttribute('aria-label', view.label + '. ' + view.title);
  }

  // One-click "Adopt in Protect": adds the running camera to UniFi Protect by ip:onvif_port, then verifies it.
  async function adoptCamera(cam, button) {
    const flow = adoptFlows[cam.id];
    if (!adoptClickAllowed(flow, Date.now())) return;   // already Adopting… / Verifying…: ignore the click
    if (flow && (flow.phase === 'timeout' || flow.phase === 'verifying')) {   // "Not confirmed yet · Check again"
      startVerifying(cam.id, RECHECK_MS);
      applyAdoption();
      return;
    }
    if (!adoptionLoaded(cam)) return;   // still "Checking Protect…"
    if (button && button.dataset.adoption === 'adopted' &&
        !confirm(cam.name + ' is already in UniFi Protect. Adopt it again?')) return;
    adoptFlows[cam.id] = { phase: 'adopting', started: Date.now(), until: 0 };
    applyAdoption();
    let sent = false;
    try {
      const result = await api('/api/cameras/' + cam.id + '/adopt-unifi', { method: 'POST' });
      if (result.needs_login) {
        toast('Add your local UniFi username and password first', 'error');
        showView('nvrs');
        setNvrTab('unifi');
        showUnifiResult(result.message, false);
      } else if (!result.ok) {
        toast(result.message, 'error');
      } else {
        sent = true;
        toast(result.already_adopted ? 'Already in UniFi Protect' : 'Sent to UniFi Protect \u00B7 verifying\u2026');
      }
    } catch (err) {
      toast(err.message || String(err), 'error');
    }
    if (sent) startVerifying(cam.id, VERIFY_MS);
    else delete adoptFlows[cam.id];   // error: Adopt is clickable again
    applyAdoption();
    if (sent) loadAdoption(true);   // first check right away; then every 3 s
  }


  // ---------- live Protect adoption state on each card's Adopt button ----------
  // GET /api/unifi/adoption-status (cached ~30 s on the server): adopted | adopted_offline | pending | not_adopted | unknown.
  let adoption = null;
  let adoptionAt = 0;
  let adoptionBusy = false;
  const ADOPTION_CLASSES = ['adopt-in', 'adopt-offline', 'adopt-needed', 'adopt-unknown', 'adopt-checking', 'adopt-busy', 'adopt-timeout', 'adopt-flash'];

  async function loadAdoption(force) {
    const missing = (state.cameras || []).some((c) => c.state === 'running' && !(adoption && adoption.cameras && adoption.cameras[c.id]));
    const wait = force ? 0 : (missing ? 5000 : 30000);
    if (adoptionBusy || Date.now() - adoptionAt < wait) return;
    adoptionBusy = true;
    adoptionAt = Date.now();
    try {
      adoption = await api('/api/unifi/adoption-status' + (force ? '?refresh=1' : ''));
      adoptionFailed = false;
    } catch (err) {
      if (!adoption) adoptionFailed = true;   // keep the last known state; the next poll tries again
    } finally {
      adoptionBusy = false;
    }
    applyAdoption();
  }

  function adoptionFor(cam) {
    const row = adoption && adoption.cameras && adoption.cameras[cam.id];
    if (row && ADOPTION_VIEW[row.state]) return row;
    if (!adoption) return { state: 'unknown', reason: adoptionFailed ? 'Could not ask UniFi Protect.' : 'Checking UniFi Protect\u2026' };
    return { state: 'unknown', reason: adoption.reason || 'Adoption status is not known yet.' };
  }

  function applyAdoptButton(button, cam) {
    if (!button) return;
    const info = adoptionFor(cam);
    const view = adoptView(info, adoptFlows[cam.id], Date.now(), adoptionLoaded(cam));
    button.classList.remove(...ADOPTION_CLASSES);
    view.cls.split(' ').forEach((c) => button.classList.add(c));
    button.dataset.adoption = info.state;
    button.dataset.flow = view.key;
    paintAdoptButton(button, view);
  }

  function applyProtectBadge(badge, cam) {
    if (!badge) return;
    const info = cam.state === 'running' ? adoptionFor(cam) : { state: 'unknown' };
    const inProtect = info.state === 'adopted' || info.state === 'adopted_offline';
    badge.hidden = !inProtect;
    badge.classList.toggle('offline', info.state === 'adopted_offline');
    badge.title = !inProtect ? '' : info.state === 'adopted'
      ? 'In UniFi Protect' + (info.protect_name ? ' as \u201C' + info.protect_name + '\u201D' : '') + ' and connected'
      : 'In UniFi Protect, but Protect shows it disconnected';
  }

  function applyAdoption() {
    const now = Date.now();
    reconcileAdoptFlows(now);
    $$('#cameraGrid .card').forEach((card) => {
      const cam = (state.cameras || []).find((c) => c.id === card.dataset.id);
      if (cam) { applyAdoptButton($('.adopt-btn', card), cam); applyProtectBadge($('.protect-badge', card), cam); }
    });
    const all = $('#unifiAdoptAll');
    if (!all || adoptAllPosting) return;
    if (adoptAll) {
      const done = adoptAll.ids.filter(inProtect).length;
      const left = Math.max(0, adoptAll.until - now);
      paintAdoptButton(all, { label: 'Verifying ' + done + ' of ' + adoptAll.ids.length + '\u2026 ' + Math.ceil(left / 1000) + 's',
        busy: true, spinner: true, progress: left / Math.max(1, adoptAll.until - adoptAll.started),
        title: 'Waiting for UniFi Protect to confirm the cameras. This can take up to a minute.' });
    } else {
      paintAdoptButton(all, { label: adoption && adoption.ok && adoption.total
        ? 'Adopt Running Cameras (' + adoption.adopted + ' of ' + adoption.total + ' in Protect)'
        : 'Adopt Running Cameras', busy: false, spinner: false, progress: null,
        title: 'Add every running camera to UniFi Protect by its IP address and ONVIF port' });
    }
  }

  function renderCameras() {
    const grid = $('#cameraGrid');
    const empty = $('#emptyState');
    const seen = new Set();
    state.cameras.forEach((cam, index) => {
      seen.add(cam.id);
      let card = grid.querySelector('.card[data-id="' + CSS.escape(cam.id) + '"]');
      if (!card) card = buildCard(cam);
      if (grid.children[index] !== card) grid.insertBefore(card, grid.children[index] || null);
      updateCard(card, cam);
    });
    $$('.card', grid).forEach((card) => { if (!seen.has(card.dataset.id)) card.remove(); });
    if (empty) empty.hidden = state.cameras.length > 0;
    grid.hidden = state.cameras.length === 0;
    renderSidebar();
  }

  function renderSidebar() {
    const list = $('#sidebarCameras');
    const seen = new Set();
    state.cameras.forEach((cam, index) => {
      seen.add(cam.id);
      let item = list.querySelector('[data-id="' + CSS.escape(cam.id) + '"]');
      if (!item) {
        item = el('li', 'side-cam');
        item.dataset.id = cam.id;
        const label = el('button', 'side-cam-label');
        label.type = 'button';
        label.append(el('span', 'status-dot'), el('span', 'side-cam-name'));
        label.addEventListener('click', () => {
          showView('cameras');
          const card = $('#cameraGrid .card[data-id="' + CSS.escape(cam.id) + '"]');
          if (card) { card.scrollIntoView({ behavior: 'smooth', block: 'center' }); card.classList.add('flash'); setTimeout(() => card.classList.remove('flash'), 900); }
        });
        const quick = el('button', 'side-cam-toggle');
        quick.type = 'button';
        quick.addEventListener('click', (e) => {
          e.stopPropagation();
          const current = state.cameras.find((c) => c.id === cam.id);
          if (current) cameraActions(current).toggle();
        });
        item.append(label, quick);
      }
      if (list.children[index] !== item) list.insertBefore(item, list.children[index] || null);
      $('.status-dot', item).className = 'status-dot ' + cam.state;
      $('.side-cam-name', item).textContent = cam.name;
      const quick = $('.side-cam-toggle', item);
      quick.textContent = isActive(cam) ? '\u25A0' : '\u25B6';
      quick.title = (isActive(cam) ? 'Stop ' : 'Start ') + cam.name;
      quick.setAttribute('aria-label', quick.title);
    });
    $$('.side-cam', list).forEach((item) => { if (!seen.has(item.dataset.id)) item.remove(); });
    const live = state.cameras.filter((c) => c.state === 'running').length;
    const pill = $('#liveCount');
    pill.textContent = live + ' live';
    pill.classList.toggle('on', live > 0);
  }

  // Refresh previews of running cameras without rebuilding the <img>.
  function refreshSnapshots() {
    if (document.hidden || !$('#view-cameras').classList.contains('active')) return;
    for (const cam of state.cameras) {
      if (cam.state !== 'running') continue;
      const card = $('#cameraGrid .card[data-id="' + CSS.escape(cam.id) + '"]');
      if (!card) continue;
      const img = $('.card-preview img', card);
      if (img.dataset.loading === '1') continue;
      const next = new Image();
      img.dataset.loading = '1';
      next.onload = () => { img.src = next.src; img.dataset.loading = ''; };
      next.onerror = () => { img.dataset.loading = ''; }; // 204 while the first frame is pending
      next.src = snapshotUrl(cam.id);
    }
  }

  // ---------- live preview modal ----------
  let previewId = null;
  let previewTimer = 0;
  let previewLoading = false;

  function openPreview(id) {
    previewId = id;
    const stage = $('.preview-stage', $('#previewModal'));
    stage.classList.remove('has-frame');
    $('#previewImg').removeAttribute('src');
    updatePreviewMeta();
    $('#previewModal').classList.add('open');
    refreshPreview();
    clearInterval(previewTimer);
    previewTimer = setInterval(refreshPreview, 1000);
    setTimeout(() => $('#previewClose').focus(), 30);
  }

  function closePreview() {
    previewId = null;
    clearInterval(previewTimer);
    previewTimer = 0;
    $('#previewModal').classList.remove('open');
  }

  function updatePreviewMeta() {
    if (!previewId) return;
    const cam = state.cameras.find((c) => c.id === previewId);
    if (!cam) { closePreview(); return; }
    $('#previewName').textContent = cam.name;
    const ip = $('#previewIp');
    ip.textContent = cam.ip || 'No address';
    $('#previewDot').className = 'status-dot ' + cam.state;
    $('.live-chip', $('#previewModal')).hidden = cam.state !== 'running';
    if (cam.state !== 'running') {
      $('.preview-stage', $('#previewModal')).classList.remove('has-frame');
      $('#previewOffline .offline-text').textContent = cam.state === 'starting' ? 'Starting\u2026' : cam.state === 'error' ? 'Reconnecting\u2026' : 'Camera stopped';
    }
  }

  function refreshPreview() {
    if (!previewId || previewLoading || document.hidden) return;
    const cam = state.cameras.find((c) => c.id === previewId);
    if (!cam || cam.state !== 'running') return;
    const id = previewId;
    const next = new Image();
    previewLoading = true;
    next.onload = () => {
      previewLoading = false;
      if (previewId !== id) return;
      $('#previewImg').src = next.src;
      $('.preview-stage', $('#previewModal')).classList.add('has-frame');
    };
    next.onerror = () => { previewLoading = false; };
    next.src = snapshotUrl(id);
  }

  // ---------- modal ----------
  // Per-camera stream quality presets (width x height). The value is "WxH" or "custom".
  const RES_PRESETS = [
    ['1280x720', '1280 \u00d7 720 (720p HD)'],
    ['1920x1080', '1920 \u00d7 1080 (1080p Full HD)'],
    ['2560x1440', '2560 \u00d7 1440 (1440p QHD)'],
    ['3840x2160', '3840 \u00d7 2160 (4K UHD)'],
    ['2560x1080', '2560 \u00d7 1080 (Ultrawide 21:9)'],
    ['3440x1440', '3440 \u00d7 1440 (Ultrawide QHD)'],
    ['custom', 'Custom\u2026'],
  ];
  const FPS_CHOICES = { webpage: [1, 2, 5, 10, 15, 20, 24, 30], screen: [5, 10, 15, 20, 24, 30] };
  const FPS_DEFAULT = { webpage: 10, screen: 15 };
  const RES_LIMITS = { minW: 320, maxW: 4096, minH: 240, maxH: 2160 };

  function fillStreamControls() {
    const res = $('#camRes');
    if (!res.options.length) RES_PRESETS.forEach(([value, label]) => res.append(new Option(label, value)));
  }

  function fillFpsChoices(kind, value) {
    const list = FPS_CHOICES[kind === 'webpage' ? 'webpage' : 'screen'];
    const select = $('#camFps');
    const wanted = list.includes(Number(value)) ? Number(value) : FPS_DEFAULT[kind === 'webpage' ? 'webpage' : 'screen'];
    select.textContent = '';
    list.forEach((n) => select.append(new Option(n + ' fps', String(n))));
    // A frame rate typed into cameras.json by hand that is not a preset is still shown, not silently changed.
    if (value && !list.includes(Number(value)) && Number(value) > 0) { select.append(new Option(Number(value) + ' fps', String(Number(value)))); select.value = String(Number(value)); }
    else select.value = String(wanted);
  }

  function setResolution(width, height) {
    const key = width + 'x' + height;
    const preset = RES_PRESETS.some(([value]) => value === key);
    $('#camRes').value = preset ? key : 'custom';
    $('#camWidth').value = preset ? '' : String(width);
    $('#camHeight').value = preset ? '' : String(height);
    syncCustomRes();
  }

  function syncCustomRes() {
    const custom = $('#camRes').value === 'custom';
    $('#camCustomRes').hidden = !custom;
    if (custom && !$('#camWidth').value) {
      $('#camWidth').value = '1920';
      $('#camHeight').value = '1080';
    }
  }

  // Width and height from the form, validated and rounded down to even numbers (H.264 needs even sizes).
  function readResolution() {
    let width;
    let height;
    if ($('#camRes').value === 'custom') {
      width = Number($('#camWidth').value);
      height = Number($('#camHeight').value);
      if (!Number.isFinite(width) || !Number.isFinite(height) || !$('#camWidth').value || !$('#camHeight').value) throw new Error('Enter a width and a height.');
      if (width < RES_LIMITS.minW || width > RES_LIMITS.maxW) throw new Error('Width must be between ' + RES_LIMITS.minW + ' and ' + RES_LIMITS.maxW + '.');
      if (height < RES_LIMITS.minH || height > RES_LIMITS.maxH) throw new Error('Height must be between ' + RES_LIMITS.minH + ' and ' + RES_LIMITS.maxH + '.');
      width = Math.floor(width); height = Math.floor(height);
    } else {
      [width, height] = $('#camRes').value.split('x').map(Number);
    }
    return { width: width - (width % 2), height: height - (height % 2) };
  }

  // Source picker state for App Window / Display cameras.
  const picker = { source: 'webpage', sources: null, loading: false, selected: null, saved: null, autoName: '' };

  function setSource(kind) {
    picker.source = SOURCE_LABEL[kind] ? kind : 'webpage';
    $$('[data-source]').forEach((b) => {
      const on = b.dataset.source === picker.source;
      b.classList.toggle('active', on);
      b.setAttribute('aria-checked', on ? 'true' : 'false');
    });
    const screen = picker.source !== 'webpage';
    $('#camFitFill').disabled = screen;   // trimming the edges is a webpage-camera option
    if (screen && $('#camFit').value === 'fill') $('#camFit').value = 'fit';
    $('#cameraForm').classList.toggle('screen-mode', screen);
    $('#screenFields').hidden = !screen;
    // The frame-rate choices differ: a webpage can run as slow as 1 fps, screen capture starts at 5.
    if ($('#camFps').options.length === 0 || picker.fpsKind !== (screen ? 'screen' : 'webpage')) {
      picker.fpsKind = screen ? 'screen' : 'webpage';
      fillFpsChoices(picker.fpsKind, 0);   // each source type starts at its own default (webpage 10, screen 15)
    }
    $('#pickerLabel').textContent = picker.source === 'display' ? 'Display' : 'App Window';
    $('#camName').placeholder = screen ? (picker.source === 'display' ? 'Display 1' : 'Safari \u2014 Radar') : 'Weather Radar';
    if (picker.selected && picker.selected.kind !== picker.source) picker.selected = null;
    if (screen) {
      if (!picker.sources) loadSources(); else renderPicker();
    }
  }

  async function loadSources() {
    picker.loading = true;
    $('#capRefresh').disabled = true;
    const status = $('#capStatus');
    status.className = 'cap-status';
    status.textContent = 'Looking for windows and displays\u2026';
    try {
      picker.sources = await api('/api/capture/sources');
    } catch (err) {
      picker.sources = { available: false, permission: false, displays: [], windows: [], error: err.message };
    } finally {
      picker.loading = false;
      $('#capRefresh').disabled = false;
    }
    renderPicker();
  }

  function itemLabel(kind, item) {
    if (kind === 'display') return { main: item.name, sub: item.model ? item.model + (item.main ? ' \u00B7 main display' : '') : (item.main ? 'Main display' : ''), size: '' };
    return { main: item.app || item.bundle_id || 'App', sub: item.title || 'Untitled window', size: item.width + '\u00D7' + item.height };
  }

  function autoNameFor(kind, item) {
    if (kind === 'display') return (item.name || 'Display').split(' (')[0];
    const title = (item.title || '').trim();
    const short = title.length > 32 ? title.slice(0, 31) + '\u2026' : title;
    return short ? (item.app || 'App') + ' \u2014 ' + short : (item.app || 'App Window');
  }

  function pick(kind, item) {
    picker.selected = { kind, item };
    const name = $('#camName');
    if (!name.value.trim() || name.value === picker.autoName) {
      picker.autoName = autoNameFor(kind, item);
      name.value = picker.autoName;
    }
    renderPicker();
  }

  function renderPicker() {
    const kind = picker.source;
    const data = picker.sources || { displays: [], windows: [] };
    const list = $('#capList');
    const status = $('#capStatus');
    const notice = $('#capPermission');
    const needPermission = data.available !== false && data.permission === false;
    notice.hidden = !needPermission;
    let items = (kind === 'display' ? data.displays : data.windows) || [];
    const sel = picker.selected && picker.selected.kind === kind ? picker.selected.item : null;
    // Editing a camera whose window/display is not around right now: keep it selectable.
    const saved = picker.saved && picker.saved.kind === kind ? picker.saved.item : null;
    const frag = document.createDocumentFragment();
    const present = saved && items.some((i) => i.id === saved.id);
    const rows = saved && !present ? [Object.assign({ _saved: true }, saved)].concat(items) : items;
    for (const item of rows) {
      const label = itemLabel(kind, item);
      const row = el('button', 'cap-item');
      row.type = 'button';
      row.setAttribute('role', 'option');
      const selected = !!sel && sel.id === item.id;
      row.classList.toggle('selected', selected);
      row.classList.toggle('saved', !!item._saved);
      row.setAttribute('aria-selected', selected ? 'true' : 'false');
      const icon = el('span', 'cap-item-icon', kind === 'display' ? '\u25AD' : (label.main || '?').charAt(0).toUpperCase());
      const text = el('span', 'cap-item-text');
      text.append(el('span', 'cap-item-app', label.main), el('span', 'cap-item-title', item._saved ? 'Saved choice \u2014 not open right now' + (label.sub ? ' (' + label.sub + ')' : '') : label.sub));
      row.append(icon, text);
      if (label.size) row.append(el('span', 'cap-item-size', label.size));
      row.addEventListener('click', () => pick(kind, item));
      frag.append(row);
    }
    list.replaceChildren(frag);
    status.className = 'cap-status';
    if (picker.loading) status.textContent = 'Looking for windows and displays\u2026';
    else if (data.available === false) { status.className = 'cap-status error'; status.textContent = data.error || 'Screen capture is not available on this Mac.'; }
    else if (needPermission) status.textContent = '';
    else if (!items.length) status.textContent = kind === 'display' ? 'No displays found.' : 'No app windows found. Open the app you want to capture, then press Refresh.';
    else status.textContent = items.length + (kind === 'display' ? (items.length === 1 ? ' display' : ' displays') : (items.length === 1 ? ' window' : ' windows')) + ' available';
  }

  async function grantPermission() {
    const result = await run(() => api('/api/capture/request-permission', { method: 'POST' }));
    if (!result) return;
    if (result.granted) { toast('Screen Recording access is on'); loadSources(); }
    else toast(result.opened_settings ? 'Allow Browser2ONVIF in System Settings, then reopen the app' : 'Allow Browser2ONVIF under Screen Recording, then reopen the app');
  }

  // ---------- camera overlays (clock / date / image) ----------
  // ovState holds the overlays being edited in the camera modal. Controls update it in place and redraw only the
  // live preview, so sliders keep focus while dragging; the list is rebuilt only on add / remove / type change.
  const OV_POSITIONS = [['top-left', 'Top left'], ['top-center', 'Top center'], ['top-right', 'Top right'],
    ['middle-left', 'Middle left'], ['center', 'Center'], ['middle-right', 'Middle right'],
    ['bottom-left', 'Bottom left'], ['bottom-center', 'Bottom center'], ['bottom-right', 'Bottom right']];
  const OV_TYPES = { clock: 'Clock', date: 'Date', datetime: 'Date & Time', image: 'Image / Logo' };
  const OV_DATE_FORMATS = [['short', 'Dec 13, 2026'], ['numeric', '12/13/2026'], ['iso', '2026-12-13'], ['weekday', 'Sun, Dec 13']];
  const OV_MAX = 8;
  const OV_MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const OV_DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  let ovState = [];
  let ovAssets = [];
  let ovTimer = 0;
  let ovFrameTimer = 0;     // refreshes the live frame behind the overlay preview while the modal is open
  let ovFrameCam = null;    // id of the running camera whose raw frame is shown, or null
  let ovFrameSeq = 0;
  let ovUploadTarget = null;
  const pad2 = (n) => String(n).padStart(2, '0');
  const ovAssetUrl = (name) => '/api/overlays/assets/' + encodeURIComponent(name) + '?token=' + encodeURIComponent(token);

  function ovDefaults(type) {
    const base = { id: 'ov' + Math.random().toString(36).slice(2, 9), enabled: true, type, offset_x: 24, offset_y: 24, opacity: 1 };
    if (type === 'image') return Object.assign(base, { position: 'top-left', size: 15, asset: ovAssets.length ? ovAssets[0].name : '', opacity: 0.9 });
    return Object.assign(base, { position: type === 'date' ? 'top-right' : 'bottom-right', size: 32, time_format: '12h', show_seconds: false,
      date_format: 'short', text_color: '#FFFFFF', bg_pill: true });
  }

  function ovText(o, now) {
    const parts = [];
    if (o.type === 'date' || o.type === 'datetime') {
      const m = now.getMonth(), d = now.getDate(), y = now.getFullYear();
      parts.push({ numeric: pad2(m + 1) + '/' + pad2(d) + '/' + y, iso: y + '-' + pad2(m + 1) + '-' + pad2(d),
        weekday: OV_DAYS[now.getDay()] + ', ' + OV_MONTHS[m] + ' ' + d }[o.date_format] || (OV_MONTHS[m] + ' ' + d + ', ' + y));
    }
    if (o.type === 'clock' || o.type === 'datetime') {
      const h = now.getHours(), sec = o.show_seconds ? ':' + pad2(now.getSeconds()) : '';
      parts.push(o.time_format === '24h' ? pad2(h) + ':' + pad2(now.getMinutes()) + sec
        : ((h % 12) || 12) + ':' + pad2(now.getMinutes()) + sec + (h < 12 ? ' AM' : ' PM'));
    }
    return parts.join('\u2002');
  }

  // Same placement rules as overlays.place(): offsets are margins from the anchored edges, centred anchors shift.
  function ovPlace(node, o, scale) {
    const [v, h] = o.position === 'center' ? ['middle', 'center'] : o.position.split('-');
    const ox = o.offset_x * scale, oy = o.offset_y * scale;
    const tx = h === 'center' ? '-50%' : '0', ty = v === 'middle' ? '-50%' : '0';
    node.style.left = h === 'left' ? ox + 'px' : h === 'center' ? 'calc(50% + ' + ox + 'px)' : '';
    node.style.right = h === 'right' ? ox + 'px' : '';
    node.style.top = v === 'top' ? oy + 'px' : v === 'middle' ? 'calc(50% + ' + oy + 'px)' : '';
    node.style.bottom = v === 'bottom' ? oy + 'px' : '';
    node.style.transform = 'translate(' + tx + ', ' + ty + ')';
  }

  function renderOvPreview() {
    const box = $('#ovPreview');
    if (!box) return;
    box.hidden = !ovState.length;
    box.querySelectorAll('.ov-item-prev').forEach((n) => n.remove());
    if (!ovState.length) return;
    const width = box.clientWidth || 520;
    const res = ovPreviewSize();
    box.style.aspectRatio = res.width + ' / ' + res.height;   // match the stream so placement is exact
    const label = $('#ovPreviewLabel');
    if (label) label.textContent = 'Preview · ' + res.width + '×' + res.height;
    const scale = (width * res.height / res.width) / 720;   // overlay sizes are defined at 720p
    const now = new Date();
    for (const o of ovState) {
      if (!o.enabled) continue;
      const node = el('div', 'ov-item-prev');
      node.style.opacity = String(o.opacity);
      if (o.type === 'image') {
        if (!o.asset) continue;
        const img = document.createElement('img');
        img.alt = '';
        img.src = ovAssetUrl(o.asset);
        node.append(img);
        node.style.width = o.size + '%';
      } else {
        const px = Math.max(6, o.size * scale);
        node.textContent = ovText(o, now);
        node.style.fontSize = px + 'px';
        node.style.color = o.text_color;
        if (o.bg_pill) {
          node.classList.add('pill');
          node.style.background = 'rgba(0, 0, 0, 0.45)';   // same dark pill the server draws
          node.style.padding = (px * 0.22) + 'px ' + (px * 0.45) + 'px';
          node.style.borderRadius = (px * 0.6) + 'px';
        } else node.classList.add('shadow');
      }
      ovPlace(node, o, scale);
      box.append(node);
    }
  }

  function ovControl(label, input, wide) {
    const wrap = el('label', 'ov-ctl' + (wide ? ' wide' : ''));
    const head = el('span', '', label);
    wrap.append(head, input);
    return wrap;
  }

  function ovSelect(options, value, onChange) {
    const s = el('select', 'select');
    for (const [v, t] of options) { const opt = el('option', '', t); opt.value = v; s.append(opt); }
    s.value = value;
    s.addEventListener('change', () => onChange(s.value));
    return s;
  }

  function ovRange(min, max, value, fmt, onInput) {
    const wrap = el('div', 'ov-pair');
    const r = document.createElement('input');
    r.type = 'range'; r.min = String(min); r.max = String(max); r.value = String(value);
    const out = el('span', 'ov-readout', fmt(value));
    out.style.flex = '0 0 46px';
    out.style.textAlign = 'right';
    r.addEventListener('input', () => { const n = parseInt(r.value, 10); out.textContent = fmt(n); onInput(n); });
    wrap.append(r, out);
    return wrap;
  }

  function ovNumber(value, onInput) {
    const n = document.createElement('input');
    n.type = 'number'; n.min = '-1000'; n.max = '1000'; n.step = '1'; n.value = String(value);
    n.addEventListener('input', () => { const v = parseInt(n.value, 10); onInput(Number.isFinite(v) ? Math.max(-1000, Math.min(1000, v)) : 0); });
    return n;
  }

  function ovCheck(label, checked, onChange) {
    const wrap = el('label', 'ov-check');
    const c = document.createElement('input');
    c.type = 'checkbox'; c.checked = !!checked;
    c.addEventListener('change', () => onChange(c.checked));
    wrap.append(c, document.createTextNode(label));
    return wrap;
  }

  function ovCard(o, index) {
    const card = el('div', 'ov-card' + (o.enabled ? '' : ' off'));
    const head = el('div', 'ov-card-head');
    const typeSel = ovSelect(Object.entries(OV_TYPES), o.type, (t) => {
      const fresh = ovDefaults(t);
      fresh.id = o.id; fresh.position = o.position; fresh.offset_x = o.offset_x; fresh.offset_y = o.offset_y;
      ovState[index] = fresh;
      renderOvList();
    });
    typeSel.setAttribute('aria-label', 'Overlay type');
    typeSel.style.width = '150px';
    const title = el('span', 'ov-card-title', 'Overlay ' + (index + 1));
    const sw = el('label', 'switch');
    const en = document.createElement('input');
    en.type = 'checkbox'; en.checked = o.enabled; en.setAttribute('aria-label', 'Overlay enabled');
    en.addEventListener('change', () => { o.enabled = en.checked; card.classList.toggle('off', !o.enabled); renderOvPreview(); });
    sw.append(en, el('span', 'slider'));
    const rm = el('button', 'ov-remove', 'Remove');
    rm.type = 'button';
    rm.addEventListener('click', () => { ovState.splice(index, 1); renderOvList(); });
    head.append(title, typeSel, sw, rm);
    card.append(head);

    const grid = el('div', 'ov-grid');
    // Position: 9-point grid + dropdown, kept in sync.
    const posRow = el('div', 'ov-pos-row');
    const posGrid = el('div', 'ov-pos-grid');
    const posSel = ovSelect(OV_POSITIONS, o.position, (p) => setPos(p));
    const setPos = (p) => {
      o.position = p; posSel.value = p;
      posGrid.querySelectorAll('button').forEach((b) => b.classList.toggle('active', b.dataset.pos === p));
      renderOvPreview();
    };
    for (const [p, label] of OV_POSITIONS) {
      const b = el('button');
      b.type = 'button'; b.dataset.pos = p; b.title = label; b.setAttribute('aria-label', label);
      b.classList.toggle('active', p === o.position);
      b.addEventListener('click', () => setPos(p));
      posGrid.append(b);
    }
    posRow.append(posGrid, posSel);
    grid.append(ovControl('Position', posRow, true));
    const offs = el('div', 'ov-pair');
    offs.append(ovNumber(o.offset_x, (v) => { o.offset_x = v; renderOvPreview(); }),
      ovNumber(o.offset_y, (v) => { o.offset_y = v; renderOvPreview(); }));
    grid.append(ovControl('Offset X / Y (px at 720p)', offs));
    grid.append(ovControl('Opacity', ovRange(5, 100, Math.round(o.opacity * 100), (n) => n + '%', (n) => { o.opacity = n / 100; renderOvPreview(); })));
    if (o.type === 'image') {
      grid.append(ovControl('Size (width of frame)', ovRange(3, 60, o.size, (n) => n + '%', (n) => { o.size = n; renderOvPreview(); }), true));
      const row = el('div', 'ov-img-row');
      const thumb = document.createElement('img');
      thumb.className = 'ov-img-thumb'; thumb.alt = '';
      const opts = ovAssets.map((a) => [a.name, a.name + (a.width ? ' (' + a.width + '\u00d7' + a.height + ')' : '')]);
      if (!opts.length) opts.push(['', 'No images yet \u2014 upload one']);
      const sel = ovSelect(opts, o.asset || (opts[0] && opts[0][0]) || '', (v) => { o.asset = v; thumb.src = v ? ovAssetUrl(v) : ''; renderOvPreview(); });
      if (o.asset && !ovAssets.some((a) => a.name === o.asset)) {
        const missing = el('option', '', o.asset + ' (missing)'); missing.value = o.asset; sel.prepend(missing); sel.value = o.asset;
      }
      o.asset = sel.value;
      if (o.asset) thumb.src = ovAssetUrl(o.asset);
      const up = el('button', 'btn btn-secondary', 'Upload\u2026');
      up.type = 'button';
      up.addEventListener('click', () => { ovUploadTarget = o; $('#ovFile').value = ''; $('#ovFile').click(); });
      const del = el('button', 'ov-remove', 'Delete image');
      del.type = 'button';
      del.title = 'Delete the selected image from Browser2ONVIF';
      del.disabled = !o.asset;
      del.addEventListener('click', () => deleteOvAsset(sel.value));
      row.append(thumb, sel, up, del);
      grid.append(ovControl('Image (PNG, JPEG, GIF, or WebP, up to 5 MB)', row, true));
    } else {
      grid.append(ovControl('Text size', ovRange(14, 120, o.size, (n) => n + ' px', (n) => { o.size = n; renderOvPreview(); })));
      if (o.type !== 'date') {
        grid.append(ovControl('Time format', ovSelect([['12h', '12-hour (9:41 PM)'], ['24h', '24-hour (21:41)']], o.time_format, (v) => { o.time_format = v; renderOvPreview(); })));
      }
      if (o.type !== 'clock') {
        grid.append(ovControl('Date format', ovSelect(OV_DATE_FORMATS, o.date_format, (v) => { o.date_format = v; renderOvPreview(); })));
      }
      const color = document.createElement('input');
      color.type = 'color'; color.value = o.text_color.toLowerCase();
      color.addEventListener('input', () => { o.text_color = color.value.toUpperCase(); renderOvPreview(); });
      grid.append(ovControl('Text color', color));
      const checks = el('div', 'ov-pair');
      checks.style.flexDirection = 'column';
      checks.style.gap = '4px';
      if (o.type !== 'date') checks.append(ovCheck('Show seconds', o.show_seconds, (v) => { o.show_seconds = v; renderOvPreview(); }));
      checks.append(ovCheck('Dark background pill', o.bg_pill, (v) => { o.bg_pill = v; renderOvPreview(); }));
      grid.append(ovControl('Style', checks));
    }
    card.append(grid);
    return card;
  }

  function renderOvList() {
    const list = $('#ovList');
    list.replaceChildren(...ovState.map((o, i) => ovCard(o, i)));
    $('#ovAdd').disabled = ovState.length >= OV_MAX;
    $('#cameraForm').classList.toggle('has-overlays', ovState.length > 0);
    renderOvPreview();
  }

  async function loadOvAssets() {
    try {
      const data = await api('/api/overlays/assets');
      ovAssets = (data && data.assets) || [];
      const notice = $('#ovNotice');
      notice.hidden = !!(data && data.available);
      $('#ovNoticeText').textContent = (data && data.reason) || '';
    } catch (_) { ovAssets = []; }
  }

  function readAsDataUrl(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('Could not read that file.'));
      reader.readAsDataURL(file);
    });
  }

  async function uploadOvAsset() {
    const file = $('#ovFile').files && $('#ovFile').files[0];
    const target = ovUploadTarget;
    ovUploadTarget = null;
    if (!file) return;
    if (file.size > 5 * 1024 * 1024) { toast('Images must be 5 MB or smaller', 'error'); return; }
    try {
      const data = await readAsDataUrl(file);
      const info = await api('/api/overlays/assets', { method: 'POST', body: { filename: file.name, data } });
      await loadOvAssets();
      if (target && info && info.name) target.asset = info.name;
      renderOvList();
      toast('Image uploaded');
    } catch (err) { toast(err.message, 'error'); }
  }

  async function deleteOvAsset(name) {
    if (!name || !window.confirm('Delete this overlay image from Browser2ONVIF?')) return;
    try {
      await api('/api/overlays/assets/' + encodeURIComponent(name), { method: 'DELETE' });
      for (const o of ovState) if (o.asset === name) o.asset = '';
      await loadOvAssets();
      for (const o of ovState) if (o.type === 'image' && !o.asset && ovAssets.length) o.asset = ovAssets[0].name;
      renderOvList();
      toast('Image deleted');
    } catch (err) { toast(err.message, 'error'); }
  }

  // The stream size chosen in the form (falls back to 1280x720 while a custom size is half typed).
  function ovPreviewSize() {
    try {
      const r = readResolution();
      if (r.width > 0 && r.height > 0) return r;
    } catch (_) { /* fall through */ }
    return { width: 1280, height: 720 };
  }

  // Live raw (un-overlaid) frame behind the preview, so overlays can be placed against what the camera sees.
  function loadOvFrame() {
    const frame = $('#ovFrame');
    if (!frame) return;
    const id = ovFrameCam;
    if (!id) { showOvFrame(false); return; }
    const seq = ++ovFrameSeq;
    const next = new Image();
    next.onload = () => {
      if (seq !== ovFrameSeq || id !== ovFrameCam) return;
      frame.src = next.src;
      showOvFrame(true);
    };
    next.onerror = () => { if (seq === ovFrameSeq) showOvFrame(false); };
    next.src = snapshotUrl(id) + '&raw=1';
  }

  function showOvFrame(on) {
    const frame = $('#ovFrame');
    const box = $('#ovPreview');
    if (!frame || !box) return;
    frame.hidden = !on;
    // With overlays on, the server letterboxes the source into the stream size (Stretch is drawn like Fit),
    // so "contain" matches the NVR picture; "fill" only applies to a Stretch camera's plain stream.
    frame.style.objectFit = $('#camFit').value === 'stretch' && !ovState.some((o) => o.enabled) ? 'fill' : 'contain';
    if ($('#camFit').value === 'fill' && !ovState.some((o) => o.enabled)) frame.style.objectFit = 'cover';   // Fill trims the edges
    box.classList.toggle('has-frame', on);
    $('#ovFrameHint').hidden = on;
    $('#ovFrameRefresh').hidden = !ovFrameCam;
    if (!on) frame.removeAttribute('src');
  }

  function startOvFrame(cam) {
    stopOvFrame();
    ovFrameCam = cam && isActive(cam) ? cam.id : null;
    showOvFrame(false);
    if (!ovFrameCam) return;
    loadOvFrame();
    ovFrameTimer = setInterval(() => {
      if ($('#cameraModal').classList.contains('open')) loadOvFrame(); else stopOvFrame();
    }, 3500);
  }

  function stopOvFrame() {
    clearInterval(ovFrameTimer);
    ovFrameTimer = 0;
    ovFrameCam = null;
    ovFrameSeq++;   // drop any frame still loading
  }

  function openOverlays(cam) {
    ovState = cam && Array.isArray(cam.overlays) ? JSON.parse(JSON.stringify(cam.overlays)) : [];
    renderOvList();
    loadOvAssets().then(renderOvList);
    clearInterval(ovTimer);
    ovTimer = setInterval(() => { if ($('#cameraModal').classList.contains('open')) renderOvPreview(); else clearInterval(ovTimer); }, 1000);
    startOvFrame(cam);
  }

  function overlayBody() {
    for (const o of ovState) if (o.type === 'image' && !o.asset) throw new Error('Pick or upload an image for the image overlay.');
    return ovState.map((o) => Object.assign({}, o));
  }

  function initOverlays() {
    $('#ovAdd').addEventListener('click', () => {
      if (ovState.length >= OV_MAX) return;
      ovState.push(ovDefaults($('#ovAddType').value));
      renderOvList();
    });
    $('#ovFile').addEventListener('change', uploadOvAsset);
    window.addEventListener('resize', renderOvPreview);
    $('#ovFrameRefresh').addEventListener('click', loadOvFrame);
    $('#camArFrozen').addEventListener('change', syncAutoRefresh);
    $('#camArTimed').addEventListener('change', syncAutoRefresh);
    bindCrop();
    $('#actAdd').addEventListener('click', addAction);
    $('#camLoginOpen').addEventListener('click', toggleLogin);
    $('#camFit').addEventListener('change', () => { if (ovFrameCam) showOvFrame(!$('#ovFrame').hidden); });
    ['#camRes', '#camWidth', '#camHeight'].forEach((sel) => $(sel).addEventListener('input', renderOvPreview));
    $('#camRes').addEventListener('change', renderOvPreview);
    $('#camAudio').addEventListener('change', syncAudioRow);
  }

  function openModal(cam) {
    editingId = cam ? cam.id : null;
    $('#cameraModalTitle').textContent = cam ? 'Edit Camera' : 'Add Camera';
    $('#camSave').textContent = cam ? 'Save Changes' : 'Add Camera';
    $('#camName').value = cam ? cam.name : '';
    $('#camUrl').value = cam && cam.source_type === 'webpage' ? cam.url : '';
    $('#camHeadless').checked = cam ? !!cam.headless : false;
    $('#camViewOnly').checked = cam ? !!cam.view_only : false;
    $('#camDedicated').checked = cam ? !!cam.dedicated_ip : true;
    fillAutoRefresh(cam);
    $('#camAudio').checked = cam ? !!cam.audio : false;
    $('#camAudioGain').value = cam && cam.audio_gain_db ? cam.audio_gain_db : 0;
    syncAudioRow();
    const kind = (cam && cam.source_type) || 'webpage';
    fillStreamControls();
    picker.fpsKind = kind === 'webpage' ? 'webpage' : 'screen';
    fillFpsChoices(picker.fpsKind, cam ? cam.fps : 0);
    setResolution(cam && cam.width ? cam.width : 1280, cam && cam.height ? cam.height : 720);
    $('#camFit').value = cam && (cam.fit === 'stretch' || cam.fit === 'fill') ? cam.fit : 'fit';
    fillCrop(cam);
    fillActions(cam);
    fillLogin(cam);
    // A running camera can only have its stream quality changed (saving restarts it); everything else is locked.
    const live = !!(cam && isActive(cam));
    $('#cameraForm').classList.toggle('live-edit', live);
    $('#camLiveNote').hidden = !live;
    ['#camName', '#camUrl', '#camHeadless', '#camViewOnly', '#camDedicated'].forEach((sel) => { $(sel).disabled = live; });
    picker.selected = null;
    picker.saved = null;
    picker.autoName = '';
    picker.sources = null;
    if (cam && kind === 'window') {
      const item = { id: cam.window_id, app: cam.app_name, bundle_id: cam.bundle_id, title: cam.window_title, width: 0, height: 0 };
      picker.saved = picker.selected = { kind, item };
    } else if (cam && kind === 'display') {
      const item = { id: cam.display_id, name: cam.display_name || cam.target, model: '', main: false };
      picker.saved = picker.selected = { kind, item };
    }
    setSource(kind);
    $('#cameraModal').classList.add('open');
    openOverlays(cam);
    setTimeout(() => $('#camName').focus(), 30);
  }

  function closeModal() {
    $('#cameraModal').classList.remove('open');
    stopOvFrame();
    clearInterval(ovTimer);
    editingId = null;
  }

  function modalBody() {
    const kind = picker.source;
    const name = $('#camName').value.trim();
    const dedicated = $('#camDedicated').checked;
    if (kind === 'webpage') {
      const body = Object.assign({ name, url: $('#camUrl').value.trim(), headless: $('#camHeadless').checked, view_only: $('#camViewOnly').checked, dedicated_ip: dedicated, overlays: overlayBody() }, autoRefreshBody(), streamBody(), audioBody(), cropBody(), actionsBody());
      if (!body.name || !body.url) throw new Error('Name and webpage are both required.');
      return body;
    }
    const sel = picker.selected && picker.selected.kind === kind ? picker.selected.item : null;
    if (!sel) throw new Error(kind === 'display' ? 'Pick a display.' : 'Pick an app window.');
    if (!name) throw new Error('Name is required.');
    const stream = streamBody();
    const overlays = overlayBody();
    if (kind === 'display') return Object.assign({ source_type: 'display', name, display_id: sel.id, display_name: sel.name, dedicated_ip: dedicated, overlays }, stream);
    return Object.assign({ source_type: 'window', name, window_id: sel.id, app_name: sel.app, bundle_id: sel.bundle_id, window_title: sel.title, dedicated_ip: dedicated, overlays }, stream);
  }

  // Optional per-camera audio: only sent as "on" when the switch is on, so cameras without audio keep their old entry.
  function audioBody() {
    if (!$('#camAudio').checked) return { audio: false };
    const gain = Math.max(-20, Math.min(20, parseInt($('#camAudioGain').value, 10) || 0));
    return { audio: true, audio_gain_db: gain };
  }

  function syncAudioRow() {
    $('#camAudioGainRow').hidden = !$('#camAudio').checked;
    const info = (lastState && lastState.audio) || { available: true };
    $('#camAudioDesc').textContent = info.available ? 'Send this page’s sound with the video (AAC). Off = video only, as before.'
      : (info.reason || 'Audio is not supported here yet.') + ' Video still works.';
  }

  // ---------- sign-in window and "After page load" steps (webpage cameras) ----------
  const ACT_MAX = 20;
  const ACT_LABELS = { click: 'Click', scroll: 'Scroll', wait: 'Wait', key: 'Press key', hide: 'Hide', css: 'CSS' };
  const ACT_KEYS = ['Enter', 'Escape', 'Tab', 'Space', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'PageUp', 'PageDown', 'Home', 'End', 'Backspace'];
  let actState = [];

  function actField(step, name, attrs) {
    const input = document.createElement(attrs.tag || 'input');
    if (!attrs.tag) input.type = attrs.type || 'text';
    Object.keys(attrs.props || {}).forEach((key) => { input[key] = attrs.props[key]; });
    input.setAttribute('aria-label', attrs.label);
    input.placeholder = attrs.placeholder || '';
    input.value = step[name] === undefined ? '' : String(attrs.fromStep ? attrs.fromStep(step[name]) : step[name]);
    input.addEventListener('input', () => {
      const text = input.value.trim();
      if (text === '') delete step[name];
      else step[name] = attrs.toStep ? attrs.toStep(text) : text;
    });
    return input;
  }

  function actRow(step, index) {
    const row = document.createElement('div');
    row.className = 'act-row';
    const num = document.createElement('span');
    num.className = 'act-num';
    num.textContent = String(index + 1);
    const type = document.createElement('span');
    type.className = 'act-type';
    type.textContent = ACT_LABELS[step.type] || step.type;
    row.append(num, type);
    const seconds = { type: 'number', props: { min: 0.1, max: 30, step: 0.1 }, fromStep: (ms) => ms / 1000, toStep: (s) => Math.round(Number(s) * 1000) };
    if (step.type === 'click') {
      row.append(actField(step, 'selector', { label: 'CSS selector', placeholder: 'CSS selector, e.g. #accept-cookies' }),
        actField(step, 'timeout_ms', Object.assign({ label: 'Wait up to (seconds)', placeholder: 'wait s' }, seconds, { props: { min: 0.5, max: 20, step: 0.5 } })));
    } else if (step.type === 'scroll') {
      const int = { type: 'number', props: { min: 0, max: 100000, step: 1 }, toStep: (v) => Math.round(Number(v)) };
      row.append(actField(step, 'selector', { label: 'CSS selector to scroll to', placeholder: 'scroll to selector, or x / y' }),
        actField(step, 'x', Object.assign({ label: 'Scroll x', placeholder: 'x' }, int)),
        actField(step, 'y', Object.assign({ label: 'Scroll y', placeholder: 'y' }, int)));
    } else if (step.type === 'wait') {
      row.append(actField(step, 'ms', Object.assign({ label: 'Wait (seconds)', placeholder: 'seconds' }, seconds)));
    } else if (step.type === 'key') {
      const field = actField(step, 'key', { label: 'Key', placeholder: 'Enter, Escape, Tab, a, 1 ...' });
      field.setAttribute('list', 'actKeyList');
      row.append(field);
    } else if (step.type === 'hide') {
      row.append(actField(step, 'selector', { label: 'CSS selector to hide', placeholder: 'CSS selector, e.g. .cookie-banner' }));
    } else if (step.type === 'css') {
      row.append(actField(step, 'css', { tag: 'textarea', label: 'Custom CSS', placeholder: 'e.g. header { display: none !important }', props: { rows: 2, maxLength: 4000 } }));
    }
    const buttons = document.createElement('div');
    buttons.className = 'act-btns';
    const button = (text, label, disabled, handler) => {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'btn btn-ghost';
      b.textContent = text;
      b.setAttribute('aria-label', label);
      b.disabled = disabled;
      b.addEventListener('click', handler);
      return b;
    };
    buttons.append(
      button('\u2191', 'Move step up', index === 0, () => { actState.splice(index - 1, 0, actState.splice(index, 1)[0]); renderActions(); }),
      button('\u2193', 'Move step down', index === actState.length - 1, () => { actState.splice(index + 1, 0, actState.splice(index, 1)[0]); renderActions(); }),
      button('\u2715', 'Remove step', false, () => { actState.splice(index, 1); renderActions(); }));
    row.append(buttons);
    return row;
  }

  function renderActions() {
    $('#actList').replaceChildren(...actState.map(actRow));
    $('#actAdd').disabled = actState.length >= ACT_MAX;
    $('#actNote').textContent = actState.length ? actState.length + ' of ' + ACT_MAX + ' steps' : '';
  }

  function fillActions(cam) {
    actState = cam && Array.isArray(cam.actions) ? JSON.parse(JSON.stringify(cam.actions)) : [];
    if (!$('#actKeyList')) {
      const list = document.createElement('datalist');
      list.id = 'actKeyList';
      ACT_KEYS.forEach((name) => { const o = document.createElement('option'); o.value = name; list.append(o); });
      document.body.append(list);
    }
    renderActions();
  }

  // Sent as null when empty, so a camera with no steps keeps its old cameras.json shape.
  function actionsBody() {
    return { actions: actState.length ? actState.map((s) => Object.assign({}, s)) : null };
  }

  function addAction() {
    if (actState.length >= ACT_MAX) return;
    actState.push({ type: $('#actAddType').value });
    renderActions();
  }

  function fillLogin(cam) {
    const info = (lastState && lastState.login_window) || { available: true, reason: '' };
    const button = $('#camLoginOpen');
    const open = !!(cam && cam.login_window);
    button.textContent = open ? 'Close login window' : 'Open login window';
    button.disabled = !cam || !info.available;
    $('#camLoginNote').textContent = !cam ? 'Save the camera first, then open its login window.'
      : (!info.available ? info.reason : (open ? 'The window is open: sign in, then close it.' : (isActive(cam) ? 'The camera pauses while the window is open.' : '')));
  }

  async function toggleLogin() {
    const id = editingId;
    if (!id) return;
    const cam = lastState && (lastState.cameras || []).find((c) => c.id === id);
    const action = cam && cam.login_window ? 'close' : 'open';
    const result = await run(() => api('/api/cameras/' + id + '/login', { method: 'POST', body: { action } }), action === 'open' ? 'Login window opened' : 'Login window closed');
    if (result) {
      if (cam) cam.login_window = action === 'open';
      fillLogin(cam);
    }
  }

  // ---------- crop & zoom (webpage cameras) ----------
  const cropPick = { camId: null, seq: 0 };
  const pct = (fraction) => Math.round(fraction * 10000) / 100;

  function syncCropFields() {
    $('#cropFields').hidden = !$('#camCropOn').checked;
    const selector = $('#camCropMode').value === 'selector';
    $('#cropSelRow').hidden = !selector;
  }

  function fillCrop(cam) {
    const c = (cam && cam.crop) || null;
    $('#camCropOn').checked = !!c;
    $('#camCropMode').value = c && c.mode === 'selector' ? 'selector' : 'rect';
    $('#camCropX').value = c ? pct(c.x) : 0;
    $('#camCropY').value = c ? pct(c.y) : 0;
    $('#camCropW').value = c ? pct(c.w) : 100;
    $('#camCropH').value = c ? pct(c.h) : 100;
    $('#camCropZoom').value = c ? c.zoom : 1;
    $('#camCropSelector').value = c && c.selector ? c.selector : '';
    $('#cropNote').textContent = cam && cam.crop_note ? cam.crop_note : '';
    $('#cropPicker').hidden = true;
    cropPick.camId = cam && isActive(cam) ? cam.id : null;
    syncCropFields();
  }

  // Crop is stored as fractions (0..1) of the page; the form shows percentages. Sent only when the switch is on.
  function cropBody() {
    if (!$('#camCropOn').checked) return { crop: null };
    const num = (sel, label, low, high) => {
      const value = Number($(sel).value);
      if (!Number.isFinite(value) || value < low || value > high) throw new Error(label + ' must be between ' + low + ' and ' + high + '.');
      return value;
    };
    const x = num('#camCropX', 'Left', 0, 100);
    const y = num('#camCropY', 'Top', 0, 100);
    const w = num('#camCropW', 'Width', 1, 100);
    const h = num('#camCropH', 'Height', 1, 100);
    if (x + w > 100.01 || y + h > 100.01) throw new Error('The crop region must stay inside the page (left + width and top + height at most 100%).');
    const crop = { mode: $('#camCropMode').value, x: x / 100, y: y / 100, w: w / 100, h: h / 100, zoom: num('#camCropZoom', 'Zoom', 1, 4) };
    if (crop.mode === 'selector') {
      crop.selector = $('#camCropSelector').value.trim();
      if (!crop.selector) throw new Error('Enter a CSS selector, or switch the crop to a rectangle.');
    }
    return { crop };
  }

  function showCropBox(rect) {
    const box = $('#cropBox');
    box.hidden = !rect;
    if (!rect) return;
    box.style.left = rect.x * 100 + '%';
    box.style.top = rect.y * 100 + '%';
    box.style.width = rect.w * 100 + '%';
    box.style.height = rect.h * 100 + '%';
  }

  // Drag a rectangle on the page picture. Fractions come from the picture's rendered box at the moment of the drag.
  function initCropPicker() {
    const stage = $('#cropStage');
    let start = null;
    const point = (event) => {
      const rect = $('#cropImg').getBoundingClientRect();
      return { x: Math.max(0, Math.min(1, (event.clientX - rect.left) / (rect.width || 1))),
               y: Math.max(0, Math.min(1, (event.clientY - rect.top) / (rect.height || 1))) };
    };
    const rectOf = (a, b) => ({ x: Math.min(a.x, b.x), y: Math.min(a.y, b.y), w: Math.abs(a.x - b.x), h: Math.abs(a.y - b.y) });
    stage.addEventListener('pointerdown', (event) => {
      start = point(event);
      stage.setPointerCapture(event.pointerId);
      showCropBox(rectOf(start, start));
    });
    stage.addEventListener('pointermove', (event) => { if (start) showCropBox(rectOf(start, point(event))); });
    const finish = (event) => {
      if (!start) return;
      const rect = rectOf(start, point(event));
      start = null;
      if (rect.w < 0.01 || rect.h < 0.01) { showCropBox(null); return; }
      $('#camCropX').value = pct(rect.x);
      $('#camCropY').value = pct(rect.y);
      $('#camCropW').value = pct(rect.w);
      $('#camCropH').value = pct(rect.h);
      showCropBox(rect);
    };
    stage.addEventListener('pointerup', finish);
    stage.addEventListener('pointercancel', () => { start = null; });
  }

  function pickCropRegion() {
    const note = $('#cropNote');
    if (!cropPick.camId) { note.textContent = 'Start this camera first: the picture to draw on comes from its live page.'; return; }
    const seq = ++cropPick.seq;
    note.textContent = 'Loading the page picture…';
    const img = new Image();
    img.onload = () => {
      if (seq !== cropPick.seq) return;
      $('#cropImg').src = img.src;
      $('#cropPicker').hidden = false;
      note.textContent = '';
      showCropBox($('#camCropOn').checked ? { x: Number($('#camCropX').value) / 100, y: Number($('#camCropY').value) / 100,
        w: Number($('#camCropW').value) / 100, h: Number($('#camCropH').value) / 100 } : null);
    };
    img.onerror = () => { if (seq === cropPick.seq) note.textContent = 'No live picture yet. Wait for the page to load, then try again.'; };
    img.src = snapshotUrl(cropPick.camId) + '&full=1';
  }

  function bindCrop() {
    $('#camCropOn').addEventListener('change', syncCropFields);
    $('#camCropMode').addEventListener('change', syncCropFields);
    $('#camCropPick').addEventListener('click', pickCropRegion);
    $('#camCropReset').addEventListener('click', () => {
      ['#camCropX', '#camCropY'].forEach((sel) => { $(sel).value = 0; });
      ['#camCropW', '#camCropH'].forEach((sel) => { $(sel).value = 100; });
      $('#camCropZoom').value = 1;
      showCropBox(null);
    });
    initCropPicker();
  }

  function streamBody() {
    const size = readResolution();
    return { width: size.width, height: size.height, fps: parseInt($('#camFps').value, 10) || FPS_DEFAULT[picker.fpsKind], fit: $('#camFit').value };
  }

  async function saveModal(event) {
    if (event) event.preventDefault();
    let body;
    try { body = modalBody(); } catch (err) { toast(err.message, 'error'); return; }
    const editing = editingId;
    const result = await run(() => editing
      ? api('/api/cameras/' + editing, { method: 'PUT', body })
      : api('/api/cameras', { method: 'POST', body }), editing ? 'Camera saved' : 'Camera added');
    if (result) { closeModal(); refresh(); }
  }

  // ---------- UniFi ----------
  let unifiDirty = false;
  function renderUnifi(force) {
    const u = state.unifi || {};
    const host = $('#unifiHost');
    const user = $('#unifiUser');
    // Typed-but-unsaved values are never overwritten by a background refresh (the 2s state heartbeat re-renders
    // this form; guarding only the focused input wiped the address as soon as focus moved on).
    if (force || !unifiDirty) {
      host.value = u.host || '';
      user.value = u.username || '';
      unifiDirty = false;
    }
    $('#unifiPassword').placeholder = u.password_saved ? 'Saved in Keychain \u2014 leave blank to keep' : 'Local admin password';
    $('#unifiKey').placeholder = u.api_key_saved ? 'Saved in Keychain \u2014 leave blank to keep' : 'Integration API key';
    for (const [id, saved] of [['#pwBadge', u.password_saved], ['#keyBadge', u.api_key_saved]]) {
      const b = $(id);
      b.textContent = saved ? 'In Keychain' : 'Not saved';
      b.className = 'badge keychain ' + (saved ? 'saved' : 'unsaved');
    }
  }

  function resetSecretFields() {
    $$('[data-toggle]').forEach((btn) => {
      const input = document.getElementById(btn.dataset.toggle);
      if (input) input.type = 'password';
      btn.setAttribute('aria-pressed', 'false');
    });
  }

  function unifiBody() {
    return {
      host: $('#unifiHost').value.trim(),
      username: $('#unifiUser').value.trim(),
      password: $('#unifiPassword').value,
      api_key: $('#unifiKey').value,
    };
  }

  function showUnifiResult(message, ok, rows) {
    const banner = $('#unifiResult');
    banner.textContent = message;
    banner.className = 'banner ' + (ok ? 'ok' : 'error');
    if (rows && rows.length) {
      const list = el('ul', 'adopt-results');
      rows.forEach((row) => {
        const item = el('li', row.ok ? 'ok' : 'error');
        item.textContent = (row.ok ? (row.already_adopted ? '✓ ' : '✓ ') : '✗ ') + row.message;
        list.append(item);
      });
      banner.append(list);
    }
    banner.hidden = false;
  }

  async function adoptAllUnifi() {
    const button = $('#unifiAdoptAll');
    if (adoptAllPosting || adoptAll) return;   // no double submits while Adopting… / Verifying N of M…
    const targets = (state.cameras || []).filter((c) => c.state === 'running' && !inProtect(c.id) &&
      adoptClickAllowed(adoptFlows[c.id], Date.now())).map((c) => c.id);
    adoptAllPosting = true;
    ensureAdoptTicker();
    targets.forEach((id) => { adoptFlows[id] = { phase: 'adopting', started: Date.now(), until: 0 }; });
    applyAdoption();
    paintAdoptButton(button, { label: 'Adopting\u2026', busy: true, spinner: true, progress: null, title: 'Sending running cameras to UniFi Protect\u2026' });
    const banner = $('#unifiResult');
    banner.textContent = 'Adopting running cameras in UniFi Protect…';
    banner.className = 'banner pending';
    banner.hidden = false;
    let sent = false;
    try {
      if (unifiDirty || $('#unifiPassword').value || $('#unifiKey').value) {
        await api('/api/unifi/save', { method: 'POST', body: unifiBody() });   // use what was just typed
        resetSecretFields();
        $('#unifiPassword').value = '';
        $('#unifiKey').value = '';
        unifiDirty = false;
      }
      const result = await api('/api/unifi/adopt-all', { method: 'POST' });
      showUnifiResult(result.message, result.ok, result.results);
      sent = !!(result.ok || result.adopted);
      if (result.ok) toast(result.adopted ? 'Sent to UniFi Protect \u00B7 verifying\u2026' : 'Already in UniFi Protect');
    } catch (err) {
      showUnifiResult(err.message, false);
    } finally {
      adoptAllPosting = false;
      const now = Date.now();
      if (sent && targets.length) {
        targets.forEach((id) => startVerifying(id, VERIFY_MS));
        adoptAll = { ids: targets, started: now, until: now + VERIFY_MS };
      } else {
        targets.forEach((id) => { if (adoptFlows[id] && adoptFlows[id].phase === 'adopting') delete adoptFlows[id]; });
      }
      applyAdoption();
      refresh();
      loadAdoption(true);
    }
  }

  async function saveUnifi(event) {
    if (event) event.preventDefault();
    const result = await run(() => api('/api/unifi/save', { method: 'POST', body: unifiBody() }), 'UniFi settings saved');
    if (result) {
      resetSecretFields();
      $('#unifiPassword').value = '';
      $('#unifiKey').value = '';
      state.unifi = Object.assign({}, state.unifi, result);
      unifiDirty = false;
      renderUnifi(true);
    }
  }

  async function checkUnifi() {
    const button = $('#unifiCheck');
    button.disabled = true;
    const original = button.textContent;
    button.textContent = 'Testing\u2026';
    const banner = $('#unifiResult');
    banner.textContent = 'Contacting the console\u2026';
    banner.className = 'banner pending';
    banner.hidden = false;
    try {
      const result = await api('/api/unifi/check', { method: 'POST', body: unifiBody() });
      resetSecretFields();
      $('#unifiPassword').value = '';
      $('#unifiKey').value = '';
      unifiDirty = false;   // the console address and login were saved by the check
      showUnifiResult(result.message, result.ok);
    } catch (err) {
      showUnifiResult(err.message, false);
    } finally {
      button.disabled = false;
      button.textContent = original;
      refresh();
      if (button.id === 'unifiAdoptAll') loadAdoption(true);
    }
  }

  let resetPinTimer = null;
  async function resetUnifiPin() {
    const button = $('#unifiResetPin');
    if (!button.dataset.armed) {
      button.dataset.armed = '1';
      button.textContent = 'Click again to confirm';
      resetPinTimer = setTimeout(() => { delete button.dataset.armed; button.textContent = 'Reset Pinned Certificate'; }, 4000);
      return;
    }
    clearTimeout(resetPinTimer);
    delete button.dataset.armed;
    button.textContent = 'Reset Pinned Certificate';
    try {
      const result = await api('/api/unifi/reset-pin', { method: 'POST', body: { host: $('#unifiHost').value.trim() } });
      unifiDirty = false;   // the console address and login were saved by the check
      showUnifiResult(result.message, result.ok);
    } catch (err) {
      showUnifiResult(err.message, false);
    } finally {
      refresh();
    }
  }

  // ---------- NVRs: Blue Iris + generic ONVIF/RTSP ----------
  // Every value below comes from the local API or from Blue Iris. It is only ever placed with
  // textContent (via el()), never as HTML.
  const nvr = { tab: 'unifi', configs: [], signature: '', selected: '', preset: 'blueiris', check: null, optionKey: '', biDirty: false };

  function setNvrTab(name) {
    if (!['unifi', 'blueiris', 'generic'].includes(name)) name = 'unifi';
    nvr.tab = name;
    $$('[data-nvr-tab]').forEach((b) => {
      const on = b.dataset.nvrTab === name;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    $$('[data-nvr-panel]').forEach((p) => { p.hidden = p.dataset.nvrPanel !== name; });
  }

  const cameraSignature = () => state.cameras
    .map((c) => [c.id, c.name, c.ip, c.state, c.fps, c.width, c.height, c.fit, c.ports && c.ports.onvif, c.ports && c.ports.rtsp].join('|')).join(';') +
    '#' + [(state.onvifCreds || {}).username, (state.onvifCreds || {}).has_custom_password, (state.onvifCreds || {}).require_auth].join('|');

  async function loadNvrConfigs(force) {
    const signature = cameraSignature();
    if (!force && signature === nvr.signature) return;
    try {
      const data = await api('/api/nvr/configs');
      nvr.configs = (data && data.cameras) || [];
      nvr.signature = signature;
      renderNvr();
    } catch (err) {
      toast(err.message || String(err), 'error');
    }
  }

  function copyRow(label, value, wide) {
    const row = el('div', 'url-row nvr-row');
    const tag = el('span', 'url-label' + (wide ? ' wide' : ''), label);
    const code = el('code', 'url-value', value);
    code.title = value;
    const copy = el('button', 'copy-btn', 'Copy');
    copy.type = 'button';
    copy.addEventListener('click', () => copyText(value, label));
    row.append(tag, code, copy);
    return row;
  }

  function copyCard(label, value) {
    const card = el('div', 'copy-card');
    const head = el('div', 'copy-card-head');
    const copy = el('button', 'copy-btn', 'Copy');
    copy.type = 'button';
    copy.addEventListener('click', () => copyText(value, label));
    head.append(el('span', 'copy-label', label), copy);
    const code = el('code', 'copy-value', value);
    card.append(head, code);
    return card;
  }

  function codeBlock(label, text) {
    const wrap = el('div', 'code-block');
    const head = el('div', 'code-head');
    const copy = el('button', 'copy-btn', 'Copy');
    copy.type = 'button';
    copy.addEventListener('click', () => copyText(text, label));
    head.append(el('span', 'copy-label', label), copy);
    wrap.append(head, el('pre', 'code-pre', text));
    return wrap;
  }

  function stepsList(steps) {
    const list = el('ol', 'nvr-steps');
    (steps || []).forEach((step) => list.append(el('li', '', step)));
    return list;
  }

  function presetBody(preset) {
    const frag = document.createDocumentFragment();
    if ((preset.fields || []).length) {
      const rows = el('div', 'nvr-rows');
      preset.fields.forEach((f) => rows.append(copyRow(f.label, f.value, true)));
      frag.append(rows);
    }
    (preset.blocks || []).forEach((b) => frag.append(codeBlock(b.label, b.text)));
    if ((preset.steps || []).length) frag.append(stepsList(preset.steps));
    return frag;
  }

  function selectedConfig() {
    return nvr.configs.find((c) => c.id === nvr.selected) || nvr.configs[0] || null;
  }

  function renderGeneric() {
    const select = $('#nvrCamera');
    const empty = !nvr.configs.length;
    $('#nvrEmpty').hidden = !empty;
    $('#nvrGeneric').hidden = empty;
    select.disabled = empty;
    const optionKey = nvr.configs.map((c) => c.id + '\u0000' + c.name).join('\u0001');
    if (optionKey !== nvr.optionKey) {
      nvr.optionKey = optionKey;
      select.replaceChildren();
      nvr.configs.forEach((c) => {
        const opt = el('option', '', c.name || 'Camera');
        opt.value = c.id;
        select.append(opt);
      });
    }
    if (empty) return;
    if (!nvr.configs.some((c) => c.id === nvr.selected)) nvr.selected = nvr.configs[0].id;
    select.value = nvr.selected;
    const cfg = selectedConfig();
    const note = $('#nvrNote');
    note.textContent = cfg.note || '';
    note.hidden = !cfg.note;

    const grid = $('#nvrCopyGrid');
    grid.replaceChildren();
    grid.append(copyCard('ONVIF URL', cfg.onvif_url), copyCard('RTSP URL', cfg.rtsp_url));
    const ports = el('div', 'copy-card');
    ports.append(el('div', 'copy-card-head', ''), copyRow('Host', cfg.host), copyRow('ONVIF port', String(cfg.onvif_port)), copyRow('RTSP port', String(cfg.rtsp_port)));
    ports.firstChild.append(el('span', 'copy-label', 'Host / Ports'));
    grid.append(ports);
    grid.append(copyCard('Snapshot URL', cfg.snapshot_url));
    const v = cfg.video || {};
    const info = el('div', 'copy-card info-card');
    info.append(el('div', 'copy-card-head', ''));
    info.firstChild.append(el('span', 'copy-label', 'Stream'));
    const chips = el('div', 'meta-chips');
    [v.codec, v.width + '\u00d7' + v.height, v.fps + ' fps', 'Path ' + cfg.stream_path, onvifLoginChip(cfg)].forEach((t) => chips.append(el('span', 'badge src-badge', t)));
    info.append(chips);
    grid.append(info);

    const tabs = $('#nvrPresetTabs');
    tabs.replaceChildren();
    const order = cfg.preset_order || [];
    if (!order.includes(nvr.preset)) nvr.preset = order[0] || 'blueiris';
    order.forEach((id) => {
      const preset = cfg.presets[id];
      if (!preset) return;
      const b = el('button', id === nvr.preset ? 'active' : '', preset.label);
      b.type = 'button';
      b.setAttribute('role', 'tab');
      b.setAttribute('aria-selected', id === nvr.preset ? 'true' : 'false');
      b.addEventListener('click', () => { nvr.preset = id; renderGeneric(); });
      tabs.append(b);
    });
    const body = $('#nvrPreset');
    body.replaceChildren(presetBody(cfg.presets[nvr.preset]));
  }

  function renderBlueIrisCameras() {
    const host = $('#biCameras');
    host.replaceChildren();
    if (!nvr.configs.length) {
      host.append(el('p', 'hint', 'No cameras yet. Add one on the Cameras page.'));
      return;
    }
    const matches = new Map(((nvr.check && nvr.check.matches) || []).map((m) => [m.camera_id, m]));
    nvr.configs.forEach((cfg) => {
      const card = el('article', 'card nvr-card');
      const head = el('div', 'card-head');
      head.append(el('h3', 'card-name', cfg.name || 'Camera'));
      const match = matches.get(cfg.id);
      if (match) {
        head.append(el('span', 'badge keychain saved', 'In Blue Iris as ' + (match.short || match.name) + ' (by ' + match.matched_by + ')'));
      } else if (nvr.check && nvr.check.ok) {
        head.append(el('span', 'badge keychain unsaved', 'Not in Blue Iris yet'));
      }
      card.append(head);
      if (cfg.note) card.append(el('div', 'banner pending nvr-note', cfg.note));
      const preset = cfg.presets.blueiris;
      const rows = el('div', 'nvr-rows');
      preset.fields.forEach((f) => rows.append(copyRow(f.label, f.value, true)));
      card.append(rows);
      const details = el('details', 'nvr-details');
      details.append(el('summary', '', 'Steps in Blue Iris'), stepsList(preset.steps));
      card.append(details);
      host.append(card);
    });
  }

  function renderBlueIrisStatus() {
    const box = $('#biStatus');
    const result = nvr.check;
    if (!result || !result.ok) { box.hidden = true; box.replaceChildren(); return; }
    box.hidden = false;
    box.replaceChildren();
    const head = el('div', 'nvr-status-head');
    head.append(el('span', 'status-dot running'));
    const server = result.server || {};
    head.append(el('strong', '', server.name || 'Blue Iris'));
    if (server.version) head.append(el('span', 'badge', 'v' + server.version));
    head.append(el('span', 'badge', result.camera_count + ' camera' + (result.camera_count === 1 ? '' : 's')));
    const found = (result.matches || []).length;
    head.append(el('span', 'badge keychain ' + (found ? 'saved' : 'unsaved'), found + ' of yours detected'));
    box.append(head);
    if ((result.cameras || []).length) {
      const matched = new Set((result.matches || []).map((m) => m.short));
      const list = el('div', 'meta-chips');
      result.cameras.forEach((c) => {
        const chip = el('span', 'badge src-badge' + (matched.has(c.short) ? ' hit' : ''), c.short + (c.ip ? ' \u00b7 ' + c.ip : ''));
        chip.title = c.name || c.short;
        list.append(chip);
      });
      box.append(list);
    }
    if (result.partial) box.append(el('p', 'hint', 'Some camera addresses could not be read in time, so matching may be incomplete.'));
  }

  function renderNvr() {
    renderGeneric();
    renderBlueIrisCameras();
    renderBlueIrisStatus();
  }

  function renderBlueIris(force) {
    const b = state.blueiris || {};
    // Typed-but-unsaved values are never overwritten by a background refresh.
    if (force || !nvr.biDirty) {
      $('#biHost').value = b.host || '';
      $('#biUser').value = b.username || '';
      $('#biHttps').checked = !!b.use_https;
      $('#biVerify').checked = b.verify_tls !== false;
      nvr.biDirty = false;
    }
    $('#biVerifyWrap').hidden = !$('#biHttps').checked;
    $('#biPassword').placeholder = b.has_password ? 'Saved in Keychain \u2014 leave blank to keep' : 'Blue Iris password';
    const badge = $('#biPwBadge');
    badge.textContent = b.has_password ? 'In Keychain' : 'Not saved';
    badge.className = 'badge keychain ' + (b.has_password ? 'saved' : 'unsaved');
  }

  function biBody() {
    return {
      host: $('#biHost').value.trim(),
      username: $('#biUser').value.trim(),
      password: $('#biPassword').value,
      use_https: $('#biHttps').checked,
      verify_tls: $('#biVerify').checked,
    };
  }

  function showBiResult(message, ok, pending) {
    const banner = $('#biResult');
    banner.textContent = message;
    banner.className = 'banner ' + (pending ? 'pending' : ok ? 'ok' : 'error');
    banner.hidden = false;
  }

  async function saveBlueIris(event) {
    if (event) event.preventDefault();
    const result = await run(() => api('/api/nvr/blueiris/config', { method: 'POST', body: biBody() }), 'Blue Iris settings saved');
    if (result) {
      resetSecretFields();
      $('#biPassword').value = '';
      state.blueiris = result;
      nvr.biDirty = false;
      renderBlueIris(true);
    }
  }

  async function testBlueIris() {
    const button = $('#biTest');
    button.disabled = true;
    const original = button.textContent;
    button.textContent = 'Testing\u2026';
    showBiResult('Contacting Blue Iris\u2026', false, true);
    try {
      const result = await api('/api/nvr/blueiris/test', { method: 'POST', body: biBody() });
      nvr.check = result.ok ? result : null;
      showBiResult(result.message, result.ok);
    } catch (err) {
      nvr.check = null;
      showBiResult(err.message, false);
    } finally {
      button.disabled = false;
      button.textContent = original;
      renderNvr();
    }
  }

  // ---------- ONVIF camera credentials ----------
  // All text is set with textContent. The saved password is never sent to the page: only whether one exists.
  const oc = { dirty: false };

  function onvifLoginChip(cfg) {
    const c = cfg.credentials || {};
    return 'ONVIF ' + (c.username || 'admin') + ' / ' + (c.using_default_password === false ? 'your password' : 'admin');
  }

  function renderCredHints() {
    const c = state.onvifCreds || {};
    const user = c.username || 'admin';
    $$('[data-cred-hint]').forEach((node) => {
      node.replaceChildren();
      node.append(document.createTextNode('ONVIF camera login: '));
      node.append(el('code', '', user + ' / ' + (c.has_custom_password ? 'your ONVIF password' : 'admin')));
      node.append(document.createTextNode(c.has_custom_password ? ' (custom password) \u00b7 ' : ' (default) \u00b7 '));
      const link = el('button', 'cred-link', 'Edit in Settings');
      link.type = 'button';
      link.addEventListener('click', () => { showView('settings'); const f = $('#ocUsername'); if (f) f.focus(); });
      node.append(link);
    });
  }

  function renderOnvifCreds(force) {
    const c = state.onvifCreds || {};
    const user = $('#ocUsername');
    const pass = $('#ocPassword');
    if (!user) return;
    if (force || (!oc.dirty && document.activeElement !== user)) user.value = c.username || 'admin';
    if (force || !oc.dirty) $('#ocRequire').checked = !!c.require_auth;
    pass.placeholder = c.has_custom_password ? '\u2022\u2022\u2022\u2022\u2022\u2022\u2022\u2022 (saved in Keychain)' : 'admin (default)';
    const badge = $('#ocBadge');
    badge.textContent = c.has_custom_password ? 'Custom password in Keychain' : 'Default admin / admin';
    badge.className = 'badge keychain ' + (c.has_custom_password ? 'saved' : 'unsaved');
    renderCredHints();
  }

  function showOcStatus(message, ok) {
    const node = $('#ocStatus');
    node.textContent = message || '';
    node.className = 'oc-status' + (message ? (ok ? ' ok' : ' error') : '');
  }

  async function saveOnvifCreds(body, okMessage) {
    showOcStatus('Saving\u2026', true);
    try {
      const result = await api('/api/settings/onvif-credentials', { method: 'POST', body });
      state.onvifCreds = result || {};
      oc.dirty = false;
      resetSecretFields();
      $('#ocPassword').value = '';
      renderOnvifCreds(true);
      showOcStatus(okMessage, true);
      toast(okMessage);
    } catch (err) {
      showOcStatus(err.message || String(err), false);
    }
  }

  function wireOnvifCreds() {
    $('#onvifCredsForm').addEventListener('submit', (e) => {
      e.preventDefault();
      const body = { username: $('#ocUsername').value.trim(), require_auth: $('#ocRequire').checked };
      const typed = $('#ocPassword').value;
      if (typed) body.password = typed;
      saveOnvifCreds(body, 'ONVIF credentials saved');
    });
    $('#ocReset').addEventListener('click', () => saveOnvifCreds({ reset_default: true }, 'ONVIF credentials reset to admin / admin'));
    ['#ocUsername', '#ocPassword', '#ocRequire'].forEach((sel) => {
      $(sel).addEventListener('input', () => { oc.dirty = true; });
      $(sel).addEventListener('change', () => { oc.dirty = true; });
    });
  }

  // ---------- logs ----------
  const ERROR_RE = /error|fail|could not|stopped:|quit|refused|missing|not added|timed out/i;
  let logsDirty = true;

  function addLog(line) {
    logs.push(line);
    if (logs.length > MAX_LOGS) logs.splice(0, logs.length - MAX_LOGS);
    logsDirty = true;
    if ($('#view-logs').classList.contains('active')) scheduleLogRender();
  }

  let logRenderQueued = false;
  function scheduleLogRender() {
    if (logRenderQueued) return;
    logRenderQueued = true;
    requestAnimationFrame(() => { logRenderQueued = false; renderLogs(); });
  }

  function populateCameraFilter() {
    const select = $('#logFilter');
    const keep = select.value;
    const names = state.cameras.map((c) => c.name);
    const existing = $$('option[data-camera]', select).map((o) => o.value.slice(4));
    if (names.join('\u0000') === existing.join('\u0000')) return;
    $$('option[data-camera]', select).forEach((o) => o.remove());
    for (const name of names) {
      const opt = el('option', null, name);
      opt.value = 'cam:' + name;
      opt.dataset.camera = '1';
      select.append(opt);
    }
    if ($$('option', select).some((o) => o.value === keep)) select.value = keep;
  }

  function renderLogs(force) {
    if (!force && !logsDirty) return;
    logsDirty = false;
    const view = $('#logView');
    const query = $('#logSearch').value.trim().toLowerCase();
    const filter = $('#logFilter').value;
    const names = state.cameras.map((c) => c.name);
    const lines = logs.filter((line) => {
      if (query && !line.toLowerCase().includes(query)) return false;
      if (filter === 'errors') return ERROR_RE.test(line);
      if (filter === 'camera') return names.some((n) => line.startsWith(n));
      if (filter.startsWith('cam:')) return line.startsWith(filter.slice(4));
      return true;
    });
    const frag = document.createDocumentFragment();
    for (const line of lines) {
      const row = el('div', 'log-line' + (ERROR_RE.test(line) ? ' err' : ''), line);
      frag.append(row);
    }
    view.replaceChildren(frag);
    const count = $('#logCount');
    if (count) count.textContent = lines.length + ' of ' + logs.length + ' lines';
    if ($('#autoScroll').checked) view.scrollTop = view.scrollHeight;
  }

  // ---------- settings ----------
  function renderSettings() {
    $('#openAtLogin').checked = !!state.settings.open_at_login;
    $('#startOnOpen').checked = !!state.settings.start_on_open;
    renderAlerts();
  }

  // ---------- alerts (opt-in webhook; saved only when you press Save or flip the switch) ----------
  function renderAlerts() {
    const a = state.settings.alerts;
    if (!a || !$('#alertsUrl')) return;
    $('#alertsEnabled').checked = !!a.enabled;
    const active = document.activeElement;
    if (!['alertsUrl', 'alertsStormCount', 'alertsStormMinutes'].includes(active && active.id)) {
      $('#alertsUrl').value = a.webhook_url || '';
      $('#alertsStormCount').value = a.storm_count;
      $('#alertsStormMinutes').value = a.storm_minutes;
    }
  }

  function alertsForm(extra) {
    return Object.assign({
      webhook_url: $('#alertsUrl').value.trim(),
      storm_count: Number($('#alertsStormCount').value),
      storm_minutes: Number($('#alertsStormMinutes').value),
    }, extra || {});
  }

  function setAlertsStatus(text) { const n = $('#alertsStatus'); if (n) n.textContent = text || ''; }

  async function saveAlerts(extra, okMessage) {
    const result = await run(() => api('/api/alerts/save', { method: 'POST', body: alertsForm(extra) }), okMessage);
    if (result) state.settings.alerts = result;
    renderAlerts();
    return !!result;
  }

  async function sendTestAlert() {
    setAlertsStatus('Sending test alert\u2026');
    $('#alertsTest').disabled = true;
    try {
      const result = await api('/api/alerts/test', { method: 'POST', body: { webhook_url: $('#alertsUrl').value.trim() } });
      setAlertsStatus(result.ok ? 'Test alert delivered (' + result.message + ').' : 'Test alert failed: ' + result.message);
    } catch (err) {
      setAlertsStatus('Test alert failed: ' + (err.message || String(err)));
    } finally {
      $('#alertsTest').disabled = false;
    }
  }

  function wireAlerts() {
    if (!$('#alertsSave')) return;
    $('#alertsSave').addEventListener('click', () => saveAlerts({ enabled: $('#alertsEnabled').checked }, 'Alert settings saved'));
    $('#alertsEnabled').addEventListener('change', async (e) => {
      const box = e.target;
      const done = await saveAlerts({ enabled: box.checked }, box.checked ? 'Alerts on' : 'Alerts off');
      if (!done) box.checked = !box.checked;
    });
    $('#alertsTest').addEventListener('click', sendTestAlert);
    $('#alertsUrl').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); $('#alertsSave').click(); } });
  }

  async function saveSetting(key, input) {
    const result = await run(() => api('/api/settings', { method: 'POST', body: { [key]: input.checked } }), 'Setting saved');
    if (result) { state.settings = result; } else { input.checked = !input.checked; }
  }

  // ---------- software updates ----------
  // Everything from the feed (version, notes, dates) is untrusted text: it only ever goes through textContent.
  const upd = { status: null, checking: false, dismissed: '', poll: null };

  function fmtWhen(epoch) {
    if (!epoch) return 'never';
    const d = new Date(epoch * 1000);
    return isNaN(d) ? 'never' : d.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' });
  }
  function fmtDate(iso) {
    const d = new Date(iso || '');
    return isNaN(d) ? '' : 'Published ' + d.toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric', timeZone: 'UTC' });
  }
  const vlabel = (v) => 'v' + String(v || '').replace(/^[vV]/, '');

  function setUpdStatus(kind, text) {
    const box = $('#updStatus');
    if (!box) return;
    box.className = 'upd-status' + (kind ? ' ' + kind : '');
    $('#updStatusText').textContent = text;
  }

  function latestUpdate() { return upd.status && upd.status.latest; }
  function updateAvailable() {
    const l = latestUpdate();
    return !!(l && l.status === 'update_available');
  }

  function renderUpdateStatusLine() {
    if (upd.checking) return;
    const l = latestUpdate();
    if (!l) { setUpdStatus('', 'Not checked yet.'); return; }
    if (l.status === 'up_to_date') setUpdStatus('ok', l.message || 'You are up to date.');
    else if (l.status === 'update_available') setUpdStatus('available', l.message || 'An update is available.');
    else if (l.status === 'no_releases') setUpdStatus('', l.message || 'No public releases published yet.');
    else setUpdStatus('error', l.message || 'The update check failed.');
  }

  function renderUpdates() {
    const s = upd.status;
    if (!s || !$('#updCheck')) return;
    $('#updVersion').textContent = 'Version ' + s.current_version;
    $('#updLastChecked').textContent = fmtWhen(s.last_update_check);
    $('#autoCheckUpdates').checked = !!s.auto_check_updates;
    if ($('#includePrereleases')) $('#includePrereleases').checked = !!s.include_prereleases;
    const feed = $('#updFeedUrl');
    if (document.activeElement !== feed) feed.value = s.update_feed_url || '';
    if (s.update_feed_url && !upd.feedShown) { $('#updFeedDetails').open = true; upd.feedShown = true; }
    $('#updCheck').disabled = upd.checking;
    $('#updCheck').textContent = upd.checking ? 'Checking\u2026' : 'Check for Updates';
    renderUpdateStatusLine();
    renderUpdateBanner();
    renderUpdateModal();
    managePoll();
  }

  function renderUpdateBanner() {
    const l = latestUpdate();
    const show = updateAvailable() && !l.skipped && l.eligible !== false && upd.dismissed !== l.latest_version;
    $('#updateBanner').hidden = !show;
    if (show) {
      const docker = upd.status && upd.status.docker_update;
      const asset = docker ? ' Docker image: ' + docker.image + '.' : (l.asset_name ? ' Download: ' + l.asset_name + '.' : '');
      $('#updateBannerText').textContent = 'Version ' + vlabel(l.latest_version) + ' is available (you have ' +
        vlabel(l.current_version) + ').' + asset;
    }
  }

  const BUSY_STATES = ['downloading', 'verifying', 'installing', 'restarting'];
  const INSTALL_LABELS = { downloading: 'Downloading\u2026', verifying: 'Verifying checksum\u2026',
    installing: 'Installing & restarting\u2026', restarting: 'Installing & restarting\u2026' };

  function copyText(text) {
    const fallback = () => {
      const area = document.createElement('textarea');
      area.value = text;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      let okCopy = false;
      try { okCopy = document.execCommand('copy'); } catch (_) { okCopy = false; }
      document.body.removeChild(area);
      toast(okCopy ? 'Copied' : 'Select the command and copy it', okCopy ? undefined : 'error');
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => toast('Copied'), fallback);
    } else {
      fallback();
    }
  }

  // Docker / Unraid: a container cannot replace its own image, so show the exact host commands with Copy buttons.
  function renderDockerUpdate(info) {
    const box = $('#updateDocker');
    if (!box) return;
    box.hidden = !info;
    const key = info ? JSON.stringify(info) : '';
    if (box.dataset.key === key) return;   // unchanged: do not rebuild (keeps text selection)
    box.dataset.key = key;
    while (box.firstChild) box.removeChild(box.firstChild);
    if (!info) return;
    const hint = document.createElement('p');
    hint.className = 'hint';
    hint.textContent = 'Docker cannot update itself from inside the container. Run one of these on the host:';
    box.appendChild(hint);
    (info.commands || []).forEach((cmd) => {
      const row = document.createElement('div');
      row.className = 'docker-command';
      const label = document.createElement('span');
      label.className = 'docker-command-label';
      label.textContent = cmd.label;
      const code = document.createElement('code');
      code.textContent = cmd.command;
      const copy = document.createElement('button');
      copy.type = 'button';
      copy.className = 'btn btn-secondary';
      copy.textContent = 'Copy';
      copy.addEventListener('click', () => copyText(cmd.command));
      row.append(label, code, copy);
      box.appendChild(row);
    });
    const image = document.createElement('p');
    image.className = 'hint';
    image.textContent = 'Image: ' + info.image;
    box.appendChild(image);
  }

  function renderUpdateModal() {
    const l = latestUpdate();
    const modal = $('#updateModal');
    if (!modal.classList.contains('open') || !l) return;
    const dl = (upd.status && upd.status.download) || { state: 'idle' };
    $('#updVersions').textContent = vlabel(l.current_version) + ' \u2192 ' + vlabel(l.latest_version);
    $('#updPublished').textContent = fmtDate(l.published_at);
    $('#updateNotes').textContent = l.release_notes || 'No release notes were provided for this version.';

    let warn = '';
    if (l.macos_compatible === false) warn = 'This release needs macOS ' + l.min_macos_version + ' or newer.';
    else if (l.eligible === false) warn = 'This release was published after your update period ended.';
    else if (dl.state === 'error' && dl.message) warn = dl.message;
    else if (!l.download_url) warn = 'This release has no installer to download here. Use View Release Page.';
    $('#updateWarn').hidden = !warn;
    $('#updateWarn').textContent = warn;

    const busy = BUSY_STATES.includes(dl.state);
    const downloading = dl.state === 'downloading';
    const selfUpdate = !!(upd.status && upd.status.self_update);
    const dockerInfo = upd.status && upd.status.docker_update;
    const done = dl.state === 'done' && dl.version === l.latest_version;
    const canDownload = !!l.download_url && l.macos_compatible !== false && l.eligible !== false;
    const prog = $('#updateProgress');
    prog.hidden = !downloading;
    if (downloading) {
      const bar = $('#updateProgressBar');
      bar.classList.toggle('indeterminate', !dl.total);
      bar.style.width = dl.total ? Math.min(100, dl.percent || 0) + '%' : '';
      const mb = (n) => (n / 1048576).toFixed(1) + ' MB';
      $('#updateProgressText').textContent = dl.total ? mb(dl.bytes || 0) + ' of ' + mb(dl.total) + ' (' + (dl.percent || 0) + '%)'
        : mb(dl.bytes || 0) + ' downloaded\u2026';
    }
    const badge = $('#updateVerified');
    badge.hidden = !done;
    if (done) {
      badge.classList.toggle('unverified', !dl.verified);
      badge.textContent = dl.verified ? '\u2713 SHA-256 verified' : 'Downloaded \u2014 no checksum published, not verified';
    }
    const installBtn = $('#updateInstall');
    installBtn.hidden = !selfUpdate || !!dockerInfo;
    installBtn.disabled = busy || !canDownload;
    installBtn.textContent = INSTALL_LABELS[dl.state] || 'Update Now';
    const dlBtn = $('#updateDownload');
    dlBtn.hidden = done || selfUpdate || !!dockerInfo;
    dlBtn.disabled = busy || !canDownload;
    dlBtn.textContent = busy ? 'Downloading\u2026' : 'Download & Verify (.dmg)';
    $('#updateOpen').hidden = !done || !!dockerInfo || (selfUpdate && !!dl.install && dl.verified);
    $('#updateSkip').disabled = busy;
    const note = $('#updateInstallNote');
    const noteText = (busy || dl.state === 'error' || (done && dl.install)) && selfUpdate ? (dl.message || '') : '';
    note.hidden = !noteText;
    note.textContent = noteText;
    renderDockerUpdate(dockerInfo);
  }

  function openUpdateModal() {
    if (!updateAvailable()) return;
    $('#updateModal').classList.add('open');
    renderUpdateModal();
  }
  function closeUpdateModal() { $('#updateModal').classList.remove('open'); }

  function managePoll() {
    const busy = !!(upd.status && upd.status.download && BUSY_STATES.includes(upd.status.download.state));
    if (busy && !upd.poll) upd.poll = setInterval(loadUpdateStatus, 700);
    if (!busy && upd.poll) { clearInterval(upd.poll); upd.poll = null; }
  }

  async function loadUpdateStatus() {
    try {
      upd.status = await api('/api/updates/status');
      const dl = upd.status.download || {};
      if (dl.state === 'restarting' && !upd.restarting) upd.restarting = { from: upd.status.current_version };
      renderUpdates();
    } catch (_) {
      // The engine going away while an update restarts it is expected; otherwise the connection banner reports it.
      if (upd.restarting) startReconnectPoll();
    }
  }

  // After "Update Now" the app quits and reopens by itself. A browser tab / reused window polls until the new
  // version answers, then reloads. (The native macOS / Windows window is simply replaced by the relaunched app.)
  function startReconnectPoll() {
    if (upd.reconnect) return;
    const note = $('#updateInstallNote');
    if (note) { note.hidden = false; note.textContent = 'Installing & restarting Browser2ONVIF\u2026 the window will reopen by itself.'; }
    let tries = 0;
    upd.reconnect = setInterval(async () => {
      tries += 1;
      try {
        const status = await api('/api/updates/status');
        if (status.current_version !== upd.restarting.from) {
          clearInterval(upd.reconnect);
          location.reload();
        }
      } catch (_) {
        if (tries >= 120) {
          clearInterval(upd.reconnect);
          if (note) note.textContent = 'Browser2ONVIF is restarting. If this window does not reopen, open the app again.';
        }
      }
    }, 1500);
  }

  async function checkUpdates(manual) {
    if (upd.checking) return;
    upd.checking = true;
    renderUpdates();
    setUpdStatus('checking', 'Checking for updates\u2026');
    try {
      const result = await api('/api/updates/check', { method: 'POST' });
      upd.checking = false;
      await loadUpdateStatus();
      if (manual) {
        if (result.status === 'update_available') openUpdateModal();
        else toast(result.message || 'Checked for updates.', result.status === 'error' ? 'error' : undefined);
      }
    } catch (err) {
      upd.checking = false;
      renderUpdates();
      setUpdStatus('error', err.message || 'The update check failed.');
      if (manual) toast(err.message || 'The update check failed.', 'error');
    }
  }

  async function saveUpdateSettings(body, okMessage) {
    const result = await run(() => api('/api/updates/settings', { method: 'POST', body }), okMessage);
    if (result) { upd.status = result; renderUpdates(); }
    return result;
  }

  async function startUpdateDownload() {
    const result = await run(() => api('/api/updates/download', { method: 'POST' }));
    await loadUpdateStatus();
    return result;
  }

  async function startUpdateInstall() {
    const result = await run(() => api('/api/updates/install', { method: 'POST' }));
    await loadUpdateStatus();
    return result;
  }

  // The native "Check for Updates\u2026" menu item calls this.
  window.triggerCheckForUpdates = function () {
    if (!token || !$('#updCheck')) return Promise.resolve();
    showView('settings');
    return checkUpdates(true);
  };


  // ---------- diagnostics & support (generated locally; nothing is sent automatically) ----------
  const diag = { issueUrl: '', fetchedAt: 0 };

  // Same authenticated request as api(), but returns the response body as a Blob (the scrubbed .zip).
  async function apiBlob(path) {
    const res = await fetch(path, { headers: { 'X-Auth-Token': token } });
    if (!res.ok) {
      let message = res.status + ' ' + res.statusText;
      try { const data = JSON.parse(await res.text()); if (data && data.error) message = data.error; } catch (_) { /* keep status */ }
      throw new Error(message);
    }
    const disposition = res.headers.get('Content-Disposition') || '';
    const match = /filename="([^"]+)"/.exec(disposition);
    return { blob: await res.blob(), filename: match ? match[1] : 'browser2onvif-diagnostics.zip' };
  }

  function setDiagStatus(text) { const n = $('#diagStatus'); if (n) n.textContent = text || ''; }

  // The native macOS window cannot save a blob, so there the app writes the zip into ~/Downloads instead.
  const nativeMacShell = () => !!(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.theme);

  async function downloadDiagnostics() {
    const button = $('#diagDownload');
    button.disabled = true;
    setDiagStatus('Preparing diagnostics\u2026');
    try {
      if (nativeMacShell()) {
        const saved = await api('/api/diagnostics/save', { method: 'POST' });
        setDiagStatus('Saved to ' + saved.path);
        toast('Diagnostics saved to Downloads');
      } else {
        const { blob, filename } = await apiBlob('/api/diagnostics/export');
        const url = URL.createObjectURL(blob);
        const link = el('a');
        link.href = url;
        link.download = filename;
        link.hidden = true;
        document.body.appendChild(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(url), 30000);
        setDiagStatus('Downloaded ' + filename + '. Look inside before sharing it.');
        toast('Diagnostics downloaded');
      }
    } catch (err) {
      setDiagStatus('');
      toast(err.message || String(err), 'error');
    } finally {
      button.disabled = false;
    }
  }

  // ---------- configuration backup & restore (export, import with preview, rolling backups) ----------
  const cfgFlow = { source: null, label: '', preview: null };

  function setCfgStatus(text) { const n = $('#cfgStatus'); if (n) n.textContent = text || ''; }

  function saveBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = el('a');
    link.href = url;
    link.download = filename;
    link.hidden = true;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 30000);
  }

  async function exportConfig() {
    const secrets = $('#cfgSecrets').checked;
    if (secrets && !confirm('The file will contain your offline-alert webhook address. Keep it private. Export it?')) return;
    const button = $('#cfgExport');
    button.disabled = true;
    try {
      if (nativeMacShell()) {
        const saved = await api('/api/config/export/save', { method: 'POST', body: { secrets } });
        setCfgStatus('Saved to ' + saved.path);
      } else {
        const { blob, filename } = await apiBlob('/api/config/export' + (secrets ? '?secrets=1' : ''));
        saveBlob(blob, filename.endsWith('.json') ? filename : 'browser2onvif-config.json');
        setCfgStatus('Downloaded ' + filename + (secrets ? ' (includes secrets).' : ' (secrets left out).'));
      }
      toast('Configuration exported');
    } catch (err) {
      toast(err.message || String(err), 'error');
    } finally {
      button.disabled = false;
    }
  }

  function cfgMode() {
    const checked = document.querySelector('input[name="cfgMode"]:checked');
    return checked ? checked.value : 'merge';
  }

  function setCfgMode(mode) {
    document.querySelectorAll('input[name="cfgMode"]').forEach((input) => { input.checked = input.value === mode; });
  }

  async function importFilePicked() {
    const input = $('#cfgFile');
    const file = input.files && input.files[0];
    input.value = '';
    if (!file) return;
    if (file.size > 2000000) { toast('That file is too large for a configuration.', 'error'); return; }
    let data;
    try {
      data = JSON.parse(await file.text());
    } catch (_) {
      toast('That file is not valid JSON.', 'error');
      return;
    }
    cfgFlow.source = { data };
    cfgFlow.label = file.name;
    setCfgMode('merge');
    $('#cfgBackupList').hidden = true;
    previewImport();
  }

  async function showBackups() {
    const list = $('#cfgBackupList');
    if (!list.hidden) { list.hidden = true; return; }
    const data = await run(() => api('/api/config/backups'));
    if (!data) return;
    const rows = (data.backups || []).map((item) => {
      const row = el('div', 'cfg-backup-row');
      const info = el('div', 'cfg-backup-info');
      info.append(el('div', '', item.created + (item.cameras === null ? ' — unreadable' : ' — ' + item.cameras + ' camera' + (item.cameras === 1 ? '' : 's'))));
      info.append(el('div', 'cfg-backup-names', (item.camera_names || []).join(', ')));
      const button = el('button', 'btn btn-secondary', 'Preview restore');
      button.type = 'button';
      button.disabled = item.cameras === null;
      button.addEventListener('click', () => {
        cfgFlow.source = { backup: item.name };
        cfgFlow.label = 'backup from ' + item.created;
        setCfgMode('replace');
        previewImport();
      });
      row.append(info, button);
      return row;
    });
    list.replaceChildren(...(rows.length ? rows : [el('div', 'setting-desc', 'No backups yet. One is kept each time you save a change.')]));
    list.hidden = false;
  }

  function cfgSection(title, items, cls) {
    if (!items.length) return null;
    const box = el('div', cls || '');
    box.append(el('h4', '', title + ' (' + items.length + ')'));
    const ul = el('ul');
    items.forEach((text) => ul.append(el('li', '', text)));
    box.append(ul);
    return box;
  }

  function cfgValue(value) {
    if (value === undefined || value === null || value === '') return '(not set)';
    if (value === true) return 'on';
    if (value === false) return 'off';
    return String(value);
  }

  function renderPreview(p) {
    $('#cfgPreviewTitle').textContent = 'Import preview: ' + cfgFlow.label + (p.exported_at ? ' (exported ' + p.exported_at + (p.app_version ? ', app ' + p.app_version : '') + ')' : '');
    const parts = [
      cfgSection('Cameras added', p.added.map((c) => c.name)),
      cfgSection('Cameras replaced', p.replaced.map((c) => c.name + ' — ' + c.changes.join(', '))),
      cfgSection('Cameras removed', p.removed.map((c) => c.name), 'cfg-warn'),
      cfgSection('Settings changed', p.settings_changed.map((s) => s.label + ': ' + cfgValue(s.old) + ' → ' + cfgValue(s.new))),
      cfgSection('Address and port conflicts', p.conflicts.map((c) => c.message), 'cfg-warn'),
      cfgSection('Skipped from the file', p.skipped.map((s) => s.name + ': ' + s.reason).concat(p.settings_skipped.map((s) => s.label + ': ' + s.reason)), 'cfg-warn'),
      cfgSection('Notes', p.warnings, 'cfg-warn'),
      cfgSection('Running cameras that restart', p.restart),
      cfgSection('Running cameras that stop', p.stop, 'cfg-warn'),
    ].filter(Boolean);
    if (p.unchanged.length) parts.push(el('div', 'setting-desc', p.unchanged.length + ' camera' + (p.unchanged.length === 1 ? ' is' : 's are') + ' already the same.'));
    if (!p.includes_secrets) parts.push(el('div', 'setting-desc', 'The file has no secrets: your saved webhook address and passwords stay as they are.'));
    const nothing = !p.added.length && !p.replaced.length && !p.removed.length && !p.settings_changed.length;
    if (nothing) parts.unshift(el('div', 'setting-desc', 'Nothing would change.'));
    $('#cfgPreviewBody').replaceChildren(...parts);
    $('#cfgApply').disabled = nothing;
    $('#cfgPreview').hidden = false;
  }

  async function previewImport() {
    if (!cfgFlow.source) return;
    const body = Object.assign({ mode: cfgMode() }, cfgFlow.source);
    const p = await run(() => api('/api/config/import/preview', { method: 'POST', body }));
    if (!p) return;
    cfgFlow.preview = p;
    renderPreview(p);
  }

  function closePreview() {
    cfgFlow.source = null;
    cfgFlow.preview = null;
    $('#cfgPreview').hidden = true;
  }

  async function applyImport() {
    const p = cfgFlow.preview;
    if (!p || !cfgFlow.source) return;
    const summary = p.added.length + ' added, ' + p.replaced.length + ' replaced, ' + p.removed.length + ' removed';
    if (!confirm('Apply this ' + (p.mode === 'replace' ? 'replace' : 'merge') + ' (' + summary + ')? Your current configuration is backed up first.')) return;
    const body = Object.assign({ mode: p.mode, fingerprint: p.fingerprint }, cfgFlow.source);
    const result = await run(() => api('/api/config/import/apply', { method: 'POST', body }), 'Configuration imported');
    if (!result) return;
    closePreview();
    $('#cfgBackupList').hidden = true;
    setCfgStatus('Imported. The previous configuration was saved as ' + (result.backup || 'nothing (there was none)') + '.');
    refresh().catch(() => {});
  }

  function bindConfigBackup() {
    if (!$('#cfgExport')) return;
    $('#cfgExport').addEventListener('click', exportConfig);
    $('#cfgImport').addEventListener('click', () => $('#cfgFile').click());
    $('#cfgFile').addEventListener('change', importFilePicked);
    $('#cfgBackups').addEventListener('click', showBackups);
    $('#cfgCancel').addEventListener('click', closePreview);
    $('#cfgApply').addEventListener('click', applyImport);
    document.querySelectorAll('input[name="cfgMode"]').forEach((input) => input.addEventListener('change', previewImport));
  }

  function openExternal(url) {
    // A real link click (not window.open) so the native macOS window hands https links to the default browser.
    const link = el('a');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    link.hidden = true;
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  async function refreshDiagnostics() {
    const info = await api('/api/diagnostics');
    diag.issueUrl = (info && info.github_issue_url) || '';
    diag.fetchedAt = Date.now();
    return diag.issueUrl;
  }

  async function reportIssue() {
    // Use the link fetched when Settings opened while it is fresh: opening it straight from the click is never popup-blocked.
    if (diag.issueUrl && Date.now() - diag.fetchedAt < 120000) {
      openExternal(diag.issueUrl);
      refreshDiagnostics().catch(() => {});
      return;
    }
    const url = await run(refreshDiagnostics);
    if (url) openExternal(url);
  }

  function wireDiagnostics() {
    bindConfigBackup();
    if (!$('#diagDownload')) return;
    $('#diagDownload').addEventListener('click', downloadDiagnostics);
    $('#diagReport').addEventListener('click', reportIssue);
    refreshDiagnostics().catch(() => {});
  }

  function wireUpdates() {
    $('#updCheck').addEventListener('click', () => checkUpdates(true));
    $('#autoCheckUpdates').addEventListener('change', async (e) => {
      const input = e.target;
      const done = await saveUpdateSettings({ auto_check_updates: input.checked }, 'Setting saved');
      if (!done) input.checked = !input.checked;
    });
    $('#includePrereleases').addEventListener('change', async (e) => {
      const input = e.target;
      const done = await saveUpdateSettings({ include_prereleases: input.checked }, input.checked ? 'Pre-releases included' : 'Only the Latest release');
      if (!done) input.checked = !input.checked;
    });
    $('#updFeedSave').addEventListener('click', () => saveUpdateSettings({ update_feed_url: $('#updFeedUrl').value.trim() }, 'Update feed saved'));
    $('#updFeedReset').addEventListener('click', async () => {
      $('#updFeedUrl').value = '';
      await saveUpdateSettings({ update_feed_url: '' }, 'Using the default update feed');
    });
    $('#updFeedUrl').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); $('#updFeedSave').click(); } });
    $('#updateBannerView').addEventListener('click', openUpdateModal);
    $('#updateBannerDismiss').addEventListener('click', () => {
      const l = latestUpdate();
      if (l) upd.dismissed = l.latest_version;
      renderUpdateBanner();
    });
    $('#updateClose').addEventListener('click', closeUpdateModal);
    $('#updateModal').addEventListener('mousedown', (e) => { if (e.target.id === 'updateModal') closeUpdateModal(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && $('#updateModal').classList.contains('open')) closeUpdateModal();
    });
    $('#updateDownload').addEventListener('click', startUpdateDownload);
    $('#updateInstall').addEventListener('click', startUpdateInstall);
    $('#updateOpen').addEventListener('click', () => run(() => api('/api/updates/open', { method: 'POST', body: { target: 'dmg' } }), 'Opening the installer'));
    $('#updatePage').addEventListener('click', () => run(() => api('/api/updates/open', { method: 'POST', body: { target: 'release_page' } })));
    $('#updateSkip').addEventListener('click', async () => {
      const l = latestUpdate();
      if (!l) return;
      const done = await saveUpdateSettings({ skipped_version: l.latest_version }, 'Skipping ' + vlabel(l.latest_version));
      if (done) closeUpdateModal();
    });
    setInterval(loadUpdateStatus, 5 * 60 * 1000);   // picks up a background check (every 12 h) on a long-running app
  }

  // ---------- build expiry (alpha / beta test builds) ----------
  // Release builds never expire. Every string shown here goes through textContent.
  const expiry = { overlayDismissed: false };
  const CHANNEL_LABEL = { release: 'Release', beta: 'Beta', alpha: 'Alpha' };
  const channelLabel = (c) => CHANNEL_LABEL[c] || CHANNEL_LABEL.release;

  function fmtExpiry(iso) {
    const d = new Date(iso || '');
    return isNaN(d) ? '' : d.toLocaleDateString(undefined, { year: 'numeric', month: 'long', day: 'numeric' });
  }
  const dayWord = (n) => n + (n === 1 ? ' day' : ' days');

  function renderBuildExpiry() {
    const b = state.buildExpiry || {};
    const channel = CHANNEL_LABEL[b.channel] ? b.channel : 'release';
    const name = channel;   // "beta" / "alpha" inside a sentence
    // Settings -> Software Updates: which build this is, and when it expires.
    const badge = $('#updBuildChannel');
    if (badge) {
      badge.textContent = channelLabel(channel);
      let line = 'Never expires';
      if (b.expires_at) {
        const when = fmtExpiry(b.expires_at);
        line = b.expired ? 'Expired ' + when : 'Expires ' + when + (typeof b.days_remaining === 'number' ? ' (' + dayWord(b.days_remaining) + ' left)' : '');
      }
      $('#updBuildExpiry').textContent = line;
    }
    // Warning (<= 7 days left) or expired banner
    const banner = $('#expiryBanner');
    const showBanner = !!(b.expired || b.warning);
    banner.hidden = !showBanner;
    banner.classList.toggle('expired', !!b.expired);
    if (showBanner) {
      $('#expiryBannerText').textContent = b.expired
        ? 'This ' + name + ' build has expired. Cameras will not start until you update. Your cameras and settings are safe.'
        : 'This ' + name + ' build expires in ' + dayWord(b.days_remaining) + ' \u2014 Check for Updates to stay current.';
    }
    // Expired: a friendly card over the dashboard until it is dismissed (the sidebar stays usable once it is)
    const overlay = $('#expiredOverlay');
    const showOverlay = !!b.expired && !expiry.overlayDismissed;
    overlay.hidden = !showOverlay;
    if (showOverlay) {
      $('#expiredTitle').textContent = 'This ' + name + ' build has expired';
      $('#expiredText').textContent = b.message || ('This ' + name + ' build has expired. Please check for updates to download a newer version.');
    }
  }

  function wireBuildExpiry() {
    const check = () => { if (window.triggerCheckForUpdates) window.triggerCheckForUpdates(); };
    $('#expiryBannerCheck').addEventListener('click', check);
    $('#expiredCheck').addEventListener('click', check);   // the update modal (z-index above the overlay) opens on top
    $('#expiredDismiss').addEventListener('click', () => {
      expiry.overlayDismissed = true;
      renderBuildExpiry();
      showView('settings');
    });
  }

  // ---------- platform wording (Windows build) ----------
  let platformApplied = false;
  function swapText(swaps) {
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      let text = node.nodeValue;
      for (const [re, to] of swaps) text = text.replace(re, to);
      if (text !== node.nodeValue) node.nodeValue = text;
    }
  }

  // Docker / headless Linux: webpage cameras only, no login item, no installer downloads.
  function applyHeadless(info) {
    platformApplied = true;
    document.documentElement.dataset.platform = info.docker ? 'docker' : 'linux';
    $$('[data-source="window"], [data-source="display"]').forEach((b) => { b.hidden = true; b.disabled = true; });
    const sw = $('#sourceSwitch');
    if (sw && !$('#dockerSourceNote')) {
      const note = document.createElement('p');
      note.id = 'dockerSourceNote';
      note.className = 'hint';
      note.textContent = (info.docker ? 'Docker mode' : 'Headless Linux') + ' captures webpages with headless Chromium. ' +
        'App Window and Display cameras need the macOS or Windows app.';
      sw.insertAdjacentElement('afterend', note);
    }
    const login = $('#openAtLogin');
    if (login) { const row = login.closest('.setting'); if (row) row.hidden = true; }
    const dl = $('#updateDownload');
    if (dl) dl.hidden = true;
    swapText([[/macOS Keychain/g, 'the 0600 secrets file in the data folder'], [/, Mac app window, or a whole display/g, ''],
              [/, a Mac app window, or a whole display/g, ''], [/Mac app window/g, 'app window'],
              [/this Mac/g, info.docker ? 'this container' : 'this host'], [/Follow macOS/g, 'Follow system']]);
    const foot = document.getElementById('settingsFootnote');
    if (foot) foot.textContent = (info.dedicated_ip_hint || '') + ' Update by pulling the newest image.';
  }

  function applyPlatform(info) {
    if (!info || platformApplied) return;
    if (info.headless) { applyHeadless(info); return; }
    if (info.os !== 'windows') return;
    platformApplied = true;
    document.documentElement.dataset.platform = 'windows';
    swapText([[/macOS Keychain/g, 'Windows Credential Manager'], [/Mac app window/g, 'app window'],
              [/this Mac/g, 'this PC'], [/Follow macOS/g, 'Follow Windows'], [/your Mac password/g, 'administrator rights']]);
    const foot = document.getElementById('settingsFootnote');
    if (foot) {
      foot.textContent = info.dedicated_ip_hint ||
        'Running as administrator: dedicated camera addresses are added with netsh. Window and Display cameras need no extra permission on Windows.';
    }
  }

  // ---------- state sync ----------
  let lastState = null;   // newest /api/state (audio availability for the camera form)
  function applyState(data, initial) {
    lastState = arguments[0] || lastState;
    if (!data) return;
    applyPlatform(data.platform);
    state.cameras = data.cameras || [];
    state.settings = data.settings || {};
    state.unifi = data.unifi || {};
    state.blueiris = data.blueiris || {};
    state.onvifCreds = data.onvif_credentials || {};
    state.buildExpiry = data.build_expiry || {};
    renderBuildExpiry();
    renderCameras();
    renderSettings();
    renderUnifi(initial);
    renderBlueIris(initial);
    renderOnvifCreds(initial);
    if ($('#view-nvrs').classList.contains('active')) loadNvrConfigs(false);
    updatePreviewMeta();
    populateCameraFilter();
    if (initial && Array.isArray(data.logs)) {
      logs.length = 0;
      data.logs.forEach((l) => logs.push(l));
      logsDirty = true;
      renderLogs();
    }
  }

  async function refresh(initial) {
    try {
      applyState(await api('/api/state'), initial === true);
      setConnection(true);
      loadAdoption();
    } catch (err) {
      setConnection(false, err.message);
    }
  }

  function setConnection(ok, why) {
    document.body.classList.toggle('disconnected', !ok);
    const banner = $('#connBanner');
    if (banner) {
      banner.hidden = ok;
      if (!ok) banner.textContent = 'Lost connection to the Browser2ONVIF engine' + (why ? ' (' + why + ')' : '') + '. Retrying\u2026';
    }
  }

  function connectEvents() {
    if (!window.EventSource) { setInterval(refresh, 2000); return; }
    const es = new EventSource('/api/events?token=' + encodeURIComponent(token));
    es.addEventListener('state', (e) => { try { applyState(JSON.parse(e.data), false); setConnection(true); } catch (_) { /* ignore */ } });
    es.addEventListener('logs_cleared', () => { logs.length = 0; renderLogs(true); });
    es.addEventListener('log', (e) => { try { addLog(JSON.parse(e.data).line); } catch (_) { /* ignore */ } });
    es.addEventListener('update', () => loadUpdateStatus());
    es.addEventListener('update_download', () => loadUpdateStatus());
    es.onerror = () => setConnection(false);
    es.onopen = () => setConnection(true);
  }

  // ---------- wiring ----------
  function wire() {
    $$('[data-view]').forEach((b) => b.addEventListener('click', () => showView(b.dataset.view)));
    ['#sidebarAdd', '#addCamera', '#emptyAdd'].forEach((sel) => { const b = $(sel); if (b) b.addEventListener('click', () => openModal(null)); });
    $('#startAll').addEventListener('click', () => run(() => api('/api/cameras/start-all', { method: 'POST' }), 'Starting all cameras'));
    $('#stopAll').addEventListener('click', () => run(() => api('/api/cameras/stop-all', { method: 'POST' }), 'Stopping all cameras'));

    $('#cameraForm').addEventListener('submit', saveModal);
    $('#camRes').addEventListener('change', syncCustomRes);
    $('#camCancel').addEventListener('click', closeModal);
    initOverlays();
    $$('[data-source]').forEach((b) => b.addEventListener('click', () => setSource(b.dataset.source)));
    $('#capRefresh').addEventListener('click', loadSources);
    $('#capGrant').addEventListener('click', grantPermission);
    $('#cameraModal').addEventListener('mousedown', (e) => { if (e.target.id === 'cameraModal') closeModal(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && $('#previewModal').classList.contains('open')) { closePreview(); return; }
      if (e.key === 'Escape' && $('#cameraModal').classList.contains('open')) closeModal();
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'n' && !$('#cameraModal').classList.contains('open')) { e.preventDefault(); openModal(null); }
    });

    $('#unifiForm').addEventListener('submit', saveUnifi);
    ['#unifiHost', '#unifiUser'].forEach((sel) => {
      $(sel).addEventListener('input', () => { unifiDirty = true; });
      $(sel).addEventListener('change', () => { unifiDirty = true; });
    });
    $('#unifiCheck').addEventListener('click', checkUnifi);
    $('#unifiAdoptAll').addEventListener('click', adoptAllUnifi);
    setInterval(() => loadAdoption(), 30000);   // Protect adoption state, on its own 30 s cadence
    $('#unifiResetPin').addEventListener('click', resetUnifiPin);

    $$('[data-nvr-tab]').forEach((b) => b.addEventListener('click', () => { setNvrTab(b.dataset.nvrTab); saveUiState({ nvr_tab: nvr.tab }); }));
    $('#biForm').addEventListener('submit', saveBlueIris);
    $('#biTest').addEventListener('click', testBlueIris);
    ['#biHost', '#biUser', '#biHttps', '#biVerify'].forEach((sel) => {
      $(sel).addEventListener('input', () => { nvr.biDirty = true; });
      $(sel).addEventListener('change', () => { nvr.biDirty = true; });
    });
    $('#biHttps').addEventListener('change', () => { $('#biVerifyWrap').hidden = !$('#biHttps').checked; });
    $('#nvrCamera').addEventListener('change', (e) => { nvr.selected = e.target.value; renderGeneric(); saveUiState({ nvr_camera: nvr.selected }); });

    $('#logSearch').addEventListener('input', () => renderLogs(true));
    $('#logFilter').addEventListener('change', () => { renderLogs(true); saveUiState({ log_filter: $('#logFilter').value }); });
    $('#autoScroll').addEventListener('change', () => { saveUiState({ auto_scroll: $('#autoScroll').checked }); if ($('#autoScroll').checked) renderLogs(true); });
    $('#updFeedDetails').addEventListener('toggle', () => saveUiState({ update_feed_open: $('#updFeedDetails').open }));
    $('#clearLogs').addEventListener('click', async () => {
      const done = await run(() => api('/api/logs/clear', { method: 'POST' }), 'Logs cleared');
      if (done) { logs.length = 0; renderLogs(true); }
    });
    $$('[data-toggle]').forEach((btn) => btn.addEventListener('click', (e) => {
      e.preventDefault();
      const input = document.getElementById(btn.dataset.toggle);
      if (!input) return;
      const show = input.type === 'password';
      input.type = show ? 'text' : 'password';
      btn.setAttribute('aria-pressed', show ? 'true' : 'false');
      const what = btn.dataset.toggle === 'unifiKey' ? 'API key' : 'password';
      btn.setAttribute('aria-label', (show ? 'Hide ' : 'Show ') + what);
      btn.title = (show ? 'Hide ' : 'Show ') + what;
      input.focus();
    }));
    $$('[data-theme-choice]').forEach((b) => b.addEventListener('click', () => {
      const mode = applyTheme(b.dataset.themeChoice);
      saveUiState({ theme: mode });
      toast('Appearance: ' + mode.charAt(0).toUpperCase() + mode.slice(1));
    }));
    $('#previewClose').addEventListener('click', closePreview);
    $('#previewModal').addEventListener('mousedown', (e) => { if (e.target.id === 'previewModal') closePreview(); });
    $('#copyLogs').addEventListener('click', () => copyText($$('#logView .log-line').map((n) => n.textContent).join('\n'), 'Logs'));

    $('#openAtLogin').addEventListener('change', (e) => saveSetting('open_at_login', e.target));
    $('#startOnOpen').addEventListener('change', (e) => saveSetting('start_on_open', e.target));
    wireUpdates();
    wireAlerts();
    wireDiagnostics();
    wireBuildExpiry();
    wireOnvifCreds();
  }

  document.addEventListener('DOMContentLoaded', async () => {
    if (!(await ensureToken())) { setConnection(false, 'no access token; reopen from the app'); return; }
    wire();
    applyTheme(readTheme(), false);
    restoreUiState(await loadUiState());
    await refresh(true);
    loadUpdateStatus();
    connectEvents();
    setInterval(refreshSnapshots, 1500);
    refreshSnapshots();
  });
})();
