'use strict';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
const $ = id => document.getElementById(id);
const known = value => value !== null && value !== undefined;

async function api(method, path, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body) opts.body = JSON.stringify(body);
    const res = await fetch('/api/' + path, opts);
    return res.json();
}

// Send something and tell the user how it went. Returns the answer, or null without one.
async function send(path, body, okAction) {
    try {
        const data = await api('POST', path, body);
        toast(data.message, data.success, data.success ? okAction : undefined);
        return data;
    } catch (e) {
        toast('gpsd Manager does not answer', false);
        return null;
    }
}

function toast(message, ok = true, action) {
    const el = document.createElement('div');
    el.className = 'toast' + (ok ? '' : ' error');
    el.append(Object.assign(document.createElement('span'), { textContent: message }));
    if (action) {
        const btn = Object.assign(document.createElement('button'), { className: 'btn btn-small', textContent: action.label });
        btn.onclick = () => { el.remove(); action.run(); };
        el.append(btn);
    }
    const box = $('toasts');
    box.append(el);
    if (box.showPopover) {  // again, so that it lies above a dialog opened meanwhile
        if (box.matches(':popover-open')) box.hidePopover();
        box.showPopover();
    }
    setTimeout(() => el.remove(), action || !ok ? 8000 : 4000);
}

function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
}

// A value can be shown in several places
function show(name, text) {
    document.querySelectorAll(`[data-v="${name}"]`).forEach(el => { el.textContent = text; });
}

function showBadge(name, color, text, title = '') {
    document.querySelectorAll(`[data-v="${name}"]`).forEach(el => {
        el.innerHTML = `<span class="badge ${color}" title="${escapeHtml(title)}">${escapeHtml(text)}</span>`;
    });
}

function fmt(val, unit = '', decimals = 6) {
    return known(val) ? Number(val).toFixed(decimals) + (unit ? ' ' + unit : '') : '--';
}

async function busy(btn, work) {
    if (btn) {
        btn.classList.add('busy');
        btn.disabled = true;
    }
    try {
        return await work();
    } finally {
        if (btn) {
            btn.classList.remove('busy');
            btn.disabled = false;
        }
    }
}

function confirmDialog(title, text, ok, danger = false) {
    const dialog = $('confirm');
    $('confirm-title').textContent = title;
    $('confirm-text').textContent = text;
    $('confirm-ok').textContent = ok;
    $('confirm-ok').classList.toggle('danger', danger);
    dialog.returnValue = 'no';
    dialog.showModal();
    return new Promise(resolve => dialog.addEventListener('close', () => resolve(dialog.returnValue === 'yes'), { once: true }));
}

function closeDialog(btn) {
    btn.closest('dialog').close();
}

async function copyText(text) {
    let ok = false;
    try {
        await navigator.clipboard.writeText(text);  // exists only over https and on localhost
        ok = true;
    } catch (e) {
        const area = Object.assign(document.createElement('textarea'), { value: text });
        document.body.append(area);
        area.select();
        ok = document.execCommand('copy');
        area.remove();
    }
    toast(ok ? 'Copied' : 'The browser does not allow copying', ok);
}

function isOpen(page) {
    return !$('page-' + page).hidden && !document.hidden;
}

// ---------------------------------------------------------------------------
// Pages, tabs, menus, theme
// ---------------------------------------------------------------------------
const PAGES = ['overview', 'satellites', 'receiver', 'position', 'time', 'gpsd'];

function openPage() {
    const wanted = location.hash.slice(1);
    const page = PAGES.includes(wanted) ? wanted : 'overview';
    PAGES.forEach(p => { $('page-' + p).hidden = p !== page; });
    document.querySelectorAll('.nav a').forEach(a => {
        if (a.hash === '#' + page) a.setAttribute('aria-current', 'page');
        else a.removeAttribute('aria-current');
    });
    closeMenus();
    window.scrollTo(0, 0);
    if (page === 'time' || page === 'overview') refreshClock();
    if (page === 'receiver') {
        refreshMCodeStatus();
        pollTerminal();
    }
    if (page === 'position') refreshAverage();
    if (page === 'gpsd') {
        refreshStatus();
        refreshLogs();
    }
}

function openTab(tab, focus = false) {
    tab.closest('[role="tablist"]').querySelectorAll('[role="tab"]').forEach(t => {
        const selected = t === tab;
        t.setAttribute('aria-selected', selected);
        t.tabIndex = selected ? 0 : -1;
        $(t.getAttribute('aria-controls')).hidden = !selected;
    });
    if (focus) tab.focus();
    if (tab.id === 'tab-raw') $('mcode-raw').scrollTop = $('mcode-raw').scrollHeight;
    if (tab.id === 'tab-terminal') {
        renderTerminal(true);
        pollTerminal();
    }
}

function closeMenus(except) {
    document.querySelectorAll('[data-menu][aria-expanded="true"]').forEach(btn => {
        if (btn === except) return;
        btn.setAttribute('aria-expanded', 'false');
        btn.nextElementSibling.hidden = true;
    });
}

function toggleMenu(btn) {
    const list = btn.nextElementSibling;
    const open = list.hidden;
    closeMenus(btn);
    list.hidden = !open;
    btn.setAttribute('aria-expanded', open);
    if (open && list.matches('[role="menu"]')) menuItems(list)[0]?.focus({ focusVisible: false });
}

function menuItems(list) {
    return [...list.querySelectorAll('[role^="menuitem"]:not(:disabled)')];
}

function setTheme(_, theme) {
    if (theme === 'auto') delete document.documentElement.dataset.theme;
    else document.documentElement.dataset.theme = theme;
    try {
        localStorage.setItem('theme', theme);
    } catch (e) { /* only for this visit then */ }
    markTheme();
}

function markTheme() {
    const theme = document.documentElement.dataset.theme || 'auto';
    document.querySelectorAll('[data-do="setTheme"]').forEach(b => b.setAttribute('aria-checked', b.dataset.arg === theme));
}

// Buttons name what they do in data-do, fields in data-change
const ACTIONS = {
    setTheme, closeDialog, copyValue, enableSatReporting, restartReceiver, openFinder, findReceivers, askReceiver, useReceiver,
    scanMCodePorts: () => scanMCodePorts(), refreshMCodeStatus: () => refreshMCodeStatus(), startMCodeConverter, stopMCodeConverter,
    addConverterToGpsd, toggleTerminalPort, clearTerminal, clearManualPosition, fillCurrent, toggleAverage, useAverage,
    checkNtp, setClock, serviceAction, refreshStatus: () => refreshStatus(), scanDevices: () => scanDevices(), applyDevices, clearDevices,
    openServer, testServer,
    refreshLogs: () => refreshLogs(), copyLog: () => copyText($('log-output').textContent),
    converterChanged: () => updateStartButton(), renderTerminal: () => renderTerminal(), saveClock, toggleOption,
};

