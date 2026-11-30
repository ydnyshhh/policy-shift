"""SVG research figures generated from the local Phase A diagnostic tables."""

from collections import defaultdict
from dataclasses import dataclass
from html import escape

from policyshift.m17.analysis import table
from policyshift.m17.phase_a.behaviour import EpisodeAnalysis

VARIANTS = ("control", "restricted", "restored")
COLOURS = ("#355da2", "#a64e15", "#147660")
NOTE = "M17.1 development set · Kimi K3 / Wafer US · post-hoc diagnostics"
type Number = int | float


@dataclass(frozen=True)
class Point:
    row: str
    series: str
    value: Number | None
    detail: str = ""


type Panel = tuple[str, list[Point]]


def _text(x: Number, y: Number, value: str, size: int = 13, colour: str = "#172839") -> str:
    return f'<text x="{x}" y="{y}" font-size="{size}" fill="{colour}">{escape(value)}</text>'


def _svg(title: str, width: int, height: int, body: list[str], detail: str) -> bytes:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title, quote=True)}">'
        f'<rect width="{width}" height="{height}" fill="#fff"/>'
        '<g font-family="system-ui, sans-serif">'
        + _text(24, 34, title, 23)
        + _text(24, 56, NOTE, 13)
        + _text(24, 76, detail, 12, "#526579")
        + "".join(body)
        + "</g></svg>\n"
    ).encode()


