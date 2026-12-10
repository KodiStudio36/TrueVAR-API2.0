/* bracket-builder-kyorugi.js — loaded by templates/dashboard/bracket_builder_kyorugi.html,
 * after bracket-builder-common.js (see the contract at the top of that file). */
"use strict";

// ════════════════════════════════════════════════════════════════════
// KYORUGI bracket builder — PSS vests, plexi helmets, equipment
// scheduling, rest-gap hard lock, per-match drag-and-drop. Everything
// shared with poomsae lives in /static/js/bracket-builder-common.js.
// ════════════════════════════════════════════════════════════════════

// ── Settings — remembered per tournament in this browser (like the
// poomsae builder), see loadKyorugiConfig / saveKyorugiConfig. ─────────
let courtMinGap = 3;                 // HARD LOCK: min fights between two matches of the same athlete
let courtAgeOrder = "youngest_first";

// How each court's day is ordered:
//   "best"        best placing — critical path first (the original scheduler)
//   "finals_last" same, but every final runs after all other matches of its court (HARD lock)
//   "end_in_time" categories run as compactly as possible; each should
//                 finish within endInTimeHours of its first fight (SOFT lock)
let orderMode = "best";
let endInTimeHours = 3;

let ageCourts = {};                  // ageCode -> [courtId] — SOFT lock: preferred courts per age division

// Fight time per age division, overriding the category defaults (the
// tournament's category setup): ageCode -> { roundTime?, breakTime? } as
// "MM:SS". Stamped on every match, so it is pushed to Firebase with them.
let fightTimes = {};

// Equipment-aware scheduling is optional (niche: only needed when vests
// run short). Off → no vest checks, no plexi routing, no gen locks.
let useEquipment = false;
let vestInventory = {};              // key "{pssSize}-{gen}" -> count, e.g. "3-gen3": 6, "3-gen2": 4
let vestGenPolicy = {};              // ageCode -> "either" | "gen2" | "gen3"
let courtEquipment = {};             // courtId -> { plexiCapable, allowedVestGen }
let transferBufferSeconds = 300;     // before a vest can be reused on a different court (walk-over + fit time)

// Fixed — not settings any more.
const assumedRoundsPerMatch = 3;     // match duration estimate: always 3 rounds
const courtBalanceThreshold = 5;     // a plexi category may go to a non-plexi court once plexi courts are 5+ fights heavier

// ── Hard-lock state ──────────────────────────────────────────────────
let categoryCourtPins = {};    // categoryCode -> courtId, set by dragging a match to another court (moves the whole category). Session-only.

let lastOrderingResult = null; // last generateCourtOrdering result (court loads)

let pssHitLevelSets = [];    // [{id, provider, year, label, note, pssHitLevels}] — every set available for this discipline

let selectedPssHitLevelSetId = null;

// ── Shared-builder contract (see bracket-builder-common.js) ─────────
const HAS_REST_GAP_LOCK = true;
const MATCH_NUMBER_PAD = 0;
const LOCK_ISSUES_IN_BRACKETS = true; // no summary line / Hard-lock card — problems show on the bracket cards

// Courts come only from the tournament's court count (set on the
// tournament) — IDs "1".."N" = each court's TrueVAR-Core court_id.
function newCourt(i) {
    const id = String(i + 1);
    const eq = courtEquipment[id] || {};
    return {
        id, label: `Court ${i + 1}`, vestNumbers: [],
        minGapBetweenSameAthlete: courtMinGap, ageOrder: courtAgeOrder,
        plexiCapable: !!eq.plexiCapable, allowedVestGen: eq.allowedVestGen || "any",
    };
}

// Per-court values the scheduler reads, refreshed from the settings.
function syncCourtsFromSettings() {
    courts.forEach(c => {
        const eq = courtEquipment[c.id] || {};
        c.minGapBetweenSameAthlete = courtMinGap;
        c.ageOrder = courtAgeOrder;
        c.plexiCapable = !!eq.plexiCapable;
        c.allowedVestGen = eq.allowedVestGen || "any";
    });
}

const KYORUGI_CONFIG_KEY = `truevar.kyorugiBuilder.${TOURNAMENT_ID}`;

function loadKyorugiConfig() {
    try {
        const s = JSON.parse(localStorage.getItem(KYORUGI_CONFIG_KEY) || "null");
        if (!s || typeof s !== "object") return;
        if (s.minGap >= 0) courtMinGap = s.minGap;
        if (s.ageOrder === "oldest_first" || s.ageOrder === "youngest_first") courtAgeOrder = s.ageOrder;
        if (["best", "finals_last", "end_in_time"].includes(s.orderMode)) orderMode = s.orderMode;
        if (s.endInTimeHours > 0) endInTimeHours = s.endInTimeHours;
        if (s.ageCourts && typeof s.ageCourts === "object") ageCourts = s.ageCourts;
        if (s.fightTimes && typeof s.fightTimes === "object") fightTimes = s.fightTimes;
        useEquipment = !!s.useEquipment;
        if (s.vestInventory && typeof s.vestInventory === "object") vestInventory = s.vestInventory;
        if (s.vestGenPolicy && typeof s.vestGenPolicy === "object") vestGenPolicy = s.vestGenPolicy;
        if (s.courtEquipment && typeof s.courtEquipment === "object") courtEquipment = s.courtEquipment;
        if (s.transferBufferSeconds >= 0) transferBufferSeconds = s.transferBufferSeconds;
        if (s.pssHitLevelSetId) selectedPssHitLevelSetId = s.pssHitLevelSetId;
    } catch (err) { /* storage unavailable or corrupt — defaults */ }
}

function saveKyorugiConfig() {
    syncCourtsFromSettings();
    try {
        localStorage.setItem(KYORUGI_CONFIG_KEY, JSON.stringify({
            minGap: courtMinGap, ageOrder: courtAgeOrder, orderMode, endInTimeHours, ageCourts, fightTimes,
            useEquipment, vestInventory, vestGenPolicy, courtEquipment, transferBufferSeconds,
            pssHitLevelSetId: selectedPssHitLevelSetId,
        }));
    } catch (err) { /* private mode — settings just won't persist */ }
}

function setCourtMinGap(value) {
    courtMinGap = Math.max(0, parseInt(value) || 0);
    saveKyorugiConfig();
}

function setCourtAgeOrder(value) {
    courtAgeOrder = value === "oldest_first" ? "oldest_first" : "youngest_first";
    saveKyorugiConfig();
}

function setOrderMode(value) {
    orderMode = value;
    saveKyorugiConfig();
    renderSchedulingSettings();
}

function setEndInTimeHours(value) {
    endInTimeHours = Math.max(0.5, parseFloat(value) || 3);
    saveKyorugiConfig();
}

function setUseEquipment(on) {
    useEquipment = !!on;
    saveKyorugiConfig();
    renderEquipmentToggle();
    renderVestList();
}

function setCourtEquipment(courtId, field, value) {
    courtEquipment[courtId] = { ...(courtEquipment[courtId] || {}), [field]: value };
    saveKyorugiConfig();
}

function setVestInventory(key, value) {
    vestInventory[key] = Math.max(0, parseInt(value) || 0);
    saveKyorugiConfig();
}

function setVestGenPolicy(ageCode, value) {
    vestGenPolicy[ageCode] = value;
    saveKyorugiConfig();
    renderVestList();
}

function setTransferBufferMinutes(value) {
    transferBufferSeconds = Math.max(0, parseInt(value) || 0) * 60;
    saveKyorugiConfig();
}

// ── Fight time per age division ──────────────────────────────────────
// The category setup's round / break time of the division (all its
// categories share it — it is set per age option).
function defaultTimesForAge(ageCode) {
    const cat = flatCategories.find(c => c.ageCode === ageCode);
    return { roundTime: (cat && cat.roundTime) || "02:00", breakTime: (cat && cat.breakTime) || "01:00" };
}

// Round / break time a category's fights actually use.
function effectiveTimes(cat) {
    if (!cat) return { roundTime: "02:00", breakTime: "01:00" };
    const o = fightTimes[cat.ageCode] || {};
    return { roundTime: o.roundTime || cat.roundTime, breakTime: o.breakTime || cat.breakTime };
}

// "1:30", "01:30", "90" (seconds) -> "01:30"; "" -> "" (= default); null if invalid.
function normalizeMinSec(value) {
    const v = String(value || "").trim();
    if (!v) return "";
    let secs;
    const m = /^(\d{1,2}):(\d{1,2})$/.exec(v);
    if (m && parseInt(m[2]) < 60) secs = parseInt(m[1]) * 60 + parseInt(m[2]);
    else if (/^\d+$/.test(v)) secs = parseInt(v);
    else return null;
    if (secs <= 0 || secs > 59 * 60) return null;
    return `${String(Math.floor(secs / 60)).padStart(2, "0")}:${String(secs % 60).padStart(2, "0")}`;
}