function listen() {
    document.addEventListener('click', event => {
        const menuButton = event.target.closest('[data-menu]');
        if (menuButton) {
            toggleMenu(menuButton);
            return;
        }
        if (!event.target.closest('.popover')) closeMenus();
        const btn = event.target.closest('button[data-do]');
        if (btn) ACTIONS[btn.dataset.do](btn, btn.dataset.arg);
        const tab = event.target.closest('[role="tab"]');
        if (tab) openTab(tab);
    });
    document.addEventListener('change', event => {
        const name = event.target.dataset.change;
        if (name) ACTIONS[name](event.target);
    });
    document.addEventListener('keydown', event => {
        const open = document.querySelector('[data-menu][aria-expanded="true"]');
        if (open && event.key === 'Escape') {
            closeMenus();
            open.focus();
        } else if (open && open.nextElementSibling.matches('[role="menu"]') && ['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) {
            const items = menuItems(open.nextElementSibling);
            const at = items.indexOf(document.activeElement);
            const next = { ArrowDown: at + 1, ArrowUp: at < 0 ? -1 : at - 1, Home: 0, End: -1 }[event.key];
            items.at(next % items.length)?.focus();
            event.preventDefault();
        } else if (event.target.matches('[role="tab"]') && ['ArrowLeft', 'ArrowRight'].includes(event.key)) {
            const tabs = [...event.target.parentElement.children];
            openTab(tabs.at((tabs.indexOf(event.target) + (event.key === 'ArrowRight' ? 1 : -1)) % tabs.length), true);
        }
    });
    window.addEventListener('hashchange', openPage);
    $('terminal-form').addEventListener('submit', sendTerminal);
    $('terminal-input').addEventListener('keydown', terminalKey);
    $('manual-form').addEventListener('submit', setManualPosition);
    $('server-form').addEventListener('submit', addServer);
}

// ---------------------------------------------------------------------------
// Health
// ---------------------------------------------------------------------------
async function refreshHealth() {
    let data;
    try {
        data = await api('GET', 'health');
    } catch (e) {
        data = { status: 'error', message: 'gpsd Manager does not answer. Check that it is running.' };
    }
    const looks = {
        ok: ['green', '✓', 'Everything works', 'OK'],
        warning: ['yellow', '!', 'Works, with a note', 'Note'],
        error: ['red', '✕', 'Something is wrong', 'Problem'],
    };
    const [color, mark, title, short] = looks[data.status] || ['', '', 'Unknown', '--'];
    $('health-chip').className = 'chip ' + color;
    $('health-chip-text').textContent = short;
    $('health-mark').className = 'health-mark ' + data.status;
    $('health-mark').textContent = mark;
    $('health-title').textContent = title;
    show('health-message', data.status === 'ok' ? 'Receiver, position, time and gpsd are fine.' : data.message);

    const names = {
        converter_running: 'Converter', receiver_connected: 'Receiver', fix: 'Position',
        time_trusted: 'Date', gpsd_running: 'gpsd', gpsd_receiving: 'gpsd has position',
    };
    const html = Object.entries(names).filter(([key]) => data[key] === true || data[key] === false)
        .map(([key, name]) => `<span class="badge ${data[key] ? 'green' : 'red'}">${data[key] ? '✓' : '✕'} ${name}</span>`).join('');
    document.querySelectorAll('[data-checks]').forEach(el => { el.innerHTML = html; });
}

// ---------------------------------------------------------------------------
// Live data
// ---------------------------------------------------------------------------
let gps = null;
let lastFixLocal = null;  // performance.now() at the last fix: no clock involved
let lastUpdateLocal = 0;
let ws = null;
let wsDelay = 1000;

function connectGpsWs() {
    setConnState('connecting');
    ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws/gps`);
    ws.onopen = () => { wsDelay = 1000; };
    ws.onmessage = event => handleGpsUpdate(JSON.parse(event.data));
    ws.onclose = () => {
        setConnState('disconnected', 'gpsd Manager does not answer');
        setTimeout(connectGpsWs, wsDelay);
        wsDelay = Math.min(wsDelay * 1.5, 10000);
    };
}

function setConnState(state, detail = '') {
    const [color, label] = {
        connecting: ['', 'Connecting…'], connected: ['green', 'Live'], stale: ['yellow', 'No new data'], disconnected: ['red', 'Disconnected'],
    }[state];
    const pill = $('conn-pill');
    pill.className = 'chip ' + color;
    pill.lastElementChild.textContent = label;
    pill.title = detail || label;
}

function handleGpsUpdate(data) {
    gps = data;
    lastUpdateLocal = performance.now();
    if (known(data.fix_age_s)) lastFixLocal = performance.now() - data.fix_age_s * 1000;
    renderGpsTime(data.gps_time || {});
    $('gps-error').hidden = data.connected;
    if (!data.connected) {
        $('gps-error').textContent = data.error || 'gpsd does not answer';
        setConnState('disconnected', data.error || 'gpsd does not answer');
        showBadge('fix-badge', 'red', 'Not available');
        renderSatellites([], {}, null);
        return;
    }
    setConnState('connected');
    renderGps(data);
}

function dms(value, positive, negative) {
    const tenths = Math.round(Math.abs(value) * 36000);
    const [d, m, s] = [Math.floor(tenths / 36000), Math.floor(tenths / 600) % 60, (tenths % 600) / 10];
    return `${d}°${String(m).padStart(2, '0')}'${s.toFixed(1).padStart(4, '0')}"${value < 0 ? negative : positive}`;
}

function copyChoices() {
    if (!gps || !known(gps.lat) || !known(gps.lon)) return [];
    const choices = [['Decimal degrees', `${gps.lat.toFixed(7)}, ${gps.lon.toFixed(7)}`],
        ['Degrees, minutes, seconds', `${dms(gps.lat, 'N', 'S')} ${dms(gps.lon, 'E', 'W')}`]];
    if (gps.receiver?.mgrs) choices.push(['MGRS', gps.receiver.mgrs]);
    return choices;
}

function renderCopyMenu() {
    const menu = $('copy-menu');
    if (!menu.hidden) return;  // not under the user's finger
    menu.innerHTML = copyChoices().map(([name, text], i) =>
        `<button role="menuitem" data-do="copyValue" data-arg="${i}">${name}<small>${escapeHtml(text)}</small></button>`).join('')
        || '<button role="menuitem" disabled>No position yet</button>';
}

function copyValue(_, index) {
    copyText(copyChoices()[index][1]);
}

function fmtPair(...values) {
    return values.every(v => !known(v)) ? '--' : values.map(v => fmt(v, '', 1)).join(' / ');
}

function renderGps(data) {
    const fixes = { 'No fix': 'red', '2D fix': 'yellow', '3D fix': 'green' };
    showBadge('fix-badge', fixes[data.fix] || 'red', data.fix + (data.status ? ', ' + data.status : ''));
    show('lat', fmt(data.lat, '', 7) + (known(data.lat) ? '°' : ''));
    show('lon', fmt(data.lon, '', 7) + (known(data.lon) ? '°' : ''));
    show('source', sourceName(data.source, data.server_device));
    const remote = isServer(data.source || '');  // the commands do not travel to the other computer
    $('ublox-btn').disabled = remote;
    $('ublox-btn').title = remote ? 'Use this on the computer that the receiver is connected to' : '';
    const mgrs = data.receiver?.mgrs;
    $('mgrs-box').hidden = !mgrs;
    show('mgrs', mgrs || '--');
    renderCopyMenu();

    const estimated = known(data.epx) && known(data.epy) ? Math.max(data.epx, data.epy) : null;
    const stated = known(data.h_accuracy_m);
    show('accuracy', stated || known(estimated) ? '± ' + fmt(stated ? data.h_accuracy_m : estimated, 'm', 1) : '--');
    show('accuracy-sub', stated ? 'by the receiver' : known(estimated) ? 'estimated by gpsd' : 'not reported');
    const level = data.alt_msl ?? null;
    show('altitude', fmt(level ?? data.alt, 'm', 1));
    show('altitude-sub', known(level) ? 'above sea level' : known(data.alt) ? 'above the ellipsoid' : 'not reported');
    show('speed', known(data.speed) ? fmt(data.speed * 3.6, 'km/h', 1) : '--');
    show('speed-sub', known(data.speed) ? `${data.speed.toFixed(1)} m/s, ${(data.speed * 1.94384).toFixed(1)} kt` : 'not reported');
    const compass = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW'];
    show('heading', known(data.track) ? `${data.track.toFixed(0)}° ${compass[Math.round(data.track / 45) % 8]}` : '--');
    show('heading-sub', known(data.track) ? 'true' : 'only while moving');
    show('sats', data.satellites_used ?? '--');
    show('sats-sub', known(data.satellites_visible) && data.satellites_visible !== data.satellites_used ? `of ${data.satellites_visible} visible` : '');
    show('hdop', fmt(data.hdop, '', 2));
    show('hdop-sub', !known(data.hdop) ? 'not reported' : data.hdop < 1 ? 'excellent' : data.hdop < 2 ? 'good' : data.hdop < 5 ? 'moderate' : 'poor');

    show('alt-msl', fmt(data.alt_msl, 'm', 1));
    show('alt-hae', fmt(data.alt, 'm', 1));
    show('geoid', fmt(data.geoid_sep, 'm', 2));
    show('speed-full', known(data.speed) ? fmt(data.speed, 'm/s', 2) : '--');
    show('track', fmt(data.track, '°', 1));
    show('magtrack', fmt(data.magtrack, '°', 1));
    show('magvar', fmt(data.magvar, '°', 2));
    show('climb', fmt(data.climb, 'm/s', 2));
    show('h-accuracy', fmt(data.h_accuracy_m, 'm', 1));
    show('sats-both', `${data.satellites_used ?? '--'} / ${data.satellites_visible ?? '--'}`);
    show('hvp-dop', fmtPair(data.hdop, data.vdop, data.pdop));
    show('tg-dop', fmtPair(data.tdop, data.gdop));
    show('snr', known(data.snr_avg) ? `${data.snr_min} / ${data.snr_avg} / ${data.snr_max} dB-Hz` : '--');
    for (const [name, unit, decimals] of [['epx', 'm', 2], ['epy', 'm', 2], ['epv', 'm', 2], ['eps', 'm/s', 2], ['epd', '°', 2], ['epc', 'm/s', 2], ['ept', 's', 4]]) {
        show(name, fmt(data[name], unit, decimals));
    }
    renderSatellites(data.satellites || [], data.constellations || {}, data.satellites_used);
}

function tick() {
    const age = lastFixLocal === null ? null : Math.max(0, (performance.now() - lastFixLocal) / 1000);
    document.querySelectorAll('[data-v="fix-age"]').forEach(el => {
        el.textContent = age === null ? '' : age < 3 ? 'just now' : age < 60 ? `${Math.round(age)} s ago`
            : age < 3600 ? `${Math.round(age / 60)} min ago` : `${Math.round(age / 3600)} h ago`;
        el.className = 'fix-age' + (age > 30 ? ' very-stale' : age > 5 ? ' stale' : '');
    });
    const silent = (performance.now() - lastUpdateLocal) / 1000;
    if (ws?.readyState === WebSocket.OPEN && gps?.connected && silent > 5) {
        setConnState('stale', `Nothing new from gpsd for ${silent.toFixed(0)} s`);
    }
    if (clockData) renderClock();
}

// ---------------------------------------------------------------------------
// Satellites
// ---------------------------------------------------------------------------
const SYSTEM_COLORS = { GPS: 'blue', GLONASS: 'red', Galileo: 'yellow', BeiDou: 'green', QZSS: 'purple' };

function snrColor(ss) {
    const level = !known(ss) || ss <= 0 ? 'none' : ss >= 40 ? 'good' : ss >= 35 ? 'ok' : ss >= 30 ? 'mid' : ss >= 25 ? 'warn' : ss >= 20 ? 'low' : 'bad';
    return `var(--snr-${level})`;
}

function systemBadge(name) {
    return `<span class="badge ${SYSTEM_COLORS[name] || ''}">${escapeHtml(name || '--')}</span>`;
}

function renderSatellites(sats, systems, used) {
    $('sat-empty').hidden = sats.length > 0;
    $('sat-content').hidden = sats.length === 0;
    if (!sats.length) {
        const some = known(used) && used > 0;
        $('sat-empty-title').textContent = some ? `${used} satellites in use` : 'No satellites yet';
        $('sat-empty-text').textContent = some
            ? 'This receiver reports only how many satellites it uses, not which ones. That is normal for a custom receiver.'
            : 'Satellites appear here when the receiver reports them. For a u-blox receiver that sends none, choose u-blox tools, Report satellites.';
        return;
    }
    if (!isOpen('satellites')) return;
    $('gps-constellations').innerHTML = Object.keys(systems).sort().map(name =>
        `<tr><td>${systemBadge(name)}</td><td class="num">${Number(systems[name].used)}</td><td class="num">${Number(systems[name].visible)}</td></tr>`).join('');
    const degrees = v => known(v) ? Number(v) + '°' : '--';
    $('gps-satellites').innerHTML = sats.map(s => {
        const strength = known(s.ss) && s.ss > 0
            ? `<span class="snr"><span class="snr-track"><span class="snr-fill" style="width:${Math.max(4, Math.min(100, s.ss * 2))}%;background:${snrColor(s.ss)}"></span></span>${Number(s.ss)}</span>` : '--';
        return `<tr><td class="num">${known(s.prn) ? Number(s.prn) : '--'}</td><td>${systemBadge(s.gnss)}</td><td class="num">${degrees(s.elev)}</td>
            <td class="num">${degrees(s.az)}</td><td class="num">${strength}</td><td>${s.used ? '<span class="badge green">Yes</span>' : '<span class="badge">No</span>'}</td></tr>`;
    }).join('');
    renderSkyPlot(sats);
}

// Seen from below: the zenith in the middle, the horizon at the edge
function renderSkyPlot(sats) {
    const c = 100, outer = 88;
    const radius = elev => (90 - elev) / 90 * outer;
    let g = '';
    for (const elev of [0, 30, 60]) {
        g += `<circle class="ring" cx="${c}" cy="${c}" r="${radius(elev)}"/>`;
        if (elev) g += `<text x="${c + 8}" y="${c - radius(elev) + 5}">${elev}°</text>`;
    }
    g += `<path class="axis" d="M${c - outer} ${c}H${c + outer}M${c} ${c - outer}V${c + outer}"/>`;
    for (const [name, x, y] of [['N', c, 5], ['S', c, 195], ['E', 195, c], ['W', 5, c]]) g += `<text class="cardinal" x="${x}" y="${y}">${name}</text>`;
    for (const s of sats) {
        if (!known(s.elev) || !known(s.az)) continue;
        const angle = s.az * Math.PI / 180;
        const x = (c + radius(s.elev) * Math.sin(angle)).toFixed(1), y = (c - radius(s.elev) * Math.cos(angle)).toFixed(1);
        g += `<g><title>${escapeHtml(`${s.gnss} ${s.prn}: ${s.elev}° high, ${known(s.ss) ? s.ss + ' dB-Hz' : 'no signal'}${s.used ? '' : ', not used'}`)}</title>
            <circle class="${s.used ? '' : 'sat-unused'}" cx="${x}" cy="${y}" r="6" fill="${snrColor(s.ss)}"/><text class="sat-label" x="${x}" y="${y}">${Number(s.prn) || ''}</text></g>`;
    }
    $('sky-plot').innerHTML = g;
}

async function enableSatReporting() {
    toast('Sending…');
    await send('gps/enable-satellite-reporting');
}

async function restartReceiver(_, mode) {
    if (mode === 'cold' && !await confirmDialog('Cold restart?', 'The receiver forgets all satellite data. It needs 30 seconds or more, with a clear view of the sky, to find its position again.', 'Restart', true)) return;
    toast('Sending…');
    await send('gps/restart-receiver', { mode });
}

// ---------------------------------------------------------------------------
// Time
// ---------------------------------------------------------------------------
let clockData = null;
let clockReceived = 0;  // performance.now(): the clock of this device plays no part

const isoTime = unix => new Date(unix * 1000).toISOString();
const plainTime = iso => iso ? iso.replace('T', ' ').replace(/\.\d+/, '').replace('Z', '') : '--';

function renderGpsTime(t) {
    const note = t.source === 'computer clock' && t.utc ? ' (computer clock, not GPS)' : '';
    show('gps-time', plainTime(t.utc) + note);
    show('gps-time-local', plainTime(t.local));
    show('gps-week-source', { network: 'network time', receiver: 'the receiver', 'last known': 'last known time (may be off by whole weeks)' }[t.week_source] || '--');
}

async function refreshClock() {
    const asked = performance.now();
    try {
        clockData = await api('GET', 'clock');
        clockReceived = (asked + performance.now()) / 2;
    } catch (e) {
        clockData = null;
    }
    renderClock();
}

function fmtDifference(seconds) {
    const s = Math.abs(seconds);
    const [value, unit] = s < 120 ? [s, 's'] : s < 7200 ? [s / 60, 'min'] : s < 172800 ? [s / 3600, 'h'] : [s / 86400, 'days'];
    return `${value.toFixed(1)} ${unit} ${seconds > 0 ? 'behind' : 'ahead'}`;
}

function clockKeeper(d) {
    if (d.follows) return d.follows === 'network' ? 'the system, from the network' : 'the system, from the GPS (chrony)';
    if (d.automatic === 'off') return 'nothing';
    const usable = { ntp: known(d.ntp.unix) && !d.ntp.error, gps: Boolean(d.gps.trusted) };
    const source = d.automatic === 'ntp or gps' ? (usable.ntp ? 'ntp' : 'gps') : d.automatic;
    return `gpsd Manager, from ${source.toUpperCase()}${usable[source] ? '' : ' (not available right now)'}`;
}

function renderClock() {
    const d = clockData;
    if (!d) {
        show('clock-summary', '--');
        $('clock-note').textContent = 'gpsd Manager does not answer.';
        return;
    }
    const passed = (performance.now() - clockReceived) / 1000;
    let best = null;
    for (const name of ['system', 'ntp', 'gps']) {
        const source = name === 'system' ? { unix: d.system } : d[name];
        const iso = known(source.unix) ? isoTime(source.unix + passed) : null;
        $('clock-' + name).textContent = iso ? iso.slice(11, 19) : '--';
        $(`clock-${name}-date`).textContent = iso ? iso.slice(0, 10) : name === 'ntp' ? (source.error ? 'the server does not answer' : 'not asked yet') : 'no time from the receiver';
        if (name === 'system') continue;
        const badge = $(`clock-${name}-diff`);
        badge.hidden = !iso;
        if (!iso) continue;
        const good = Math.abs(source.minus_system_s) < 0.5;
        badge.textContent = good ? 'system agrees' : `system ${fmtDifference(source.minus_system_s)}`;
        badge.className = 'badge ' + (good ? 'green' : 'yellow');
        best ??= [name, source.minus_system_s, good];
    }
    show('clock-summary', best ? `${best[2] ? 'correct' : fmtDifference(best[1])} (by ${best[0].toUpperCase()})` : 'cannot be compared');

    show('clock-keeper', clockKeeper(d));
    const free = d.can_set && !d.follows;
    $('clock-set-btn').disabled = !free;
    $('clock-set-ntp').disabled = !free;
    $('clock-set-gps').disabled = !free || !d.gps.trusted;
    const notes = [];
    if (d.follows) notes.push(`The system already sets its clock from ${d.follows === 'network' ? 'the network' : 'the GPS'}.`);
    else if (!d.can_set) notes.push('To set the clock from here, run bash deploy/install.sh (Linux only).');
    if (d.gps.trusted === false) notes.push('The date from the GPS may be off by whole weeks.');
    if (known(d.ntp.unix) && known(d.gps.unix) && Math.abs(d.ntp.unix - d.gps.unix) > 2) notes.push('NTP and GPS disagree.');
    if (d.last_set) notes.push(`Last set from ${d.last_set.source.toUpperCase()} at ${plainTime(isoTime(d.last_set.unix))}, changed by ${d.last_set.change_s.toFixed(2)} s.`);
    if (d.error) notes.push(d.error);
    $('clock-note').textContent = notes.join(' ');
    for (const [id, value] of [['clock-automatic', d.automatic], ['clock-server', d.ntp.server]]) {
        if (document.activeElement !== $(id)) $(id).value = value;
    }
}

async function checkNtp(btn) {
    await busy(btn, () => send('clock/check'));
    refreshClock();
}

async function setClock(_, source) {
    const name = source.toUpperCase();
    const diff = clockData?.[source].minus_system_s;
    const by = known(diff) ? `It is ${Math.abs(diff) < 0.5 ? 'already correct within half a second' : fmtDifference(diff) + ' now'}. ` : '';
    if (!await confirmDialog(`Set the system clock from ${name}?`, by + 'Running programs and logs on that computer will see the time jump.', 'Set clock')) return;
    await busy($('clock-set-btn'), () => send('clock/set', { source }));
    refreshClock();
}

async function saveClock(field) {
    const body = { automatic: $('clock-automatic').value, server: $('clock-server').value.trim() };
    field.blur();
    await send('clock/config', body);
    refreshClock();
}

// ---------------------------------------------------------------------------
// gpsd: service, options, devices, log
// ---------------------------------------------------------------------------
const CONVERTER = 'tcp://127.0.0.1:2948';
let configuredDevices = [];
const isServer = path => path.startsWith('gpsd://');

function sourceName(path, device) {
    if (!path) return '--';
    if (path === CONVERTER) return converterWanted ? 'the custom receiver' : path;
    return isServer(path) ? `gpsd server ${path.slice(7)}${device ? `, there ${device}` : ''}` : path;
}

const RESTART = { label: 'Restart gpsd', run: () => serviceAction(null, 'restart') };

async function refreshStatus() {
    let data;
    try {
        data = await api('GET', 'status');
    } catch (e) {
        showBadge('service-badge', '', 'Unknown');
        return;
    }
    showBadge('service-badge', data.running ? 'green' : 'red', data.running ? 'Running' : 'Stopped');
    $('gpsd-start').hidden = data.running;
    show('st-pid', data.pid || '--');
    show('st-version', data.version || '--');
    show('st-path', data.gpsd_path || '--');
    showBadge('st-perms', data.has_permissions ? 'green' : 'yellow', data.has_permissions ? 'OK' : 'Limited');

    configuredDevices = data.configured || [];
    const active = new Set(data.devices || []);
    servers = Object.fromEntries((data.servers || []).map(s => [s.source, s]));
    for (const [source, s] of Object.entries(servers)) {
        if (s.state === 'receiving') active.add(source);
        else active.delete(source);  // gpsd still lists a server that it has lost
    }
    renderServerStates();
    const all = [...new Set([...configuredDevices, ...active])].sort();
    $('active-devices').innerHTML = all.map(d =>
        `<li><span class="path grow">${escapeHtml(d)}</span><span class="badge ${active.has(d) ? 'green' : 'red'}">${active.has(d) ? 'Active' : 'Inactive'}</span></li>`).join('')
        || '<li class="hint">None</li>';
    const errors = data.errors || [];
    $('errors-list').hidden = !errors.length;
    $('errors-list').innerHTML = errors.map(e => `<li>${escapeHtml(e)}</li>`).join('');
}

let servers = {};

function renderServerStates() {
    const texts = {
        receiving: 'receiving', connecting: 'being connected again', silent: 'answers, but has no data',
        unreachable: 'cannot be reached, tried again by itself', stopped: 'has data, but gpsd is stopped here',
    };
    document.querySelectorAll('[data-server]').forEach(el => {
        const s = servers[el.dataset.server];
        el.textContent = 'gpsd server' + (s ? `: ${texts[s.state]}${s.error ? ` (${s.error})` : ''}` : '');
    });
}

async function serviceAction(btn, action) {
    if (action === 'stop' && !await confirmDialog('Stop gpsd?', 'All programs that use gpsd get no position until you start it again.', 'Stop gpsd', true)) return;
    await busy(btn?.closest('.menu-list') ? null : btn, () => send(action));
    setTimeout(async () => {
        await refreshStatus();
        if (action === 'restart') scanDevices();
        if (isOpen('gpsd')) refreshLogs();
        refreshHealth();
    }, 1000);
}

async function loadOptions() {
    const data = await api('GET', 'options');
    $('options-list').innerHTML = Object.entries(data.options).map(([flag, info]) => `
        <label class="option"><span class="grow"><span class="path">${escapeHtml(flag)}</span><br><span class="hint">${escapeHtml(info.description)}</span></span>
            <span class="switch"><input type="checkbox" role="switch" value="${escapeHtml(flag)}" ${info.enabled ? 'checked' : ''} data-change="toggleOption"><span></span></span></label>`).join('');
}

async function toggleOption(box) {
    const data = await send('options', { flag: box.value, enabled: box.checked }, RESTART);
    if (!data?.success) box.checked = !box.checked;
}

async function scanDevices() {
    const list = $('available-devices');
    const data = await api('GET', 'devices');
    configuredDevices = data.configured || [];
    const found = data.devices || [];
    // Also what is configured but not found here: network sources, and receivers that are unplugged
    const devices = [...found, ...configuredDevices.filter(path => !found.some(d => d.path === path)).map(path => ({
        path, description: path === CONVERTER ? 'The custom receiver, through the converter' : path.startsWith('/') ? 'Not connected' : 'Network source',
    }))];
    list.innerHTML = devices.map(d => `
        <li><label><input type="checkbox" class="device-checkbox" value="${escapeHtml(d.path)}" ${configuredDevices.includes(d.path) ? 'checked' : ''}>
            <span><span class="path">${escapeHtml(d.path)}</span><br><span class="hint"${isServer(d.path) ? ` data-server="${escapeHtml(d.path)}"` : ''}>${escapeHtml(d.description || d.type)}</span></span></label></li>`).join('')
        || '<li class="hint">No receiver found on this computer</li>';
    renderServerStates();
}

async function applyDevices() {
    const devices = [...document.querySelectorAll('.device-checkbox:checked')].map(c => c.value);
    if (!devices.length && !converterWanted) {
        toast('Choose a device, or enable a custom receiver', false);
        return;
    }
    await send('devices', { devices }, RESTART);
}

function openServer() {
    $('server-result').textContent = '';
    $('server').showModal();
}

function serverSource() {
    const host = $('server-host').value.trim().replace(/^gpsd:\/\//, '');
    return `gpsd://${host.includes(':') && !host.startsWith('[') ? `[${host}]` : host}:${$('server-port').value}`;
}

async function testServer(btn) {
    if (!$('server-form').reportValidity()) return;
    $('server-result').textContent = 'Asking…';
    try {
        const data = await busy(btn, () => api('POST', 'servers/test', { source: serverSource() }));
        $('server-result').textContent = data.message + (data.devices?.length ? `. Its receivers: ${data.devices.join(', ')}` : '');
    } catch (e) {
        $('server-result').textContent = 'gpsd Manager does not answer';
    }
}

async function addServer(event) {
    event.preventDefault();
    const { configured } = await api('GET', 'devices');  // not what is ticked but not applied
    const data = await busy(event.submitter, () => send('devices', { devices: [...new Set([...configured, serverSource()])] }, RESTART));
    if (!data?.success) return;
    $('server').close();
    await scanDevices();
    refreshStatus();
}

async function clearDevices() {
    if (!await confirmDialog('Clear all devices?', 'gpsd then reads no receiver itself, and not the custom receiver either until you add it to gpsd again.', 'Clear all', true)) return;
    await send('devices', { devices: [] }, RESTART);
}

async function refreshLogs() {
    const el = $('log-output');
    try {
        el.textContent = (await api('GET', 'logs')).logs || 'The log is empty';
    } catch (e) {
        el.textContent = 'gpsd Manager does not answer';
    }
    el.scrollTop = el.scrollHeight;
}

// ---------------------------------------------------------------------------
// Custom receiver
// ---------------------------------------------------------------------------
let converterWanted = false;  // switched on by the user, whether or not it runs right now
let converterRunning = false;
let converterInUse = null;  // the settings it runs with

function converterForm() {
    return { port: $('mcode-port').value, baudrate: parseInt($('mcode-baudrate').value), parser: $('mcode-parser-type').value };
}

function updateStartButton() {
    const btn = $('mcode-start-btn');
    if (btn.classList.contains('busy')) return;
    const changed = converterInUse && Object.entries(converterForm()).some(([key, value]) => value !== converterInUse[key]);
    btn.textContent = converterRunning ? 'Apply changes' : 'Enable';
    btn.disabled = !$('mcode-port').value || (converterRunning && !changed);
}

async function scanMCodePorts() {
    const select = $('mcode-port');
    const chosen = select.value;
    const data = await api('GET', 'devices');
    const free = (data.devices || []).filter(d => !configuredDevices.includes(d.path));
    select.replaceChildren(...free.map(d => new Option(d.description ? `${d.path} (${d.description})` : d.path, d.path)));
    if (!free.length) select.add(new Option(data.devices?.length ? 'No free port, all are in use' : 'No serial port found', ''));
    if (chosen) choosePort(chosen);
    updateStartButton();
}

function choosePort(port) {  // it may be missing from the list, as when it is unplugged
    const select = $('mcode-port');
    if (![...select.options].some(o => o.value === port)) select.add(new Option(port, port));
    select.value = port;
}

async function loadMCodeConfig() {
    const data = await api('GET', 'converter/config');
    if (data.serial_port) {
        const listed = [...$('mcode-port').options].find(o => o.value === data.serial_device || o.value === data.serial_port);
        choosePort(listed ? listed.value : data.serial_port);
    }
    if (data.baudrate) $('mcode-baudrate').value = data.baudrate;
    if (data.parser_type) $('mcode-parser-type').value = data.parser_type;
    converterInUse = data.serial_port ? converterForm() : null;
    updateStartButton();
}

let detectedReceivers = [];

function openFinder() {
    $('finder').showModal();
    findReceivers();
}

async function findReceivers() {
    $('detected-receivers').innerHTML = '<li class="hint">Listening…</li>';
    const data = await busy($('detect-btn'), () => searchPorts(null));
    if (data) {
        detectedReceivers = data.receivers;
        renderReceivers(data.suggested);
    } else {
        $('detected-receivers').innerHTML = '';
    }
}

async function askReceiver(btn, index) {
    const data = await busy(btn, () => searchPorts(detectedReceivers[index].path));
    if (!data) return;
    detectedReceivers[index] = data.receivers[0];
    renderReceivers(data.suggested);
}

async function searchPorts(ask) {
    try {
        const data = await api('POST', 'receivers/detect', { ask });
        if (data.success) return data;
        toast(data.message, false);
    } catch (e) {
        toast('gpsd Manager does not answer', false);
    }
    return null;
}

function renderReceivers(suggested) {
    $('detected-receivers').innerHTML = detectedReceivers.map((r, i) => {
        let what = 'format not recognised', button = '';
        if (r.format) {
            what = `${r.label}, ${r.baudrate} baud`;
            button = `<button class="btn btn-small${r.path === suggested ? ' btn-primary' : ''}" data-do="useReceiver" data-arg="${i}">Choose</button>`;
        } else if (r.in_use) {
            what = `in use by ${r.in_use}`;
        } else if (r.error) {
            what = r.error;
        } else if (r.silent) {
            what = 'sends nothing';
            button = `<button class="btn btn-small" data-do="askReceiver" data-arg="${i}" title="Sends 'mcode atak enable'. Only for a receiver: other devices may react to it.">Ask for MCODE</button>`;
        }
        return `<li><span class="grow"><span class="path">${escapeHtml(r.path)}</span><br><span class="hint">${escapeHtml([r.description, what].filter(Boolean).join(' · '))}</span></span>${button}</li>`;
    }).join('') || '<li class="hint">No serial ports found. Plug the receiver in and search again.</li>';
}

function useReceiver(btn, index) {
    const r = detectedReceivers[index];
    closeDialog(btn);
    if (r.use === 'converter') {
        choosePort(r.path);
        $('mcode-baudrate').value = r.baudrate;
        $('mcode-parser-type').value = r.format;
        updateStartButton();
        toast(`Filled in. Click ${converterRunning ? 'Apply changes' : 'Enable'} to use it.`);
    } else {
        const box = [...document.querySelectorAll('.device-checkbox')].find(c => c.value === r.path);
        if (box) box.checked = true;
        location.hash = 'gpsd';
        toast('gpsd reads this receiver itself. It is ticked here: click Apply selection.');
    }
}

const VALUE_GROUPS = {
    Position: {
        lat: ['Latitude', v => `${Math.abs(v).toFixed(6)}° ${v < 0 ? 'S' : 'N'}`], lon: ['Longitude', v => `${Math.abs(v).toFixed(6)}° ${v < 0 ? 'W' : 'E'}`],
        mgrs: ['MGRS', v => v], alt: ['Altitude above sea level', v => fmt(v, 'm', 2)], alt_hae: ['Altitude above ellipsoid', v => fmt(v, 'm', 2)],
        geoid_sep: ['Geoid separation', v => fmt(v, 'm', 2)], course: ['Course', v => fmt(v, '°', 1)],
    },
    Quality: {
        has_fix: ['Position', v => v ? 'yes' : 'no'], fix_quality: ['Fix', v => ({ 0: 'none', 1: 'GPS', 2: 'GPS with corrections' }[v] || `${v} (unknown)`)],
        h_accuracy_m: ['Horizontal accuracy', v => fmt(v, 'm', 2)], hdop: ['HDOP', v => fmt(v, '', 2)], satellites_used: ['Satellites used', v => v],
    },
    Time: { week: ['GPS week (as received)', v => v], tow: ['Second of the week', v => v] },
};

function renderValues(debug) {
    const parsed = debug?.parsed_fields;
    const group = (title, rows) => rows.length ? `<div><h3>${title}</h3><dl class="rows">${rows.map(([name, value]) =>
        `<div class="row"><dt>${escapeHtml(name)}</dt><dd>${escapeHtml(value)}</dd></div>`).join('')}</dl></div>` : '';
    let html = '';
    if (parsed) {
        for (const [title, fields] of Object.entries(VALUE_GROUPS)) {
            html += group(title, Object.entries(fields).filter(([key]) => known(parsed[key])).map(([key, [name, format]]) => [name, format(parsed[key])]));
        }
        html += group('Meaning not confirmed', Object.entries(parsed.raw_fields || {}));
    }
    $('mcode-values').innerHTML = html || '<p class="hint">Values appear here when the receiver is enabled and sends data.</p>';
}

async function refreshMCodeStatus() {
    let data;
    try {
        data = await api('GET', 'converter/status');
    } catch (e) {
        showBadge('receiver-badge', '', 'Unknown');
        return;
    }
    converterWanted = Boolean(data.wanted);
    converterRunning = data.running && data.mode === 'serial';
    const labels = {
        receiving: ['green', 'Receiving'], manual: ['blue', 'Fixed position in use'], waiting: ['yellow', 'Waiting for the receiver'],
        starting: ['yellow', 'Starting'], unrecognised: ['yellow', 'Data not recognised'],
    };
    const [color, label] = data.running ? labels[data.state] || ['', data.state] : converterWanted ? ['yellow', 'Restarting'] : ['', 'Off'];
    showBadge('receiver-badge', color, label, data.detail || '');
    $('mcode-stop-btn').disabled = !converterWanted;
    $('clear-devices-btn').hidden = !data.running;
    updateStartButton();

    const linux = data.platform === 'Linux';
    $('mcode-add-btn').hidden = !(linux && data.running && !data.device_in_config);
    $('mcode-gpsd-note').textContent = !data.running ? '' : !linux ? 'Offered on TCP port 2948'
        : data.device_in_config ? 'gpsd reads from it' : 'gpsd does not read from it yet';
    const problems = [...(data.running && data.state !== 'manual' && data.detail ? [data.detail] : []), ...(data.running ? [] : data.errors || []), data.save_error].filter(Boolean);
    $('mcode-errors').hidden = !problems.length;
    $('mcode-errors').innerHTML = problems.map(e => `<li>${escapeHtml(e)}</li>`).join('');

    renderValues(data.debug);
    const raw = $('mcode-raw');
    const atEnd = raw.scrollHeight - raw.scrollTop - raw.clientHeight < 20;
    raw.textContent = data.mode === 'manual' ? 'A fixed position is in use' : (data.debug?.serial_data_buffer || []).join('\n') || 'Nothing received';
    if (atEnd) raw.scrollTop = raw.scrollHeight;
    $('mcode-nmea').textContent = data.debug ? `${data.debug.nmea_gga}\n${data.debug.nmea_rmc}` : 'Nothing sent';
}

async function startMCodeConverter(btn) {
    const form = converterForm();
    await busy(btn, async () => {
        try {
            await api('POST', 'converter/config', { parser_type: form.parser });
        } catch (e) { /* told by the next one */ }
        return send('converter/start', { port: form.port, baudrate: form.baudrate });
    });
    converterInUse = form;
    await refreshMCodeStatus();
    loadManualPosition();
    refreshHealth();
}

async function stopMCodeConverter(btn) {
    await busy(btn, () => send('converter/stop'));
    await refreshMCodeStatus();
    loadManualPosition();
    refreshHealth();
}

async function addConverterToGpsd(btn) {
    await busy(btn, () => send('converter/add-to-gpsd'));
    refreshMCodeStatus();
    setTimeout(async () => {
        await refreshStatus();
        scanDevices();
    }, 2000);
}

// ---------------------------------------------------------------------------
// Terminal
// ---------------------------------------------------------------------------
const TERMINAL_MAX = 1000;
// What receivers send every second by themselves: MCODE, GPS Print and NMEA
const POSITION_MESSAGE = /\$MCODE(SETTINGS)?\d+\/\d+,|\[GPS TIME\]|ZED Alt:|^\$G[A-Z]{4},/;
let terminalEntries = [];
let terminalLast = 0;
let terminalVia = null;
let terminalPolling = false;
let terminalPollAgain = false;
const terminalHistory = [];
let terminalHistoryAt = 0;

async function pollTerminal() {
    if (!isOpen('receiver') || $('panel-terminal').hidden) return;
    if (terminalPolling) {
        terminalPollAgain = true;
        return;
    }
    terminalPolling = true;
    try {
        const data = await api('GET', 'terminal?after=' + terminalLast);
        if (data.last < terminalLast) terminalEntries = [];  // gpsd Manager was restarted
        terminalLast = data.last;
        renderTerminalState(data);
        if (data.entries.length) {
            terminalEntries = terminalEntries.concat(data.entries).slice(-TERMINAL_MAX);
            renderTerminal();
        }
    } catch (e) {
        renderTerminalState({ via: null, ready: false, offline: true });
    } finally {
        terminalPolling = false;
    }
    if (terminalPollAgain) {
        terminalPollAgain = false;
        pollTerminal();
    }
}

function renderTerminalState(data) {
    terminalVia = data.via;
    const state = $('terminal-state');
    state.className = 'badge ' + (data.ready ? 'green' : data.via ? 'yellow' : '');
    state.textContent = data.ready ? 'Connected' : data.via ? 'Receiver not connected' : 'Not connected';
    let hint = 'Connect opens the serial port chosen above, at its baud rate.';
    if (data.offline) {
        hint = 'gpsd Manager does not answer.';
    } else if (data.via === 'converter') {
        hint = data.detail || 'Through the converter. If the position messages stop for 10 seconds, it switches them on again. To prevent that, click Disable first.';
    } else if (data.via === 'port') {
        hint = `${data.port}, ${data.baudrate} baud`;
    }
    $('terminal-hint').textContent = hint;
    $('terminal-connect-btn').hidden = data.via === 'converter';
    $('terminal-connect-btn').textContent = data.via === 'port' ? 'Disconnect' : 'Connect';
    $('terminal-send-btn').disabled = !data.ready;
}

function renderTerminal(toEnd = false) {
    const el = $('terminal-output');
    const atEnd = toEnd || el.scrollHeight - el.scrollTop - el.clientHeight < 20;
    const hide = $('terminal-hide').checked;
    const shown = terminalEntries.filter(e => !(hide && e.kind === 'received' && POSITION_MESSAGE.test(e.text)));
    el.replaceChildren(...shown.map(e => {
        const line = document.createElement('div');
        line.className = 'terminal-' + e.kind;
        const time = new Date(e.time * 1000).toLocaleTimeString([], { hour12: false });
        line.textContent = `${time} ${{ sent: '>', received: ' ', info: '#' }[e.kind]} ${e.text}`;
        return line;
    }));
    const hidden = terminalEntries.length - shown.length;
    $('terminal-hidden').textContent = hidden ? `(${hidden} hidden)` : '';
    if (atEnd) el.scrollTop = el.scrollHeight;
}

function clearTerminal() {
    terminalEntries = [];
    renderTerminal();
}

async function toggleTerminalPort(btn) {
    await busy(btn, async () => {
        const { port, baudrate } = converterForm();
        const data = terminalVia === 'port' ? await api('POST', 'terminal/disconnect') : await api('POST', 'terminal/connect', { port, baudrate });
        if (!data.success) toast(data.message, false);
    }).catch(() => toast('gpsd Manager does not answer', false));
    pollTerminal();
}

async function sendTerminal(event) {
    event.preventDefault();
    if ($('terminal-send-btn').disabled) return;
    const input = $('terminal-input');
    const text = input.value;
    try {
        const data = await api('POST', 'terminal/send', { text, line_end: $('terminal-line-end').value });
        if (!data.success) {
            toast(data.message, false);
            return;
        }
    } catch (e) {
        toast('Not sent, gpsd Manager does not answer', false);
        return;
    }
    if (text && terminalHistory.at(-1) !== text) terminalHistory.push(text);
    terminalHistoryAt = terminalHistory.length;
    if (input.value === text) input.value = '';
    pollTerminal();
}

function terminalKey(event) {
    const step = { ArrowUp: -1, ArrowDown: 1 }[event.key];
    if (!step) return;
    event.preventDefault();
    terminalHistoryAt = Math.max(0, Math.min(terminalHistory.length, terminalHistoryAt + step));
    event.target.value = terminalHistory[terminalHistoryAt] || '';
}

// ---------------------------------------------------------------------------
// Fixed position
// ---------------------------------------------------------------------------
let average = null;

function fillPosition(lat, lon, alt) {
    $('manual-lat').value = lat;
    $('manual-lon').value = lon;
    $('manual-alt').value = known(alt) ? alt : '';
}

async function setManualPosition(event) {
    event.preventDefault();
    const [lat, lon, alt] = ['lat', 'lon', 'alt'].map(k => parseFloat($('manual-' + k).value));
    await busy(event.submitter, () => send('gps/manual-position', { position: { lat, lon, alt, speed_ms: 0 } }));
    await loadManualPosition();
    refreshMCodeStatus();
    refreshHealth();
}

async function clearManualPosition(btn) {
    const data = await busy(btn, () => send('gps/manual-position', { position: null }));
    if (data && !data.position) $('manual-form').reset();
    await loadManualPosition();
    refreshMCodeStatus();
    refreshHealth();
}

async function loadManualPosition() {
    const { position, active } = await api('GET', 'gps/manual-position');
    $('manual-badge').className = 'badge ' + (active ? 'blue' : '');
    $('manual-badge').textContent = active ? 'In use' : position ? 'Saved, not in use' : 'Not in use';
    $('manual-clear').disabled = !position;
    if (position) fillPosition(position.lat, position.lon, position.alt);
}

function fillCurrent() {
    if (!gps || !known(gps.lat)) {
        toast('There is no position yet', false);
        return;
    }
    const level = gps.receiver?.alt ?? gps.alt_msl;
    fillPosition(gps.lat, gps.lon, known(level) ? level.toFixed(1) : null);
}

async function toggleAverage(btn) {
    const minutes = average?.running ? 0 : Number($('average-minutes').value);
    await busy(btn, () => send('gps/average', { minutes }));
    refreshAverage();
}

async function refreshAverage() {
    try {
        average = await api('GET', 'gps/average');
    } catch (e) {
        return;
    }
    const { running, result, count, elapsed_s: elapsed, duration_s: duration } = average;
    $('average-btn').textContent = running ? 'Stop' : 'Start averaging';
    $('average-minutes').disabled = running;
    $('average-use-btn').hidden = !result || running;
    $('average-progress').hidden = !running;
    $('average-progress').value = duration ? elapsed / duration : 0;
    let text = '';
    if (running) text = `${Math.floor(elapsed / 60)} of ${Math.round(duration / 60)} min, ${count} positions. `;
    else if (duration && !result) text = 'No position was received while averaging.';
    if (result) {
        text += `${result.lat.toFixed(7)}, ${result.lon.toFixed(7)}, ${fmt(result.alt, 'm', 1)}; 95 % within ${result.spread_m.toFixed(1)} m (${count} positions).`;
        if (result.moved) text += ' The receiver seems to have been moved: do not use this.';
    }
    $('average-status').textContent = text;
}

function useAverage() {
    const { lat, lon, alt } = average.result;
    fillPosition(lat, lon, alt);
    toast('Filled in. Click Use this position to apply it.');
}

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------
function every(seconds, work, page) {
    setInterval(() => { if (!document.hidden && (!page || isOpen(page))) work(); }, seconds * 1000);
}

async function init() {
    listen();
    markTheme();
    renderCopyMenu();
    renderSatellites([], {}, null);
    openTab($('tab-values'));
    openPage();
    connectGpsWs();
    refreshHealth();
    refreshMCodeStatus();
    every(1, tick);
    every(1, pollTerminal, 'receiver');
    every(5, refreshHealth);
    every(5, refreshClock);
    every(15, refreshStatus);
    every(2, refreshMCodeStatus, 'receiver');
    every(15, refreshMCodeStatus);
    every(2, () => { if (average?.running) refreshAverage(); }, 'position');
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) return;
        refreshHealth();
        refreshClock();
        refreshMCodeStatus();
    });

    const startup = await api('GET', 'startup');
    configuredDevices = startup.configured_devices || [];
    if (startup.issues?.length) {
        const banner = $('startup-banner');
        banner.textContent = startup.issues.join(' ');
        banner.classList.toggle('error', !startup.installed);
        banner.hidden = false;
    }
    refreshStatus();
    loadOptions();
    scanDevices();
    loadManualPosition();
    refreshAverage();
    await scanMCodePorts();
    loadMCodeConfig();
}
init();
