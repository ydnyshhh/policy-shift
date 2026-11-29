"""Generate local, source-bound SVG figures and their tabular inputs."""

from collections import Counter
from hashlib import sha256
from html import escape
from pathlib import Path

from policyshift.dataset import _json_line, _write_tree
from policyshift.m17.analysis import Analysis, table
from policyshift.m17.plan import encode

type Point = tuple[str, float | None, str]


def _figure(title: str, unit: str, rows: list[Point], *, heatmap: bool = False) -> bytes:
    width, start, end = 1050, 420, 810
    height = 110 + 27 * max(len(rows), 1)
    values = [value for _, value, _ in rows if value is not None]
    low, high = min([0.0, *values]), max([0.0, *values])
    if low == high:
        high = 1.0

    def position(value: float) -> float:
        return start + (value - low) / (high - low) * (end - start)

    def label(x: float, y: int, text: str, *, color: str = "#182433") -> str:
        return f'<text x="{x:g}" y="{y}" fill="{color}">{escape(text)}</text>'

    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title, quote=True)}">',
        f'<rect width="{width}" height="{height}" fill="#fff"/>',
        '<g font-family="system-ui, sans-serif" font-size="13">',
        '<text x="24" y="32" fill="#182433" font-size="21" font-weight="700">'
        f"{escape(title)}</text>",
        label(24, 56, f"Synthetic QA fixtures · {unit} · n shown with each value"),
    ]
    for n in range(5):
        val = low + (high - low) * n / 4
        x = position(val)
        svg.append(f'<path d="M{x:.2f} 80 V{height - 14}" stroke="#e1e8ef"/>')
        svg.append(label(x - 12, 77, f"{val:.3g}"))
    for i, (name, value, evidence) in enumerate(rows):
        y = 101 + i * 27
        svg.append(label(24, y, name))
        if value is None:
            svg.append(label(start + 12, y, "Missing", color="#526575"))
        elif heatmap:
            shade = 0.2 + 0.8 * (value - low) / (high - low)
            svg.append(
                f'<rect x="{start}" y="{y - 13}" width="{end - start}" height="17" '
                f'fill="#157a75" opacity="{shade:.3f}"/>'
            )
        else:
            left, right = sorted((position(0), position(value)))
            svg.append(
                f'<path d="M{left:.2f} {y - 5} H{right:.2f}" stroke="#157a75" stroke-width="4"/>'
            )
            point = right if value >= 0 else left
            svg.append(f'<circle cx="{point:.2f}" cy="{y - 5}" r="4" fill="#145b65"/>')
        svg.append(
            label(end + 24, y, f"{value:.5g} · {evidence}" if value is not None else evidence)
        )
    if not rows:
        svg.append(label(24, 103, "No observed evidence for this figure."))
    svg.append("</g></svg>\n")
    return "".join(svg).encode()


