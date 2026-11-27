import Link from "next/link";
import { Archive } from "lucide-react";
import { Badge, Card, DownloadLink, PageTitle, downloadLabels } from "../../components/ui";
import { loadIndex, loadSample } from "../../lib/data";
import { humanize } from "../../lib/metrics";
import type { Download } from "../../lib/schema";

export const metadata = { title: "Downloads" };

function fileType(file: Download) {
  return file.kind === "bundle" ? "ZIP" : file.path.endsWith(".jsonl") ? "JSONL" : "JSON";
}

function FileInfo({ file }: { file: Download }) {
  return <dl className="file-info"><div><dt>Type</dt><dd>{fileType(file)}</dd></div><div><dt>Size</dt><dd>{file.size_bytes.toLocaleString("en-US")} bytes</dd></div><div><dt>SHA-256</dt><dd><code className="mono hash">{file.sha256}</code></dd></div></dl>;
}

export default function Downloads() {
  const index = loadIndex();
  return <>
    <PageTitle title="Downloads" description="Download the verified local bundle or an allowlisted sample artifact." />
    <Card className="bundle-card">
      <div className="card-heading"><div className="bundle-heading"><span className="metric-icon icon-violet"><Archive size={23} aria-hidden="true" /></span><div><h2>Reviewer bundle</h2><p>{index.samples.length} curated samples with their recorded evidence.</p></div></div><Badge state="review_pending" /></div>
      <div className="card-body"><FileInfo file={index.bundle} /><DownloadLink data={index.bundle} primary>Download reviewer ZIP</DownloadLink></div>
    </Card>
    <Card className="download-samples">
      <div className="card-heading"><div><h2>Sample artifacts</h2><p>Task data, projected references, receipts and fixture evidence.</p></div></div>
      {index.samples.map((sample) => <details id={`downloads-${sample.task_id}`} key={sample.task_id} className="disclosure download-disclosure">
        <summary><strong>{humanize(sample.scenario)}</strong><Badge state={sample.variant} /></summary>
        <div className="disclosure-content"><p className="evidence-links">
          <Link className="text-link" href={`/samples/${sample.task_id}/`}>Open sample</Link>
          <Link className="text-link" href={`/trajectories/${sample.task_id}/`}>Inspect reference trajectory</Link>
          </p>
          <ul className="file-list">{loadSample(sample).downloads.map((file) => <li key={file.path}><div><DownloadLink data={file}>{file.kind === "fixture" ? `${downloadLabels.fixture} ${file.path.split("/").at(-1)?.replace(".json", "")}` : downloadLabels[file.kind]}</DownloadLink><FileInfo file={file} /></div></li>)}</ul>
        </div>
      </details>)}
    </Card>
  </>;
}
