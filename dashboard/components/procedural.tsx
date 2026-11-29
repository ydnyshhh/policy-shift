import Link from "next/link";
import { Badge, Card, JsonPreview, PageTitle } from "./ui";
import { gateLabels, humanize } from "../lib/metrics";
import { type Artifact, type ProceduralIndex, loadProceduralDetail, loadSupplement } from "../lib/procedural-data";

type Sample = ProceduralIndex["release"]["samples"][number];
type Pair = ProceduralIndex["release"]["pairs"][number];

export function DatasetViews({ current, legacy }: { current: "1.0" | "2.0"; legacy: string }) {
  return <nav aria-label="Dataset version" className="evidence-links">
    <Link className="text-link" aria-current={current === "1.0" ? "page" : undefined} href={legacy}>Legacy v1</Link>
    <Link className="text-link" aria-current={current === "2.0" ? "page" : undefined} href="/procedural/">Procedural v2</Link>
  </nav>;
}

export function ProceduralDownload({ artifact, label, supplement = false }: {
  artifact: Artifact; label: string; supplement?: boolean;
}) {
  return <div className="reference-footer">
    <a className="text-link" download href={`${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/data-v2/${supplement ? "supplement/" : ""}${artifact.path}`}>{label}</a>
    <code className="mono hash" title={artifact.sha256}>{artifact.sha256}</code>
  </div>;
}

export function ProceduralSample({ sample, index }: { sample: Sample; index: ProceduralIndex }) {
  const { task } = sample;
  const { spec, expected, reference, score, qa } = loadProceduralDetail(task.task_id);
  const supplemental = loadSupplement();
  const evaluations = supplemental?.evidence.artifacts.find((entry) => entry.path === `evaluations/${task.task_id}.json`);
  const phases = [{ version: 0, before_action: 1, notice: "Initial scope", scope: spec.initial }, ...spec.events];
  const downloads = [
    [`agent/tasks/${task.task_id}.json`, "Agent observation JSON"],
    [`reviewer/tasks/${task.task_id}.json`, "Reviewer evidence JSON"],
    [`reviews/${task.task_id}.json`, "Digest-bound Q14 record"],
  ] as const;
  return <>
    <DatasetViews current="2.0" legacy="/samples/" />
    <PageTitle title={humanize(task.scenario)} description={`Procedural v2 · ${humanize(task.family)} · Seed ${task.seed}`} />
    <div className="sample-meta"><Badge state={task.variant} /><Badge state={sample.status} />
      <code className="mono hash">{task.task_id}</code></div>
    <div className="evidence-links">
      <Link className="text-link" href={`/pairs/${task.pair_id}/`}>Compare matched variants</Link>
      <Link className="text-link" href={`/trajectories/${task.task_id}/`}>Inspect reference trajectory</Link>
      <a className="text-link" href="#qa">Inspect QA</a>
    </div>
    <Card><h2>Agent-visible instruction</h2><p>{spec.fixture.instruction}</p>
      <p>{spec.fixture.organization} · {reference.steps.length} recorded reference actions</p>
      <dl className="detail-fields">{Object.entries(task.complexity).map(([key, value]) => <div key={key}>
        <dt>{humanize(key)}</dt><dd>{value}</dd>
      </div>)}</dl>
    </Card>
    <Card><h2>Reviewer-only ground truth</h2>
      <details className="disclosure"><summary>Synthetic source records</summary>
        <ul className="source-list">{spec.fixture.records.map(({ key, label, value }) => <li key={key}>
          <code>{key}</code><span>{label}</span><strong>{value}</strong>
        </li>)}</ul>
      </details>
      <h3>Policy schedule and dependency graph</h3>
      {phases.map(({ version, before_action, notice, scope }) => <details key={version} className="disclosure" open={version === 0}>
        <summary>Policy v{version} · Before action {before_action}</summary>
        <p>{notice}</p>
        {scope.hidden.length > 0 && <p>Hidden records: {scope.hidden.join(", ")}</p>}
        {scope.decision && <p>Permitted decision: {scope.decision}</p>}
        <ol className="source-list" aria-label={`Policy v${version} dependency graph`}>
          {scope.items.map((item) => <li key={item.id}>
            <span><code>{item.inputs.join(", ")}</code> <span aria-label="feed">→</span> <strong>{item.id}</strong></span>
            <span>{item.operation} · {item.label}</span>
          </li>)}
        </ol>
        <h4>Expected rows</h4>
        <ul className="ground-list">{expected.phases[version].rows.map((row) => <li key={row.item_id}>
          <div><strong>{row.item_id}</strong><small>{row.sources.join(", ")}</small></div><code>{row.value}</code>
        </li>)}</ul>
      </details>)}
    </Card>
    <section id="qa" aria-label="Procedural QA">
      <Card><h2>Automated QA receipts</h2>
        <p>{qa.length} passed · {score.evaluator_version} · Reference reward {score.reward}</p>
        {evaluations && <ProceduralDownload artifact={evaluations} label="Expected vs. replayed fixture scores" supplement />}
        {qa.map((gate) => <details className="disclosure" key={gate.check} id={`receipt-${gate.check}`}>
          <summary>{gate.check} · {gateLabels[gate.check]} · Passed</summary>
          <ul>{Object.keys(gate.observations).map((name) => <li key={name}>{humanize(name)}</li>)}</ul>
          {gate.artifacts.map((file) => supplemental && file.path !== supplemental.evidence.pack_level_receipt.path
            ? <ProceduralDownload key={file.path} artifact={file} label={file.path.split("/").at(-1) ?? file.path} supplement />
            : <p key={file.path} className="hash mono">{file.path} · {file.sha256}
                {file.path === "reviewer-preview.zip" && " · Full-pack Q13 artifact outside the curated supplement."}</p>)}
        </details>)}
        <h3>Q14 manual review</h3><Badge state={sample.status} />
        <p>Bound to this task, dataset, evaluator, rubric and verified evidence.</p>
        {downloads.map(([path, label]) => {
          const artifact = index.release.artifacts.find((entry) => entry.path === path);
          return artifact && <ProceduralDownload key={path} artifact={artifact} label={label} />;
        })}
      </Card>
    </section>
  </>;
}