function setFightTime(ageCode, field, value) {
    const v = normalizeMinSec(value);
    if (v === null) {
        showFlash("Use minutes:seconds, e.g. 1:30.", true);
        renderFightTimes();
        return;
    }
    const o = { ...(fightTimes[ageCode] || {}) };
    if (!v || v === defaultTimesForAge(ageCode)[field]) delete o[field]; else o[field] = v;
    if (Object.keys(o).length) fightTimes[ageCode] = o; else delete fightTimes[ageCode];
    saveKyorugiConfig();
    renderFightTimes();
    if (generatedBrackets.length) showFlash("Fight time changed — generate again to apply it.");
}

function resetFightTimes(ageCode) {
    delete fightTimes[ageCode];
    saveKyorugiConfig();
    renderFightTimes();
    if (generatedBrackets.length) showFlash("Fight time changed — generate again to apply it.");
}

function renderFightTimes() {
    const el = document.getElementById("fightTimeList");
    if (!el) return;
    const ages = ageDivisions();
    const changed = ages.filter(a => fightTimes[a.code]).length;
    document.getElementById("fightTimeSummary").textContent =
        changed ? `${changed} division${changed === 1 ? "" : "s"} changed` : "category defaults";
    if (ages.length === 0) { el.innerHTML = `<p class="text-muted" style="font-size:0.8rem;">No categories with entries yet.</p>`; return; }
    el.innerHTML = ages.map(age => {
        const def = defaultTimesForAge(age.code);
        const o = fightTimes[age.code] || {};
        const input = field => `
            <input type="text" inputmode="numeric" class="bb-time-input ${o[field] ? "bb-time-input--changed" : ""}"
                value="${escapeAttr(o[field] || def[field])}" title="Default ${escapeAttr(def[field])}"
                onchange="setFightTime(${escapeAttr(JSON.stringify(age.code))}, '${field}', this.value)">`;
        return `
            <div class="bb-time-row">
                <span class="bb-sched-age-label">${escapeHtml(age.label)}</span>
                <label>Round ${input("roundTime")}</label>
                <label>Break ${input("breakTime")}</label>
                ${fightTimes[age.code]
                    ? `<button type="button" class="btn btn-ghost btn-sm" onclick="resetFightTimes(${escapeAttr(JSON.stringify(age.code))})">Default</button>`
                    : `<span class="text-muted" style="font-size:0.75rem;">default</span>`}
            </div>`;
    }).join("");
}

// ── Courts by age division (SOFT lock) ──────────────────────────────
// -> allowed court ids, or null when the division may use any court.
function allowedCourtIdsForAge(ageCode) {
    const ids = (ageCourts[ageCode] || []).filter(id => courts.some(c => c.id === id));
    return ids.length ? ids : null;
}

function toggleAgeCourt(ageCode, courtId, on) {
    const set = new Set(ageCourts[ageCode] || []);
    if (on) set.add(courtId); else set.delete(courtId);
    ageCourts[ageCode] = [...set];
    saveKyorugiConfig();
    renderAgeCourts();
}

function ageDivisions() {
    const seen = new Map();
    flatCategories
        .slice()
        .sort((a, b) => (a.ageIndex ?? 0) - (b.ageIndex ?? 0))
        .forEach(c => { if (c.ageCode && !seen.has(c.ageCode)) seen.set(c.ageCode, c.ageLabel || c.groupLabel || c.ageCode); });
    return [...seen].map(([code, label]) => ({ code, label }));
}

function renderAgeCourts() {
    const el = document.getElementById("ageCourtList");
    const ages = ageDivisions();
    if (ages.length === 0) { el.innerHTML = `<p class="text-muted" style="font-size:0.8rem;">No categories with entries yet.</p>`; return; }
    if (courts.length === 0) { el.innerHTML = `<p class="text-muted" style="font-size:0.8rem;">This tournament has no courts set.</p>`; return; }
    el.innerHTML = ages.map(age => {
        const allowed = allowedCourtIdsForAge(age.code);
        const chips = courts.map(c => {
            const on = !!allowed && allowed.includes(c.id);
            return `
                <label class="bb-chip ${on ? "bb-chip--on" : ""}">
                    <input type="checkbox" ${on ? "checked" : ""} onchange="toggleAgeCourt(${escapeAttr(JSON.stringify(age.code))}, ${escapeAttr(JSON.stringify(c.id))}, this.checked)">
                    ${escapeHtml(c.label)}
                </label>`;
        }).join("");
        return `
            <div class="bb-sched-age-row">
                <span class="bb-sched-age-label">${escapeHtml(age.label)}</span>
                ${chips}
                ${allowed ? "" : `<span class="text-muted" style="font-size:0.75rem;">any court</span>`}
            </div>`;
    }).join("");
}

function renderSchedulingSettings() {
    document.getElementById("courtMinGapInput").value = courtMinGap;
    document.getElementById("courtAgeOrderSelect").value = courtAgeOrder;
    document.querySelectorAll('input[name="orderMode"]').forEach(r => { r.checked = r.value === orderMode; });
    document.querySelectorAll(".bb-mode").forEach(el => el.classList.toggle("bb-mode--on", el.dataset.mode === orderMode));
    const hours = document.getElementById("endInTimeHoursInput");
    hours.value = endInTimeHours;
    hours.disabled = orderMode !== "end_in_time";
    renderAgeCourts();
}

function renderEquipmentToggle() {
    document.getElementById("useEquipmentInput").checked = useEquipment;
    document.getElementById("equipmentBody").classList.toggle("hidden", !useEquipment);
    document.getElementById("transferBufferInput").value = Math.round(transferBufferSeconds / 60);
}

async function init() {
    loadKyorugiConfig();
    loadCourtsLocal();  // no fetch — courts never touch Firestore
    await Promise.all([
        loadPssHitLevelSets(),
        loadPopulatedCategories(),
        BracketSheets.prepareAssets(), // logos + PDF font, so previews render synchronously
    ]);
    renderSchedulingSettings();
    renderFightTimes();
    renderEquipmentToggle();
    renderCourtsList();
    renderPssHitLevelSetSelect();
    renderVestList();
    renderVestInventory();
    renderVestGenPolicyList();
}

// LOCK #1 (rest gap) + bracket order — kyorugi only. A short pair is
// accepted only if the scheduler marked it relaxed (no other order
// possible); anything else blocks push.
function disciplineHardLockChecks(report, labelOf) {
    const scheduled = generatedMatches.filter(m => m.status !== "walkover" && m.courtId && m.queuePosition != null);
    // Problems also go onto their category's bracket card (report.byCategory).
    const onCard = (categoryCode, level, text) =>
        (report.byCategory[categoryCode] = report.byCategory[categoryCode] || []).push({ level, text });
    const relaxedPerCategory = {};

    // Structure — feeder before dependent, same court
    scheduled.forEach(m => {
        feederMatchesOf(m, matchById).forEach(f => {
            if (!f.courtId) return;
            if (f.courtId !== m.courtId || f.queuePosition >= m.queuePosition) {
                report.dependency.push(`${formatMatchNumber(m)} (${labelOf[m.categoryCode]}) runs before its feeder ${formatMatchNumber(f)}`);
                onCard(m.categoryCode, "bad", `${formatMatchNumber(m)} runs before its feeder ${formatMatchNumber(f)}`);
            }
        });
    });

    // LOCK #1 — a short pair is accepted only if the scheduler marked
    // it relaxed (no other order possible); anything else blocks push.
    findRestGapPairs().forEach(p => {
        const [first, later] = p.a.queuePosition <= p.b.queuePosition ? [p.a, p.b] : [p.b, p.a];
        const msg = `${formatMatchNumber(first)} → ${formatMatchNumber(later)}: ${Math.max(0, p.between)} fight(s) between, needs ${p.need}`;
        if (later.restGapRelaxed) {
            report.restGapRelaxed.push(msg);
            relaxedPerCategory[later.categoryCode] = (relaxedPerCategory[later.categoryCode] || 0) + 1;
        } else {
            report.restGap.push(msg);
            onCard(later.categoryCode, "bad", `Rest gap ${msg}`);
            if (first.categoryCode !== later.categoryCode) onCard(first.categoryCode, "bad", `Rest gap ${msg}`);
        }
    });
    // COURTS BY AGE (soft) — note a category outside its preferred courts.
    generatedBrackets.forEach(b => {
        const cat = flatCategories.find(c => c.code === b.categoryCode);
        const allowed = cat ? allowedCourtIdsForAge(cat.ageCode) : null;
        if (b.courtId && allowed && !allowed.includes(b.courtId)) {
            onCard(b.categoryCode, "note", `On ${(courtById(b.courtId) || {}).label || b.courtId}, outside the courts set for its age division`);
        }
    });

    // FINALS LAST (hard) — no final before another match of its court.
    if (orderMode === "finals_last") {
        courts.forEach(c => {
            const onCourt = scheduled.filter(m => m.courtId === c.id).sort((a, b) => a.queuePosition - b.queuePosition);
            const lastOther = onCourt.reduce((pos, m) => (isFinalMatch(m) ? pos : Math.max(pos, m.queuePosition)), -1);
            onCourt.filter(m => isFinalMatch(m) && m.queuePosition < lastOther).forEach(m => {
                const text = `Final ${formatMatchNumber(m)} runs before other matches of ${c.label} — finals must be last`;
                report.dependency.push(text);
                onCard(m.categoryCode, "bad", text);
            });
        });
    }

    // END IN TIME (soft) — first to last fight of a category, estimated
    // from each court's running time.
    if (orderMode === "end_in_time") {
        Object.entries(categoryTimeSpans()).forEach(([code, span]) => {
            const hours = (span.end - span.start) / 3600;
            if (hours > endInTimeHours) {
                onCard(code, "note", `Takes ~${hours.toFixed(1)} h from first to last fight (target ${endInTimeHours} h)`);
            }
        });
    }

    // Relaxed gaps are allowed (no other order was possible) — one amber line per category.
    Object.entries(relaxedPerCategory).forEach(([code, n]) =>
        onCard(code, "note", `${n} match${n === 1 ? "" : "es"} with less rest than ${courtMinGap} fight${courtMinGap === 1 ? "" : "s"} — no other order possible`));
}

