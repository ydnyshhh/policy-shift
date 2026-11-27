"use client";

import { useState } from "react";
import Link from "next/link";
import { ReceiptList } from "./receipts";
import { Badge, Card } from "./ui";
import { humanize } from "../lib/metrics";
import type { SampleDetail, SampleSummary } from "../lib/schema";

type TaskEvidence = Pick<SampleDetail, "receipts" | "downloads" | "review"> & { sample: SampleSummary };

export function TaskQa({ tasks }: { tasks: TaskEvidence[] }) {
  const [selected, setSelected] = useState(tasks[0]?.sample.task_id ?? "");
  const task = tasks.find(({ sample }) => sample.task_id === selected);
  return <Card className="task-qa">
    <div className="card-heading"><div><h2>Task receipts</h2><p>Inspect expected and observed fixture results for a curated task.</p></div>
      <label className="filter"><span>Selected task</span><select value={selected} onChange={(event) => setSelected(event.target.value)}>
        {tasks.map(({ sample }) => <option key={sample.task_id} value={sample.task_id}>{humanize(sample.scenario)} · {sample.variant}</option>)}
      </select></label>
    </div>
    {task ? <>
      <div className="task-qa-note"><Badge state={task.review.review_status} /><span>Task digest <code className="mono hash" title={task.review.task_sha256}>{task.review.task_sha256}</code></span><Link className="text-link" href={`/samples/${selected}/`}>Open sample</Link></div>
      <ReceiptList detail={task} />
    </> : <div className="empty"><h3>No task receipts</h3><p>Task evidence will appear when a reviewer sample is available.</p></div>}
  </Card>;
}
