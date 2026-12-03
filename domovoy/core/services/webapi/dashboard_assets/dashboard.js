const $ = id => document.getElementById(id);
const drafts = new Map();
let active;
let detail;
let saving = false;
let draftRevision;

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
  $("save").disabled = !drafts.size || saving;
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

function selectTab(selected, focus = false) {
  for (const tab of tabs) {
    const active = tab === selected;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    $(tab.getAttribute("aria-controls")).hidden = !active;
  }
  if (focus) selected.focus();
}

for (const [index, tab] of tabs.entries()) {
  tab.addEventListener("click", () => selectTab(tab));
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
    const key = field.group?.key ?? "";
    if (!groups.has(key)) {
      groups.set(key, { label: field.group?.label ?? "General", fields: [] });
    }
    groups.get(key).fields.push(field);
  }
  return [...groups.values()];
}

function settingsSection(group) {
  const fieldset = element("fieldset");
  fieldset.append(element("legend", group.label), ...group.fields.map(setting));
  return fieldset;
}

function renderEntities() {
  const bindings = detail.fields.filter(field => field.kind === "entity" || field.kind === "entities");
  $("bindings").replaceChildren(...groupSettings(bindings).map(group => {
    const section = element("section");
    section.className = "binding-group";
    const list = element("dl");
    for (const field of group.fields) {
      const row = element("div");
      const ids = field.kind === "entities" ? field.value : [field.value];
      row.append(element("dt", field.label), element("dd", ids.join(", ") || "None selected"));
      list.append(row);
    }
    section.append(element("h3", group.label), list);
    return section;
  }));
  $("no-bindings").hidden = !!bindings.length;
  const names = new Map(detail.updates.map(entity => [entity.id, entity.name]));
  $("artifacts").replaceChildren(...detail.artifacts.map(id => {
    const name = names.get(id) ?? id;
    const row = element("li", name);
    if (name !== id) row.append(element("small", id));
    return row;
  }));
  $("no-artifacts").hidden = !!detail.artifacts.length;
}

function renderDetail(rebuild) {
  $("title").textContent = detail.title;
  $("connection").textContent = detail.status;
  if (rebuild) {
    $("fields").replaceChildren(...(detail.fields.length
      ? groupSettings(detail.fields).map(settingsSection) : [element("p", "No settings are exposed.")]));
    $("save").disabled = !drafts.size || saving;
  }

  renderEntities();
  $("states").replaceChildren(...[...detail.updates]
    .sort((a, b) => (b.updated || "").localeCompare(a.updated || ""))
    .map(entity => {
    const row = element("tr");
    const name = element("td", entity.name);
    if (entity.name !== entity.id) name.append(element("small", entity.id));
    row.append(name, element("td", [entity.state, entity.unit].filter(Boolean).join(" ")),
               element("td", entity.updated ? new Date(entity.updated).toLocaleString() : "—"));
    return row;
  }));
  $("no-updates").hidden = !!detail.updates.length;
  $("logs-disabled").hidden = detail.logs !== null;
  $("logs").hidden = detail.logs === null;
  $("logs").textContent = detail.logs?.join("\n") || "No log entries yet.";
}

async function refresh(rebuild = false) {
  const apps = await request("apps");
  if (!apps.some(app => app.name === active)) {
    if (drafts.size) throw new Error("App is restarting");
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
        if (drafts.size && !window.confirm("Discard unsaved settings?")) return;
        drafts.clear();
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
  if (drafts.size && draftRevision !== result.revision) {
    $("message").textContent = "Settings changed elsewhere. Reopen this page to discard stale edits.";
  }
  detail = result;
  renderDetail(rebuild || (!drafts.size && changed));
}

function showError(error) {
  $("connection").textContent = "Unavailable";
  $("message").textContent = error.message;
}

$("form").addEventListener("submit", async event => {
  event.preventDefault();
  if (!drafts.size || saving) return;
  saving = true;
  $("save").disabled = true;
  $("message").textContent = "Applying settings…";
  try {
    await request("apps/" + encodeURIComponent(active), {
      method: "PUT",
      headers: {"Content-Type": "application/json", "X-Domovoy-CSRF": detail.csrf, "If-Match": draftRevision},
      body: JSON.stringify(Object.fromEntries(drafts)),
    });
    drafts.clear();
    await refresh(true);
    $("message").textContent = "Settings applied.";
  } catch (error) {
    $("message").textContent = error.message;
  } finally {
    saving = false;
    $("save").disabled = !drafts.size;
  }
});

refresh(true).catch(showError);
setInterval(() => {
  if (!saving) refresh(!detail).catch(() => { $("connection").textContent = "Reconnecting"; });
}, 5000);
