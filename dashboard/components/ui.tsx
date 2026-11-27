import type { ReactNode } from "react";
import Link from "next/link";
import { AlertTriangle, CheckCircle2, Clock3, Download as DownloadIcon } from "lucide-react";
import type { DashboardIndex, Download } from "../lib/schema";
import { humanize, readiness, summarize } from "../lib/metrics";

const labels: Record<string, string> = {
  passed: "Passed", failed: "Failed", invalid: "Invalid", not_run: "Not run",
  not_applicable: "N/A", review_pending: "Review pending", reference: "Reference",
};

export function Badge({ state, children }: { state: string; children?: ReactNode }) {
  return <span data-slot="badge" className={`badge badge-${state}`}>{children ?? labels[state] ?? humanize(state)}</span>;
}

export function Card({ children, className = "" }: { children: ReactNode; className?: string }) {
  return <section data-slot="card" className={`card ${className}`}>{children}</section>;
}

export function PageTitle({ title, description, children }: { title: string; description: string; children?: ReactNode }) {
  return <header className="page-heading"><div><h1>{title}</h1><p>{description}</p></div>{children && <div className="page-actions">{children}</div>}</header>;
}

export function ReadinessNotice({ index }: { index: DashboardIndex }) {
  const state = readiness(index);
  const stats = summarize(index);
  const message = state === "failed" ? {
    title: "Critical QA blocked", detail: "Review failed or invalid checks before preparing a release.", icon: AlertTriangle,
  } : state === "not_run" ? {
    title: "Automated QA incomplete", detail: "Review recorded checks and any receipts still marked Not run.", icon: Clock3,
  } : {
    title: "Manual review pending", detail: `${stats.pendingReviews} of ${stats.curated} samples await human review.`, icon: Clock3,
  };
  const Icon = message.icon;
  return (
    <div className={`readiness readiness-${state}`} data-testid="readiness">
      <span className="readiness-icon"><Icon size={20} aria-hidden="true" /></span>
      <div><strong>{message.title}</strong><p>{message.detail}</p></div>
      {state === "review_pending" ? <span className="readiness-pass"><CheckCircle2 size={16} aria-hidden="true" /> Automated QA passed</span> : <Link className="text-link" href="/qa/">Inspect QA</Link>}
    </div>
  );
}

export const downloadLabels: Record<Download["kind"], string> = {
  bundle: "Reviewer bundle", task: "Task JSON", reference: "Reference projection", evaluation: "Evaluation JSON",
  receipts: "QA receipts", review: "Manual review record", fixture: "Fixture evidence",
};

export function downloadUrl(data: Download) {
  return `${process.env.NEXT_PUBLIC_BASE_PATH ?? ""}/data/${data.path}`;
}

export function DownloadLink({ data, children, primary = false }: { data: Download; children?: ReactNode; primary?: boolean }) {
  return <a className={primary ? "button button-primary" : "text-link download-link"} href={downloadUrl(data)} download>
    <DownloadIcon size={16} aria-hidden="true" />{children ?? downloadLabels[data.kind]}
  </a>;
}

export function JsonPreview({ value }: { value: unknown }) {
  return value === null ? <span className="muted">Not run</span> : <pre className="json-preview">{JSON.stringify(value, null, 2)}</pre>;
}