function isFinalMatch(m) {
    const b = generatedBrackets.find(x => x.categoryCode === m.categoryCode);
    return !!b && m.round === b.rounds.length;
}

// categoryCode -> { start, end } in seconds from the court's first fight,
// each match taking its estimated duration (3 rounds + breaks + 1 min).
function categoryTimeSpans() {
    const spans = {};
    courts.forEach(c => {
        let clock = 0;
        generatedMatches
            .filter(m => m.status !== "walkover" && m.courtId === c.id && m.queuePosition != null)
            .sort((a, b) => a.queuePosition - b.queuePosition)
            .forEach(m => {
                const end = clock + estimateMatchDurationSecondsFromMatch(m);
                const s = spans[m.categoryCode] = spans[m.categoryCode] || { start: clock, end };
                s.end = end;
                clock = end;
            });
    });
    return spans;
}

// Kyorugi-only match fields (vests, plexi helmets, round timing,
// scheduling flags). Poomsae sends none of these.
function disciplineMatchFields(m) {
    return {
        pssSize: m.pssSize, hitLevel: m.hitLevel, pssHitLevelSetId: m.pssHitLevelSetId,
        roundTime: m.roundTime, breakTime: m.breakTime,
        resolvedVestGen: m.resolvedVestGen || null,
        requiresPlexiHelmet: !!m.requiresPlexiHelmet,
        scheduledWithRelaxedConstraints: !!m.scheduledWithRelaxedConstraints,
        restGapRelaxed: !!m.restGapRelaxed,
    };
}

// Full session-local equipment configuration, written to
// tournaments/{id}/meta/equipment in the same commit.
function disciplineEquipmentPayload() {
    return {
        courts: courts.map(c => ({
            id: c.id, label: c.label, vestNumbers: c.vestNumbers,
            minGapBetweenSameAthlete: c.minGapBetweenSameAthlete, ageOrder: c.ageOrder,
            plexiCapable: c.plexiCapable, allowedVestGen: c.allowedVestGen,
        })),
        orderMode,
        endInTimeHours: orderMode === "end_in_time" ? endInTimeHours : null,
        ageCourts,
        fightTimes,
        useEquipment,
        vestInventory,
        vestGenPolicy,
        transferBufferSeconds,
        assumedRoundsPerMatch,
        courtBalanceThreshold,
        pssHitLevelSetId: selectedPssHitLevelSetId,
    };
}

// Equipment card: per court only the plexi flag and the vest-gen lock.
function renderCourtsList() {
    const el = document.getElementById("courtsList");
    if (courts.length === 0) {
        el.innerHTML = `<p class="text-muted" style="padding: 0.5rem 0;">This tournament has no courts set.</p>`;
        return;
    }
    el.innerHTML = courts.map((c, i) => `
        <div class="bb-court-row bb-court-row--kyorugi">
            <strong>${escapeHtml(c.label)}</strong>
            <label class="bb-plexi-check">
                <input type="checkbox" ${c.plexiCapable ? "checked" : ""} onchange="setCourtEquipment('${c.id}', 'plexiCapable', this.checked)">
                Plexi
            </label>
            <select onchange="setCourtEquipment('${c.id}', 'allowedVestGen', this.value)">
                <option value="any" ${c.allowedVestGen === "any" || !c.allowedVestGen ? "selected" : ""}>Any gen</option>
                <option value="gen2" ${c.allowedVestGen === "gen2" ? "selected" : ""}>Gen2 only</option>
                <option value="gen3" ${c.allowedVestGen === "gen3" ? "selected" : ""}>Gen3 only</option>
            </select>
        </div>
    `).join("");
}

// ── PSS size / hit-level: multiple named reference sets, admin picks ──
// one at generation time (different providers, or the same provider's
// chart revised in a later year).
async function loadPssHitLevelSets() {
    try {
        const res = await fetch(`/api/sports/${TOURNAMENT_SPORT}/disciplines/${TOURNAMENT_DISCIPLINE}/pss-hit-level-sets`);
        const data = await res.json();
        pssHitLevelSets = data.sets || [];
        // Keep the table remembered for this tournament, if it still exists.
        if (!pssHitLevelSets.some(s => s.id === selectedPssHitLevelSetId)) {
            selectedPssHitLevelSetId = pssHitLevelSets.length > 0 ? pssHitLevelSets[0].id : null;
        }
    } catch (err) {
        console.error("Failed to load PSS hit-level sets", err);
        pssHitLevelSets = [];
        selectedPssHitLevelSetId = null;
    }
}

function renderPssHitLevelSetSelect() {
    const el = document.getElementById("pssSetSelect");
    if (pssHitLevelSets.length === 0) {
        el.innerHTML = `<option value="">No PSS hit-level tables uploaded</option>`;
        el.disabled = true;
        return;
    }
    el.disabled = false;
    el.innerHTML = pssHitLevelSets.map(s =>
        `<option value="${escapeAttr(s.id)}">${escapeHtml(s.label || s.id)}${s.provider ? ` (${escapeHtml(s.provider)}${s.year ? " " + s.year : ""})` : ""}</option>`
    ).join("");
    el.value = selectedPssHitLevelSetId;
}

function onPssSetChange() {
    selectedPssHitLevelSetId = document.getElementById("pssSetSelect").value || null;
    saveKyorugiConfig();
    renderVestList();
    renderVestInventory();
}

function currentPssHitLevels() {
    const set = pssHitLevelSets.find(s => s.id === selectedPssHitLevelSetId);
    return set ? (set.pssHitLevels || {}) : {};
}

// requiresPlexiHelmet lives on the SELECTED PSS SET document itself
// (keyed by age division code), not on the tournament's category
// schema. Looked up lazily since loadPssHitLevelSets and
// loadPopulatedCategories run concurrently in init().
function currentRequiresPlexiHelmetMap() {
    const set = pssHitLevelSets.find(s => s.id === selectedPssHitLevelSetId);
    return set ? (set.requiresPlexiHelmet || {}) : {};
}

function categoryRequiresPlexiHelmet(cat) {
    if (!cat) return false;
    return !!currentRequiresPlexiHelmetMap()[cat.ageCode];
}

// Tournament-local policy for which vest generation an age division
// should be told to use — "either" lets the scheduler pick whichever
// pool has room at assignment time (see checkVestAvailability).
function resolveVestGenPolicy(ageCode) {
    return vestGenPolicy[ageCode] || "either";
}

// Looks up pssSize/hitLevel for one leaf category by its weightIndex
// — the chosen set's array is index-parallel with the weight list.
function vestInfoFor(cat) {
    const rows = currentPssHitLevels()[`${cat.ageCode}|${cat.genderCode}`];
    if (!rows || cat.weightIndex == null) return null;
    const row = rows[cat.weightIndex];
    if (!row) return null;
    return { ...row, vestGenPolicy: resolveVestGenPolicy(cat.ageCode) };
}

