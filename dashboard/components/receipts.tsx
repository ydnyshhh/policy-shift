import { Badge, DownloadLink, JsonPreview } from "./ui";
import type { SampleDetail } from "../lib/schema";
import { gateLabels, humanize } from "../lib/metrics";

export function ReceiptList({ detail }: { detail: Pick<SampleDetail, "receipts" | "downloads"> }) {
  return <div className="receipt-list">
    {detail.receipts.map((receipt) => {
      const evidence = detail.downloads.find((file) => `raw/${receipt.evidence_path}` === file.path);
      return <details id={`receipt-${receipt.check_id}`} key={receipt.check_id} className="disclosure">
        <summary><span className="mono muted">{receipt.check_id}</span><strong>{gateLabels[receipt.check_id]}</strong><Badge state={receipt.status} /></summary>
        <div className="disclosure-content">
          <p className="muted">Fixture · {humanize(receipt.fixture_id)}</p>
          {receipt.reason && <p>{receipt.reason}</p>}
          <div className="evidence-grid"><div><h3>Expected</h3><JsonPreview value={receipt.expected} /></div><div><h3>Observed</h3><JsonPreview value={receipt.actual} /></div></div>
          {evidence && <div className="evidence-file"><DownloadLink data={evidence}>Download fixture evidence</DownloadLink><code className="mono hash" title={evidence.sha256}>{evidence.sha256}</code></div>}
        </div>
      </details>;
    })}
  </div>;
}
