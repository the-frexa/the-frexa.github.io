#!/usr/bin/env python3
"""Verify built Jekyll site for broken assets, mixed content, and MathJax hygiene."""

from __future__ import annotations

import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse


FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
TAG_CURLY_QUOTE_RE = re.compile(r"<(?:script|link)\b[^>]*[“”][^>]*>", re.IGNORECASE)


class PageInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.images: list[str] = []
        self.scripts: list[str] = []
        self.stylesheets: list[str] = []
        self.links: list[str] = []
        self.iframes: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "img":
            for key in ("src", "data-src"):
                val = attr_map.get(key, "").strip()
                if val:
                    self.images.append(val)
        elif t == "script":
            src = attr_map.get("src", "").strip()
            if src:
                self.scripts.append(src)
        elif t == "link":
            href = attr_map.get("href", "").strip()
            rel = attr_map.get("rel", "").lower()
            if href and ("stylesheet" in rel or "icon" in rel):
                self.stylesheets.append(href)
        elif t == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self.links.append(href)
        elif t == "iframe":
            src = attr_map.get("src", "").strip()
            if src:
                self.iframes.append(src)


def resolve_local_path(site_dir: Path, html_file: Path, raw_url: str) -> Path | None:
    """Return resolved filesystem path for a local URL, or None if external/non-path."""
    if raw_url.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
        return None
    parsed = urlparse(raw_url)
    if parsed.scheme or parsed.netloc:
        return None

    clean_path = unquote(parsed.path)
    if not clean_path:
        return None

    if clean_path.startswith("/"):
        candidate = site_dir / clean_path.lstrip("/")
    else:
        candidate = html_file.parent / clean_path

    if candidate.is_dir():
        return candidate / "index.html"
    if not candidate.exists() and not candidate.suffix:
        html_candidate = candidate.with_suffix(".html")
        if html_candidate.is_file():
            return html_candidate
    return candidate


def parse_post_mathjax_expectations(repo_root: Path) -> dict[str, bool]:
    """Map post slug -> whether front matter sets usemathjax: true."""
    expectations: dict[str, bool] = {}
    posts_dir = repo_root / "_posts"
    if not posts_dir.is_dir():
        return expectations

    for post_file in sorted(posts_dir.glob("*.md")):
        match = re.match(r"^\d{4}-\d{2}-\d{2}-(.+)\.md$", post_file.name)
        if not match:
            continue
        slug = match.group(1)
        content = post_file.read_text(encoding="utf-8", errors="replace")
        fm_match = FRONT_MATTER_RE.match(content)
        use_mathjax = False
        if fm_match:
            fm = fm_match.group(1)
            if re.search(r"^\s*usemathjax\s*:\s*true\s*$", fm, re.MULTILINE):
                use_mathjax = True
        expectations[slug] = use_mathjax
    return expectations


def verify_site(site_dir: Path, repo_root: Path) -> list[str]:
    errors: list[str] = []

    if not site_dir.is_dir():
        return [f"Site directory does not exist: {site_dir}"]

    html_files = sorted(site_dir.rglob("*.html"))
    if not html_files:
        return [f"No HTML files found in {site_dir}"]

    mathjax_expectations = parse_post_mathjax_expectations(repo_root)
    for slug in mathjax_expectations:
        expected_page = site_dir / slug / "index.html"
        if not expected_page.is_file():
            errors.append(f"Expected built post page missing: {slug}/index.html")

    checked_images = 0
    checked_links = 0

    for html_file in html_files:
        rel_path = html_file.relative_to(site_dir).as_posix()
        text = html_file.read_text(encoding="utf-8", errors="replace")

        # 1. Check for curly quotes inside <script> or <link> tags
        for bad_tag in TAG_CURLY_QUOTE_RE.findall(text):
            errors.append(f"{rel_path}: curly quote in tag: {bad_tag}")

        inspector = PageInspector()
        inspector.feed(text)

        # 2. Check images (no http:// mixed content, all local images exist)
        for src in inspector.images:
            checked_images += 1
            if src.startswith("http://"):
                errors.append(f"{rel_path}: insecure http:// image: {src}")
                continue
            target = resolve_local_path(site_dir, html_file, src)
            if target is not None and not target.exists():
                errors.append(f"{rel_path}: missing local image '{src}'")

        # 3. Check scripts & stylesheets for mixed content or deprecated CDNs
        for src in inspector.scripts:
            if src.startswith("http://"):
                errors.append(f"{rel_path}: insecure http:// script: {src}")
            if "cdn.mathjax.org" in src or "mathjax/2." in src:
                errors.append(f"{rel_path}: deprecated MathJax 2 script: {src}")
            if "polyfill.io" in src:
                errors.append(f"{rel_path}: defunct polyfill.io script: {src}")

        for href in inspector.stylesheets:
            if href.startswith("http://"):
                errors.append(f"{rel_path}: insecure http:// stylesheet/icon: {href}")
                continue
            target = resolve_local_path(site_dir, html_file, href)
            if target is not None and not target.exists():
                errors.append(f"{rel_path}: missing local stylesheet/icon '{href}'")

        for src in inspector.iframes:
            if src.startswith("http://"):
                errors.append(f"{rel_path}: insecure http:// iframe: {src}")

        # 4. Check internal local links resolve
        for href in inspector.links:
            checked_links += 1
            target = resolve_local_path(site_dir, html_file, href)
            if target is not None and not target.exists():
                errors.append(f"{rel_path}: broken internal link '{href}'")

        # 5. Check MathJax inclusion matches post front matter
        parts = html_file.relative_to(site_dir).parts
        if len(parts) == 2 and parts[1] == "index.html" and parts[0] in mathjax_expectations:
            slug = parts[0]
            should_have_mathjax = mathjax_expectations[slug]
            has_mathjax3 = any("mathjax@3" in s for s in inspector.scripts)
            has_inline_config = "inlineMath" in text and "['$', '$']" in text
            if should_have_mathjax:
                if not has_mathjax3:
                    errors.append(f"{rel_path}: usemathjax is true but MathJax 3 script is missing")
                if not has_inline_config:
                    errors.append(f"{rel_path}: usemathjax is true but inlineMath $ config is missing")
            else:
                if has_mathjax3:
                    errors.append(f"{rel_path}: usemathjax is not enabled but MathJax script was loaded")

    print(
        f"Checked {len(html_files)} HTML pages, {checked_images} image references, "
        f"and {checked_links} links in {site_dir}."
    )
    return errors


def main() -> int:
    site_arg = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("_site")
    repo_root = Path(__file__).resolve().parent.parent
    errors = verify_site(site_arg.resolve(), repo_root)
    if errors:
        print(f"\nFAIL: Found {len(errors)} issue(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print("PASS: All site checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