// Read-only — PSS size/hit-level are derived automatically.
function renderVestList() {
    const el = document.getElementById("vestList");
    if (flatCategories.length === 0) {
        el.innerHTML = `<p class="text-muted" style="padding: 0.5rem 0;">No populated categories yet — register some athletes first.</p>`;
        return;
    }
    // An older PSS set without a requiresPlexiHelmet map silently
    // resolves every category to "doesn't need plexi" — surface that.
    const plexiMapMissing = Object.keys(currentRequiresPlexiHelmetMap()).length === 0;
    const warning = plexiMapMissing
        ? `<p style="color:#b91c1c; font-size:0.82rem; padding:0.4rem 0; border-bottom:1px solid #fecaca; margin-bottom:0.5rem;">
             ⚠ This PSS table has no plexi-helmet data — no category will get a plexi court.
           </p>`
        : "";
    el.innerHTML = warning + flatCategories.map(c => {
        const info = vestInfoFor(c);
        const plexi = categoryRequiresPlexiHelmet(c) ? ` · <span title="Requires plexi helmet">🪖 plexi</span>` : "";
        const display = info
            ? `PSS ${info.pssSize} · hit-level ${info.hitLevel}${useEquipment ? ` · gen: ${info.vestGenPolicy}` : ""}${plexi}`
            : `<span class="text-muted">no data</span>${plexi}`;
        return `
            <div class="bb-vest-row">
                <span>${escapeHtml(c.groupLabel)} · ${escapeHtml(c.label)}</span>
                <span>${display}</span>
            </div>
        `;
    }).join("");
}

// ══════════════════════════════════════════════════════════════════
// EQUIPMENT: vest inventory (by size+gen), vest gen policy, plexi
// helmets. Session-local. KYORUGI ONLY.
// ══════════════════════════════════════════════════════════════════
function allPssSizesInCurrentSet() {
    const sizes = new Set();
    Object.values(currentPssHitLevels()).forEach(rows => rows.forEach(r => sizes.add(r.pssSize)));
    return [...sizes].sort((a, b) => a - b);
}

function vestKey(pssSize, gen) { return `${pssSize}-${gen}`; }

function renderVestInventory() {
    const el = document.getElementById("vestInventoryList");
    const sizes = allPssSizesInCurrentSet();
    if (sizes.length === 0) {
        el.innerHTML = `<p class="text-muted" style="padding:0.4rem 0;">Select a PSS table above first.</p>`;
        return;
    }
    el.innerHTML = sizes.map(size => `
        <div class="bb-equip-row">
            <span style="font-weight:600; width:60px;">PSS ${size}</span>
            <label class="bb-field" style="flex:1;">
                <span>gen2 count</span>
                <input type="number" min="0" value="${vestInventory[vestKey(size, 'gen2')] || 0}"
                    onchange="setVestInventory('${vestKey(size, 'gen2')}', this.value)">
            </label>
            <label class="bb-field" style="flex:1;">
                <span>gen3 count</span>
                <input type="number" min="0" value="${vestInventory[vestKey(size, 'gen3')] || 0}"
                    onchange="setVestInventory('${vestKey(size, 'gen3')}', this.value)">
            </label>
        </div>
    `).join("");
}

function renderVestGenPolicyList() {
    const el = document.getElementById("vestGenPolicyList");
    const ageCodes = [...new Set(flatCategories.map(c => c.ageCode))];
    if (ageCodes.length === 0) {
        el.innerHTML = `<p class="text-muted" style="padding:0.4rem 0;">No populated categories yet.</p>`;
        return;
    }
    el.innerHTML = ageCodes.map(ageCode => {
        const label = (flatCategories.find(c => c.ageCode === ageCode) || {}).groupLabel || ageCode;
        const current = vestGenPolicy[ageCode] || "either";
        return `
            <div class="bb-vest-row">
                <span>${escapeHtml(label)} <span class="text-muted">(${escapeHtml(ageCode)})</span></span>
                <select onchange="setVestGenPolicy('${ageCode}', this.value)">
                    <option value="either" ${current === "either" ? "selected" : ""}>Either</option>
                    <option value="gen2" ${current === "gen2" ? "selected" : ""}>Gen2 only</option>
                    <option value="gen3" ${current === "gen3" ? "selected" : ""}>Gen3 only</option>
                </select>
            </div>
        `;
    }).join("");
}

// mm:ss -> seconds. Falls back to 2min on anything unparsable.
function parseMinSec(str) {
    const m = /^(\d+):(\d{2})$/.exec(str || "");
    return m ? parseInt(m[1]) * 60 + parseInt(m[2]) : 120;
}

// Rough duration for EQUIPMENT interval purposes only. Deliberately
// overestimates a little: better to hold a vest slightly too long
// than to double-book it.
function estimateMatchDurationSeconds(cat) {
    if (!cat) return 180;
    const times = effectiveTimes(cat);
    const round = parseMinSec(times.roundTime);
    const brk = parseMinSec(times.breakTime);
    return round * assumedRoundsPerMatch + brk * (assumedRoundsPerMatch - 1) + 60; // +60s callout/prep buffer
}

// Count-based interval tracker: how many UNITS of a resource key are
// in simultaneous use, not which physical vest.
function makeEquipmentTracker() {
    return { intervals: {}, plexiIntervals: [] };
}

// excludeCourtId: a court reusing its OWN previously-used vest never
// needs to wait out the transfer buffer — the buffer only matters
// when a DIFFERENT court wants the same size/gen.
function overlapCount(list, start, end, excludeCourtId) {
    return list.filter(iv => start < iv.end && end > iv.start && iv.courtId !== excludeCourtId).length;
}

// Returns { ok, resolvedGen, reason }. Tries gen3 first when policy is
// "either", then gen2. Two units needed (both corners wear one).
// allowedGens is the COURT's own hard vest-gen lock, intersected with
// the category's genPolicy.
function checkVestAvailability(tracker, pssSize, genPolicy, allowedGens, start, end, courtId) {
    const policyCandidates = genPolicy === "either" ? ["gen3", "gen2"] : [genPolicy];
    const candidates = policyCandidates.filter(g => allowedGens.includes(g));
    if (candidates.length === 0) {
        return { ok: false, reason: `this court is locked to a vest generation this category can't use` };
    }
    for (const gen of candidates) {
        const key = vestKey(pssSize, gen);
        const capacity = vestInventory[key] || 0;
        if (capacity < 2) continue;
        const used = overlapCount(tracker.intervals[key] || [], start, end, courtId);
        if (capacity - used >= 2) return { ok: true, resolvedGen: gen };
    }
    return { ok: false, reason: `no gen${candidates.length > 1 ? "2/3" : candidates[0].replace("gen", "")} size-${pssSize} VESTS free` };
}

// A court whose allowedVestGen is "any" supports every genPolicy.
// Otherwise the court's single locked gen must be usable by the category.
function courtSupportsGenPolicy(court, genPolicy) {
    if (!court.allowedVestGen || court.allowedVestGen === "any") return true;
    if (genPolicy === "either") return true;
    return court.allowedVestGen === genPolicy;
}

function reserveVest(tracker, pssSize, gen, start, end, courtId) {
    const key = vestKey(pssSize, gen);
    (tracker.intervals[key] = tracker.intervals[key] || []).push({ start, end, courtId });
}

// Same estimate as estimateMatchDurationSeconds, read off a match's
// own stamped roundTime/breakTime.
function estimateMatchDurationSecondsFromMatch(m) {
    const round = parseMinSec(m.roundTime);
    const brk = parseMinSec(m.breakTime);
    return round * assumedRoundsPerMatch + brk * (assumedRoundsPerMatch - 1) + 60;
}

// Re-checks vest/plexi availability against the CURRENT court +
// queuePosition layout — after generation and after every drag.
// Purely diagnostic: flags m.equipmentConflict, never moves anything.
// Simulates all courts in parallel, always advancing whichever court's
// clock is earliest.
// KYORUGI ONLY.
function revalidateEquipmentAfterManualEdit() {
    const tracker = makeEquipmentTracker();
    const courtClockSeconds = {};
    const queues = {};
    const pointer = {};
    courts.forEach(c => {
        courtClockSeconds[c.id] = 0;
        pointer[c.id] = 0;
        queues[c.id] = generatedMatches
            .filter(m => m.status !== "walkover" && m.courtId === c.id && m.queuePosition != null)
            .sort((a, b) => a.queuePosition - b.queuePosition);
    });

    generatedMatches.forEach(m => { delete m.equipmentConflict; });
    if (!useEquipment) return; // equipment scheduling off — nothing to check

    let remaining = Object.values(queues).reduce((n, q) => n + q.length, 0);
    while (remaining > 0) {
        let bestCourt = null;
        courts.forEach(c => {
            if (pointer[c.id] >= queues[c.id].length) return;
            if (bestCourt === null || courtClockSeconds[c.id] < courtClockSeconds[bestCourt.id]) bestCourt = c;
        });
        if (!bestCourt) break;

        const m = queues[bestCourt.id][pointer[bestCourt.id]];
        pointer[bestCourt.id]++;
        remaining--;

        const duration = estimateMatchDurationSecondsFromMatch(m);
        const start = courtClockSeconds[bestCourt.id];
        const end = start + duration + transferBufferSeconds;

        let conflict = null;
        if (m.pssSize != null) {
            // Re-check the SAME generation that was already resolved
            // (falling back to "either" if none).
            const allowedGens = (!bestCourt.allowedVestGen || bestCourt.allowedVestGen === "any") ? ["gen2", "gen3"] : [bestCourt.allowedVestGen];
            const vestCheck = checkVestAvailability(tracker, m.pssSize, m.resolvedVestGen || "either", allowedGens, start, end, bestCourt.id);
            if (!vestCheck.ok) {
                conflict = conflict ? `${conflict}; ${vestCheck.reason}` : vestCheck.reason;
            } else {
                reserveVest(tracker, m.pssSize, vestCheck.resolvedGen, start, end, bestCourt.id);
                m.resolvedVestGen = vestCheck.resolvedGen;
            }
        }
        if (conflict) m.equipmentConflict = conflict;

        courtClockSeconds[bestCourt.id] = end - transferBufferSeconds;
    }
}

