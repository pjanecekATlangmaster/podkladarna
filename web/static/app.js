/* Lokalizace: katalog vkládá server do stránky (window.I18N, app/i18n.py). Bez něj čeština. */
const I18N = (typeof window !== "undefined" && window.I18N) || { lang: "cs", locale: "cs-CZ", messages: {} };
const LANG = I18N.lang || "cs";
const LOCALE = I18N.locale || "cs-CZ";

/** Text pro klíč katalogu; {name} nahradí z vars. Chybí-li klíč, vrátí fallback (nebo klíč). */
function t(key, vars, fallback) {
  let text = Object.prototype.hasOwnProperty.call(I18N.messages || {}, key) ? I18N.messages[key] : fallback ?? key;
  if (vars) text = String(text).replace(/\{(\w+)\}/g, (m, name) => (name in vars ? String(vars[name]) : m));
  return text;
}

/** Tvar podle čísla (one / few / many / other); chybí-li kategorie, zkusí .many a .other. */
function tn(key, n, vars) {
  const cat = new Intl.PluralRules(LOCALE).select(Number(n));
  const msgs = I18N.messages || {};
  for (const k of [`${key}.${cat}`, `${key}.many`, `${key}.other`]) {
    if (Object.prototype.hasOwnProperty.call(msgs, k)) return t(k, { n, ...(vars || {}) });
  }
  return t(`${key}.${cat}`, { n, ...(vars || {}) });
}

function parseApiError(res, text) {
  let detail = null;
  try {
    const data = JSON.parse(text);
    if (Array.isArray(data.detail)) {
      detail = data.detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
    } else if (typeof data.detail === "string") {
      detail = data.detail;
    }
  } catch (_) {
    /* not JSON */
  }

  if (res.status === 413) {
    return t("web.js.errors.too_large", { doc: "DEPLOY.md" });
  }
  // 503 u create-job = fronta; u feedback/SMTP tohle nesmí přepsat detail.
  if (res.status === 503) {
    return (
      detail ||
      t("web.js.errors.queue_full")
    );
  }
  if (res.status === 429) {
    return (
      detail ||
      t("web.js.errors.rate_limit")
    );
  }
  if (res.status === 502 || res.status === 504) {
    return (
      detail ||
      t("web.js.errors.proxy_timeout", { status: res.status })
    );
  }
  if (detail) return detail;
  const trimmed = (text || "").trim();
  if (trimmed.includes("Request Entity Too Large")) {
    return parseApiError({ status: 413 }, text);
  }
  return trimmed.slice(0, 800) || res.statusText || `HTTP ${res.status}`;
}

function showFormError(message) {
  clearFormNotice();
  const el = document.getElementById("form-error");
  el.textContent = message;
  el.classList.remove("hidden");
}

function clearFormError() {
  const el = document.getElementById("form-error");
  el.textContent = "";
  el.classList.add("hidden");
}

function showFormNotice(message) {
  clearFormError();
  const el = document.getElementById("form-notice");
  if (!el) return;
  el.textContent = message;
  el.classList.remove("hidden");
}

function clearFormNotice() {
  const el = document.getElementById("form-notice");
  if (!el) return;
  el.textContent = "";
  el.classList.add("hidden");
}

function jobIsPrivate(job) {
  return Boolean(job && (job.private || (job.options && job.options.private)));
}

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (!res.ok) {
    const text = await res.text();
    throw new Error(parseApiError(res, text));
  }
  const ct = res.headers.get("content-type") || "";
  if (ct.includes("application/json")) return res.json();
  return res;
}

let selectedJobId = null;
let selectedJobStatus = null;
let logAfter = 0;
let logSettledForJob = null;
let pollTimer = null;
const FINISHED_PAGE_SIZE = 8;
let finishedShown = FINISHED_PAGE_SIZE;
let bboxMap = null;
let bboxCorners = [];
let bboxRect = null;
let bboxHandles = [];
let bboxFirstCorner = null;
let bboxMaxAreaKm2 = 25;
// Sprint (1:4000) má přísnější strop plochy (server: SPRINT_MAX_BBOX_AREA_KM2, vrací /api/sheets).
let sprintMaxAreaKm2 = 4;
// Les bez MTBO má také menší strop (server: FOREST_MAX_BBOX_AREA_KM2).
// 1:7500 bere vždy tento strop. MTBO v 1:10 000 a 1:15 000 má vlastní (server: MTBO_MAX_BBOX_AREA_KM2).
let forestMaxAreaKm2 = 15;
let mtboMaxAreaKm2 = 20;
let sheetsLookupSeq = 0;
let bboxAllowed = false;
const USER_SOURCE_KINDS = ["dtm", "dsm"];
const userSourceBad = new Set(); // názvy souborů, které nezačínají hlavičkou TIFF
let lastSheets = null;
// Stav odznaku výřezu na mapě: rozpracovaný (tažení) a chyba dotazu na listy.
let bboxDraft = null;
let sheetsError = null;
let bboxBadgeEl = null;
let mapOptions = {
  scales: [4000, 7500, 10000, 15000],
  contours_by_scale: {
    4000: [2, 2.5, 5],
    7500: [2, 2.5, 5],
    10000: [5],
    15000: [5],
  },
  default_contour_by_scale: {
    4000: 2.5,
    7500: 5,
    10000: 5,
    15000: 5,
  },
  custom: {
    step: 500,
    ranges: { sprint: [3000, 5000], les: [5000, 25000], mtbo: [5000, 25000] },
    contour_rules: [
      { max_scale: 5000, contours: [2, 2.5, 5], default: 2.5 },
      { max_scale: 7500, contours: [2, 2.5, 5], default: 5 },
      { max_scale: 15000, contours: [5], default: 5 },
      { max_scale: 19500, contours: [5, 10], default: 5 },
      { max_scale: 25000, contours: [5, 10], default: 10 },
    ],
  },
};

/** Vlastní měřítko: pravidlo ekvidistance pro měřítko mimo presety (presety mají svou tabulku). */
function customContourRule(scale) {
  const rules = (mapOptions.custom && mapOptions.custom.contour_rules) || [];
  return rules.find((r) => Number(scale) <= r.max_scale) || rules[rules.length - 1] || { contours: [5], default: 5 };
}

function contoursForScale(scale) {
  return mapOptions.contours_by_scale[scale] || customContourRule(scale).contours;
}

function defaultContourForScale(scale) {
  const preset = mapOptions.default_contour_by_scale[scale];
  return preset != null ? preset : customContourRule(scale).default;
}

function formatContourLabel(meters) {
  const n = Number(meters);
  if (Number.isInteger(n)) return `${n} m`;
  return `${n.toLocaleString(LOCALE)} m`;
}

/** Zaškrtnuté typy map (les / mtbo) v pořadí les, mtbo. */
function selectedMapTypes() {
  const out = [];
  for (const t of ["les", "mtbo"]) {
    const el = document.getElementById(`map_type_${t}`);
    if (el && el.checked) out.push(t);
  }
  return out;
}

/** Karty „Typ mapy“: povolená měřítka a výchozí měřítko podle typu. */
const MAP_KIND_SCALES = { sprint: [4000], les: [7500, 10000, 15000], mtbo: [7500, 10000, 15000] };
const MAP_KIND_DEFAULT_SCALE = { sprint: 4000, les: 10000, mtbo: 15000 };
let allScaleOptions = null;

function currentMapKind() {
  const el = document.querySelector('input[name="map_kind_ui"]:checked');
  return el ? el.value : "les";
}

/** Typ mapy uloženého jobu: uložený typ, jinak podle měřítka (do 1:5000 sprint); jen mtbo → MTBO; jinak les. */
function mapKindFor(scale, types, kind) {
  if (kind === "sprint" || (!kind && Number(scale) <= 5000)) return "sprint";
  if (Array.isArray(types) && types.length === 1 && types[0] === "mtbo") return "mtbo";
  return "les";
}

/** Nabídka měřítek jen pro zvolený typ; zachová měřítko, je-li povolené, jinak výchozí. */
function filterScaleOptions(kind, preferred) {
  const sel = document.getElementById("map_scale");
  if (!sel) return;
  if (!allScaleOptions) allScaleOptions = [...sel.options].filter((o) => o.value);
  const allowed = MAP_KIND_SCALES[kind] || MAP_KIND_SCALES.les;
  let want = Number(preferred != null ? preferred : sel.value);
  const custom = customScaleOption();
  const inRange = scaleInKindRange(want, kind);
  sel.innerHTML = "";
  for (const o of allScaleOptions) {
    if (o === custom || allowed.includes(Number(o.value))) sel.appendChild(o);
  }
  if (!allowed.includes(want) && inRange) {
    setCustomScale(want, kind);
    sel.selectedIndex = [...sel.options].indexOf(custom);
  } else {
    if (!allowed.includes(want)) want = MAP_KIND_DEFAULT_SCALE[kind];
    sel.value = String(want);
  }
  syncCustomScaleUi();
}

// --- Vlastní měřítko posuvníkem (položka „Jiné měřítko…“ nese hodnotu posuvníku) ---
function customScaleOption() {
  const sel = document.getElementById("map_scale");
  return sel ? (allScaleOptions || [...sel.options]).find((o) => o.dataset.custom === "1") || null : null;
}

function customScaleSelected() {
  const sel = document.getElementById("map_scale");
  const opt = sel && sel.selectedOptions ? sel.selectedOptions[0] : null;
  return Boolean(opt && opt.dataset.custom === "1");
}

function kindScaleRange(kind) {
  const ranges = (mapOptions.custom && mapOptions.custom.ranges) || {};
  return ranges[kind] || ranges.les || [5000, 15000];
}

function scaleInKindRange(scale, kind) {
  const [lo, hi] = kindScaleRange(kind);
  const step = (mapOptions.custom && mapOptions.custom.step) || 500;
  return Number.isFinite(scale) && scale >= lo && scale <= hi && scale % step === 0;
}

function formatScale(scale) {
  return `1 : ${Number(scale).toLocaleString(LOCALE)}`;
}

/** Nastaví posuvník (rozsah podle typu mapy) a hodnotu položky „Jiné měřítko…“. */
function setCustomScale(scale, kind) {
  const range = document.getElementById("map_scale_custom");
  const opt = customScaleOption();
  if (!range || !opt) return;
  const [lo, hi] = kindScaleRange(kind || currentMapKind());
  range.min = String(lo);
  range.max = String(hi);
  range.step = String((mapOptions.custom && mapOptions.custom.step) || 500);
  const value = Math.min(hi, Math.max(lo, Number(scale) || Number(range.value) || lo));
  range.value = String(value);
  opt.value = String(range.value);
  opt.textContent = t("web.js.scale.custom_option", { scale: formatScale(range.value) });
}

/** Velikost výřezu na papíře (cm) – při tažení výřezu i po odpovědi /api/sheets. */
let scalePaperKm = null;

function setScalePaperSize(wKm, hKm) {
  scalePaperKm = wKm > 0 && hKm > 0 ? { w: wKm, h: hKm } : null;
  syncCustomScaleUi();
}

/** Sada značek, kterou server pro typ mapy a měřítko použije (``oom_symbols.symbol_set_path``). */
function symbolSetLabel(kind, scale) {
  if (kind === "sprint") return "ISSprOM 1:4000";
  const base = kind === "mtbo" ? "ISMTBOM" : "ISOM";
  return scale >= 15000 ? `${base} 1:15 000` : `${base} 1:10 000 (150 %)`;
}

function paperFormatFor(wCm, hCm) {
  const long = Math.max(wCm, hCm);
  const short = Math.min(wCm, hCm);
  if (long <= 29.7 && short <= 21) return "A4";
  if (long <= 42 && short <= 29.7) return "A3";
  if (long <= 59.4 && short <= 42) return "A2";
  return "";
}

function syncCustomScaleUi() {
  const box = document.getElementById("scale-custom");
  if (!box) return;
  const on = customScaleSelected();
  box.classList.toggle("hidden", !on);
  if (!on) return;
  const range = document.getElementById("map_scale_custom");
  const scale = Number(range.value);
  const kind = currentMapKind();
  const [lo, hi] = kindScaleRange(kind);
  const readout = document.getElementById("scale-custom-value");
  if (readout) readout.textContent = formatScale(scale);
  const ends = document.getElementById("scale-custom-range");
  if (ends) ends.textContent = t("web.js.scale.range", { min: formatScale(lo), max: formatScale(hi) });
  const sym = document.getElementById("scale-custom-symbols");
  if (sym) sym.textContent = t("web.js.scale.symbols", { set: symbolSetLabel(kind, scale) });
  const paper = document.getElementById("scale-custom-paper");
  if (paper) {
    if (scalePaperKm) {
      const w = (scalePaperKm.w * 100000) / scale;
      const h = (scalePaperKm.h * 100000) / scale;
      const fmt = paperFormatFor(w, h);
      const size = `${Math.round(w)} × ${Math.round(h)} cm`;
      paper.textContent = fmt
        ? t("web.js.scale.paper_fits", { size, format: fmt })
        : t("web.js.scale.paper", { size });
    } else {
      paper.textContent = t("web.js.scale.paper_no_bbox");
    }
  }
}

/** Viditelnost a popisky checkboxů: ten odpovídající kartě je skrytý a zaškrtnutý, druhý je „Navíc“. */
function updateMapKindUi() {
  const kind = currentMapKind();
  // Hrubší měřítko než 1:15 000 je jen pro MTBO: lesní mapu navíc nenabízet.
  const noForest = currentScale() > kindScaleRange("les")[1];
  const les = document.getElementById("map_type_les");
  if (noForest && les) les.checked = false;
  // Bez lesní mapy navíc nezbývá co volit: celý blok typů skrýt.
  if (noForest) document.getElementById("map-types-wrap")?.classList.add("hidden");
  for (const t of ["les", "mtbo"]) {
    document.getElementById(`map_type_${t}_row`)?.classList.toggle("hidden", t === kind || (t === "les" && noForest));
  }
}

/** Přepnutí karty: přefiltruje měřítka a spustí stejnou logiku jako ruční změna měřítka. */
function setMapKind(kind, preferredScale) {
  const radio = document.querySelector(`input[name="map_kind_ui"][value="${kind}"]`);
  if (radio) radio.checked = true;
  filterScaleOptions(kind, preferredScale);
  const scale = Number(document.getElementById("map_scale").value);
  rebuildContourOptions(defaultContourForScale(scale));
  applyMapTypeDefaults(scale);
}

function setMapTypes(types) {
  for (const t of ["les", "mtbo"]) {
    const el = document.getElementById(`map_type_${t}`);
    if (el) el.checked = types.includes(t);
  }
}

/** Při změně měřítka: výchozí typy map a zobrazení bloku (sprint ho nemá). */
function applyMapTypeDefaults(scale) {
  const wrap = document.getElementById("map-types-wrap");
  const sprint = currentMapKind() === "sprint";
  if (wrap) wrap.classList.toggle("hidden", sprint);
  // Typ mapy z karty má přednost před výchozím podle měřítka; druhý typ zůstává, jak je.
  if (!sprint) {
    const kind = currentMapKind();
    const el = document.getElementById(`map_type_${kind === "mtbo" ? "mtbo" : "les"}`);
    if (el) el.checked = true;
  }
  updateMapKindUi();
  // Mezery v residential kreslí jen sprint (les a MTBO je nepoužijí).
  const residualWrap = document.getElementById("residual-paved-wrap");
  if (residualWrap) residualWrap.classList.toggle("hidden", !sprint);
  syncCustomScaleUi();
  updateOutputHints();
  updateSubmitButtonLabel();
  // Sprint a les mají menší strop plochy: ověřený výřez znovu posoudit podle měřítka.
  applySheetsLimit();
}

function disciplinesForScale(scale) {
  const s = Number(scale);
  if (Number.isFinite(s) && s > 0 && currentMapKind() === "sprint") {
    return {
      count: 1,
      text: t("web.js.map.omap_sprint"),
    };
  }
  if (Number.isFinite(s) && s > 0) {
    const types = selectedMapTypes();
    if (!types.length) {
      return { count: 0, text: t("web.js.map.pick_type") };
    }
    const names = types.map((ty) => (ty === "mtbo" ? t("web.js.map.type_mtbo") : t("web.js.map.type_forest"))).join(" + ");
    const tail = s === 7500 && types.length === 2 ? t("web.js.map.tail_both_7500") : ` (1:${s})`;
    return { count: types.length, text: t("web.js.map.omap_count", { n: types.length, names, tail }) };
  }
  return { count: 0, text: t("web.js.map.pick_scale") };
}

function jobScaleLabel(job) {
  const opts = job.options || {};
  let scale = opts.map_scale != null ? Number(opts.map_scale) : NaN;
  if (!Number.isFinite(scale) && opts.scalefactor != null) {
    scale = Math.round(Number(opts.scalefactor) * 10000);
  }
  let contour = opts.contour_interval != null ? Number(opts.contour_interval) : NaN;
  if (Number.isFinite(scale) && scale > 0) {
    if (!Number.isFinite(contour)) {
      contour = Number(defaultContourForScale(scale));
    }
    const cTxt = Number.isInteger(contour) || LANG !== "cs"
      ? String(contour)
      : String(contour).replace(".", ",");
    const mt = Array.isArray(opts.map_types) && mapKindFor(scale, null, opts.map_kind) !== "sprint"
      ? ` · ${opts.map_types.map((ty) => (ty === "mtbo" ? t("web.js.map.type_mtbo") : t("web.js.map.type_forest"))).join(" + ")}`
      : "";
    return `1:${scale} · ${cTxt} m${mt}`;
  }
  return job.preset_id || "?";
}

function rebuildContourOptions(preferred) {
  const scaleSel = document.getElementById("map_scale");
  const contourSel = document.getElementById("contour_interval");
  if (!scaleSel || !contourSel) return;
  const scale = Number(scaleSel.value);
  const allowed = scaleSel.value ? contoursForScale(scale) : [];
  const fallback = defaultContourForScale(scale);
  let keep = preferred != null ? Number(preferred) : Number(contourSel.value);
  if (!allowed.some((c) => Math.abs(c - keep) < 1e-6)) {
    keep = fallback;
  }
  contourSel.innerHTML = "";
  if (!scaleSel.value) {
    const opt = document.createElement("option");
    opt.value = "";
    opt.disabled = true;
    opt.selected = true;
    opt.textContent = t("web.js.map.pick_scale_first");
    contourSel.appendChild(opt);
    contourSel.disabled = true;
  } else {
    contourSel.disabled = false;
    for (const c of allowed) {
      const opt = document.createElement("option");
      opt.value = String(c);
      let label = formatContourLabel(c);
      if (Math.abs(c - fallback) < 1e-6) {
        label += t("web.js.map.contour_default");
      }
      opt.textContent = label;
      contourSel.appendChild(opt);
    }
    const match = [...contourSel.options].find(
      (o) => Math.abs(Number(o.value) - keep) < 1e-6
    );
    contourSel.value = match ? match.value : String(fallback);
  }
  updateOutputHints();
}

function updateOutputHints() {
  const scaleSel = document.getElementById("map_scale");
  const discHint = document.getElementById("output-disciplines-hint");
  const contourHint = document.getElementById("contour-hint");
  const scale = scaleSel ? Number(scaleSel.value) : NaN;
  const info = disciplinesForScale(scale);
  if (discHint) discHint.textContent = info.text;
  if (contourHint) {
    if (scale === 4000) {
      contourHint.textContent = t("web.js.map.contour_hint_4000");
    } else if (scale === 7500) {
      contourHint.textContent = t("web.js.map.contour_hint_7500");
    } else if (scale === 10000 || scale === 15000) {
      contourHint.textContent = t("web.js.map.contour_hint_5");
    } else if (Number.isFinite(scale) && scale > 0) {
      const list = contoursForScale(scale).map((c) => formatContourLabel(c)).join(" / ");
      contourHint.textContent = t("web.js.map.contour_hint_custom", { scale: formatScale(scale), list });
    } else {
      contourHint.textContent = t("web.js.map.contour_hint_any");
    }
  }
}

async function loadMapOptions() {
  try {
    const data = await api("/api/map_options");
    if (data && data.scales) mapOptions = data;
  } catch (_) {
    /* použij vestavěné defaulty */
  }
  const scaleSel = document.getElementById("map_scale");
  if (scaleSel && !scaleSel.value) {
    scaleSel.value = "10000";
  }
  // Výchozí karta podle dnešního výchozího měřítka (10000 → Les).
  filterScaleOptions(currentMapKind(), scaleSel ? scaleSel.value : null);
  rebuildContourOptions();
  if (scaleSel) applyMapTypeDefaults(scaleSel.value);
  for (const r of document.querySelectorAll('input[name="map_kind_ui"]')) {
    r.addEventListener("change", () => {
      if (r.checked) {
        setMapTypes([]);
        // Klik na kartu = výchozí měřítko typu (MTBO 1:15 000, les 1:10 000).
        setMapKind(r.value, MAP_KIND_DEFAULT_SCALE[r.value]);
      }
    });
  }
  if (scaleSel) {
    scaleSel.addEventListener("change", () => {
      if (customScaleSelected()) setCustomScale(Number(document.getElementById("map_scale_custom")?.value), currentMapKind());
      const scale = Number(scaleSel.value);
      rebuildContourOptions(defaultContourForScale(scale));
      applyMapTypeDefaults(scale);
    });
  }
  const customRange = document.getElementById("map_scale_custom");
  if (customRange && scaleSel) {
    // Posuvník mění hodnotu položky „Jiné měřítko…“ a dál se chová jako změna měřítka v seznamu.
    customRange.addEventListener("input", () => {
      setCustomScale(Number(customRange.value), currentMapKind());
      const custom = customScaleOption();
      scaleSel.selectedIndex = [...scaleSel.options].indexOf(custom);
      syncCustomScaleUi();
    });
    customRange.addEventListener("change", () => {
      scaleSel.dispatchEvent(new Event("change"));
    });
  }
  for (const t of ["les", "mtbo"]) {
    const el = document.getElementById(`map_type_${t}`);
    if (el) {
      el.addEventListener("change", () => {
        updateOutputHints();
        updateSubmitButtonLabel();
        // Les bez MTBO má menší strop plochy: ověřený výřez znovu posoudit.
        applySheetsLimit();
        refreshBboxBadge();
      });
    }
  }
}

/** Technický log je u každého jobu (i hotového, zabalený); u chyby se sám rozbalí. */
function syncDetailLogVisibility(job) {
  const box = document.getElementById("detail-log-box");
  if (!box) return;
  box.classList.remove("hidden");
  // U neúspěšného jobu je technický log hned vidět.
  if (job.status === "failed" && box.dataset.autoOpened !== job.id) {
    box.open = true;
    box.dataset.autoOpened = job.id;
  }
}

// --- Paměť v prohlížeči (localStorage může v anonymním okně házet) ---
const MY_JOBS_KEY = "podkladarna-my-jobs";
const JOBS_TAB_KEY = "podkladarna-jobs-tab";
const LAST_OPTIONS_KEY = "podkladarna-last-options";
const MY_JOBS_MAX = 30;

function storageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch (_) {
    return null;
  }
}

function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch (_) {
    /* bez paměti se stránka chová jako dřív */
  }
}

function storageRemove(key) {
  try {
    localStorage.removeItem(key);
  } catch (_) {
    /* viz výše */
  }
}

function loadMyJobs() {
  try {
    const arr = JSON.parse(storageGet(MY_JOBS_KEY) || "[]");
    if (!Array.isArray(arr)) return [];
    return arr.filter((r) => r && typeof r.id === "string" && r.id).slice(0, MY_JOBS_MAX);
  } catch (_) {
    return [];
  }
}

let myJobs = loadMyJobs();

function saveMyJobs() {
  storageSet(MY_JOBS_KEY, JSON.stringify(myJobs));
}

function myJobRecord(id) {
  return myJobs.find((r) => r.id === id) || null;
}

function isMyJob(id) {
  return Boolean(id && myJobRecord(id));
}

function addMyJob(job, estimateMinutes) {
  if (!job || !job.id) return;
  const rec = {
    id: job.id,
    name: job.name || "",
    created_at: job.created_at || new Date().toISOString(),
    estimate_minutes: Number.isFinite(estimateMinutes) ? estimateMinutes : null,
  };
  if (jobIsPrivate(job)) rec.private = true;
  myJobs = [rec, ...myJobs.filter((r) => r.id !== job.id)].slice(0, MY_JOBS_MAX);
  saveMyJobs();
}

function removeMyJob(id) {
  myJobs = myJobs.filter((r) => r.id !== id);
  saveMyJobs();
}

let jobsTab = "all";

