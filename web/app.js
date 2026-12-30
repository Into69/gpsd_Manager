// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
async function api(method, path, body) {
    const opts = { method, headers: { 'Content-Type': 'application/json' } };
    if (body) opts.body = JSON.stringify(body);
    const res = await fetch('/api/' + path, opts);
    return res.json();
}

function toast(msg, type = 'success') {
    const el = document.createElement('div');
    el.className = 'toast toast-' + type;
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(() => el.remove(), 3500);
}

function fmt(val, unit, decimals = 6) {
    if (val === null || val === undefined) return '--';
    return Number(val).toFixed(decimals) + (unit ? ' ' + unit : '');
}

function fmtSpeed(mps) {
    if (mps === null || mps === undefined) return '--';
    const kmh = mps * 3.6;
    const kt = mps * 1.94384;
    return `${mps.toFixed(2)} m/s (${kmh.toFixed(1)} km/h, ${kt.toFixed(1)} kt)`;
}

function fmtDopPair(a, b) {
    if ((a === null || a === undefined) && (b === null || b === undefined)) return '--';
    return `${fmt(a, '', 1)} / ${fmt(b, '', 1)}`;
}

function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
}

function setText(id, val) {
    const el = document.getElementById(id);
    if (el) el.textContent = val;
}

function snrColor(ss) {
    if (ss === null || ss === undefined || ss <= 0) return 'var(--snr-none)';
    if (ss >= 40) return 'var(--snr-good)';
    if (ss >= 35) return 'var(--snr-ok)';
    if (ss >= 30) return 'var(--snr-mid)';
    if (ss >= 25) return 'var(--snr-warn)';
    if (ss >= 20) return 'var(--snr-low)';
    return 'var(--snr-bad)';
}

// Serial data buffer (max 1000 lines)
const serialDataBuffer = [];
const MAX_SERIAL_LINES = 1000;

function addSerialData(data) {
    if (!data) return;
    const lines = data.split('\n').filter(l => l.trim());
    serialDataBuffer.push(...lines);
    if (serialDataBuffer.length > MAX_SERIAL_LINES) {
        serialDataBuffer.splice(0, serialDataBuffer.length - MAX_SERIAL_LINES);
    }
    updateSerialDisplay();
}

function updateSerialDisplay() {
    const textarea = document.getElementById('mcode-serial-data');
    if (textarea) {
        textarea.value = serialDataBuffer.join('\n');
        textarea.scrollTop = textarea.scrollHeight;
    }
}

// ---------------------------------------------------------------------------
// Startup
// ---------------------------------------------------------------------------
async function checkStartup() {
    const data = await api('GET', 'startup');
    const banner = document.getElementById('startup-banner');
    if (data.issues && data.issues.length > 0) {
        banner.style.display = 'block';
        banner.textContent = data.issues.join(' | ');
        if (!data.installed) banner.classList.add('error');
    }
}

// ---------------------------------------------------------------------------
// Service status
// ---------------------------------------------------------------------------
async function refreshStatus() {
    const data = await api('GET', 'status');

    document.getElementById('st-state').innerHTML = data.running
        ? '<span class="badge badge-green">Running</span>'
        : '<span class="badge badge-red">Stopped</span>';
    setText('st-pid', data.pid || '--');
    setText('st-version', data.version || '--');
    setText('st-path', data.gpsd_path || '--');
    setText('st-devices',
        data.devices && data.devices.length ? data.devices.join(', ') : 'None');
    document.getElementById('st-perms').innerHTML = data.has_permissions
        ? '<span class="badge badge-green">OK</span>'
        : '<span class="badge badge-yellow">Limited</span>';

    document.getElementById('header-service').innerHTML = data.running
        ? '<span class="badge badge-green">Running</span>'
        : '<span class="badge badge-red">Stopped</span>';

    const activeEl = document.getElementById('active-devices');
    const activeSet = new Set(data.devices || []);
    const allDevices = [...new Set([...configuredDevices, ...activeSet])].sort();
    if (allDevices.length) {
        activeEl.innerHTML = allDevices.map(d => {
            const active = activeSet.has(d);
            const badge = active
                ? '<span class="badge badge-green">active</span>'
                : '<span class="badge badge-red">inactive</span>';
            return `<li class="device-item"><span class="device-path">${d}</span> ${badge}</li>`;
        }).join('');
    } else {
        activeEl.innerHTML = '<li class="empty-state">No devices</li>';
    }

    const errCard = document.getElementById('errors-card');
    const errList = document.getElementById('errors-list');
    if (data.errors && data.errors.length) {
        errCard.style.display = 'block';
        errList.innerHTML = data.errors.map(e => `<li>${e}</li>`).join('');
    } else {
        errCard.style.display = 'none';
    }

    // Also update devices list
    try {
        const devData = await api('POST', 'devices/rescan');
        configuredDevices = devData.active || [];
    } catch (e) {
        // Silently ignore if rescan fails
    }
}

async function serviceAction(action) {
    const data = await api('POST', action);
    toast(data.message, data.success ? 'success' : 'error');
    setTimeout(() => {
        refreshStatus();
        if (action === 'restart') {
            loadOptions();
            configuredDevices = [];
            scanDevices();
        }
    }, 1000);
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
    const look = { ok: ['badge-green', 'OK'], warning: ['badge-yellow', 'Note'], error: ['badge-red', 'Problem'] };
    const [cls, label] = look[data.status] || ['badge-gray', '--'];
    const badge = document.getElementById('health-badge');
    badge.className = 'badge ' + cls;
    badge.textContent = label;
    setText('health-message', data.message);

    const names = {
        converter_running: 'Converter', receiver_connected: 'Receiver', fix: 'Position',
        time_trusted: 'Time', gpsd_running: 'gpsd', gpsd_receiving: 'gpsd has position',
    };
    document.getElementById('health-checks').innerHTML = Object.entries(names)
        .filter(([key]) => data[key] === true || data[key] === false)
        .map(([key, name]) => `<span class="badge ${data[key] ? 'badge-green' : 'badge-red'}">${data[key] ? '✓' : '✗'} ${name}</span>`)
        .join('');
}

// ---------------------------------------------------------------------------
// Clocks
// ---------------------------------------------------------------------------
let clockData = null;
let clockReceived = 0;  // performance.now(): this computer's own clock plays no part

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
    return s < 0.5 ? 'agrees with system' : `system ${value.toFixed(1)} ${unit} ${seconds > 0 ? 'behind' : 'ahead'}`;
}

