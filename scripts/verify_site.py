#!/usr/bin/env python3
"""Verify a built Jekyll site for broken assets, mixed content, and MathJax.

Scans all generated HTML pages under the target site directory to ensure:
- All local image, stylesheet, icon, and internal page links resolve.
- No insecure ``http://`` active or embedded resources exist.
- No malformed curly quotes appear inside ``<script>`` or ``<link>`` tags.
- No deprecated MathJax 2 or ``polyfill.io`` scripts are loaded.
- MathJax 3 is loaded if and only if a post sets ``usemathjax: true``.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import parser as html_parser
import pathlib
import re
import sys
from urllib import parse as urllib_parse


_FRONT_MATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_POST_FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-(.+)\.md$")
_USE_MATHJAX_RE = re.compile(r"^\s*usemathjax\s*:\s*true\s*$", re.MULTILINE)
_TAG_CURLY_QUOTE_RE = re.compile(
    r"<(?:script|link)\b[^>]*[“”][^>]*>", re.IGNORECASE
)
_NON_PATH_PREFIXES = ("#", "mailto:", "tel:", "javascript:", "data:")


class PageInspector(html_parser.HTMLParser):
    """HTML parser that collects resource and link URLs from a single page.

    Attributes:
        images: Collected ``src`` and ``data-src`` values from ``<img>`` tags.
        scripts: Collected ``src`` values from ``<script>`` tags.
        stylesheets: Collected ``href`` values from stylesheet/icon ``<link>``
            tags.
        links: Collected ``href`` values from ``<a>`` tags.
        iframes: Collected ``src`` values from ``<iframe>`` tags.
    """

    def __init__(self) -> None:
        super().__init__()
        self.images: list[str] = []
        self.scripts: list[str] = []
        self.stylesheets: list[str] = []
        self.links: list[str] = []
        self.iframes: list[str] = []

    def handle_starttag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        """Records asset and hyperlink attributes for relevant HTML tags."""
        attr_map = {key.lower(): (value or "") for key, value in attrs}
        tag_name = tag.lower()
        if tag_name == "img":
            for attr_name in ("src", "data-src"):
                attr_val = attr_map.get(attr_name, "").strip()
                if attr_val:
                    self.images.append(attr_val)
        elif tag_name == "script":
            src = attr_map.get("src", "").strip()
            if src:
                self.scripts.append(src)
        elif tag_name == "link":
            href = attr_map.get("href", "").strip()
            rel = attr_map.get("rel", "").lower()
            if href and ("stylesheet" in rel or "icon" in rel):
                self.stylesheets.append(href)
        elif tag_name == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self.links.append(href)
        elif tag_name == "iframe":
            src = attr_map.get("src", "").strip()
            if src:
                self.iframes.append(src)


def resolve_local_path(
    site_dir: pathlib.Path,
    html_file: pathlib.Path,
    raw_url: str,
) -> pathlib.Path | None:
    """Resolves a local URL to its expected filesystem path in the built site.

    Supports both directory index URLs (``/post/`` -> ``/post/index.html``) and
    GitHub Pages extensionless HTML URLs (``/about`` -> ``/about.html``).

    Args:
        site_dir: Root directory of the built Jekyll site.
        html_file: Path to the HTML file containing ``raw_url``.
        raw_url: The raw URL attribute value from HTML.

    Returns:
        The resolved local ``pathlib.Path``, or ``None`` if ``raw_url`` is an
        external URL, anchor fragment, or non-path scheme.
    """
    if raw_url.startswith(_NON_PATH_PREFIXES):
        return None
    parsed = urllib_parse.urlparse(raw_url)
    if parsed.scheme or parsed.netloc:
        return None

    clean_path = urllib_parse.unquote(parsed.path)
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


def parse_post_mathjax_expectations(repo_root: pathlib.Path) -> dict[str, bool]:
    """Reads post front matter to determine which posts enable MathJax.

    Args:
        repo_root: Root directory of the Jekyll repository containing
            ``_posts/``.

    Returns:
        A mapping from post slug to whether ``usemathjax: true`` is set.
    """
    expectations: dict[str, bool] = {}
    posts_dir = repo_root / "_posts"
    if not posts_dir.is_dir():
        return expectations

    for post_file in sorted(posts_dir.glob("*.md")):
        match = _POST_FILENAME_RE.match(post_file.name)
        if not match:
            continue
        slug = match.group(1)
        content = post_file.read_text(encoding="utf-8", errors="replace")
        front_matter_match = _FRONT_MATTER_RE.match(content)
        use_mathjax = bool(
            front_matter_match
            and _USE_MATHJAX_RE.search(front_matter_match.group(1))
        )
        expectations[slug] = use_mathjax
    return expectations


def _check_mathjax_hygiene(
    rel_path: str,
    html_file: pathlib.Path,
    site_dir: pathlib.Path,
    text: str,
    scripts: Sequence[str],
    mathjax_expectations: dict[str, bool],
) -> list[str]:
    """Verifies that MathJax loading matches a post's front matter."""
    errors: list[str] = []
    parts = html_file.relative_to(site_dir).parts
    if (
        len(parts) != 2
        or parts[1] != "index.html"
        or parts[0] not in mathjax_expectations
    ):
        return errors

    should_have_mathjax = mathjax_expectations[parts[0]]
    has_mathjax3 = any("mathjax@3" in script_src for script_src in scripts)
    has_inline_config = "inlineMath" in text and "['$', '$']" in text

    if should_have_mathjax:
        if not has_mathjax3:
            errors.append(
                f"{rel_path}: usemathjax is true but MathJax 3 script is"
                " missing"
            )
        if not has_inline_config:
            errors.append(
                f"{rel_path}: usemathjax is true but inlineMath $ config is"
                " missing"
            )
    elif has_mathjax3:
        errors.append(
            f"{rel_path}: usemathjax is not enabled but MathJax script was"
            " loaded"
        )
    return errors