function initJobsTab() {
  const stored = storageGet(JOBS_TAB_KEY);
  jobsTab = stored === "mine" || stored === "all" ? stored : myJobs.length ? "mine" : "all";
}

function syncJobsTabs() {
  const mine = document.getElementById("jobs-tab-mine");
  const all = document.getElementById("jobs-tab-all");
  if (mine) mine.textContent = t("web.js.list.my_maps", { n: myJobs.length });
  for (const tab of [mine, all]) {
    if (!tab) continue;
    const on = tab.dataset.tab === jobsTab;
    tab.setAttribute("aria-selected", on ? "true" : "false");
    tab.tabIndex = on ? 0 : -1;
    tab.classList.toggle("active", on);
  }
}

function setJobsTab(tab, { focus = false } = {}) {
  jobsTab = tab;
  storageSet(JOBS_TAB_KEY, tab);
  syncJobsTabs();
  if (focus) document.getElementById(`jobs-tab-${tab}`)?.focus();
  loadJobs();
}

function initJobsTabs() {
  initJobsTab();
  const tabs = ["mine", "all"].map((t) => document.getElementById(`jobs-tab-${t}`));
  tabs.forEach((el) => {
    if (!el) return;
    el.addEventListener("click", () => setJobsTab(el.dataset.tab));
    el.addEventListener("keydown", (e) => {
      let next = null;
      if (e.key === "ArrowLeft" || e.key === "ArrowRight") {
        next = el.dataset.tab === "mine" ? "all" : "mine";
      } else if (e.key === "Home") next = "mine";
      else if (e.key === "End") next = "all";
      if (next) {
        e.preventDefault();
        setJobsTab(next, { focus: true });
      }
    });
  });
  syncJobsTabs();
}

/** Záznam z „Mojí mapy“, který není ve veřejném seznamu (soukromá mapa), jako položka seznamu. */
function savedRecordAsJob(rec) {
  return {
    id: rec.id,
    name: rec.name || t("web.js.job.default_name"),
    created_at: rec.created_at,
    status: "saved",
    _saved: true,
    _private: Boolean(rec.private),
  };
}

let savedJobsVerified = false;