function courtGap(courtId) {
    const c = courtById(courtId);
    return c ? Math.max(0, parseInt(c.minGapBetweenSameAthlete) || 0) : 0;
}

function feederMatchesOf(m, lookup) {
    return [m.blue, m.red]
        .filter(p => p && p.source && p.source.matchId)
        .map(p => lookup[p.source.matchId])
        .filter(f => f && f.status !== "walkover");
}

// m._possibleAthletes: every athleteId that could appear in m. Internal
// only — pushToFirebase maps explicit fields, so it is never sent.
function computePossibleAthletes(brackets) {
    const lookup = {};
    brackets.forEach(b => b.rounds.forEach(r => r.forEach(m => { lookup[m.matchId] = m; })));
    brackets.forEach(b => b.rounds.forEach(round => round.forEach(m => {
        const set = new Set();
        [m.blue, m.red].forEach(p => {
            if (!p) return;
            if (p.athleteIds && p.athleteIds.length > 0) p.athleteIds.forEach(id => set.add(id));
            else if (p.source && lookup[p.source.matchId] && lookup[p.source.matchId]._possibleAthletes) {
                lookup[p.source.matchId]._possibleAthletes.forEach(id => set.add(id));
            }
        });
        m._possibleAthletes = set;
    })));
}

// Returns the WORST (smallest between-minus-needed) violation of the
// rest gap for placing `match` at `slot`, or null if none.
function restGapViolation(match, courtId, slot, appearancesByAthlete) {
    const ids = match._possibleAthletes;
    if (!ids || ids.size === 0) return null;
    const ownGap = courtGap(courtId);
    let worst = null;
    for (const id of ids) {
        const list = appearancesByAthlete[id];
        if (!list) continue;
        for (const a of list) {
            if (a.matchId === match.matchId) continue;
            const need = Math.max(ownGap, courtGap(a.courtId));
            const between = Math.abs(slot - a.slot) - 1;
            if (between < need && (!worst || between - need < worst.between - worst.need)) {
                worst = { athleteId: id, otherMatchId: a.matchId, between, need };
            }
        }
    }
    return worst;
}

function recordAppearance(match, courtId, slot, appearancesByAthlete) {
    (match._possibleAthletes || new Set()).forEach(id => {
        (appearancesByAthlete[id] = appearancesByAthlete[id] || []).push({ matchId: match.matchId, courtId, slot });
    });
}

// A category's age for ordering. The schema's ageMin / ageMax can be
// ages (12, 14) or birth years (2012, 2014) — both become an age; the
// youngest age the division allows counts. Without numbers: ageIndex.
const AGE_REFERENCE_YEAR = new Date().getFullYear();
function categoryAgeValue(cat) {
    if (!cat) return 0;
    const ages = [cat.ageMin, cat.ageMax]
        .map(v => parseFloat(v))
        .filter(v => !isNaN(v))
        .map(v => (v >= 1900 ? AGE_REFERENCE_YEAR - v : v));
    return ages.length ? Math.min(...ages) : (cat.ageIndex ?? 0);
}

function buildCategoryMeta(brackets) {
    const meta = {};
    brackets.forEach(b => {
        const cat = flatCategories.find(c => c.code === b.categoryCode);
        const info = cat ? vestInfoFor(cat) : null;
        const genPolicy = info ? info.vestGenPolicy : "either";
        meta[b.categoryCode] = {
            // Vest-generation court locks only matter with equipment scheduling on.
            eligibleCourtIds: courts.filter(c => !useEquipment || info == null || courtSupportsGenPolicy(c, genPolicy)).map(c => c.id),
            ageCode: cat ? cat.ageCode : null,
            age: categoryAgeValue(cat),
            pssSize: info ? info.pssSize : null,
            genPolicy,
            requiresPlexiHelmet: useEquipment && categoryRequiresPlexiHelmet(cat),
            durationSeconds: estimateMatchDurationSeconds(cat),
            homeCourtId: null,
        };
    });
    return meta;
}

// LOCK #3: one court per category. Pinned categories (dragged to a
// court by staff) go first; the rest by LPT on fight count.
function assignCategoriesToCourts(brackets, categoryMeta) {
    const load = {};
    courts.forEach(c => { load[c.id] = 0; });
    const unassignable = [];

    const items = brackets.map(b => ({
        b, meta: categoryMeta[b.categoryCode],
        count: b.rounds.reduce((s, r) => s + r.filter(m => m.status !== "walkover").length, 0),
    })).filter(x => x.count > 0);

    const place = (x, court) => { x.meta.homeCourtId = court.id; x.b.courtId = court.id; load[court.id] += x.count; };

    const free = [];
    items.forEach(x => {
        const pinId = categoryCourtPins[x.b.categoryCode];
        const pinned = pinId && x.meta.eligibleCourtIds.includes(pinId) ? courtById(pinId) : null;
        if (pinned) place(x, pinned); else free.push(x);
    });

    free.sort((a, b) => b.count - a.count);
    free.forEach(x => {
        let eligible = courts.filter(c => x.meta.eligibleCourtIds.includes(c.id));
        if (eligible.length === 0) { x.b.courtId = null; unassignable.push(x.b); return; }
        // SOFT lock: the courts ticked for this age division, unless none of them can take it.
        const preferred = allowedCourtIdsForAge(x.meta.ageCode);
        if (preferred) {
            const inPreferred = eligible.filter(c => preferred.includes(c.id));
            if (inPreferred.length) eligible = inPreferred;
        }
        let best = null, bestScore = Infinity;
        eligible.forEach(c => {
            let score = load[c.id];
            if (x.meta.requiresPlexiHelmet && !c.plexiCapable) score += courtBalanceThreshold;
            if (score < bestScore) { best = c; bestScore = score; }
        });
        place(x, best);
    });
    return { load, unassignable };
}

function checkEquipmentFor(meta, court, tracker, start) {
    const end = start + meta.durationSeconds + transferBufferSeconds;
    let resolvedGen = null;
    if (useEquipment && meta.pssSize != null) {
        const allowedGens = (!court.allowedVestGen || court.allowedVestGen === "any") ? ["gen2", "gen3"] : [court.allowedVestGen];
        const v = checkVestAvailability(tracker, meta.pssSize, meta.genPolicy, allowedGens, start, end, court.id);
        if (!v.ok) return { ok: false, reason: v.reason };
        resolvedGen = v.resolvedGen;
    }
    return { ok: true, start, end, resolvedGen };
}

