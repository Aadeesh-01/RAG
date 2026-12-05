"""Search engines see the landing page only: robots.txt, the sitemap, the landing page's head, noindex everywhere else."""

import json
import os
import re
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest

pytest.importorskip("fastapi")

from coderag.web import seo  # noqa: E402
from coderag.web.settings import Settings  # noqa: E402
from test_web import make_client  # noqa: E402

SITE = "https://coderag.example-env.eastasia.azurecontainerapps.io"
FRONTEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend")
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


@pytest.fixture
def site(sample_repo):
    c, _ = make_client(sample_repo, public_url=SITE, trusted_proxy_hops=1, build_date="2026-11-30")
    return c


@pytest.fixture
def local(sample_repo):
    c, _ = make_client(sample_repo)                 # no PUBLIC_URL: the request's own address
    return c


class Page(HTMLParser):
    """The bits of a page these tests read: meta/link tags, headings, JSON-LD, local references."""

    def __init__(self):
        super().__init__()
        self.meta, self.links, self.headings, self.refs, self.ld = {}, {}, [], [], []
        self._ld = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            self.meta.setdefault(a.get("property") or a.get("name"), []).append(a.get("content"))
        if tag == "link" and a.get("rel"):
            self.links.setdefault(a["rel"], []).append(a.get("href"))
        if re.fullmatch(r"h[1-6]", tag):
            self.headings.append(int(tag[1]))
        if tag == "script" and a.get("type") == "application/ld+json":
            self._ld = ""
        for key in ("href", "src"):
            if a.get(key):
                self.refs.append(a[key])

    def handle_data(self, data):
        if self._ld is not None:
            self._ld += data

    def handle_endtag(self, tag):
        if tag == "script" and self._ld is not None:
            self.ld.append(json.loads(self._ld))
            self._ld = None


def parse(html):
    page = Page()
    page.feed(html)
    return page


# ── robots.txt ────────────────────────────────────────────────────────────
def test_robots_allows_the_home_page_and_keeps_the_rest_out(site):
    r = site.get("/robots.txt")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "max-age=86400" in r.headers["cache-control"]
    lines = r.text.splitlines()
    assert lines[:2] == ["User-agent: *", "Allow: /$"]
    for path in ("/app", "/login", "/answer", "/a/", "/api/"):
        assert f"Disallow: {path}" in lines
    assert f"Sitemap: {SITE}/sitemap.xml" in lines
    assert "x-robots-tag" not in r.headers


def test_robots_uses_the_request_address_without_public_url(local):
    assert "Sitemap: http://testserver/sitemap.xml" in local.get("/robots.txt").text


def test_robots_never_blocks_what_the_home_page_loads(site):
    disallowed = [line.split(": ", 1)[1] for line in site.get("/robots.txt").text.splitlines() if line.startswith("Disallow: ")]
    assets = [ref for ref in parse(site.get("/").text).refs
              if not urlsplit(ref).scheme and not ref.startswith(("#", "data:")) and not ref.startswith(("/app", "/login"))]
    names = {a.split("?")[0] for a in assets}
    assert {"styles.css", "site.css", "tokens.css", "base.css", "home.js"} <= names, names
    for asset in assets:
        path = "/" + asset.lstrip("/").split("?")[0]
        assert not any(path.startswith(rule) for rule in disallowed), path


# ── sitemap.xml ───────────────────────────────────────────────────────────
def test_sitemap_lists_the_home_page_only(site):
    r = site.get("/sitemap.xml")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(r.content)
    assert root.tag == f"{SITEMAP_NS}urlset"
    urls = root.findall(f"{SITEMAP_NS}url")
    assert [u.find(f"{SITEMAP_NS}loc").text for u in urls] == [f"{SITE}/"]
    assert urls[0].find(f"{SITEMAP_NS}lastmod").text == "2026-11-30"
    # the schema's order and nothing else: loc, then lastmod
    assert [child.tag for child in urls[0]] == [f"{SITEMAP_NS}loc", f"{SITEMAP_NS}lastmod"]


def test_sitemap_leaves_out_an_unknown_or_bad_build_date(local):
    root = ET.fromstring(local.get("/sitemap.xml").content)
    [url] = root.findall(f"{SITEMAP_NS}url")
    assert url.find(f"{SITEMAP_NS}loc").text == "http://testserver/"
    assert url.find(f"{SITEMAP_NS}lastmod") is None
    assert seo.lastmod("yesterday") is None and seo.lastmod("2026-11-30T10:00:00Z") == "2026-11-30T10:00:00Z"
    assert "<lastmod>" not in seo.sitemap_xml("https://x.example", "<b>")