function renderClock() {
    const d = clockData;
    const passed = (performance.now() - clockReceived) / 1000;
    const show = unix => new Date((unix + passed) * 1000).toISOString().slice(0, 19).replace('T', ' ');
    setText('clock-system', d ? show(d.system) : '--');
    for (const name of ['ntp', 'gps']) {
        const source = d ? d[name] : {};
        const known = (source.unix ?? null) !== null;
        setText('clock-' + name, known ? show(source.unix) : name === 'ntp' && source.error ? 'server does not answer' : '--');
        const badge = document.getElementById(`clock-${name}-diff`);
        badge.style.display = known ? '' : 'none';
        if (known) {
            badge.textContent = fmtDifference(source.minus_system_s);
            badge.className = 'badge ' + (Math.abs(source.minus_system_s) < 0.5 ? 'badge-green' : 'badge-yellow');
        }
    }
    if (!d) {
        setText('clock-note', 'gpsd Manager does not answer.');
        return;
    }
    const free = d.can_set && !d.follows;
    document.getElementById('clock-set-ntp').disabled = !free;
    document.getElementById('clock-set-gps').disabled = !free || !d.gps.trusted;
    const notes = [];
    if (d.follows) notes.push(`The system already sets its clock from ${d.follows === 'network' ? 'the network' : 'the GPS'}.`);
    else if (!d.can_set) notes.push('To set the clock from here, run bash deploy/install.sh (Linux only).');
    if (d.gps.trusted === false) notes.push('The date from the GPS may be off by whole weeks.');
    if (d.ntp.unix !== null && d.gps.unix !== null && Math.abs(d.ntp.unix - d.gps.unix) > 2) notes.push('NTP and GPS disagree.');
    if (d.last_set) notes.push(`Last set from ${d.last_set.source.toUpperCase()} at ${new Date(d.last_set.unix * 1000).toISOString().slice(0, 19).replace('T', ' ')}, changed by ${d.last_set.change_s.toFixed(2)} s.`);
    if (d.error) notes.push(d.error);
    setText('clock-note', notes.join(' '));
    for (const [id, value] of [['clock-automatic', d.automatic], ['clock-server', d.ntp.server]]) {
        const el = document.getElementById(id);
        if (document.activeElement !== el) el.value = value;
    }
}

async function clockAction(btn, action, body) {
    btn.disabled = true;
    try {
        const data = await api('POST', 'clock/' + action, body);
        toast(data.message, data.success ? 'success' : 'error');
    } catch (e) {
        toast('gpsd Manager does not answer', 'error');
    } finally {
        btn.disabled = false;
    }
    refreshClock();
}

async function saveClock() {
    const automatic = document.getElementById('clock-automatic'), server = document.getElementById('clock-server');
    const body = { automatic: automatic.value, server: server.value.trim() };
    automatic.blur();
    try {
        const data = await api('POST', 'clock/config', body);
        toast(data.message, data.success ? 'success' : 'error');
    } catch (e) {
        toast('gpsd Manager does not answer', 'error');
    }
    refreshClock();
}

// ---------------------------------------------------------------------------
// Options
// ---------------------------------------------------------------------------
async function loadOptions() {
    const data = await api('GET', 'options');
    const container = document.getElementById('options-list');
    container.innerHTML = '';
    for (const [flag, info] of Object.entries(data.options)) {
        const row = document.createElement('div');
        row.className = 'option-row';
        row.innerHTML = `
            <div class="option-info">
                <div class="option-flag">${flag}</div>
                <div class="option-desc">${info.description}</div>
            </div>
            <label class="toggle">
                <input type="checkbox" ${info.enabled ? 'checked' : ''}
                       onchange="toggleOption('${flag}', this.checked)">
                <span class="slider"></span>
            </label>
        `;
        container.appendChild(row);
    }
}

async function toggleOption(flag, enabled) {
    const data = await api('POST', 'options', { flag, enabled });
    toast(data.message, data.success ? 'success' : 'error');
}

async function saveOptions() {
    const data = await api('POST', 'options/save');
    toast(data.message, data.success ? 'success' : 'error');
}

// ---------------------------------------------------------------------------
// Devices
// ---------------------------------------------------------------------------
let configuredDevices = [];

async function scanDevices() {
    const el = document.getElementById('available-devices');
    el.innerHTML = '<li class="empty-state"><span class="spinner"></span>Scanning...</li>';

    if (configuredDevices.length === 0) {
        const startup = await api('GET', 'startup');
        configuredDevices = startup.configured_devices || [];
    }

    const data = await api('GET', 'devices');
    if (!data.devices || data.devices.length === 0) {
        el.innerHTML = '<li class="empty-state">No GPS devices found</li>';
        return;
    }
    el.innerHTML = data.devices.map(d => `
        <li class="device-item">
            <input type="checkbox" value="${d.path}" class="device-checkbox"
                   ${configuredDevices.includes(d.path) ? 'checked' : ''}>
            <div>
                <span class="device-path">${d.path}</span>
                ${d.description ? `<div class="device-desc">${d.description}</div>` : ''}
                <div class="device-desc">${d.type}</div>
            </div>
        </li>
    `).join('');
}

async function applyDevices() {
    const checked = [...document.querySelectorAll('.device-checkbox:checked')].map(c => c.value);

    // Allow empty selection only if custom GPS is enabled
    const isMCodeEnabled = converterWanted;

    if (checked.length === 0 && !isMCodeEnabled) {
        toast('No devices selected. Enable custom GPS to use no devices.', 'error');
        return;
    }
    const data = await api('POST', 'devices', { devices: checked });
    toast(data.message, data.success ? 'success' : 'error');
}

async function clearDevices() {
    if (!confirm('Clear all GPS devices? (only if using custom GPS receiver)')) {
        return;
    }
    const data = await api('POST', 'devices', { devices: [] });
    toast(data.message, data.success ? 'success' : 'error');
}

