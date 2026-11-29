"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { BookOpen, ChartNoAxesColumn, Download, FlaskConical, Layers3, LayoutGrid, ListChecks, PanelTop } from "lucide-react";

const links = [
  { href: "/", label: "Overview", icon: LayoutGrid },
  { href: "/samples/", label: "Samples", icon: PanelTop },
  { href: "/pairs/", label: "Matched triplets", icon: Layers3 },
  { href: "/qa/", label: "QA results", icon: ListChecks },
  { href: "/experiments/", label: "Research results", icon: ChartNoAxesColumn },
  { href: "/methodology/", label: "Methodology", icon: BookOpen },
  { href: "/downloads/", label: "Downloads", icon: Download },
] as const;

export function Navigation() {
  const path = usePathname();
  return <aside className="sidebar">
    <Link href="/" className="brand">
      <span className="brand-icon"><FlaskConical size={20} aria-hidden="true" /></span>
      <span><strong>PolicyShift</strong><small>Research console</small></span>
    </Link>
    <nav aria-label="Main navigation" className="nav-links">
      {links.map(({ href, label, icon: Icon }) => {
        const active = href === "/" ? path === "/" : path.startsWith(href.slice(0, -1));
        return <Link key={href} href={href} aria-current={active ? "page" : undefined} className={active ? "nav-link selected" : "nav-link"}><Icon size={18} aria-hidden="true" />{label}</Link>;
      })}
    </nav>
    <div className="sidebar-foot"><span className="draft-dot" aria-hidden="true" /> Local reviewer draft</div>
  </aside>;
}
