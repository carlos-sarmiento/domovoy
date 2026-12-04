import { mountSchedule } from "./schedule.js";

const scheduleUnmount = [];
const $ = id => document.getElementById(id);
const drafts = new Map();
let active;
let detail;
let saving = false;
let draftRevision;
let rawBase = "";
let rawDirty = false;

function hasEdits() {
  return drafts.size > 0 || rawDirty;
}

function updateEditControls() {
  $("save").disabled = !drafts.size || saving || rawDirty;
  $("raw-save").disabled = !rawDirty || saving || drafts.size > 0;
  $("raw-discard").disabled = !rawDirty || saving;
  $("raw-config").readOnly = !rawBase || saving || drafts.size > 0;
  for (const fieldset of $("fields").querySelectorAll(":scope > details > fieldset")) {
    fieldset.disabled = rawDirty || saving;
  }
}


function element(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

async function request(path, options) {
  const response = await fetch("./api/" + path, options);
  if (!response.ok) throw new Error(await response.text());
  return response.json();
}

function optionsFor(field) {
  return detail.choices
    .filter(entity => field.domains.includes(entity.id.split(".")[0]))
    .sort((a, b) => a.name.localeCompare(b.name));
}

function selectEntity(choices, placeholder) {
  const select = element("select");
  select.add(new Option(placeholder, ""));
  select.options[0].disabled = true;
  for (const choice of choices) select.add(new Option(choice.name + " · " + choice.id, choice.id));
  return select;
}

function record(field, value) {
  if (!drafts.size) draftRevision = detail.revision;
  if (JSON.stringify(value) === JSON.stringify(field.value)) drafts.delete(field.name);
  else drafts.set(field.name, value);
  updateEditControls();
}

function listPicker(field, value) {
  const container = element("div");
  const choices = optionsFor(field);
  function render(focus = false) {
    const label = element("label");
    const select = selectEntity(choices.filter(choice => !value.includes(choice.id)), "Add an entity…");
    select.addEventListener("change", () => {
      value = [...value, select.value];
      record(field, value);
      render(true);
    });
    label.append(element("span", field.label), select);
    const list = element("ul");
    list.className = "picked";
    for (const entityId of value) {
      const row = element("li");
      const remove = element("button", "Remove");
      remove.type = "button";
      remove.setAttribute("aria-label", "Remove " + entityId);
      remove.addEventListener("click", () => {
        value = value.filter(id => id !== entityId);
        record(field, value);
        render(true);
      });
      row.append(element("span", choices.find(choice => choice.id === entityId)?.name ?? entityId), remove);
      list.append(row);
    }
    container.replaceChildren(label, list);
    if (focus) select.focus();
  }
  render();
  return container;
}

function setting(field) {
  const value = drafts.get(field.name) ?? field.value;
  if (field.kind === "weekly_setpoints") {
    const container = element("div");
    const names = new Map(detail.updates.map(entity => [entity.id, entity.name]));
    const choices = (field.setpoint_entities ?? []).map(id => ({id, name: names.get(id) ?? id}));
    scheduleUnmount.push(mountSchedule(container, field, choices, value, next => record(field, next)));
    return container;
  }
  if (!field.editable) {
    const row = element("div");
    row.className = "setting";
    row.append(element("span", field.label), element("strong", Array.isArray(value) ? value.join(", ") : String(value)));
    return row;
  }
  if (field.kind === "entities") return listPicker(field, value);

  const label = element("label");
  let input;
  if (field.kind === "entity") {
    const choices = optionsFor(field);
    input = selectEntity(choices, "Choose an entity…");
    if (!choices.some(choice => choice.id === value)) input.add(new Option(value, value));
    input.value = value;
    input.addEventListener("change", () => record(field, input.value));
  } else {
    input = element("input");
    if (field.kind === "boolean") {
      input.type = "checkbox";
      input.checked = value;
      input.addEventListener("change", () => record(field, input.checked));
    } else if (field.kind === "integer") {
      input.type = "number";
      input.step = "1";
      input.required = true;
      if (field.minimum !== null) input.min = field.minimum;
      if (field.maximum !== null) input.max = field.maximum;
      input.value = value;
      input.addEventListener("input", () => {
        if (input.validity.valid) record(field, input.valueAsNumber);
      });
    } else {
      input.type = "text";
      input.value = value;
      input.addEventListener("input", () => record(field, input.value));
    }
  }
  label.append(element("span", field.label), input);
  return label;
}

const tabs = [...document.querySelectorAll('[role="tab"]')];

function selectTab(selected, focus = false, collapse = false, updateUrl = true) {
  const hash = collapse ? "#collapsed" : "#" + selected.id.replace(/-tab$/, "");
  if (updateUrl && location.hash !== hash) history.pushState(null, "", hash);
  for (const tab of tabs) {
    const active = tab === selected && !collapse;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = tab === selected ? 0 : -1;
    $(tab.getAttribute("aria-controls")).hidden = !active;
  }
  if (focus) selected.focus();
  loadHistory();
}

for (const [index, tab] of tabs.entries()) {
  tab.addEventListener("click", () => selectTab(tab, false, tab.getAttribute("aria-selected") === "true"));
  tab.addEventListener("keydown", event => {
    if (event.key !== "Escape" || tab.getAttribute("aria-selected") !== "true") return;
    event.preventDefault();
    selectTab(tab, true, true);
  });
  tab.addEventListener("keydown", event => {
    const next = {
      ArrowLeft: (index - 1 + tabs.length) % tabs.length,
      ArrowRight: (index + 1) % tabs.length,
      Home: 0,
      End: tabs.length - 1,
    }[event.key];
    if (next === undefined) return;
    event.preventDefault();
    selectTab(tabs[next], true);
  });
}

function groupSettings(fields) {
  const groups = new Map();
  for (const field of fields) {
    const key = field.group?.key ?? (field.kind === "weekly_setpoints" ? field.name : "");
    if (!groups.has(key)) {
      groups.set(key, { key, label: field.group?.label ?? (field.kind === "weekly_setpoints" ? field.label : "General"), fields: [] });
    }
    groups.get(key).fields.push(field);
  }
  return [...groups.values()];
}

function sectionFor(group, open) {
  const section = element("details");
  section.dataset.group = group.key;
  section.className = "app-section";
  section.open = open.get(group.key) ?? true;
  section.append(element("summary", group.label));
  return section;
}

function expandedGroups(container) {
  return new Map([...container.querySelectorAll("details[data-group]")].map(section => [section.dataset.group, section.open]));
}

function settingsSection(group, open) {
  const section = sectionFor(group, open);
  const fieldset = element("fieldset");
  fieldset.setAttribute("aria-label", group.label);
  fieldset.append(...group.fields.map(setting));
  section.append(fieldset);
  return section;
}

function formatEntityState(entity) {
  return [entity?.state ?? "Unavailable", entity?.unit].filter(Boolean).join(" ");
}

function renderEntities() {
  const bindings = detail.fields.filter(field => field.kind === "entity" || field.kind === "entities");
  const open = expandedGroups($("bindings"));
  $("bindings").replaceChildren(...groupSettings(bindings).map(group => {
    const section = sectionFor(group, open);
    section.classList.add("binding-group");
    const list = element("dl");
    for (const field of group.fields) {
      const row = element("div");
      const ids = field.kind === "entities" ? field.value : [field.value];
      row.append(element("dt", field.label), element("dd", ids.join(", ") || "None selected"));
      list.append(row);
    }
    section.append(list);
    return section;
  }));
  $("no-bindings").hidden = !!bindings.length;
  const states = new Map(detail.updates.map(entity => [entity.id, entity]));
  for (const prefix of ["", "config-"]) {
    $(prefix + "artifacts").replaceChildren(...detail.artifacts.map(id => {
      const state = states.get(id);
      const name = state?.name ?? id;
      const row = element("li");
      const label = element("span", name);
      if (name !== id) label.append(element("small", id));
      const value = element("strong", formatEntityState(state));
      value.className = "artifact-value";
      row.append(label, value);
      return row;
    }));
    $(prefix + "no-artifacts").hidden = !!detail.artifacts.length;
  }
}

function editableDocument() {
  const doc = Object.create(null);
  for (const field of detail.fields.filter(field => field.editable)) {
    let parent = doc;
    for (const [index, key] of field.path.entries()) {
      if (index === field.path.length - 1) parent[key] = field.value;
      else parent = parent[key] ??= typeof field.path[index + 1] === "number" ? [] : Object.create(null);
    }
  }
  return doc;
}

function rawChanges(raw) {
  const fields = new Map(detail.fields.filter(field => field.editable)
    .map(field => [JSON.stringify(field.path), field]));
  const changed = new Map();

  function visit(value, expected, path) {
    const field = fields.get(JSON.stringify(path));
    if (field) {
      if (JSON.stringify(value) !== JSON.stringify(field.value)) changed.set(field.name, value);
      return;
    }
    if (expected === null && value === null) return;
    if (!value || !expected || typeof value !== "object" || typeof expected !== "object" ||
        Array.isArray(value) !== Array.isArray(expected)) {
      throw new Error("Keep the existing configuration structure.");
    }
    const keys = Object.keys(value);
    if (keys.some(key => !Object.hasOwn(expected, key)) ||
        Object.keys(expected).some(key => !Object.hasOwn(value, key))) {
      throw new Error("Edit existing settings without adding or removing keys.");
    }
    for (const key of keys) {
      visit(value[key], expected[key], [...path, Array.isArray(expected) ? Number(key) : key]);
    }
  }

  // JSON serialization represents skipped, unexposed array entries as null.
  visit(raw, JSON.parse(JSON.stringify(editableDocument())), []);
  return changed;
}

function resetRaw() {
  rawDirty = false;
  const config = editableDocument();
  rawBase = Object.keys(config).length ? JSON.stringify(config, null, 2) : "";
  $("raw-config").value = rawBase;
  updateEditControls();
}

function renderDetail(rebuild) {
  $("title").textContent = detail.title;
  $("connection").textContent = detail.status;
  if (rebuild) {
    for (const unmount of scheduleUnmount.splice(0)) unmount();
    const open = expandedGroups($("fields"));
    $("fields").replaceChildren(...(detail.fields.length
      ? groupSettings(detail.fields).map(group => settingsSection(group, open))
      : [element("p", "No settings are exposed.")]));
    if (!rawDirty) resetRaw();
    else updateEditControls();
  }

  renderEntities();
  $("states").replaceChildren(...[...detail.updates]
    .sort((a, b) => (b.updated || "").localeCompare(a.updated || ""))
    .map(entity => {
    const row = element("tr");
    const name = element("td", entity.name);
    if (entity.name !== entity.id) name.append(element("small", entity.id));
    row.append(name, element("td", formatEntityState(entity)),
               element("td", entity.updated ? new Date(entity.updated).toLocaleString() : "—"));
    return row;
  }));
  $("no-updates").hidden = !!detail.updates.length;
  renderHistoryPicker();
  loadHistory();
  $("logs-disabled").hidden = detail.logs !== null;
  $("logs").hidden = detail.logs === null;
  $("logs").textContent = detail.logs?.join("\n") || "No log entries yet.";
}

async function refresh(rebuild = false) {
  const apps = await request("apps");
  if (!apps.some(app => app.name === active)) {
    if (hasEdits()) throw new Error("App is restarting");
    active = apps[0]?.name;
    rebuild = true;
  }
  $("empty").hidden = !!active;
  $("panels").hidden = !active;
  if (!active) {
    $("apps").replaceChildren();
    $("title").textContent = "Apps";
    $("connection").textContent = "Connected";
    return;
  }
  const name = active;
  const result = await request("apps/" + encodeURIComponent(name));
  if (name !== active) return;
  if (rebuild) {
    $("apps").replaceChildren(...apps.map(app => {
      const button = element("button", app.title);
      button.type = "button";
      button.setAttribute("aria-current", String(app.name === active));
      button.addEventListener("click", () => {
        if (saving || app.name === active) return;
        if (hasEdits() && !window.confirm("Discard unsaved settings?")) return;
        drafts.clear();
        rawDirty = false;
        active = app.name;
        $("message").textContent = "";
        refresh(true).catch(showError);
      });
      return button;
    }));
  }
  const changed = detail?.revision !== result.revision ||
    JSON.stringify(detail?.choices.map(({id, name}) => ({id, name}))) !==
    JSON.stringify(result.choices.map(({id, name}) => ({id, name})));
  if (hasEdits() && draftRevision !== result.revision) {
    $("message").textContent = "Settings changed elsewhere. Reopen this page to discard stale edits.";
  }
  detail = result;
  renderDetail(rebuild || (!hasEdits() && changed));
}

function showError(error) {
  $("connection").textContent = "Unavailable";
  $("message").textContent = error.message;
}

async function submitChanges(changes) {
  if (!changes.size || saving) return;
  saving = true;
  updateEditControls();
  $("message").textContent = "Applying settings…";
  try {
    await request("apps/" + encodeURIComponent(active), {
      method: "PUT",
      headers: {"Content-Type": "application/json", "X-Domovoy-CSRF": detail.csrf, "If-Match": draftRevision},
      body: JSON.stringify(Object.fromEntries(changes)),
    });
    drafts.clear();
    rawDirty = false;
    await refresh(true);
    $("message").textContent = "Settings applied.";
  } catch (error) {
    $("message").textContent = error.message;
  } finally {
    saving = false;
    updateEditControls();
  }
}

$("form").addEventListener("submit", event => {
  event.preventDefault();
  if (!rawDirty) submitChanges(drafts);
});

$("raw-config").addEventListener("input", () => {
  if (!rawDirty) draftRevision = detail.revision;
  rawDirty = $("raw-config").value !== rawBase;
  updateEditControls();
});

$("raw-discard").addEventListener("click", () => {
  resetRaw();
  $("message").textContent = "";
});

$("raw-form").addEventListener("submit", event => {
  event.preventDefault();
  if (!rawDirty || drafts.size || saving) return;
  try {
    const changes = rawChanges(JSON.parse($("raw-config").value));
    if (!changes.size) {
      resetRaw();
      $("message").textContent = "No settings changed.";
      return;
    }
    submitChanges(changes);
  } catch (error) {
    $("message").textContent = error.message;
  }
});

refresh(true).catch(showError);
setInterval(() => {
  if (!saving) refresh(!detail).catch(() => { $("connection").textContent = "Reconnecting"; });
}, 5000);

let historyApp;
let historyKey;
let historyRequest;
let historyData;

function renderHistoryPicker() {
  const picker = $("history-entity");
  const selected = historyApp === active ? picker.value : "";
  const options = detail.updates.map(entity => [entity.id, entity.name]);
  if (historyApp !== active || JSON.stringify(options) !== picker.dataset.options) {
    picker.replaceChildren(...options.map(([id, name]) => new Option(name, id)));
    if (options.some(([id]) => id === selected)) picker.value = selected;
    historyApp = active;
    picker.dataset.options = JSON.stringify(options);
  }
  picker.disabled = !options.length;
  $("history-refresh").disabled = !options.length;
}

async function loadHistory(force = false) {
  if ($("updates-panel").hidden || !$("history-section").open || historyApp !== active || !active) return;

  const entity = $("history-entity").value;
  const hours = $("history-range").value;
  const key = JSON.stringify([active, entity, hours]);
  if (!force && key === historyKey) return;
  historyKey = key;
  historyRequest?.abort();
  const controller = new AbortController();
  historyRequest = controller;
  historyData = undefined;
  $("history-plot").hidden = true;
  $("history-legend").replaceChildren();
  $("history-message").textContent = entity ? "Loading history…" : "No entities are exposed.";
  if (!entity) return;

  try {
    const query = new URLSearchParams({entity, hours});
    const data = await request("apps/" + encodeURIComponent(active) + "/history?" + query, {
      signal: controller.signal,
      cache: "no-store",
    });
    if (controller.signal.aborted || controller !== historyRequest || historyApp !== active) return;
    const unit = detail.updates.find(update => update.id === entity)?.unit;
    historyData = {...data, unit};
    renderHistoryLegend(data.chart);
    drawHistory();
  } catch (error) {
    if (controller.signal.aborted || controller !== historyRequest || historyApp !== active) return;
    $("history-message").textContent = error.message;
  }
}

const historyColors = ["--accent", "--history-second", "--history-third"];

function renderHistoryLegend(chart) {
  const legend = $("history-legend");
  legend.replaceChildren();
  if (!chart) return;
  const items = chart.series.map((series, index) => [series.label, historyColors[index % historyColors.length]]);
  if (chart.activity) {
    items.push([chart.activity.label, "--history-active"], [chart.activity.inactive_label, "--border"]);
  }
  for (const [label, color] of items) {
    const key = element("span", label);
    key.style.setProperty("--series-color", `var(${color})`);
    legend.append(key);
  }
}

function drawHistory() {
  if (!historyData || $("updates-panel").hidden || !$("history-section").open) return;
  const {start, end, points, chart} = historyData;
  const unit = chart?.unit || historyData.unit;
  const validState = state => state !== null && !["unknown", "unavailable", ""].includes(state);
  const series = chart?.series ?? [{points}];
  const activity = chart?.activity;
  const known = series.flatMap(trace => trace.points.filter(([, state]) => validState(state)));
  const hasData = known.length || activity?.points.some(([, value]) => value !== null);
  $("history-message").textContent = hasData ? "" : "No recorded readings or states in this range.";
  const plot = $("history-plot");
  plot.hidden = !hasData;
  if (!hasData) return;

  const numeric = !!chart || known.every(([, state]) => Number.isFinite(Number(state)));
  const states = numeric ? [] : [...new Set(known.map(([, state]) => state))].sort();
  let min = numeric && known.length ? Infinity : 0;
  let max = numeric ? (known.length ? -Infinity : 0) : states.length - 1;
  if (numeric) {
    for (const [, state] of known) {
      min = Math.min(min, Number(state));
      max = Math.max(max, Number(state));
    }
  }
  const span = max - min;
  const labels = numeric
    ? Array.from({length: known.length ? (span ? 5 : 1) : 0}, (_, index) => min + span * index / 4)
    : states.map((_, index) => index);

  const {width, height} = plot.getBoundingClientRect();
  if (!width) return;
  const scale = window.devicePixelRatio || 1;
  plot.width = width * scale;
  plot.height = height * scale;
  const ctx = plot.getContext("2d");
  ctx.scale(scale, scale);
  ctx.font = "12px system-ui";
  const format = value => numeric
    ? value.toLocaleString(undefined, {maximumSignificantDigits: 6}) + (unit ? " " + unit : "")
    : states[value];
  const left = Math.min(width / 3, Math.max(0, ...labels.map(value => ctx.measureText(format(value)).width)) + 12);
  const right = width - 8;
  const top = 12;
  const bottom = height - (activity ? 50 : 28);
  const x = timestamp => left + (right - left) * (Math.min(end, Math.max(start, timestamp)) - start) / (end - start);
  const y = value => span ? bottom - (bottom - top) * (value - min) / span : (top + bottom) / 2;
  const colors = getComputedStyle(plot);
  ctx.fillStyle = colors.getPropertyValue("--muted");
  ctx.strokeStyle = colors.getPropertyValue("--border");
  ctx.textBaseline = "middle";
  for (const value of labels) {
    ctx.fillText(format(value), 0, y(value), left - 6);
    ctx.beginPath();
    ctx.moveTo(left, y(value));
    ctx.lineTo(right, y(value));
    ctx.stroke();
  }

  const date = new Intl.DateTimeFormat(undefined, {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  ctx.fillText(date.format(start * 1000), left, height - 10, (right - left) / 2 - 4);
  ctx.textAlign = "right";
  ctx.fillText(date.format(end * 1000), right, height - 10, (right - left) / 2 - 4);

  ctx.lineWidth = 2;
  for (const [index, trace] of series.entries()) {
    ctx.strokeStyle = colors.getPropertyValue(historyColors[index % historyColors.length]);
    ctx.beginPath();
    let previousY;
    for (const [timestamp, state] of trace.points) {
      const position = x(timestamp);
      if (previousY !== undefined) ctx.lineTo(position, previousY);
      if (!validState(state)) {
        previousY = undefined;
        continue;
      }
      const currentY = y(numeric ? Number(state) : states.indexOf(state));
      if (previousY === undefined) ctx.moveTo(position, currentY);
      else ctx.lineTo(position, currentY);
      previousY = currentY;
    }
    if (previousY !== undefined) ctx.lineTo(right, previousY);
    ctx.stroke();
  }

  if (activity) {
    for (const [index, [timestamp, value]] of activity.points.entries()) {
      if (value === null) continue;
      const stop = activity.points[index + 1]?.[0] ?? end;
      ctx.fillStyle = colors.getPropertyValue(value ? "--history-active" : "--border");
      ctx.fillRect(x(timestamp), bottom + 8, x(stop) - x(timestamp), 10);
    }
  }
  const latest = known.at(-1)?.[1];
  plot.setAttribute("aria-label", chart
    ? [...series.map(trace => trace.label), activity?.label].filter(Boolean).join(", ") + " over time."
    : `Entity state over time. Last recorded value: ${latest}${unit ? " " + unit : ""}.`);
}

$("history-section").addEventListener("toggle", () => {
  loadHistory();
  drawHistory();
});
$("updates-tab").addEventListener("click", drawHistory);
$("history-entity").addEventListener("change", () => loadHistory());
$("history-range").addEventListener("change", () => loadHistory());
$("history-refresh").addEventListener("click", () => loadHistory(true));
new ResizeObserver(drawHistory).observe($("history-plot"));

function restoreTab() {
  const tab = tabs.find(item => "#" + item.id.replace(/-tab$/, "") === location.hash);
  const focused = tabs.find(item => item.tabIndex === 0);
  const collapsed = location.hash === "#collapsed";
  selectTab(tab ?? (collapsed ? focused : undefined) ?? tabs[0], false, collapsed, false);
}

window.addEventListener("hashchange", restoreTab);
restoreTab();
