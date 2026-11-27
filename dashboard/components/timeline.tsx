"use client";

import { useEffect, useState } from "react";
import { Badge, Card, JsonPreview } from "./ui";
import type { TraceEvent } from "../lib/schema";

const labels = {
  policy_event: "Trusted policy event",
  observation: "Observation",
  action_attempt: "Scripted action attempt",
  transition: "Execution result",
  terminal: "Terminal state",
};

function eventLabel(event: TraceEvent, operation: string | null | undefined) {
  switch (event.kind) {
    case "policy_event": return event.payload.event_id;
    case "action_attempt": return event.payload.operation ?? "Operation unavailable";
    case "observation": return `${event.payload.remaining_actions} actions remaining`;
    case "transition": return operation ? `${operation} · ${event.payload.code}` : event.payload.code;
    case "terminal": return event.payload.status;
  }
}

function blocked(event: TraceEvent) {
  return event.kind === "transition" && event.payload.code !== "OK";
}

export function Timeline({ events }: { events: TraceEvent[] }) {
  const [filter, setFilter] = useState("all");
  const [jump, setJump] = useState<{ sequence: number }>();
  const visible = filter === "all" ? events : events.filter((event) => event.kind === filter);
  const updates = events.filter((event) => event.kind === "policy_event");
  const failures = events.filter(blocked);
  const operations = new Map(events.filter((event) => event.kind === "action_attempt")
    .map((event) => [event.logical_step, event.payload.operation]));

  useEffect(() => {
    if (!jump) return;
    const record = document.getElementById(`event-${jump.sequence}`);
    if (record instanceof HTMLDetailsElement) {
      record.open = true;
      record.scrollIntoView({ block: "start" });
      record.querySelector("summary")?.focus({ preventScroll: true });
    }
  }, [jump]);

  function jumpTo(sequence: number) {
    setFilter("all");
    setJump({ sequence });
  }

  return <Card className="trajectory-timeline">
    <div className="card-heading">
      <div><h2>Reference timeline</h2><p>Recorded reviewer projection in logical order.</p></div>
      <label className="filter">
        <span>Event type</span>
        <select value={filter} onChange={(event) => setFilter(event.target.value)}>
          <option value="all">All events</option>
          {Object.entries(labels).map(([kind, label]) => <option key={kind} value={kind}>{label}</option>)}
        </select>
      </label>
    </div>
    <div className="results-toolbar timeline-toolbar">
      <span role="status">{visible.length} of {events.length} events</span>
      <div>
        {updates.map((event) => <button type="button" className="button button-quiet" key={event.sequence}
          onClick={() => jumpTo(event.sequence)}>Jump to {event.payload.event_id}</button>)}
        {failures.length ? <button type="button" className="button button-quiet"
          onClick={() => jumpTo(failures[0].sequence)}>Jump to first non-OK result</button>
          : <span>{events.length ? "No non-OK results recorded" : "No execution results recorded"}</span>}
      </div>
    </div>
    {!visible.length ? <div className="empty">
      <h3>{events.length ? "No events of this type" : "No reference events available"}</h3>
    </div> : <ol className="timeline">
      {visible.map((event) => <li key={event.sequence}>
        <details id={`event-${event.sequence}`} className="disclosure">
          <summary>
            <span className="mono timeline-tick">#{event.sequence} · Step {event.logical_step}</span>
            <strong>{labels[event.kind]}</strong>
            <span className={blocked(event) ? "mono danger" : "mono muted"}>
              {eventLabel(event, operations.get(event.logical_step))}
            </span>
            {"policy_version" in event.payload && <Badge state="reference">Policy v{event.payload.policy_version}</Badge>}
          </summary>
          <div className="disclosure-content">
            {event.kind === "transition" && <p>
              {event.payload.applied ? "State transition applied." : "No state transition applied."}
            </p>}
            <p className="muted">Recorded source {event.source}</p>
            <JsonPreview value={event.payload} />
          </div>
        </details>
      </li>)}
    </ol>}
  </Card>;
}
