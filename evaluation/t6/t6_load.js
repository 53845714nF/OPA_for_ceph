// T6 – Decision Service: Durchsatz und horizontale Skalierung (k6)
//
// Phasen (PHASE):
//   validate  POST /validate-data, konstante Parallelität 1/4/16/64 (nur DS + OPA, ohne Ceph)
//   small     POST /upload-data, 1 MB, feste Ankunftsrate 5/10/20/40 pro s
//   large     POST /upload-data, 100 MB, Parallelität 1/4/8, je Stufe LARGE_UPLOADS Uploads
//             (feste Anzahl statt fester Dauer: sonst bis zu ca. 12 GB je Stufe, zu viel für das Testbed)
//   failover  POST /upload-data, 1 MB, 5 pro s; Ausfall der Instanz steuert run_t6.sh
//
// Start am besten über run_t6.sh (lädt .env, protokolliert docker stats). Direkt:
//   k6 run -e PHASE=validate -e DS_USER=curator -e DS_PASSWORD=... t6/t6_load.js
//
// Umgebungsvariablen: DS_URL, DS_USER, DS_PASSWORD, PHASE, VARIANT (ds1/ds2/ds3), RUN,
//   STAGE_SECONDS (Dauer je Stufe, Standard 120), FAILOVER_SECONDS (Standard 240),
//   LARGE_UPLOADS (Uploads je Stufe bei large, Standard 16), LARGE_MAX_SECONDS (Obergrenze je Stufe, Standard 300),
//   CATEGORY (Standard raw_primary), RESULT_PREFIX (Pfad ohne Endung für die Ergebnisdateien)

import http from 'k6/http';
import crypto from 'k6/crypto';
import { check } from 'k6';
import { Counter, Rate, Trend } from 'k6/metrics';
import { textSummary } from 'https://jslib.k6.io/k6-summary/0.0.2/index.js';

const DS_URL = (__ENV.DS_URL || 'http://localhost:8000').replace(/\/$/, '');
const PHASE = __ENV.PHASE || 'validate';
const VARIANT = __ENV.VARIANT || 'ds1';
const RUN = __ENV.RUN || '1';
const CATEGORY = __ENV.CATEGORY || 'raw_primary';
const STAGE_SECONDS = Number(__ENV.STAGE_SECONDS || 120);
const FAILOVER_SECONDS = Number(__ENV.FAILOVER_SECONDS || 240);
const LARGE_UPLOADS = Number(__ENV.LARGE_UPLOADS || 16);
const LARGE_MAX_SECONDS = Number(__ENV.LARGE_MAX_SECONDS || 300);
const GAP_SECONDS = 10; // Pause zwischen den Stufen, damit sich Warteschlangen leeren
// Aufwärmen vor der ersten Stufe (nicht gewertet): Kaltstart des DS, erste Sync-Policy-Prüfung je Bucket
const WARMUP_SECONDS = Number(__ENV.WARMUP_SECONDS || 15);
const RESULT_PREFIX = __ENV.RESULT_PREFIX || `t6/results/T6_${VARIANT}_${PHASE}`;

// Policies, die raw_primary laut policy.rego verlangt; ohne sie antwortet /validate-data mit 403
const APPLIED_POLICIES = (__ENV.APPLIED_POLICIES ||
    'fixity_checks,local_redundancy,version_retention,replication_before_deletion').split(',');

// ---- Stufen je Phase --------------------------------------------------- //

// kind: vus = konstante Parallelität, rate = feste Ankunftsrate (offene Last),
//       iters = feste Anzahl Anfragen, verteilt auf level VUs (Dauer: bis alle fertig, max. seconds)
const PHASES = {
    validate: { exec: 'validate', sizeMb: 0, kind: 'vus', levels: [1, 4, 16, 64] },
    small: { exec: 'upload', sizeMb: 1, kind: 'rate', levels: [5, 10, 20, 40] },
    large: { exec: 'upload', sizeMb: 100, kind: 'iters', levels: [1, 4, 8], seconds: LARGE_MAX_SECONDS },
    failover: { exec: 'upload', sizeMb: 1, kind: 'rate', levels: [5], seconds: FAILOVER_SECONDS },
};
const phase = PHASES[PHASE];
if (!phase) {
    throw new Error(`Unbekannte PHASE '${PHASE}', erlaubt: ${Object.keys(PHASES).join(', ')}`);
}
const stageSeconds = phase.seconds || STAGE_SECONDS;

const stages = phase.levels.map((level, i) => ({
    name: `${PHASE}_${phase.kind}${level}`,
    level,
    startSeconds: WARMUP_SECONDS + GAP_SECONDS + i * (stageSeconds + GAP_SECONDS),
}));

