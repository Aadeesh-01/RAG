"""
What search engines see: only the landing page (/) is meant to be indexed.

  GET /robots.txt     allows /, keeps /app, /login, shared answers and /api/ out
  GET /sitemap.xml    one URL, the home page, with the build date as <lastmod> when known
  GET /               index.html with its head filled in for this site: canonical, og:url,
                      og:image, the JSON-LD block, the optional Google verification meta, and
                      content-hashed stylesheet URLs (cached for a year)
  GET /index.html     301 to /

The base URL is CODERAG_PUBLIC_URL, else the request's own base URL (local runs).
noindex_path() and cache_control() are the rules the middleware applies to every response.
"""

import hashlib
import html
import json
import os
import re
from xml.sax.saxutils import escape as xml_escape

from fastapi import Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

GITHUB_REPO = "https://github.com/Aadeesh-01/RAG"
PLACEHOLDER = "<!--seo-->"
OG_IMAGE = "og-image.png"
# the stylesheets the landing page links: served as name.css?v=<hash of their content>
VERSIONED = ("styles.css", "site.css")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:\d{2}))?$")

# never indexed: the app, sign-in, shared answers, the API and its docs, and any page by its file name
NOINDEX_PREFIXES = ("/app", "/login", "/answer", "/a/", "/api/", "/docs", "/redoc", "/openapi.json")
# long-lived files; pages, scripts and stylesheets are revalidated instead (RevalidateFrontend)
STATIC_SUFFIXES = (".png", ".webp", ".jpg", ".jpeg", ".svg", ".ico", ".woff2", ".woff")
YEAR = "public, max-age=31536000, immutable"
WEEK = "public, max-age=604800"
DAY = "public, max-age=86400"


def base_url(public_url, request):
    """The site's origin and path prefix, no trailing slash: PUBLIC_URL, else this request's."""
    return (public_url or str(request.base_url)).rstrip("/")


def noindex_path(path):
    """True for responses that must carry X-Robots-Tag: noindex (everything but the landing page's)."""
    if path == "/" or path in ("/robots.txt", "/sitemap.xml"):
        return False
    return path.startswith(NOINDEX_PREFIXES) or path.endswith(".html")


def robots_txt(base):
    return "\n".join([
        "User-agent: *",
        "Allow: /$",
        "Disallow: /app",
        "Disallow: /login",
        "Disallow: /answer",
        "Disallow: /a/",
        "Disallow: /api/",
        "",
        f"Sitemap: {base}/sitemap.xml",
        "",
    ])


def lastmod(build_date):
    """The build date as a W3C date(-time), or None when unset or not one."""
    value = (build_date or "").strip()
    return value if DATE.match(value) else None


def sitemap_xml(base, build_date=""):
    when = lastmod(build_date)
    entry = f"    <loc>{xml_escape(base + '/')}</loc>\n" + (f"    <lastmod>{when}</lastmod>\n" if when else "")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"  <url>\n{entry}  </url>\n"
            "</urlset>\n")


class Assets:
    """Content hashes of the landing page's stylesheets, recomputed when a file changes."""

    def __init__(self, frontend_dir):
        self.dir = frontend_dir
        self.seen = {}                                   # name -> (mtime_ns, size, hash)

    def version(self, name):
        path = os.path.join(self.dir, name)
        try:
            st = os.stat(path)
        except OSError:
            return None
        hit = self.seen.get(name)
        if hit and hit[:2] == (st.st_mtime_ns, st.st_size):
            return hit[2]
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()[:12]
        self.seen[name] = (st.st_mtime_ns, st.st_size, digest)
        return digest


def cache_control(path, query, assets):
    """
    Cache-Control for a frontend file, or None to leave the response's own:
    a stylesheet asked for at its current content hash (?v=) for a year; images and
    fonts for a week; robots.txt and the sitemap for a day.
    """
    name = path.lstrip("/")
    if name in VERSIONED and assets is not None:
        current = assets.version(name)
        if current and f"v={current}" in query.split("&"):
            return YEAR
        return None
    if path.endswith(STATIC_SUFFIXES):
        return WEEK
    if path in ("/robots.txt", "/sitemap.xml"):
        return DAY
    return None


def head_tags(base, settings):
    """The tags only the server can write: they carry the site's own URL (and the optional verification)."""
    url = base + "/"
    image = f"{base}/{OG_IMAGE}"
    ld = {
        "@context": "https://schema.org",
        "@type": "SoftwareApplication",
        "name": "coderag",
        "description": ("Ask questions about a codebase. Every answer cites the exact functions and lines "
                        "it came from, found by search and the call graph."),
        "applicationCategory": "DeveloperApplication",
        "operatingSystem": "Web",
        "url": url,
        "image": image,
        "offers": {"@type": "Offer", "price": "0", "priceCurrency": "USD"},
        "sameAs": [GITHUB_REPO],
    }
    # a data block, never run; "</" escaped so no value can close the script element
    data = json.dumps(ld, ensure_ascii=False, indent=2).replace("</", "<\\/")
    a = lambda value: html.escape(value, quote=True)       # noqa: E731
    tags = [
        f'<link rel="canonical" href="{a(url)}">',
        f'<meta property="og:url" content="{a(url)}">',
        f'<meta property="og:image" content="{a(image)}">',
        '<meta property="og:image:width" content="1200">',
        '<meta property="og:image:height" content="630">',
        '<meta property="og:image:alt" content="coderag: a question about a codebase, its cited answer and the call graph that found it">',
        f'<meta name="twitter:image" content="{a(image)}">',
    ]
    if settings.google_site_verification:
        tags.append(f'<meta name="google-site-verification" content="{a(settings.google_site_verification)}">')
    tags.append(f'<script type="application/ld+json">\n{data}\n  </script>')
    return "\n  ".join(tags)


def render_home(template, base, settings, assets):
    """index.html for this site: the head tags in place of <!--seo-->, the stylesheets at their content hash."""
    page = template.replace(PLACEHOLDER, head_tags(base, settings), 1)
    for name in VERSIONED:
        version = assets.version(name)
        if version:
            page = page.replace(f'href="{name}"', f'href="{name}?v={version}"')
    return page


def install(app, settings, frontend_dir, assets=None):
    """Add /robots.txt, /sitemap.xml, / and /index.html (before the static mount, which they take precedence over)."""
    assets = assets or Assets(frontend_dir)
    index = os.path.join(frontend_dir, "index.html")

    @app.get("/robots.txt", include_in_schema=False)
    def robots(request: Request):
        return PlainTextResponse(robots_txt(base_url(settings.public_url, request)), headers={"Cache-Control": DAY})

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap(request: Request):
        return Response(sitemap_xml(base_url(settings.public_url, request), settings.build_date),
                        media_type="application/xml", headers={"Cache-Control": DAY})

    @app.get("/", include_in_schema=False)
    def home(request: Request):
        with open(index, encoding="utf-8") as f:
            body = render_home(f.read(), base_url(settings.public_url, request), settings, assets)
        etag = '"' + hashlib.sha256(body.encode("utf-8")).hexdigest()[:20] + '"'
        if etag in request.headers.get("if-none-match", ""):
            return Response(status_code=304, headers={"ETag": etag})
        return HTMLResponse(body, headers={"ETag": etag})

    @app.get("/index.html", include_in_schema=False)
    def index_html(request: Request):
        query = request.url.query
        return RedirectResponse("/" + (f"?{query}" if query else ""), status_code=301)

    return assets
