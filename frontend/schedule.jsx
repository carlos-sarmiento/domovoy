import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Button } from "./button";

const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const emptyTarget = () => ({entity: "", temperature: null});

function readRule(row) {
  if (row.cron === "") return {mode: "daily", days: [0], date: 1, time: ""};
  if (!row.cron) return {mode: "weekly", days: [row.weekday], date: 1, time: row.time};
  const [minute, hour, date, , week] = row.cron.split(" ");
  if (!week) return {mode: "daily", days: [0], date: 1, time: ""};
  return {
    time: [hour, minute].map(n => n.padStart(2, "0")).join(":"),
    mode: date !== "*" ? "monthly" : week !== "*" ? "weekly" : "daily",
    date: date === "*" ? 1 : Number(date),
    days: week === "*" ? [0] : week.split(",").map(n => (Number(n) + 6) % 7),
  };
}

function expression({time, mode, date, days}) {
  if (!time || (mode === "weekly" && !days.length)) return "";
  const [hour, minute] = time.split(":").map(Number);
  const week = mode === "weekly" ? days.map(day => (day + 1) % 7).sort().join(",") : "*";
  return [minute, hour, mode === "monthly" ? date : "*", "*", week].join(" ");
}

function CronPicker({row, change, remove}) {
  const {mode, days, date, time} = row;
  return <>
    <div className="grid items-end gap-2 sm:grid-cols-[1fr_1fr_auto]">
      <label className="m-0 grid grid-cols-1 gap-1 text-sm">Repeat
        <select className="w-full" value={mode} onChange={e => change({mode: e.target.value})}>
          <option value="daily">Every day</option>
          <option value="weekly">Selected weekdays</option>
          <option value="monthly">Day of month</option>
        </select>
      </label>
      <label className="m-0 grid grid-cols-1 gap-1 text-sm">Local time
        <input className="w-full min-w-0" type="time" required value={time}
          onChange={e => change({time: e.target.value})} />
      </label>
      {remove}
    </div>
    {mode === "weekly" && <div className="flex flex-wrap gap-2" role="group" aria-label="Weekdays">
      {weekdays.map((day, i) => {
        const active = days.includes(i);
        return <button key={day} type="button" aria-label={day} aria-pressed={active}
          className={active ? "bg-primary text-primary-foreground" : ""}
          onClick={() => change({days: active ? days.filter(d => d !== i) : [...days, i]})}>
          {day.slice(0, 3)}
        </button>;
      })}
      {!days.length && <span role="alert">Select at least one day.</span>}
    </div>}
    {mode === "monthly" && <label>Day of month
      <select value={date} onChange={e => change({date: Number(e.target.value)})}>
        {Array.from({length: 31}, (_, i) => <option key={i}>{i + 1}</option>)}
      </select>
    </label>}
    {mode === "monthly" && date > 28 && <small>Months without this date are skipped.</small>}
    <div className="text-sm text-muted-foreground" aria-live="polite">Cron · <code>{expression(row) || "Incomplete rule"}</code></div>
  </>;
}

function Toggle({label, value, onChange}) {
  return (
    <button type="button" role="switch" aria-label={label} aria-checked={value}
      className="flex shrink-0 items-center gap-2 border-0 bg-transparent px-0 text-sm"
      onClick={() => onChange(!value)}>
      {value ? "Enabled" : "Disabled"}
      <span aria-hidden="true" className={`flex h-6 w-11 items-center rounded-full p-1 ${value ? "justify-end bg-primary" : "bg-muted-foreground"}`}>
        <span className="h-4 w-4 rounded-full bg-background" />
      </span>
    </button>
  );
}

function TextField({label, value, onChange, ...props}) {
  return <label className="m-0 grid grid-cols-1 gap-1 text-sm">{label}
    <input className="w-full min-w-0" type="text" {...props}
      value={value ?? ""} onChange={e => onChange(e.target.value)} />
  </label>;
}

function ScalarField({field, value, onChange}) {
  const [current, setCurrent] = useState(() => field.kind === "cron" ? readRule({cron: value}) : value);
  const change = next => {
    setCurrent(next);
    onChange(field.kind === "cron" ? expression(next) : next);
  };
  if (field.kind === "cron") return <fieldset className="space-y-3">
    <legend>{field.label}</legend>
    <CronPicker row={current} change={patch => change({...current, ...patch})} />
  </fieldset>;
  if (field.kind === "boolean") return <div className="setting">
    <span>{field.label}</span>
    <Toggle label={field.label} value={current} onChange={change} />
  </div>;
  return <TextField label={field.label} value={current} onChange={change} />;
}