function scenario(stage) {
    const common = {
        exec: phase.exec,
        startTime: `${stage.startSeconds}s`,
        duration: `${stageSeconds}s`,
        tags: { stage: stage.name },
        env: { SIZE_MB: String(phase.sizeMb) },
        gracefulStop: '120s',
    };
    if (phase.kind === 'vus') {
        return { ...common, executor: 'constant-vus', vus: stage.level };
    }
    if (phase.kind === 'iters') {
        const { duration, ...rest } = common;
        return { ...rest, executor: 'shared-iterations', vus: stage.level, iterations: Math.max(LARGE_UPLOADS, stage.level),  // k6: mind. eine je VU
            maxDuration: duration };
    }
    return {
        ...common,
        executor: 'constant-arrival-rate',
        rate: stage.level,
        timeUnit: '1s',
        preAllocatedVUs: stage.level * 2,
        maxVUs: stage.level * 10,
    };
}

// Kennzahlen je Stufe (Tag scenario = Stufenname): Schwellen ohne echte Grenze erzwingen, dass k6 die Teilmetriken
// pro Stufe in der Zusammenfassung ausweist.
const thresholds = {};
for (const stage of stages) {
    thresholds[`http_req_duration{scenario:${stage.name}}`] = ['max>=0'];
    thresholds[`request_ok{scenario:${stage.name}}`] = ['rate>=0'];
    thresholds[`uploads_ok{scenario:${stage.name}}`] = ['count>=0'];
    thresholds[`uploaded_bytes{scenario:${stage.name}}`] = ['count>=0'];
    thresholds[`dropped_iterations{scenario:${stage.name}}`] = ['count>=0'];
    thresholds[`requests_total{scenario:${stage.name}}`] = ['count>=0'];
    thresholds[`request_start_ms{scenario:${stage.name}}`] = ['min>=0'];
    thresholds[`request_end_ms{scenario:${stage.name}}`] = ['max>=0'];
}

// Aufwärmen: 1 VU, gleiche Anfrage wie die Phase; taucht in der CSV nicht auf
const warmup = {
    executor: 'constant-vus', vus: 1, duration: `${WARMUP_SECONDS}s`, exec: phase.exec,
    env: { SIZE_MB: String(phase.sizeMb) }, tags: { stage: 'warmup' }, gracefulStop: '60s',
};

export const options = {
    scenarios: Object.fromEntries([['warmup', warmup], ...stages.map((s) => [s.name, scenario(s)])]),
    thresholds,
    summaryTrendStats: ['min', 'med', 'avg', 'p(90)', 'p(95)', 'p(99)', 'max'],
    setupTimeout: '400s',
};

const requestOk = new Rate('request_ok');
const uploadsOk = new Counter('uploads_ok');
const uploadedBytes = new Counter('uploaded_bytes');
const requestsTotal = new Counter('requests_total');
// Start/Ende jeder Anfrage (ms seit Epoche): min(Start) bis max(Ende) = tatsächliche Dauer der Stufe
const requestStart = new Trend('request_start_ms');
const requestEnd = new Trend('request_end_ms');

// ---- Anmeldung ----------------------------------------------------------- //

// Login über LDAP (Authentik) dauert teils mehrere Sekunden bis zu Timeouts: großzügig und mit Wiederholung
function login() {
    let response = null;
    for (let attempt = 1; attempt <= 3; attempt++) {
        response = http.post(`${DS_URL}/login`,
            { username: __ENV.DS_USER, password: __ENV.DS_PASSWORD },
            { tags: { name: 'login' }, timeout: '120s' });
        if (response.status === 200) {
            return { token: response.json('access_token'), at: Date.now() };
        }
    }
    throw new Error(`Login fehlgeschlagen: HTTP ${response.status} ${response.body}`);
}

export function setup() {
    if (!__ENV.DS_USER || !__ENV.DS_PASSWORD) {
        throw new Error('DS_USER und DS_PASSWORD fehlen (z. B. aus .env, siehe run_t6.sh)');
    }
    return login();
}

// Der JWT gilt 30 min; jede VU erneuert ihn nach 20 min oder nach HTTP 401 selbst.
const TOKEN_MAX_AGE_MS = 20 * 60 * 1000;
let session = null;

function authHeaders(shared) {
    if (session === null) {
        session = shared;
    }
    if (Date.now() - session.at > TOKEN_MAX_AGE_MS) {
        session = login();
    }
    return { Authorization: `Bearer ${session.token}` };
}

function withRelogin(shared, send) {
    let response = send(authHeaders(shared));
    if (response.status === 401) {
        session = login();
        response = send(authHeaders(shared));
    }
    return response;
}

// ---- Testdaten ------------------------------------------------------------ //

// Zufallsdaten je VU nur einmal erzeugen (100 MB je VU bei large); die ersten 16 Zeichen des
// SHA-256 stehen im Objektschlüssel, damit t6_check.py den Inhalt prüfen kann.
const payloads = {};
function payload(sizeMb) {
    if (!(sizeMb in payloads)) {
        const data = crypto.randomBytes(sizeMb * 1024 * 1024);
        payloads[sizeMb] = { data, hash: crypto.sha256(data, 'hex').slice(0, 16) };
    }
    return payloads[sizeMb];
}

// ---- Anfragen ------------------------------------------------------------- //