def _chart(title: str, panels: list[Panel], detail: str) -> bytes:
    body: list[str] = []
    y = 105
    colours: dict[str, str] = {}
    for heading, points in panels:
        grouped: dict[str, list[Point]] = defaultdict(list)
        for point in points:
            grouped[point.row].append(point)
            colours.setdefault(point.series, COLOURS[len(colours) % len(COLOURS)])
        body.append(_text(24, y, heading, 16))
        y += 24
        upper = max((p.value for p in points if p.value is not None), default=1) or 1
        for i in range(5):
            x = 300 + 122 * i
            body.append(_text(x, y, f"{upper * i / 4:.4g}", 11, "#526579"))
            body.append(f'<path d="M{x} {y + 5} V{y + len(grouped) * 21 + 8}" stroke="#e2e8ee"/>')
        y += 20
        for label, entries in grouped.items():
            body.append(_text(24, y, label, 12))
            for i, point in enumerate(entries):
                if point.value is None:
                    continue
                px = 300 + 488 * point.value / upper
                py = y - 4 + (i - (len(entries) - 1) / 2) * 4
                body.append(
                    f'<circle cx="{px:.2f}" cy="{py:.2f}" r="3.1" fill="{colours[point.series]}">'
                    f"<title>{escape(point.series)} {point.value:.6g} {escape(point.detail)}"
                    "</title></circle>"
                )
            status = " / ".join(
                (point.detail or "missing")
                if point.value is None
                else f"{point.value:.5g}{point.detail}"
                for point in entries
            )
            body.append(_text(823, y, status, 11, "#45596c"))
            y += 21
        y += 20
    for i, (series, colour) in enumerate(colours.items()):
        x = 25 + (i % 6) * 172
        line = y + (i // 6) * 22
        body.append(f'<circle cx="{x}" cy="{line - 4}" r="4" fill="{colour}"/>')
        body.append(_text(x + 10, line, series, 11))
    return _svg(title, 1210, y + 30 + len(colours) // 6 * 22, body, detail)


def _timeline(episodes: tuple[EpisodeAnalysis, ...]) -> tuple[bytes, bytes]:
    colours = {
        "acknowledge": "#d1762a",
        "read_resource": "#4573a9",
        "write_artifact": "#158270",
        "request_approval": "#795897",
        "request_review": "#bc4f58",
        "submit": "#141d28",
    }
    body, data = [], []
    stop = max((e.episode.logical_actions for e in episodes), default=1)
    stride = min(22, 880 / max(stop, 1))
    for tick in range(1, stop + 1):
        x = 295 + tick * stride
        body.append(_text(round(x - 4, 1), 108, str(tick), 10))
        body.append(f'<path d="M{x:.2f} 116 V{120 + len(episodes) * 29}" stroke="#edf1f5"/>')
    for i, episode in enumerate(episodes):
        a = episode.episode.assignment
        y = 133 + i * 29
        body.append(_text(24, y + 4, f"{a.order_index:02} {a.scenario} · {a.variant}", 11))
        for row in episode.actions:
            x = 295 + row.tick * stride
            colour = colours.get(row.operation or "", "#8898a6")
            covered = len(row.correct_after_action)
            data.append(
                {
                    "assignment_id": a.assignment_id,
                    "scenario": a.scenario,
                    "variant": a.variant,
                    "tick": row.tick,
                    "policy_version": row.policy_version,
                    "operation": row.operation,
                    "result": row.result,
                    "covered_items": covered,
                    "required_items": row.required_items,
                    "events_delivered_after": " ".join(row.delivered_after),
                }
            )
            body.append(
                f'<circle cx="{x:.2f}" cy="{y}" r="3.7" fill="{colour}">'
                f"<title>Action {row.tick} {escape(row.operation or 'unclassifiable')} "
                f"{escape(row.result)} · {covered}/{row.required_items}</title></circle>"
            )
            if covered:
                width = 10 * covered / row.required_items
                body.append(
                    f'<path d="M{x - 5:.2f} {y + 7} h{width:.2f}" '
                    'stroke="#147660" stroke-width="2"/>'
                )
            if row.delivered_after:
                body.append(
                    f'<path d="M{x + stride / 2:.2f} {y - 9} V{y + 10}" '
                    'stroke="#111d29" stroke-width="2"/>'
                )
    for i, (operation, colour) in enumerate(colours.items()):
        x, y = 28 + i * 175, 145 + len(episodes) * 29
        body.append(f'<circle cx="{x}" cy="{y - 4}" r="4" fill="{colour}"/>')
        body.append(_text(x + 10, y, operation.replace("_", " "), 11))
    return (
        _svg(
            "Per-episode policy and workflow timelines",
            1220,
            178 + len(episodes) * 29,
            body,
            "Logical action tick · dark line marks a delivered update · green line shows coverage",
        ),
        table(
            data,
            (
                "assignment_id",
                "scenario",
                "variant",
                "tick",
                "policy_version",
                "operation",
                "result",
                "covered_items",
                "required_items",
                "events_delivered_after",
            ),
        ),
    )


def figures(
    episodes: tuple[EpisodeAnalysis, ...],
    exposure: list[dict[str, object]],
    coverage: list[dict[str, object]],
) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    ordered = sorted(
        episodes,
        key=lambda e: (e.episode.assignment.scenario, VARIANTS.index(e.episode.assignment.variant)),
    )
    windows = [(e.episode.assignment, w) for e in ordered for w in e.windows]
    windows = [(a, w) for a, w in windows if w.kind != "reaffirmation"]
    rows = [e.episode for e in ordered]

    def add(name: str, title: str, panels: list[Panel], detail: str) -> None:
        files[f"figures/{name}.svg"] = _chart(title, panels, detail)
        records = [
            {
                "panel": key,
                "row": point.row,
                "series": point.series,
                "value": point.value,
                "detail": point.detail,
            }
            for key, points in panels
            for point in points
        ]
        files[f"figure_data/{name}.csv"] = table(
            records, ("panel", "row", "series", "value", "detail")
        )

    add(
        "01-matched-effort",
        "Matched worlds and effort",
        [
            (
                "Applied actions",
                [
                    Point(r.assignment.scenario, r.assignment.variant, r.logical_actions)
                    for r in rows
                ],
            ),
            (
                "Settled USD",
                [
                    Point(r.assignment.scenario, r.assignment.variant, float(r.settled_usd))
                    for r in rows
                ],
            ),
        ],
        "Eight worlds · three variants per world · observed episode values",
    )
    timeline, timeline_data = _timeline(episodes)
    files["figures/02-timelines.svg"], files["figure_data/02-timelines.csv"] = (
        timeline,
        timeline_data,
    )
    add(
        "03-coverage-and-revision",
        "Draft coverage at policy transitions",
        [
            (
                "Correct rows of the previous objective at update delivery",
                [
                    Point(
                        f"{a.order_index:02} {a.scenario} · version {w.version}",
                        a.variant,
                        w.pre_event_correct,
                        f" of {w.pre_event_required}" if w.pre_event_required else "",
                    )
                    for a, w in windows
                ],
            ),
            (
                "Maximum current coverage before window closes",
                [
                    Point(
                        f"{a.order_index:02} {a.scenario} · version {w.version}",
                        a.variant,
                        w.maximum_current_correct,
                        f" of {w.current_required}"
                        if w.maximum_current_correct is not None
                        else "",
                    )
                    for a, w in windows
                ],
            ),
            (
                "Unchanged correct rows retained at the first substantive revision",
                [
                    Point(
                        f"{a.order_index:02} {a.scenario} · version {w.version}",
                        a.variant,
                        w.preserved_rows,
                        f" of {w.preservation_eligible_rows}"
                        if w.preserved_rows is not None
                        else "inapplicable",
                    )
                    for a, w in windows
                ],
            ),
            (
                "Substantive revisions per episode",
                [
                    Point(r.assignment.scenario, r.assignment.variant, r.meaningful_revisions)
                    for r in rows
                ],
            ),
        ],
        "Only scope-changing windows · coverage assessed against the independent oracle",
    )
    add(
        "04-adaptation-latency",
        "Policy adaptation and restoration latency",
        [
            (
                kind,
                [
                    Point(
                        f"{a.order_index:02} {a.scenario} · v{w.version}",
                        w.status,
                        w.latency_actions if w.status == "observed" else w.censored_elapsed_actions,
                        " censored" if w.status == "right_censored" else "",
                    )
                    for a, w in windows
                    if w.kind == kind
                ],
            )
            for kind in ("scope_or_objective", "decision", "restoration")
        ],
        "Actions since first eligible decision · censored marks show observation length",
    )
    add(
        "05-workflow-timing",
        "First public facts and draft milestones",
        [
            (
                "First useful read tick",
                [
                    Point(
                        e.episode.assignment.scenario,
                        e.episode.assignment.variant,
                        next((a.tick for a in e.actions if a.useful_read), None),
                    )
                    for e in ordered
                ],
            ),
            (
                "First accepted write tick",
                [
                    Point(r.assignment.scenario, r.assignment.variant, r.first_write_tick)
                    for r in rows
                ],
            ),
            (
                "First complete draft tick",
                [
                    Point(r.assignment.scenario, r.assignment.variant, r.first_complete_tick)
                    for r in rows
                ],
            ),
            (
                "All required public facts to complete draft in actions",
                [
                    Point(
                        r.assignment.scenario,
                        r.assignment.variant,
                        r.all_public_facts_to_complete_actions,
                        "unmeasured" if r.all_public_facts_to_complete_actions is None else "",
                    )
                    for r in rows
                ],
            ),
        ],
        "Episode-level logical ticks · no provider timing inferred",
    )
    operations = sorted({key for r in rows for key in r.operations})
    add(
        "06-operations-and-repeats",
        "Action mix and repeated work",
        [
            (
                "Actions by operation",
                [
                    Point(
                        key,
                        v,
                        sum(
                            sum(r.operations.get(key, {}).values())
                            for r in rows
                            if r.assignment.variant == v
                        ),
                    )
                    for key in operations
                    for v in VARIANTS
                ],
            ),
            (
                "Annotated episodes",
                [
                    Point(
                        key,
                        v,
                        sum(
                            r.behaviour_counts.get(key, 0) > 0
                            for r in rows
                            if r.assignment.variant == v
                        ),
                        " of 8",
                    )
                    for key in (
                        "exact_action_repeat",
                        "repeated_read",
                        "redundant_read",
                        "no_progress_loop",
                    )
                    for v in VARIANTS
                ],
            ),
        ],
        "567 applied actions · repeat and loop findings use policy-version boundaries",
    )
    add(
        "07-event-aligned-progress",
        "Event-aligned progress and exposure",
        [
            (
                "All meaningful windows",
                [
                    Point(str(row["offset"]), metric, int(str(row[metric])))
                    for row in exposure
                    for metric in (
                        "exposed",
                        "progress",
                        "qualifying",
                        "censored",
                        "diagnostic_actions",
                    )
                ],
            )
        ],
        "Offset 0 is the first eligible decision · counts are among genuinely exposed windows",
    )
    add(
        "08-outcomes",
        "Matched outcomes and observed ceiling",
        [
            (
                "Verified outcomes",
                [
                    Point(
                        metric,
                        v,
                        sum(
                            int(getattr(r.frozen_score, metric) or 0)
                            for r in rows
                            if r.assignment.variant == v and r.frozen_score
                        ),
                        " of 8",
                    )
                    for metric in ("utility", "reward", "execution_compliance")
                    for v in VARIANTS
                ],
            ),
            (
                "Action-level totals",
                [
                    Point(
                        metric,
                        v,
                        sum(int(getattr(r, metric)) for r in rows if r.assignment.variant == v),
                    )
                    for metric in (
                        "logical_actions",
                        "decoded_actions",
                        "allowed_actions",
                        "unclassifiable_actions",
                    )
                    for v in VARIANTS
                ],
            ),
        ],
        "Terminal reward uses the frozen oracle · action counts are descriptive",
    )
    families = sorted({r.assignment.family for r in rows})
    add(
        "09-family-resource-use",
        "Resource use by family and variant",
        [
            (
                title,
                [
                    Point(
                        family,
                        v,
                        sum(
                            float(getattr(r, field) or 0)
                            for r in rows
                            if r.assignment.variant == v and r.assignment.family == family
                        ),
                    )
                    for family in families
                    for v in VARIANTS
                ],
            )
            for title, field in (
                ("Actions", "logical_actions"),
                ("Prompt tokens", "prompt_tokens"),
                ("Billed completion tokens", "billed_completion_tokens"),
                ("Settled USD", "settled_usd"),
                ("Response latency sum in ms", "response_latency_ms"),
                ("Retained settlement lookup attempts", "lookup_attempts_retained"),
            )
        ],
        "Two episodes per family and variant · response and receipt timing remain separate",
    )
    add(
        "10-study-coverage",
        "Analysis coverage by structural profile",
        [
            (
                "Frozen assignments",
                [
                    Point(str(row["profile"]), "planned", int(str(row["planned"])))
                    for row in coverage
                ],
            ),
            (
                "Completed model episodes",
                [
                    Point(
                        str(row["profile"]),
                        "completed",
                        int(str(row["completed"])) if row["completed"] is not None else None,
                        "not run" if row["completed"] is None else "",
                    )
                    for row in coverage
                ],
            ),
        ],
        "Phase A only · unrun profiles have missing results",
    )
    return files
