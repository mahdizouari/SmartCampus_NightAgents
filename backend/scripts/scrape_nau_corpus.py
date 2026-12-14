"""Official polite web scraper for ISB (`isb.tn`), ISA (`isa.tn`), and NAU (`nau.tn`).

Follows the exact governance & cleanliness guarantees of `scrape_iit_tn.py`:
1. Checks `<host>/robots.txt` via `urllib.robotparser` BEFORE fetching any page.
2. Never bypasses, solves, or circumvents any CAPTCHA, Cloudflare Turnstile, or 403/429 block.
3. Rate-limits politely (`--delay 0.5` seconds between requests).
4. Discovers canonical pages via `sitemap_index.xml` / `wp-sitemap.xml` (`page-sitemap*.xml`).
5. Writes clean Markdown with YAML frontmatter and `manifest.json` for `corpus_indexer_service.py`.

Usage:
    python3 backend/scripts/scrape_nau_corpus.py
    python3 backend/scripts/scrape_nau_corpus.py --school isb
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("scrape_nau_corpus")

CORPUS_ROOT = Path(__file__).resolve().parents[1] / "data" / "corpus"
DEFAULT_USER_AGENT = "SmartCampusCorpusBot/1.0 (+https://nau.tn; academic-rag-indexing)"
MIN_BODY_CHARS = 95

CAPTCHA_MARKERS = (
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
    "verify you are human",
    "just a moment...",
    "attention required! | cloudflare",
)

SKIP_SLUG_PREFIXES = (
    "/wp-json",
    "/wp-admin",
    "/wp-content",
    "/cart",
    "/checkout",
    "/my-account",
    "/page-d-exemple",
    "/privacy-policy",
    "/politique-de-confidentialite",
    "/login",
    "/password-recovery",
    "/submissions",
    "/membres",
    "/clients",
    "/publier-une-offre-demploi",
    "/tableau-de-bord-des-offres-demploi",
    "/offres-demploi",
    "/youtube",
    "/post",
    "/test",
    "/progra",
    "/h",
    "/tv",
    "/isbtv",
    "/campus-3d",
    "/application-mobile",
)
SKIP_SLUG_SUBSTRINGS = ("trashed", "old", "2024", "-copy")


@dataclass(frozen=True)
class SchoolSiteConfig:
    school_code: str
    institution: str
    base_url: str
    sitemap_candidates: tuple[str, ...]


SCHOOL_SITES: dict[str, SchoolSiteConfig] = {
    "isb": SchoolSiteConfig(
        school_code="isb",
        institution="International School of Business (ISB Sfax — Groupe NAU)",
        base_url="https://isb.tn",
        sitemap_candidates=(
            "https://isb.tn/page-sitemap.xml",
            "https://isb.tn/sitemap_index.xml",
        ),
    ),
    "isa": SchoolSiteConfig(
        school_code="isa",
        institution="International School of Architecture (ISA Sfax — Groupe NAU)",
        base_url="https://isa.tn",
        sitemap_candidates=(
            "https://isa.tn/page-sitemap.xml",
            "https://isa.tn/sitemap_index.xml",
        ),
    ),
    "nau_common": SchoolSiteConfig(
        school_code="nau_common",
        institution="North American Private University (Groupe NAU Sfax)",
        base_url="https://nau.tn",
        sitemap_candidates=(
            "https://nau.tn/wp-sitemap-posts-page-1.xml",
            "https://nau.tn/wp-sitemap.xml",
        ),
    ),
}


class _MainTextExtractor(HTMLParser):
    """Lightweight deterministic HTML-to-Markdown extractor stripping nav/footer/scripts."""

    _SKIP_TAGS = {"script", "style", "noscript", "svg", "nav", "footer", "header", "aside"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        if tag_l == "title":
            self._in_title = True
        if tag_l in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if tag_l in {"h1", "h2", "h3", "h4"}:
            level = "#" * int(tag_l[1])
            self.chunks.append(f"\n\n{level} ")
        elif tag_l in {"p", "div", "section", "br", "tr"}:
            self.chunks.append("\n")
        elif tag_l == "li":
            self.chunks.append("\n- ")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == "title":
            self._in_title = False
        if tag_l in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if tag_l in {"h1", "h2", "h3", "h4", "p"}:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth > 0:
            return
        self.chunks.append(data)


def _check_not_blocked(resp: httpx.Response, url: str) -> None:
    if resp.status_code in {403, 429}:
        raise RuntimeError(f"Blocked with HTTP {resp.status_code} at {url}; aborting per policy.")
    lower = resp.text[:4000].lower()
    for marker in CAPTCHA_MARKERS:
        if marker in lower:
            raise RuntimeError(f"Anti-bot/CAPTCHA marker ({marker!r}) at {url}; aborting.")


def _fetch_text(client: httpx.Client, url: str) -> str:
    resp = client.get(url)
    _check_not_blocked(resp, url)
    resp.raise_for_status()
    return resp.text


def _parse_sitemap_urls(
    client: httpx.Client,
    site: SchoolSiteConfig,
    robot_parser: RobotFileParser,
) -> list[tuple[str, str | None]]:
    """Return list of (page_url, lastmod) from page sitemaps."""
    seen_sitemaps: set[str] = set()
    page_entries: list[tuple[str, str | None]] = []
    seen_urls: set[str] = set()

    def _walk_sitemap(sm_url: str) -> None:
        if sm_url in seen_sitemaps:
            return
        seen_sitemaps.add(sm_url)
        try:
            xml_text = _fetch_text(client, sm_url)
            root = ET.fromstring(xml_text)
        except Exception as exc:
            logger.warning("Skipping sitemap %s: %s", sm_url, exc)
            return

        ns_stripped_tag = root.tag.split("}")[-1].lower()
        if ns_stripped_tag == "sitemapindex":
            for child in root:
                loc_el = next((c for c in child if c.tag.split("}")[-1] == "loc"), None)
                if loc_el is not None and loc_el.text:
                    child_url = loc_el.text.strip()
                    # Prioritize pages & programs over blog news posts
                    if "post-sitemap" in child_url or "posts-post-" in child_url:
                        continue
                    _walk_sitemap(child_url)
        elif ns_stripped_tag == "urlset":
            for child in root:
                loc_el = next((c for c in child if c.tag.split("}")[-1] == "loc"), None)
                mod_el = next((c for c in child if c.tag.split("}")[-1] == "lastmod"), None)
                if loc_el is None or not loc_el.text:
                    continue
                page_url = loc_el.text.strip()
                parsed = urlparse(page_url)
                low_path = parsed.path.lower().rstrip("/")
                if any(low_path == p or low_path.startswith(p + "/") for p in SKIP_SLUG_PREFIXES):
                    continue
                if any(sub in low_path for sub in SKIP_SLUG_SUBSTRINGS):
                    continue
                if page_url in seen_urls:
                    continue
                if not robot_parser.can_fetch(DEFAULT_USER_AGENT, page_url):
                    continue
                seen_urls.add(page_url)
                lastmod = mod_el.text.strip() if (mod_el is not None and mod_el.text) else None
                page_entries.append((page_url, lastmod))

    for sm in site.sitemap_candidates:
        _walk_sitemap(sm)
        if page_entries:
            break

    if not any(u.rstrip("/") == site.base_url.rstrip("/") for u, _ in page_entries):
        page_entries.insert(0, (f"{site.base_url}/", None))
    return page_entries


def _html_to_title_and_md(raw_html: str) -> tuple[str, str]:
    parser = _MainTextExtractor()
    parser.feed(raw_html)
    title = html_lib.unescape("".join(parser.title_parts)).strip()
    title = re.sub(r"\s+", " ", title)
    raw_md = html_lib.unescape("".join(parser.chunks))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw_md.splitlines()]
    cleaned_lines: list[str] = []
    blank_run = 0
    for ln in lines:
        if not ln:
            blank_run += 1
            if blank_run <= 1:
                cleaned_lines.append("")
        else:
            blank_run = 0
            cleaned_lines.append(ln)
    body = "\n".join(cleaned_lines).strip()
    return title or "Page officielle NAU", body


def _slug_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return "accueil"
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "__", path).strip("_").lower()
    return slug[:90] or "page"


def _infer_doc_type(slug: str, title: str) -> str:
    low = f"{slug} {title}".lower()
    if any(k in low for k in ("admission", "inscription", "frais", "tarif", "bourse")):
        return "admission_rules"
    if any(
        k in low
        for k in (
            "licence",
            "master",
            "prepa",
            "ingenieur",
            "architecture",
            "formation",
            "programme",
            "bba",
            "mba",
        )
    ):
        return "programme"
    return "general_brochure"


def scrape_school(site: SchoolSiteConfig, delay: float) -> dict[str, Any]:
    out_dir = CORPUS_ROOT / site.school_code
    out_dir.mkdir(parents=True, exist_ok=True)

    robots_url = f"{site.base_url}/robots.txt"
    rp = RobotFileParser()
    headers = {"User-Agent": DEFAULT_USER_AGENT}

    with httpx.Client(timeout=20.0, follow_redirects=True, headers=headers) as client:
        robots_txt = _fetch_text(client, robots_url)
        rp.parse(robots_txt.splitlines())
        pages = _parse_sitemap_urls(client, site, rp)
        logger.info("[%s] Discovered %d candidate URLs", site.school_code, len(pages))

        manifest_docs: list[dict[str, Any]] = []
        seen_body_hashes: set[str] = set()
        now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        for idx, (page_url, lastmod) in enumerate(pages):
            if idx > 0 and delay > 0:
                time.sleep(delay)
            try:
                html_text = _fetch_text(client, page_url)
            except Exception as exc:
                logger.warning("[%s] Failed %s: %s", site.school_code, page_url, exc)
                continue

            title, body = _html_to_title_and_md(html_text)
            if len(body) < MIN_BODY_CHARS:
                continue
            body_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
            if body_sha256 in seen_body_hashes:
                continue
            seen_body_hashes.add(body_sha256)

            slug = _slug_from_url(page_url)
            file_name = f"{slug}.md"
            code = f"{site.school_code.upper()}-WEB-{slug.upper()[:48]}"
            doc_type = _infer_doc_type(slug, title)

            md_content = (
                "---\n"
                f"code: {code}\n"
                f"title: {json.dumps(title, ensure_ascii=False)}\n"
                f"source_url: {json.dumps(page_url)}\n"
                f"scraped_at: {json.dumps(now_iso)}\n"
                f"lastmod: {json.dumps(lastmod or now_iso)}\n"
                f"school: {site.school_code}\n"
                f"doc_type: {doc_type}\n"
                f"sha256: {body_sha256}\n"
                "---\n\n"
                f"# {title}\n\n"
                f"{body}\n"
            )
            (out_dir / file_name).write_text(md_content, encoding="utf-8")
            full_sha = hashlib.sha256(md_content.encode("utf-8")).hexdigest()
            manifest_docs.append(
                {
                    "code": code,
                    "slug": slug,
                    "file_name": file_name,
                    "title": title,
                    "source_url": page_url,
                    "scraped_at": now_iso,
                    "lastmod": lastmod or now_iso,
                    "school": site.school_code,
                    "doc_type": doc_type,
                    "target_program_code": None,
                    "body_sha256": body_sha256,
                    "sha256": full_sha,
                    "char_count": len(body),
                    "word_count": len(body.split()),
                }
            )

    manifest = {
        "institution": site.institution,
        "base_url": site.base_url,
        "robots_url": robots_url,
        "sitemap_url": site.sitemap_candidates[0],
        "parser_backend": "html.parser",
        "total_documents": len(manifest_docs),
        "documents": manifest_docs,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    logger.info("[%s] Saved %d documents to %s", site.school_code, len(manifest_docs), out_dir)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Scrape official ISB, ISA, and NAU websites.")
    parser.add_argument("--school", action="append", choices=list(SCHOOL_SITES.keys()))
    parser.add_argument("--delay", type=float, default=0.5)
    args = parser.parse_args()

    targets = args.school or list(SCHOOL_SITES.keys())
    for school_code in targets:
        scrape_school(SCHOOL_SITES[school_code], delay=args.delay)


if __name__ == "__main__":
    main()