export function validate(shared) {
    const body = JSON.stringify({ category: CATEGORY, applied_policies: APPLIED_POLICIES });
    const response = withRelogin(shared, (headers) => http.post(`${DS_URL}/validate-data`, body, {
        headers: { ...headers, 'Content-Type': 'application/json' },
        tags: { name: 'validate-data' },
        timeout: '60s',
    }));
    requestsTotal.add(1);
    requestOk.add(check(response, { 'validate 200': (r) => r.status === 200 }));
}

export function upload(shared) {
    const sizeMb = Number(__ENV.SIZE_MB);
    const content = payload(sizeMb);
    // Schema: t6_<variante>_<phase>_r<lauf>_<sha256[:16]>_<vu>_<iteration>_<zeit>
    const key = `t6_${VARIANT}_${PHASE}_r${RUN}_${content.hash}_${uniqueSuffix()}`;
    const fields = {
        file: http.file(content.data, key, 'application/octet-stream'),
        category: CATEGORY,
        author: 'T6-Messskript',
        accessionIdentifier: `T6-${key}`,
    };
    const startedAt = Date.now();
    const response = withRelogin(shared, (headers) => http.post(`${DS_URL}/upload-data`, fields, {
        headers,
        tags: { name: 'upload-data' },
        timeout: '600s',
    }));
    requestStart.add(startedAt);
    requestEnd.add(Date.now());
    requestsTotal.add(1);
    const ok = check(response, { 'upload 200': (r) => r.status === 200 });
    requestOk.add(ok);
    if (ok) {
        uploadsOk.add(1);
        uploadedBytes.add(sizeMb * 1024 * 1024);
    }
}

// Eindeutiger Schlüssel je Anfrage: VU, Iteration und Zeit
function uniqueSuffix() {
    return `${__VU}_${__ITER}_${Date.now()}`;
}

export default function () {
    // wird nicht genutzt: alle Szenarien setzen exec
}

// ---- Auswertung ----------------------------------------------------------- //

function value(data, metric, field) {
    const entry = data.metrics[metric];
    return entry && entry.values[field] !== undefined ? entry.values[field] : null;
}

function round(x, digits = 3) {
    return x === null ? '' : Number(x.toFixed(digits));
}

// Zeilen im Format aus evaluation.md, Abschnitt 4
export function handleSummary(data) {
    const date = new Date().toISOString().slice(0, 10);
    const header = 'test_id,lauf,datum,netzprofil,dateigroesse_mb,parallelitaet,messgroesse,wert,einheit,erfolg,bemerkung';
    const rows = [header];
    for (const stage of stages) {
        const sel = `{scenario:${stage.name}}`;
        const okRate = value(data, `request_ok${sel}`, 'rate');
        const uploads = value(data, `uploads_ok${sel}`, 'count') || 0;
        const bytes = value(data, `uploaded_bytes${sel}`, 'count') || 0;
        const dropped = value(data, `dropped_iterations${sel}`, 'count') || 0;
        const requests = value(data, `requests_total${sel}`, 'count') || 0;
        const firstStart = value(data, `request_start_ms${sel}`, 'min');
        const lastEnd = value(data, `request_end_ms${sel}`, 'max');
        // Dauer der Stufe: bei fester Anzahl (large) gemessen (erste Anfrage bis letzte Antwort), sonst
        // die eingestellte Dauer (einzelne lange Anfragen am Ende verfälschen sonst den Durchsatz)
        const seconds = phase.kind === 'iters' && firstStart !== null && lastEnd !== null
            ? (lastEnd - firstStart) / 1000 : stageSeconds;
        const note = `${VARIANT} ${phase.kind === 'rate' ? 'Rate/s' : 'VUs'} ${stage.name}`;
        const add = (name, val, unit) => rows.push(
            ['T6', RUN, date, 'lan', phase.sizeMb, stage.level, name, round(val), unit,
                okRate === 1 ? 'ja' : 'nein', note].join(','));
        add('latenz_median', value(data, `http_req_duration${sel}`, 'med') / 1000, 's');
        add('latenz_p95', value(data, `http_req_duration${sel}`, 'p(95)') / 1000, 's');
        add('latenz_p99', value(data, `http_req_duration${sel}`, 'p(99)') / 1000, 's');
        add('latenz_max', value(data, `http_req_duration${sel}`, 'max') / 1000, 's');
        add('fehlerrate', okRate === null ? null : 1 - okRate, 'anteil');
        add('verworfene_iterationen', dropped, 'anzahl');
        if (phase.exec === 'validate') {
            add('anfragen', requests, 'anzahl');
            add('durchsatz_anfragen', requests / stageSeconds, '1/s');
        }
        if (phase.exec === 'upload') {
            add('anfragen', requests, 'anzahl');
            add('uploads_ok', uploads, 'anzahl');
            add('dauer_stufe', seconds, 's');
            add('durchsatz_uploads', uploads / seconds, '1/s');
            add('durchsatz_mb', bytes / 1024 / 1024 / seconds, 'MB/s');
        }
    }
    return {
        stdout: textSummary(data, { indent: ' ', enableColors: true }),
        [`${RESULT_PREFIX}.csv`]: rows.join('\n') + '\n',
        [`${RESULT_PREFIX}_summary.json`]: JSON.stringify(data, null, 2),
    };
}
