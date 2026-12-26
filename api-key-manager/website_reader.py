"""Connect Website (2026-10-03): read a business's own public website so its AI
can answer from it.

Connect only checks the website can be reached (reads nothing):
    /usr/bin/python3 website_reader.py --check example.com     (prints JSON)
Run by the portal when Sync now is clicked:
    /usr/bin/python3 website_reader.py --tenant 123
and hourly by cron for scheduled re-reads (daily / weekly / monthly — paid plans):
    /usr/bin/python3 website_reader.py --due

Each readable page becomes a documents row (type 'page', id site-<tenant>-<hash>)
with its web address, so the AI can answer from it and link to it. Menus,
headers, footers and cookie notices are stripped; product, cart, checkout and
login pages are skipped (products come from the catalogue / WooCommerce sync).
A business without a shop plugin or product list can switch on "read products"
(website_sources.read_products, 2026-10-18): product pages are then read too
and saved as products, with price and stock from the page's own shop data.
Pages the business removed stay removed. At most MAX_PAGES pages.
Embeddings are added by phixtra-data-sync/re_embed_worker.py, started at the end.
"""
import argparse
import hashlib
import ipaddress
import os
import re
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, urldefrag
from urllib import robotparser

import psycopg2
import psycopg2.extras
import requests
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

