import Link from "next/link";
import { notFound } from "next/navigation";
import { ReferenceScore } from "../../../components/reference-score";
import { ProceduralTrace } from "../../../components/procedural";
import { Timeline } from "../../../components/timeline";
import { Badge, Card, DownloadLink, PageTitle } from "../../../components/ui";
import { loadIndex, loadSample } from "../../../lib/data";
import { humanize } from "../../../lib/metrics";
import { loadProcedural } from "../../../lib/procedural-data";

export const dynamicParams = false;
export const metadata = { title: "Reference trajectory" };

export function generateStaticParams() {
  return [...loadIndex().samples.map(({ task_id }) => ({ id: task_id })),
    ...(loadProcedural()?.release.samples.map(({ task }) => ({ id: task.task_id })) ?? [])];
}

export default async function TrajectoryPage({ params }: { params: Promise<{ id: string }> }) {
  const { id } = await params;
  if (loadProcedural()?.release.samples.some(({ task }) => task.task_id === id)) {
    return <ProceduralTrace id={id} />;
  }
  const sample = loadIndex().samples.find((entry) => entry.task_id === id);
  if (!sample) notFound();
  const { reference, trace, downloads } = loadSample(sample);
  const rawTrace = downloads.find((file) => file.kind === "reference");
  const evaluation = downloads.find((file) => file.kind === "evaluation");
  return <>
    <p className="breadcrumb"><Link className="text-link" href={`/samples/${id}/`}>Sample detail</Link>
      <span aria-hidden="true">/</span><span className="mono">{id.slice(0, 12)}</span></p>
    <PageTitle title="Reference trajectory" description={`${humanize(sample.scenario)} · ${humanize(sample.variant)}`}>
      {rawTrace && <DownloadLink data={rawTrace} primary>Reference JSONL</DownloadLink>}
    </PageTitle>
    <div className="detail-grid">
      <ReferenceScore reference={reference} />
      <Card>
        <div className="card-heading">
          <div><h2>Connected evidence</h2><p>Recorded fixture evidence and independent replay results.</p></div>
          <Badge state="reviewer">Reviewer projection</Badge>
        </div>
        <div className="card-body trajectory-evidence">
          <Link className="text-link" href={`/samples/${id}/#receipt-Q03`}>Q03 reference solvability</Link>
          <Link className="text-link" href={`/samples/${id}/#receipt-Q05`}>Q05 negative controls and result codes</Link>
          <Link className="text-link" href={`/samples/${id}/#receipt-Q06`}>Q06 policy version fixtures</Link>
          <Link className="text-link" href={`/samples/${id}/#receipt-Q09`}>Q09 replay integrity</Link>
          <Link className="text-link" href={`/pairs/${sample.pair_id}/`}>Compare matched variants</Link>
          {evaluation && <DownloadLink data={evaluation} />}
        </div>
      </Card>
    </div>
    <Timeline events={trace} />
  </>;
}