# ── the landing page ──────────────────────────────────────────────────────
def test_home_page_has_canonical_og_and_twitter_tags_and_no_noindex(site):
    r = site.get("/", follow_redirects=False)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "x-robots-tag" not in r.headers
    page = parse(r.text)
    assert page.links["canonical"] == [f"{SITE}/"]
    assert page.meta["og:url"] == [f"{SITE}/"]
    assert page.meta["og:image"] == [f"{SITE}/og-image.png"] and page.meta["twitter:image"] == [f"{SITE}/og-image.png"]
    assert page.meta["og:type"] == ["website"] and page.meta["twitter:card"] == ["summary_large_image"]
    assert page.meta["og:title"][0] and page.meta["og:description"][0]
    assert "robots" not in page.meta and "noindex" not in r.text
    assert "google-site-verification" not in page.meta
    assert seo.PLACEHOLDER not in r.text


def test_home_page_json_ld_describes_the_app(site):
    [ld] = parse(site.get("/").text).ld
    assert ld["@type"] == "SoftwareApplication" and ld["name"] == "coderag"
    assert ld["applicationCategory"] == "DeveloperApplication" and ld["operatingSystem"] == "Web"
    assert ld["url"] == f"{SITE}/" and ld["offers"]["price"] == "0"
    assert ld["sameAs"] == ["https://github.com/Aadeesh-01/RAG"]
    assert ld["description"]


def test_home_page_has_one_h1_and_headings_in_order(site):
    levels = parse(site.get("/").text).headings
    assert levels.count(1) == 1 and levels[0] == 1
    assert all(b <= a + 1 for a, b in zip(levels, levels[1:])), levels


def test_home_page_answers_directly_and_index_html_moves_once(site):
    assert site.get("/", follow_redirects=False).status_code == 200
    r = site.get("/index.html?repo=requests", follow_redirects=False)
    assert r.status_code == 301 and r.headers["location"] == "/?repo=requests"
    assert site.get("/index.html", follow_redirects=False).headers["location"] == "/"


def test_everything_the_home_page_references_resolves(site):
    for ref in parse(site.get("/").text).refs:
        parts = urlsplit(ref)
        if parts.scheme or ref.startswith(("#", "data:")):
            continue
        path = "/" + ref.lstrip("/")
        assert site.get(path).status_code == 200, path
    assert site.get("/og-image.png").status_code == 200


def test_og_image_is_a_1200_by_630_png_under_150_kb():
    with open(os.path.join(FRONTEND, "og-image.png"), "rb") as f:
        data = f.read()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert (int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")) == (1200, 630)
    assert len(data) <= 150 * 1024


def test_home_page_revalidates_with_an_etag(site):
    r = site.get("/")
    again = site.get("/", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


# ── noindex everywhere else ───────────────────────────────────────────────
@pytest.mark.parametrize("path", ["/app", "/login", "/answer", "/a/no-such-share", "/api/health", "/api/demos", "/app.html"])
def test_everything_but_the_home_page_says_noindex(site, path):
    assert site.get(path).headers.get("x-robots-tag") == "noindex", path


def test_app_page_has_the_noindex_meta():
    with open(os.path.join(FRONTEND, "app.html"), encoding="utf-8") as f:
        assert parse(f.read()).meta.get("robots") == ["noindex"]


@pytest.mark.parametrize("path", ["/", "/robots.txt", "/sitemap.xml", "/styles.css", "/og-image.png"])
def test_the_home_page_and_its_files_are_not_noindexed(site, path):
    assert "x-robots-tag" not in site.get(path).headers, path


# ── Google Search Console's verification ──────────────────────────────────
def test_verification_meta_only_when_set_and_only_on_the_home_page(sample_repo):
    c, _ = make_client(sample_repo, google_site_verification='tok"en<1>')
    page = parse(c.get("/").text)
    assert page.meta["google-site-verification"] == ['tok"en<1>']          # escaped in the HTML, intact when parsed
    assert 'content="tok&quot;en&lt;1&gt;"' in c.get("/").text
    for path in ("/app", "/login"):
        assert "google-site-verification" not in c.get(path).text
    assert Settings.from_env({"CODERAG_GOOGLE_SITE_VERIFICATION": "abc"}).google_site_verification == "abc"
    assert Settings.from_env({"CODERAG_BUILD_DATE": "2026-11-30"}).build_date == "2026-11-30"


# ── speed: compression and caching ────────────────────────────────────────
def test_pages_and_stylesheets_are_compressed(site):
    for path in ("/", "/styles.css", "/app"):
        r = site.get(path, headers={"Accept-Encoding": "gzip"})
        assert r.headers.get("content-encoding") == "gzip", path


def test_hashed_stylesheets_are_cached_a_year_the_rest_revalidated(site):
    href = next(ref for ref in parse(site.get("/").text).links["stylesheet"] if ref.startswith("styles.css?v="))
    assert site.get("/" + href).headers["cache-control"] == "public, max-age=31536000, immutable"
    assert site.get("/styles.css?v=stale").headers["cache-control"] == "no-cache"
    assert site.get("/styles.css").headers["cache-control"] == "no-cache"
    assert site.get("/").headers["cache-control"] == "no-cache"
    assert site.get("/home.js").headers["cache-control"] == "no-cache"
    assert site.get("/og-image.png").headers["cache-control"] == "public, max-age=604800"