function generateCourtOrdering(brackets) {
    const lookup = {};
    brackets.forEach(b => b.rounds.forEach(r => r.forEach(m => { lookup[m.matchId] = m; })));
    computePossibleAthletes(brackets);

    // Re-runnable (moveCategoryToCourt calls this again) — start clean.
    brackets.forEach(b => b.rounds.forEach(r => r.forEach(m => {
        m.courtId = null; m.queuePosition = null;
        delete m.scheduledWithRelaxedConstraints; delete m.unassignedReason;
        delete m.resolvedVestGen; delete m.equipmentConflict; delete m.restGapRelaxed;
    })));

    const categoryMeta = buildCategoryMeta(brackets);
    const { load, unassignable } = assignCategoriesToCourts(brackets, categoryMeta);

    const unassigned = [];
    unassignable.forEach(b => b.rounds.forEach(r => r.forEach(m => {
        if (m.status === "walkover") return;
        m.unassignedReason = "no court supports this category's required vest generation";
        unassigned.push(m);
    })));

    // depth = how many rounds still come AFTER this match in its
    // bracket. Scheduling deeper matches first (critical path) is what
    // lets a semi-final run early enough that its final can follow
    // with a proper rest gap, instead of the court having to wait.
    const pending = {};
    courts.forEach(c => { pending[c.id] = []; });
    brackets.forEach(b => {
        const meta = categoryMeta[b.categoryCode];
        if (!meta.homeCourtId || !pending[meta.homeCourtId]) return;
        const single = b.rounds.flat().filter(m => m.status !== "walkover").length === 1 ? 1 : 0;
        b.rounds.forEach((round, roundIdx) => round.forEach(m => {
            if (m.status !== "walkover") {
                m._isFinal = roundIdx === b.rounds.length - 1; // internal — not pushed
                pending[meta.homeCourtId].push({ match: m, meta, roundIdx, depth: b.rounds.length - 1 - roundIdx, isFinal: m._isFinal, single });
            }
        }));
    });
    const ageCmp = (a, b) => (courtAgeOrder === "youngest_first" ? a.meta.age - b.meta.age : b.meta.age - a.meta.age);
    const catCmp = (a, b) => (a.match.categoryCode === b.match.categoryCode ? 0 : a.match.categoryCode < b.match.categoryCode ? -1 : 1);
    courts.forEach(c => pending[c.id].sort((a, b) => {
        if (orderMode === "end_in_time") {
            // Category by category (age order), each in round order. One-fight
            // categories go last: they can't run late themselves, and at the
            // end of the day they are what the last big categories alternate
            // with, so their athletes still get their rest.
            return (a.single - b.single) || ageCmp(a, b) || catCmp(a, b) || a.roundIdx - b.roundIdx || a.match.matchNumber - b.match.matchNumber;
        }
        // Best placing / finals last (all SOFT): critical path, then age
        // order, then round, then a stable tie-break.
        if (a.depth !== b.depth) return b.depth - a.depth;
        return ageCmp(a, b) || a.roundIdx - b.roundIdx || catCmp(a, b) || a.match.matchNumber - b.match.matchNumber;
    }));
    // Base preference order, kept for the end-in-time re-sort below.
    courts.forEach(c => pending[c.id].forEach((p, i) => { p.baseRank = i; }));
    const categoryStart = {}; // categoryCode -> clock (s) of its first fight — end-in-time deadlines

    const tracker = makeEquipmentTracker();
    const appearances = {};
    const clock = {}, slot = {};
    courts.forEach(c => { clock[c.id] = 0; slot[c.id] = 0; });

    let remaining = courts.reduce((n, c) => n + pending[c.id].length, 0);
    let placedCount = 0;

    // NO HOLDS: every tick, every court with work left takes its next
    // match immediately. Choice per court:
    //   1. rest gap OK + equipment free      -> normal
    //   2. rest gap OK, equipment not free   -> equipment relaxed
    //   3. nothing satisfies the rest gap    -> least-bad option,
    //      marked restGapRelaxed (only when no other order exists)
    while (remaining > 0) {
        let placedThisTick = false;
        for (const court of courts) {
            const list = pending[court.id];
            if (list.length === 0) continue;
            const t = slot[court.id];

            // End in time (SOFT): categories already running come first,
            // the one whose deadline is nearest first; a new category only
            // starts when none of them has a match that may go now.
            if (orderMode === "end_in_time") {
                const deadline = p => (p.match.categoryCode in categoryStart ? categoryStart[p.match.categoryCode] : Infinity);
                list.sort((a, b) => deadline(a) - deadline(b) || a.baseRank - b.baseRank);
            }
            // Finals last (HARD): no final while this court has other matches left.
            const finalsBlocked = orderMode === "finals_last" && list.some(p => !p.isFinal);

            let restOk = -1, restOkEquip = -1, equipResult = null;
            let fallback = -1, fallbackSlack = -Infinity, fallbackInfo = null;
            for (let i = 0; i < list.length; i++) {
                const cand = list[i];
                if (finalsBlocked && cand.isFinal) continue;
                const feedersDone = feederMatchesOf(cand.match, lookup)
                    .every(f => f.queuePosition != null && f.courtId === court.id);
                if (!feedersDone) continue;

                const v = restGapViolation(cand.match, court.id, t, appearances);
                if (!v) {
                    if (restOk === -1) restOk = i;
                    const eq = checkEquipmentFor(cand.meta, court, tracker, clock[court.id]);
                    if (eq.ok) { restOkEquip = i; equipResult = eq; break; }
                    continue;
                }
                const slack = v.between - v.need;
                if (slack > fallbackSlack) { fallback = i; fallbackSlack = slack; fallbackInfo = v; }
            }

            let pickIdx = -1, restRelaxed = null;
            if (restOkEquip !== -1) pickIdx = restOkEquip;
            else if (restOk !== -1) pickIdx = restOk;
            else if (fallback !== -1) { pickIdx = fallback; restRelaxed = fallbackInfo; }
            if (pickIdx === -1) continue; // nothing feeder-ready (can't happen within one court's own categories)

            const cand = list.splice(pickIdx, 1)[0];
            const m = cand.match;
            if (!equipResult || pickIdx !== restOkEquip) {
                const eq = checkEquipmentFor(cand.meta, court, tracker, clock[court.id]);
                equipResult = eq.ok ? eq : null;
            }

            m.courtId = court.id;
            m.queuePosition = t;
            recordAppearance(m, court.id, t, appearances);
            if (restRelaxed) m.restGapRelaxed = { between: Math.max(0, restRelaxed.between), need: restRelaxed.need };

            if (equipResult) {
                if (equipResult.resolvedGen) {
                    reserveVest(tracker, cand.meta.pssSize, equipResult.resolvedGen, equipResult.start, equipResult.end, court.id);
                    m.resolvedVestGen = equipResult.resolvedGen;
                }
            } else if (useEquipment && cand.meta.pssSize != null) {
                m.scheduledWithRelaxedConstraints = true; // equipment not free at this slot
            }

            if (!(m.categoryCode in categoryStart)) categoryStart[m.categoryCode] = clock[court.id];
            clock[court.id] += cand.meta.durationSeconds;
            slot[court.id]++;
            remaining--;
            placedCount++;
            placedThisTick = true;
        }
        if (!placedThisTick) break; // safety — should be unreachable
    }

    courts.forEach(c => pending[c.id].forEach(p => {
        p.match.unassignedReason = "could not be ordered (feeder missing)";
        unassigned.push(p.match);
    }));

    // The greedy pass can box itself in near the end of a court's day.
    // Repair: move single matches to other positions whenever that
    // strictly reduces missing rest. Positions stay back to back.
    improveCourtOrders(brackets, lookup);
    const allMatches = [];
    brackets.forEach(b => b.rounds.forEach(r => r.forEach(m => allMatches.push(m))));
    syncRestGapRelaxedFlags(findRestGapPairs(allMatches));

    return { placedCount, unassigned, courtLoad: load };
}

// Missing rest for one court's order, in "athlete-fights short":
// every (possible) athlete whose consecutive appearances are closer
// than the gap adds (need - between). Appearances on other courts
// are fixed and passed in as `external`.
function courtOrderCost(order, courtId, external) {
    const gapHere = courtGap(courtId);
    const last = {};
    let cost = 0;
    for (let pos = 0; pos < order.length; pos++) {
        for (const id of order[pos]._possibleAthletes || []) {
            if (id in last) {
                const between = pos - last[id] - 1;
                if (between < gapHere) cost += gapHere - between;
            }
            const ext = external[id];
            if (ext) for (const a of ext) {
                const need = Math.max(gapHere, courtGap(a.courtId));
                const between = Math.abs(pos - a.slot) - 1;
                if (between < need) cost += need - between;
            }
            last[id] = pos;
        }
    }
    return cost;
}

// END IN TIME (soft): minutes by which this court's categories run past
// the target span, scaled so that ALL of it stays below one fight of
// missing rest — the rest gap (hard) always wins; among orders with the
// same rest, the more compact one wins.
function spanPenalty(order) {
    if (orderMode !== "end_in_time") return 0;
    const target = endInTimeHours * 3600;
    const spans = {};
    let clock = 0;
    for (const m of order) {
        const end = clock + estimateMatchDurationSecondsFromMatch(m);
        const s = spans[m.categoryCode] = spans[m.categoryCode] || { start: clock, end };
        s.end = end;
        clock = end;
    }
    let overMinutes = 0;
    Object.values(spans).forEach(s => { overMinutes += Math.max(0, s.end - s.start - target) / 60; });
    return Math.min(0.9, overMinutes / 100000);
}

