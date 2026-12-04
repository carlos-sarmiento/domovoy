import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Button } from "./button";

const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];

function ScheduleEditor({field, value, onChange}) {
  const [rows, setRows] = useState(value);
  const update = next => {
    setRows(next);
    onChange(next);
  };
  const updateRow = (index, changes) => update(rows.map((row, i) => i === index ? {...row, ...changes} : row));

  return <fieldset disabled={!field.editable} aria-label={field.label} className="space-y-3">
    <p className="text-sm text-muted-foreground">Each setpoint applies to all configured TRVs in Home Assistant’s temperature units.</p>
    {rows.map((row, index) =>
      <div key={index} className="grid items-end gap-2 rounded-xl border border-solid border-border bg-card p-3 sm:grid-cols-[1fr_1fr_1fr_auto]">
        <label className="m-0 grid grid-cols-1 gap-1 text-sm">
          Day
          <select className="w-full" value={row.weekday} onChange={event => updateRow(index, {weekday: Number(event.target.value)})}>
            {weekdays.map((day, weekday) => <option key={day} value={weekday}>{day}</option>)}
          </select>
        </label>
        <label className="m-0 grid grid-cols-1 gap-1 text-sm">
          Local time
          <input className="w-full" type="time" required value={row.time}
            onChange={event => updateRow(index, {time: event.target.value})} />
        </label>
        <label className="m-0 grid grid-cols-1 gap-1 text-sm">
          Target temperature
          <input className="w-full" type="number" step="any" required value={row.temperature ?? ""}
            onChange={event => updateRow(index, {temperature: event.target.value === "" ? null : event.target.valueAsNumber})} />
        </label>
        {field.editable && <Button variant="outline" type="button" aria-label={`Remove setpoint ${index + 1}`}
          onClick={() => update(rows.filter((_, i) => i !== index))}>Remove</Button>}
      </div>
    )}
    {field.editable && <Button type="button" disabled={rows.length >= 100}
      onClick={() => update([...rows, {weekday: 0, time: "07:00", temperature: null}])}>Add setpoint</Button>}
  </fieldset>;
}

export function mountSchedule(container, field, value, onChange) {
  const root = createRoot(container);
  root.render(<ScheduleEditor field={field} value={value} onChange={onChange} />);
  return () => root.unmount();
}