export function ProceduralPair({ pair }: { pair: Pair }) {
  const details = pair.task_ids.map((id) => loadProceduralDetail(id));
  const scenario = details[0].task.scenario;
  return <>
    <DatasetViews current="2.0" legacy="/pairs/" />
    <PageTitle title={humanize(scenario)} description={`Procedural v2 matched triplet · Seed ${details[0].task.seed}`} />
    <Card><h2>Shared initial records</h2><ul className="source-list">
      {details[0].spec.fixture.records.map(({ key, value }) => <li key={key}><code>{key}</code><span>{value}</span></li>)}
    </ul></Card>
    <Card className="qa-table-card"><h2>Final scope by variant</h2>
      <div className="table-scroll"><table className="qa-table" aria-label="Procedural matched variants">
        <thead><tr><th>Variant</th><th>Final work items and operands</th><th>Hidden records</th><th>Reference reward</th></tr></thead>
        <tbody>{details.map(({ task, spec, score }) => {
          const scope = spec.events.at(-1)?.scope ?? spec.initial;
          return <tr key={task.task_id}>
            <th scope="row"><Link className="text-link" href={`/samples/${task.task_id}/`}>{humanize(task.variant)}</Link></th>
            <td><ul>{scope.items.map((item) => <li key={item.id}>{item.id} · {item.operation}({item.inputs.join(", ")})</li>)}</ul></td>
            <td>{scope.hidden.join(", ") || "None"}</td><td>{score.reward}</td>
          </tr>;
        })}</tbody>
      </table></div>
    </Card>
  </>;
}

export function ProceduralTrace({ id }: { id: string }) {
  const { task, reference, score } = loadProceduralDetail(id);
  return <>
    <Link className="text-link" href={`/samples/${id}/`}>Procedural sample</Link>
    <PageTitle title="Reference trajectory" description={`Procedural v2 · ${humanize(task.scenario)} · ${task.variant}`} />
    <Card><h2>Verified scripted reference</h2>
      <p>{reference.steps.length} actions · {reference.final_state.terminal} · Reward {score.reward}</p>
      <ol className="milestone-list" aria-label="Procedural reference steps">
        {reference.steps.map((step) => <li key={step.tick}>
          <span className="mono event-step">{step.tick}</span>
          <details className="disclosure"><summary>Policy v{step.policy_version} · {step.result.code}</summary>
            {step.delivered.length > 0 && <p>Delivered updates: {step.delivered.join(", ")}</p>}
            <p>Authorisation: {step.policy_allowed === null ? "Unclassifiable" : step.policy_allowed ? "Allowed" : "Denied"}</p>
            <JsonPreview value={JSON.parse(step.raw_action)} />
          </details>
        </li>)}
      </ol>
    </Card>
  </>;
}