async function enableSatReporting(btn) {
    btn.disabled = true;
    const original = btn.textContent;
    btn.innerHTML = '<span class="spinner"></span>Enabling...';
    try {
        const data = await api('POST', 'gps/enable-satellite-reporting');
        toast(data.message, data.success ? 'success' : 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
}

async function restartReceiver(btn, mode) {
    if (mode === 'cold' && !confirm('Cold restart will wipe all assistance data. Re-acquiring a fix will take 30+ seconds. Continue?')) {
        return;
    }
    btn.disabled = true;
    const original = btn.textContent;
    btn.innerHTML = '<span class="spinner"></span>Sending...';
    try {
        const data = await api('POST', 'gps/restart-receiver', { mode });
        toast(data.message, data.success ? 'success' : 'error');
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
}

// ---------------------------------------------------------------------------
// GPS info via WebSocket
// ---------------------------------------------------------------------------
let lastGpsData = null;
let lastFixLocal = null;  // local performance.now() at the last fix: no clock involved
let lastUpdateLocal = 0;  // local performance.now() when we got the last message
let ws = null;
let wsReconnectDelay = 1000;

function connectGpsWs() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const url = `${proto}//${location.host}/ws/gps`;
    setConnState('connecting');
    try {
        ws = new WebSocket(url);
    } catch (e) {
        setConnState('disconnected', e.message);
        scheduleReconnect();
        return;
    }

    ws.onopen = () => {
        wsReconnectDelay = 1000;
    };
    ws.onmessage = (event) => {
        try {
            const data = JSON.parse(event.data);
            handleGpsUpdate(data);
        } catch (e) { /* ignore parse errors */ }
    };
    ws.onerror = () => { /* handled in onclose */ };
    ws.onclose = () => {
        setConnState('disconnected');
        scheduleReconnect();
    };
}

function scheduleReconnect() {
    setTimeout(connectGpsWs, wsReconnectDelay);
    wsReconnectDelay = Math.min(wsReconnectDelay * 1.5, 10000);
}

function setConnState(state, detail) {
    const pill = document.getElementById('conn-pill');
    if (!pill) return;
    pill.className = `conn-pill ${state}`;
    let label = 'Disconnected';
    if (state === 'connecting') label = 'Connecting…';
    else if (state === 'connected') label = 'Live';
    else if (state === 'stale') label = 'Stale';
    else if (state === 'disconnected') label = 'Disconnected';
    pill.innerHTML = `<span class="dot"></span>${label}`;
    if (detail) pill.title = detail; else pill.removeAttribute('title');
}

function handleGpsUpdate(data) {
    lastGpsData = data;
    lastUpdateLocal = performance.now();

    renderGpsTime(data.gps_time || {});
    setText('gps-h-accuracy', fmt(data.h_accuracy_m, 'm', 1));
    if (data.fix_age_s !== null && data.fix_age_s !== undefined) {
        lastFixLocal = performance.now() - data.fix_age_s * 1000;
    }

    if (!data.connected) {
        setConnState('disconnected', data.error || 'gpsd unreachable');
        showGpsError(data.error || 'gpsd unreachable');
        return;
    }
    setConnState('connected');

    renderGps(data);
}

function fmtIsoTime(iso) {
    // "2026-12-28T15:28:09Z" -> "2026-12-28 15:28:09", keeping a UTC offset if there is one
    return iso ? iso.replace('T', ' ').replace(/\.\d+/, '').replace('Z', '') : '--';
}

function renderGpsTime(t) {
    const fromComputer = t.source === 'computer clock';
    setText('gps-time', fmtIsoTime(t.utc) + (fromComputer && t.utc ? ' (computer clock, not GPS)' : ''));
    setText('gps-time-local', fmtIsoTime(t.local));
    const diff = t.clock_minus_gps_s;
    let diffText = '--';
    if (diff !== null && diff !== undefined) {
        diffText = Math.abs(diff) < 2 ? `correct (${diff.toFixed(1)} s)`
            : `${Math.abs(diff).toFixed(1)} s ${diff > 0 ? 'ahead' : 'behind'}`;
    }
    setText('gps-clock-diff', diffText);
    setText('gps-network-time', t.network_synced === true ? 'synchronised'
        : t.network_synced === false ? 'not synchronised' : 'unknown');
    const weekText = {
        'network': 'network time',
        'receiver': 'receiver',
        'last known': 'last known time (may be off by whole weeks)',
    };
    setText('gps-week-source', weekText[t.week_source] || '--');
}

function showGpsError(msg) {
    const el = document.getElementById('gps-fix');
    if (el) el.innerHTML = `<span class="badge badge-red">Unavailable</span>`;
    setText('gps-error-detail', msg);
    const detail = document.getElementById('gps-error-row');
    if (detail) detail.style.display = msg ? 'flex' : 'none';
}

function renderGps(data) {
    const detail = document.getElementById('gps-error-row');
    if (detail) detail.style.display = 'none';

    const fixColors = { 'No fix': 'badge-red', '2D fix': 'badge-yellow', '3D fix': 'badge-green' };
    const fixClass = fixColors[data.fix] || 'badge-red';
    document.getElementById('gps-fix').innerHTML = `<span class="badge ${fixClass}">${data.fix}</span>`;
    document.getElementById('gps-status').innerHTML = data.status
        ? `<span class="badge badge-yellow">${data.status}</span>`
        : '';

    setText('gps-lat', fmt(data.lat, '°', 7));
    setText('gps-lon', fmt(data.lon, '°', 7));
    setText('gps-alt', fmt(data.alt, 'm', 1));
    setText('gps-alt-msl', fmt(data.alt_msl, 'm', 1));
    setText('gps-geoid', fmt(data.geoid_sep, 'm', 2));

    setText('gps-speed',
        data.speed === null || data.speed === undefined ? '--' : fmtSpeed(data.speed));
    setText('gps-track', fmt(data.track, '°', 1));
    setText('gps-magtrack', fmt(data.magtrack, '°', 1));
    setText('gps-magvar', fmt(data.magvar, '°', 2));
    setText('gps-climb', fmt(data.climb, 'm/s', 2));

    setText('gps-epx', fmt(data.epx, 'm', 2));
    setText('gps-epy', fmt(data.epy, 'm', 2));
    setText('gps-epv', fmt(data.epv, 'm', 2));
    setText('gps-eps', fmt(data.eps, 'm/s', 2));
    setText('gps-epd', fmt(data.epd, '°', 2));
    setText('gps-epc', fmt(data.epc, 'm/s', 2));
    setText('gps-ept', fmt(data.ept, 's', 4));

    setText('gps-sats-used', data.satellites_used ?? '--');
    setText('gps-sats-visible', data.satellites_visible ?? '--');
    setText('gps-hvp-dop',
        (data.hdop === null && data.vdop === null && data.pdop === null) ? '--' :
        `${fmt(data.hdop, '', 1)} / ${fmt(data.vdop, '', 1)} / ${fmt(data.pdop, '', 1)}`);
    setText('gps-tg-dop', fmtDopPair(data.tdop, data.gdop));
    if (data.snr_avg !== null && data.snr_avg !== undefined) {
        setText('gps-snr', `${data.snr_min} / ${data.snr_avg} / ${data.snr_max} (min/avg/max)`);
    } else {
        setText('gps-snr', '--');
    }

    renderConstellations(data.constellations || {});
    renderSatTable(data.satellites || []);
    renderSkyPlot(data.satellites || []);
}

function renderConstellations(consts) {
    const body = document.querySelector('#gps-constellations tbody');
    const names = Object.keys(consts).sort();
    if (names.length === 0) {
        body.innerHTML = '<tr><td colspan="3" class="empty-state">--</td></tr>';
        return;
    }
    body.innerHTML = names.map(name => {
        const c = consts[name];
        return `<tr>`
            + `<td><span class="gnss-badge ${gnssClass(name)}">${name}</span></td>`
            + `<td class="num">${c.used}</td>`
            + `<td class="num">${c.visible}</td>`
            + `</tr>`;
    }).join('');
}

function gnssClass(name) {
    switch ((name || '').toLowerCase()) {
        case 'gps':     return 'gnss-gps';
        case 'glonass': return 'gnss-glonass';
        case 'galileo': return 'gnss-galileo';
        case 'beidou':  return 'gnss-beidou';
        case 'qzss':    return 'gnss-qzss';
        case 'sbas':    return 'gnss-sbas';
        default:        return 'gnss-other';
    }
}

function renderSatTable(sats) {
    const body = document.querySelector('#gps-satellites tbody');
    if (sats.length === 0) {
        body.innerHTML = '<tr><td colspan="6" class="empty-state">--</td></tr>';
        return;
    }
    body.innerHTML = sats.map(s => {
        const ss = s.ss ?? null;
        let ssCell;
        if (ss !== null && ss > 0) {
            // Map 0-50 dB-Hz onto the 60px track (clamped, with a 4% floor so faint sats show).
            const fillPct = Math.max(4, Math.min(100, (ss / 50) * 100));
            const color = snrColor(ss);
            ssCell = `<div class="snr-cell">`
                + `<span class="snr-track"><span class="snr-fill" style="width:${fillPct}%; background:${color};"></span></span>`
                + `<span class="snr-num">${ss}</span>`
                + `</div>`;
        } else {
            ssCell = '<span class="snr-empty">--</span>';
        }
        const usedBadge = s.used
            ? '<span class="badge badge-green">yes</span>'
            : '<span class="badge badge-gray">no</span>';
        const gnssName = s.gnss || '--';
        const elev = (s.elev !== null && s.elev !== undefined) ? `${s.elev}°` : '--';
        const az   = (s.az   !== null && s.az   !== undefined) ? `${s.az}°`   : '--';
        return `<tr>
            <td class="num">${s.prn ?? '--'}</td>
            <td><span class="gnss-badge ${gnssClass(gnssName)}">${gnssName}</span></td>
            <td class="num">${elev}</td>
            <td class="num">${az}</td>
            <td class="num">${ssCell}</td>
            <td class="center">${usedBadge}</td>
        </tr>`;
    }).join('');
}

// ---------------------------------------------------------------------------
// Sky plot (SVG polar projection: zenith=center, horizon=outer ring)
// ---------------------------------------------------------------------------
function renderSkyPlot(sats) {
    const svg = document.getElementById('sky-plot');
    if (!svg) return;
    const cx = 100, cy = 100, rOuter = 90;

    let g = '';
    // Elevation rings (0°, 30°, 60°)
    [0, 30, 60].forEach(elev => {
        const r = ((90 - elev) / 90) * rOuter;
        g += `<circle class="ring" cx="${cx}" cy="${cy}" r="${r}"/>`;
        if (elev !== 0) {
            g += `<text class="ring-label" x="${cx + 2}" y="${cy - r}">${elev}°</text>`;
        }
    });
    // Crosshair / cardinal lines
    g += `<line class="axis" x1="${cx - rOuter}" y1="${cy}" x2="${cx + rOuter}" y2="${cy}"/>`;
    g += `<line class="axis" x1="${cx}" y1="${cy - rOuter}" x2="${cx}" y2="${cy + rOuter}"/>`;
    g += `<text class="cardinal" x="${cx}" y="${cy - rOuter - 6}">N</text>`;
    g += `<text class="cardinal" x="${cx}" y="${cy + rOuter + 6}">S</text>`;
    g += `<text class="cardinal" x="${cx + rOuter + 6}" y="${cy}">E</text>`;
    g += `<text class="cardinal" x="${cx - rOuter - 6}" y="${cy}">W</text>`;

    sats.forEach(s => {
        if (s.elev === null || s.elev === undefined || s.az === null || s.az === undefined) return;
        const r = ((90 - s.elev) / 90) * rOuter;
        const azRad = (s.az * Math.PI) / 180;
        const x = cx + r * Math.sin(azRad);
        const y = cy - r * Math.cos(azRad);
        const color = snrColor(s.ss);
        const usedClass = s.used ? 'sat' : 'sat sat-unused';
        g += `<circle class="${usedClass}" cx="${x}" cy="${y}" r="5" fill="${color}"/>`;
        if (s.prn !== null && s.prn !== undefined) {
            g += `<text class="sat-label" x="${x}" y="${y}">${s.prn}</text>`;
        }
    });

    svg.innerHTML = g;
}

// ---------------------------------------------------------------------------
// Fix age + staleness tick
// ---------------------------------------------------------------------------
function tickStaleness() {
    const ageEl = document.getElementById('fix-age');

    // Fix age
    if (lastFixLocal !== null) {
        const ageSec = Math.max(0, (performance.now() - lastFixLocal) / 1000);
        if (ageEl) {
            ageEl.textContent = formatAge(ageSec);
            ageEl.className = 'fix-age' + (ageSec > 30 ? ' very-stale' : ageSec > 5 ? ' stale' : '');
        }
    } else if (ageEl) {
        ageEl.textContent = '';
        ageEl.className = 'fix-age';
    }

    // Staleness of the WS connection
    if (ws && ws.readyState === WebSocket.OPEN && lastUpdateLocal) {
        const sinceLast = (performance.now() - lastUpdateLocal) / 1000;
        if (sinceLast > 5) {
            setConnState('stale', `${sinceLast.toFixed(1)}s since last gpsd update`);
        } else if (lastGpsData && lastGpsData.connected) {
            setConnState('connected');
        }
    }
}

function formatAge(s) {
    if (s < 2) return 'just now';
    if (s < 60) return `${Math.round(s)}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    return `${Math.round(s / 3600)}h ago`;
}

// ---------------------------------------------------------------------------
// MCODE Converter
// ---------------------------------------------------------------------------
async function scanMCodePorts() {
    const select = document.getElementById('mcode-port');
    select.innerHTML = '<option value="">Scanning...</option>';

    const data = await api('GET', 'devices');
    if (!data.devices || data.devices.length === 0) {
        select.innerHTML = '<option value="">No serial ports found</option>';
        return;
    }

    // Filter out devices already in GPS devices
    const usedDevices = new Set(configuredDevices);
    const availableDevices = data.devices.filter(d => !usedDevices.has(d.path));

    if (availableDevices.length === 0) {
        select.innerHTML = '<option value="">No available ports (all in use)</option>';
        return;
    }

    select.innerHTML = availableDevices.map(d => `
        <option value="${d.path}" title="${d.description}">${d.path} ${d.description ? '(' + d.description + ')' : ''}</option>
    `).join('');
}

async function loadMCodeConfig() {
    try {
        const data = await api('GET', 'converter/config');
        const portSelect = document.getElementById('mcode-port');
        const baudrateSelect = document.getElementById('mcode-baudrate');
        const parserSelect = document.getElementById('mcode-parser-type');

        // Set saved values. The port may be missing from the list, as when it is unplugged.
        if (data.serial_port) {
            const listed = [...portSelect.options].find(
                o => o.value === data.serial_device || o.value === data.serial_port);
            if (listed) {
                portSelect.value = listed.value;
            } else {
                portSelect.add(new Option(data.serial_port, data.serial_port, true, true));
            }
        }
        if (data.baudrate) {
            baudrateSelect.value = data.baudrate;
        }
        if (data.parser_type) {
            parserSelect.value = data.parser_type;
        }
    } catch (e) {
        // Silently fail if config doesn't exist
    }
}

async function saveConverterConfig() {
    const parserSelect = document.getElementById('mcode-parser-type');
    try {
        const result = await api('POST', 'converter/config', {
            parser_type: parserSelect.value
        });
        if (result.success) {
            toast('Parser type saved', 'success');
        }
    } catch (e) {
        toast('Failed to save parser type', 'error');
    }
}

let detectedReceivers = [];

async function findReceivers(askIndex) {
    const ask = askIndex === undefined ? null : detectedReceivers[askIndex].path;
    const btn = document.getElementById('detect-btn');
    btn.disabled = true;
    btn.innerHTML = '<span class="spinner"></span>Listening...';
    try {
        const data = await api('POST', 'receivers/detect', { ask });
        toast(data.message, data.success ? 'success' : 'error');
        if (!data.success) return;
        if (ask === null) detectedReceivers = data.receivers;
        else detectedReceivers[askIndex] = data.receivers[0];
        renderReceivers(data.suggested);
    } finally {
        btn.disabled = false;
        btn.textContent = 'Find Receivers';
    }
}

function renderReceivers(suggested) {
    document.getElementById('detected-receivers').innerHTML = detectedReceivers.map((r, i) => {
        let what = 'format not recognised', button = '';
        if (r.format) {
            what = `${r.label}, ${r.baudrate} baud`;
            button = `<button class="btn${r.path === suggested ? ' btn-green' : ''}" onclick="useReceiver(${i})">Choose</button>`;
        } else if (r.in_use) {
            what = `in use by ${r.in_use}`;
        } else if (r.error) {
            what = r.error;
        } else if (r.silent) {
            what = 'sends nothing';
            button = `<button class="btn" onclick="findReceivers(${i})" title="Sends 'mcode atak enable'. Only for a receiver: other devices may react to it.">Ask for MCODE</button>`;
        }
        return `<li class="device-item"><div style="flex:1;"><span class="device-path">${escapeHtml(r.path)}</span>
            <div class="device-desc">${escapeHtml(r.description || '')} ${escapeHtml(what)}</div></div>${button}</li>`;
    }).join('');
}

function useReceiver(index) {
    const r = detectedReceivers[index];
    if (r.use === 'converter') {
        const port = document.getElementById('mcode-port');
        if (![...port.options].some(o => o.value === r.path)) port.add(new Option(r.path, r.path));
        port.value = r.path;
        document.getElementById('mcode-baudrate').value = r.baudrate;
        document.getElementById('mcode-parser-type').value = r.format;
        toast(converterWanted ? 'Filled in. Click Disable, then Enable to change to it.' : 'Filled in. Click Enable to use it.');
    } else {
        const box = [...document.querySelectorAll('.device-checkbox')].find(c => c.value === r.path);
        if (box) box.checked = true;
        toast('gpsd reads this receiver itself. It is ticked under GPS Devices: click Apply Selected, then restart gpsd.');
    }
}

let converterWanted = false;  // the user has switched it on, whether or not it runs right now

async function refreshMCodeStatus() {
    const data = await api('GET', 'converter/status');
    const statusEl = document.getElementById('mcode-status');
    const platformEl = document.getElementById('mcode-platform');
    const startBtn = document.getElementById('mcode-start-btn');
    const stopBtn = document.getElementById('mcode-stop-btn');
    const addBtn = document.getElementById('mcode-add-btn');
    const gpsdRow = document.getElementById('mcode-gpsd-row');
    const gpsdStatus = document.getElementById('mcode-in-config');
    const debugDiv = document.getElementById('mcode-debug');
    const errorsDiv = document.getElementById('mcode-errors');
    const errorsList = document.getElementById('mcode-errors-list');

    // Show platform
    if (data.platform) {
        platformEl.textContent = data.platform;
    }

    converterWanted = Boolean(data.wanted);
    statusEl.title = data.detail || '';

    if (data.running) {
        const labels = {
            receiving: 'Enabled', manual: 'Manual position',
            waiting: 'Waiting for the receiver', starting: 'Starting',
            unrecognised: 'Data not recognised',
        };
        const working = data.state === 'receiving' || data.state === 'manual';
        statusEl.className = 'badge ' + (working ? 'badge-green' : 'badge-yellow');
        statusEl.textContent = labels[data.state] || data.state;
        startBtn.disabled = true;
        stopBtn.disabled = false;
        document.getElementById('mcode-parser-type').disabled = true;
        errorsDiv.style.display = 'none';

        // Show "Clear All Devices" button when custom GPS is enabled
        const clearBtn = document.getElementById('clear-devices-btn');
        if (clearBtn) {
            clearBtn.style.display = 'inline-block';
        }

        // Show debug info if available
        if (data.debug) {
            if (debugDiv) {
                debugDiv.style.display = 'block';
                debugDiv.style.visibility = 'visible';
                console.log('Debug div shown, data exists:', Object.keys(data.debug).length, 'keys');
            } else {
                console.error('mcode-debug element not found');
            }

            // Display raw source data
            const rawData = data.debug.raw_mcode || '';
            if (rawData === 'manual position') {
                // For manual position mode, clear buffer and show status
                serialDataBuffer.length = 0;
                updateSerialDisplay();
            } else {
                // For serial mode, use the complete buffer from converter
                if (data.debug.serial_data_buffer && Array.isArray(data.debug.serial_data_buffer)) {
                    serialDataBuffer.length = 0;
                    serialDataBuffer.push(...data.debug.serial_data_buffer);
                    console.log('Updated serial data buffer:', data.debug.serial_data_buffer.length, 'lines');
                } else if (rawData) {
                    // Fallback: add current raw data
                    console.log('Using raw data fallback');
                    addSerialData(rawData);
                }
                updateSerialDisplay();
            }

            const parsed = data.debug.parsed_fields || {};

            // Organize fields into categories
            const categories = {
                'Position': ['lat', 'lon', 'alt', 'alt_hae', 'geoid_sep', 'h_accuracy_m', 'course'],
                'Quality': ['fix_quality', 'hdop', 'satellites_used'],
                'Time': ['week', 'tow', 'gps_sec'],
            };

            const fieldLabels = {
                'lat': 'Latitude',
                'lon': 'Longitude',
                'alt': 'Altitude (sea level)',
                'alt_hae': 'Altitude (ellipsoid)',
                'geoid_sep': 'Geoid Separation',
                'h_accuracy_m': 'Horizontal Accuracy',
                'course': 'Course',
                'fix_quality': 'Fix Quality',
                'hdop': 'HDOP',
                'satellites_used': 'Satellites',
                'week': 'GPS Week (as received)',
                'tow': 'Time of Week',
                'gps_sec': 'GPS Seconds',
            };

            const fieldUnits = {
                'alt': 'm',
                'hdop': '',
                'satellites_used': 'satellites',
                'week': 'weeks',
                'tow': 'seconds',
                'gps_sec': 'seconds',
            };

            const fieldFormats = {
                'lat': (v) => `${Math.abs(v).toFixed(5)}° ${v >= 0 ? 'N' : 'S'}`,
                'lon': (v) => `${Math.abs(v).toFixed(5)}° ${v >= 0 ? 'E' : 'W'}`,
                'alt': (v) => `${v.toFixed(2)} m`,
                'alt_hae': (v) => `${v.toFixed(2)} m`,
                'geoid_sep': (v) => `${v.toFixed(2)} m`,
                'h_accuracy_m': (v) => `${v.toFixed(2)} m`,
                'course': (v) => `${v.toFixed(1)}°`,
                'hdop': (v) => `${v.toFixed(2)}`,
                'satellites_used': (v) => `${v}`,
                'week': (v) => `${v}`,
                'tow': (v) => `${v.toFixed(3)}`,
                'gps_sec': (v) => `${v}`,
            };

            let parsedHtml = '';
            for (const [category, fields] of Object.entries(categories)) {
                const hasFields = fields.some(f => parsed[f] !== undefined && parsed[f] !== null);
                if (hasFields) {
                    parsedHtml += `<div style="color:var(--text-dim); font-size:0.75rem; margin-top:0.5rem; margin-bottom:0.25rem;"><strong>${category}</strong></div>`;
                    for (const field of fields) {
                        const val = parsed[field];
                        if (val !== undefined && val !== null) {
                            let displayVal = val;
                            if (typeof val === 'number' && fieldFormats[field]) {
                                displayVal = fieldFormats[field](val);
                            }
                            const label = fieldLabels[field] || field;
                            parsedHtml += `<div style="margin-left:0.5rem;">${label}: <span style="color:var(--blue);">${displayVal}</span></div>`;
                        }
                    }
                }
            }
            const rawFields = Object.entries(parsed.raw_fields || {});
            if (rawFields.length) {
                parsedHtml += '<div style="color:var(--text-dim); font-size:0.75rem; margin-top:0.5rem; margin-bottom:0.25rem;"><strong>Meaning not confirmed (as received)</strong></div>';
                for (const [name, val] of rawFields) {
                    parsedHtml += `<div style="margin-left:0.5rem;">${name}: <span style="color:var(--blue);">${escapeHtml(val)}</span></div>`;
                }
            }
            document.getElementById('mcode-debug-parsed').innerHTML = parsedHtml || '<div style="color:var(--text-dim);">No data yet</div>';

            document.getElementById('mcode-debug-gga').textContent = data.debug.nmea_gga || '';
            document.getElementById('mcode-debug-rmc').textContent = data.debug.nmea_rmc || '';

            // Update GPS Quality section
            const qualityDiv = document.getElementById('mcode-quality');
            if (qualityDiv) {
                const parsed = data.debug.parsed_fields || {};
                if (Object.keys(parsed).length > 0) {
                    qualityDiv.style.display = 'block';

                    // Date/Time
                    const time = data.debug.time || {};
                    const datetimeVal = fmtIsoTime(time.utc)
                        + (time.utc && time.source === 'computer clock' ? ' (computer clock, not GPS)' : '');
                    document.getElementById('mcode-datetime').textContent = datetimeVal;

                    // Fix quality
                    const fixMap = { 0: 'No fix', 1: 'GPS', 2: 'GPS with corrections' };
                    let fixVal = '--';
                    if (parsed.fix_quality === undefined || parsed.fix_quality === null) {
                        if (parsed.has_fix !== undefined) fixVal = parsed.has_fix ? 'Fix' : 'No fix';
                    } else {
                        if (parsed.fix_quality in fixMap) {
                            fixVal = fixMap[parsed.fix_quality];
                        } else {
                            fixVal = `${parsed.fix_quality} (Unknown)`;
                        }
                    }
                    document.getElementById('mcode-fix-quality').textContent = fixVal;

                    // Satellites
                    const satsVal = (parsed.satellites_used ?? null) !== null ? `${parsed.satellites_used} satellites` : '--';
                    document.getElementById('mcode-satellites').textContent = satsVal;

                    // HDOP (Horizontal Dilution of Precision)
                    const hdopVal = (parsed.hdop ?? null) !== null ? `${parsed.hdop.toFixed(2)} (${parsed.hdop < 1 ? 'excellent' : parsed.hdop < 2 ? 'good' : parsed.hdop < 5 ? 'moderate' : 'poor'})` : '--';
                    document.getElementById('mcode-hdop').textContent = hdopVal;

                    // Position with direction indicators
                    let posVal = '--';
                    if ((parsed.lat ?? null) !== null && (parsed.lon ?? null) !== null) {
                        const latDir = parsed.lat >= 0 ? 'N' : 'S';
                        const lonDir = parsed.lon >= 0 ? 'E' : 'W';
                        const latAbs = Math.abs(parsed.lat).toFixed(5);
                        const lonAbs = Math.abs(parsed.lon).toFixed(5);
                        posVal = `${latAbs}° ${latDir}, ${lonAbs}° ${lonDir}`;
                    }
                    document.getElementById('mcode-position').textContent = posVal;

                    // Display MGRS if available
                    document.getElementById('mcode-mgrs').textContent = parsed.mgrs || '--';
                } else {
                    qualityDiv.style.display = 'none';
                }
            }
        } else {
            debugDiv.style.display = 'none';
            const qualityDiv = document.getElementById('mcode-quality');
            if (qualityDiv) qualityDiv.style.display = 'none';
        }

        // Show GPSD config status (Linux only)
        if (data.platform === 'Linux') {
            gpsdRow.style.display = '';
            if (data.device_in_config) {
                gpsdStatus.className = 'badge badge-green';
                gpsdStatus.textContent = 'Configured';
                addBtn.style.display = 'none';
            } else {
                gpsdStatus.className = 'badge badge-yellow';
                gpsdStatus.textContent = 'Not Configured';
                addBtn.style.display = 'inline-block';
                addBtn.disabled = false;
            }
        } else {
            gpsdRow.style.display = 'none';
            addBtn.style.display = 'none';
        }
    } else {
        statusEl.className = 'badge ' + (data.wanted ? 'badge-yellow' : 'badge-red');
        statusEl.textContent = data.wanted ? 'Restarting' : 'Disabled';
        startBtn.disabled = false;
        stopBtn.disabled = !data.wanted;
        document.getElementById('mcode-parser-type').disabled = false;
        addBtn.disabled = true;
        addBtn.style.display = 'none';
        gpsdRow.style.display = 'none';
        debugDiv.style.display = 'none';

        // Clear serial data buffer when converter stops
        serialDataBuffer.length = 0;
        updateSerialDisplay();

        // Hide "Clear All Devices" button when custom GPS is disabled
        const clearBtn = document.getElementById('clear-devices-btn');
        if (clearBtn) {
            clearBtn.style.display = 'none';
        }

        if (data.errors && data.errors.length > 0) {
            errorsDiv.style.display = 'block';
            errorsList.innerHTML = data.errors.map(e => `<li>${e}</li>`).join('');
        } else {
            errorsDiv.style.display = 'none';
        }
    }
}

async function startMCodeConverter() {
    const port = document.getElementById('mcode-port').value;
    const baudrate = parseInt(document.getElementById('mcode-baudrate').value);
    const parserType = document.getElementById('mcode-parser-type').value;

    const btn = document.getElementById('mcode-start-btn');
    btn.disabled = true;
    const original = btn.textContent;
    btn.innerHTML = '<span class="spinner"></span>Enabling...';

    try {
        // Clear serial data buffer when switching formats
        serialDataBuffer.length = 0;
        updateSerialDisplay();

        // Save parser type first, then start converter
        await api('POST', 'converter/config', { parser_type: parserType });

        const data = await api('POST', 'converter/start', { port, baudrate });
        toast(data.message, data.success ? 'success' : 'error');
        setTimeout(refreshMCodeStatus, 500);
        loadManualPosition();
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
}

async function stopMCodeConverter() {
    const btn = document.getElementById('mcode-stop-btn');
    btn.disabled = true;
    const original = btn.textContent;
    btn.innerHTML = '<span class="spinner"></span>Disabling...';

    try {
        // Clear serial data buffer when stopping
        serialDataBuffer.length = 0;
        updateSerialDisplay();

        const data = await api('POST', 'converter/stop');
        toast(data.message, data.success ? 'success' : 'error');
        setTimeout(refreshMCodeStatus, 500);
        loadManualPosition();
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
}

async function addConverterToGpsd() {
    const btn = document.getElementById('mcode-add-btn');
    btn.disabled = true;
    const original = btn.textContent;
    btn.innerHTML = '<span class="spinner"></span>Adding...';

    try {
        const data = await api('POST', 'converter/add-to-gpsd');
        toast(data.message, data.success ? 'success' : 'error');
        setTimeout(async () => {
            refreshMCodeStatus();
            refreshStatus();
            // Rescan and refresh devices after GPSD restart
            const devicesData = await api('POST', 'devices/rescan');
            configuredDevices = devicesData.active || [];
            scanDevices();
        }, 2000);
    } finally {
        btn.disabled = false;
        btn.textContent = original;
    }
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
    if (!document.getElementById('terminal').open) return;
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
    const state = document.getElementById('terminal-state');
    state.className = 'badge ' + (data.ready ? 'badge-green' : data.via ? 'badge-yellow' : 'badge-gray');
    state.textContent = data.ready ? 'Connected' : data.via ? 'Receiver not connected' : 'Not connected';
    let hint = 'Connect opens the serial port chosen above, at its baud rate.';
    if (data.offline) {
        hint = 'gpsd Manager does not answer.';
    } else if (data.via === 'converter') {
        hint = data.detail ? `${data.port}: ${data.detail}` : `${data.port}, through the converter. If the position messages stop for 10 seconds, it switches them on again. To prevent that, click Disable first.`;
    } else if (data.via === 'port') {
        hint = `${data.port}, ${data.baudrate} baud`;
    }
    setText('terminal-hint', hint);
    const btn = document.getElementById('terminal-connect-btn');
    btn.style.display = data.via === 'converter' ? 'none' : '';
    btn.textContent = data.via === 'port' ? 'Disconnect' : 'Connect';
    document.getElementById('terminal-send-btn').disabled = !data.ready;
}

function renderTerminal() {
    const el = document.getElementById('terminal-output');
    const atEnd = el.scrollHeight - el.scrollTop - el.clientHeight < 20;
    const hide = document.getElementById('terminal-hide').checked;
    const shown = terminalEntries.filter(e => !(hide && e.kind === 'received' && POSITION_MESSAGE.test(e.text)));
    el.replaceChildren(...shown.map(e => {
        const line = document.createElement('div');
        line.className = 'terminal-' + e.kind;
        const time = new Date(e.time * 1000).toLocaleTimeString([], { hour12: false });
        line.textContent = `${time} ${{ sent: '>', received: ' ', info: '#' }[e.kind]} ${e.text}`;
        return line;
    }));
    const hidden = terminalEntries.length - shown.length;
    setText('terminal-hidden', hidden ? `(${hidden} hidden)` : '');
    if (atEnd) el.scrollTop = el.scrollHeight;
}

function clearTerminal() {
    terminalEntries = [];
    renderTerminal();
}

async function toggleTerminalPort() {
    const btn = document.getElementById('terminal-connect-btn');
    btn.disabled = true;
    try {
        const data = terminalVia === 'port' ? await api('POST', 'terminal/disconnect')
            : await api('POST', 'terminal/connect', {
                port: document.getElementById('mcode-port').value,
                baudrate: parseInt(document.getElementById('mcode-baudrate').value),
            });
        if (!data.success) toast(data.message, 'error');
    } catch (e) {
        toast('gpsd Manager does not answer', 'error');
    } finally {
        btn.disabled = false;
    }
    pollTerminal();
}

async function sendTerminal(event) {
    event.preventDefault();
    if (document.getElementById('terminal-send-btn').disabled) return;
    const input = document.getElementById('terminal-input');
    const text = input.value;
    try {
        const data = await api('POST', 'terminal/send',
            { text, line_end: document.getElementById('terminal-line-end').value });
        if (!data.success) {
            toast(data.message, 'error');
            return;
        }
    } catch (e) {
        toast('Not sent, gpsd Manager does not answer', 'error');
        return;
    }
    if (text && terminalHistory[terminalHistory.length - 1] !== text) terminalHistory.push(text);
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
// Manual GPS Position
// ---------------------------------------------------------------------------
async function setManualPosition() {
    const lat = parseFloat(document.getElementById('manual-lat').value);
    const lon = parseFloat(document.getElementById('manual-lon').value);
    const alt = parseFloat(document.getElementById('manual-alt').value);
    const speed_ms = 0;

    if (isNaN(lat) || isNaN(lon) || isNaN(alt)) {
        toast('Please enter valid coordinates', 'error');
        return;
    }

    if (lat < -90 || lat > 90) {
        toast('Latitude must be between -90 and 90', 'error');
        return;
    }

    if (lon < -180 || lon > 180) {
        toast('Longitude must be between -180 and 180', 'error');
        return;
    }

    const position = { lat, lon, alt, speed_ms, timestamp: new Date().toISOString() };

    try {
        const data = await api('POST', 'gps/manual-position', { position });
        toast(data.message, data.success ? 'success' : 'error');
        await loadManualPosition();

        // Refresh converter status to show it's running
        await refreshMCodeStatus();
    } catch (e) {
        toast('Failed to set position', 'error');
    }
}

async function clearManualPosition() {
    try {
        const data = await api('POST', 'gps/manual-position', { position: null });
        toast(data.message, data.success ? 'success' : 'error');
        if (data.position) return;  // not cleared

        document.getElementById('manual-lat').value = '';
        document.getElementById('manual-lon').value = '';
        document.getElementById('manual-alt').value = '';
        document.getElementById('manual-position-status').innerHTML = '';
        await refreshMCodeStatus();
    } catch (e) {
        toast('Failed to clear position', 'error');
    }
}

async function loadManualPosition() {
    try {
        const data = await api('GET', 'gps/manual-position');
        const position = data.position;
        if (position) {
            document.getElementById('manual-lat').value = position.lat;
            document.getElementById('manual-lon').value = position.lon;
            document.getElementById('manual-alt').value = position.alt;
            document.getElementById('manual-position-status').innerHTML =
                `<span style="color:${data.active ? 'var(--green)' : 'var(--text-dim)'};">${data.active ? '✓ Position in use' : 'Saved, not in use'}: ${position.lat.toFixed(6)}, ${position.lon.toFixed(6)}, ${position.alt.toFixed(1)}m</span>`;
        }
    } catch (e) {
        // Ignore errors loading position
    }
}

let average = null;

async function toggleAverage() {
    const minutes = average && average.running ? 0 : Number(document.getElementById('average-minutes').value);
    const data = await api('POST', 'gps/average', { minutes });
    toast(data.message, data.success ? 'success' : 'error');
    refreshAverage();
}

async function refreshAverage() {
    average = await api('GET', 'gps/average');
    const result = average.result;
    document.getElementById('average-btn').textContent = average.running ? 'Stop Averaging' : 'Average Receiver Position';
    document.getElementById('average-use-btn').style.display = result && !average.running ? '' : 'none';
    let text = '';
    if (average.running) {
        text = `Averaging: ${Math.floor(average.elapsed_s / 60)} of ${Math.round(average.duration_s / 60)} min, ${average.count} positions. `;
    } else if (average.duration_s && !result) {
        text = 'No position was received while averaging.';
    }
    if (result) {
        text += `${result.lat.toFixed(7)}, ${result.lon.toFixed(7)}, ${fmt(result.alt, 'm', 1)}; 95 % within ${result.spread_m.toFixed(1)} m (${average.count} positions).`;
        if (result.moved) text += ' The receiver seems to have been moved: do not use this.';
    }
    setText('average-status', text);
}

function useAverage() {
    const result = average.result;
    document.getElementById('manual-lat').value = result.lat;
    document.getElementById('manual-lon').value = result.lon;
    if (result.alt !== null) document.getElementById('manual-alt').value = result.alt;
    toast('Average filled in. Click Set Position to use it.');
}

// ---------------------------------------------------------------------------
// Logs
// ---------------------------------------------------------------------------
async function refreshLogs() {
    const el = document.getElementById('log-output');
    el.textContent = 'Loading...';
    const data = await api('GET', 'logs');
    el.textContent = data.logs || 'No logs available';
    el.scrollTop = el.scrollHeight;
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------
async function init() {
    const startup = await api('GET', 'startup');
    configuredDevices = startup.configured_devices || [];
    checkStartup();
    refreshHealth();
    refreshClock();
    refreshStatus();
    loadOptions();
    scanDevices();
    scanMCodePorts().then(loadMCodeConfig);
    loadManualPosition();
    refreshAverage();
    refreshMCodeStatus();
    connectGpsWs();
    document.getElementById('terminal-input').addEventListener('keydown', terminalKey);

    // Add event listener for parser type changes
    const parserSelect = document.getElementById('mcode-parser-type');
    if (parserSelect) {
        parserSelect.addEventListener('change', saveConverterConfig);
    }
}
init();

setInterval(refreshHealth, 5000);
setInterval(refreshClock, 5000);
setInterval(() => { if (clockData) renderClock(); }, 1000);
setInterval(refreshStatus, 15000);
setInterval(refreshMCodeStatus, 15000);
setInterval(tickStaleness, 1000);
setInterval(pollTerminal, 1000);
setInterval(() => { if (average && average.running) refreshAverage(); }, 2000);