MAX_PAGES = int(os.getenv("WEBSITE_READER_MAX_PAGES", "100"))
MAX_CANDIDATES = 400            # addresses looked at to find MAX_PAGES readable pages
MAX_PRODUCT_PAGES = int(os.getenv("WEBSITE_READER_MAX_PRODUCTS", "300"))   # with read products on
MAX_CANDIDATES_PRODUCTS = 1000
PAGE_TIMEOUT_MS = 30000
# Websites with a firewall allow PhiXtra by these two (Help › Website & Firewall guide).
READER_NAME = "PhiXtraWebsiteReader"
READER_IP = os.getenv("WEBSITE_READER_PUBLIC_IP", "185.180.220.227")
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/126.0 Safari/537.36 PhiXtraWebsiteReader/1.0 (+https://phixtra.com)")
ROBOTS_UA = "PhiXtraWebsiteReader"
FREQ_DAYS = {"daily": 1, "weekly": 7, "monthly": 30}   # 'manual' = only when Sync now is clicked
STALE_READING = timedelta(minutes=45)   # a run that died: let the next one start

SKIP_PATH = re.compile(
    r"/(cart|basket|checkout|my-account|account|login|log-in|signin|sign-in|register|signup|sign-up|"
    r"wp-admin|wp-login\.php|admin|wp-json|feed|xmlrpc\.php|search|tag|author|category|page/\d+)(/|$)", re.I)
PRODUCT_PATH = re.compile(
    r"/(product|products|product-page|product-category|item|items|shop/p|collections/[^/]+/products)(/|$)", re.I)
SKIP_QUERY = re.compile(r"(add-to-cart|add_to_cart|replytocom|wc-ajax|orderby=|filter_|min_price|max_price|(^|&)s=|share=|nb=|utm_|fbclid|gclid|amp=|(^|&)p=\d)", re.I)
SKIP_EXT = re.compile(r"\.(pdf|jpe?g|png|gif|webp|svg|ico|zip|rar|mp4|mp3|mov|avi|docx?|xlsx?|pptx?|csv|xml|json|js|css|woff2?|ttf)$", re.I)

# Runs in the page: remove what repeats on every page, return the main text.
EXTRACT_JS = r"""
() => {
  // NB: never remove [aria-hidden=true] — a popup marks the whole page behind
  // it hidden (phixtra.com, 2026-10-03), which emptied the page.
  const kill = 'script,style,noscript,svg,iframe,template,nav,header,footer,aside,form,' +
               '[role=navigation],[role=banner],[role=contentinfo],[role=dialog],' +
               '.menu,.nav,.navbar,.site-header,.site-footer,.breadcrumb,.breadcrumbs,.sidebar,.widget-area,' +
               '.elementor-location-header,.elementor-location-footer,#header,#footer,#masthead,#colophon,' +
               '[id^="phixtra-welcome"],[id^="phixtra-chat"],[class*="phixtra-widget"],[class*="phixtra-chat"],[class*="phixtra-msg"],' +
               // PhiXtra AI plugin chat bubble (ids phixaish-…) + breadcrumb trails ("Home / Digital /"), 2026-10-03
               '[id^="phixaish"],[class*="phixaish"],[class*="breadcrumb"],.woocommerce-breadcrumb,[aria-label="breadcrumb" i],[aria-label="breadcrumbs" i]';
  const doc = document.cloneNode(true);
  doc.querySelectorAll(kill).forEach(e => e.remove());
  doc.querySelectorAll('[id],[class]').forEach(e => {
    const k = ((e.id || '') + ' ' + (typeof e.className === 'string' ? e.className : '')).toLowerCase();
    if (/(cookie|consent|gdpr|newsletter-popup|chat-widget)/.test(k)) e.remove();
  });
  // The main content is the candidate box holding the most text (the first
  // <article> can be a "related posts" card); none big enough → whole page.
  const bodyLen = (doc.body.innerText || doc.body.textContent || '').length;
  let main = null, best = 0;
  doc.querySelectorAll('main, [role=main], article, #content, .site-content, #main, .entry-content, .post-content, .page-content, #page-wrap').forEach(e => {
    const n = (e.innerText || e.textContent || '').length;
    if (n > best) { best = n; main = e; }
  });
  if (!main || best < bodyLen * 0.35) main = doc.body;
  let product = false;
  document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
    if (/"@type"\s*:\s*"Product"/.test(s.textContent || '')) product = true;
  });
  const og = document.querySelector('meta[property="og:type"]');
  if (og && /product/i.test(og.content || '')) product = true;
  // Price and stock from the page's own shop data (schema.org Product), if any.
  let offer = null;
  const walk = (o) => {
    if (!o || typeof o !== 'object' || offer) return;
    if (Array.isArray(o)) { o.forEach(walk); return; }
    const t = [].concat(o['@type'] || []).join(' ');
    if (/Product/.test(t) && o.offers) {
      const f = [].concat(o.offers)[0] || {};
      offer = { price: f.price || f.lowPrice || (f.priceSpecification || {}).price || null,
                currency: f.priceCurrency || (f.priceSpecification || {}).priceCurrency || null,
                availability: f.availability || null };
      return;
    }
    Object.values(o).forEach(walk);
  };
  document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
    try { walk(JSON.parse(s.textContent || '')); } catch (e) {}
  });
  const links = Array.from(document.querySelectorAll('a[href]')).map(a => a.href);
  return {
    title: (document.title || '').trim(),
    h1: ((document.querySelector('h1') || {}).innerText || '').trim(),
    text: main ? (main.innerText || main.textContent || '') : '',
    login: !!document.querySelector('input[type=password]'),
    product: product,
    offer: offer,
    links: links,
  };
}
"""

# ── Reading what a visitor actually sees (2026-11-22) ───────────────────────
# EXTRACT_JS reads a detached copy of the page, which has no layout: hidden
# text comes along and words from different boxes run together. On a page
# with switches (UK £ / International $, Monthly / Yearly, B2B / Retail …)
# every hidden price ended up glued together ("£249$330£212$281") and the AI
# couldn't tell which price was which (phixtra.com/pricing). So information
# pages are now read in the real page: only visible text, with real line
# breaks, once per switch choice, plus hidden text no choice ever shows
# (collapsed answers and the like).
LIVE_SETUP_JS = r"""
() => {
  const kill = 'script,style,noscript,svg,iframe,template,nav,header,footer,aside,form,' +
               '[role=navigation],[role=banner],[role=contentinfo],[role=dialog],' +
               '.menu,.nav,.navbar,.site-header,.site-footer,.breadcrumb,.breadcrumbs,.sidebar,.widget-area,' +
               '.elementor-location-header,.elementor-location-footer,#header,#footer,#masthead,#colophon,' +
               '[id^="phixtra-welcome"],[id^="phixtra-chat"],[class*="phixtra-widget"],[class*="phixtra-chat"],[class*="phixtra-msg"],' +
               '[id^="phixaish"],[class*="phixaish"],[class*="breadcrumb"],.woocommerce-breadcrumb,[aria-label="breadcrumb" i],[aria-label="breadcrumbs" i]';
  document.querySelectorAll(kill).forEach(e => e.setAttribute('data-phx-kill', '1'));
  document.querySelectorAll('[id],[class]').forEach(e => {
    const k = ((e.id || '') + ' ' + (typeof e.className === 'string' ? e.className : '')).toLowerCase();
    if (/(cookie|consent|gdpr|newsletter-popup|chat-widget)/.test(k)) e.setAttribute('data-phx-kill', '1');
  });
  const st = document.createElement('style');
  st.textContent = '[data-phx-kill]{display:none!important}';
  (document.head || document.documentElement).appendChild(st);
  // Closed <details> (FAQ answers): open them so they are read as text.
  document.querySelectorAll('details').forEach(d => { d.open = true; });

  // Main content: the candidate box holding the most visible text.
  const bodyLen = (document.body.innerText || '').length;
  let main = null, best = 0;
  document.querySelectorAll('main, [role=main], article, #content, .site-content, #main, .entry-content, .post-content, .page-content, #page-wrap').forEach(e => {
    if (e.closest('[data-phx-kill]')) return;
    const n = (e.innerText || '').length;
    if (n > best) { best = n; main = e; }
  });
  if (!main || best < bodyLen * 0.35) main = document.body;
  main.setAttribute('data-phx-main', '1');

  // Switches: 2–6 buttons / tabs side by side with short, different labels.
  // Not menus, accordions, forms, sliders or the chat box.
  const bad = 'header,footer,form,dialog,[role=dialog],[role=menu],[role=menubar],.site-header,.site-footer,' +
              '#header,#footer,#masthead,#colophon,[id^="phixtra-"],[id^="phixaish"],[class*="phixaish"],' +
              '[class*="phixtra-widget"],[class*="phixtra-chat"],[class*="cookie"],[id*="cookie"],[class*="consent"],' +
              '[class*="slick"],[class*="swiper"],[class*="carousel"],[class*="slider"]';
  const arrows = /^(prev|previous|next|back|more|less|show more|show less|load more|read more|‹|›|<|>|←|→|«|»|\+|-|−|×|✕)$/i;
  const label = el => (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
  const parents = new Set();
  document.querySelectorAll('button,[role=tab],[role=radio]').forEach(el => { if (el.parentElement) parents.add(el.parentElement); });
  const byKey = new Map();
  for (const par of parents) {
    if (par.closest(bad)) continue;
    const kids = Array.from(par.children).filter(c => c.matches('button,[role=tab],[role=radio]'));
    if (kids.length < 2 || kids.length > 6) continue;
    if (kids.some(k => k.disabled || k.type === 'submit' || k.hasAttribute('aria-expanded') || k.hasAttribute('aria-haspopup'))) continue;
    if (kids.some(k => k.tagName === 'A' && !/^#/.test(k.getAttribute('href') || '#'))) continue;
    const labels = kids.map(label);
    if (labels.some(l => !l || l.length > 40 || arrows.test(l))) continue;
    if (new Set(labels).size !== labels.length) continue;
    const key = labels.join('\u0001');
    if (!byKey.has(key)) byKey.set(key, { labels: labels, members: [] });
    byKey.get(key).members.push(kids);
  }
  const groups = [];
  Array.from(byKey.values()).slice(0, 6).forEach((g, gi) => {
    g.members.forEach(kids => kids.forEach((k, i) => k.setAttribute('data-phx-sw', gi + '-' + i)));
    groups.push(g.labels);
  });
  return { groups: groups };
}
"""

LIVE_CLICK_JS = r"""
(ids) => {
  ids.forEach(id => document.querySelectorAll('[data-phx-sw="' + id + '"]').forEach(el => {
    try { el.click(); } catch (e) {}
  }));
  return location.href;
}
"""

LIVE_READ_JS = r"""
() => {
  const main = document.querySelector('[data-phx-main]') || document.body;
  main.querySelectorAll('*').forEach(e => {
    if (e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden') e.setAttribute('data-phx-seen', '1');
  });
  return main.innerText || '';
}
"""

# Hidden text that no switch choice ever showed (collapsed accordions …):
# one line per box, so nothing runs together.
LIVE_LEFTOVER_JS = r"""
() => {
  const main = document.querySelector('[data-phx-main]') || document.body;
  const out = [];
  const w = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  let n, cur = null, buf = '';
  while ((n = w.nextNode())) {
    const p = n.parentElement;
    if (!p || p.closest('[data-phx-kill],script,style,noscript,template')) continue;
    if (p.hasAttribute('data-phx-seen')) continue;
    const t = (n.textContent || '').replace(/\s+/g, ' ').trim();
    if (!t) continue;
    if (p !== cur) { if (buf) out.push(buf); buf = t; cur = p; } else { buf += ' ' + t; }
  }
  if (buf) out.push(buf);
  return out;
}
"""

MAX_SWITCH_STATES = 48       # every combination of switch choices, up to this many
PART_CHARS = 5500            # the AI is given at most RAG_INFO_MAX_CHARS (6000) per document


def _tidy(text: str) -> list:
    text = re.sub(r"[ \t]+", " ", text or "")
    return [ln.strip() for ln in text.splitlines()]


def _new_lines(parent: list, child: list, context: int = 6) -> list:
    """The parts of child that differ from parent, each with up to `context`
    lines before it (usually the plan or product name), as lists of lines."""
    import difflib
    a = [x for x in parent if x]
    b = [x for x in child if x]
    hunks = []
    for tag, _i1, _i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag in ("replace", "insert"):
            start = max(0, j1 - context)
            if hunks and start <= hunks[-1][1]:
                hunks[-1][1] = j2
            else:
                hunks.append([start, j2])
    return [b[s:e] for s, e in hunks]


def read_visible(page) -> str:
    """Visible text of the page's main content, once per switch choice.
    Returns '' when the page can't be read this way (caller keeps the old text)."""
    import itertools
    import difflib
    info = page.evaluate(LIVE_SETUP_JS)
    groups = info.get("groups") or []
    start_url = page.url

    def read():
        return _tidy(page.evaluate(LIVE_READ_JS))

    if not groups:
        lines = read()
    else:
        combos = list(itertools.product(*[range(len(g)) for g in groups]))
        if len(combos) > MAX_SWITCH_STATES:     # too many: change one switch at a time
            combos = [tuple(0 for _ in groups)] + [
                tuple(i if gi == g else 0 for gi in range(len(groups)))
                for g in range(len(groups)) for i in range(1, len(groups[g]))]
        states = []          # (choice, lines)
        current = [None] * len(groups)
        for choice in combos:
            ids = [f"{gi}-{ci}" for gi, ci in enumerate(choice) if current[gi] != ci]
            href = page.evaluate(LIVE_CLICK_JS, ids)
            current = list(choice)
            if urldefrag(href)[0] != urldefrag(start_url)[0]:
                return ""    # a "switch" opened another page: not a switch after all
            page.wait_for_timeout(150)
            states.append((choice, read()))

        def names(ch):
            return ", ".join(groups[gi][ci] for gi, ci in enumerate(ch))
        summary = "; ".join(" / ".join(g) for g in groups)
        lines = [f"This page has choices to switch between: {summary}. "
                 f"Below is what it shows for each choice.", "",
                 f"Shown with: {names(states[0][0])}"] + states[0][1]
        seen = [states[0][1]]
        for k in range(1, len(states)):
            choice, cur = states[k]
            if any(cur == s for s in seen):
                continue
            # Compare with the earlier view it is most like; keep only what's new.
            parent = max((states[j][1] for j in range(k)),
                         key=lambda p: difflib.SequenceMatcher(None, p, cur, autojunk=False).ratio())
            seen.append(cur)
            hunks = _new_lines(parent, cur)
            if not hunks:
                continue
            lines += ["", f"Shown with: {names(choice)}"]
            for h in hunks:
                lines += h + [""]
    have = {ln for ln in lines if ln}
    # Short hidden scraps are screen-reader labels ("Share on X (Opens in new
    # window)", "Home: About Me"), not information.
    extra = [t for t in page.evaluate(LIVE_LEFTOVER_JS)
             if t not in have and len(t) >= 25 and not re.search(r"opens in (a )?new (window|tab)|^share on ", t, re.I)]
    if extra:
        lines += ["", "Also on this page:"] + extra
    text = "\n".join(lines)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def split_parts(text: str, limit: int = PART_CHARS) -> list:
    """Long page text → parts of at most `limit` characters, cut between lines.
    A part that starts in the middle of a "Shown with:" block repeats that
    line, so every price keeps the choice it belongs to."""
    if len(text) <= limit:
        return [text]
    parts, cur, size, header = [], [], 0, None

    def flush():
        nonlocal cur, size
        if "\n".join(cur).strip():
            parts.append("\n".join(cur).strip())
        cur, size = [], 0

    for para in text.split("\n\n"):
        plines = para.split("\n")
        if plines[0].startswith("Shown with:"):
            header = plines[0]
        elif plines[0].startswith("Also on this page:"):
            header = None
        for ln in plines + [""]:
            while len(ln) > limit:                       # one very long line
                cut = ln.rfind(" ", 0, limit)
                cut = cut if cut > limit // 2 else limit
                if cur:
                    flush()
                parts.append(ln[:cut].strip())
                ln = ln[cut:].lstrip()
            if size + len(ln) + 1 > limit and cur:
                flush()
                if header and ln != header:
                    cur.append(f"{header} (continued)")
                    size = len(cur[0]) + 1
            cur.append(ln)
            size += len(ln) + 1
    flush()
    return [p for p in parts if p]


def db():
    return psycopg2.connect(
        host=os.getenv("PG_HOST", "localhost"), port=os.getenv("PG_PORT", "5432"),
        user=os.getenv("PG_USER"), password=os.getenv("PG_PASSWORD"), dbname=os.getenv("PG_DB", "ai_support"),
    )


def now():
    return datetime.now(timezone.utc)


# ── Safety: public websites only ────────────────────────────────────────────
def host_is_public(host: str) -> bool:
    """Refuse localhost, private and internal addresses, so the reader can
    never be pointed at PhiXtra's own servers or a private network."""
    if not host or host.endswith((".local", ".internal", ".localhost")) or host == "localhost":
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return False
    return True


def normalise_start(url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    p = urlparse(url)
    return f"{p.scheme.lower()}://{p.netloc.lower()}{p.path or '/'}"


def same_site(host_a: str, host_b: str) -> bool:
    strip = lambda h: (h or "").lower().removeprefix("www.")
    return strip(host_a) == strip(host_b)


def clean_url(u: str):
    u, _ = urldefrag(u)
    p = urlparse(u)
    if p.scheme not in ("http", "https"):
        return None
    path = re.sub(r"/{2,}", "/", p.path or "/")
    q = "" if not p.query else "?" + p.query
    return f"{p.scheme}://{p.netloc.lower()}{path}{q}"


def skip_reason_for_url(u: str, read_products: bool = False):
    p = urlparse(u)
    if SKIP_EXT.search(p.path):
        return "file, not a page"
    if SKIP_PATH.search(p.path) or (not read_products and PRODUCT_PATH.search(p.path)):
        return "product, cart or account page"
    if p.query and SKIP_QUERY.search(p.query):
        return "shop filter or cart link"
    return None


# ── Finding pages ───────────────────────────────────────────────────────────
def sitemap_urls(base: str, host: str, robots_txt: str, read_products: bool = False) -> list:
    """Page addresses from the site's sitemap(s), if it has any."""
    limit = MAX_CANDIDATES_PRODUCTS if read_products else MAX_CANDIDATES
    found, queue, seen = [], [], set()
    for line in robots_txt.splitlines():
        if line.lower().startswith("sitemap:"):
            queue.append(line.split(":", 1)[1].strip())
    queue += [urljoin(base, p) for p in ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml", "/page-sitemap.xml")]
    while queue and len(seen) < 25 and len(found) < limit:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        try:
            r = requests.get(sm, headers={"User-Agent": UA}, timeout=15)
            if r.status_code != 200 or b"<" not in r.content[:200]:
                continue
            root = ET.fromstring(r.content)
        except Exception:
            continue
        for loc in root.iter():
            if not loc.tag.endswith("loc") or not (loc.text or "").strip():
                continue
            u = loc.text.strip()
            if root.tag.endswith("sitemapindex"):
                # product / category sitemaps hold no information pages
                skip = r"(category|tag|author)" if read_products else r"(product|category|tag|author|collection)"
                if not re.search(skip, u, re.I):
                    queue.append(u)
            else:
                cu = clean_url(u)
                if cu and same_site(urlparse(cu).hostname, host):
                    found.append(cu)
    return list(dict.fromkeys(found))


def read_site(tenant_id: int, start_url: str, removed: set, progress, read_products: bool = False) -> tuple:
    """Returns (pages, skipped): pages = [{url,title,text,kind,offer}], skipped = {url: reason}.
    kind is 'product' for product pages (only read with read_products on)."""
    from playwright.sync_api import sync_playwright

    start = normalise_start(start_url)
    host = urlparse(start).hostname
    if not host_is_public(host):
        raise ValueError("That address is not a public website we can read.")

    robots = robotparser.RobotFileParser()
    robots_txt = ""
    try:
        r = requests.get(urljoin(start, "/robots.txt"), headers={"User-Agent": UA}, timeout=15)
        if r.status_code == 200:
            robots_txt = r.text
        robots.parse(robots_txt.splitlines())
    except Exception:
        robots.parse([])

    candidates = [start] + [u for u in sitemap_urls(start, host, robots_txt, read_products) if u != start]
    queued = set(candidates)
    pages, skipped = [], {}
    looked = 0
    n_info = n_prod = 0
    max_looked = MAX_CANDIDATES_PRODUCTS if read_products else MAX_CANDIDATES
    max_pages = MAX_PAGES + (MAX_PRODUCT_PAGES if read_products else 0)

    def expected_now(j):
        """About how many pages this sync will read (17 Dec 2026, progress bar):
        pages read so far + addresses still waiting that look readable."""
        left = sum(1 for u in candidates[j:] if u not in removed and not skip_reason_for_url(u, read_products))
        return min(max_pages, len(pages) + left)

    progress(0, expected=expected_now(0), stage="reading")
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(user_agent=UA, ignore_https_errors=False, locale="en-GB",
                                  viewport={"width": 1280, "height": 900})
        ctx.route("**/*", lambda route: route.abort()
                  if route.request.resource_type in ("image", "media", "font") else route.continue_())
        page = ctx.new_page()
        i = 0
        while i < len(candidates) and len(pages) < max_pages and looked < max_looked:
            url = candidates[i]
            i += 1
            if url in removed:
                continue
            reason = skip_reason_for_url(url, read_products)
            if reason:
                skipped[url] = reason
                continue
            if robots_txt and not robots.can_fetch(ROBOTS_UA, url):
                skipped[url] = "the website asks readers not to read it"
                continue
            if not host_is_public(urlparse(url).hostname):
                continue
            looked += 1
            progress(now_url=url)
            try:
                resp = page.goto(url, timeout=PAGE_TIMEOUT_MS, wait_until="domcontentloaded")
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                final = clean_url(page.url) or url
                if not same_site(urlparse(final).hostname, host):
                    skipped[url] = "goes to a different website"
                    continue
                if resp is not None and resp.status >= 400:
                    skipped[url] = f"page shows an error ({resp.status})"
                    continue
                data = page.evaluate(EXTRACT_JS)
            except Exception as e:
                msg = str(e).splitlines()[0] if str(e) else type(e).__name__
                skipped[url] = f"page would not open ({msg[:160]})"
                print(f"   page failed {url}: {type(e).__name__}", flush=True)
                continue
            if final != url and final in {p["url"] for p in pages}:
                continue
            if data.get("login"):
                skipped[final] = "needs a login"
                continue
            kind = "product" if (data.get("product") or (read_products and PRODUCT_PATH.search(urlparse(final).path))) else "page"
            if kind == "product" and not read_products:
                skipped[final] = "product page (products come from your catalogue)"
                continue
            if (kind == "product" and n_prod >= MAX_PRODUCT_PAGES) or (kind == "page" and n_info >= MAX_PAGES):
                skipped[final] = "page limit reached"
                continue
            raw = data.get("text") or ""
            if kind == "page":
                # What a visitor sees, per switch choice (2026-11-22). Kept
                # only when it isn't much shorter than the old way of reading.
                try:
                    live = read_visible(page)
                except Exception as e:
                    live = ""
                    print(f"   visible read failed {final}: {type(e).__name__}: {(str(e).splitlines() or [''])[0][:160]}", flush=True)
                if live and len(re.sub(r"\s+", "", live)) >= 0.6 * len(re.sub(r"\s+", "", raw)):
                    raw = live
            text = re.sub(r"[ \t]+", " ", raw)
            text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
            if len(text) < 80:
                skipped[final] = "almost no text on the page"
                continue
            if kind == "product":
                n_prod += 1
            else:
                n_info += 1
            pages.append({"url": final, "title": (data.get("title") or data.get("h1") or final)[:250], "text": text,
                          "kind": kind, "offer": data.get("offer") if kind == "product" else None})
            # follow links that stay on this website
            for link in data.get("links") or []:
                cu = clean_url(link)
                if cu and cu not in queued and same_site(urlparse(cu).hostname, host) and len(candidates) < MAX_CANDIDATES:
                    queued.add(cu)
                    candidates.append(cu)
            progress(len(pages), expected=expected_now(i))
            time.sleep(0.4)   # be gentle with the business's website
        browser.close()

    # Most sites end every title with the site name ("Contact Us | PhiXtra"):
    # drop that shared ending so titles say what the page is about.
    if len(pages) >= 3:
        sep = re.compile(r"\s+[|–—\-:·•]\s+")
        ends = Counter()
        for p in pages:
            parts = sep.split(p["title"])
            if len(parts) > 1:
                ends[parts[-1].strip().lower()] += 1
        for end, n in ends.items():
            if n >= max(2, int(len(pages) * 0.5)):
                for p in pages:
                    parts = sep.split(p["title"])
                    while len(parts) > 1 and parts[-1].strip().lower() == end:
                        parts = parts[:-1]
                    p["title"] = " | ".join(x.strip() for x in parts if x.strip()) or p["title"]

    # Lines that appear on most pages are leftovers of the menu/footer: drop them.
    if len(pages) >= 4:
        counts = Counter()
        for p in pages:
            counts.update({ln.strip() for ln in p["text"].splitlines() if ln.strip()})
        common = {ln for ln, n in counts.items() if n >= max(3, int(len(pages) * 0.6)) and len(ln) < 200}
        for p in pages:
            p["text"] = "\n".join(ln for ln in p["text"].splitlines() if ln.strip() not in common).strip()
    return pages, skipped


# ── Connection check (Connect Website, 2026-10-03) ─────────────────────────
# Connect only checks that we can reach the website — it reads nothing. The
# business then starts reading from Sync Website. Every failure gives the
# plain reason plus the real technical error, for troubleshooting.
CHECK_TIMEOUT_MS = 20000

_NET_ERRORS = [   # Chrome error code fragment → plain reason
    ("ERR_NAME_NOT_RESOLVED", "This website address doesn't exist. No DNS record was found for it — check the spelling."),
    ("ERR_CERT", "The website's security certificate (HTTPS) isn't valid, so browsers would warn visitors too. Ask whoever looks after your website to renew or fix it."),
    ("ERR_SSL", "The website's secure connection (HTTPS) failed. Ask whoever looks after your website to check its SSL certificate."),
    ("ERR_CONNECTION_REFUSED", "The website's server refused the connection. The site may be down, or the server isn't accepting web visits."),
    ("ERR_CONNECTION_TIMED_OUT", "The website didn't answer within 20 seconds. It may be down or very slow — try again later."),
    ("ERR_TIMED_OUT", "The website didn't answer within 20 seconds. It may be down or very slow — try again later."),
    ("ERR_CONNECTION_RESET", "The website's server or firewall cut the connection off."),
    ("ERR_CONNECTION_CLOSED", "The website's server or firewall cut the connection off."),
    ("ERR_EMPTY_RESPONSE", "The website's server sent back nothing."),
    ("ERR_TOO_MANY_REDIRECTS", "The website keeps redirecting in a loop, so no page ever opens. Ask whoever looks after your website to check its redirect settings."),
    ("ERR_ADDRESS_UNREACHABLE", "The website's server can't be reached."),
    ("ERR_INTERNET_DISCONNECTED", "We couldn't reach the internet to check your website. Please try again in a minute."),
]

_HTTP_REASONS = {
    401: "The website asks for a username and password, so your AI Agent can't read it.",
    403: "The website refused your AI Agent's visit (403 Forbidden). A firewall or security plugin on the website is blocking it.",
    404: "That page doesn't exist on the website (404 Not Found). Check the address.",
    410: "That page has been removed from the website (410 Gone). Check the address.",
    429: "The website says your AI Agent has visited too often (429 Too Many Requests). Try again later.",
}


# Failures a firewall / bot blocker on the website usually causes — the
# Connect page then shows our address + reader name to allow, and the guide.
_FIREWALL_NET = ("ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED", "ERR_EMPTY_RESPONSE", "ERR_CONNECTION_REFUSED")


def _fail(res: dict, reason: str, detail: str, kind: str = "other") -> dict:
    """kind: firewall | cloudflare | robots | other."""
    res.update(ok=False, reason=reason, detail=(detail or "").strip()[:500], kind=kind)
    return res


def check_connection(raw_url: str) -> dict:
    """Can we reach this website? Never raises. Returns
    {ok, url, final_url, title, pages_found, http_status, reason, detail}."""
    start = normalise_start(raw_url)
    host = urlparse(start).hostname or ""
    res = {"ok": False, "url": start, "final_url": "", "title": "", "pages_found": 0,
           "http_status": None, "reason": "", "detail": "", "kind": ""}
    if "." not in host:
        return _fail(res, "That doesn't look like a website address. Example: example.com", f"No domain in '{raw_url}'")

    # 1. Does the name exist, and is it a public address?
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as e:
        return _fail(res, "This website address doesn't exist. No DNS record was found for it — check the spelling.",
                     f"DNS lookup for {host} failed: {e}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return _fail(res, "This address points to a private network, not a public website.",
                         f"{host} resolves to {ip}")

    # 2. Open the home page the same way the reader will.
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                ctx = browser.new_context(user_agent=UA, ignore_https_errors=False, locale="en-GB",
                                          viewport={"width": 1280, "height": 900})
                ctx.route("**/*", lambda route: route.abort()
                          if route.request.resource_type in ("image", "media", "font") else route.continue_())
                page = ctx.new_page()
                try:
                    resp = page.goto(start, timeout=CHECK_TIMEOUT_MS, wait_until="domcontentloaded")
                except Exception as e:
                    msg = str(e).splitlines()[0] if str(e) else type(e).__name__
                    if "Timeout" in type(e).__name__ or "Timeout" in msg:
                        return _fail(res, "The website didn't answer within 20 seconds. It may be down or very slow — try again later.", msg)
                    for code, reason in _NET_ERRORS:
                        if code in msg:
                            return _fail(res, reason, msg,
                                         "firewall" if any(c in msg for c in _FIREWALL_NET) else "other")
                    return _fail(res, "We couldn't open the website.", msg)
                try:
                    page.wait_for_load_state("networkidle", timeout=6000)
                except Exception:
                    pass
                status = resp.status if resp is not None else None
                headers = {k.lower(): v for k, v in (resp.headers.items() if resp is not None else [])}
                server = headers.get("server", "")
                res["http_status"] = status
                res["final_url"] = page.url
                title = (page.title() or "").strip()
                res["title"] = title[:200]
                tech = f"HTTP {status} from {page.url}" + (f" · server: {server}" if server else "")

                cf_challenge = headers.get("cf-mitigated") == "challenge" or \
                    title.lower().startswith(("just a moment", "attention required"))
                if cf_challenge:
                    return _fail(res, "Cloudflare's bot protection on your website stopped your AI Agent. Ask whoever looks after "
                                      "your website to let it in through Cloudflare.", tech, "cloudflare")
                if status and status >= 400:
                    reason = _HTTP_REASONS.get(status) or (
                        f"The website's server had an error ({status}). It may be broken or down — try again later."
                        if status >= 500 else f"The website answered with an error ({status}).")
                    kind = "cloudflare" if status in (403, 429, 503) and "cloudflare" in server.lower() else \
                        "firewall" if status in (403, 406, 429) else "other"
                    if kind == "cloudflare":
                        reason = (f"Cloudflare's protection on your website refused your AI Agent's visit (error {status}). "
                                  "Ask whoever looks after your website to let it in through Cloudflare.")
                    return _fail(res, reason, tech, kind)
                final_host = urlparse(page.url).hostname or ""
                if not same_site(final_host, host):
                    return _fail(res, f"This address sends visitors to a different website ({final_host}). "
                                      f"Connect {final_host} instead.", f"Redirected from {start} to {page.url}")
                data = page.evaluate(EXTRACT_JS)
                text = (data.get("text") or "").strip()
                if data.get("login") and len(text) < 200:
                    return _fail(res, "Your home page asks for a login or password, so we can't read it.",
                                 f"Password field found on {page.url}")
                links = data.get("links") or []
            finally:
                browser.close()
    except Exception as e:
        return _fail(res, "We couldn't start the website check. Please try again in a minute.",
                     f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}")

    # 3. robots.txt: does the website ask readers to keep out?
    robots_txt = ""
    try:
        r = requests.get(urljoin(start, "/robots.txt"), headers={"User-Agent": UA}, timeout=15)
        if r.status_code == 200:
            robots_txt = r.text
    except Exception:
        pass
    if robots_txt:
        rp = robotparser.RobotFileParser()
        rp.parse(robots_txt.splitlines())
        if not rp.can_fetch(ROBOTS_UA, res["final_url"] or start):
            return _fail(res, "Your website's robots.txt file asks readers not to read it. Remove the 'Disallow: /' "
                              "rule (or allow PhiXtraWebsiteReader) and try again.",
                         f"robots.txt at {urljoin(start, '/robots.txt')} disallows {urlparse(res['final_url'] or start).path or '/'}",
                         "robots")

    # 4. Roughly how many readable pages are there?
    found = set()
    for u in sitemap_urls(start, host, robots_txt) + [clean_url(l) for l in links]:
        if u and same_site(urlparse(u).hostname, host) and not skip_reason_for_url(u):
            found.add(u.rstrip("/"))
    res["pages_found"] = len(found)
    res["ok"] = True
    return res


# ── Saving ──────────────────────────────────────────────────────────────────
def _offer_fields(offer) -> tuple:
    """(price, currency, in_stock) from a product page's shop data; Nones when it has none."""
    if not offer:
        return None, None, None
    try:
        price = float(re.sub(r"[^\d.]", "", str(offer.get("price") or "")) or 0) or None
    except ValueError:
        price = None
    cur = (str(offer.get("currency") or "").strip().upper()[:3]) or None
    avail = str(offer.get("availability") or "")
    in_stock = None if not avail else not re.search(r"OutOfStock|SoldOut|Discontinued", avail, re.I)
    return price, cur, in_stock


def doc_id_for(tenant_id: int, url: str) -> str:
    return f"site-{tenant_id}-{hashlib.md5(url.encode()).hexdigest()[:16]}"


SHOPIFY_PROTECTED = ("Your store is password-protected, so its pages can't be read yet. "
                     "We'll try again automatically.")


def _shopify_source(cur, tenant_id: int) -> bool:
    """Store linked through the PhiXtra app in Shopify (2026-11-02)."""
    cur.execute("""SELECT 1 FROM website_sources w JOIN shopify_shops s ON s.tenant_id = w.tenant_id
                    WHERE w.tenant_id=%s AND w.created_by='shopify_app' AND s.uninstalled_at IS NULL""", (tenant_id,))
    return cur.fetchone() is not None


def schedule_allowed(tenant_id: int) -> bool:
    """Automatic re-reading (daily/weekly/monthly) is a plan feature
    (Plan editor key store.website_schedule — paid plans). Same plan lookup
    as the portal (_get_tenant_plan: no plan → plan 1). Shopify stores linked
    through the app are always re-read weekly, so the AI agent's delivery and
    returns knowledge never depends on the owner remembering (2026-11-02)."""
    conn = db()
    cur = conn.cursor()
    if _shopify_source(cur, tenant_id):
        conn.close()
        return True
    cur.execute("""SELECT 1 FROM tenants t JOIN plan_feature_grants g
                   ON g.plan_id = COALESCE(t.plan_id, 1) AND g.feature_key = ANY(%s)
                   WHERE t.id = %s""", (["store.website_schedule", "store.website_connect"], tenant_id))
    ok = len(cur.fetchall()) == 2   # both: re-reading AND Connect Website still in the plan
    conn.close()
    return ok


def _next_days(tenant_id: int, frequency: str):
    """Days until the next automatic read, or None (no automatic read)."""
    if frequency not in FREQ_DAYS or not schedule_allowed(tenant_id):
        return None
    return str(FREQ_DAYS[frequency])


def _save_doc(cur, did, tenant_id, p, title, text, site_url, price, currency, in_stock):
    cur.execute("""
        INSERT INTO documents (id, tenant_id, type, title, content, url, site_url, updated_by, updated_at, embedding,
                               price_min, price_max, currency, in_stock)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'website_reader', NOW(), NULL, %s, %s, %s, %s)
        ON CONFLICT (tenant_id, id) DO UPDATE SET
            type = EXCLUDED.type, title = EXCLUDED.title, url = EXCLUDED.url, site_url = EXCLUDED.site_url,
            updated_by = EXCLUDED.updated_by, updated_at = NOW(),
            price_min = EXCLUDED.price_min, price_max = EXCLUDED.price_max,
            currency = EXCLUDED.currency, in_stock = EXCLUDED.in_stock,
            embedding = CASE WHEN documents.content IS DISTINCT FROM EXCLUDED.content
                               OR documents.title IS DISTINCT FROM EXCLUDED.title THEN NULL ELSE documents.embedding END,
            content = EXCLUDED.content
    """, (did, tenant_id, p.get("kind") or "page", title, text, p["url"], site_url,
          price, price, currency, in_stock))


def _progress_columns(cur) -> None:
    """Sync Website progress bar columns (17 Dec 2026); the portal adds them too."""
    try:
        cur.execute("SET LOCAL lock_timeout = '5s'")
        for col, typ in (("stage", "VARCHAR(12)"), ("pages_expected", "INTEGER"),
                         ("now_reading", "TEXT"), ("finished_at", "TIMESTAMPTZ")):
            cur.execute(f"ALTER TABLE website_sources ADD COLUMN IF NOT EXISTS {col} {typ}")
        cur.connection.commit()
    except Exception as e:
        cur.connection.rollback()
        print(f"progress columns: {e}", flush=True)


def run_tenant(tenant_id: int) -> None:
    conn = db()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM website_sources WHERE tenant_id=%s", (tenant_id,))
    src = cur.fetchone()
    if not src:
        print(f"tenant {tenant_id}: no website connected")
        return
    if src["status"] == "reading" and src["started_at"] and now() - src["started_at"] < STALE_READING:
        print(f"tenant {tenant_id}: already reading")
        return
    _progress_columns(cur)
    cur.execute("""UPDATE website_sources SET status='reading', status_detail=NULL, pages_read=0, started_at=NOW(),
                   stage='finding', pages_expected=NULL, now_reading=NULL WHERE tenant_id=%s""", (tenant_id,))
    conn.commit()
    cur.execute("SELECT url FROM website_pages WHERE tenant_id=%s AND status='removed'", (tenant_id,))
    removed = {r["url"] for r in cur.fetchall()}

    def progress(n=None, expected=None, now_url=None, stage=None):
        """Sync Website progress bar (17 Dec 2026): pages read, about how many
        in all, the page being read and the step (finding / reading / learning)."""
        sets, vals = [], []
        for col, v in (("pages_read", n), ("pages_expected", expected), ("now_reading", now_url), ("stage", stage)):
            if v is not None:
                sets.append(f"{col}=%s"); vals.append(v)
        if not sets:
            return
        c2 = conn.cursor()
        c2.execute(f"UPDATE website_sources SET {', '.join(sets)} WHERE tenant_id=%s", (*vals, tenant_id))
        conn.commit()
        c2.close()

    print(f"tenant {tenant_id}: reading {src['url']}", flush=True)
    shopify = src.get("created_by") == "shopify_app"
    retry_days = "1" if shopify else _next_days(tenant_id, src["frequency"])   # Shopify: retry daily after a failure
    if shopify:
        # A password-protected store answers every page with its password
        # page; don't read that as if it were the store.
        try:
            r = requests.get(normalise_start(src["url"]), headers={"User-Agent": UA}, timeout=20, allow_redirects=True)
            if urlparse(r.url).path.rstrip("/").endswith("/password"):
                cur.execute("""UPDATE website_sources SET status='error', status_detail=%s, stage=NULL, finished_at=NOW(),
                               next_read_at=NOW() + INTERVAL '1 day' WHERE tenant_id=%s""", (SHOPIFY_PROTECTED, tenant_id))
                conn.commit(); conn.close()
                print(f"tenant {tenant_id}: Shopify store password-protected, retry tomorrow", flush=True)
                return
        except Exception as e:
            print(f"tenant {tenant_id}: Shopify password check: {e}", flush=True)
    try:
        # Products come from one place at a time: an uploaded list wins.
        cur.execute("""SELECT 1 FROM data_sources WHERE tenant_id=%s AND is_active
                         AND column_map IS NOT NULL LIMIT 1""", (tenant_id,))
        read_products = bool(src.get("read_products")) and cur.fetchone() is None
        pages, skipped = read_site(tenant_id, src["url"], removed, progress, read_products)
    except Exception as e:
        msg = str(e) if isinstance(e, ValueError) else \
            f"We could not open your website. Technical detail: {type(e).__name__}: {(str(e).splitlines() or [''])[0][:300]}"
        print(f"tenant {tenant_id}: failed: {e}", flush=True)
        cur.execute("""UPDATE website_sources SET status='error', status_detail=%s, stage=NULL, now_reading=NULL,
                       finished_at=NOW(), next_read_at=NOW() + (%s || ' days')::interval WHERE tenant_id=%s""",
                    (msg, retry_days, tenant_id))
        conn.commit()
        conn.close()
        return

    progress(stage="learning", now_url="")
    site = urlparse(normalise_start(src["url"]))
    site_url = f"{site.scheme}://{site.netloc}"
    keep_ids = set()
    for p in pages:
        did = doc_id_for(tenant_id, p["url"])
        price, currency, in_stock = _offer_fields(p.get("offer"))
        # The AI is given at most ~6000 characters of one document, so a long
        # information page is saved in parts: <id>, <id>-p2, <id>-p3 … (2026-11-22).
        texts = split_parts(p["text"]) if (p.get("kind") or "page") == "page" else [p["text"]]
        for n, part in enumerate(texts, start=1):
            pid = did if n == 1 else f"{did}-p{n}"
            keep_ids.add(pid)
            ptitle = p["title"] if n == 1 else f"{p['title']} (part {n})"[:250]
            _save_doc(cur, pid, tenant_id, p, ptitle, part, site_url, price, currency, in_stock)
        cur.execute("""
            INSERT INTO website_pages (tenant_id, url, title, doc_id, status, skip_reason, last_read_at)
            VALUES (%s, %s, %s, %s, 'read', NULL, NOW())
            ON CONFLICT (tenant_id, url) DO UPDATE SET title=EXCLUDED.title, doc_id=EXCLUDED.doc_id,
                status='read', skip_reason=NULL, last_read_at=NOW()
        """, (tenant_id, p["url"], p["title"], did))
    # Skipped pages worth showing (not plain files/filters), at most 50.
    shown = [(u, r) for u, r in skipped.items() if r not in ("file, not a page", "shop filter or cart link")][:50]
    cur.execute("DELETE FROM website_pages WHERE tenant_id=%s AND status='skipped'", (tenant_id,))
    for u, r in shown:
        cur.execute("""
            INSERT INTO website_pages (tenant_id, url, title, status, skip_reason, last_read_at)
            VALUES (%s, %s, NULL, 'skipped', %s, NOW())
            ON CONFLICT (tenant_id, url) DO NOTHING
        """, (tenant_id, u, r))
    # Pages no longer on the website (or now skipped): the AI stops using them.
    cur.execute("SELECT id FROM documents WHERE tenant_id=%s AND id LIKE %s", (tenant_id, f"site-{tenant_id}-%"))
    gone = [r["id"] for r in cur.fetchall() if r["id"] not in keep_ids]
    if gone:
        cur.execute("DELETE FROM documents WHERE tenant_id=%s AND id = ANY(%s)", (tenant_id, gone))
        cur.execute("DELETE FROM website_pages WHERE tenant_id=%s AND status='read' AND doc_id = ANY(%s)", (tenant_id, gone))
    # Pages the old PhiXtra Export plugin sent (ids page-<wp id> / post-<wp id>)
    # are replaced by the pages just read, so the AI never has two copies
    # (2026-10-06, plugin 3.9.11 no longer sends pages).
    if pages:
        cur.execute("""DELETE FROM documents WHERE tenant_id=%s AND type IN ('page','post')
                       AND (id LIKE 'page-%%' OR id LIKE 'post-%%')""", (tenant_id,))
        if cur.rowcount:
            print(f"tenant {tenant_id}: {cur.rowcount} old plugin pages replaced", flush=True)
    start_reason = skipped.get(normalise_start(src["url"]))
    detail = None if pages else "We could not find any readable pages on your website." + (
        f" Your home page: {start_reason}." if start_reason else "")
    n_products = sum(1 for p in pages if p.get("kind") == "product")
    # 17 Dec 2026: with pages read, the sync stays 'reading' (step 3, "Updating
    # your AI Agent") until the AI Agent has learned them; only then 'done'.
    cur.execute("""UPDATE website_sources SET status=%s, status_detail=%s, pages_read=%s, last_read_at=NOW(),
                   stage=%s, now_reading=NULL, finished_at=CASE WHEN %s THEN NULL ELSE NOW() END,
                   next_read_at=NOW() + (%s || ' days')::interval WHERE tenant_id=%s""",
                ("reading" if pages else "error", detail, len(pages) - n_products,
                 "learning" if pages else None, bool(pages),
                 _next_days(tenant_id, src["frequency"]) if pages else retry_days, tenant_id))
    conn.commit()
    print(f"tenant {tenant_id}: {len(pages) - n_products} pages read, {n_products} products, {len(skipped)} skipped, {len(gone)} removed", flush=True)
    # Index the new/changed pages for the AI now (re_embed_worker handles rows with no embedding).
    try:
        subprocess.run("cd /root/phixtra-app/phixtra-data-sync && ./venv/bin/python re_embed_worker.py >> /var/log/re_embed_worker.log 2>&1",
                       shell=True, timeout=900)
    except Exception as e:
        print(f"tenant {tenant_id}: AI update step: {type(e).__name__}: {e}", flush=True)
    finally:
        if pages:
            cur.execute("""UPDATE website_sources SET status='done', stage=NULL, finished_at=NOW()
                           WHERE tenant_id=%s AND status='reading'""", (tenant_id,))
            conn.commit()
        conn.close()


def run_due() -> None:
    conn = db()
    cur = conn.cursor()
    cur.execute("""SELECT tenant_id FROM website_sources
                   WHERE next_read_at IS NOT NULL AND next_read_at <= NOW()
                     AND (status <> 'reading' OR started_at < NOW() - INTERVAL '45 minutes')
                   ORDER BY next_read_at LIMIT 20""")
    due = [r[0] for r in cur.fetchall()]
    conn.close()
    for t in due:
        if not schedule_allowed(t):     # plan changed: back to Sync now only
            c = db(); cc = c.cursor()
            cc.execute("UPDATE website_sources SET next_read_at=NULL WHERE tenant_id=%s", (t,))
            c.commit(); c.close()
            print(f"tenant {t}: automatic re-reading not in plan — skipped", flush=True)
            continue
        run_tenant(t)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant", type=int)
    ap.add_argument("--due", action="store_true")
    ap.add_argument("--check", metavar="URL", help="connection check only; prints JSON")
    a = ap.parse_args()
    if a.check:
        import json
        print(json.dumps(check_connection(a.check)))
    elif a.tenant:
        run_tenant(a.tenant)
    elif a.due:
        run_due()
    else:
        ap.print_help()
        sys.exit(1)