function improveCourtOrders(brackets, lookup) {
    const all = [];
    brackets.forEach(b => b.rounds.forEach(r => r.forEach(m => { if (m.status !== "walkover" && m.courtId) all.push(m); })));
    const dependents = {};
    all.forEach(m => feederMatchesOf(m, lookup).forEach(f => { (dependents[f.matchId] = dependents[f.matchId] || []).push(m); }));

    const deadline = Date.now() + 1500; // total budget across all courts
    courts.forEach(court => {
        let order = all.filter(m => m.courtId === court.id).sort((a, b) => a.queuePosition - b.queuePosition);
        if (order.length < 3) return;

        const external = {};
        all.filter(m => m.courtId !== court.id).forEach(m => (m._possibleAthletes || []).forEach(id => {
            (external[id] = external[id] || []).push({ slot: m.queuePosition, courtId: m.courtId });
        }));

        const costOf = o => courtOrderCost(o, court.id, external) + spanPenalty(o);
        let cost = costOf(order);
        let improved = true;
        // End in time: each pass applies only the single best move of the
        // whole court (the same rest fix can come from several matches —
        // take the one that keeps categories most compact). The other modes
        // keep the original first-improvement pass.
        const globalBest = orderMode === "end_in_time";
        let passBest = null;
        while (improved && cost > 0 && Date.now() < deadline) {
            improved = false;
            passBest = null;
            for (let i = 0; i < order.length && cost > 0 && Date.now() < deadline; i++) {
                const m = order[i];
                const rest = order.slice(0, i).concat(order.slice(i + 1));
                const idx = {};
                rest.forEach((x, k) => { idx[x.matchId] = k; });
                // m must go after all its feeders and before all its dependents
                let lo = 0, hi = rest.length;
                feederMatchesOf(m, lookup).forEach(f => { if (idx[f.matchId] != null) lo = Math.max(lo, idx[f.matchId] + 1); });
                (dependents[m.matchId] || []).forEach(d => { if (idx[d.matchId] != null) hi = Math.min(hi, idx[d.matchId]); });
                if (orderMode === "finals_last") {
                    // Finals stay one block at the end of the court.
                    const firstFinal = rest.findIndex(x => x._isFinal);
                    if (m._isFinal) lo = Math.max(lo, firstFinal === -1 ? rest.length : firstFinal);
                    else if (firstFinal !== -1) hi = Math.min(hi, firstFinal);
                }
                let bestJ = -1, bestCost = cost;
                for (let j = lo; j <= hi; j++) {
                    if (j === i) continue;
                    const cand = rest.slice(0, j).concat([m], rest.slice(j));
                    const c = costOf(cand);
                    if (c < bestCost) { bestCost = c; bestJ = j; }
                }
                if (bestJ === -1) continue;
                if (globalBest) {
                    // Remember the best move of the whole pass, apply it after.
                    if (!passBest || bestCost < passBest.cost) passBest = { cost: bestCost, order: rest.slice(0, bestJ).concat([m], rest.slice(bestJ)) };
                } else {
                    order = rest.slice(0, bestJ).concat([m], rest.slice(bestJ));
                    cost = bestCost;
                    improved = true;
                }
            }
            if (globalBest && passBest) {
                order = passBest.order;
                cost = passBest.cost;
                improved = true;
            }
        }
        order.forEach((m, k) => { m.queuePosition = k; });
    });
}

// Every consecutive pair of appearances of the same (possible) athlete
// that is closer than the required gap. Keyed unordered, deduped to
// the tightest pair. Used by the checker and by drag-and-drop.
function findRestGapPairs(matchList) {
    if (!matchList) computePossibleAthletes(generatedBrackets);
    const scheduled = (matchList || generatedMatches).filter(m => m.status !== "walkover" && m.courtId && m.queuePosition != null);
    const byAthlete = {};
    scheduled.forEach(m => (m._possibleAthletes || new Set()).forEach(id => {
        (byAthlete[id] = byAthlete[id] || []).push(m);
    }));
    const pairs = {};
    Object.values(byAthlete).forEach(list => {
        list.sort((a, b) => a.queuePosition - b.queuePosition);
        for (let i = 1; i < list.length; i++) {
            const a = list[i - 1], b = list[i];
            const between = b.queuePosition - a.queuePosition - 1;
            const need = Math.max(courtGap(a.courtId), courtGap(b.courtId));
            if (between >= need) continue;
            const key = [a.matchId, b.matchId].sort().join("|");
            if (!pairs[key] || between < pairs[key].between) pairs[key] = { key, a, b, between, need };
        }
    });
    return Object.values(pairs);
}

// After an accepted drag, the relaxed flag belongs on whichever match
// is now the LATER one of each remaining (pre-existing) short pair.
function syncRestGapRelaxedFlags(pairs) {
    generatedMatches.forEach(m => { delete m.restGapRelaxed; });
    pairs.forEach(p => {
        const later = p.a.queuePosition > p.b.queuePosition ? p.a : p.b;
        const prev = later.restGapRelaxed;
        if (!prev || p.between < prev.between) later.restGapRelaxed = { between: Math.max(0, p.between), need: p.need };
    });
}

// Dragging a match to ANOTHER court moves its whole category there
// (lock #3) and re-runs the scheduler with that category pinned.
function moveCategoryToCourt(categoryCode, courtId) {
    const bracket = generatedBrackets.find(b => b.categoryCode === categoryCode);
    const court = courtById(courtId);
    if (!bracket || !court) { renderCourtColumns(); return; }

    const cat = flatCategories.find(c => c.code === categoryCode);
    const info = cat ? vestInfoFor(cat) : null;
    if (useEquipment && info && !courtSupportsGenPolicy(court, info.vestGenPolicy)) {
        showFlash(`${court.label} is locked to a vest generation ${bracket.categoryLabel} can't use.`, true);
        renderCourtColumns();
        return;
    }
    if (!confirm(`A category runs on one court only. Move ALL of "${bracket.categoryLabel}" to ${court.label}?\n\nCourt order will be recomputed — manual reordering is lost.`)) {
        renderCourtColumns();
        return;
    }
    categoryCourtPins[categoryCode] = courtId;
    lastOrderingResult = generateCourtOrdering(generatedBrackets);
    computeMatchNumbers();
    revalidateEquipmentAfterManualEdit();
    rebuildMatchById();
    refreshHardLockReport();
    renderCourtColumns();
    renderBracketsPreview();
}

function dependencyOrderViolation(orderedCourtMatches) {
    const idx = {};
    orderedCourtMatches.forEach((m, i) => { idx[m.matchId] = i; });
    for (const m of orderedCourtMatches) {
        for (const f of feederMatchesOf(m, matchById)) {
            if (idx[f.matchId] != null && idx[f.matchId] > idx[m.matchId]) {
                return `Match ${formatMatchNumber(m)} can't run before its feeder ${formatMatchNumber(f)}.`;
            }
        }
    }
    return null;
}

// KYORUGI fight numbers: court ordinal * 100 + 1-indexed position in
// that court's queue.
function computeMatchNumbers() {
    courts.forEach((court, courtIdx) => {
        const ordinal = courtIdx + 1;
        const courtMatches = generatedMatches
            .filter(m => m.courtId === court.id && m.queuePosition != null)
            .sort((a, b) => a.queuePosition - b.queuePosition);
        courtMatches.forEach((m, i) => { m.displayNumber = ordinal * 100 + (i + 1); });
    });
}

async function generateEverything() {
    if (!ensureReadyToGenerate()) return;
    if (!selectedPssHitLevelSetId) {
        showFlash("No PSS hit-level table selected — upload one via upload_pss_hitlevels.py first.", true);
        return;
    }

    await buildAllBrackets({
        categories: flatCategories,
        systemKey: "single_elimination",
        build: (cat, seeded) => generateSingleElimination(cat.code, seeded, WT_PLACEMENT),
        decorateMatch: (m, cat) => {
            const times = effectiveTimes(cat); // fight-time card overrides, pushed with the match
            m.roundTime = times.roundTime;
            m.breakTime = times.breakTime;
            const vestInfo = vestInfoFor(cat);
            m.pssSize = vestInfo ? vestInfo.pssSize : null;
            m.hitLevel = vestInfo ? vestInfo.hitLevel : null;
            m.pssHitLevelSetId = selectedPssHitLevelSetId;
            m.requiresPlexiHelmet = categoryRequiresPlexiHelmet(cat);
        },
        extraBracketFields: () => ({ pssHitLevelSetId: selectedPssHitLevelSetId, durationSeconds: null }),
    });

    const orderingResult = generateCourtOrdering(generatedBrackets);
    lastOrderingResult = orderingResult;
    computeMatchNumbers();
    revalidateEquipmentAfterManualEdit();
    rebuildMatchById();
    const lockReport = refreshHardLockReport();

    showGenerationResults([], lockReport);
}

// ── Rendering: court columns with drag-and-drop ─────────────────────
let draggedMatchId = null;