function ScheduleEditor({field, choices, value, onChange}) {
  const [rows, setRows] = useState(() => value.map(row => ({
    ...readRule(row),
    enabled: row.enabled ?? true,
    name: row.name ?? "",
    broadcast: row.temperature,
    pairs: row.targets
      ? Object.entries(row.targets).map(([entity, temperature]) => ({entity, temperature}))
      : choices.map(({id}) => ({entity: id, temperature: row.temperature})),
  })));
  const update = next => {
    setRows(next);
    onChange(next.map(({pairs, name, broadcast, enabled, ...rule}) => ({
      ...(name?.trim() ? {name: name.trim()} : {}),
      enabled,
      cron: expression(rule),
      ...(broadcast == null
        ? {targets: Object.fromEntries(pairs.map(({entity, temperature}) => [entity, temperature]))}
        : {temperature: broadcast}),
    })));
  };
  const updateRow = (index, changes) => update(rows.map((row, i) => i === index ? {...row, ...(changes.pairs ? {broadcast: undefined} : {}), ...changes} : row));

  return <fieldset disabled={!field.editable} aria-label={field.label} className="space-y-3">
    <p className="text-sm text-muted-foreground">Select the TRVs to change at each time. Temperatures use Home Assistant’s units.</p>
    {!choices.length && <p className="text-sm">Configure at least one TRV to add a scheduled setpoint.</p>}
    {rows.map((row, index) => {
      const title = row.name?.trim() || `Schedule ${index + 1}`;
      const updatePair = (pairIndex, changes) => updateRow(index, {
        pairs: row.pairs.map((pair, i) => i === pairIndex ? {...pair, ...changes} : pair),
      });
      return <div key={index} className="space-y-3 rounded-xl border border-solid border-border bg-card p-3">
        <div className="flex items-center justify-between gap-3">
          <h3 className="m-0 text-base font-semibold [overflow-wrap:anywhere]">{title}</h3>
          <Toggle label={title} value={row.enabled} onChange={enabled => updateRow(index, {enabled})} />
        </div>
        <TextField label="Schedule name" value={row.name} maxLength={100} placeholder="e.g. Weekday mornings"
          onChange={name => updateRow(index, {name})} />
        <CronPicker row={row} change={changes => updateRow(index, changes)}
          remove={field.editable && <Button variant="outline" type="button" aria-label={`Remove schedule ${index + 1}`}
            onClick={() => update(rows.filter((_, i) => i !== index))}>Remove schedule</Button>} />
        {row.pairs.map((pair, pairIndex) => <div key={pairIndex}
          className="grid items-end gap-2 border-0 border-t border-solid border-border pt-2 sm:grid-cols-[2fr_1fr_auto]">
          <label className="m-0 grid min-w-0 grid-cols-1 gap-1 text-sm">
            TRV
            <select className="w-full" required value={pair.entity}
              onChange={event => updatePair(pairIndex, {entity: event.target.value})}>
              <option value="" disabled>Select a TRV</option>
              {choices.map(({id, name}) => <option key={id} value={id}
                disabled={id !== pair.entity && row.pairs.some(other => other.entity === id)}>{name}</option>)}
            </select>
          </label>
          <label className="m-0 grid grid-cols-1 gap-1 text-sm">
            Target temperature
            <input className="w-full" type="number" step="any" required value={pair.temperature ?? ""}
              onChange={event => updatePair(pairIndex, {
                temperature: event.target.value === "" ? null : event.target.valueAsNumber,
              })} />
          </label>
          {field.editable && row.pairs.length > 1 && <Button variant="outline" type="button"
            onClick={() => updateRow(index, {pairs: row.pairs.filter((_, i) => i !== pairIndex)})}>Remove TRV</Button>}
        </div>)}
        {field.editable && <Button variant="outline" type="button" disabled={row.pairs.length >= choices.length}
          onClick={() => updateRow(index, {pairs: [...row.pairs, emptyTarget()]})}>Add TRV</Button>}
      </div>;
    })}
    {field.editable && <Button type="button" disabled={!choices.length || rows.length >= 100}
      onClick={() => update([...rows, {enabled: true, mode: "daily", days: [0], date: 1, time: "07:00", pairs: [emptyTarget()]}])}>Add schedule</Button>}
  </fieldset>;
}

export function mountField(container, field, choices, value, onChange) {
  const root = createRoot(container);
  const Editor = field.kind === "weekly_setpoints" ? ScheduleEditor : ScalarField;
  root.render(<Editor field={field} choices={choices} value={value} onChange={onChange} />);
  return () => root.unmount();
}
