"""Check the links and projected data in a local dashboard release build."""

import argparse
import json
import re
from hashlib import sha256
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

ORIGIN = "https://policyshift.invalid"


class Page(HTMLParser):
    def __init__(self, file: Path) -> None:
        super().__init__()
        self.ids: set[str] = set()
        self.links: list[str] = []
        self.feed(file.read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, value in attrs:
            if value and name == "id":
                self.ids.add(value)
            if value and (
                (name == "href" and tag in {"a", "link"})
                or (name == "src" and tag in {"script", "img", "source"})
            ):
                self.links.append(value)


def inventory(root: Path) -> dict[str, str]:
    if not root.is_dir() or root.is_symlink() or root.is_junction():
        raise ValueError(f"Missing or linked data directory: {root}")
    result = {}
    for file in root.rglob("*"):
        if file.is_symlink() or file.is_junction():
            raise ValueError(f"Linked data entry: {file}")
        if file.is_file():
            result[file.relative_to(root).as_posix()] = sha256(file.read_bytes()).hexdigest()
    return result


def inspect(dashboard: Path, base_path: str) -> dict[str, int]:
    if base_path and not re.fullmatch(r"/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", base_path):
        raise ValueError("Use a slash-prefixed base path without a trailing slash.")

    out = dashboard / "out"
    if not out.is_dir() or out.is_symlink() or out.is_junction():
        raise ValueError("Missing or linked static output directory.")
    out = out.resolve(strict=True)
    data = inventory(out / "data")
    if "index.json" not in data or data != inventory(dashboard / "public" / "data"):
        raise ValueError("The built data inventory or file digests differ from the projection.")
    procedural = dashboard / "public" / "data-v2"
    v2_count = 0
    if procedural.exists() or (out / "data-v2").exists():
        v2 = inventory(procedural)
        if "index.json" not in v2 or v2 != inventory(out / "data-v2"):
            raise ValueError("The procedural data inventory or digests differ from the projection.")
        v2_count = len(v2)

    files = []
    for file in sorted(out.rglob("*")):
        if file.is_symlink() or file.is_junction():
            raise ValueError(f"Linked entry in the static export: {file}")
        if file.is_file():
            files.append(file)
    pages = {file: Page(file) for file in files if file.suffix == ".html"}
    if out / "index.html" not in pages:
        raise ValueError("The static export has no overview page.")
    targets: set[tuple[Path, str]] = set()
    link_count = anchor_count = 0
    for file, page in pages.items():
        route = file.relative_to(out).as_posix()
        if file.name == "index.html":
            route = route.removesuffix("index.html")
        url = f"{ORIGIN}{base_path}/{route}"
        for link in page.links:
            target = urlsplit(urljoin(url, link))
            if target.scheme != "https" or target.netloc != "policyshift.invalid":
                raise ValueError(f"Nonlocal resource in {route or '/'}: {link}")
            path = unquote(target.path)
            if not path.startswith(f"{base_path}/"):
                raise ValueError(f"Link escapes the dashboard base path in {route or '/'}: {link}")
            local = (out / path.removeprefix(f"{base_path}/")).resolve()
            if local.is_relative_to(out) and local.is_dir():
                local = local / "index.html"
            if not local.is_relative_to(out) or not local.is_file():
                raise ValueError(f"Missing target in {route or '/'}: {link}")
            fragment = unquote(target.fragment)
            if fragment and (local not in pages or fragment not in pages[local].ids):
                raise ValueError(f"Missing anchor in {route or '/'}: {link}")
            targets.add((local, fragment))
            link_count += 1
            anchor_count += bool(fragment)
    return {
        "built_files": len(files),
        "built_bytes": sum(file.stat().st_size for file in files),
        "data_files": len(data) + v2_count,
        "html_documents": len(pages),
        "link_occurrences": link_count,
        "anchor_occurrences": anchor_count,
        "unique_targets": len(targets),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dashboard", type=Path, default=Path("dashboard"))
    parser.add_argument("--base-path", default="")
    args = parser.parse_args()
    try:
        result = inspect(args.dashboard, args.base_path)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Static release verification failed: {exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
