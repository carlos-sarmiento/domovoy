import { useState } from "react";
import { createRoot } from "react-dom/client";
import { Button } from "./button";

const weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const emptyTarget = () => ({entity: "", temperature: null});

function ScheduleEditor({field, choices, value, onChange}) {
  const [rows, setRows] = useState(() => value.map(row => ({
    ...row,
    pairs: row.targets
      ? Object.entries(row.targets).map(([entity, temperature]) => ({entity, temperature}))
      : choices.map(({id}) => ({entity: id, temperature: row.temperature})),
  })));
  const update = next => {
    setRows(next);
    onChange(next.map(({weekday, time, pairs}) => ({
      weekday, time,
      targets: Object.fromEntries(pairs.map(({entity, temperature}) => [entity, temperature])),
    })));
  };
  const updateRow = (index, changes) => update(rows.map((row, i) => i === index ? {...row, ...changes} : row));

  return <fieldset disabled={!field.editable} aria-label={field.label} className="space-y-3">
    <p className="text-sm text-muted-foreground">Select the TRVs to change at each time. Temperatures use Home Assistant’s units.</p>
    {!choices.length && <p className="text-sm">Configure at least one TRV to add a scheduled setpoint.</p>}
    {rows.map((row, index) => {
      const updatePair = (pairIndex, changes) => updateRow(index, {
        pairs: row.pairs.map((pair, i) => i === pairIndex ? {...pair, ...changes} : pair),
      });
      return <div key={index} className="space-y-3 rounded-xl border border-solid border-border bg-card p-3">
        <div className="grid items-end gap-2 sm:grid-cols-[1fr_1fr_auto]">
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
          {field.editable && <Button variant="outline" type="button" aria-label={`Remove schedule ${index + 1}`}
            onClick={() => update(rows.filter((_, i) => i !== index))}>Remove schedule</Button>}
        </div>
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
      onClick={() => update([...rows, {weekday: 0, time: "07:00", pairs: [emptyTarget()]}])}>Add schedule</Button>}
  </fieldset>;
}

export function mountSchedule(container, field, choices, value, onChange) {
  const root = createRoot(container);
  root.render(<ScheduleEditor field={field} choices={choices} value={value} onChange={onChange} />);
  return () => root.unmount();
}