/** Jednou za načtení stránky: záznamy, které server už nezná (404/410), tiše zahodit. */
async function verifySavedJobs(publicJobs) {
  if (savedJobsVerified) return;
  savedJobsVerified = true;
  const known = new Set(publicJobs.map((j) => j.id));
  const missing = myJobs.filter((r) => !known.has(r.id));
  const gone = [];
  await Promise.all(
    missing.map(async (rec) => {
      try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(rec.id)}`);
        if (res.status === 404 || res.status === 410) gone.push(rec.id);
      } catch (_) {
        /* síť: záznam necháme */
      }
    })
  );
  if (gone.length) {
    myJobs = myJobs.filter((r) => !gone.includes(r.id));
    saveMyJobs();
  }
}

/** Poslední načtený stav privátních jobů (id → job); doběhlé se znovu nenačítají. */
const myPrivateJobCache = new Map();

/**
 * „Moje mapy“: záznamy, které nejsou ve veřejném seznamu (privátní), načte z /api/jobs/{id},
 * aby měly živý průběh. 404/410 záznam odebere, při síťové chybě platí poslední známý stav.
 */
async function loadMyPrivateJobs(publicJobs) {
  const known = new Set(publicJobs.map((j) => j.id));
  const missing = myJobs.filter((r) => !known.has(r.id));
  const gone = [];
  const jobs = await Promise.all(
    missing.map(async (rec) => {
      const cached = myPrivateJobCache.get(rec.id);
      if (cached && jobIsFinished(cached.status)) return cached;
      try {
        const res = await fetch(`/api/jobs/${encodeURIComponent(rec.id)}`);
        if (res.status === 404 || res.status === 410) {
          gone.push(rec.id);
          myPrivateJobCache.delete(rec.id);
          return null;
        }
        if (!res.ok) throw new Error(String(res.status));
        const job = await res.json();
        myPrivateJobCache.set(rec.id, job);
        return job;
      } catch (_) {
        return cached || savedRecordAsJob(rec);
      }
    })
  );
  if (gone.length) {
    myJobs = myJobs.filter((r) => !gone.includes(r.id));
    saveMyJobs();
  }
  return jobs.filter(Boolean);
}

// --- Lidská věta k chybě jobu ---
/** Stav v detailu: přepiš jen při změně, ať aria-live neohlašuje každý polling. */
function setDetailStatus(text) {
  const el = document.getElementById("detail-status");
  if (el && el.textContent !== text) el.textContent = text;
}

function friendlyJobError(errorText, { short = false, status = "failed" } = {}) {
  const text = String(errorText || "");
  // Hotovo s upozorněním: mapa vznikla, ``error`` je už lidský souhrn (issue_explain.user_summary).
  if (status === "done_with_errors") {
    return short ? t("web.js.job.done_warn_short") : t("web.js.job.done_warn");
  }
  // Mimo češtinu i anglické shrnutí ``issue.failure.download`` („could not be downloaded“); čeština beze změny.
  if (
    /ČÚZK|ATOM|[Tt]ime ?out|Overpass|HTTP (?:Error )?(?:429|5\d\d)|Connection(?:Error| reset| refused)/.test(text) ||
    (LANG !== "cs" && /could not be downloaded/.test(text))
  ) {
    return t("web.js.job.download_failed");
  }
  return short
    ? t("web.js.job.failed_short")
    : t("web.js.job.failed");
}

// --- Průběh mapy po krocích (z hlaviček v logu, viz app/pipeline/job_progress.py) ---
const PROGRESS_LINE_RE = /^\s*(Plán \(|\[\d+\/\d+\]|Hotovo za )|Na pozadí: .+ · /;

function capitalizeCs(text) {
  const t = String(text || "").trim();
  return t.charAt(0).toUpperCase() + t.slice(1);
}

/** Čas „m:ss“ nebo „h:mm:ss“ na sekundy. */
function clockToSeconds(txt) {
  const parts = String(txt).split(":").map(Number);
  if (parts.some((n) => !Number.isFinite(n))) return null;
  return parts.reduce((acc, n) => acc * 60 + n, 0);
}

/** Stavy kroku, které se počítají jako uzavřené (průběh, „Krok n z N“). */
const STEP_FINISHED_STATES = new Set(["done", "skipped", "unavailable", "reused"]);

/**
 * Z řádků logu poskládá stav kroků:
 * {steps:[{label, state:'done'|'now'|'skipped'|'unavailable'|'reused'|'todo', note}], current, total, elapsed, finished}.
 * Detailní (odsazené) řádky se ignorují, protože hlavičku nepřipomínají.
 */
function parseJobProgress(lines) {
  let steps = [];
  let finished = false;
  let elapsed = null;
  let currentIdx = -1;
  const background = [];
  const ensure = (total) => {
    while (steps.length < total) steps.push({ label: "", state: "todo", note: "" });
  };
  for (const raw of lines) {
    const line = String(raw || "").trim();
    const bg = line.match(/Na pozadí: (.+?) · (.+)$/);
    if (bg) {
      const name = bg[1].trim();
      const status = bg[2].trim();
      let state = "now";
      let note = "";
      const t = status.match(/^hotovo za (\d+(?::\d{2}){1,2})/);
      if (t) {
        state = "done";
        const sec = clockToSeconds(t[1]);
        note = sec != null && typeof formatDuration === "function" ? formatDuration(sec) : t[1];
      } else if (status.startsWith("z mezipaměti")) state = "cached";
      else if (status.startsWith("nedostupné")) state = "unavailable";
      else if (status.startsWith("selhalo")) state = "failed";
      const item = background.find((b) => b.name === name);
      if (item) {
        item.state = state;
        item.note = note;
      } else background.push({ name, state, note });
      continue;
    }
    let m = line.match(/^Plán \((\d+) krok[^)]*\):\s*(.+)$/);
    if (m) {
      const labels = m[2].split(" · ").map(stepLabel);
      steps = labels.map((label) => ({ label, state: "todo", note: "" }));
      ensure(Number(m[1]));
      continue;
    }
    m = line.match(/^\[(\d+)\/(\d+)\]\s+(.+)$/);
    if (m) {
      const n = Number(m[1]);
      const total = Number(m[2]);
      if (n < 1 || n > total) continue;
      ensure(total);
      let body = m[3];
      for (let i = 0; i < n - 1; i++) {
        if (steps[i].state === "now" || steps[i].state === "todo") steps[i].state = "done";
      }
      const skip = body.match(/^(.+?)\s+–\s+přeskočeno(?:\s*\((.+)\))?\s*$/);
      if (skip) {
        steps[n - 1] = { label: stepLabel(skip[1]), state: "skipped", note: skipReason(skip[2] || "") };
        continue;
      }
      // Krok doběhl bez dat zdroje (výpadek DTM) – ne „hotovo“.
      const unavail = body.match(/^(.+?)\s+–\s+nedostupné(?:\s*\((.+)\))?\s*$/);
      if (unavail) {
        steps[n - 1] = { label: stepLabel(unavail[1]), state: "unavailable", note: skipReason(unavail[2] || "") };
        continue;
      }
      // Výsledek kroku převzatý z předchozího jobu (dřív „přeskočeno“).
      const reused = body.match(/^(.+?)\s+–\s+převzato z předchozího jobu\s*$/);
      if (reused) {
        steps[n - 1] = { label: stepLabel(reused[1]), state: "reused", note: "" };
        continue;
      }
      const timed = body.match(/^(.+?)\s+·\s+(\d+(?::\d{2}){1,2})\s*$/);
      if (timed) {
        body = timed[1];
        elapsed = clockToSeconds(timed[2]);
      }
      steps[n - 1] = { label: stepLabel(body), state: "now", note: "" };
      currentIdx = n - 1;
      continue;
    }
    if (line.startsWith("Hotovo za ")) {
      finished = true;
      for (const st of steps) if (st.state === "now" || st.state === "todo") st.state = "done";
    }
  }
  const nowIdx = steps.findIndex((st) => st.state === "now");
  const doneCount = steps.filter((st) => STEP_FINISHED_STATES.has(st.state)).length;
  return {
    steps,
    background,
    current: finished ? steps.length : nowIdx >= 0 ? nowIdx + 1 : Math.max(currentIdx + 1, doneCount),
    total: steps.length,
    elapsed,
    finished,
  };
}

/** Odhad zbývajícího času podle uloženého odhadu mapy a uplynulých sekund. */
function remainingText(estimateMinutes, elapsedSec) {
  if (!Number.isFinite(estimateMinutes) || estimateMinutes <= 0 || elapsedSec == null) return "";
  const left = estimateMinutes * 60 - elapsedSec;
  if (left <= 0) return t("web.js.estimate.over");
  if (left < 60) return t("web.js.estimate.under_minute");
  return t("web.js.estimate.left_min", { n: Math.ceil(left / 60) });
}

function jobIsLive(status) {
  return status === "running" || status === "queued" || status === "pending";
}

/** Stav jobu česky pro uživatele (technický kód zůstává v třídě CSS). */
const JOB_STATUS_LABELS = {
  pending: t("web.js.status.label_pending"),
  queued: t("web.js.status.label_queued"),
  running: t("web.js.status.label_running"),
  done: t("web.js.status.label_done"),
  done_with_errors: t("web.js.status.label_done_with_errors"),
  failed: t("web.js.status.label_failed"),
};

/** Krátký štítek stavu v seznamu map (kromě barvy i slovo). */
const JOB_STATUS_TAGS = {
  pending: t("web.js.status.tag_queued"),
  queued: t("web.js.status.tag_queued"),
  running: t("web.js.status.tag_running"),
  done: t("web.js.status.tag_done"),
  done_with_errors: t("web.js.status.tag_done_with_errors"),
  failed: t("web.js.status.tag_failed"),
  saved: t("web.js.status.tag_saved"),
};

function jobStatusTag(status) {
  return JOB_STATUS_TAGS[status] || status || "";
}

function jobStatusLabel(status) {
  return JOB_STATUS_LABELS[status] || status;
}

/** Doběhl (i s chybami nebo neúspěšně) – má konečné trvání. */
function jobIsFinished(status) {
  return status === "done" || status === "done_with_errors" || status === "failed";
}

/** Stavový řádek bez úvodního slova stavu, které už ukazuje štítek (fáze, fronta, trvání, privátní zůstanou). */
function statusLineText(job, tail) {
  const lead = jobStatusLabel(job.status) === jobStatusTag(job.status) ? "" : jobStatusLabel(job.status);
  // Fáze s vlastním popiskem fronty (čekání na server, stahování dat předem) se neopakují surově.
  const labeled = ["waiting_server", "downloading", "waiting_download"].includes(job.phase);
  const phase = job.phase && !labeled && !jobIsFinished(job.status) ? " · " + job.phase : "";
  return (lead + phase + tail).replace(/^ · /, "");
}

function jobItemHeadHtml(job) {
  let queueLabel = "";
  if (job.phase === "waiting_server") {
    queueLabel = t("web.js.list.waiting_server");
  } else if (job.phase === "downloading" || job.phase === "waiting_download") {
    queueLabel = t(`web.js.list.${job.phase}`);
  } else if (job.queue_position === 0) {
    queueLabel = t("web.js.list.running_now");
  } else if (job.queue_position) {
    queueLabel = t("web.js.list.queue_pos", { n: job.queue_position });
  }
  let timing = "";
  if (jobIsFinished(job.status)) {
    const dur = formatDuration(job.duration_s);
    if (dur) timing = ` · ${dur}`;
    const area = formatAreaKm2(job.area_km2);
    if (area) timing += ` · ${area}`;
  }
  const privateLabel = jobIsPrivate(job)
    ? jobIsFinished(job.status)
      ? t("web.js.list.private_done")
      : t("web.js.list.private_session")
    : "";
  if (job._saved) {
    return `
    <strong>${escapeHtml(job.name)}</strong> <span class="status-tag status-tag-saved">${job._private ? t("web.js.list.tag_private") : t("web.js.list.tag_saved")}</span>
    <div class="status">${job._private ? t("web.js.list.saved_private_note") : t("web.js.list.saved_note")}</div>
    <div class="status">${escapeHtml(formatWhen(job.created_at))}</div>
  `;
  }
  const mineTag =
    jobsTab === "all" && isMyJob(job.id) ? ' <span class="mine-tag">' + t("web.js.list.mine_tag") + "</span>" : "";
  return `
    <strong>${escapeHtml(job.name)}</strong>${mineTag} <span class="status-tag status-tag-${escapeHtml(job.status || "")}">${escapeHtml(jobStatusTag(job.status))}</span>
    <div class="status status-${job.status}">${escapeHtml(statusLineText(job, queueLabel + timing + privateLabel))}</div>
    <div class="status">${escapeHtml(jobScaleLabel(job))} · ${escapeHtml(formatWhen(job.created_at))}</div>
    ${job.error ? `<div class="status error">${escapeHtml(friendlyJobError(job.error, { short: true, status: job.status }))}</div>` : ""}
  `;
}

/** Panel Joby má dva pohledy: seznam a detail jednoho jobu (bez vnořování). */
let jobsView = "list";

function setJobsView(view) {
  jobsView = view;
  document.getElementById("jobs-view-list")?.classList.toggle("hidden", view !== "list");
  document.getElementById("jobs-view-detail")?.classList.toggle("hidden", view !== "detail");
}

function splitJobs(jobs) {
  const live = [];
  const finished = [];
  for (const job of jobs) {
    if (jobIsLive(job.status)) live.push(job);
    else finished.push(job);
  }
  return { live, finished };
}

function jobItemEl(jobId) {
  return document.querySelector(`.job-item[data-id="${CSS.escape(jobId)}"]`);
}

/** Tlačítko „Načíst zadání“ u položky v „Moje mapy“ (název mapy pro čtečky v aria-label). */
function jobItemActionsHtml(job) {
  if (jobsTab !== "mine") return "";
  const label = t("web.js.list.load_template_aria", { name: job.name || t("web.js.job.default_name") });
  return `
    <div class="job-item-actions">
      <button type="button" class="btn btn-small job-load-template" data-job-id="${escapeHtml(job.id)}" aria-label="${escapeHtml(label)}">${escapeHtml(t("web.js.list.load_template"))}</button>
    </div>
  `;
}

function upsertJobItem(list, job, order) {
  let div = jobItemEl(job.id);
  if (!div) {
    div = document.createElement("div");
    div.className = "job-item";
    div.dataset.id = job.id;
    // Klik kamkoli na položku otevře detail; klávesnice přes vnitřní role=button (tlačítko akce
    // nesmí být uvnitř jiného tlačítka).
    div.addEventListener("click", (e) => {
      const loadBtn = e.target.closest(".job-load-template");
      if (loadBtn) {
        e.stopPropagation();
        loadJobTemplate(job.id, { trigger: loadBtn });
        return;
      }
      if (e.target.closest(".job-item-actions")) return;
      selectJob(job.id);
    });
    div.addEventListener("keydown", (e) => {
      if (!e.target.classList.contains("job-item-open")) return;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        selectJob(job.id);
      }
    });
  }
  div.classList.toggle("selected", job.id === selectedJobId);
  div.classList.toggle("private-session", jobIsPrivate(job));
  div.dataset.status = job.status || "";
  div.dataset.private = jobIsPrivate(job) ? "1" : "0";
  const html =
    `<div class="job-item-open" role="button" tabindex="0">${jobItemHeadHtml(job)}</div>` +
    jobItemActionsHtml(job);
  if (div._html !== html) {
    const hadFocus = div.contains(document.activeElement);
    const focusLoad = hadFocus && document.activeElement.classList.contains("job-load-template");
    div.innerHTML = html;
    div._html = html;
    if (hadFocus) div.querySelector(focusLoad ? ".job-load-template" : ".job-item-open")?.focus();
  }
  const at = [...list.children].indexOf(div);
  const want = order.findIndex((j) => j.id === job.id);
  if (at !== want) {
    list.insertBefore(div, list.children[want] || null);
  }
}

function syncJobsList(liveJobs, finishedJobs) {
  const liveList = document.getElementById("jobs-live");
  const doneList = document.getElementById("jobs-list");
  const liveEmpty = document.getElementById("jobs-live-empty");
  const doneEmpty = document.getElementById("jobs-finished-empty");
  if (!liveList || !doneList) return;
  const visibleIds = new Set([...liveJobs, ...finishedJobs].map((j) => j.id));
  for (const job of liveJobs) upsertJobItem(liveList, job, liveJobs);
  for (const job of finishedJobs) upsertJobItem(doneList, job, finishedJobs);
  for (const list of [liveList, doneList]) {
    for (const child of [...list.children]) {
      if (child.id === "private-live-placeholder") continue;
      if (visibleIds.has(child.dataset.id)) continue;
      child.remove();
    }
  }
  const hasPrivatePlaceholder = Boolean(
    document.getElementById("private-live-placeholder")
  );
  const liveVisible = liveJobs.length > 0 || hasPrivatePlaceholder;
  liveList.classList.toggle("hidden", !liveVisible);
  if (liveEmpty) liveEmpty.classList.toggle("hidden", liveVisible);
  if (doneEmpty) doneEmpty.classList.toggle("hidden", finishedJobs.length > 0);
}

function updateFinishedMore(total) {
  const label = document.getElementById("jobs-finished-label");
  const more = document.getElementById("jobs-more");
  if (!label || !more) return;
  const shown = Math.min(total, finishedShown);
  label.textContent = total > shown ? t("web.js.list.finished_of", { shown, total }) : t("web.js.list.finished");
  more.classList.toggle("hidden", total <= shown);
}

function initJobsPager() {
  document.getElementById("jobs-more")?.addEventListener("click", () => {
    finishedShown += FINISHED_PAGE_SIZE;
    loadJobs();
  });
  document.getElementById("jobs-back")?.addEventListener("click", () => {
    setJobsView("list");
    loadJobs();
  });
}

async function loadJobs() {
  const data = await api("/api/jobs");
  updateWorkerStatus(data);
  await verifySavedJobs(data.jobs);
  syncJobsTabs();

  // „Moje mapy“: privátní joby (mimo veřejný seznam) s živým průběhem.
  const myPrivate = jobsTab === "mine" ? await loadMyPrivateJobs(data.jobs) : [];
  let selected =
    data.jobs.find((j) => j.id === selectedJobId) ||
    myPrivate.find((j) => j.id === selectedJobId && !j._saved);
  // Privátní job není ve veřejném seznamu – drž detail přes /api/jobs/{id}.
  if (!selected && selectedJobId) {
    try {
      selected = await api(`/api/jobs/${selectedJobId}`);
    } catch (_) {
      selected = null;
    }
  }

  // „Moje mapy“: jen mé joby z veřejného seznamu + uložené záznamy, které v něm nejsou (soukromé).
  let listJobs = data.jobs;
  if (jobsTab === "mine") {
    listJobs = [...data.jobs.filter((j) => isMyJob(j.id)), ...myPrivate];
  }
  let { live, finished } = splitJobs(listJobs);
  if (finished.some((j) => j._saved || !data.jobs.some((p) => p.id === j.id))) {
    finished.sort((a, b) => String(b.created_at || "").localeCompare(String(a.created_at || "")));
  }
  const doneEmptyEl = document.getElementById("jobs-finished-empty");
  if (doneEmptyEl) {
    doneEmptyEl.textContent =
      jobsTab === "mine"
        ? t("web.js.list.empty_mine")
        : t("web.js.list.empty_all");
  }
  // Privátní joby do veřejného panelu neinjektovat (bez jména/logů).
  // Místo toho anonymní placeholder „Běží privátní job“ + stopky.
  // V „Moje mapy“ se placeholder nekreslí: mé joby jsou vidět jako skutečné položky.
  let privateLive = jobsTab === "mine" ? null : data.private_live || null;
  if (
    jobsTab !== "mine" &&
    !privateLive &&
    selected &&
    jobIsPrivate(selected) &&
    selected.status === "running"
  ) {
    privateLive = {
      status: selected.status,
      started_at: selected.started_at || selected.created_at,
    };
  }

  // Vybraný hotový job musí být v seznamu vidět.
  const selIdx = finished.findIndex((j) => j.id === selectedJobId);
  if (selIdx >= finishedShown) finishedShown = selIdx + 1;
  updateFinishedMore(finished.length);
  syncJobsList(live, finished.slice(0, finishedShown));
  syncPrivateLivePlaceholder(privateLive);
  await updateMobileJobBar(data, selected);

  if (generateStartedJobId) {
    const started =
      data.jobs.find((j) => j.id === generateStartedJobId) ||
      (selected && selected.id === generateStartedJobId ? selected : null);
    if (!started || !jobIsLive(started.status)) {
      clearGenerateStarted();
    }
  }

  if (!selected) {
    selectedJobId = null;
    selectedJobStatus = null;
    resetDetailProgress();
    syncFeedbackForJob(null);
    setJobsView("list");
    return;
  }
  selectedJobStatus = selected.status;
  if (jobsView !== "detail") return;
  syncDetailLogVisibility(selected);
  const liveJob = jobIsLive(selected.status);
  if (liveJob || logSettledForJob !== selected.id) {
    const privateNote = jobIsPrivate(selected)
      ? liveJob
        ? t("web.js.job.private_live_note")
        : t("web.js.job.private_done_note")
      : "";
    document.getElementById("detail-title").textContent = selected.name;
    setDetailStatus(
      t("web.js.job.state_line", { state: jobStatusLabel(selected.status), scale: jobScaleLabel(selected) }) + privateNote
    );
    const timingEl = document.getElementById("detail-timing");
    if (timingEl) {
      timingEl.textContent = jobTimingText(selected);
      timingEl.classList.toggle("hidden", !timingEl.textContent);
    }
    renderJobSources(document.getElementById("detail-sources"), selected);
    setJobActionLinks(selected);
    renderJobDetailExtras(selected);
    const img = document.getElementById("detail-img");
    // Privátní: náhled PNG jen e-mailem, na webu nikdy.
    if (!jobIsPrivate(selected) && selected.has_preview) {
      if (img.classList.contains("hidden") && img.dataset.failedFor !== selected.id) {
        img.src = `/api/jobs/${selected.id}/preview.png?t=${Date.now()}`;
      }
      if (img.dataset.failedFor !== selected.id) img.classList.remove("hidden");
    } else {
      img.classList.add("hidden");
      if (jobIsPrivate(selected)) img.removeAttribute("src");
    }
    await refreshLog();
    renderJobProgress(selected);
  }
}

function updateWorkerStatus(data) {
  const el = document.getElementById("worker-status");
  if (!el) return;
  if (data.busy) {
    const q = data.queue_size || 0;
    const maxQ = data.max_queue_size || "?";
    el.textContent =
      t("web.js.status.generating") +
      (q ? tn("web.js.status.queued_maps", q, { max: maxQ }) : "");
    el.classList.add("busy");
  } else if (data.shared_busy) {
    // Těžký job právě počítá jiná instance serveru – detail se nezveřejňuje.
    el.textContent = t("web.js.status.server_busy");
    el.classList.add("busy");
  } else {
    el.textContent = t("web.js.status.server_free");
    el.classList.remove("busy");
  }
}

function formatDuration(seconds) {
  if (seconds == null || seconds < 0) return "";
  const s = Math.round(Number(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = s % 60;
  if (h) return `${h} h ${m} min`;
  if (m) return sec ? `${m} min ${sec} s` : `${m} min`;
  return `${sec} s`;
}

function elapsedSinceIso(iso) {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return null;
  return Math.max(0, (Date.now() - t) / 1000);
}

let privateLiveStartedAt = null;
let privateLiveTickTimer = null;

function stopPrivateLiveTick() {
  if (privateLiveTickTimer) {
    clearInterval(privateLiveTickTimer);
    privateLiveTickTimer = null;
  }
}

function privateLivePlaceholderHtml(startedAt) {
  const elapsed = formatDuration(elapsedSinceIso(startedAt));
  const clock = elapsed || "…";
  return `
    <strong>${escapeHtml(t("web.js.list.private_running"))}</strong>
    <div class="status status-running">${escapeHtml(clock)}</div>
  `;
}

function syncPrivateLivePlaceholder(privateLive) {
  const liveList = document.getElementById("jobs-live");
  const liveEmpty = document.getElementById("jobs-live-empty");
  if (!liveList) return;
  let el = document.getElementById("private-live-placeholder");
  if (!privateLive) {
    privateLiveStartedAt = null;
    stopPrivateLiveTick();
    if (el) el.remove();
    const hasJobs = liveList.querySelector(".job-item:not(#private-live-placeholder)");
    liveList.classList.toggle("hidden", !hasJobs);
    if (liveEmpty) liveEmpty.classList.toggle("hidden", Boolean(hasJobs));
    return;
  }
  privateLiveStartedAt = privateLive.started_at || null;
  if (!el) {
    el = document.createElement("div");
    el.id = "private-live-placeholder";
    el.className = "job-item private-live-placeholder";
    el.setAttribute("aria-live", "polite");
    el.onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
    };
  }
  const html = privateLivePlaceholderHtml(privateLiveStartedAt);
  if (el._html !== html) {
    el.innerHTML = html;
    el._html = html;
  }
  if (el.parentElement !== liveList || liveList.firstChild !== el) {
    liveList.insertBefore(el, liveList.firstChild);
  }
  liveList.classList.remove("hidden");
  if (liveEmpty) liveEmpty.classList.add("hidden");
  if (!privateLiveTickTimer) {
    privateLiveTickTimer = setInterval(() => {
      const node = document.getElementById("private-live-placeholder");
      if (!node || !privateLiveStartedAt) {
        stopPrivateLiveTick();
        return;
      }
      const next = privateLivePlaceholderHtml(privateLiveStartedAt);
      if (node._html !== next) {
        node.innerHTML = next;
        node._html = next;
      }
    }, 1000);
  }
}

function formatWhen(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 19).replace("T", " ");
  return d.toLocaleString(LOCALE, { dateStyle: "short", timeStyle: "medium" });
}

/** Plocha mapy vždy v km² jako v e-mailu (`mail.format_area_km2`): „2,4 km²“, pod 1 km² „0,85 km²“,
 *  pod 0,1 km² „0,045 km²“. Jediná definice – druhá stejného jména dřív přepsala tuto a pod 1 km² psala ha. */
function formatAreaKm2(km2) {
  const v = Number(km2);
  if (km2 == null || !Number.isFinite(v) || v <= 0) return "";
  const digits = v >= 1 ? 1 : v >= 0.1 ? 2 : 3;
  return `${v.toLocaleString(LOCALE, { minimumFractionDigits: digits, maximumFractionDigits: digits })} km²`;
}

function jobTimingText(job) {
  const start = formatWhen(job.started_at || job.created_at);
  const dur = formatDuration(job.duration_s);
  if (jobIsFinished(job.status)) {
    const area = formatAreaKm2(job.area_km2);
    return [
      start ? t("web.js.job.timing_start", { v: start }) : "",
      dur ? t("web.js.job.timing_duration", { v: dur }) : "",
      area ? t("web.js.job.timing_area", { v: area }) : "",
    ]
      .filter(Boolean)
      .join(" · ");
  }
  if (job.status === "running" && dur) {
    return `${start ? t("web.js.job.timing_since", { v: start }) : ""}${t("web.js.job.timing_running", { v: dur })}`;
  }
  return start ? t("web.js.job.timing_queued", { v: start }) : "";
}

/** „před 61 dny“ – stáří stažení podkladů v době zpracování jobu. */
function daysAgoText(days) {
  const d = Math.round(days);
  if (d <= 0) return t("web.js.sources.days_zero");
  if (d === 1) return t("web.js.sources.days_one");
  return t("web.js.sources.days_many", { n: d });
}

/**
 * Zdroje dat u jobu (LiDAR ČÚZK, DTM) srozumitelně pro uživatele.
 * Vrací { level: "ok" | "warn", lines: [{ text, warn }], detail } nebo null;
 * ``warn`` mají jen věty o skutečném problému (zvýrazní se ⚠), ostatní jsou neutrální informace.
 * detail je původní technický popis (rozbalovací blok pro diagnostiku).
 */
function jobSourcesInfo(job) {
  const lidar = lidarSourcesInfo(job);
  const dtm = job.dtm_summary;
  if (!dtm || !Array.isArray(dtm.lines) || !dtm.lines.length) return lidar;
  const warnSet = new Set(Array.isArray(dtm.warn_lines) ? dtm.warn_lines : []);
  const noticeSet = new Set(Array.isArray(dtm.notice_lines) ? dtm.notice_lines : []);
  const dtmLines = dtm.lines.map((text) => ({ text, warn: warnSet.has(text), notice: noticeSet.has(text) }));
  const dtmDetail = `DTM: ${dtm.state || "?"}`;
  const all = lidar ? [...lidar.lines, ...dtmLines] : dtmLines;
  return {
    level: all.some((l) => l.warn) ? "warn" : "ok",
    lines: all,
    detail: lidar ? `${lidar.detail} · ${dtmDetail}` : dtmDetail,
  };
}

function lidarSourcesInfo(job) {
  const meta = job.source_meta;
  if (!meta && !job.dmp_mode) return null;
  const mode = job.dmp_mode || (meta && meta.dmp_mode);
  const degraded = !!(job.dmp_degraded || (meta && meta.dmp_degraded));
  let dmpLabel = "DMP ?";
  if (mode === "ok") dmpLabel = "DMP OK";
  else if (mode === "1g") dmpLabel = "DMP 1G";
  else if (mode === "mixed") dmpLabel = "DMP OK+1G";
  const sheets = (meta && meta.sheets) || [];
  const ages = [];
  for (const sheet of sheets) {
    const dmr = (sheet.dmr && sheet.dmr.cache_age_days) ?? null;
    const dmp = (sheet.dmp && sheet.dmp.cache_age_days) ?? null;
    if (dmr != null) ages.push(dmr);
    if (dmp != null) ages.push(dmp);
  }
  const maxAge = ages.length ? Math.max(...ages) : null;
  const limit = Number(job.lidar_cache_max_age_days) || 180;

  let level = "ok";
  const info = (text) => ({ text, warn: false });
  const lines = [info(t("web.js.sources.lidar_info"))];
  if (degraded || mode === "1g" || mode === "mixed") {
    level = "warn";
    lines.unshift({
      text: t(mode === "mixed" ? "web.js.sources.degraded_part" : "web.js.sources.degraded_all"),
      warn: true,
    });
  }
  const leafless = !!(job.dmp_leafless || (meta && meta.dmp_leafless));
  const flownDates = [];
  if (leafless) {
    level = "warn";
    const flown = (meta && meta.dmp_leafless_sheets) || [];
    for (const sh of flown) {
      const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(sh.acquired_on || "");
      if (!m) continue;
      const txt = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3])).toLocaleDateString(LOCALE);
      if (!flownDates.includes(txt)) flownDates.push(txt);
    }
    const partial = flown.length > 0 && flown.length < sheets.length;
    lines.unshift({
      text: t("web.js.sources.leafless", {
        where: t(partial ? "web.js.sources.part_of_area" : "web.js.sources.this_area"),
        dates: flownDates.length ? ` (${flownDates.join(", ")})` : "",
      }),
      warn: true,
    });
  }
  if (maxAge != null && (level === "warn" || maxAge > limit)) {
    lines.push(
      info(
        t("web.js.sources.downloaded", { when: daysAgoText(maxAge) }) +
          (maxAge > limit ? t("web.js.sources.redownload") : "")
      )
    );
  } else if (maxAge != null) {
    lines.push(
      info(
        t("web.js.sources.current", { when: daysAgoText(maxAge) })
      )
    );
  } else if (level === "ok") {
    lines.push(info(t("web.js.sources.ok")));
  }

  const detail = [dmpLabel];
  if (degraded) detail.push(t("web.js.sources.d_degraded"));
  if (flownDates.length) detail.push(t("web.js.sources.d_flown", { v: flownDates.join(", ") }));
  if (maxAge != null) detail.push(t("web.js.sources.d_cache", { n: Math.round(maxAge), limit }));
  if (sheets.length) {
    detail.push(t("web.js.sources.d_sheets", { v: sheets.map((s) => s.mapnom).filter(Boolean).join(", ") }));
  }
  detail.push(t("web.js.sources.d_age"));
  return { level, lines, detail: detail.join(" · ") };
}

function renderJobSources(el, job) {
  if (!el) return;
  const info = jobSourcesInfo(job);
  el.classList.toggle("hidden", !info);
  el.classList.toggle("warn", !!info && info.level === "warn");
  if (!info) {
    el.innerHTML = "";
    return;
  }
  // ⚠ a zvýraznění jen u vět o skutečném problému; běžné informace o zdrojích zůstávají neutrální.
  // Upozornění pro příjemce mapy (DTM se pro mapu používá, ale bylo nedostupné) je informativní, ne chyba.
  const warnings = info.lines.filter((l) => l.warn);
  const notices = info.lines.filter((l) => !l.warn && l.notice);
  const notes = info.lines.filter((l) => !l.warn && !l.notice);
  el.innerHTML =
    warnings.map((l) => `<div class="sources-warn">⚠ ${escapeHtml(l.text)}</div>`).join("") +
    notices.map((l) => `<div class="sources-notice">ℹ ${escapeHtml(l.text)}</div>`).join("") +
    (notes.length ? `<div>${notes.map((l) => escapeHtml(l.text)).join(" ")}</div>` : "") +
    `<details class="sources-detail"><summary>${escapeHtml(t("web.js.sources.technical"))}</summary>` +
    `<code>${escapeHtml(info.detail)}</code></details>`;
}

/** Lidské názvy kroků jobu (štítky z app/pipeline/job_progress.py). */
const BUILD_STEP_LABELS = {
  "kopie LAZ z předchozího jobu": t("web.js.step.laz_copy"),
  "stažení LiDAR": t("web.js.step.lidar_download"),
  "stažení ZABAGED": t("web.js.step.zabaged_download"),
  "mřížka mapy": t("web.js.step.grid"),
  "příprava LiDAR": t("web.js.step.lidar_prep"),
  "výškové modely": t("web.js.step.dem"),
  "příprava ZABAGED": t("web.js.step.zabaged_prep"),
  "vrstevnice": t("web.js.step.contours"),
  "vegetace": t("web.js.step.vegetation"),
  "srázy": t("web.js.step.cliffs"),
  "kupky a ďolíky": t("web.js.step.knolls"),
  "OSM pěšiny a objekty": t("web.js.step.osm"),
  "stínování reliéfu": t("web.js.step.hillshade"),
  "referenční podklady": t("web.js.step.reference"),
  "RÚIAN a AOPK": t("web.js.step.ruian"),
  "DTM kraje": t("web.js.step.dtm"),
  "data BGT": t("web.js.step.bgt"),
  "data AV": t("web.js.step.av"),
  "data FMZK": t("web.js.step.fmzk"),
  "data Straßenbefahrung": t("web.js.step.sb"),
  "data Plan de voirie": t("web.js.step.pdv"),
  "data BD TOPO": t("web.js.step.bdtopo"),
  "data ETAK": t("web.js.step.etak"),
  "data ALKIS": t("web.js.step.alkis"),
  "data ZBGIS": t("web.js.step.zbgis"),
  "data BDOT10k": t("web.js.step.bdot10k"),
  "data GRB": t("web.js.step.grb"),
  "data YLRE": t("web.js.step.ylre"),
  "data GeoDanmark": t("web.js.step.geodanmark"),
  "data Planimetrics": t("web.js.step.planimetrics"),
  "data Catastro": t("web.js.step.catastro"),
  "data Overture": t("web.js.step.overture"),
  "polohopis a vegetace": t("web.js.step.map_planimetry"),
  "silnice a cesty": t("web.js.step.map_roads"),
  "ploty, budovy a oliva": t("web.js.step.map_fences"),
  "slučování zdrojů a odsun od cest": t("web.js.step.map_merge"),
  "zjednodušení a zápis mapy": t("web.js.step.map_write"),
  "převod do OCAD": t("web.js.step.ocad"),
  "náhled mapy": t("web.js.step.preview"),
  "balení ZIP": t("web.js.step.zip"),
  "sestavení mapy a ZIP": t("web.js.step.assemble"),
  "balení výstupu": t("web.js.step.pack"),
};

/**
 * Štítek kroku z logu (česky, viz job_progress.py) pro panel průběhu. Čeština beze změny (log zůstává česky),
 * ostatní jazyky přes BUILD_STEP_LABELS; hlavička kroku v logu má velké první písmeno, plán ne.
 */
function stepLabel(raw) {
  const text = String(raw || "").trim();
  if (LANG === "cs") return capitalizeCs(text);
  const key = text.charAt(0).toLowerCase() + text.slice(1);
  return BUILD_STEP_LABELS[text] || BUILD_STEP_LABELS[key] || capitalizeCs(text);
}

/** Úlohy na pozadí (``background_task`` v pipeline, česky v logu) → klíč katalogu. */
const BACKGROUND_KEYS = {
  "Podklady ortofoto, mapy a stínování": "refs_bundle",
  "Ortofoto": "ortho",
  "Ortofoto pro ulice sprintu": "ortho_sprint",
  "Ortofoto pro vegetaci": "ortho_veg",
  "Katastrální mapa": "cadastre",
  "Katastr vektorově": "cadastre_vector",
  "Snímky Sentinel-2": "sentinel",
  "Podklad OpenStreetMap": "osm_base",
  "Mapa ZTM": "ztm",
  "Podklad DTM kraje – plochy (ZPS)": "dtm_areas",
  "Podklad DTM kraje – linie a body (ZPS)": "dtm_lines",
  "Náhled DMP OK": "dmpok",
  "Stínování reliéfu (podklady)": "hillshade_refs",
  "Stínování reliéfu (DMR 5G)": "hillshade_dmr",
  "Data OpenStreetMap": "osm_data",
  "Data DTM kraje": "dtm_data",
  "Data BGT (PDOK)": "nl_bgt",
  "Data AV (geodienste.ch)": "ch_av",
  "Data FMZK (Stadt Wien)": "at_fmzk",
  "Straßenbefahrung a ALKIS (GDI Berlin)": "de_sb",
  "Plan de voirie (Ville de Paris)": "fr_pdv",
  "Data BD TOPO (IGN)": "fr_bdtopo",
  "Data ETAK (Maa- ja Ruumiamet)": "ee_etak",
  "Data ALKIS (katastr země)": "de_alkis",
  "Data ZBGIS (ÚGKK SR)": "sk_zbgis",
  "Data BDOT10k (GUGiK)": "pl_bdot10k",
  "Data GRB (Digitaal Vlaanderen)": "be_grb",
  "Data YLRE (Helsingin kaupunki)": "fi_hel",
  "Data GeoDanmark (Datafordeler)": "dk_geodanmark",
  "Planimetrics (NYC, Washington DC)": "us_city",
  "Data Catastro (DG Catastro)": "es_catastro",
  "Budovy Overture Maps": "overture",
};

function backgroundLabel(name) {
  const key = LANG === "cs" ? null : BACKGROUND_KEYS[name];
  return key ? t(`web.js.bg.${key}`) : name;
}

/** Důvody přeskočení kroku (``progress.skip(..., reason=…)`` v run_job.py) → klíč katalogu. */
const SKIP_REASON_KEYS = {
  "online šablony": "online_templates",
  "chybí georef šablona": "no_georef_template",
  "mimo Česko": "outside_cz",
  "výšky z rastru": "raster_elevation",
  "chybí zdroj": "no_source",
  "kresba bez DTM": "no_dtm",
  "kresba z OSM a ZABAGED": "drawn_osm_zabaged",
  "kresba z OSM": "drawn_osm",
  "z předchozího jobu": "previous_job",
  vypnuto: "off",
};

function skipReason(reason) {
  const text = String(reason || "");
  if (LANG === "cs" || !text) return text;
  const key = SKIP_REASON_KEYS[text];
  if (key) return t(`web.js.skip.${key}`);
  const src = text.match(/^výšky ze zdroje země \((.+)\)$/);
  return src ? t("web.js.skip.country_elevation", { src: src[1] }) : text;
}

/** Zdroje dat (klíče z app/pipeline/build_stats.py). */
const BUILD_SOURCE_LABELS = {
  lidar_dmr: t("web.js.source.lidar_dmr"),
  lidar_dmp: t("web.js.source.lidar_dmp"),
  zabaged: t("web.js.source.zabaged"),
  osm: t("web.js.source.osm"),
  dtm: t("web.js.source.dtm"),
  nl_bgt: t("web.js.source.nl_bgt"),
  ch_av: t("web.js.source.ch_av"),
  at_fmzk: t("web.js.source.at_fmzk"),
  de_sb: t("web.js.source.de_sb"),
  fr_pdv: t("web.js.source.fr_pdv"),
  fr_bdtopo: t("web.js.source.fr_bdtopo"),
  ee_etak: t("web.js.source.ee_etak"),
  de_alkis: t("web.js.source.de_alkis"),
  sk_zbgis: t("web.js.source.sk_zbgis"),
  pl_bdot10k: t("web.js.source.pl_bdot10k"),
  be_grb: t("web.js.source.be_grb"),
  fi_hel: t("web.js.source.fi_hel"),
  dk_geodanmark: t("web.js.source.dk_geodanmark"),
  us_city: t("web.js.source.us_city"),
  es_catastro: t("web.js.source.es_catastro"),
  overture: t("web.js.source.overture"),
  ruian: t("web.js.source.ruian"),
  aopk: t("web.js.source.aopk"),
  katastr: t("web.js.source.katastr"),
  reference: t("web.js.source.reference"),
};

const BUILD_MAP_LABELS = { les: t("web.js.map.type_forest"), mtbo: t("web.js.map.type_mtbo"), sprint: t("web.js.map.type_sprint") };

/** Kraje podle NUTS kódu (balíky DTM ČÚZK). */
const NUTS_KRAJ = {
  CZ010: t("web.js.region.cz010"), CZ020: t("web.js.region.cz020"), CZ031: t("web.js.region.cz031"), CZ032: t("web.js.region.cz032"),
  CZ041: t("web.js.region.cz041"), CZ042: t("web.js.region.cz042"), CZ051: t("web.js.region.cz051"), CZ052: t("web.js.region.cz052"),
  CZ053: t("web.js.region.cz053"), CZ063: t("web.js.region.cz063"), CZ064: t("web.js.region.cz064"), CZ071: t("web.js.region.cz071"),
  CZ072: t("web.js.region.cz072"), CZ080: t("web.js.region.cz080"),
};

/** Řádek o přípravě DTM na pozadí (DTM se připravuje souběžně; v plánu je krok „DTM kraje“ = čekání na ni před sestavením map). */
function dtmBackgroundText(bg) {
  if (!bg) return "";
  const foreign = { nl_bgt: "bgt", ch_av: "av", at_fmzk: "fmzk", de_sb: "sb", fr_pdv: "pdv", fr_bdtopo: "bdtopo", ee_etak: "etak", de_alkis: "alkis", sk_zbgis: "zbgis", pl_bdot10k: "bdot10k", be_grb: "grb", fi_hel: "ylre", us_city: "planimetrics", es_catastro: "catastro", overture: "overture" }[bg.source];  // obdoba DTM v cizině (app/pipeline/technical_maps.py)
  if (foreign) {
    if (bg.failed) return t(`web.js.${foreign}.failed`);
    return t(`web.js.${foreign}.text`, { n: bg.objects || 0, dur: formatDuration(bg.seconds) || "0 s" });
  }
  if (bg.failed) return t("web.js.dtm.failed");
  if (!bg.packages) return t("web.js.dtm.none");
  const where = (bg.regions || []).map((k) => NUTS_KRAJ[k] || k).join(", ");
  const d = String(bg.date || "");
  const date = /^\d{8}$/.test(d) ? new Date(Number(d.slice(0, 4)), Number(d.slice(4, 6)) - 1, Number(d.slice(6))).toLocaleDateString(LOCALE) : "";
  const src = [where, date ? t("web.js.dtm.export_at", { v: date }) : "", t("web.js.dtm.packages", { n: bg.packages })].filter(Boolean).join(", ");
  let text = t("web.js.dtm.text", { src, dur: formatDuration(bg.seconds) || "0 s" });
  if (bg.wait_seconds != null) {
    text += bg.wait_seconds >= 1
      ? t("web.js.dtm.waited", { dur: formatDuration(bg.wait_seconds) })
      : t("web.js.dtm.ready_early");
  } else {
    text += ".";
  }
  return text;
}

function formatBytes(n) {
  const v = Number(n) || 0;
  const fmt = (x, d) => x.toLocaleString(LOCALE, { maximumFractionDigits: d, minimumFractionDigits: d });
  if (v >= 1e9) return `${fmt(v / 1e9, 1)} GB`;
  if (v >= 1e6) return `${fmt(v / 1e6, v >= 1e8 ? 0 : 1)} MB`;
  if (v >= 1e3) return `${fmt(v / 1e3, 0)} kB`;
  return v > 0 ? `${v} B` : "–";
}

/** Kroky se stejným štítkem (krok začatý víckrát) sečte, pořadí podle prvního výskytu. */
function mergedBuildSteps(steps) {
  const out = [];
  const byLabel = new Map();
  for (const st of steps || []) {
    if (!st || !st.label) continue;
    const prev = byLabel.get(st.label);
    if (prev) {
      prev.seconds += Number(st.seconds) || 0;
      prev.skipped = prev.skipped && !!st.skipped;
      continue;
    }
    const row = { label: st.label, seconds: Number(st.seconds) || 0, skipped: !!st.skipped, reason: st.reason || "" };
    byLabel.set(st.label, row);
    out.push(row);
  }
  return out;
}

/** Sekce „Statistiky zpracování“ u doběhlého jobu: souhrn, časy kroků, data podkladů. */
function renderJobStats(job) {
  const box = document.getElementById("detail-stats");
  if (!box) return;
  const stats = job && job.build_stats;
  const steps = stats ? mergedBuildSteps(stats.steps) : [];
  const sources = (stats && stats.sources) || {};
  const srcKeys = Object.keys(sources);
  const show = !!stats && !jobIsLive(job.status) && (steps.length > 0 || srcKeys.length > 0);
  box.classList.toggle("hidden", !show);
  if (!show) return;

  const total = Number(stats.total_seconds) || steps.reduce((a, st) => a + st.seconds, 0);
  const dataTotal = (Number(stats.downloaded_bytes) || 0) + (Number(stats.cached_bytes) || 0);
  const summaryParts = [t("web.js.stats.summary")];
  if (total) summaryParts.push(formatDuration(total));
  if (dataTotal) summaryParts.push(t("web.js.stats.data_of", { v: formatBytes(dataTotal) }));
  document.getElementById("detail-stats-summary").textContent = summaryParts.join(" · ");

  const facts = [];
  if (total) facts.push([t("web.js.stats.total_time"), formatDuration(total)]);
  if (dataTotal) {
    const parts = [];
    if (stats.downloaded_bytes) parts.push(t("web.js.stats.newly_downloaded", { v: formatBytes(stats.downloaded_bytes) }));
    if (stats.cached_bytes) parts.push(t("web.js.stats.from_cache", { v: formatBytes(stats.cached_bytes) }));
    facts.push([t("web.js.stats.source_data"), `${formatBytes(dataTotal)} (${parts.join(", ")})`]);
  }
  if (stats.area_km2) facts.push([t("web.js.stats.area"), `${Number(stats.area_km2).toLocaleString(LOCALE, { maximumFractionDigits: 2 })} km²`]);
  if (stats.lidar_sheets) facts.push([t("web.js.stats.lidar_sheets"), String(stats.lidar_sheets)]);
  if (stats.dtm != null) {
    const dtmMaps = job.dtm_summary && job.dtm_summary.maps
      ? Object.keys(job.dtm_summary.maps).filter((t) => job.dtm_summary.maps[t])
      : [];
    const dtmNames = BUILD_MAP_LABELS;
    facts.push([
      t("web.js.stats.dtm_drawing"),
      stats.dtm
        ? dtmMaps.length
          ? t("web.js.stats.yes_maps", { v: dtmMaps.map((ty) => dtmNames[ty] || ty).join(", ") })
          : t("web.js.stats.yes")
        : t("web.js.stats.no"),
    ]);
  }
  if (stats.output_zip_bytes) facts.push([t("web.js.stats.zip_size"), formatBytes(stats.output_zip_bytes)]);
  if (stats.app_version) facts.push([t("web.js.stats.app_version"), stats.app_version]);

  const maps = (stats.maps || []).filter((m) => m && m.name);
  const parallel = maps.length > 1 && maps.every((m) => m.parallel);
  const mapsNote = maps.length
    ? t("web.js.stats.maps_note", {
        list: maps.map((m) => `${BUILD_MAP_LABELS[m.name] || m.name} ${formatDuration(m.seconds)}`).join(", "),
        par: parallel ? t("web.js.stats.parallel") : "",
      })
    : "";

  const shown = steps.filter((st) => !st.skipped);
  const skipped = steps.filter((st) => st.skipped);
  const stepItems = shown
    .map((st) => {
      const name = BUILD_STEP_LABELS[st.label] || st.label;
      const pct = total > 0 ? Math.round((st.seconds / total) * 100) : 0;
      const pctText = pct < 1 ? t("web.js.stats.under_pct") : `${pct} %`;
      const sub = st.label === "sestavení mapy a ZIP" && mapsNote
        ? `<span class="stats-sub">${escapeHtml(mapsNote)}</span>`
        : "";
      return (
        `<li><span>${escapeHtml(name)}</span>` +
        `<span class="stats-time">${escapeHtml(formatDuration(st.seconds) || "0 s")} · ${pctText}</span>` +
        `<span class="stats-bar" aria-hidden="true"><i style="width:${Math.min(100, Math.max(0, pct))}%"></i></span>` +
        sub +
        `</li>`
      );
    })
    .join("");
  const skippedNote = skipped.length
    ? `<p class="stats-note">${t("web.js.stats.skipped", {
        list: skipped
          .map((st) => escapeHtml((BUILD_STEP_LABELS[st.label] || st.label) + (st.reason ? ` (${skipReason(st.reason)})` : "")))
          .join(", "),
      })}</p>`
    : "";

  const dtmBg = (stats.background || []).find((b) => b && b.name === "dtm");
  const dtmNote = stats.dtm ? dtmBackgroundText(dtmBg) : "";

  const order = Object.keys(BUILD_SOURCE_LABELS);
  srcKeys.sort((a, b) => (order.indexOf(a) + 1 || 99) - (order.indexOf(b) + 1 || 99));
  const rows = srcKeys
    .map((k) => {
      const v = sources[k] || {};
      return (
        `<tr><th scope="row">${escapeHtml(BUILD_SOURCE_LABELS[k] || k)}</th>` +
        `<td>${formatBytes(v.downloaded_bytes)}</td><td>${formatBytes(v.cached_bytes)}</td></tr>`
      );
    })
    .join("");
  const table = srcKeys.length
    ? `<h4>${escapeHtml(t("web.js.stats.source_data"))}</h4><table class="stats-table">` +
      `<caption>${escapeHtml(t("web.js.stats.cache_caption"))}</caption>` +
      `<thead><tr><th scope="col">${escapeHtml(t("web.js.stats.col_source"))}</th><th scope="col">${escapeHtml(t("web.js.stats.col_new"))}</th><th scope="col">${escapeHtml(t("web.js.stats.col_cache"))}</th></tr></thead>` +
      `<tbody>${rows}</tbody>` +
      `<tfoot><tr><td>${escapeHtml(t("web.js.stats.total"))}</td><td>${formatBytes(stats.downloaded_bytes)}</td><td>${formatBytes(stats.cached_bytes)}</td></tr></tfoot>` +
      `</table>`
    : "";

  document.getElementById("detail-stats-body").innerHTML =
    (facts.length
      ? `<h4>${escapeHtml(t("web.js.stats.h_summary"))}</h4><dl class="stats-facts">${facts
          .map(([k, v]) => `<dt>${escapeHtml(k)}</dt><dd>${escapeHtml(v)}</dd>`)
          .join("")}</dl>`
      : "") +
    (stepItems
      ? `<h4>${escapeHtml(t("web.js.stats.h_steps"))}</h4><ol class="stats-steps">${stepItems}</ol>` +
        `<p class="stats-note">${escapeHtml(t("web.js.stats.steps_note"))}</p>`
      : "") +
    skippedNote +
    (dtmNote ? `<h4>${escapeHtml(t("web.js.stats.h_background"))}</h4><p class="stats-bg">${escapeHtml(dtmNote)}</p>` : "") +
    table;
}

function setJobActionLinks(job) {
  const dl = document.getElementById("detail-download");
  const prev = document.getElementById("detail-preview");
  const georefBtn = document.getElementById("detail-download-georef");
  syncFeedbackForJob(job);
  // Privátní: ZIP/PNG jen e-mailem — na stránce jobu žádné download odkazy.
  if (jobIsPrivate(job)) {
    dl.classList.add("hidden");
    prev.classList.add("hidden");
    if (georefBtn) georefBtn.classList.add("hidden");
    return;
  }
  dl.href = `/api/jobs/${job.id}/download`;
  dl.classList.toggle("hidden", !job.has_output);
  if (georefBtn) {
    georefBtn.href = `/api/jobs/${job.id}/download/georef-previews`;
    georefBtn.classList.toggle("hidden", !job.has_georef_previews);
  }
  prev.href = `/api/jobs/${job.id}/preview.png`;
  prev.classList.toggle("hidden", !job.has_preview);
}

/** Feedback u jobu — lze odeslat i během běhu; vždy s job_id. */
function syncFeedbackForJob(job) {
  const box = document.getElementById("job-feedback");
  const feedbackJob = document.getElementById("feedback-job-id");
  const submitBtn = document.getElementById("feedback-submit");
  const contactEl = document.getElementById("feedback-contact");
  const commentEl = document.getElementById("feedback-comment");
  const hasJob = !!(job && job.id);
  if (box) box.classList.toggle("hidden", !hasJob);
  if (feedbackJob) feedbackJob.value = hasJob ? job.id : "";
  // Nikdy disabled kvůli statusu — odeslat jde i u running/queued.
  if (submitBtn) submitBtn.disabled = false;
  if (contactEl) contactEl.disabled = false;
  if (commentEl) commentEl.disabled = false;
}

function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

let detailJob = null;

async function fillJobDetail(id) {
  const job = await api(`/api/jobs/${id}`);
  detailJob = job;
  selectedJobStatus = job.status;
  syncDetailLogVisibility(job);
  const privateNote = jobIsPrivate(job)
    ? jobIsLive(job.status)
      ? t("web.js.job.private_live_note")
      : t("web.js.job.private_done_note")
    : "";
  document.getElementById("detail-title").textContent = job.name;
  setDetailStatus(t("web.js.job.state_line", { state: jobStatusLabel(job.status), scale: jobScaleLabel(job) }) + privateNote);
  const timingEl = document.getElementById("detail-timing");
  if (timingEl) {
    timingEl.textContent = jobTimingText(job);
    timingEl.classList.toggle("hidden", !timingEl.textContent);
  }
  renderJobSources(document.getElementById("detail-sources"), job);
  setJobActionLinks(job);
  renderJobDetailExtras(job);
  renderJobStats(job);
  const img = document.getElementById("detail-img");
  // Privátní: náhled PNG jen e-mailem.
  if (!jobIsPrivate(job) && job.has_preview) {
    img.dataset.failedFor = "";
    img.src = `/api/jobs/${id}/preview.png?t=${Date.now()}`;
    img.classList.remove("hidden");
  } else {
    img.classList.add("hidden");
    if (jobIsPrivate(job)) img.removeAttribute("src");
  }
  return job;
}

async function selectJob(id) {
  // Klik na job v seznamu (nebo přepnutí) zruší zámek „Generování spuštěno“.
  if (generateStartedJobId) clearGenerateStarted();
  const same = selectedJobId === id;
  selectedJobId = id;
  if (!same) {
    logAfter = 0;
    logSettledForJob = null;
    document.getElementById("detail-log").textContent = "";
    resetDetailProgress();
  }
  setJobsView("detail");
  await fillJobDetail(id);
  await loadJobs();
  const card = document.querySelector(".jobs-card");
  if (card) card.scrollTop = 0;
}

/** Průběh vybraného jobu: jen řádky s hlavičkami kroků (plán, [n/N], Hotovo). */
let detailProgressLines = [];
let detailProgress = null;

function resetDetailProgress() {
  detailProgressLines = [];
  detailProgress = null;
}

/** Stavy hotového / neúspěšného jobu: lidská chyba, Zkusit znovu, Co dál, věta o zavření stránky. */
function renderJobDetailExtras(job) {
  const priv = jobIsPrivate(job);
  const live = jobIsLive(job.status);
  const failed = job.status === "failed";
  const errBox = document.getElementById("detail-error");
  const hasErr = Boolean(job.error) && (failed || job.status === "done_with_errors");
  if (errBox) {
    errBox.classList.toggle("hidden", !hasErr);
    if (hasErr) {
      document.getElementById("detail-error-human").textContent = friendlyJobError(job.error, { status: job.status });
      document.getElementById("detail-error-text").textContent = job.error;
    }
  }
  const retry = document.getElementById("detail-retry");
  if (retry) retry.classList.toggle("hidden", !failed);
  const tplBtn = document.getElementById("detail-use-template");
  if (tplBtn) tplBtn.classList.toggle("hidden", failed);
  const dl = document.getElementById("detail-download");
  const done = job.status === "done" || job.status === "done_with_errors";
  if (dl) dl.classList.toggle("download-main", done && !priv && Boolean(job.has_output));
  const next = document.getElementById("detail-next");
  if (next) next.classList.toggle("hidden", !(done && !priv && job.has_output));
  // Stáří a druh výškových dat země i u hotové mapy (API `data_notes`, jen mimo Česko).
  const dataNote = document.getElementById("detail-data-note");
  if (dataNote) {
    const notes = done && Array.isArray(job.data_notes) ? job.data_notes : [];
    if (notes.length) {
      const lead = document.createElement("strong");
      lead.textContent = t("web.js.data_note.done_lead");
      dataNote.replaceChildren(lead, " " + notes.join(" "));
    } else {
      dataNote.replaceChildren();
    }
    dataNote.hidden = !notes.length;
  }
  const closeHint = document.getElementById("detail-close-hint");
  if (closeHint) closeHint.classList.toggle("hidden", !live || priv);
  const prog = document.getElementById("detail-progress");
  if (prog) prog.classList.toggle("hidden", !live);
}

/** Překreslí průběh po krocích (jen live joby). Volá se při každém pollu, čas tedy běží. */
function renderJobProgress(job) {
  const box = document.getElementById("detail-progress");
  if (!box || !job || !jobIsLive(job.status)) return;
  const text = document.getElementById("detail-progress-text");
  const meter = document.getElementById("detail-meter");
  const list = document.getElementById("detail-steps");
  if (job.status !== "running") {
    const pos = job.queue_position;
    text.textContent = t("web.js.progress.queued", { pos: pos ? t("web.js.progress.queue_pos", { n: pos }) : "" });
    list.innerHTML = "";
    list._html = "";
    const bgTitleQ = document.getElementById("detail-bg-title");
    const bgListQ = document.getElementById("detail-bg");
    if (bgTitleQ) bgTitleQ.classList.add("hidden");
    if (bgListQ) {
      bgListQ.innerHTML = "";
      bgListQ._html = "";
      bgListQ.classList.add("hidden");
    }
    meter.hidden = true;
    return;
  }
  meter.hidden = false;
  const prog = detailProgress;
  const steps = prog ? prog.steps : [];
  const startedElapsed = elapsedSinceIso(job.started_at);
  const elapsed = startedElapsed != null ? startedElapsed : prog ? prog.elapsed : null;
  const est = (myJobRecord(job.id) || {}).estimate_minutes;
  const parts = [];
  if (prog && prog.total) parts.push(t("web.js.progress.step", { n: Math.max(1, prog.current), total: prog.total }));
  else parts.push(t("web.js.progress.preparing"));
  if (elapsed != null) parts.push(t("web.js.progress.running", { v: formatDuration(elapsed) }));
  const left = remainingText(Number(est), elapsed);
  if (left) parts.push(left);
  text.textContent = parts.join(" · ");
  const doneCount = steps.filter((st) => STEP_FINISHED_STATES.has(st.state)).length;
  const hasNow = steps.some((st) => st.state === "now");
  const pct = steps.length
    ? Math.min(100, Math.round(((doneCount + (hasNow ? 0.5 : 0)) / steps.length) * 100))
    : 0;
  meter.setAttribute("aria-valuenow", String(pct));
  meter.querySelector("i").style.width = `${pct}%`;
  const html = steps
    .map((st) => {
      const mark = { done: "✓", reused: "✓", now: "●", skipped: "–", unavailable: "⚠" }[st.state] || "○";
      const noteKey = { skipped: "skipped", unavailable: "unavailable", reused: "reused" }[st.state];
      const note = noteKey ? ` <span class="step-note">${escapeHtml(t(`web.js.progress.${noteKey}`))}${st.note ? ` (${escapeHtml(st.note)})` : ""}</span>` : "";
      const cur = st.state === "now" ? ' aria-current="step"' : "";
      return `<li class="step-${st.state}"${cur}><span class="step-mark" aria-hidden="true">${mark}</span> ${escapeHtml(st.label || "…")}${note}</li>`;
    })
    .join("");
  if (list._html !== html) {
    list.innerHTML = html;
    list._html = html;
  }
  const bgTitle = document.getElementById("detail-bg-title");
  const bgList = document.getElementById("detail-bg");
  if (bgTitle && bgList) {
    const bg = prog && prog.background ? prog.background : [];
    const bgHtml = bg
      .map((b) => {
        const mark = b.state === "now" ? "●" : b.state === "unavailable" ? "⚠" : b.state === "failed" ? "✗" : "✓";
        const cls = b.state === "now" ? "step-now" : b.state === "unavailable" ? "step-unavailable" : b.state === "failed" ? "step-failed" : "step-done";
        const noteText = b.state === "cached" ? t("web.js.progress.bg_cached") : b.state === "unavailable" ? t("web.js.progress.bg_unavailable") : b.state === "failed" ? t("web.js.progress.bg_failed") : b.state === "done" ? b.note : "";
        const note = noteText ? ` <span class="step-note">${escapeHtml(noteText)}</span>` : "";
        return `<li class="${cls}"><span class="step-mark" aria-hidden="true">${mark}</span> ${escapeHtml(backgroundLabel(b.name))}${note}</li>`;
      })
      .join("");
    bgTitle.classList.toggle("hidden", !bg.length);
    bgList.classList.toggle("hidden", !bg.length);
    if (bgList._html !== bgHtml) {
      bgList.innerHTML = bgHtml;
      bgList._html = bgHtml;
    }
  }
}

async function refreshLog() {
  if (!selectedJobId) return;
  if (logSettledForJob === selectedJobId) return;
  const jobId = selectedJobId;
  const after = logAfter;
  const data = await api(`/api/jobs/${jobId}/log?after=${after}`);
  // Souběžné volání (výběr jobu + polling) mezitím log už připsalo nebo se změnil job.
  if (selectedJobId !== jobId || logAfter !== after) return;
  const pre = document.getElementById("detail-log");
  const hadNew = data.lines.length > 0;
  for (const line of data.lines) {
    pre.textContent += line.line + "\n";
    logAfter = line.id;
    // Průběh se čte z původního (českého) řádku; ``line`` je v jazyce stránky (app/log_i18n.py).
    const src = line.src || line.line;
    if (PROGRESS_LINE_RE.test(src)) detailProgressLines.push(src);
  }
  if (hadNew) detailProgress = parseJobProgress(detailProgressLines);
  if (jobIsLive(selectedJobStatus)) {
    if (hadNew) pre.scrollTop = pre.scrollHeight;
    return;
  }
  logSettledForJob = selectedJobId;
}

let jobSubmitInFlight = false;
/** Po úspěšném startu: světle červené „Generování spuštěno“ dokud se formulář/job nezmění. */
let generateStartedJobId = null;

function clearGenerateStarted() {
  if (!generateStartedJobId) return;
  generateStartedJobId = null;
  const btn = document.getElementById("submit-btn");
  if (btn) {
    btn.disabled = false;
    btn.classList.remove("generate-started");
  }
  updateSubmitButtonLabel();
}

function markGenerateStarted(jobId) {
  generateStartedJobId = jobId;
  const btn = document.getElementById("submit-btn");
  if (!btn) return;
  btn.disabled = true;
  btn.classList.add("generate-started");
  btn.textContent = t("web.js.form.generation_started");
}

// --- Vlastní výšková data zadavatele (app/user_sources.py; blok jen na Omapic se zapnutým USER_SOURCES) ---

/** Karta s nahráním je na stránce a výřez neleží v Česku (s českými daty se nepoužije). */
function userSourcesAvailable() {
  return Boolean(document.getElementById("user-sources") && (!lastSheets || lastSheets.country !== "CZ"));
}

// Volba uživatele nad mapou; výřez mimo nabízené země si vlastní data vynutí, v Česku se nepoužijí.
let elevationChoice = "auto";

/** Výšky dodá zadavatel (zvolil to, nebo je výřez jinak nemá). */
function ownDataMode() {
  return userSourcesAvailable() && (elevationChoice === "own" || ownDataRequired());
}

// Přepínač „stáhne Omapic / vlastní soubor“ u terénu a povrchu; bez kliknutí rozhodne výřez (userSourceOwn).
const userSourceChoice = {};

/** Výřez v zemi, kde druhou polovinu výšek umíme stáhnout. */
function userSourcesCovered() {
  return Boolean(lastSheets && !ownDataRequired());
}

/** Dodá tento druh (dtm / dsm) zadavatel? Terén mimo pokryté země vždy, povrch v pokryté zemi jen na přání. */
function userSourceOwn(kind) {
  if (kind === "dtm" && ownDataRequired()) return true;
  if (userSourceChoice[kind]) return userSourceChoice[kind] === "own";
  const input = document.getElementById(`user_${kind}`);
  return kind === "dtm" || !userSourcesCovered() || Boolean(input && input.files.length);
}

/** Vybrané soubory podle druhu: [terén[], povrch[]] (jeden soubor nebo víc dlaždic); druh, který dodáme my, je prázdný. */
function userSourceFiles() {
  return USER_SOURCE_KINDS.map((kind) => {
    const input = document.getElementById(`user_${kind}`);
    return input && input.files && userSourceOwn(kind) ? Array.from(input.files) : [];
  });
}

/** Přepínače a pole souborů terénu a povrchu podle výřezu a volby. */
function syncUserSourceRows() {
  for (const kind of USER_SOURCE_KINDS) {
    const row = document.querySelector(`.user-sources-row[data-kind="${kind}"]`);
    if (!row) continue;
    const own = userSourceOwn(kind);
    for (const radio of row.querySelectorAll('input[type="radio"]')) radio.checked = (radio.value === "own") === own;
    const outside = ownDataRequired();
    row.querySelector(".segmented").hidden = kind === "dtm" && outside;
    row.querySelector("[data-auto-label]").textContent = t(outside ? "web.js.user_sources.no_surface" : "web.js.user_sources.auto");
    const input = document.getElementById(`user_${kind}`);
    input.hidden = !own;
    input.disabled = !own; // co stáhneme my, se neodešle
  }
}

/** Výřez mimo nabízené země: spočítat jde jen z nahraných výšek. */
function ownDataRequired() {
  return Boolean(lastSheets && lastSheets.own_data_required);
}

/** Zadavatel vybral aspoň jeden vlastní soubor (a vlastní data platí pro výřez). */
function userSourcesActive() {
  return ownDataMode() && userSourceFiles().some((files) => files.length);
}

function userSourcesMaxMb() {
  const box = document.getElementById("user-sources");
  return Number((box && box.dataset.maxMb) || 0) || 95;
}

/** Chyba vlastních dat před odesláním (null = v pořádku); hlavní kontrola je na serveru. */
function userSourcesProblem() {
  const kinds = userSourceFiles();
  const missing = USER_SOURCE_KINDS.find((kind, i) => userSourceOwn(kind) && !kinds[i].length);
  if (missing) return t(`web.js.user_sources.missing_${missing}`);
  const maxFiles = Number(document.getElementById("user-sources").dataset.maxFiles) || 40;
  if (kinds.some((files) => files.length > maxFiles)) return t("web.js.user_sources.too_many", { max: maxFiles });
  const files = kinds.flat();
  for (const f of files) {
    if (!/\.tiff?$/i.test(f.name) || userSourceBad.has(f.name)) return t("web.js.user_sources.not_tiff", { name: f.name });
  }
  const size = files.reduce((sum, f) => sum + f.size, 0) / 1e6;
  const max = userSourcesMaxMb();
  if (size > max) return t("web.js.user_sources.too_big", { size: size.toFixed(1), max });
  const consent = document.getElementById("user_sources_consent");
  if (!consent || !consent.checked) return t("web.js.user_sources.consent");
  return null;
}

/** Úvod karty: odkaz na portál státu výřezu, nebo co nahrát, když ho neznáme. */
function renderUserSourcesLead(box) {
  const lead = document.getElementById("user-sources-lead");
  if (!lead) return;
  const portal = lastSheets && lastSheets.portal;
  const add = (tag, text) => {
    const el = document.createElement(tag);
    el.textContent = text;
    lead.appendChild(el);
    return el;
  };
  lead.textContent = "";
  box.classList.toggle("has-portal", Boolean(portal));
  if (portal) {
    add("b", t("web.js.user_sources.lead_portal", { country: portal.country }));
    const line = add("p", "");
    const link = document.createElement("a");
    link.href = portal.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = new URL(portal.url).hostname;
    line.append(link, ` – ${portal.note}`);
    add("p", t("web.js.user_sources.lead_portal_steps"));
  } else if (ownDataRequired()) {
    add("b", t("web.js.user_sources.lead_unknown"));
    add("p", t("web.js.user_sources.lead_unknown_note"));
  } else {
    add("p", t(lastSheets ? "web.js.user_sources.lead_covered" : "web.js.user_sources.lead_none"));
  }
}

/** Volba výšek nad mapou podle výřezu: mimo nabízené země jen vlastní, v Česku jen naše. */
function syncElevationChoice() {
  const own = ownDataMode();
  for (const radio of document.querySelectorAll('input[name="elevation_ui"]')) {
    radio.checked = (radio.value === "own") === own;
    radio.disabled = radio.value === "own" ? !userSourcesAvailable() : ownDataRequired();
  }
  const note = document.getElementById("elevation-choice-note");
  if (!note) return;
  const key = ownDataRequired() ? "note_required" : userSourcesAvailable() ? "" : "note_czechia";
  note.hidden = !key;
  note.textContent = key ? t(`web.js.user_sources.${key}`) : "";
}

/** Ukáže kartu s nahráním podle volby a výřezu; s vybranými soubory vynutí Soukromě. */
function syncUserSources() {
  const box = document.getElementById("user-sources");
  if (!box) return;
  syncElevationChoice();
  box.hidden = !ownDataMode();
  box.disabled = box.hidden; // vypnutá pole se s formulářem neodešlou
  renderUserSourcesLead(box);
  syncUserSourceRows();
  const active = userSourcesActive();
  const privateEl = document.getElementById("private");
  if (privateEl && !document.getElementById("paid-note")) {
    if (active && !privateEl.checked) {
      privateEl.checked = true;
      privateEl.dispatchEvent(new Event("change", { bubbles: true }));
    }
    privateEl.disabled = active;
    privateEl.title = active ? t("web.js.user_sources.private_forced") : "";
  }
  const cmdWrap = document.getElementById("user-sources-cmd-wrap");
  const cmd = document.getElementById("user-sources-cmd");
  if (cmdWrap && cmd) {
    const text = userSourcesCropCommand();
    cmdWrap.hidden = !text;
    cmd.textContent = text;
  }
  const status = document.getElementById("user-sources-status");
  if (status) {
    const files = userSourceFiles().flat();
    if (!active) {
      status.textContent = ownDataRequired() ? t("web.js.user_sources.needed") : "";
      status.classList.toggle("warn", ownDataRequired());
    } else if (ownDataRequired() && !userSourceOwn("dsm") && !userSourcesProblem()) {
      status.textContent = t("web.js.user_sources.no_surface_note");
      status.classList.remove("warn");
    } else {
      const problem = userSourcesProblem();
      const size = files.reduce((sum, f) => sum + f.size, 0) / 1e6;
      status.textContent = problem || t("web.js.user_sources.ready", { size: size.toFixed(1), files: files.length });
      status.classList.toggle("warn", Boolean(problem));
    }
  }
}

/** Příkaz gdalwarp na ořez vlastních dat na výřez s okrajem ~200 m (server ořízne na výřez + 200 m). */
function userSourcesCropCommand() {
  const parts = ((document.getElementById("bbox-input") || {}).value || "").split(",").map(Number);
  if (parts.length !== 4 || parts.some((n) => !Number.isFinite(n))) return "";
  const [w, s, e, n] = parts;
  const dLat = 0.002;
  const dLon = dLat / Math.max(0.2, Math.cos((((s + n) / 2) * Math.PI) / 180));
  const te = [w - dLon, s - dLat, e + dLon, n + dLat].map((x) => x.toFixed(5)).join(" ");
  const base = `gdalwarp -te_srs EPSG:4326 -te ${te} -co COMPRESS=DEFLATE -co TILED=YES`;
  return USER_SOURCE_KINDS.filter(userSourceOwn)
    .map((kind) => `${base} ${kind}_source.tif ${kind}.tif`)
    .join("\n");
}

/** Hlavička TIFF (II*\0 / MM\0* a BigTIFF) – rychlá kontrola v prohlížeči, ať se nenahrává zbytečně. */
async function checkTiffHeader(file) {
  try {
    const head = new Uint8Array(await file.slice(0, 4).arrayBuffer());
    const le = head[0] === 0x49 && head[1] === 0x49 && (head[2] === 42 || head[2] === 43) && head[3] === 0;
    const be = head[0] === 0x4d && head[1] === 0x4d && head[2] === 0 && (head[3] === 42 || head[3] === 43);
    return le || be;
  } catch (_err) {
    return true; // nečitelné v prohlížeči: rozhodne server
  }
}

(() => {
  if (!document.getElementById("user-sources")) return;
  for (const kind of USER_SOURCE_KINDS) {
    const input = document.getElementById(`user_${kind}`);
    if (!input) continue;
    for (const radio of document.querySelectorAll(`input[name="user_${kind}_ui"]`)) {
      radio.addEventListener("change", () => {
        userSourceChoice[kind] = radio.value;
        syncUserSources();
        refreshSubmitChecklist();
      });
    }
    input.addEventListener("change", async () => {
      for (const f of Array.from(input.files || [])) {
        if (await checkTiffHeader(f)) userSourceBad.delete(f.name);
        else userSourceBad.add(f.name);
      }
      syncUserSources();
      refreshSubmitChecklist();
    });
  }
  document.getElementById("user_sources_consent")?.addEventListener("change", syncUserSources);
  for (const radio of document.querySelectorAll('input[name="elevation_ui"]')) {
    radio.addEventListener("change", () => {
      elevationChoice = radio.value;
      updateSubmitButtonLabel();
    });
  }
  syncUserSources();
})();

document.getElementById("job-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (jobSubmitInFlight || generateStartedJobId) return;
  const form = e.target;
  const btn = document.getElementById("submit-btn");
  clearFormError();
  if (form.name && !form.name.value.trim()) {
    showFormError(t("web.js.form.err_name"));
    form.name.focus();
    return;
  }
  if (!form.map_scale || !form.map_scale.value) {
    showFormError(t("web.js.form.err_scale"));
    if (form.map_scale) form.map_scale.focus();
    return;
  }
  if (!isSprintSelected() && !selectedMapTypes().length) {
    showFormError(t("web.js.map.pick_type"));
    document.getElementById("map_type_les")?.focus();
    return;
  }
  if (!form.contour_interval || !form.contour_interval.value) {
    showFormError(t("web.js.form.err_contour"));
    if (form.contour_interval) form.contour_interval.focus();
    return;
  }
  if (!document.getElementById("bbox-input").value) {
    showFormError(t("web.js.form.err_bbox"));
    document.getElementById("bbox-map")?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }
  const ownElevation = userSourcesActive();
  if (ownDataMode() && !ownElevation) {
    showFormError(t(ownDataRequired() ? "web.js.user_sources.needed" : "web.js.user_sources.pick_or_auto"));
    document.getElementById("user-sources")?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }
  if (!bboxAllowed && !(ownElevation && userSourceFiles().every((files) => files.length) && lastSheets && lastSheets.too_large_reason === "elevation")) {
    showFormError(
      (lastSheets && lastSheets.hint) ||
        (lastSheets && isSprintSelected() && lastSheets.sprint_hint) ||
        (lastSheets && forestLimitApplies() && lastSheets.forest_hint) ||
        t("web.js.form.err_bbox_big", { mtbo: mtboMaxAreaKm2, forest: forestMaxAreaKm2, sprint: sprintMaxAreaKm2 })
    );
    document.getElementById("bbox-map")?.scrollIntoView({ behavior: "smooth", block: "center" });
    return;
  }
  if (ownElevation) {
    const problem = userSourcesProblem();
    if (problem) {
      showFormError(problem);
      document.getElementById("user-sources")?.scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
  }
  const privateEl = document.getElementById("private");
  if (privateEl && privateEl.checked) {
    const emailEl = document.getElementById("notify_email");
    const email = (emailEl && emailEl.value || "").trim();
    if (!email || !email.includes("@") || !email.split("@").pop().includes(".")) {
      showFormError(t("web.js.form.err_private_email"));
      if (emailEl) emailEl.focus();
      return;
    }
  }
  const estimateAtSubmit = selectedEstimateMinutes();
  jobSubmitInFlight = true;
  btn.disabled = true;
  btn.textContent = t("web.js.form.creating");
  let startedId = null;
  try {
    const fd = new FormData(form);
    fd.set("private", privateEl && privateEl.checked ? "1" : "0");
    if (ownElevation) {
      btn.textContent = t("web.js.user_sources.uploading");
    } else {
      for (const key of ["user_dtm", "user_dsm", "user_epsg", "user_sources_consent"]) fd.delete(key);
    }
    const job = await api("/api/jobs", { method: "POST", body: fd });
    if (job && job.order_pending) {
      // Placená doména: job vznikne až po potvrzení odkazu z e-mailu.
      showFormNotice(job.message || "");
      return;
    } else if (job && job.duplicate_skipped) {
      const msg =
        job.duplicate_message ||
        t("web.js.form.duplicate");
      showFormError(msg);
    } else if (job && jobIsPrivate(job)) {
      const mail =
        (job.options && job.options.notify_email) ||
        (document.getElementById("notify_email") || {}).value ||
        "";
      showFormNotice(
        t(ownElevation ? "web.js.user_sources.started" : "web.js.form.private_started", {
          mail: mail || t("web.js.form.your_email"),
        })
      );
      if (job.id) startedId = job.id;
    } else if (job && job.id) {
      clearFormNotice();
      startedId = job.id;
    }
    if (startedId) {
      addMyJob(job, estimateAtSubmit);
      saveLastOptions();
      // První mapa v tomto prohlížeči: rovnou ukaž „Moje mapy“ (uložená volba záložky má přednost).
      if (!storageGet(JOBS_TAB_KEY)) jobsTab = "mine";
      syncJobsTabs();
    }
    await selectJob(job.id);
    if (startedId && MOBILE_MQ.matches) {
      document.querySelector(".jobs-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }
  } catch (err) {
    showFormError(err.message);
    await loadJobs();
  } finally {
    jobSubmitInFlight = false;
    if (startedId) {
      // selectJob výše mohl smazat zámek; nastav až po auto-výběru nového jobu.
      markGenerateStarted(startedId);
    } else {
      btn.disabled = false;
      btn.classList.remove("generate-started");
      updateSubmitButtonLabel();
    }
  }
});

// Obálka povoleného území + okraj (výřez smí přesahovat hranici). Výchozí = Česko, zpřesní `/api/coverage`.
let CZ = { south: 48.35, west: 11.85, north: 51.25, east: 19.1 };
const COVERAGE_MARGIN = { lat: 0.2, lng: 0.3 };
let coverageCountries = [];
let ownDataAnywhere = false;

function czBounds() {
  return L.latLngBounds([CZ.south, CZ.west], [CZ.north, CZ.east]);
}

// Posun mapy smí o kus za povolené území (doladění výřezu u okraje, legenda nezakryje roh);
// dál pruží zpět, aby se uživatel neztratil (Petr 2026-11-20).
const MAP_PAN_PAD = 0.25;
const MAP_PAN_VISCOSITY = 0.75;

function panBounds() {
  return czBounds().pad(MAP_PAN_PAD);
}

function inCzechia(latlng) {
  return (
    latlng.lat >= CZ.south &&
    latlng.lat <= CZ.north &&
    latlng.lng >= CZ.west &&
    latlng.lng <= CZ.east
  );
}

const BBOX_INITIAL_VIEW = { center: [49.8, 15.5], zoom: 7 };
let bboxViewTouched = false;

const BBOX_MAP_HEIGHT_KEY = "podkladarna-bbox-map-height";
const BBOX_MAP_HEIGHT_MIN = 200;
const BBOX_MAP_HEIGHT_MAX = 1200;

function clampBboxMapHeight(px) {
  const n = Math.round(Number(px));
  if (!Number.isFinite(n)) return null;
  return Math.min(BBOX_MAP_HEIGHT_MAX, Math.max(BBOX_MAP_HEIGHT_MIN, n));
}

function applyBboxMapHeight(px, { persist = false } = {}) {
  const el = document.getElementById("bbox-map");
  if (!el) return;
  const height = clampBboxMapHeight(px);
  if (height == null) return;
  el.style.height = `${height}px`;
  if (bboxMap) bboxMap.invalidateSize({ animate: false });
  if (persist) {
    try {
      localStorage.setItem(BBOX_MAP_HEIGHT_KEY, String(height));
    } catch (_) {
      /* private mode / quota */
    }
  }
}

function restoreBboxMapHeight() {
  try {
    const raw = localStorage.getItem(BBOX_MAP_HEIGHT_KEY);
    if (raw == null || raw === "") return;
    applyBboxMapHeight(raw, { persist: false });
  } catch (_) {
    /* ignore */
  }
}

function initBboxMapResize() {
  const handle = document.getElementById("bbox-map-resize");
  const el = document.getElementById("bbox-map");
  if (!handle || !el) return;

  let dragging = false;
  let startY = 0;
  let startH = 0;

  const onMove = (clientY) => {
    if (!dragging) return;
    applyBboxMapHeight(startH + (clientY - startY), { persist: false });
  };

  const stopDrag = (clientY) => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove("is-dragging");
    document.body.style.cursor = "";
    document.body.style.userSelect = "";
    if (clientY != null) onMove(clientY);
    const h = clampBboxMapHeight(el.getBoundingClientRect().height);
    if (h != null) applyBboxMapHeight(h, { persist: true });
  };

  handle.addEventListener("pointerdown", (e) => {
    if (e.button != null && e.button !== 0) return;
    e.preventDefault();
    dragging = true;
    startY = e.clientY;
    startH = el.getBoundingClientRect().height;
    handle.classList.add("is-dragging");
    document.body.style.cursor = "ns-resize";
    document.body.style.userSelect = "none";
    try {
      handle.setPointerCapture(e.pointerId);
    } catch (_) {
      /* older browsers */
    }
  });

  handle.addEventListener("pointermove", (e) => {
    if (!dragging) return;
    e.preventDefault();
    onMove(e.clientY);
  });

  handle.addEventListener("pointerup", (e) => stopDrag(e.clientY));
  handle.addEventListener("pointercancel", () => stopDrag(null));
}

function initBboxMap() {
  const clearBtn = document.getElementById("bbox-clear");
  if (clearBtn) clearBtn.addEventListener("click", clearBbox);
  const el = document.getElementById("bbox-map");
  if (!el) return;
  if (typeof L === "undefined") {
    setSheetInfo(t("web.js.bbox.leaflet_failed"), "err");
    return;
  }
  restoreBboxMapHeight();
  const bounds = czBounds();
  loadCoverage();
  bboxMap = L.map(el, {
    scrollWheelZoom: true,
    maxBounds: bounds.pad(MAP_PAN_PAD),
    maxBoundsViscosity: MAP_PAN_VISCOSITY,
    minZoom: 5,
    worldCopyJump: false,
  }).setView(BBOX_INITIAL_VIEW.center, BBOX_INITIAL_VIEW.zoom);
  // Uživatel s mapou pohnul dřív, než přišlo /api/coverage → úvodní pohled už neměnit.
  bboxMap.once("dragstart zoomstart", () => {
    bboxViewTouched = true;
  });
  const tileOpts = {
    maxZoom: 18,
    noWrap: true,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a>',
  };
  // Přes Cloudflare OSM často padá (Referer / Rocket Loader).
  // Lokální náhled na NAS: OSM přímo. Záloha: proxy /tiles/ přes origin.
  const osm = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", tileOpts);
  let usedProxy = false;
  osm.on("tileerror", () => {
    if (usedProxy) return;
    usedProxy = true;
    bboxMap.removeLayer(osm);
    L.tileLayer("/tiles/{z}/{x}/{y}.png", tileOpts).addTo(bboxMap);
  });
  osm.addTo(bboxMap);
  bboxMap.on("click", onMapClick);
  initBboxBadge();
  initBboxMapResize();
  // Po obnovení výšky z localStorage ještě jednou po layoutu.
  requestAnimationFrame(() => {
    if (bboxMap) bboxMap.invalidateSize({ animate: false });
  });
}

/** Povolené země domény (obrys, obálka) – posun mapy po celém území a šedá maska mimo něj. */
async function loadCoverage() {
  let data;
  try {
    data = await api("/api/coverage");
  } catch (_) {
    return; // zůstane výchozí obálka Česka
  }
  const items = (data && Array.isArray(data.countries) ? data.countries : []).filter(
    (c) => Array.isArray(c.bounds) && c.bounds.length === 4
  );
  if (!items.length) return;
  coverageCountries = items;
  CZ = {
    south: Math.min(...items.map((c) => c.bounds[0])) - COVERAGE_MARGIN.lat,
    west: Math.min(...items.map((c) => c.bounds[1])) - COVERAGE_MARGIN.lng,
    north: Math.max(...items.map((c) => c.bounds[2])) + COVERAGE_MARGIN.lat,
    east: Math.max(...items.map((c) => c.bounds[3])) + COVERAGE_MARGIN.lng,
  };
  // Doména s nahráním vlastních výšek: výřez smí být kdekoli (mimo nabízené země jen s vlastními daty).
  ownDataAnywhere = Boolean(data.own_data);
  if (ownDataAnywhere) CZ = { south: -80, west: -180, north: 84, east: 180 };
  if (!bboxMap) return;
  bboxMap.setMaxBounds(panBounds());
  updateBboxMinZoom();
  bboxMap.on("resize", updateBboxMinZoom);
  addShowAllControl();
  applyInitialCoverageView();
  const holes = [];
  for (const c of items) {
    const g = c.geometry || {};
    const polys = g.type === "Polygon" ? [g.coordinates] : g.type === "MultiPolygon" ? g.coordinates : [];
    for (const poly of polys) {
      if (poly && poly[0]) holes.push(poly[0].map(([lng, lat]) => [lat, lng]));
    }
  }
  if (!holes.length) return;
  const portals = Array.isArray(data.portals) ? data.portals : [];
  // I s dírami: Trentino leží v díře obrysu Itálie, jen s vnějšími prstenci by ho pravidlo evenodd zašedilo.
  for (const p of portals) {
    for (const poly of p.geometry.coordinates) holes.push(...poly.map((ring) => ring.map(([lng, lat]) => [lat, lng])));
  }
  const world = [[-89, -179], [-89, 179], [89, 179], [89, -179]];
  L.polygon([world, ...holes], {
    stroke: true,
    color: "#666",
    weight: 1,
    fillColor: "#000",
    fillOpacity: 0.18,
    interactive: false,
  }).addTo(bboxMap);
  addPortalLayers(portals);
  addDataAvailabilityLayers(items, portals.length > 0);
}

/** Modře státy, kde si výšky stáhne zadavatel sám z portálu (Petr 2026-12-23); nabízené země se kreslí přes ně. */
function addPortalLayers(portals) {
  const color = DATA_COLORS.portal;
  for (const p of portals) {
    const polys = ((p.geometry || {}).coordinates || []).map((poly) => poly.map((ring) => ring.map(([lng, lat]) => [lat, lng])));
    if (polys.length) L.polygon(polys, { color, weight: 1, fillColor: color, fillOpacity: 0.16, interactive: false }).addTo(bboxMap);
  }
}

// Země podle časového pásma prohlížeče (jen v prohlížeči, bez IP a bez dalšího dotazu; VPN ho nemění).
const TIMEZONE_COUNTRY = {
  "Europe/Prague": "CZ",
  "Europe/Bratislava": "SK",
  "Europe/Amsterdam": "NL",
  "Europe/Zurich": "CH",
  "Europe/Vienna": "AT",
  "Europe/Berlin": "DE",
  "Europe/Busingen": "DE",
  "Europe/Paris": "FR",
  "Europe/Tallinn": "EE",
  "Europe/Rome": "IT",
  "Europe/Brussels": "BE",
  "Europe/Helsinki": "FI",
  "Europe/Luxembourg": "LU",
  "Europe/Vaduz": "LI",
  "Europe/Warsaw": "PL",
  "Europe/London": "GB-ENG",
};

function browserCountry() {
  try {
    return TIMEZONE_COUNTRY[Intl.DateTimeFormat().resolvedOptions().timeZone] || "";
  } catch (_) {
    return "";
  }
}

function countryBounds(c) {
  const [s, w, n, e] = c.bounds;
  return L.latLngBounds([s, w], [n, e]);
}

function allCoverageBounds() {
  if (!coverageCountries.length) return czBounds();
  const b = countryBounds(coverageCountries[0]);
  for (const c of coverageCountries.slice(1)) b.extend(countryBounds(c));
  return b;
}

/** Odzoomovat jde tak, aby byla vidět všechna dostupná území najednou (i na úzkém mobilu), a o stupeň dál. */
function updateBboxMinZoom() {
  if (!bboxMap) return;
  bboxMap.setMinZoom(2); // getBoundsZoom ořízne výsledek na aktuální minZoom
  const fit = bboxMap.getBoundsZoom(czBounds(), false);
  bboxMap.setMinZoom(Math.max(2, Math.min(5, fit - 1)));
}

function addShowAllControl() {
  const ctl = L.control({ position: "topleft" });
  ctl.onAdd = () => {
    const bar = L.DomUtil.create("div", "leaflet-bar map-show-all");
    const a = L.DomUtil.create("a", "", bar);
    a.href = "#";
    a.setAttribute("role", "button");
    a.title = t("web.js.map.show_all");
    a.setAttribute("aria-label", t("web.js.map.show_all"));
    a.textContent = "⤢";
    L.DomEvent.disableClickPropagation(bar);
    L.DomEvent.on(a, "click", (e) => {
      L.DomEvent.preventDefault(e);
      bboxMap.fitBounds(allCoverageBounds(), { padding: [12, 12] });
    });
    return bar;
  };
  ctl.addTo(bboxMap);
}

/**
 * Úvodní pohled při více zemích: země podle časového pásma prohlížeče, jinak všechna území.
 * Jen když uživatel s mapou ještě nehnul a nemá výřez (např. načtený z odkazu).
 */
function applyInitialCoverageView() {
  if (!bboxMap || coverageCountries.length < 2 || bboxCorners.length || bboxViewTouched) return;
  const guess = coverageCountries.find((x) => x.code === browserCountry());
  bboxMap.fitBounds(guess ? countryBounds(guess) : allCoverageBounds(), { padding: [12, 12], animate: false });
}

// Barvy zvýraznění dostupných dat (legenda v mapě výběru).
const DATA_COLORS = { full: "#1f9d55", osm: "#d99a00", portal: "#2f6fd6" };

function geometryRings(g) {
  const polys = !g ? [] : g.type === "Polygon" ? [g.coordinates] : g.type === "MultiPolygon" ? g.coordinates : [];
  return polys.filter((p) => p && p[0]).map((p) => p[0].map(([lng, lat]) => [lat, lng]));
}

/** Zvýraznění území: zeleně výšky + technická mapa (obdoba DTM), oranžově jen výšky + OSM; legenda barev. */
/** Šrafa pro země, kde zeleň vychází jen základní (CSS `.green-basic` → `url(#green-basic-hatch)`). */
function ensureGreenHatch() {
  if (document.getElementById("green-basic-hatch")) return;
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("width", "0");
  svg.setAttribute("height", "0");
  svg.setAttribute("aria-hidden", "true");
  svg.style.position = "absolute";
  svg.innerHTML =
    '<defs><pattern id="green-basic-hatch" width="8" height="8" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">' +
    '<line x1="0" y1="0" x2="0" y2="8" stroke="#555" stroke-width="2" stroke-opacity="0.45"/></pattern></defs>';
  document.body.appendChild(svg);
}

function addDataAvailabilityLayers(items, hasPortals = false) {
  const smallAreas = L.layerGroup();
  let hasOsmOnly = false;
  let hasBasicGreen = false;
  for (const c of items) {
    const rings = geometryRings(c.geometry);
    if (!rings.length) continue;
    // Zeleň jen z výšky porostu (povrch ze snímků, PL, Bavorsko) – šrafa přes barvu kresby.
    if (c.green === "photo") {
      hasBasicGreen = true;
      ensureGreenHatch();
      L.polygon(rings, { stroke: false, className: "green-basic", interactive: false }).addTo(bboxMap);
    }
    // Technická mapa jen v části země (FR: Plan de voirie v Paříži) – země oranžově, to území zeleně.
    const area = geometryRings(c.technical_map_area);
    const full = c.technical_map !== false && !area.length;
    if (!full) hasOsmOnly = true;
    const color = full ? DATA_COLORS.full : DATA_COLORS.osm;
    L.polygon(rings, { color, weight: 1.5, fillColor: color, fillOpacity: 0.1, interactive: false }).addTo(bboxMap);
    const gaps = full ? geometryRings(c.technical_map_gaps) : [];
    if (gaps.length) {
      hasOsmOnly = true;
      L.polygon(gaps, {
        color: DATA_COLORS.osm,
        weight: 1,
        fillColor: DATA_COLORS.osm,
        fillOpacity: 0.22,
        interactive: false,
      }).addTo(bboxMap);
    }
    if (area.length) {
      L.polygon(area, {
        color: DATA_COLORS.full,
        weight: 1.5,
        fillColor: DATA_COLORS.full,
        fillOpacity: 0.22,
        interactive: false,
      }).addTo(bboxMap);
    }
    // Město (Vídeň, Berlín, Paříž) je v přehledu státu jen pár pixelů – značka, dokud se nepřiblíží.
    const lats = (area.length ? area : rings).flat().map((p) => p[0]);
    const lngs = (area.length ? area : rings).flat().map((p) => p[1]);
    const [s, w, n, e] = [Math.min(...lats), Math.min(...lngs), Math.max(...lats), Math.max(...lngs)];
    const dot = area.length ? DATA_COLORS.full : color;
    if (n - s < 1 && e - w < 1) {
      L.circleMarker([(s + n) / 2, (w + e) / 2], {
        radius: 7,
        color: dot,
        weight: 2,
        fillColor: dot,
        fillOpacity: 0.45,
        interactive: false,
      }).addTo(smallAreas);
    }
  }
  const SMALL_AREA_MAX_ZOOM = 8;
  const toggleSmall = () => {
    if (bboxMap.getZoom() <= SMALL_AREA_MAX_ZOOM) smallAreas.addTo(bboxMap);
    else bboxMap.removeLayer(smallAreas);
  };
  bboxMap.on("zoomend", toggleSmall);
  toggleSmall();

  // Vlevo dole (vpravo nahoře je stav výřezu). Na malé mapě sbalená do tlačítka; text legendy
  // gesta nechytá (pointer-events: none v CSS), posun i zoom jdou i přes ni, klik jen na hlavičku.
  const legend = L.control({ position: "bottomleft" });
  legend.onAdd = () => {
    const wrap = L.DomUtil.create("div", "map-legend");
    const toggle = L.DomUtil.create("button", "map-legend-toggle", wrap);
    toggle.type = "button";
    const title = L.DomUtil.create("span", "map-legend-title", toggle);
    title.textContent = t("web.js.legend.title");
    const chevron = L.DomUtil.create("span", "map-legend-chevron", toggle);
    chevron.setAttribute("aria-hidden", "true");
    const box = L.DomUtil.create("div", "map-legend-body", wrap);
    box.id = "map-legend-body";
    toggle.setAttribute("aria-controls", box.id);
    const setOpen = (open) => {
      wrap.classList.toggle("is-collapsed", !open);
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      toggle.title = open ? t("web.js.legend.hide") : t("web.js.legend.show");
    };
    const saved = storageGet(MAP_LEGEND_KEY);
    setOpen(saved ? saved === "open" : legendFitsMap());
    L.DomEvent.disableClickPropagation(toggle);
    L.DomEvent.on(toggle, "click", (e) => {
      L.DomEvent.preventDefault(e);
      const open = wrap.classList.contains("is-collapsed");
      setOpen(open);
      storageSet(MAP_LEGEND_KEY, open ? "open" : "closed");
    });
    const rows = [["full", t("web.js.legend.full")]];
    if (hasOsmOnly) rows.push(["osm", t("web.js.legend.osm_only")]);
    if (hasPortals) rows.push(["portal", t("web.js.legend.portal")]);
    rows.push(["outside", t(ownDataAnywhere ? "web.js.legend.outside_own" : "web.js.legend.outside")]);
    for (const [kind, label] of rows) {
      const row = L.DomUtil.create("div", "map-legend-row", box);
      const sw = L.DomUtil.create("span", `map-legend-swatch map-legend-${kind}`, row);
      sw.setAttribute("aria-hidden", "true");
      const txt = L.DomUtil.create("span", "", row);
      txt.textContent = label;
    }
    if (hasBasicGreen) {
      const gt = L.DomUtil.create("div", "map-legend-title map-legend-subtitle", box);
      gt.textContent = t("web.js.legend.green_title");
      for (const [kind, label] of [
        ["green-good", t("web.js.legend.green_good")],
        ["green-basic", t("web.js.legend.green_basic")],
      ]) {
        const row = L.DomUtil.create("div", "map-legend-row", box);
        const sw = L.DomUtil.create("span", `map-legend-swatch map-legend-${kind}`, row);
        sw.setAttribute("aria-hidden", "true");
        L.DomUtil.create("span", "", row).textContent = label;
      }
    }
    return wrap;
  };
  legend.addTo(bboxMap);
}

const MAP_LEGEND_KEY = "podkladarna-map-legend";

/** Rozbalená legenda jen na velké mapě a vysoké obrazovce; na notebooku a mobilu by zakryla kus mapy. */
function legendFitsMap() {
  const size = bboxMap ? bboxMap.getSize() : null;
  return Boolean(size && size.x >= 700 && size.y >= 450 && window.innerHeight >= 850);
}

function countryName(code) {
  const c = coverageCountries.find((x) => x.code === code);
  return (c && c.name) || code || "";
}

/** Věta o přesahu výřezu za hranici (kreslí se tam jen OSM); prázdná, když výřez leží v zemi. */
function outsideNoteText(data) {
  const share = Number(data && data.outside_share) || 0;
  if (share <= 0) return "";
  // Mimo Česko není LiDAR ani DTM ČÚZK; chybí jen místní velkoměřítková mapa (výšky mohou pokrývat víc).
  const key = data.country && data.country !== "CZ" ? "web.js.bbox.outside_note_foreign" : "web.js.bbox.outside_note";
  return t(key, {
    pct: Math.max(1, Math.round(share * 100)),
    country: countryName(data.country),
  });
}

function onMapClick(e) {
  if (!inCzechia(e.latlng)) {
    setSheetInfo(t("web.js.bbox.cz_only"), "err");
    return;
  }
  if (bboxCorners.length >= 2) {
    clearBbox();
  } else if (generateStartedJobId) {
    // Nový roh výřezu = změna mapy → zelené tlačítko zpět.
    clearGenerateStarted();
  }
  bboxCorners.push(e.latlng);
  if (bboxCorners.length === 1) {
    setSheetInfo("", "");
    refreshBboxBadge();
    bboxFirstCorner = L.circleMarker(e.latlng, { radius: 5, color: "#cc00cc" }).addTo(bboxMap);
  }
  if (bboxCorners.length === 2) {
    const b = L.latLngBounds(bboxCorners[0], bboxCorners[1]);
    // Bez fitBounds – uživatel už vidí výřez; dřívější maxZoom:14 zbytečně odzoomovalo.
    drawBboxRect(b);
    document.getElementById("bbox-input").value = bboxToInputValue(b);
    setReuseJob("");
    lookupSheets();
  }
}

function bboxToInputValue(b) {
  return [b.getWest(), b.getSouth(), b.getEast(), b.getNorth()].join(",");
}

function drawBboxRect(b) {
  if (bboxFirstCorner) {
    bboxMap.removeLayer(bboxFirstCorner);
    bboxFirstCorner = null;
  }
  bboxRect = L.rectangle(b, { color: "#cc00cc", weight: 2, fillOpacity: 0.15 }).addTo(bboxMap);
  addBboxHandles();
}

// Úchyty hotového výřezu: roh mění velikost (protější roh drží),
// křížek uprostřed posouvá celý obdélník. Listy SM5 se ověří po puštění.
const BBOX_CORNER_NAMES = ["sw", "nw", "ne", "se"];
const BBOX_MOVE_ICON =
  '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="none" stroke="currentColor" ' +
  'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" ' +
  'd="M12 3v18M3 12h18M12 3l-3 3M12 3l3 3M12 21l-3-3M12 21l3-3M3 12l3-3M3 12l3 3M21 12l-3-3M21 12l-3 3"/></svg>';

function bboxCornerLatLngs(b) {
  return [b.getSouthWest(), b.getNorthWest(), b.getNorthEast(), b.getSouthEast()];
}

function clampToCz(ll) {
  return L.latLng(
    Math.min(CZ.north, Math.max(CZ.south, ll.lat)),
    Math.min(CZ.east, Math.max(CZ.west, ll.lng))
  );
}

function removeBboxHandles() {
  if (bboxMap) bboxHandles.forEach((m) => bboxMap.removeLayer(m));
  bboxHandles = [];
}

function addBboxHandles() {
  removeBboxHandles();
  if (!bboxRect) return;
  const corners = bboxCornerLatLngs(bboxRect.getBounds());
  corners.forEach((ll, i) => {
    const handle = L.marker(ll, {
      draggable: true,
      autoPan: true,
      keyboard: false,
      title: t("web.js.bbox.handle_resize"),
      icon: L.divIcon({
        className: `bbox-handle bbox-handle-corner bbox-handle-${BBOX_CORNER_NAMES[i]}`,
        iconSize: null,
      }),
    });
    let fixed = null;
    handle.on("dragstart", () => {
      fixed = bboxCornerLatLngs(bboxRect.getBounds())[(i + 2) % 4];
      onBboxEditStart();
    });
    handle.on("drag", () => {
      const ll2 = clampToCz(handle.getLatLng());
      updateBboxDraft(L.latLngBounds(fixed, ll2), handle);
    });
    handle.on("dragend", commitBboxEdit);
    bboxHandles.push(handle.addTo(bboxMap));
  });
  const move = L.marker(bboxRect.getBounds().getCenter(), {
    draggable: true,
    autoPan: true,
    keyboard: false,
    title: t("web.js.bbox.handle_move"),
    icon: L.divIcon({
      className: "bbox-handle bbox-handle-move",
      html: BBOX_MOVE_ICON,
      iconSize: null,
    }),
  });
  let start = null;
  let startBounds = null;
  move.on("dragstart", () => {
    start = move.getLatLng();
    startBounds = bboxRect.getBounds();
    onBboxEditStart();
  });
  move.on("drag", () => {
    const cur = move.getLatLng();
    // Posun omezit tak, aby obdélník zůstal celý v obálce Česka.
    const dLat = Math.min(
      CZ.north - startBounds.getNorth(),
      Math.max(CZ.south - startBounds.getSouth(), cur.lat - start.lat)
    );
    const dLng = Math.min(
      CZ.east - startBounds.getEast(),
      Math.max(CZ.west - startBounds.getWest(), cur.lng - start.lng)
    );
    const sw = startBounds.getSouthWest();
    const ne = startBounds.getNorthEast();
    updateBboxDraft(
      L.latLngBounds([sw.lat + dLat, sw.lng + dLng], [ne.lat + dLat, ne.lng + dLng]),
      move
    );
  });
  move.on("dragend", commitBboxEdit);
  bboxHandles.push(move.addTo(bboxMap));
}

function positionBboxHandles(skip) {
  if (!bboxRect || bboxHandles.length !== 5) return;
  const b = bboxRect.getBounds();
  const pts = [...bboxCornerLatLngs(b), b.getCenter()];
  bboxHandles.forEach((m, i) => {
    if (m !== skip) m.setLatLng(pts[i]);
  });
}

// Hrubý rozměr pro živou odezvu při tažení; přesnou plochu (S-JTSK) vrátí /api/sheets.
function approxBboxSizeKm(b) {
  const rad = (((b.getSouth() + b.getNorth()) / 2) * Math.PI) / 180;
  const kmPerDegLat = 111.13295 - 0.55982 * Math.cos(2 * rad);
  const kmPerDegLng = 111.41284 * Math.cos(rad) - 0.0935 * Math.cos(3 * rad);
  const w = (b.getEast() - b.getWest()) * kmPerDegLng;
  const h = (b.getNorth() - b.getSouth()) * kmPerDegLat;
  return { w, h, area: w * h };
}

function onBboxEditStart() {
  // Změna výřezu = nová mapa: zelené tlačítko zpět, LiDAR ze starého jobu nesedí.
  if (generateStartedJobId) clearGenerateStarted();
  setReuseJob("");
  sheetsLookupSeq++;
  bboxAllowed = false;
  lastSheets = null;
  renderProbeNote();
  sheetsError = null;
  const sheetsInput = document.getElementById("sm5-sheets-input");
  if (sheetsInput) sheetsInput.value = "";
  updateSubmitButtonLabel();
}

function isSprintSelected() {
  const scale = document.getElementById("map_scale");
  return Boolean(scale && scale.value && currentMapKind() === "sprint");
}

/** Les bez MTBO (lesní měřítko, MTBO nezaškrtnuté) – menší strop plochy. */
function isForestOnlySelected() {
  return !isSprintSelected() && !selectedMapTypes().includes("mtbo");
}

/** Menší strop lesa: 1:7500, nebo les bez MTBO do 1:15 000 (hrubší les má strop jako MTBO). */
function forestLimitApplies() {
  const scale = currentScale();
  return scale <= 7500 || (isForestOnlySelected() && scale <= 15000);
}

function currentScale() {
  const scale = document.getElementById("map_scale");
  return scale && scale.value ? Number(scale.value) : NaN;
}

/** Strop, který by dalo zaškrtnutí MTBO na zvoleném měřítku (v 1:7500 stejný jako les). */
function mtboOfferKm2() {
  return currentScale() <= 7500 ? forestMaxAreaKm2 : mtboMaxAreaKm2;
}

function currentMaxAreaKm2() {
  if (isSprintSelected()) return Math.min(sprintMaxAreaKm2, bboxMaxAreaKm2);
  if (forestLimitApplies()) return Math.min(forestMaxAreaKm2, bboxMaxAreaKm2);
  return Math.min(mtboMaxAreaKm2, bboxMaxAreaKm2);
}

function updateBboxDraft(b, skip) {
  bboxRect.setBounds(b);
  positionBboxHandles(skip);
  const { w, h, area } = approxBboxSizeKm(b);
  setScalePaperSize(w, h);
  const limit = currentMaxAreaKm2();
  const tooLarge = area > limit;
  styleBboxRect(tooLarge);
  setSheetInfo("", "");
  bboxDraft = tooLarge
    ? { cls: "err", text: t("web.js.bbox.draft_too_large", { area: formatAreaKm2(area), limit: formatNumCz(limit) }) }
    : { cls: "", text: t("web.js.bbox.draft_ok", { size: formatSizeKm(w, h), area: formatAreaKm2(area) }) };
  refreshBboxBadge();
}

function commitBboxEdit() {
  if (!bboxRect) return;
  const b = bboxRect.getBounds();
  bboxCorners = [b.getSouthWest(), b.getNorthEast()];
  positionBboxHandles(null);
  document.getElementById("bbox-input").value = bboxToInputValue(b);
  lookupSheets();
}

function styleBboxRect(tooLarge) {
  const el = document.getElementById("bbox-map");
  if (el) el.classList.toggle("bbox-too-large", Boolean(tooLarge && bboxRect));
  if (!bboxRect) return;
  bboxRect.setStyle({
    color: tooLarge ? "#c00" : "#cc00cc",
    weight: 2,
    fillOpacity: 0.15,
  });
}

function setReuseJob(id) {
  const el = document.getElementById("reuse-job-id");
  if (el) el.value = id || "";
}

function updateResidualPavedControls() {
  const cb = document.getElementById("sprint_residual_paved");
  const opts = document.getElementById("residual-paved-options");
  if (!cb || !opts) return;
  opts.classList.toggle("hidden", !cb.checked);
}

function updateCliffControls() {
  const cliff = document.getElementById("kp_cliff_symbol");
  const sens = document.getElementById("kp_cliff_sensitivity");
  const sensLabel = document.getElementById("cliff-sensitivity-label");
  const sensHint = document.getElementById("cliff-sensitivity-hint");
  if (!cliff || !sens) return;
  const off = cliff.value === "off";
  sens.disabled = off;
  if (sensLabel) sensLabel.style.opacity = off ? "0.45" : "";
  if (sensHint) {
    const txt = document.getElementById("cliff-sensitivity-text");
    if (txt) {
      txt.textContent = off
        ? t("web.js.form.cliff_sens_off")
        : t("web.js.form.cliff_sens_hint");
    }
  }
  const symbolTxt = document.getElementById("cliff-symbol-text");
  if (symbolTxt) {
    symbolTxt.textContent = t("web.js.form.cliff_symbol_hint");
  }
}

/** Zadání jobu (název, výřez, volby) ze serveru do formuláře nové mapy; spustí až uživatel. */
async function loadJobTemplate(jobId, { trigger = null } = {}) {
  const form = document.getElementById("job-form");
  if (!form || !jobId) return;
  if (trigger) trigger.disabled = true;
  let tpl;
  try {
    tpl = await api(`/api/jobs/${encodeURIComponent(jobId)}/template`);
  } catch (err) {
    showFormError(t("web.js.form.template_failed", { err: err.message || err }));
    return;
  } finally {
    if (trigger) trigger.disabled = false;
  }
  clearFormError();
  clearGenerateStarted();
  applyFormOptions(tpl.form || {});
  if (form.name && tpl.name) form.name.value = tpl.name;
  // Soukromá mapa: režim zapnout znovu, e-mail se ze serveru neposílá – vyplní ho uživatel.
  const privateEl = document.getElementById("private");
  if (privateEl && tpl.source_private && !privateEl.checked) {
    privateEl.checked = true;
    privateEl.dispatchEvent(new Event("change", { bubbles: true }));
  }
  const bbox = tpl.bbox_wgs84;
  if (Array.isArray(bbox) && bbox.length === 4) {
    applyBbox(bbox[0], bbox[1], bbox[2], bbox[3], { reuseJobId: tpl.reuse_job_id || "" });
  } else {
    setReuseJob("");
  }
  refreshSettingsSummary();
  refreshSubmitChecklist();
  const parts = [
    t("web.js.form.template_loaded", { name: tpl.name || t("web.js.form.untitled") }),
  ];
  if (tpl.source_private) parts.push(t("web.js.form.template_private"));
  for (const note of tpl.notes || []) parts.push(note);
  showFormNotice(parts.join(" "));
  const formCard = document.querySelector(".job-form-card");
  if (formCard) formCard.scrollIntoView({ behavior: "smooth", block: "start" });
  form.name?.focus({ preventScroll: true });
}

function applyBbox(west, south, east, north, extra = {}) {
  if (!bboxMap || typeof L === "undefined") return;
  clearBbox({ keepReuse: true });
  setReuseJob(extra.reuseJobId || "");
  const sw = L.latLng(south, west);
  const ne = L.latLng(north, east);
  bboxCorners = [sw, ne];
  const b = L.latLngBounds(sw, ne);
  drawBboxRect(b);
  bboxMap.fitBounds(b, { padding: [24, 24], maxZoom: 16 });
  document.getElementById("bbox-input").value = [west, south, east, north].join(",");
  lookupSheets();
}

function clearBbox(opts = {}) {
  // Programatický applyBbox (keepReuse) nesmí shodit zámek po odeslání;
  // uživatelské vymazání / překreslení výřezu ano.
  if (!opts.keepReuse) clearGenerateStarted();
  removeBboxHandles();
  styleBboxRect(false);
  bboxCorners = [];
  bboxRect = null;
  bboxFirstCorner = null;
  sheetsLookupSeq++;
  dtmCoverage = null;
  renderDtmCoverage();
  bboxAllowed = false;
  lastSheets = null;
  renderProbeNote();
  recentSourceOutage = null;
  renderRecentOutage();
  bboxDraft = null;
  sheetsError = null;
  document.getElementById("bbox-input").value = "";
  const sheetsInput = document.getElementById("sm5-sheets-input");
  if (sheetsInput) sheetsInput.value = "";
  if (!opts.keepReuse) setReuseJob("");
  if (bboxMap) {
    bboxMap.eachLayer((layer) => {
      if (layer instanceof L.Rectangle || layer instanceof L.CircleMarker) {
        bboxMap.removeLayer(layer);
      }
    });
  }
  setSheetInfo("", "");
  updateSubmitButtonLabel();
}

// --- Česky formátovaná čísla a odznak stavu výřezu přímo na mapě ---
function formatNumCz(x, digits = 1) {
  return Number(x).toLocaleString(LOCALE, { minimumFractionDigits: 0, maximumFractionDigits: digits });
}

/** Rozměr: pod 1 km v metrech (na 10 m), jinak km na 1 desetinné místo. */
function formatLengthKm(km) {
  if (km < 1) return `${formatNumCz(Math.max(10, Math.round(km * 100) * 10), 0)} m`;
  return `${formatNumCz(km, 1)} km`;
}

function formatSizeKm(w, h) {
  const a = formatLengthKm(w);
  const b = formatLengthKm(h);
  // „800 × 600 m“ – stejnou jednotku řekni jen jednou.
  const unitA = a.split(" ").pop();
  return unitA === b.split(" ").pop() ? `${a.replace(` ${unitA}`, "")} × ${b}` : `${a} × ${b}`;
}

function sheetNamesText(data) {
  const names = (data.sheets || []).map((x) => x.mapnom).filter(Boolean);
  return names.length ? t("web.js.bbox.sheets", { v: names.join(", ") }) : "";
}

function setBboxBadge(cls, text) {
  if (!bboxBadgeEl) return;
  bboxBadgeEl.className = "bbox-badge" + (cls ? " " + cls : "");
  bboxBadgeEl.textContent = text;
}

function refreshBboxBadge() {
  if (!bboxBadgeEl) return;
  const hasBbox = Boolean((document.getElementById("bbox-input") || {}).value);
  if (!hasBbox) {
    setBboxBadge("", bboxCorners.length === 1 ? t("web.js.bbox.click_second") : t("web.js.bbox.click_two"));
    return;
  }
  if (bboxDraft && !lastSheets) {
    setBboxBadge(bboxDraft.cls, bboxDraft.text);
    return;
  }
  if (sheetsError) {
    setBboxBadge("err", `✕ ${sheetsError}`);
    return;
  }
  const data = lastSheets;
  if (!data) {
    setBboxBadge("", t("web.js.bbox.checking"));
    return;
  }
  const area = data.area_km2 != null ? formatAreaKm2(data.area_km2) : "";
  if (data.too_large) {
    if (data.too_large_reason === "sheets") {
      setBboxBadge("err", t("web.js.bbox.too_many_sheets", { count: data.count, max: data.max_sheets }));
    } else if (data.too_large_reason === "elevation") {
      setBboxBadge("err", t("web.js.bbox.no_elevation"));
    } else {
      setBboxBadge("err", t("web.js.bbox.draft_too_large", { area, limit: formatNumCz(data.max_area_km2 || bboxMaxAreaKm2) }));
    }
    return;
  }
  if (!data.count && data.needs_sheets !== false) {
    setBboxBadge("err", t("web.js.bbox.out_of_data"));
    return;
  }
  if (isSprintSelected() && data.sprint_hint) {
    setBboxBadge("err", t("web.js.bbox.too_large_sprint", { area, limit: formatNumCz(sprintMaxAreaKm2) }));
    return;
  }
  if (forestLimitApplies() && data.forest_hint) {
    setBboxBadge("err", t("web.js.bbox.too_large_forest", { area, limit: formatNumCz(forestMaxAreaKm2), mtbo: formatNumCz(mtboOfferKm2()) }));
    return;
  }
  if (Number(data.area_km2) > currentMaxAreaKm2() + 1e-6) {
    setBboxBadge("err", t("web.js.bbox.draft_too_large", { area, limit: formatNumCz(currentMaxAreaKm2()) }));
    return;
  }
  const limit = currentMaxAreaKm2();
  const mins = selectedEstimateMinutes();
  setBboxBadge(
    "ok",
    t("web.js.bbox.ok", { size: formatSizeKm(data.width_km, data.height_km), area, limit: formatNumCz(limit) }) +
      (mins != null ? t("web.js.bbox.ok_estimate", { n: mins }) : "")
  );
}

function initBboxBadge() {
  if (!bboxMap || typeof L === "undefined") return;
  const ctl = L.control({ position: "topright" });
  ctl.onAdd = () => {
    // Jen text stavu: gesta propouští na mapu (pointer-events: none v CSS).
    const div = L.DomUtil.create("div", "bbox-badge");
    bboxBadgeEl = div;
    return div;
  };
  ctl.addTo(bboxMap);
  refreshBboxBadge();
}

// --- Kontrolní seznam u tlačítka Spustit ---
function refreshSubmitChecklist() {
  const el = document.getElementById("submit-checklist");
  const form = document.getElementById("job-form");
  if (!el || !form) return;
  const scale = form.map_scale ? Number(form.map_scale.value) : NaN;
  const items = [
    [t("web.js.form.check_name"), Boolean(form.name && form.name.value.trim())],
    [t("web.js.form.check_type_scale"), Number.isFinite(scale) && scale > 0],
  ];
  const ownElevationOk =
    userSourcesActive() && userSourceFiles().every((files) => files.length) && lastSheets && lastSheets.too_large_reason === "elevation" && !userSourcesProblem();
  items.push([
    t("web.js.form.check_area"),
    Boolean(document.getElementById("bbox-input").value) && (bboxAllowed || Boolean(ownElevationOk)),
  ]);
  if (ownDataMode()) items.push([t("web.js.form.check_own_data"), userSourcesActive() && !userSourcesProblem()]);
  const privateEl = document.getElementById("private");
  if (privateEl && privateEl.checked) {
    const email = ((document.getElementById("notify_email") || {}).value || "").trim();
    items.push([t("web.js.form.check_email"), email.includes("@") && email.split("@").pop().includes(".")]);
  }
  el.innerHTML = items
    .map(([label, ok]) => `<span class="${ok ? "done" : "todo"}">${ok ? "✓" : "○"} ${label}</span>`)
    .join(" · ");
}

// --- Souhrn pokročilého nastavení (chips) ---
const SETTINGS_VALUE_NAMES = {
  veg_smooth: {
    0: t("web.js.settings.veg_pixels"),
    1: t("web.js.settings.veg_smooth"),
    2: t("web.js.settings.veg_simpl6"),
    3: t("web.js.settings.veg_simpl12"),
  },
  kp_cliff_symbol: {
    auto: t("web.js.settings.auto"),
    earth_bank: t("web.js.settings.cliff_earth"),
    symbol_206: t("web.js.settings.cliff_rock"),
    off: t("web.js.settings.off"),
  },
  dtm: { 1: t("web.js.settings.dtm_all"), auto: t("web.js.settings.dtm_sprint"), 0: t("web.js.settings.off") },
  kp_osm_objects: { auto: t("web.js.settings.osm_basic"), 1: t("web.js.settings.osm_all"), none: t("web.js.settings.osm_none") },
};

const SETTINGS_CHIPS = [
  { id: "contour_formlines", label: t("web.js.settings.chip_formlines") },
  { id: "contour_smooth", label: t("web.js.settings.chip_contour_smooth") },
  { id: "kp_vege_height", label: t("web.js.settings.chip_veg_height") },
  { id: "veg_smooth", label: t("web.js.settings.chip_veg_shape") },
  { id: "kp_cliff_symbol", label: t("web.js.settings.chip_cliff_symbol") },
  { id: "kp_cliff_sensitivity", label: t("web.js.settings.chip_cliff_sens"), skipWhen: () => (document.getElementById("kp_cliff_symbol") || {}).value === "off" },
  { id: "dtm", label: "DTM" },
  { id: "kp_osm_objects", label: t("web.js.settings.chip_osm") },
  { id: "output_georef", label: "GeoTIFF", bool: true },
  { id: "output_permits", label: t("web.js.settings.chip_permits"), bool: true },
  { id: "osm_tags", label: t("web.js.settings.chip_osm_tags"), bool: true },
  {
    id: "sprint_residual_paved",
    label: t("web.js.settings.chip_paved_gaps"),
    bool: true,
    skipWhen: () => {
      const wrap = document.getElementById("residual-paved-wrap");
      return !wrap || wrap.classList.contains("hidden");
    },
  },
];

/** Krátká hodnota pole: vlastní název, nebo text option před „–“ / „(“. */
function settingsChipValue(chip, el) {
  if (chip.bool) return el.checked ? t("web.js.stats.yes") : t("web.js.stats.no");
  const names = SETTINGS_VALUE_NAMES[chip.id];
  if (names && names[el.value] != null) return names[el.value];
  const opt = el.options[el.selectedIndex];
  const text = (opt ? opt.textContent : el.value).split(/\s+–\s+|\s*\(/)[0].trim();
  return text.charAt(0).toLowerCase() + text.slice(1);
}

/** Výchozí hodnota = jak je pole v HTML (selected / checked), nezávisle na obnově formuláře prohlížečem. */
function settingsDefaultValue(chip, el) {
  if (chip.bool) return el.defaultChecked;
  const opt = [...el.options].find((o) => o.defaultSelected) || el.options[0];
  return opt ? opt.value : "";
}

function refreshSettingsSummary() {
  const box = document.getElementById("settings-summary");
  if (!box) return;
  let changed = 0;
  const parts = [];
  for (const chip of SETTINGS_CHIPS) {
    const el = document.getElementById(chip.id);
    if (!el || (chip.skipWhen && chip.skipWhen())) continue;
    const isChanged = chip.bool
      ? el.checked !== settingsDefaultValue(chip, el)
      : el.value !== settingsDefaultValue(chip, el);
    if (isChanged) changed++;
    parts.push(
      `<span class="chip${isChanged ? " changed" : ""}">${chip.label}: ${escapeHtml(settingsChipValue(chip, el))}</span>`
    );
  }
  box.innerHTML = parts.join("");
  const mark = document.getElementById("advanced-changed");
  if (mark) mark.textContent = changed ? t("web.js.settings.changed", { n: changed }) : "";
}

// --- Kvalita DTM výřezu (odhad z velikosti balíků obcí, bez stahování) ---
let dtmCoverage = null;

async function loadDtmCoverage(bbox, seq) {
  dtmCoverage = null;
  renderDtmCoverage();
  try {
    const data = await api(`/api/dtm_coverage?bbox=${encodeURIComponent(bbox)}`);
    if (seq !== sheetsLookupSeq) return;
    dtmCoverage = data && data.available ? data : null;
  } catch (_) {
    dtmCoverage = null; // odhad je jen doplněk, chyba nic neukáže
  }
  renderDtmCoverage();
}

// --- Sonda zdrojů výřezu (/api/sheets `probe`): kde výšky nebo technická mapa výřez nepokrývají ---
function renderProbeNote() {
  const el = document.getElementById("probe-note");
  if (!el) return;
  const warnings = [...((lastSheets && !lastSheets.too_large && lastSheets.probe && lastSheets.probe.warnings) || [])];
  const big = lastSheets && !lastSheets.too_large && lastSheets.big_download;
  if (big && big.message) warnings.push(big.message); // velké stahování: mapa bude hotová později
  el.textContent = warnings.join(" ");
  el.hidden = !warnings.length;
  renderDataNote();
  renderDataLicenses();
}

/**
 * Zdroje dat a licence výřezu nad Spustit (/api/sheets `licenses`, jen mimo Česko; Petr 2026-11-19: jen informace,
 * bez povinného souhlasu). Texty jsou z `countries.yaml` jako v ZIPu a na stránce /licence.
 */
function renderDataLicenses() {
  const box = document.getElementById("data-licenses");
  if (!box) return;
  const lic = lastSheets && !lastSheets.too_large && lastSheets.licenses;
  if (!lic) {
    box.hidden = true;
    return;
  }
  const cite = document.getElementById("data-licenses-cite");
  if (cite) cite.textContent = lic.citation ? t("web.js.licenses.cite", { citation: lic.citation }) : "";
  const list = document.getElementById("data-licenses-list");
  if (list) {
    list.replaceChildren(
      ...(lic.lines || []).map((line) => {
        const li = document.createElement("li");
        li.textContent = line;
        return li;
      }),
    );
  }
  box.hidden = false;
}

/**
 * Stáří a druh dat země (/api/sheets `probe.data_notes`, jen mimo Česko a jen kde to mění kresbu) nad Spustit:
 * uživatel se může rozhodnout mapu negenerovat. Lesní důsledky (zeleň) se u sprintu neukazují.
 */
function renderDataNote() {
  const el = document.getElementById("data-note");
  if (!el) return;
  const info = lastSheets && !lastSheets.too_large && lastSheets.probe && lastSheets.probe.data_notes;
  const sprint = isSprintSelected();
  const notes = ((info && info.notes) || []).filter((n) => !(n.forest_only && sprint)).map((n) => n.text);
  if (!notes.length) {
    el.replaceChildren();
    el.hidden = true;
    return;
  }
  const lead = document.createElement("strong");
  lead.textContent = t("web.js.data_note.lead");
  const body = document.createElement("span");
  body.append(lead, " " + [info.summary, ...notes, t("web.js.data_note.tail")].filter(Boolean).join(" "));
  el.replaceChildren(body);
  el.hidden = false;
}

function renderDtmCoverage() {
  renderProbeNote();
  const el = document.getElementById("dtm-coverage-note");
  if (!el) return;
  const sel = document.getElementById("dtm");
  const level = dtmCoverage && dtmCoverage.level;
  if (!level || level === "unknown" || (sel && sel.value === "0")) {
    el.hidden = true;
    el.textContent = "";
    return;
  }
  const units = dtmCoverage.units || [];
  const weak = units.filter((u) => u.quality === "sparse" || u.quality === "none").map((u) => u.name);
  el.textContent = t(`web.js.dtm_cov.${level}`, { n: units.length, names: weak.join(", ") });
  // Varování jen tam, kde DTM chybí sprintu kreslenému z DTM; les a MTBO kreslí plnohodnotně z OSM a ZABAGED.
  const sprintFromDtm = isSprintSelected() && !(sel && sel.value === "0");
  el.className = "sheet-info" + (level !== "good" && sprintFromDtm ? " warn" : "");
  el.hidden = false;
}

function setSheetInfo(text, cls) {
  const el = document.getElementById("sheet-info");
  if (!el) return;
  el.textContent = text;
  el.className = "sheet-info" + (cls ? " " + cls : "");
}

function selectedEstimateMinutes() {
  if (!lastSheets || lastSheets.estimate_minutes == null) return null;
  const refs = document.getElementById("output_references");
  // Stažení šablon předem prodlužuje job; online odkazy (výchozí) ne.
  const wantRefs = Boolean(refs) && refs.checked;
  let mins =
    wantRefs && lastSheets.estimate_minutes_with_refs != null
      ? lastSheets.estimate_minutes_with_refs
      : lastSheets.estimate_minutes;
  const scale = document.getElementById("map_scale");
  // Skládání .omap podle měřítka a volby DTM (sprint 1 mapa, les + MTBO 2) – nejdelší část jobu.
  const base = lastSheets.estimate_base_minutes;
  const maps = lastSheets.estimate_map_minutes;
  // Vlastní měřítko: skládání trvá podle typu mapy, ne podle měřítka (presety 4000 / 10000).
  const sprintKind = currentMapKind() === "sprint";
  const mapsKey = scale && maps && maps[scale.value] ? scale.value : sprintKind ? "4000" : "10000";
  if (base && maps && scale && scale.value && maps[mapsKey]) {
    const dtmSel = document.getElementById("dtm");
    const dtm = dtmSel ? dtmSel.value : "1";
    const sprint = sprintKind;
    const useDtm = dtm === "1" || (dtm === "auto" && sprint);
    // Serverový odhad počítá u lesních měřítek obě mapy; platí lineárně v počtu map.
    const share = sprint ? 1 : selectedMapTypes().length / 2;
    mins = Math.ceil(
      (wantRefs ? base.refs : base.plain) + maps[mapsKey][useDtm ? "dtm" : "nodtm"] * share
    );
  }
  // Georef GeoTIFF @ 300 DPI podle měřítka (sprint 1 varianta, les + MTBO 2).
  const georef = document.getElementById("output_georef");
  const byScale = lastSheets.estimate_georef_minutes;
  if (georef && georef.checked && byScale && scale && scale.value) {
    // Vlastní měřítko: GeoTIFF roste s plochou papíru (∝ 1 / měřítko²) – přepočet z presetu téhož typu.
    const ref = byScale[scale.value] != null ? scale.value : mapsKey;
    const per = byScale[ref] != null ? byScale[ref] * (Number(ref) / Number(scale.value)) ** 2 : null;
    if (per != null) mins += Math.ceil(per * (!sprintKind ? selectedMapTypes().length / 2 : 1));
  }
  return mins;
}

/** Volba mračna .laz pro OCAD jen v Česku (DMR 5G + DMP OK), s odhadem velikosti podle plochy výřezu. */
function refreshLazOption() {
  const wrap = document.getElementById("output-laz-wrap");
  if (!wrap) return;
  const cz = !lastSheets || (lastSheets.country || "CZ") === "CZ";
  wrap.classList.toggle("hidden", !cz);
  const box = document.getElementById("output_laz");
  if (!cz && box) box.checked = false;
  const est = document.getElementById("output-laz-estimate");
  if (!est) return;
  const area = lastSheets ? Number(lastSheets.area_km2) : NaN;
  if (!cz || !(area > 0)) {
    est.textContent = "";
    return;
  }
  // Měřeno 2026-12-23 (1 km² + okraj 30 m, terén + budovy a vegetace na 0,5 m): Barrandov 3,0 MB, Harrachov 5,4 MB.
  const lo = Math.max(1, Math.round(area * 3));
  const hi = Math.max(lo + 1, Math.round(area * 6));
  est.textContent = t("web.js.laz.estimate", { lo, hi });
}

/** Orientační prodloužení jobu referenčními PNG pro zvolený výřez (rozdíl serverových odhadů). */
function refreshReferencesEstimate() {
  const el = document.getElementById("references-estimate");
  if (!el) return;
  const base = lastSheets && lastSheets.estimate_base_minutes;
  const extra = base && base.refs != null && base.plain != null ? Math.ceil(base.refs - base.plain) : null;
  el.textContent = extra != null && extra > 0 ? t("web.js.estimate.refs_extra", { n: extra }) : "";
}

/** Varování, když odhad doby běhu dosáhne limitu jobu nebo se k němu blíží. */
function refreshEstimateWarning(mins) {
  const el = document.getElementById("estimate-warning");
  if (!el) return;
  const limit = (lastSheets && lastSheets.job_timeout_minutes) || 90;
  const warn = (lastSheets && lastSheets.estimate_warn_minutes) || 75;
  if (!bboxAllowed || mins == null || mins < warn) {
    el.hidden = true;
    if (el.textContent) el.textContent = "";
    return;
  }
  const head =
    mins < limit
      ? t("web.js.estimate.near_limit", { mins, limit })
      : t("web.js.estimate.over_limit", { mins, limit });
  const text = t("web.js.estimate.warning", { head, limit });
  // role="status" by čtečce hlásil totéž při každém přepočtu formuláře.
  if (el.textContent !== text) el.textContent = text;
  el.hidden = false;
}

function updateSubmitButtonLabel() {
  syncUserSources();
  refreshReferencesEstimate();
  refreshBboxBadge();
  refreshSubmitChecklist();
  refreshSettingsSummary();
  const mins = selectedEstimateMinutes();
  refreshEstimateWarning(mins);
  const btn = document.getElementById("submit-btn");
  if (!btn || jobSubmitInFlight || generateStartedJobId) return;
  if (mins != null && bboxAllowed) {
    btn.textContent = t("web.js.form.submit_est", { n: mins });
  } else {
    btn.textContent = t("web.js.form.submit");
  }
}

/** Ověřený výřez (listy OK) proti limitu zvoleného měřítka; volá se i při změně měřítka. */
function applySheetsLimit() {
  const data = lastSheets;
  if (!data || data.too_large || (!data.count && data.needs_sheets !== false)) return;
  const over = Number(data.area_km2) > currentMaxAreaKm2() + 1e-6;
  const hint = isSprintSelected()
    ? data.sprint_hint
    : forestLimitApplies() && over
      ? data.forest_hint
      : null;
  if (over) {
    bboxAllowed = false;
    styleBboxRect(true);
    setSheetInfo(
      hint || t("web.js.bbox.draft_too_large", { area: formatAreaKm2(data.area_km2), limit: formatNumCz(currentMaxAreaKm2()) }),
      "warn"
    );
  } else {
    bboxAllowed = true;
    styleBboxRect(false);
    const outside = outsideNoteText(data);
    const names = data.needs_sheets === false ? data.label : sheetNamesText(data);
    setSheetInfo([names, outside].filter(Boolean).join(" · "), outside || data.own_data_required ? "warn" : "");
  }
  updateSubmitButtonLabel();
}

async function lookupSheets() {
  const bbox = document.getElementById("bbox-input").value;
  if (!bbox) return;
  bboxAllowed = false;
  lastSheets = null;
  renderProbeNote();
  bboxDraft = null;
  sheetsError = null;
  updateSubmitButtonLabel();
  const sheetsInput = document.getElementById("sm5-sheets-input");
  if (sheetsInput) sheetsInput.value = "";
  setSheetInfo(t("web.js.bbox.lookup_sheets"), "");
  // Po tažení úchytu může dorazit starší odpověď až po novější – tu zahodit.
  const seq = ++sheetsLookupSeq;
  try {
    const data = await api(`/api/sheets?bbox=${encodeURIComponent(bbox)}`);
    if (seq !== sheetsLookupSeq) return;
    lastSheets = data;
    setScalePaperSize(Number(data.width_km), Number(data.height_km));
    renderProbeNote();
    refreshLazOption();
    recentSourceOutage = data.recent_source_outage || null;
    renderRecentOutage();
    // Země výřezu: stav místních serverů (ČÚZK v Česku, PDOK v Nizozemsku …).
    if ((data.country || "CZ") !== sourceStatusCountry) {
      sourceStatusCountry = data.country || "CZ";
      loadSourceStatus();
    }
    if (data.max_area_km2) bboxMaxAreaKm2 = data.max_area_km2;
    if (data.sprint_max_area_km2) sprintMaxAreaKm2 = data.sprint_max_area_km2;
    if (data.forest_max_area_km2) forestMaxAreaKm2 = data.forest_max_area_km2;
    if (data.mtbo_max_area_km2) mtboMaxAreaKm2 = data.mtbo_max_area_km2;
    if (data.too_large) {
      styleBboxRect(true);
      setSheetInfo(
        data.hint ||
          t("web.js.bbox.too_large_hint", {
            mtbo: data.mtbo_max_area_km2 || mtboMaxAreaKm2,
            forest: data.forest_max_area_km2 || 15,
            sprint: data.sprint_max_area_km2 || 4,
          }),
        "warn"
      );
      updateSubmitButtonLabel();
      return;
    }
    if (!data.count && data.needs_sheets !== false) {
      styleBboxRect(false);
      setSheetInfo(data.label, "err");
      updateSubmitButtonLabel();
      return;
    }
    if (sheetsInput && Array.isArray(data.sheets)) {
      sheetsInput.value = data.sheets.map((s) => s.mapnom).filter(Boolean).join(",");
    }
    applySheetsLimit();
    loadDtmCoverage(bbox, seq);
  } catch (err) {
    if (seq !== sheetsLookupSeq) return;
    styleBboxRect(true);
    sheetsError = err.message;
    setSheetInfo(err.message, "err");
    updateSubmitButtonLabel();
  }
}

// --- Mobil: lišta s běžící mapou nahoře ---
const MOBILE_MQ = window.matchMedia("(max-width: 700px)");
const mobileBarDismissed = new Set();
let mobileBarJobId = null;
const barTracker = { id: null, after: 0, lines: [], progress: null };

/** Průběh jobu, který není vybraný v detailu (vlastní přírůstkové čtení logu, jen na mobilu). */
async function barProgressFor(id) {
  if (id === selectedJobId) return detailProgress;
  if (barTracker.id !== id) Object.assign(barTracker, { id, after: 0, lines: [], progress: null });
  try {
    const d = await api(`/api/jobs/${id}/log?after=${barTracker.after}`);
    for (const l of d.lines) {
      barTracker.after = l.id;
      const src = l.src || l.line;
      if (PROGRESS_LINE_RE.test(src)) barTracker.lines.push(src);
    }
    if (d.lines.length) barTracker.progress = parseJobProgress(barTracker.lines);
  } catch (_) {
    /* lišta zůstane bez kroků */
  }
  return barTracker.progress;
}

async function updateMobileJobBar(data, selected) {
  const bar = document.getElementById("mobile-job-bar");
  if (!bar) return;
  if (!MOBILE_MQ.matches) {
    bar.hidden = true;
    return;
  }
  const pool = [...data.jobs];
  if (selected && !pool.some((j) => j.id === selected.id)) pool.push(selected);
  const mine = pool.filter((j) => isMyJob(j.id));
  const live = mine.filter((j) => jobIsLive(j.status));
  let job = live.find((j) => j.status === "running") || live[0] || null;
  if (job) mobileBarJobId = job.id;
  else if (mobileBarJobId) job = mine.find((j) => j.id === mobileBarJobId) || null;
  if (!job || mobileBarDismissed.has(job.id)) {
    bar.hidden = true;
    return;
  }
  const text = document.getElementById("mobile-job-text");
  const dl = document.getElementById("mobile-job-download");
  const close = document.getElementById("mobile-job-close");
  bar.dataset.jobId = job.id;
  let canDownload = false;
  if (jobIsLive(job.status)) {
    const parts = [`⏳ ${job.name}`];
    if (job.status === "running") {
      const prog = await barProgressFor(job.id);
      if (prog && prog.total) parts.push(t("web.js.mobile.step", { n: Math.max(1, prog.current), total: prog.total }));
      else parts.push(t("web.js.status.tag_running"));
      const est = Number((myJobRecord(job.id) || {}).estimate_minutes);
      const el = elapsedSinceIso(job.started_at);
      if (est > 0 && el != null) {
        const left = Math.ceil((est * 60 - el) / 60);
        parts.push(left > 0 ? t("web.js.mobile.left_min", { n: left }) : t("web.js.estimate.over"));
      }
    } else {
      parts.push(job.queue_position ? t("web.js.mobile.queued_pos", { n: job.queue_position }) : t("web.js.status.tag_queued"));
    }
    text.textContent = parts.join(" · ");
    close.hidden = true;
  } else if (job.status === "failed") {
    text.textContent = t("web.js.mobile.failed", { name: job.name });
    close.hidden = false;
  } else {
    canDownload = Boolean(job.has_output) && !jobIsPrivate(job);
    text.textContent = t("web.js.mobile.done", { name: job.name, dash: canDownload ? " –" : "" });
    close.hidden = false;
  }
  dl.hidden = !canDownload;
  if (canDownload) dl.href = `/api/jobs/${job.id}/download`;
  bar.hidden = false;
}

function initMobileJobBar() {
  const bar = document.getElementById("mobile-job-bar");
  if (!bar) return;
  document.getElementById("mobile-job-detail")?.addEventListener("click", async (e) => {
    e.preventDefault();
    const id = bar.dataset.jobId;
    if (!id) return;
    await selectJob(id);
    document.querySelector(".jobs-card")?.scrollIntoView({ behavior: "smooth", block: "start" });
  });
  document.getElementById("mobile-job-close")?.addEventListener("click", () => {
    if (bar.dataset.jobId) mobileBarDismissed.add(bar.dataset.jobId);
    bar.hidden = true;
  });
  const onChange = () => {
    if (!MOBILE_MQ.matches) bar.hidden = true;
    else loadJobs().catch(() => {});
  };
  if (MOBILE_MQ.addEventListener) MOBILE_MQ.addEventListener("change", onChange);
}

// --- Paměť posledních voleb formuláře ---
/** Pole, která se nepamatují: identita mapy, výřez, kontakt, soukromí a jednorázové obnovení dat. */
const LAST_OPTIONS_SKIP = new Set([
  "name", "bbox", "reuse_job_id", "sm5_sheets", "notify_email", "private",
  "map_types_form", "force_refresh", "map_kind_ui",
]);
let factoryOptions = null;

function collectFormOptions() {
  const form = document.getElementById("job-form");
  const out = {};
  if (!form) return out;
  for (const el of form.elements) {
    const key = el.name;
    if (!key || LAST_OPTIONS_SKIP.has(key) || key === "map_types") continue;
    if (["hidden", "submit", "button", "text", "email"].includes(el.type)) continue;
    out[key] = el.type === "checkbox" ? el.checked : el.value;
  }
  out.map_types = selectedMapTypes();
  out.map_kind = currentMapKind();
  return out;
}

/** Pořadí je důležité: měřítko přestaví ekvidistance a typy map, teprve pak ostatní pole. */
function applyFormOptions(opts) {
  const form = document.getElementById("job-form");
  if (!form || !opts) return;
  const scaleSel = form.map_scale;
  if (scaleSel && opts.map_scale != null) {
    const kind = mapKindFor(opts.map_scale, opts.map_types, opts.map_kind);
    const kindRadio = document.querySelector(`input[name="map_kind_ui"][value="${kind}"]`);
    if (kindRadio) kindRadio.checked = true;
    filterScaleOptions(kind, opts.map_scale);
  }
  rebuildContourOptions(opts.contour_interval);
  const scale = scaleSel ? Number(scaleSel.value) : NaN;
  applyMapTypeDefaults(scale);
  if (currentMapKind() !== "sprint" && Array.isArray(opts.map_types)) {
    const types = opts.map_types.filter((t) => t === "les" || t === "mtbo");
    if (types.length) setMapTypes(types.includes(currentMapKind()) ? types : [...types, currentMapKind()]);
    updateMapKindUi();
  }
  for (const [key, value] of Object.entries(opts)) {
    if (["map_scale", "map_kind", "contour_interval", "map_types"].includes(key)) continue;
    if (LAST_OPTIONS_SKIP.has(key)) continue;
    const el = form.elements[key];
    if (!el || !el.tagName) continue;
    if (el.type === "checkbox") {
      el.checked = Boolean(value);
    } else if (el.tagName === "SELECT") {
      if ([...el.options].some((o) => o.value === String(value))) el.value = String(value);
    }
  }
  updateCliffControls();
  updateResidualPavedControls();
  updateOutputHints();
  updateSubmitButtonLabel();
}

function saveLastOptions() {
  storageSet(LAST_OPTIONS_KEY, JSON.stringify(collectFormOptions()));
}

/** Po načtení voleb měřítek: zapamatuj tovární hodnoty a obnov poslední použité. */
function initLastOptions() {
  factoryOptions = collectFormOptions();
  try {
    const saved = JSON.parse(storageGet(LAST_OPTIONS_KEY) || "null");
    if (saved && typeof saved === "object") applyFormOptions(saved);
  } catch (_) {
    /* poškozená paměť: zůstanou výchozí hodnoty */
  }
  document.getElementById("reset-options")?.addEventListener("click", () => {
    storageRemove(LAST_OPTIONS_KEY);
    applyFormOptions(factoryOptions);
    showFormNotice(t("web.js.form.options_reset"));
  });
}

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(async () => {
    await loadJobs();
  }, 2500);
}

async function loadWhatsNew() {
  const box = document.getElementById("whats-new");
  if (!box) return;
  try {
    const data = await api("/api/whats_new");
    const badge = document.getElementById("whats-new-badge");
    const title = document.getElementById("whats-new-title");
    const meta = document.getElementById("whats-new-meta");
    const lead = document.getElementById("whats-new-lead");
    const disclaimer = document.getElementById("whats-new-disclaimer");
    const list = document.getElementById("whats-new-list");
    const tone = data.tone || "calm";
    box.classList.remove("tone-hot", "tone-warm", "tone-mild", "tone-calm");
    box.classList.add(`tone-${tone}`);
    // Seznam změn se sám nerozbaluje – rozbalí ho jen klik na „Co je nového“.
    box.open = false;
    const warning = document.getElementById("whats-new-warning");
    if (warning) {
      const fresh = tone === "hot" || tone === "warm";
      warning.textContent = fresh
        ? data.disclaimer || t("web.js.news.fresh_warning")
        : "";
      warning.hidden = !fresh;
    }
    if (badge) badge.textContent = data.label || t("web.js.news.badge");
    if (title) {
      title.textContent = t("web.js.news.title", { v: data.version || "?" });
    }
    if (meta) {
      meta.textContent = data.age_label
        ? t("web.js.news.deployed", { v: data.age_label })
        : "";
    }
    if (disclaimer) {
      disclaimer.textContent =
        data.disclaimer ||
        t("web.js.news.disclaimer");
    }
    if (lead) {
      const hasEntries = (data.entries || []).length > 0;
      const hasMilestones = (data.milestones || []).length > 0;
      lead.textContent =
        data.entries_lead ||
        (hasEntries ? t("web.js.news.recent") : t("web.js.news.none"));
      // Bez denních souhrnů je hlavním seznamem „Novinky“ (milníky).
      lead.hidden = !hasEntries && hasMilestones;
    }
    const fillList = (ul, entries) => {
      if (!ul) return;
      ul.innerHTML = "";
      for (const entry of entries || []) {
        const li = document.createElement("li");
        const date = document.createElement("span");
        date.className = "whats-new-date";
        date.textContent = entry.date || "";
        const strong = document.createElement("strong");
        strong.textContent = entry.title || "";
        li.appendChild(date);
        li.appendChild(strong);
        ul.appendChild(li);
      }
    };
    fillList(list, data.entries || []);
    const msLead = document.getElementById("whats-new-milestones-lead");
    const msList = document.getElementById("whats-new-milestones");
    const milestones = data.milestones || [];
    if (msLead) {
      if (milestones.length) {
        msLead.hidden = false;
        msLead.textContent = data.milestones_lead || t("web.js.news.milestones");
      } else {
        msLead.hidden = true;
        msLead.textContent = "";
      }
    }
    fillList(msList, milestones);
    box.hidden = false;
  } catch (_) {
    box.hidden = true;
  }
}

const CS_NUM = new Intl.NumberFormat(LOCALE, { maximumFractionDigits: 0 });

function csBytes(n) {
  const gb = n / 1e9;
  const dec1 = (x) => x.toLocaleString(LOCALE, { minimumFractionDigits: 1, maximumFractionDigits: 1 });
  if (gb >= 1000) return `${dec1(gb / 1000)}\u00a0TB`;
  if (gb >= 10) return `${CS_NUM.format(gb)}\u00a0GB`;
  if (gb >= 1) return `${dec1(gb)}\u00a0GB`;
  return `${CS_NUM.format(n / 1e6)}\u00a0MB`;
}

function csDate(iso) {
  const d = iso ? new Date(iso) : null;
  return d && !Number.isNaN(d.getTime()) ? d.toLocaleDateString(LOCALE) : "";
}

/** Box „Podkladárna v číslech“ nahoře (jen široké okno, viz CSS); data z /api/usage_stats. */
async function loadUsageBox() {
  const box = document.getElementById("usage-box");
  if (!box || !window.matchMedia("(min-width: 1101px)").matches) return;
  try {
    const data = await api("/api/usage_stats");
    const tot = (data && data.enabled && data.totals) || null;
    const maps = tot && tot.maps_done;
    if (!maps || !(maps.value > 0)) return;
    const val = (key) => (tot[key] && tot[key].value) || 0;
    const year = data.last_year || {};
    const month = data.last_30_days || {};
    const items = [
      [t("web.js.usage.maps"), CS_NUM.format(maps.value)],
      [t("web.js.usage.jobs"), CS_NUM.format(val("jobs_done"))],
      [t("web.js.usage.users"), year.users ? CS_NUM.format(year.users) : ""],
      [t("web.js.usage.jobs_30d"), CS_NUM.format(month.jobs || 0)],
      [t("web.js.usage.hours"), val("build_seconds") >= 3600 ? CS_NUM.format(val("build_seconds") / 3600) : ""],
      [t("web.js.usage.avg_time"), year.avg_build_seconds ? `${CS_NUM.format(year.avg_build_seconds / 60)}\u00a0min` : ""],
      [t("web.js.usage.area"), val("area_km2") > 0 ? CS_NUM.format(val("area_km2")) : ""],
      [t("web.js.usage.data"), val("source_bytes") > 0 ? csBytes(val("source_bytes")) : ""],
    ].filter(([, v]) => v);
    const grid = document.getElementById("usage-box-grid");
    grid.replaceChildren(
      ...items.map(([label, value]) => {
        const div = document.createElement("div");
        const dt = document.createElement("dt");
        const dd = document.createElement("dd");
        dt.textContent = label;
        dd.textContent = value;
        div.append(dt, dd);
        return div;
      }),
    );
    const since = csDate(maps.since);
    const note = document.getElementById("usage-box-note");
    const testPrefix = data.channel === "test" ? t("web.js.usage.test_prefix") : "";
    note.textContent = t("web.js.usage.note", {
      prefix: testPrefix,
      when: since ? t("web.js.usage.since", { v: since }) : t("web.js.usage.total"),
    });
    note.title = t("web.js.usage.note_title");
    // Příspěvky: místo připravené, zobrazí se, až API začne posílat částku.
    const don = document.getElementById("usage-box-donations");
    if (data.donations && data.donations.amount > 0) {
      don.textContent = t("web.js.usage.donated", {
        amount: CS_NUM.format(data.donations.amount),
        currency: data.donations.currency || t("web.js.usage.currency_default"),
      });
      don.hidden = false;
    }
    box.hidden = false;
  } catch (_) {
    box.hidden = true;
  }
}

let sourceStatus = null;
let sourceStatusCountry = "CZ";
// Tentýž výřez v poslední hodině selhal na výpadku zdroje (GET /api/sheets).
let recentSourceOutage = null;
let sourceRecheckNote = "";
const SOURCE_STATUS_REFRESH_MS = 5 * 60 * 1000;

function csTime(iso) {
  const d = iso ? new Date(iso) : null;
  return d && !Number.isNaN(d.getTime()) ? d.toLocaleTimeString(LOCALE, { hour: "2-digit", minute: "2-digit" }) : "";
}

/**
 * Zdroj, jehož výpadek vybrané mapě vadí. DTM jen u sprintu kresleného z DTM; les a MTBO se bez DTM
 * kreslí plnohodnotně z OSM a ZABAGED (výpadek je tam jen neutrální poznámka).
 */
function sourceRelevant(svc) {
  if (svc.needs === "dtm") {
    const sel = document.getElementById("dtm");
    if (sel && sel.value === "0") return false;
    return currentMapKind() === "sprint";
  }
  return true;
}

/** Poznámka k nedostupnému zdroji, který vybrané mapě nevadí. */
function sourceIrrelevantNote(svc) {
  const sel = document.getElementById("dtm");
  if (svc.needs === "dtm" && !(sel && sel.value === "0")) return t("web.js.sources.minor_forest");
  return t("web.js.sources.minor_dtm_off");
}

/** Stav zdrojů dat před tlačítkem Spustit; při výpadku varování, že mapa nebude úplná. */
function renderSourceStatus() {
  const box = document.getElementById("source-status");
  const data = sourceStatus;
  if (!box) return;
  if (!data || !data.enabled) {
    box.hidden = true;
    return;
  }
  if (!Array.isArray(data.services) || !data.services.length) {
    // První kontrola po startu serveru ještě běží.
    box.hidden = !data.checking;
    box.classList.remove("is-down");
    document.getElementById("source-status-summary").textContent = t("web.js.sources.checking");
    document.getElementById("source-status-list").replaceChildren();
    document.getElementById("source-status-note").textContent = "";
    return;
  }
  const down = data.services.filter((s) => !s.ok && sourceRelevant(s));
  const list = document.getElementById("source-status-list");
  list.replaceChildren(
    ...data.services.map((s) => {
      const li = document.createElement("li");
      const relevant = sourceRelevant(s);
      // Nefunkční zdroj má křížek vždy (i když vybrané mapě nevadí), jen bez tučného zvýraznění.
      const degraded = s.ok && (s.slow || s.incomplete);
      li.className = degraded ? (relevant ? "slow" : "slow minor") : s.ok ? "ok" : relevant ? "down" : "down minor";
      if (degraded) {
        // Zdroj běží, ale stahuje pomalu nebo neúplně (sonda rychlosti, skutečná stahování jobů).
        const parts = [];
        if (s.slow) parts.push(t("web.js.sources.svc_slow", { label: s.label, speed: s.speed_kbps }));
        if (s.incomplete) {
          parts.push(t("web.js.sources.svc_incomplete", {
            label: s.label,
            kind: t(`web.js.sources.kind.${s.incomplete.kind}`),
            count: s.incomplete.count || 1,
          }));
        }
        li.textContent = parts.join("; ");
        if (relevant) {
          const imp = document.createElement("span");
          imp.className = "impact";
          imp.textContent = t("web.js.sources.slow_impact");
          li.append(imp);
        }
      } else if (s.ok) {
        li.textContent = t("web.js.sources.svc_ok", { label: s.label });
      } else {
        const since = csTime(s.down_since);
        const detail = (s.detail || t("web.js.sources.svc_error")).replace(/^plánovaná odstávka,\s*/, "");
        li.textContent = t("web.js.sources.svc_down", {
          label: s.label,
          state: s.planned ? t("web.js.sources.planned") : t("web.js.sources.not_responding"),
          detail: detail + (since ? t("web.js.sources.since", { v: since }) : ""),
        }) +
          (relevant ? "" : sourceIrrelevantNote(s));
        if (relevant) {
          const imp = document.createElement("span");
          imp.className = "impact";
          imp.textContent = s.impact || "";
          li.append(imp);
        }
      }
      return li;
    }),
  );
  const summary = document.getElementById("source-status-summary");
  const wasDown = box.classList.contains("is-down");
  const wasSlow = box.classList.contains("is-slow");
  const slow = data.services.filter((s) => s.ok && (s.slow || s.incomplete) && sourceRelevant(s));
  box.classList.toggle("is-down", down.length > 0);
  box.classList.toggle("is-slow", !down.length && slow.length > 0);
  if (down.length) {
    const fatal = down.some((s) => s.fatal);
    const names = down.map((s) => s.label.replace(/\s*\(.*\)$/, "")).join(", ");
    const what = down.every((s) => s.planned) ? t("web.js.sources.what_planned") : t("web.js.sources.what_down");
    const dtmOnly = down.every((s) => s.needs === "dtm");
    summary.textContent = fatal
      ? t("web.js.sources.sum_fatal", { what, names })
      : t("web.js.sources.sum_partial", {
        what,
        names,
        tail: dtmOnly ? t("web.js.sources.tail_no_dtm") : t("web.js.sources.tail_incomplete"),
      });
    if (!wasDown) box.open = true;
  } else {
    // Výpadek zdroje, který vybrané mapě nevadí: souhrn nesmí tvrdit „vše běží“.
    const other = data.services.filter((s) => !s.ok);
    const otherNames = other.map((s) => s.label.replace(/\s*\(.*\)$/, "")).join(", ");
    const otherWhat = other.every((s) => s.planned) ? t("web.js.sources.planned") : t("web.js.sources.out_of_service");
    if (slow.length) {
      summary.textContent = t("web.js.sources.sum_slow", {
        names: slow.map((s) => s.label.replace(/\s*\(.*\)$/, "")).join(", "),
      });
      if (!wasSlow) box.open = true;
    } else {
      summary.textContent = other.length
        ? t("web.js.sources.sum_other", { names: otherNames, what: otherWhat })
        : t("web.js.sources.sum_ok");
      if (wasDown || wasSlow) box.open = false;
    }
  }
  const checked = csTime(data.checked_at);
  document.getElementById("source-status-note").textContent =
    (checked ? t("web.js.sources.checked_at", { v: checked }) : "") +
    (data.checking ? t("web.js.sources.rechecking") : "") +
    (down.some((s) => s.blocks_job)
      ? t("web.js.sources.cannot_generate")
      : down.length
        ? t("web.js.sources.can_generate")
        : "") +
    sourceRecheckNote;
  // „Zkusit zdroje znovu“ jen když něco neodpovídá (nebo výřez nedávno na výpadku selhal).
  const row = document.getElementById("source-recheck-row");
  if (row) row.hidden = !(data.services.some((s) => !s.ok) || recentSourceOutage);
  if (recentSourceOutage && !box.open) box.open = true;
  box.hidden = false;
}

/** Upozornění nad stavem zdrojů: tentýž výřez nedávno selhal na výpadku zdroje. */
function renderRecentOutage() {
  const el = document.getElementById("source-recent-outage");
  if (!el) return;
  const info = recentSourceOutage;
  el.textContent = info
    ? t("web.js.sources.recent_outage", { minutes: info.minutes || 1, label: info.label || info.key || "" })
    : "";
  el.hidden = !info;
  renderSourceStatus();
}

/** Ověří znovu zdroje, které neodpovídají (server každý zdroj nejvýš jednou za minutu). */
async function recheckSources() {
  const btn = document.getElementById("source-recheck");
  if (!btn || btn.disabled) return;
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = t("web.js.sources.retrying");
  try {
    const data = await api(`/api/source_status/recheck?country=${encodeURIComponent(sourceStatusCountry)}`, {
      method: "POST",
    });
    sourceStatus = data;
    sourceRecheckNote = data.throttled ? t("web.js.sources.retry_throttled") : "";
    // Všechny zdroje teď běží: staré upozornění na selhaný výřez už neplatí.
    if (Array.isArray(data.services) && data.services.every((s) => s.ok)) {
      recentSourceOutage = null;
      document.getElementById("source-recent-outage").hidden = true;
    }
  } catch (_) {
    sourceRecheckNote = " " + t("web.js.sources.retry_failed");
  }
  btn.textContent = label;
  btn.disabled = false;
  renderSourceStatus();
  renderDtmForestNote();
}
document.getElementById("source-recheck")?.addEventListener("click", recheckSources);

/** Les nebo MTBO, který kreslí z DTM (volba „DTM všude“; „auto“ kreslí les a MTBO z OSM a ZABAGED). */
function forestUsesDtm() {
  const sel = document.getElementById("dtm");
  if (sel && sel.value !== "1") return false;
  return currentMapKind() !== "sprint";
}

/**
 * Les a MTBO: při výpadku nebo odstávce DMVS informativní upozornění nad Spustit, že mapa bude
 * nejspíš bez DTM (výřez s balíky v cache ho dostane i tak). Sprint varuje stavem zdrojů výše.
 */
function renderDtmForestNote() {
  const el = document.getElementById("dtm-forest-note");
  if (!el) return;
  const svc = sourceStatus && sourceStatus.enabled && Array.isArray(sourceStatus.services)
    ? sourceStatus.services.find((s) => s.needs === "dtm" && !s.ok)
    : null;
  const show = Boolean(svc && forestUsesDtm());
  if (show) {
    const lead = document.createElement("strong");
    lead.textContent = t("web.js.sources.note_lead");
    const body = document.createElement("span");
    body.append(
      lead,
      t("web.js.sources.note_body", {
        state: svc.planned ? t("web.js.sources.note_planned") : t("web.js.sources.note_down"),
      }),
    );
    el.replaceChildren(body);
  } else {
    el.replaceChildren();
  }
  el.hidden = !show;
}

let sourceStatusPolls = 0;

/** Stav se ověří při otevření stránky; běžící kontrolu (``checking``) dočte po pár sekundách. */
async function loadSourceStatus(poll = false) {
  sourceStatusPolls = poll ? sourceStatusPolls + 1 : 0;
  if (!poll) sourceRecheckNote = "";
  try {
    sourceStatus = await api(`/api/source_status?country=${encodeURIComponent(sourceStatusCountry)}`);
  } catch (_) {
    sourceStatus = null;
  }
  renderSourceStatus();
  renderDtmForestNote();
  if (sourceStatus && sourceStatus.checking && sourceStatusPolls < 15) {
    setTimeout(() => loadSourceStatus(true), 3000);
  }
}

loadWhatsNew();
loadUsageBox();
loadSourceStatus();
setInterval(() => loadSourceStatus(), SOURCE_STATUS_REFRESH_MS);
// DTM vadí jen sprintu z DTM: varování přepočítat při změně volby DTM i typu mapy / měřítka (událost z karet doputuje k formuláři).
document.getElementById("job-form")?.addEventListener("change", () => {
  renderDtmCoverage();
  renderSourceStatus();
  renderDtmForestNote();
});
initJobsTabs();
initMobileJobBar();
/**
 * Odkaz z e-mailu `/?job=<id>`: otevře detail jobu s logem. Privátní job přidá do
 * „Moje mapy“ (jinak by v seznamu nebyl). Parametr z adresy zmizí, ať reload neotevírá znovu.
 */
async function openJobFromUrl() {
  let id = "";
  try {
    const url = new URL(window.location.href);
    id = (url.searchParams.get("job") || "").trim();
    if (!id) return;
    url.searchParams.delete("job");
    window.history.replaceState(null, "", url.pathname + url.search + url.hash);
  } catch (_) {
    return;
  }
  if (!/^[0-9a-f]{6,32}$/i.test(id)) return;
  try {
    const res = await fetch(`/api/jobs/${encodeURIComponent(id)}`);
    if (!res.ok) {
      showFormNotice(res.status === 410 ? t("web.js.form.link_expired") : t("web.js.form.link_missing"));
      return;
    }
    const job = await res.json();
    if (jobIsPrivate(job) && !isMyJob(id)) {
      addMyJob(job);
      syncJobsTabs();
    }
    await selectJob(id);
  } catch (_) {
    /* síť: zůstane úvodní stránka */
  }
}

loadMapOptions().then(initLastOptions).then(loadJobs).then(openJobFromUrl).then(startPolling);
initJobsPager();
initBboxMap();
(() => {
  const form = document.getElementById("job-form");
  if (form) {
    form.addEventListener("input", clearGenerateStarted);
    form.addEventListener("change", clearGenerateStarted);
    const refreshForm = () => {
      refreshSubmitChecklist();
      refreshSettingsSummary();
    };
    form.addEventListener("input", refreshForm);
    form.addEventListener("change", refreshForm);
    refreshForm();
  }
  // „Zkusit znovu“ i „Načíst zadání do nové mapy“: vyplní formulář, spustí až uživatel.
  for (const id of ["detail-use-template", "detail-retry"]) {
    const btn = document.getElementById(id);
    btn?.addEventListener("click", () => {
      if (detailJob) loadJobTemplate(detailJob.id, { trigger: btn });
    });
  }
  // Rozbitý náhled neukazuj (žádná rozbitá ikona).
  const previewImg = document.getElementById("detail-img");
  if (previewImg) {
    previewImg.addEventListener("error", () => {
      previewImg.classList.add("hidden");
      previewImg.dataset.failedFor = selectedJobId || "";
    });
  }
  const refs = document.getElementById("output_references");
  if (refs) refs.addEventListener("change", updateSubmitButtonLabel);
  for (const id of ["output_georef", "map_scale", "dtm"]) {
    const el = document.getElementById(id);
    if (el) el.addEventListener("change", updateSubmitButtonLabel);
  }
  updateSubmitButtonLabel();
})();
(() => {
  const cliff = document.getElementById("kp_cliff_symbol");
  if (!cliff) return;
  cliff.addEventListener("change", updateCliffControls);
  updateCliffControls();
})();
(() => {
  const cb = document.getElementById("sprint_residual_paved");
  if (!cb) return;
  cb.addEventListener("change", updateResidualPavedControls);
  updateResidualPavedControls();
})();
(() => {
  const privateEl = document.getElementById("private");
  const wrap = document.getElementById("private-email-wrap");
  const emailEl = document.getElementById("notify_email");
  if (!privateEl || !wrap) return;
  if (document.getElementById("paid-note")) {
    // Placená doména: objednávka je vždy soukromá s povinným e-mailem (app/paid_flow.py).
    privateEl.checked = true;
    const row = privateEl.closest("label");
    if (row) row.hidden = true;
  }
  const sync = () => {
    const on = privateEl.checked;
    wrap.classList.toggle("hidden", !on);
    if (emailEl) emailEl.required = on;
  };
  privateEl.addEventListener("change", sync);
  sync();
})();
(() => {
  const form = document.getElementById("feedback-form");
  if (!form) return;
  const statusEl = document.getElementById("feedback-status");
  const submitBtn = document.getElementById("feedback-submit");
  const setStatus = (msg, kind) => {
    if (!statusEl) return;
    statusEl.textContent = msg || "";
    statusEl.classList.toggle("ok", kind === "ok");
    statusEl.classList.toggle("err", kind === "err");
  };
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const contact = (document.getElementById("feedback-contact")?.value || "").trim();
    const comment = (document.getElementById("feedback-comment")?.value || "").trim();
    const jobId = (document.getElementById("feedback-job-id")?.value || "").trim();
    const website = (document.getElementById("feedback-website")?.value || "").trim();
    if (!contact) {
      setStatus(t("web.js.feedback.need_contact"), "err");
      return;
    }
    if (!comment) {
      setStatus(t("web.js.feedback.need_comment"), "err");
      return;
    }
    if (!jobId) {
      setStatus(t("web.js.feedback.need_map"), "err");
      return;
    }
    if (submitBtn) submitBtn.disabled = true;
    setStatus(t("web.js.feedback.sending"), "");
    try {
      const res = await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({
          contact,
          comment,
          job_id: jobId,
          website,
        }),
      });
      const text = await res.text();
      if (!res.ok) {
        setStatus(parseApiError(res, text), "err");
        return;
      }
      setStatus(t("web.js.feedback.sent"), "ok");
      form.reset();
      const jobField = document.getElementById("feedback-job-id");
      if (jobField && selectedJobId) jobField.value = selectedJobId;
    } catch (err) {
      setStatus(err.message || t("web.js.feedback.failed"), "err");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });
})();
(() => {
  // Návrh zdroje dat: jen e-mail Petrovi, server adresu nevolá.
  const form = document.getElementById("source-suggest-form");
  if (!form) return;
  const statusEl = document.getElementById("source-suggest-status");
  const submitBtn = document.getElementById("source-suggest-submit");
  const val = (id) => (document.getElementById(id)?.value || "").trim();
  const setStatus = (msg, kind) => {
    if (!statusEl) return;
    statusEl.textContent = msg || "";
    statusEl.classList.toggle("ok", kind === "ok");
    statusEl.classList.toggle("err", kind === "err");
  };
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const url = val("source-suggest-url");
    const area = val("source-suggest-area");
    const contact = val("source-suggest-contact");
    if (!/^https?:\/\/\S+$/i.test(url)) {
      setStatus(t("web.js.source_suggest.need_url"), "err");
      return;
    }
    if (!area) {
      setStatus(t("web.js.source_suggest.need_area"), "err");
      return;
    }
    if (!contact) {
      setStatus(t("web.js.source_suggest.need_contact"), "err");
      return;
    }
    if (submitBtn) submitBtn.disabled = true;
    setStatus(t("web.js.feedback.sending"), "");
    try {
      const res = await fetch("/api/source_suggestion", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({
          url,
          area,
          license: val("source-suggest-license"),
          contact,
          comment: val("source-suggest-comment"),
          website: val("source-suggest-website"),
        }),
      });
      const text = await res.text();
      if (!res.ok) {
        setStatus(parseApiError(res, text), "err");
        return;
      }
      setStatus(t("web.js.source_suggest.sent"), "ok");
      form.reset();
    } catch (err) {
      setStatus(err.message || t("web.js.feedback.failed"), "err");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });
})();
