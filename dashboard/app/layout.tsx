import type { Metadata } from "next";
import type { ReactNode } from "react";
import { Navigation } from "../components/navigation";
import { loadIndex } from "../lib/data";
import "./globals.css";

export const metadata: Metadata = {
  title: { default: "PolicyShift · Release overview", template: "%s · PolicyShift" },
  description: "Inspect the local PolicyShift reviewer draft and its recorded QA evidence.",
};

export default function RootLayout({ children }: { children: ReactNode }) {
  const release = loadIndex();
  return <html lang="en"><body>
    <a className="skip-link" href="#content">Skip to content</a>
    <div className="shell">
      <Navigation />
      <div className="workspace">
        <header className="topbar"><span className="topbar-label">Dataset <span className="divider">/</span> <span className="mono">{release.release_id}</span></span><span className="topbar-draft">Reviewer draft</span></header>
        <main id="content" className="workspace-content">{children}</main>
      </div>
    </div>
  </body></html>;
}