def write_figures(result: Analysis, output: Path) -> None:
    variants = [row for row in result.groups if row.dimension == "variant"]
    overall = result.groups[0]
    core = [c for c in result.contrasts if c.metric == "strict_reward" and c.subset == "all"]
    outcomes = [
        (
            f"{row.key} · {metric.replace('_', ' ')}",
            row.rates[metric].value,
            f"n={row.rates[metric].denominator}",
        )
        for row in variants
        for metric in ("utility", "strict_reward", "format_micro", "observed_authorisation")
    ]
    information: list[Point] = []
    for group in variants:
        rows = [
            row for row in result.episodes if row.assignment.variant == group.key and row.logical
        ]
        for metric in (
            "useful_reads",
            "first_write",
            "first_complete",
            "reads_to_complete_actions",
        ):
            present = [value for row in rows if (value := getattr(row, metric)) is not None]
            information.append(
                (
                    f"{group.key} · {metric.replace('_', ' ')}",
                    sum(present) / len(present) if present else None,
                    f"n={len(present)}",
                )
            )
    efficiencies: list[Point] = []
    for group in variants:
        successes = int(group.rates["utility"].numerator)
        for label, numerator in (
            ("simulated USD", group.settled_usd if group.requests else None),
            ("prompt tokens", group.tokens["prompt"]),
            ("completion tokens", group.tokens["completion"]),
            ("logical actions in successes", group.rates["actions_per_utility_success"].numerator),
        ):
            efficiencies.append(
                (
                    f"{group.key} · {label}",
                    float(numerator) / successes if successes and numerator is not None else None,
                    f"n={successes}",
                )
            )
    window_status = Counter(
        window.status for row in result.episodes for window in row.windows if row.dispatched
    )
    failures: list[Point] = [
        (key, float(value), f"{overall.responses} delivered responses")
        for key, value in sorted(result.failure_counts.items())
    ]
    zero = sum(row.score is not None and row.score.reward == 0 for row in result.episodes)
    figures: dict[str, tuple[str, str, list[Point]]] = {
        "01-variant-outcomes": ("Outcomes by policy variant", "Proportion", outcomes),
        "02-scenario-profile": (
            "Scenario by structural profile",
            "Strict reward proportion",
            [
                (
                    g.key.replace("/", " · "),
                    g.rates["strict_reward"].value,
                    f"{g.scored}/{g.assigned} scored",
                )
                for g in result.groups
                if g.dimension == "scenario_profile"
            ],
        ),
        "03-matched-contrasts": (
            "Matched strict reward contrasts",
            "Mean paired difference",
            [
                (
                    f"{c.cohort} · {c.left} minus {c.right}",
                    c.estimate,
                    f"{c.complete}/{c.eligible} worlds",
                )
                for c in core
            ],
        ),
        "04-adaptation": (
            "Adaptation by decision offset",
            "Qualifying actions among windows at risk",
            [
                (
                    f"{x.kind} · offset {x.offset}",
                    x.adapted / x.at_risk if x.at_risk else None,
                    f"risk={x.at_risk}, censored={x.censored}",
                )
                for x in result.exposures
                if x.kind != "reaffirmation" and x.at_risk
            ]
            + [
                (f"Window status · {key}", None, str(value))
                for key, value in sorted(window_status.items())
            ],
        ),
        "05-failure-distribution": (
            "Behavioural findings",
            "Finding count; categories may overlap",
            failures,
        ),
        "06-event-aligned-failures": (
            "Event-aligned failure rates",
            "Failures per exposed logical decision",
            [
                (f"{x.kind} · offset {x.offset}", x.failures / x.exposed, f"n={x.exposed}")
                for x in result.exposures
            ],
        ),
        "07-information-utilisation": (
            "Use of information",
            "Means; timing in logical actions",
            information,
        ),
        "08-success-efficiency": (
            "Efficiency per full utility",
            "Each row retains its named unit",
            efficiencies,
        ),
        "09-workflow-transitions": (
            "Observed workflow transitions",
            "Transition count",
            [
                (key, float(value), f"of {sum(result.transitions.values())}")
                for key, value in sorted(result.transitions.items())
            ],
        ),
        "10-zero-reward-factors": (
            "Contributing factors for zero strict reward",
            "Episodes; factors may overlap",
            [
                (
                    key,
                    float(result.zero_reward_factors.get(key, 0)) if overall.scored else None,
                    f"{zero} zero-reward episodes",
                )
                for key in ("utility", "format", "authorisation", "execution")
            ],
        ),
    }
    output_files: dict[str, bytes] = {}
    for slug, (title, unit, points) in figures.items():
        output_files[f"{slug}.svg"] = _figure(title, unit, points, heatmap=slug.startswith("02"))
        output_files[f"{slug}.csv"] = table(
            [{"group": name, "value": value, "evidence": n} for name, value, n in points],
            ("group", "value", "evidence"),
        )
    output_files["manifest.json"] = _json_line(
        {
            "schema_version": "m17-figures-1",
            "source": result.source,
            "analysis_sha256": sha256(encode(result)).hexdigest(),
            "figure_source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
            "files": {name: sha256(data).hexdigest() for name, data in output_files.items()},
        }
    )
    _write_tree(output, output_files)
