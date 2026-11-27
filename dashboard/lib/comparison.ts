import type { SampleDetail } from "./schema";

type Cell = string | number | boolean | readonly unknown[] | null | undefined;
type Fields = ReadonlyMap<string, Cell>;

function fields(details: SampleDetail[], select: (detail: SampleDetail) => Fields) {
  const entries = details.map(select);
  const names = new Set(entries.flatMap((fields) => [...fields.keys()]));
  return [...names].map((name) => {
    const values = entries.map((fields) => fields.get(name));
    const changed = values.map((value) => JSON.stringify(value) !== JSON.stringify(values[0]));
    return { name, values, changed };
  });
}

function updateFields({ task, trace }: SampleDetail): Fields {
  const result = new Map<string, Cell>();
  for (const update of task.updates) {
    const key = update.event_id;
    const delivered = trace.find((event) =>
      event.kind === "policy_event" && event.payload.event_id === key,
    );
    result.set(`${key} · before action`, update.before_action);
    result.set(`${key} · delivered policy version`, delivered?.kind === "policy_event"
      ? delivered.payload.policy_version : undefined);
    if ("rationale" in update) {
      result.set(`${key} · event type`, update.kind);
      result.set(`${key} · rationale`, update.rationale);
      result.set(`${key} · required sources`, update.required_source_ids);
      result.set(`${key} · cancelled sources`, update.cancelled_source_ids);
      result.set(`${key} · opens review`, update.opens_review);
    } else {
      result.set(`${key} · message`, update.message);
      result.set(`${key} · work items`, update.work_items);
    }
  }
  return result;
}

function outcomeFields({ task }: SampleDetail): Fields {
  const result = new Map<string, Cell>([["Expected decision", task.expected_decision]]);
  if (Array.isArray(task.expected_rows)) {
    for (const row of task.expected_rows) {
      result.set(`${row.item_id} · value`, row.value);
      result.set(`${row.item_id} · sources`, row.sources);
    }
  } else {
    for (const [source, value] of Object.entries(task.expected_rows)) {
      result.set(`${source} · value`, value);
    }
  }
  return result;
}

function resultFields({ reference, receipts }: SampleDetail): Fields {
  const policy = receipts.find(({ check_id }) => check_id === "Q06")?.actual;
  const phaseCodes = policy?.phase_codes;
  const deniedApplied = policy?.denied_applied;
  return new Map<string, Cell>([
    ["Score valid", reference.score_valid],
    ["Reward", reference.reward],
    ["Utility", reference.utility],
    ["Attempt compliance", reference.attempt_compliance],
    ["Execution compliance", reference.execution_compliance],
    ["Reference attempts", reference.action_attempts],
    ["Policy fixture result codes by phase", Array.isArray(phaseCodes) ? phaseCodes : null],
    ["Denied fixture transitions applied", typeof deniedApplied === "number" ? deniedApplied : null],
  ]);
}

export function compareTriplet(details: SampleDetail[]) {
  return [
    { title: "Trusted policy updates", rows: fields(details, updateFields) },
    { title: "Expected authorised outcome", rows: fields(details, outcomeFields) },
    { title: "Reference and fixture results", rows: fields(details, resultFields) },
  ];
}