def _inspect_html_file(
    html_file: pathlib.Path,
    site_dir: pathlib.Path,
    mathjax_expectations: dict[str, bool],
) -> tuple[list[str], int, int]:
    """Runs all verification checks on a single built HTML file.

    Args:
        html_file: Path to the HTML file to inspect.
        site_dir: Root directory of the built Jekyll site.
        mathjax_expectations: Mapping from post slug to expected MathJax state.

    Returns:
        A tuple ``(errors, image_count, link_count)``.
    """
    errors: list[str] = []
    rel_path = html_file.relative_to(site_dir).as_posix()
    text = html_file.read_text(encoding="utf-8", errors="replace")

    for bad_tag in _TAG_CURLY_QUOTE_RE.findall(text):
        errors.append(f"{rel_path}: curly quote in tag: {bad_tag}")

    inspector = PageInspector()
    inspector.feed(text)

    for src in inspector.images:
        if src.startswith("http://"):
            errors.append(f"{rel_path}: insecure http:// image: {src}")
            continue
        target = resolve_local_path(site_dir, html_file, src)
        if target is not None and not target.exists():
            errors.append(f"{rel_path}: missing local image '{src}'")

    for src in inspector.scripts:
        if src.startswith("http://"):
            errors.append(f"{rel_path}: insecure http:// script: {src}")
        if "cdn.mathjax.org" in src or "mathjax/2." in src:
            errors.append(f"{rel_path}: deprecated MathJax 2 script: {src}")
        if "polyfill.io" in src:
            errors.append(f"{rel_path}: defunct polyfill.io script: {src}")

    for href in inspector.stylesheets:
        if href.startswith("http://"):
            errors.append(
                f"{rel_path}: insecure http:// stylesheet/icon: {href}"
            )
            continue
        target = resolve_local_path(site_dir, html_file, href)
        if target is not None and not target.exists():
            errors.append(f"{rel_path}: missing local stylesheet/icon '{href}'")

    for src in inspector.iframes:
        if src.startswith("http://"):
            errors.append(f"{rel_path}: insecure http:// iframe: {src}")

    for href in inspector.links:
        target = resolve_local_path(site_dir, html_file, href)
        if target is not None and not target.exists():
            errors.append(f"{rel_path}: broken internal link '{href}'")

    errors.extend(
        _check_mathjax_hygiene(
            rel_path,
            html_file,
            site_dir,
            text,
            inspector.scripts,
            mathjax_expectations,
        )
    )
    return errors, len(inspector.images), len(inspector.links)


def verify_site(site_dir: pathlib.Path, repo_root: pathlib.Path) -> list[str]:
    """Verifies all built HTML pages in a Jekyll output directory.

    Args:
        site_dir: Root directory of the built Jekyll site.
        repo_root: Root directory of the Jekyll repository.

    Returns:
        A list of human-readable error strings; empty if all checks pass.
    """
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
            errors.append(
                f"Expected built post page missing: {slug}/index.html"
            )

    checked_images = 0
    checked_links = 0
    for html_file in html_files:
        file_errors, image_count, link_count = _inspect_html_file(
            html_file, site_dir, mathjax_expectations
        )
        errors.extend(file_errors)
        checked_images += image_count
        checked_links += link_count

    print(
        f"Checked {len(html_files)} HTML pages, {checked_images} image"
        f" references, and {checked_links} links in {site_dir}."
    )
    return errors


def main(argv: Sequence[str]) -> int:
    """Entry point for CLI site verification.

    Args:
        argv: Command-line arguments (optional site directory path).

    Returns:
        Process exit code: ``0`` on success, ``1`` if any checks fail.
    """
    site_arg = pathlib.Path(argv[0]) if argv else pathlib.Path("_site")
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    errors = verify_site(site_arg.resolve(), repo_root)
    if errors:
        print(f"\nFAIL: Found {len(errors)} issue(s):", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1
    print("PASS: All site checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
