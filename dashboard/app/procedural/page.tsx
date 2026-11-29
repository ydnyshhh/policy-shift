import Link from "next/link";
import { DatasetViews, ProceduralDownload } from "../../components/procedural";
import { Badge, Card, PageTitle } from "../../components/ui";
import { humanize } from "../../lib/metrics";
import { loadProcedural, loadSupplement } from "../../lib/procedural-data";

export const metadata = { title: "Procedural v2 samples" };

export default function ProceduralPage() {
  const index = loadProcedural();
  const extra = loadSupplement();
  const schema = extra?.evidence.artifacts.find(({ path }) => path === "action-schema.json");
  return <>
    <DatasetViews current="2.0" legacy="/samples/" />
    <PageTitle title="Procedural v2 samples" description="Inspect curated development triplets, verifier evidence and Q14 review status." />
    {!index ? <Card><p>The procedural reviewer projection is unavailable in this build.</p></Card> : <>
      <Card>
        <h2>{index.release.config.release_id}</h2>
        <p>{index.release.samples.length} tasks · {index.release.pairs.length} matched triplets · {index.release.draft ? "Local reviewer draft" : "Q14-approved reviewer bundle"}</p>
        <ProceduralDownload artifact={index.archive} label="Download procedural reviewer ZIP" />
        <ProceduralDownload artifact={index.manifest} label="Download artifact manifest" />
        {extra && <ProceduralDownload artifact={extra.archive} label="Download QA evidence supplement" supplement />}
        {extra && <ProceduralDownload artifact={extra.manifest} label="Download QA evidence manifest" supplement />}
        {schema && <ProceduralDownload artifact={schema} label="Download procedural action schema" supplement />}
      </Card>
      {index.release.pairs.map((pair) => {
        const members = index.release.samples.filter(({ task }) => task.pair_id === pair.pair_id);
        const { task } = members[0];
        return <Card key={pair.pair_id}>
          <h2>{humanize(task.scenario)}</h2><p>{humanize(task.family)} · Seed {task.seed}</p>
          <Link className="text-link" href={`/pairs/${pair.pair_id}/`}>Compare matched variants</Link>
          <ul className="pair-list">{members.map(({ task, status }) => <li key={task.task_id}>
            <Link className="text-link" href={`/samples/${task.task_id}/`}>{humanize(task.variant)}</Link>
            <div className="evidence-links">
              <Link className="text-link" href={`/trajectories/${task.task_id}/`}>Reference trajectory</Link>
              <Link className="text-link" href={`/samples/${task.task_id}/#qa`}>QA receipts</Link>
              <Badge state={status} />
            </div>
          </li>)}</ul>
        </Card>;
      })}
    </>}
  </>;
}