function renderCourtColumns() {
    const el = document.getElementById("courtColumns");

    el.innerHTML = courts.map(court => {
        const matches = generatedMatches
            .filter(m => m.courtId === court.id && m.queuePosition != null)
            .sort((a, b) => a.queuePosition - b.queuePosition);
        const body = matches.map(m => renderCourtMatchCard(m)).join("");
        return `
            <div class="bb-court-column" data-court-id="${court.id}"
                ondragover="onColumnDragOver(event, this)" ondragleave="onColumnDragLeave(event, this)" ondrop="onColumnDrop(event, this)">
                <div class="bb-court-column-header">${escapeHtml(court.label)} <span class="text-muted" style="font-weight:400;">· ${matches.length} fights</span></div>
                <div class="bb-court-column-body">
                    ${body || `<p class="text-muted" style="font-size:0.82rem; padding: 0.5rem 0;">No matches assigned.</p>`}
                </div>
            </div>
        `;
    }).join("");

    // Only matches that got NO court are listed here — equipment conflicts
    // and relaxed rest gaps are visible on the match cards themselves.
    const unassignedEl = document.getElementById("unassignedWarning");
    const unassignedMatches = generatedMatches.filter(m => m.status !== "walkover" && !m.courtId);
    if (unassignedMatches.length > 0) {
        unassignedEl.classList.remove("hidden");
        const reasons = [...new Set(unassignedMatches.map(m => m.unassignedReason || "no eligible court"))];
        unassignedEl.innerHTML = `<p style="color:#b91c1c; font-size:0.85rem;">
                ${unassignedMatches.length} match(es) couldn't be scheduled — ${escapeHtml(reasons.join("; "))}.</p>`;
    } else {
        unassignedEl.classList.add("hidden");
    }
}

// A solo cut-off match has no red corner — the card shows "<name> — solo".
function renderCourtMatchCard(m) {
    const bracket = generatedBrackets.find(b => b.categoryCode === m.categoryCode);
    const n1 = participantLabel(bracket.entries, m.blue);
    const n2 = m.red ? participantLabel(bracket.entries, m.red) : null;
    const badge = m.status === "pending" ? `<span class="badge badge-grey">pending</span>` : "";
    const equipBadge = m.resolvedVestGen ? `<span class="badge badge-grey">${escapeHtml(m.resolvedVestGen)}</span>` : "";
    const plexiBadge = m.requiresPlexiHelmet ? `<span class="badge badge-grey">plexi</span>` : "";
    const relaxedBadge = m.scheduledWithRelaxedConstraints ? `<span class="badge" style="background:#fef3c7; color:#b45309;" title="Placed without free equipment">equip relaxed</span>` : "";
    const restBadge = m.restGapRelaxed
        ? `<span class="badge" style="background:#fef3c7; color:#b45309;" title="Only ${m.restGapRelaxed.between} fight(s) of rest before this match (court minimum ${m.restGapRelaxed.need}) — no other order was possible">⚠ rest ${m.restGapRelaxed.between}/${m.restGapRelaxed.need}</span>`
        : "";
    const conflictBadge = m.equipmentConflict
        ? `<span class="badge" style="background:#fee2e2; color:#b91c1c;" title="${escapeAttr(m.equipmentConflict)}">⚠ ${m.equipmentConflict.toUpperCase().includes("VEST") && m.equipmentConflict.toUpperCase().includes("HELMET") ? "vest+helmet" : m.equipmentConflict.toUpperCase().includes("HELMET") ? "helmet" : "vest"}</span>`
        : "";
    const title = n2 ? `${escapeHtml(n1)} vs ${escapeHtml(n2)}` : `${escapeHtml(n1)} <span class="text-muted">— solo</span>`;
    return `
        <div class="bb-court-match" draggable="true" data-match-id="${m.matchId}"
            ondragstart="onMatchDragStart(event, this)" ondragend="onMatchDragEnd(event, this)">
            <div class="text-muted" style="font-size:0.72rem;">${formatMatchNumber(m)} · ${m.roundPhase ? escapeHtml(m.roundPhase) + " · " : ""}${escapeHtml(bracket.categoryLabel)} ${badge} ${equipBadge} ${plexiBadge} ${relaxedBadge} ${restBadge} ${conflictBadge}</div>
            <div style="font-size:0.88rem; font-weight:600;">${title}</div>
        </div>
    `;
}

function onMatchDragStart(event, el) {
    draggedMatchId = el.dataset.matchId;
    el.classList.add("bb-court-match--dragging");
}

function onMatchDragEnd(event, el) {
    el.classList.remove("bb-court-match--dragging");
    removeDropIndicator();
    document.querySelectorAll(".bb-court-column--drop-target").forEach(c => c.classList.remove("bb-court-column--drop-target"));
}

let dropIndicatorEl = null;

function ensureDropIndicator() {
    if (!dropIndicatorEl) {
        dropIndicatorEl = document.createElement("div");
        dropIndicatorEl.className = "bb-drop-indicator";
    }
    return dropIndicatorEl;
}

function removeDropIndicator() {
    if (dropIndicatorEl && dropIndicatorEl.parentNode) dropIndicatorEl.parentNode.removeChild(dropIndicatorEl);
}

// Shared by both the live dragover preview and the actual drop.
function computeDropIndex(bodyEl, clientY) {
    const cards = [...bodyEl.querySelectorAll(".bb-court-match")];
    let dropIndex = cards.length;
    for (let i = 0; i < cards.length; i++) {
        const rect = cards[i].getBoundingClientRect();
        if (clientY < rect.top + rect.height / 2) { dropIndex = i; break; }
    }
    return { dropIndex, cards };
}

function onColumnDragOver(event, columnEl) {
    event.preventDefault();
    if (!draggedMatchId) return;

    const bodyEl = columnEl.querySelector(".bb-court-column-body");
    const { dropIndex, cards } = computeDropIndex(bodyEl, event.clientY);

    const indicator = ensureDropIndicator();
    if (dropIndex >= cards.length) {
        bodyEl.appendChild(indicator);
    } else {
        bodyEl.insertBefore(indicator, cards[dropIndex]);
    }

    document.querySelectorAll(".bb-court-column--drop-target").forEach(c => {
        if (c !== columnEl) c.classList.remove("bb-court-column--drop-target");
    });
    columnEl.classList.add("bb-court-column--drop-target");
}

function onColumnDragLeave(event, columnEl) {
    if (!columnEl.contains(event.relatedTarget)) {
        columnEl.classList.remove("bb-court-column--drop-target");
    }
}

function onColumnDrop(event, columnEl) {
    event.preventDefault();
    columnEl.classList.remove("bb-court-column--drop-target");
    removeDropIndicator();
    if (!draggedMatchId) return;
    const targetCourtId = columnEl.dataset.courtId;
    const moved = generatedMatches.find(m => m.matchId === draggedMatchId);
    draggedMatchId = null;
    if (!moved) return;

    // LOCK #3: a single match can't leave its category's court.
    if (moved.courtId !== targetCourtId) {
        moveCategoryToCourt(moved.categoryCode, targetCourtId);
        return;
    }

    const bodyEl = columnEl.querySelector(".bb-court-column-body");
    const { dropIndex } = computeDropIndex(bodyEl, event.clientY);

    const columnMatches = generatedMatches
        .filter(m => m.courtId === targetCourtId && m.matchId !== moved.matchId && m.queuePosition != null)
        .sort((a, b) => a.queuePosition - b.queuePosition);
    columnMatches.splice(dropIndex, 0, moved);

    const depError = dependencyOrderViolation(columnMatches);
    if (depError) { showFlash(depError, true); renderCourtColumns(); return; }
    if (orderMode === "finals_last") {
        const firstFinal = columnMatches.findIndex(isFinalMatch);
        if (firstFinal !== -1 && columnMatches.slice(firstFinal).some(m => !isFinalMatch(m))) {
            showFlash("Finals must stay at the end of the court.", true);
            renderCourtColumns();
            return;
        }
    }

    // LOCK #1 on drags: reject any drop that creates a new short rest
    // pair or makes an existing (already relaxed) one shorter.
    const before = {};
    findRestGapPairs().forEach(p => { before[p.key] = p.between; });
    const previous = columnMatches.map(m => [m, m.queuePosition]);

    columnMatches.forEach((m, i) => { m.queuePosition = i; }); // back to back, no holds

    const after = findRestGapPairs();
    const worse = after.find(p => !(p.key in before) || p.between < before[p.key]);
    if (worse) {
        previous.forEach(([m, pos]) => { m.queuePosition = pos; });
        const [first, later] = worse.a.queuePosition <= worse.b.queuePosition ? [worse.a, worse.b] : [worse.b, worse.a];
        showFlash(`Drop rejected — ${formatMatchNumber(first)} and ${formatMatchNumber(later)} would share an athlete with only ${Math.max(0, worse.between)} fight(s) of rest (needs ${worse.need}).`, true);
        renderCourtColumns();
        return;
    }
    syncRestGapRelaxedFlags(after);

    computeMatchNumbers();
    revalidateEquipmentAfterManualEdit();
    refreshHardLockReport();
    renderCourtColumns();
    renderBracketsPreview(); // "101 Winner" labels may reference a match whose number just changed
}

init();