#!/usr/bin/env python3
"""Amazon Affiliate Links Dashboard - Scraper"""

import email.utils
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
try:
    from zoneinfo import ZoneInfo
    LISBON_TZ = ZoneInfo("Europe/Lisbon")
except Exception:
    LISBON_TZ = timezone.utc
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# --- Configuration ---
STATE_FILE = Path(__file__).parent / "downloaded.json"

# Cloudflare R2 Configuration
CF_API_TOKEN = os.environ.get("CLOUDFLARE_API_TOKEN", "")
CF_ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")

# ===== SECURE CONFIG FROM GITHUB SECRETS =====
# All sensitive data (channel names, URLs, API keys) must be in GitHub Secrets
# to keep the public repo safe. See .github/SECURITY.md for setup.

# Affiliate tags (per-marketplace)
AMAZON_AFFILIATE_TAG = os.environ.get("AMAZON_AFFILIATE_TAG", "default-tag")
AMAZON_AFFILIATE_TAGS = {}
_tags_json = os.environ.get("AMAZON_AFFILIATE_TAGS_JSON", "{}")
try:
    AMAZON_AFFILIATE_TAGS = json.loads(_tags_json)
except:
    pass

# Telegram channels to scan for Amazon links (JSON format)
AMAZON_TELEGRAM_CHANNELS = []
_tg_json = os.environ.get("AMAZON_TELEGRAM_CHANNELS_JSON", "[]")
try:
    AMAZON_TELEGRAM_CHANNELS = json.loads(_tg_json)
except:
    pass

# More Telegram channels, by tab id, from one secret (JSON object):
# new tabs ("super", "erdc", "caza") and channels merged into an existing
# tab ("terapia"). Channel names never live in the code.
try:
    TG_TABS = json.loads(os.environ.get("TG_TABS_JSON", "{}") or "{}")
except ValueError:
    TG_TABS = {}
# Second secret, merged in: list values are appended (the first can't be read back to edit).
try:
    for _k, _v in json.loads(os.environ.get("TG_TABS_EXTRA_JSON", "{}") or "{}").items():
        TG_TABS[_k] = (TG_TABS.get(_k) or []) + _v if isinstance(_v, list) else _v
except (ValueError, AttributeError, TypeError):
    pass
TG_NEW_TABS = ("super", "erdc", "caza", "china", "cdc", "ee", "bp", "dn")

# Extra Telegram tab ("JP"): channel names in a secret (JSON list).
try:
    JP_CHANNELS = json.loads(os.environ.get("JP_CHANNELS_JSON", "[]") or "[]")
except ValueError:
    JP_CHANNELS = []

# Web pages to scan for Amazon links (JSON format)
AMAZON_WEB_PAGES = []
_web_json = os.environ.get("AMAZON_WEB_PAGES_JSON", "[]")
try:
    AMAZON_WEB_PAGES = json.loads(_web_json)
except:
    pass

# All source URLs/channels come from ONE secret (SOURCES_JSON) so nothing
# identifying lives in the public code. Missing keys disable that source.
SOURCES = {}
try:
    SOURCES = json.loads(os.environ.get("SOURCES_JSON", "{}"))
except Exception:
    pass

# How many recent Telegram posts to read per channel when hunting for links.
AMAZON_TELEGRAM_MAX_POSTS = 30

# Show only the latest "batch": links from posts published within this many
# hours of the most recent post that has links (the channel posts in bursts,
# so this always shows the freshest batch and never an empty list).
AMAZON_BATCH_WINDOW_HOURS = int(os.environ.get("AMAZON_BATCH_WINDOW_HOURS", "24"))

# How far back to treat a reference-source post as "current" and exclude its
# ASINs from every tab. The source re-promotes deals in the morning and keeps
# them all day, so 24h (not 12h) covers a full promotion day.
REFERENCE_WINDOW_HOURS = int(os.environ.get("REFERENCE_WINDOW_HOURS", "48"))

# Expanding short links (amzlink.to/amzn.to) costs one HTTP request each. We
# cache resolutions in R2 and only resolve up to N new links per run so the
# 10-min job never times out; the rest are picked up on the next runs.
AMAZON_MAX_RESOLVE_PER_RUN = int(os.environ.get("AMAZON_MAX_RESOLVE_PER_RUN", "120"))

# For links whose URL has no slug (the bare /dp/ASIN form), fetch the real
# product title from Amazon. It's intermittently blocked, so we retry across
# runs and cache the names we do get. Capped per run to keep the job fast.
# Amazon blocks automated IPs (GitHub + Cloudflare), so the direct title fetch
# rarely works — off by default. Names come from the URL slug, the source's own
# title, and a shared ASIN->name map built from the sources that do expose names.
AMAZON_FETCH_TITLES = os.environ.get("AMAZON_FETCH_TITLES", "false").lower() == "true"
AMAZON_MAX_TITLE_FETCH_PER_RUN = int(os.environ.get("AMAZON_MAX_TITLE_FETCH_PER_RUN", "30"))

# Keepa price-history API (optional) — used to flag DEZ deals that are at their
# all-time-low price. Needs a paid API key; without it the feature is disabled.
KEEPA_API_KEY = os.environ.get("KEEPA_API_KEY", "").strip()
KEEPA_DOMAIN = int(os.environ.get("KEEPA_DOMAIN", "9"))      # 9 = amazon.es
KEEPA_TTL_HOURS = int(os.environ.get("KEEPA_TTL_HOURS", "24"))  # re-price each ASIN once a day (saves tokens)
# Token safety: cap how many NEW titles we look up per list each run (each is
# queried at most once ever, then cached). Keeps token use well under budget.
KEEPA_MAX_TITLES_PER_LIST = int(os.environ.get("KEEPA_MAX_TITLES_PER_LIST", "10"))
# All-time-low flag is transversal to every tab; cap how many ASINs we (re)price
# per run so token use stays well within budget (each ~1 token, cached 24h).
# Kept low (15/run, ~30% of the 5 tokens/min refill) so most of the quota is
# left for other uses of the same Keepa key. Raise via env when tokens allow.
KEEPA_MAX_PRICE_PER_RUN = int(os.environ.get("KEEPA_MAX_PRICE_PER_RUN", "15"))
# Flag as all-time low when current <= lowest * (1 + margin). 0.005 = 0.5%,
# per the Keepa minimum-detection module spec.
KEEPA_LOW_MARGIN = float(os.environ.get("KEEPA_LOW_MARGIN", "0.005"))
# Keepa root categories to exclude from every tab (no books). 599364031 = Libros
# (amazon.es). Set via secret BOOK_CATS_JSON to add more (e.g. Kindle store).
BOOK_CATS = set()
try:
    BOOK_CATS = set(json.loads(os.environ.get("BOOK_CATS_JSON", "[599364031]")))
except Exception:
    BOOK_CATS = {599364031}


# Amazon dashboard lives in its OWN R2 bucket + worker. The bucket name comes
# from a secret; it is served by a dedicated Cloudflare Worker.
AMAZON_R2_BUCKET = os.environ.get("AMAZON_R2_BUCKET", "amazon-dashboard")
AMAZON_API_BASE = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/r2/buckets/{AMAZON_R2_BUCKET}"

# --- Logging setup ---

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("amz")




def sanitize_filename(title: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]', "", title)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    # Strip trailing dots/whitespace — they cause "..mp4" which R2 rejects (403)
    cleaned = cleaned.rstrip(". ")
    if len(cleaned) > 200:
        cleaned = cleaned[:200].rstrip(". ")
    if not cleaned:
        cleaned = "video"
    return cleaned


# --- Cloudflare R2 via API ---

def r2_headers() -> dict:
    return {"Authorization": f"Bearer {CF_API_TOKEN}"}


# ==========================================================================
# Amazon affiliate link finder
# ==========================================================================

AMAZON_STATE_KEY = "data/amazon_links.json"

# Sources' own shorteners that redirect to Amazon products (secret, by host).
_EXTRA_SHORT = tuple(h.lower() for h in TG_TABS.get("short_hosts", []) if isinstance(h, str) and h)

# Hosts that point at an Amazon product (long domains + short redirectors).
AMAZON_HOST_RE = re.compile(
    r"https?://[^\s\"'<>)]*?(?:"
    r"amazon\.[a-z.]{2,7}"               # amazon.es, amazon.com, amazon.co.uk ...
    r"|amzn\.to|amzn\.eu|(?<=//)a\.co(?=/)|amzlink\.to"  # short redirectors
    r"|link\.amazon(?=/)"                # .amazon-gTLD shortener (path = code)
    + "".join(r"|(?<=//)" + re.escape(h) + r"(?=/)" for h in _EXTRA_SHORT) +  # sources' own
    r")[^\s\"'<>)]*",
    re.IGNORECASE,
)
AMAZON_SHORT_HOSTS = ("amzn.to", "amzn.eu", "a.co", "amzlink.to", "link.amazon") + _EXTRA_SHORT
# ASIN inside a product path: /dp/ASIN, /gp/product/ASIN, /gp/aw/d/ASIN, /product/ASIN
ASIN_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d|product|gp/aw/d|gp/offer-listing)/([A-Z0-9]{10})",
    re.IGNORECASE,
)


def _affiliate_tag_for(marketplace: str) -> str:
    return AMAZON_AFFILIATE_TAGS.get(marketplace, AMAZON_AFFILIATE_TAG)


# Some channels post products through a custom shortener whose path carries the
# ASIN directly (e.g. <host>/amz/<ASIN>). Treat those as amazon.es products.
CUSTOM_ASIN_RE = re.compile(r"https?://[^\s\"'<>)]+?/amz/([A-Z0-9]{10})", re.IGNORECASE)


_WRAP_RE = re.compile(r"https?://(?:[a-z]+\.)?facebook\.com/(?:flx/warn/|l\.php)\?u=([^&\s\"'<>]+)[^\s\"'<>]*",
                      re.IGNORECASE)


def extract_amazon_urls(text: str) -> list[str]:
    """Find all raw Amazon URLs (long or short) inside a blob of text/HTML,
    plus custom /amz/<ASIN> shortener links (converted to amazon.es)."""
    if not text:
        return []
    t = html.unescape(text)
    # Link-warning wrappers (facebook.com/flx/warn/?u=<encoded url>, l.php):
    # unwrap so the real Amazon URL is matched, not the wrapper.
    t = _WRAP_RE.sub(lambda m: unquote(m.group(1)), t)
    found = []
    for m in AMAZON_HOST_RE.finditer(t):
        url = m.group(0).rstrip(".,);]​")
        if url not in found:
            found.append(url)
    for m in CUSTOM_ASIN_RE.finditer(t):
        url = f"https://www.amazon.es/dp/{m.group(1).upper()}"
        if url not in found:
            found.append(url)
    return found


def _amazon_marketplace(host: str) -> str:
    """Normalise an Amazon host to a marketplace id like 'amazon.es'."""
    host = host.lower().replace("www.", "")
    m = re.search(r"(amazon\.[a-z.]{2,7})", host)
    return m.group(1) if m else "amazon.com"


_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "pt-PT,pt;q=0.9,es;q=0.8,en;q=0.7",
}


def _slug_name(path: str) -> str:
    """Derive a readable product name from the slug before /dp/ASIN in the URL."""
    m = re.search(r"/([^/]+)/(?:dp|gp/product|gp/aw/d|product)/[A-Z0-9]{10}", path, re.IGNORECASE)
    if not m:
        return ""
    name = unquote(m.group(1)).replace("-", " ").replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip()
    return name[:200] if len(name) > 3 else ""


def resolve_amazon_link(raw_url: str, keep_other: bool = False) -> dict | None:
    """Expand short links, extract ASIN, and build clean + affiliate URLs.

    Returns a dict (without status/source) or None if it isn't a product link.
    Does NOT fetch the live title — the name comes from the URL slug (callers may
    upgrade it via fetch_amazon_title when AMAZON_FETCH_TITLES is on).
    """
    final_url = raw_url

    # Follow redirects for short links to reach the real product URL.
    parsed = urlparse(raw_url)
    if any(parsed.netloc.lower().endswith(h) for h in AMAZON_SHORT_HOSTS):
        try:
            resp = requests.get(raw_url, headers=_BROWSER_HEADERS, timeout=30, allow_redirects=True)
            final_url = resp.url
        except (requests.RequestException, UnicodeError) as e:   # a non-UTF-8 redirect once crashed the run
            log.warning("Could not expand Amazon short link %s: %s", raw_url, e)
            return None

    parsed = urlparse(final_url)
    # A source's own shortener may also point at another store (AliExpress...):
    # the caller can route that to the store rows instead of dropping it.
    if keep_other and final_url != raw_url and "amazon." not in parsed.netloc.lower():
        for store, host in (("aliexpress", "aliexpress."), ("pcc", "pccomponentes."), ("worten", "worten.pt")):
            if host in parsed.netloc.lower():
                return {"other": store, "url": re.sub(r"[?#].*$", "", final_url)
                        if store != "aliexpress" or "/item/" in final_url else final_url}
    marketplace = "amazon.es"   # always the Spanish store (see the scan's self-heal)

    asin_match = ASIN_RE.search(parsed.path)
    if not asin_match:
        # Some links carry the ASIN in the query (e.g. ?asin=XXXX)
        qs = parse_qs(parsed.query)
        asin = (qs.get("asin") or qs.get("ASIN") or [""])[0]
        asin = asin.upper() if asin else ""
    else:
        asin = asin_match.group(1).upper()

    if not asin:
        log.info("No ASIN found in Amazon link: %s", final_url)
        return None

    # Clean product URL — no affiliate tag, no tracking params.
    clean_url = f"https://www.{marketplace}/dp/{asin}"

    return {
        "id": f"{asin}-{marketplace}",
        "asin": asin,
        "marketplace": marketplace,
        "clean_url": clean_url,
        "affiliate_url": clean_url,   # kept for downstream compatibility
        "name": _slug_name(parsed.path) or f"Produto {asin}",
    }


def fetch_amazon_title(product_url: str, headers: dict | None = None) -> str:
    """Best-effort direct fetch of the product name. Amazon often serves a robot
    page (title just "Amazon.es") to automated IPs — treated as a miss."""
    try:
        resp = requests.get(product_url, headers=headers or _BROWSER_HEADERS, timeout=12)
        if resp.status_code != 200:
            return ""
        soup = BeautifulSoup(resp.text, "html.parser")
        node = soup.select_one("#productTitle")
        if node and node.get_text(strip=True):
            return node.get_text(strip=True)[:200]
        if soup.title and soup.title.get_text(strip=True):
            title = soup.title.get_text(strip=True)
            # Strip trailing "... : Amazon.es" / leading "Amazon.com: ..." noise
            title = re.sub(r"\s*[:|-]\s*Amazon\.[a-z.]+\s*$", "", title, flags=re.IGNORECASE)
            title = re.sub(r"^\s*Amazon\.[a-z.]+\s*[:|-]\s*", "", title, flags=re.IGNORECASE)
            title = title.strip()
            # Reject the generic blocked/robot page title ("Amazon.es", "Amazon").
            if re.fullmatch(r"Amazon(\.[a-z.]+)?", title, flags=re.IGNORECASE) or len(title) < 4:
                return ""
            return title[:200]
    except requests.RequestException:
        pass
    return ""


def get_telegram_link_posts(channel: str, pages: int = 1) -> list[dict]:
    """Scrape a public Telegram channel for recent posts' text (for link mining).
    Try both official preview hosts — one can serve an empty page for a given
    channel/region while the other returns the feed."""
    out = []
    resp = None
    # telegram.me first — t.me has been unreliable from the CI region; kept only
    # as a last-resort fallback.
    for host in ("telegram.me", "t.me"):
        try:
            r = requests.get(f"https://{host}/s/{channel}", timeout=30, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
            })
            r.raise_for_status()
        except requests.RequestException as e:
            log.warning("Telegram %s/%s: %s", host, channel, e)
            continue
        if "data-post" in r.text:   # this host has the feed
            resp = r
            break
        resp = r                    # keep as fallback (may still be empty)
    if resp is None:
        log.error("Failed to fetch Telegram channel %s (both hosts)", channel)
        return out

    soup = BeautifulSoup(resp.text, "html.parser")
    divs = soup.select("[data-post]")[-AMAZON_TELEGRAM_MAX_POSTS:]
    # Busy channels post in bursts bigger than one preview page: read older ones.
    page_divs = divs
    for _ in range(pages - 1):
        ids = [int(d["data-post"].rsplit("/", 1)[-1]) for d in page_divs
               if d["data-post"].rsplit("/", 1)[-1].isdigit()]
        if not ids or min(ids) <= 1:
            break
        try:
            r = requests.get(resp.url.split("?", 1)[0], params={"before": min(ids)}, timeout=30,
                             headers={"User-Agent": resp.request.headers["User-Agent"]})
            r.raise_for_status()
        except requests.RequestException as e:
            log.warning("Telegram older page of %s: %s", channel, e)
            break
        page_divs = BeautifulSoup(r.text, "html.parser").select("[data-post]")
        divs = page_divs + divs

    for div in divs:
        dt = None
        date_link = div.select_one(".tgme_widget_message_date time[datetime]")
        if date_link:
            try:
                dt = datetime.fromisoformat(date_link["datetime"])
            except (ValueError, KeyError):
                pass
        text_div = div.select_one(".tgme_widget_message_text") or div.select_one(".message_text")
        if not text_div:
            continue
        # Use the raw HTML so href="" attributes (hidden behind anchor text) are seen too.
        out.append({"channel": channel, "html": str(text_div), "dt": dt})
    return out


AMAZON_CLEARED_KEY = "data/cleared.json"


def r2_get_amazon_cleared() -> dict:
    """Hidden-on-open map {url: date of the row when it was hidden}. A row is
    hidden only while its date is not newer than that stamp, so a re-publish
    by the source brings it back. Legacy list form -> hidden as of now."""
    if not CF_API_TOKEN:
        return {}
    url = f"{AMAZON_API_BASE}/objects/{quote(AMAZON_CLEARED_KEY, safe='')}"
    try:
        resp = requests.get(url, headers=r2_headers(), timeout=30)
        if resp.status_code == 200:
            j = resp.json()
            if isinstance(j, list):
                now = datetime.now(timezone.utc).isoformat()
                return {u: now for u in j}
            if isinstance(j, dict):
                return j
    except Exception as e:
        log.warning("Failed to load hidden map: %s", e)
    return {}


def _hidden(cleared: dict, url: str, date: str) -> bool:
    """True while the row's publication date is not newer than the hide stamp."""
    d = cleared.get(url)
    if d is None:
        return False
    pa, pb = _parse_dt(date), _parse_dt(d)
    if pa and pb:
        return pa <= pb
    return True

def r2_get_amazon_links(key: str = AMAZON_STATE_KEY) -> dict:
    """Load the stored Amazon links state from R2 (or local fallback)."""
    if not CF_API_TOKEN:
        local = Path(__file__).parent / Path(key).name
        if local.exists():
            with open(local, "r", encoding="utf-8") as f:
                return json.load(f)
        return {"updated": "", "links": []}

    url = f"{AMAZON_API_BASE}/objects/{quote(key, safe='')}"
    try:
        resp = requests.get(url, headers=r2_headers(), timeout=30)
        if resp.status_code == 200:
            return resp.json()
    except Exception as e:
        log.warning("Failed to load amazon links from R2: %s", e)
    return {"updated": "", "links": []}


def r2_put_amazon_links(data: dict, key: str = AMAZON_STATE_KEY):
    """Persist the Amazon links state to R2 (and locally)."""
    with open(Path(__file__).parent / Path(key).name, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    if not CF_API_TOKEN:
        return
    url = f"{AMAZON_API_BASE}/objects/{quote(key, safe='')}"
    headers = {**r2_headers(), "Content-Type": "application/json"}
    body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        resp = requests.put(url, headers=headers, data=body, timeout=30)
        if resp.status_code != 200:
            log.warning("Failed to upload amazon links: %s", resp.text[:200])
    except Exception as e:
        log.warning("Failed to upload amazon links: %s", e)


def _clean_name(s: str, limit: int = 90) -> str:
    """Turn a source-provided title (may contain HTML/entities) into a short,
    plain product name suitable for a list row."""
    s = re.sub(r"<[^>]+>", "", s or "")     # strip any HTML tags
    s = html.unescape(s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[:limit].rstrip() + "…"   # …
    return s


# A redeemable coupon/promo CODE the user types at checkout, e.g.
# "código: BANG20" / "con el cupón ABC1234". Anchored to a keyword and limited to
# UPPERCASE alphanumerics so plain words don't match. Clip-on-page coupons (no
# code) are not captured here — there is nothing to type. Returns "" if none.
_COUPON_CODE_RE = re.compile(
    r"(?i:c[oó]digo|c[oó]d|cup[oó]n|cupon|cup[aã]o|cupao|cupom|coupon|code|promo)"
    r"[^A-Za-z0-9]{0,15}([A-Z0-9]{5,15})\b")
_COUPON_STOPWORDS = {"AMAZON", "PRIME", "DESCUENTO", "OFERTA", "PRODUCTO", "CODIGO", "CUPON"}

# Deal-blog plugins mark the code up explicitly: an element whose class names
# it (e.g. "couponcode") or a data-coupon attribute. Explicit markup needs no
# digit (seller codes like "IEIZDMXY" are letters only).
_COUPON_MARKUP_RE = re.compile(
    r'(?:class="[^"]*(?:couponcode|coupon[-_]code|cupon[-_]code|codigo[-_]cupon)[^"]*"[^>]*>'
    r'|data-(?:coupon|cupon)=")\s*([A-Za-z0-9][A-Za-z0-9_-]{3,19})\s*[<"]')
_CONSONANT_RUN_RE = re.compile(r"[B-DF-HJ-NP-TV-Z]{3}")
# "Aplicar cupón en el pago: CODE" — a few words between the keyword and a
# colon right before the code (same digit / promo-shape rules apply).
_COUPON_COLON_RE = re.compile(
    r"(?i:c[oó]digo|cup[oó]n|cupon|cup[aã]o|cupao|cupom|coupon|code|promo)[^\n:<>]{0,25}:\s*([A-Z0-9]{5,15})\b")


def _letters_code(code: str) -> bool:
    """A letters-only token passes as a code only in Amazon's 8-character
    promo-code shape with a consonant run no word has ("IEIZDMXY"), so plain
    words after 'cupón' ("AHORRAS", "APLICADO") still never become chips."""
    return len(code) == 8 and code.isalpha() and bool(_CONSONANT_RUN_RE.search(code))


def extract_coupon_code(text: str) -> str:
    """Pull a checkout coupon code out of free text/HTML, or '' if none found."""
    if not text:
        return ""
    m = _COUPON_MARKUP_RE.search(text)
    if m and m.group(1).upper() not in _COUPON_STOPWORDS:
        return m.group(1)
    plain = re.sub(r"<[^>]+>", " ", text)        # drop HTML tags so adjacency holds
    for rx in (_COUPON_CODE_RE, _COUPON_COLON_RE):
        for m in rx.finditer(plain):
            code = m.group(1)
            if code in _COUPON_STOPWORDS:
                continue
            if any(ch.isdigit() for ch in code) or _letters_code(code):
                return code                      # digit (or promo-code shape) -> real code
    return ""


# ---------------------------------------------------------------------------
# Non-Amazon store tabs (AliExpress / PCComponentes): a transversal side
# collector. Every source we already fetch also reports any direct product
# link for these stores; everything lands together in one tab per store.
# ---------------------------------------------------------------------------
STORE_TAB_KEYS = {"aliexpress": "data/aliexpress.json", "pcc": "data/pccomponentes.json"}
_STORE_ITEMS: dict = {"aliexpress": [], "pcc": [], "worten": []}   # reset each run

# Worten detection through ANY link form: direct product pages, affiliate
# deep links that carry the target in a query param (Awin "ued"), and short
# links (tidd.ly = Awin, t.ly, bit.ly, ...) resolved ONCE and cached in R2.
SHORT_CACHE_KEY = "data/short_cache.json"
_SHORT_CACHE: dict = {}          # short url -> clean worten product url ("" = not worten)
_SHORT_OPENED = [0]
_WT_MAX_OPEN = 60                # new short links opened per run (rest next run)
_WT_SHORT_HOSTS = ("tidd.ly", "t.ly", "bit.ly", "tinyurl.com", "cutt.ly", "rb.gy", "is.gd",
                   "s.id", "shorturl.at", "tny.im", "rebrand.ly", "bl.ink", "awin1.com")


def _clean_worten(u: str) -> str:
    return re.sub(r"[?#].*$", "", html.unescape(u)).rstrip(").,;/")


def resolve_to_worten(u: str, mentions_worten: bool = False) -> str:
    """Clean worten.pt product URL behind any link form, or "" if not Worten."""
    u = html.unescape(u)
    if "worten.pt/produtos/" in u:
        return _clean_worten(u)
    try:
        for vals in parse_qs(urlparse(u).query).values():
            for v in vals:
                v = unquote(v)
                if "worten.pt/produtos/" in v:
                    return _clean_worten(v)
    except ValueError:
        pass
    host = re.sub(r"^www\.", "", urlparse(u).netloc.lower())
    if not any(host == h or host.endswith("." + h) for h in _WT_SHORT_HOSTS):
        return ""
    key = u.split("#", 1)[0]
    if key in _SHORT_CACHE:
        return _SHORT_CACHE[key]
    # Only open a short link when it can plausibly be Worten: Awin's tidd.ly /
    # awin1 links, or any shortener in a post that mentions Worten.
    if not (mentions_worten or host in ("tidd.ly", "awin1.com")):
        return ""
    if _SHORT_OPENED[0] >= _WT_MAX_OPEN:
        return ""
    _SHORT_OPENED[0] += 1
    try:
        final = requests.get(key, headers=_BROWSER_HEADERS, timeout=20, allow_redirects=True).url
    except requests.RequestException:
        return ""                    # retried next run
    w = _clean_worten(final) if "worten.pt/produtos/" in final else ""
    _SHORT_CACHE[key] = w
    return w
# Non-Amazon rows a provider queues for its OWN tab (state_key -> [row dicts]);
# drained by scan_amazon_list and shown with a store badge. Reset per run.
_EXTRA_ROWS: dict = {}
_CUR_TAB: list = [None]   # state_key whose provider is running (its store links join that tab too)
_CUR_SRC: list = [""]     # real name of the source being read (shown on hover; from secrets at runtime)


def _src_host(u) -> str:
    if isinstance(u, (list, tuple)):
        u = u[0] if u else ""
    if isinstance(u, dict):
        u = u.get("url", "")
    return re.sub(r"^www\.", "", urlparse(u or "").netloc.lower())


def tab_source_names() -> dict:
    """state_key -> who publishes that tab's web deals (site host), built from
    the configured secrets at runtime, so no source name lives in the code."""
    env = os.environ.get
    m = {"data/amazon_links.json": AMAZON_WEB_PAGES, "data/deluxe.json": SOURCES.get("deluxe_pages"),
         "data/chollo.json": SOURCES.get("chollo_visit_base"),
         "data/dez.json": env("DEZ_URL") or SOURCES.get("dez_api"), "data/mi.json": SOURCES.get("mi_api"),
         "data/cholloes.json": SOURCES.get("cholloes_pages"), "data/camel.json": SOURCES.get("camel_feeds"),
         "data/titas.json": SOURCES.get("titas_direct") or SOURCES.get("titas_proxy"),
         "data/terapia.json": SOURCES.get("terapia_api") or env("TERAPIA_API"),
         "data/dib.json": env("DIB_URL") or SOURCES.get("dib_url"),
         "data/g4.json": SOURCES.get("g4_feed") or env("G4_FEED"), "data/xaxu.json": env("XAXU_URL"),
         "data/bom.json": env("BOM_URL") or SOURCES.get("bom_url"),
         "data/pg.json": _pg_cfg().get("base"), "data/sa.json": env("SA_URL"),
         "data/ck.json": _ck_cfg().get("base")}
    for k, cfg in EXTRA_FEEDS.items():
        m[f"data/{k}.json"] = (cfg or {}).get("url", "")
    return {k: _src_host(v) for k, v in m.items() if v}
# The only tabs that also list other stores' deals; every other tab stays Amazon-only.
OTHER_STORE_TABS = {"data/amazon_links.json", "data/descontos.json", "data/dez.json",
                    "data/nas.json", "data/dib.json", "data/ck.json", "data/dn.json"}
# ...except these stores (and anything reached through an Awin link), which every
# tab shows, each with its own coloured dot.
FEATURED_SHOPS = {"Worten", "AliExpress", "PCComponentes", "Prozis"}
_AWIN_HOSTS = ("tidd.ly", "awin1.com")
# Tabs whose source shows no prices: only Keepa all-time lows are listed.
LOW_ONLY_TABS = {"data/pg.json"}


def _is_awin(url: str) -> bool:
    host = re.sub(r"^www\.", "", urlparse(url).netloc.lower())
    return any(host == h or host.endswith("." + h) for h in _AWIN_HOSTS)


def _featured_row(r: dict) -> bool:
    return bool(r.get("wt") or r.get("aw") or r.get("shop") in FEATURED_SHOPS)
_SHOP_NAMES = {"aliexpress": "AliExpress", "pcc": "PCComponentes", "pccomponentes": "PCComponentes",
               "worten": "Worten"}


def tab_other(shop: str, url: str, date: str = "", coupon: str = "", name: str = ""):
    """Queue a non-Amazon deal for the tab whose provider is running, badged
    with its store, so every list shows every store its source publishes."""
    key = _CUR_TAB[0]
    if not key or not url:
        return
    shop = _SHOP_NAMES.get(shop.lower(), shop[:1].upper() + shop[1:] if shop else "Outra loja")
    if shop.lower() == "prozis":
        shop = "Prozis"
    row = {"url": url, "date": date or "", "shop": shop, "name": name or "Produto " + shop}
    if _CUR_SRC[0]:
        row["src"] = _CUR_SRC[0]
    if _is_awin(url):
        row["aw"] = 1
    if key not in OTHER_STORE_TABS and not _featured_row(row):
        return
    if coupon:
        row["coupon"] = coupon
    if shop == "Worten":
        row["wt"] = 1
    rows = _EXTRA_ROWS.setdefault(key, [])
    if not any(r["url"] == url for r in rows):
        rows.append(row)
_STORE_PATTERNS = (
    ("aliexpress", re.compile(r"https?://(?:s\.click\.|[a-z]{2}\.|www\.)?aliexpress\.[a-z.]{2,6}/[^\s\"'<>\\]+", re.I)),
    ("pcc", re.compile(r"https?://(?:www\.)?pccomponentes\.(?:com|pt)/[^\s\"'<>\\]+", re.I)),
)


def _store_link_ok(store: str, url: str) -> bool:
    """Keep product-looking links only (not category/banner/host-only pages)."""
    if re.match(r"https?://[^/]+/*$", url):           # bare domain -> junk
        return False
    if store == "aliexpress":
        return "/item/" in url or "s.click." in url   # product page or affiliate short link
    path = url.split("/", 3)[-1] if url.count("/") >= 3 else ""
    return path.count("-") >= 3                       # pcc product slugs are long


def _store_slug_name(url: str) -> str:
    """Fallback store-product name from a URL slug ('' when it is just an id)."""
    seg = [s for s in re.sub(r"[?#].*$", "", url).split("/") if s]
    if not seg:
        return ""
    name = re.sub(r"[-_]+", " ", re.sub(r"\.html?$", "", seg[-1])).strip()
    return "" if re.fullmatch(r"[0-9 ]*", name) else _clean_name(name)


def store_add(store: str, url: str, date: str = "", coupon: str = "", name: str = ""):
    _STORE_ITEMS[store].append({"url": url, "date": date or "", "src": _CUR_SRC[0],
                                "coupon": coupon or "", "name": name or ""})
    tab_other(store, url, date, coupon, name)


def store_scan_text(text: str, date: str = "", name: str = ""):
    """Side collector: pull direct store product links out of any source text."""
    if not text:
        return
    cpn = extract_coupon_code(text)
    for store, pat in _STORE_PATTERNS:
        for u in pat.findall(text):
            u = html.unescape(u).rstrip(").,;")
            if _store_link_ok(store, u):
                store_add(store, u, date, cpn, name or _store_slug_name(u))
    # Worten through any link form (direct, affiliate deep link, short link).
    plain = html.unescape(text)
    mentions = "worten" in plain.lower()
    for u in dict.fromkeys(re.findall(r"https?://[^\s\"'<>\\]+", plain)):
        w = resolve_to_worten(u.rstrip(").,;"), mentions)
        if w:
            store_add("worten", w, date, cpn, name or _store_slug_name(w))


def _coupon_targets(post_html: str, code: str, urls: list) -> list:
    """Which links of a post a coupon belongs to. One- or two-product posts:
    all of them. Round-up posts (3+ links) usually give a code for ONE item,
    right next to its link: only the link nearest to the code gets it."""
    if len(urls) < 3:
        return urls
    marks = []                                   # (position, url) for every product link
    for m in re.finditer(r'href="([^"]+)"', post_html):
        for u in extract_amazon_urls(html.unescape(m.group(1))):
            if u in urls:
                marks.append((m.start(), u))
    hits = [m.start() for m in re.finditer(re.escape(code), post_html)]
    if not marks or not hits:
        return []
    out = []
    for h in hits:
        # nearest link; on a tie the one BEFORE the code (codes follow their link)
        pos, u = min(marks, key=lambda pm: (abs(pm[0] - h), pm[0] > h))
        if u not in out:
            out.append(u)
    return out


# Tabs whose channel posts in big bursts -> preview pages read per run.
BUSY_TG_TABS = {"data/dn.json": 5}
# Repeated under every post of such channels (cashback invites, one generic
# store link that opens no product): never a deal.
_NOT_A_DEAL = re.compile(r"letyshops\.|beruby\.|lovable\.app|temu\.to/", re.I)
_LINE_PRICE = re.compile(r"\d[\d.]*,\d{2}\s*€")


def _line_deal_names(html_text: str) -> dict:
    """{link: "product · price"} for posts that open with a slogan or list many
    products: the name is on the last line with a price above each link."""
    out: dict = {}
    prev = cur = ""
    for raw in re.split(r"<br\s*/?>", html_text or ""):
        links = [html.unescape(u) for u in re.findall(r'href="(https?://[^"]+)"', raw)]
        t = html.unescape(re.sub(r"<[^>]+>", "", raw)).replace("*", "")
        t = re.sub(r"https?://\S+", "", t)
        t = re.sub(r"^[^\w(]*(?:\(?\d{1,2}[.)]+\)?\s+|\d\ufe0f?\u20e3\s*)?[^\w(]*", "", t).strip()
        m = _LINE_PRICE.search(t)
        if m and re.search(r"(?i)\b(?:portes|envio|poupas?)\b", t[:m.start()]):
            pass                                  # shipping cost / saving, not the price
        elif m:
            name = re.sub(r"[\s—–:(-]+$", "", t[:m.start()])
            name = name if len(name) >= 8 else prev
            if name:
                cur = f"{_clean_name(name[:110])} · {m.group(0)}"
        elif len(t) >= 8 and not links:
            prev = t
        for u in links:
            if cur:
                out.setdefault(u, cur)
    return out


def _post_text_name(html_text: str) -> str:
    """Product name from a Telegram post body (tags and links stripped)."""
    t = re.sub(r"<[^>]+>", " ", html_text or "")
    t = re.sub(r"https?://\S+", " ", t)
    return _clean_name(re.sub(r"\s+", " ", t).strip()[:90])


# aliexpress.us item ids are the global (.com/.es) id plus this fixed offset,
# so the same product gets one canonical key whichever domain a source used.
_ALI_US_ID_OFFSET = 2251799813685248


def _store_dedupe_key(url: str) -> str:
    m = re.search(r"aliexpress\.[a-z.]+/item/(\d+)", url)
    if m:
        iid = int(m.group(1))
        if iid >= _ALI_US_ID_OFFSET:
            iid -= _ALI_US_ID_OFFSET
        return f"ali:{iid}"
    return re.sub(r"[?#].*$", "", url).rstrip("/")


def _name_tokens(name: str) -> list:
    """Accent-folded lowercase word tokens of a product name (for fuzzy dedupe).
    Metadata tails after '|' (price, condition) are not part of the name."""
    s = (name or "").split("|", 1)[0]
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", s)


def _same_product(a: list, b: list) -> bool:
    """Two names are the same product when they agree on the first two words and
    share >=70% of their vocabulary. Conservative on purpose: 'chollo pack 4x
    aceite...' vs 'chollo aceite...' (different deals) stays separate."""
    if len(a) < 2 or len(b) < 2 or a[:2] != b[:2]:
        return False
    inter = len(set(a) & set(b))
    union = len(set(a) | set(b))
    return union > 0 and inter / union >= 0.7


def _store_row_score(store: str, l: dict) -> int:
    """Which duplicate to keep: direct store product link beats a deal-page
    link, then having a coupon, then having a real name."""
    s = 0
    url = l.get("url", "")
    if (store == "aliexpress" and re.search(r"aliexpress\.[a-z.]+/item/", url)) or \
       (store == "pcc" and "pccomponentes." in url):
        s += 4
    if l.get("coupon"):
        s += 2
    if l.get("name") and not l["name"].startswith("Produto "):
        s += 1
    return s


def write_store_tabs(cleared: dict):
    """Merge this run's collected store links into each tab's state in R2:
    dedupe by product, keep first-seen dates, drop opened/cleared, newest first."""
    now_iso = datetime.now(timezone.utc).isoformat()
    for store, key in STORE_TAB_KEYS.items():
        state = r2_get_amazon_links(key)
        merged = {_store_dedupe_key(l.get("url", "")): l for l in state.get("links", [])}
        fresh = 0
        for it in _STORE_ITEMS.get(store) or []:
            k = _store_dedupe_key(it["url"])
            prev = merged.get(k)
            if prev:   # upgrade what we now know; newer date = re-published
                if it.get("date") and it["date"] > (prev.get("date") or ""):
                    prev["date"] = it["date"]
                if it.get("coupon") and not prev.get("coupon"):
                    prev["coupon"] = it["coupon"]
                if it.get("src") and not prev.get("src"):
                    prev["src"] = it["src"]
                pn = prev.get("name") or ""
                if it.get("name") and (not pn or pn.startswith("Produto ")
                                       or re.fullmatch(r"[0-9 ]+", pn)):
                    prev["name"] = it["name"]
            else:
                it["date"] = it.get("date") or now_iso
                merged[k] = it
                fresh += 1
        links = [l for l in merged.values() if l.get("url") and not _hidden(cleared, l["url"], l.get("date", ""))]
        # Collapse cross-source duplicates of the same product (direct link vs
        # deal page vs second short link). Best row wins; coupon and freshest
        # date are inherited from the dropped copies.
        kept: list = []
        for l in sorted(links, key=lambda x: _store_row_score(store, x), reverse=True):
            toks = _name_tokens(l.get("name", ""))
            dup = None
            if not (l.get("name") or "").startswith("Produto "):   # placeholders: URL dedupe only
                dup = next((k2 for k2 in kept if _same_product(toks, k2["_t"])), None)
            if dup is not None:
                if l.get("coupon") and not dup.get("coupon"):
                    dup["coupon"] = l["coupon"]
                if (l.get("date") or "") > (dup.get("date") or ""):
                    dup["date"] = l["date"]
                continue
            l["_t"] = toks
            kept.append(l)
        for l in kept:
            l.pop("_t", None)
        links = kept
        links.sort(key=lambda l: l.get("date", ""), reverse=True)
        links = links[:300]
        label = "AliExpress" if store == "aliexpress" else "PCComponentes"
        for l in links:
            # id-only slug and no source gave a name yet -> generic placeholder
            if not l.get("name") or re.fullmatch(r"[0-9 ]+", l["name"]):
                l["name"] = f"Produto {label}"
        for l in links:                      # tidy: drop empty coupon / source fields
            if not l.get("coupon"):
                l.pop("coupon", None)
            if not l.get("src"):
                l.pop("src", None)
        r2_put_amazon_links({"updated": now_iso, "links": links}, key)
        log.info("[%s] store tab: %d links (%d new this run)", key, len(links), fresh)


# ---------------------------------------------------------------------------
# "xaxu" tab: a deals site's newest-first stream (its home listing, N pages).
# Its outbound "go to the deal" links sit behind a bot challenge (never
# bypassed), so each Amazon card's ASIN comes from a Keepa title search,
# accepted only when title, numbers and price agree; those rows get the direct
# amazon.es link. Cards without a confident match keep a row that opens the
# deal page. AliExpress / PcComponentes cards join their store tabs. The base
# URL lives in a secret (XAXU_URL).
# ---------------------------------------------------------------------------
XAXU_KEY = "data/xaxu.json"
XAXU_PAGES = int(os.environ.get("XAXU_PAGES", "4"))          # ~4h of posts per page


def _xaxu_when(txt: str, now: datetime) -> str:
    """'hace 1 h, 6 m' / 'hace 54 m' / 'hace 2 d' -> ISO time; '' otherwise
    (older cards only show a day like '21 oct.')."""
    t = " ".join((txt or "").split()).lower()
    m = re.fullmatch(r"hace\s+(?:(\d+)\s*d[a-zí]*,?\s*)?(?:(\d+)\s*h,?\s*)?(?:(\d+)\s*m(?:in)?)?", t)
    if m and any(m.groups()):
        d, h, mi = (int(x or 0) for x in m.groups())
        return (now - timedelta(days=d, hours=h, minutes=mi)).replace(second=0, microsecond=0).isoformat()
    return ""


def _xaxu_img_time(sess, base: str, did: str) -> str:
    """Publication time from the deal image's Last-Modified header (fallback)."""
    try:
        lm = sess.head(f"{base}/images/deals/{did}_1.jpg", timeout=20).headers.get("Last-Modified")
        return email.utils.parsedate_to_datetime(lm).astimezone(timezone.utc).isoformat() if lm else ""
    except (requests.RequestException, TypeError, ValueError):
        return ""


def _code_field(txt: str) -> str:
    """A dedicated code field holds either a bare code or a description
    ('Descuento en carrito'). A single upper-case token is a code even
    without digits; otherwise fall back to the generic extractor."""
    t = " ".join(html.unescape(txt or "").split())
    if re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{3,19}", t) and t not in _COUPON_STOPWORDS:
        return t
    return extract_coupon_code("cupón " + t)


XAXU_MAP_KEY = "data/xaxu_map.json"
XAXU_SEARCH_MAX = int(os.environ.get("XAXU_SEARCH_MAX", "1"))   # Keepa searches per run (10 tokens each)
_XAXU_UNMAPPED: list = []   # Amazon cards without a confirmed ASIN this run
_XAXU_CTX: dict = {}        # run context (hide-on-open map) set before the tabs loop

_KP_STOP = {"de", "del", "la", "el", "los", "las", "con", "para", "en", "y", "a", "al",
            "por", "un", "una", "o", "e", "the", "and", "for", "with", "of", "x"}


def _kp_tokens(s: str) -> list:
    """Accent-folded tokens; letters and digits split ('40kPa' -> 40, kpa) so
    both titles tokenize the same way whatever their spacing."""
    s = unicodedata.normalize("NFKD", (s or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"(?<=\d)(?=[a-z])|(?<=[a-z])(?=\d)", " ", s)
    return [t for t in re.findall(r"[a-z0-9]+", s) if t not in _KP_STOP]


def _eur(txt: str) -> float:
    """'1.299,00€' -> 1299.0 ; '' -> 0."""
    t = re.sub(r"[^\d,.]", "", txt or "").replace(".", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return 0.0


def _xaxu_keepa_match(title: str, prices: tuple) -> tuple:
    """Find the card's ASIN with a Keepa title search (10 tokens) and accept a
    result only when it is clearly the same product: (almost) every word of
    the card title, every number (40 kPa, pack of 2, model codes) and, when the
    words alone are not decisive, the price. Returns (asin or "", tokensLeft);
    asin is None when the API gave no answer (retried next run)."""
    try:
        d = requests.get("https://api.keepa.com/search", timeout=60, params={
            "key": KEEPA_API_KEY, "domain": KEEPA_DOMAIN, "type": "product",
            "term": title, "stats": 1, "history": 0}).json()
    except (requests.RequestException, ValueError) as e:
        log.warning("xaxu keepa search: %s", e)
        return None, None
    left = d.get("tokensLeft")
    prods = d.get("products")
    if prods is None:
        return None, left
    q = set(_kp_tokens(title))
    if len(q) < 2:
        return "", left
    nums = {t for t in q if t.isdigit()}
    scored = []
    for pr in prods:
        c = set(_kp_tokens(pr.get("title") or ""))
        if not c or not pr.get("asin"):
            continue
        cov = len(q & c) / len(q)
        cur = (pr.get("stats") or {}).get("current") or []
        vals = [cur[i] / 100 for i in (0, 1, 18, 10, 7)
                if i < len(cur) and isinstance(cur[i], int) and cur[i] > 0]
        price_ok = any(abs(v - ref) / ref <= 0.07 for v in vals for ref in prices if ref)
        scored.append((round(cov, 3), nums <= c, price_ok, pr["asin"]))
    scored.sort(reverse=True)
    ok = [x for x in scored if x[1] and (x[0] >= 0.75 or (x[0] >= 0.6 and x[2]))]
    if not ok:
        return "", left
    best = ok[0]
    rival = next((x for x in scored if x[3] != best[3]), None)
    # Two near-identical candidates (colour/size variants): only the price can
    # tell them apart; otherwise leave the card on the deal page.
    if rival and rival[1] and rival[0] >= best[0] - 0.05 and not (best[2] and not rival[2]):
        return "", left
    return best[3], left


def get_xaxu_items() -> list:
    """items_fn for the xaxu tab: (amazon_url, date, coupon, low, name) for the
    Amazon cards whose ASIN is known; cards still without one go to
    _XAXU_UNMAPPED (their row opens the deal page). Per card, the ASIN and the
    first-seen time are cached, so each card costs one search, once."""
    _XAXU_UNMAPPED.clear()
    base = os.environ.get("XAXU_URL", "").rstrip("/")
    if not base:
        return []
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    now = datetime.now(timezone.utc)
    xmap: dict = r2_get_amazon_links(XAXU_MAP_KEY).get("m", {})
    out, seen, searches, cards, done = [], set(), 0, 0, 0
    for page in range(1, XAXU_PAGES + 1):
        try:
            h = sess.get(f"{base}/" + (f"?page={page}" if page > 1 else ""), timeout=30).text
        except requests.RequestException as e:
            log.warning("xaxu page %d: %s", page, e)
            break
        arts = re.findall(r'<article class="fich">(.*?)</article>', h, re.S)
        if not arts:
            break
        for c in arts:
            m = re.search(r'<h3><a href="([^"]+/(\d+)/)"[^>]*>([^<]+)</a>', c)
            if not m or m.group(2) in seen:
                continue
            seen.add(m.group(2))
            cards += 1
            url, did = m.group(1), m.group(2)
            if url.startswith("/"):
                url = base + url
            title = _clean_name(html.unescape(m.group(3)))
            store = (re.search(r'data-ga-store-name="([^"]+)"', c) or [None, ""])[1].lower()
            ent = xmap.get(did) or {}
            date = ent.get("d", "")
            if not date:   # first sight: the card's relative time (minute-exact)
                tm = re.search(r'class="time">\s*([^<]+)', c)
                date = (_xaxu_when(tm.group(1) if tm else "", now)
                        or _xaxu_img_time(sess, base, did) or now.isoformat())
            coupon = _code_field((re.search(r'<div class="code"><span>([^<]*)</span>', c) or [None, ""])[1])
            if store.startswith("aliexpress"):
                store_add("aliexpress", url, date, coupon, title)
                continue
            if store.startswith("pccomponentes"):
                store_add("pcc", url, date, coupon, title)
                continue
            if store != "amazon":
                if store:
                    tab_other(store.split(".")[0], url, date, coupon, title)
                continue
            cost = (re.search(r'class="cost">([^<]+)<', c) or [None, ""])[1].strip()
            offr = (re.search(r'class="offr">([^<]+)<', c) or [None, ""])[1].strip()
            prct = (re.search(r'class="prct">\(?([^<)]+)\)?<', c) or [None, ""])[1].strip()
            asin = ent.get("a")
            if asin is None and KEEPA_API_KEY and searches < XAXU_SEARCH_MAX:
                searches += 1
                done += 1
                asin, left = _xaxu_keepa_match(title, (_eur(cost), _eur(offr)))
                if left is not None and left < 70:
                    searches = XAXU_SEARCH_MAX     # leave the next run's pricing budget
                if asin is not None:
                    asin = asin or "-"
            xmap[did] = {"d": date, **({"a": asin} if asin else {})}
            name = title + (" · " + cost + (f" ({prct})" if prct else "") if cost else "")
            if _hidden(_XAXU_CTX.get("cleared") or {}, url, date):
                continue   # already opened while its row still pointed to the deal page
            if asin and asin != "-":
                out.append((f"https://www.amazon.es/dp/{asin}", date, coupon, False, name))
            else:
                row = {"url": url, "date": date, "name": name,
                       "img": f"{base}/images/deals/thumbnails/{did}_1_thumb_118_118.webp"}
                if coupon:
                    row["coupon"] = coupon
                _XAXU_UNMAPPED.append(row)
    if len(xmap) > 5000:
        xmap = dict(sorted(xmap.items(), key=lambda kv: int(kv[0]))[-5000:])
    r2_put_amazon_links({"m": xmap}, XAXU_MAP_KEY)
    log.info("xaxu: %d cards, %d Amazon with ASIN, %d without yet, %d Keepa searches",
             cards, len(out), len(_XAXU_UNMAPPED), done)
    return out


def xaxu_add_unmapped(state: dict, cleared: dict):
    """After the tab is written: add the Amazon cards still without an ASIN
    (row opens the deal page), unless opened/hidden; newest first."""
    if state is None or not _XAXU_UNMAPPED:
        return
    links = state.get("links", [])
    have = {l["url"] for l in links}
    for r in _XAXU_UNMAPPED:
        if r["url"] not in have and not _hidden(cleared, r["url"], r.get("date", "")):
            links.append(r)
    _epoch = datetime.min.replace(tzinfo=timezone.utc)
    links.sort(key=lambda l: _parse_dt(l.get("date")) or _epoch, reverse=True)
    state["links"] = links
    r2_put_amazon_links(state, XAXU_KEY)


# ASIN map for the community deals site: thread id -> ASIN ("" = deal page
# checked, no Amazon link found). Persisted in R2 so each page is fetched once.
CHOLLO_MAP_KEY = "data/chollo_map.json"
CHOLLO_MAX_DEAL_FETCH = int(os.environ.get("CHOLLO_MAX_DEAL_FETCH", "25"))


def get_chollo_items() -> list[tuple[str, str, str, bool, str]]:
    """Community deals site: read its 4 listing sections (front, most-voted,
    rising, new). Each listing embeds one JSON object per deal (title, dates,
    coupon, merchant). The merchant-redirect endpoint is bot-blocked (403), so
    the ASIN comes from the deal page's embedded price-comparison widget,
    cached forever by thread id (capped per run, paced).
    Returns (amazon_url, iso_date, coupon, low, name) tuples."""
    out: list[tuple[str, str, str, bool, str]] = []
    base = (SOURCES.get("chollo_visit_base") or "").rstrip("/")
    if not base:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    threads: dict[str, dict] = {}
    for path in ("", "/mas-votados", "/populares", "/nuevos"):
        try:
            h = sess.get(f"{base}{path}", timeout=30).text
        except requests.RequestException as e:
            log.error("chollo list %s: %s", path or "/", e)
            continue
        for m in re.finditer(r"data-vue3='(\{\"name\":\"ThreadMainListItemNormalizer\".*?\})'", h):
            try:
                t = json.loads(html.unescape(m.group(1)))["props"]["thread"]
            except (ValueError, KeyError, TypeError):
                continue
            merchant = (t.get("merchant") or {}).get("merchantUrlName") or ""
            tid = str(t.get("threadId") or "")
            if not tid:
                continue
            # Other tracked stores: merchant link is unreachable (blocked
            # redirect), so the row opens the deal page itself.
            st = {"es.aliexpress.com": "aliexpress", "aliexpress.com": "aliexpress",
                  "pccomponentes.com": "pcc", "www.pccomponentes.com": "pcc"}.get(merchant)
            if st:
                ts0 = t.get("publishedAt")
                store_add(st, f"{base}/ofertas/{t.get('titleSlug', 'x')}-{tid}",
                          datetime.fromtimestamp(int(ts0), timezone.utc).isoformat() if ts0 else "",
                          extract_coupon_code("cupón " + (t.get("voucherCode") or "")),
                          _clean_name(t.get("title", "")))
                continue
            if merchant != "amazon.es":
                if merchant:
                    ts0 = t.get("publishedAt")
                    tab_other(re.sub(r"^(www|es)\.", "", merchant).split(".")[0],
                              f"{base}/ofertas/{t.get('titleSlug', 'x')}-{tid}",
                              datetime.fromtimestamp(int(ts0), timezone.utc).isoformat() if ts0 else "",
                              extract_coupon_code("cupón " + (t.get("voucherCode") or "")),
                              _clean_name(t.get("title", "")))
                continue
            if tid not in threads:
                threads[tid] = t
    state = r2_get_amazon_links(CHOLLO_MAP_KEY)
    tmap: dict = state.get("t", {})
    fetched = 0
    for tid, t in threads.items():
        asin = tmap.get(tid)
        if asin is None or asin == "":        # never looked at / legacy miss
            if fetched >= CHOLLO_MAX_DEAL_FETCH:
                continue                      # picked up on a later run
            fetched += 1
            # The deal button's redirect carries the merchant URL in its
            # Location header. Read it without following (no store hit).
            redirected = False
            try:
                r = sess.get(f"{base}/visit/threadmain/{tid}", timeout=30, allow_redirects=False)
                redirected = r.status_code in (301, 302, 303, 307, 308)
                loc = unquote(r.headers.get("Location", ""))
            except requests.RequestException:
                loc = ""
            am = re.search(r"amazon\.[a-z.]+/(?:[^?\s]*?/)?dp/([A-Z0-9]{10})", loc)
            if not am and not redirected:     # blocked: try the deal page itself
                try:
                    page = sess.get(f"{base}/ofertas/{t.get('titleSlug', 'x')}-{tid}",
                                    timeout=30).text
                except requests.RequestException as e:
                    log.warning("chollo deal %s: %s", tid, e)
                    continue
                am = (re.search(r"oferta\\?/amazon_([a-zA-Z0-9]{10})\b", page)
                      or re.search(r"amazon\.es\\?/(?:[^\"'<>\s]*?\\?/)?dp\\?/([A-Z0-9]{10})", page))
                if not am:
                    continue                  # not cached: retried next run
            asin = am.group(1).upper() if am else "-"
            tmap[tid] = asin                  # "-" caches real non-Amazon/misses
        if asin == "-":
            continue
        ts = t.get("publishedAt")
        date = datetime.fromtimestamp(int(ts), timezone.utc).isoformat() if ts else ""
        # voucherCode is sometimes descriptive text ("Cupón 23% descuento"), not
        # a code — keep only a real typable code for the click-to-copy chip.
        voucher = extract_coupon_code("cupón " + (t.get("voucherCode") or ""))
        out.append((f"https://www.amazon.es/dp/{asin}", date, voucher, False,
                    _clean_name(t.get("title", ""))))
    if len(tmap) > 20000:                     # keep the map bounded
        tmap = dict(list(tmap.items())[-20000:])
    r2_put_amazon_links({"t": tmap}, CHOLLO_MAP_KEY)
    log.info("chollo: %d amazon.es deals (%d with coupon) across 4 sections, %d pages fetched",
             len(out), sum(1 for o in out if o[2]), fetched)
    return out


# Highlighted / Prime-guaranteed buyable price series — read from Keepa's
# official stats (stats.min = all-time, stats.current = now):
#   0 Amazon · 8 Lightning/flash deal · 18 Buy Box · 33 New Prime-exclusive
# Generic "New" (1) and 3rd-party FBM/FBA (7/10) are EXCLUDED — volatile marketplace
# spikes that gave false 'not at min'. stats.current is -1 for an ended Lightning,
# so it never counts a stale flash price as the current price.
KEEPA_PRICE_SERIES = (0, 8, 18, 33)
# Sales signals: 'bought in past month' floor, top-N rank in a subcategory /
# the root category, and 'rising' = current rank at most half its 30-day average.
KEEPA_SOLD_MIN = int(os.environ.get("KEEPA_SOLD_MIN", "200"))
KEEPA_TOP_SUB = int(os.environ.get("KEEPA_TOP_SUB", "20"))
KEEPA_TOP_ROOT = int(os.environ.get("KEEPA_TOP_ROOT", "200"))
KEEPA_TREND_RATIO = 0.5
KEEPA_TREND_MAX_RANK = 30000
KEEPA_TYPE_NAMES = {0: "Amazon", 8: "Oferta-relâmpago", 18: "Buy Box", 33: "Prime exclusive"}


_KEEPA_TITLES: dict = {}    # ASIN -> title seen in a /product response this run


def keepa_low_refresh(asins: list, low_cache: dict, max_count: int = KEEPA_MAX_PRICE_PER_RUN,
                      new_cap: int = 0) -> int:
    """Refresh the all-time-low flag for ASINs (transversal to every tab) and
    mutate low_cache: {asin: {"low": bool, "checked": iso}}. A 24h TTL plus a
    per-run cap keep token use ~1/product. Returns how many were (re)priced."""
    if not KEEPA_API_KEY or not asins or max_count <= 0:
        return 0
    now = datetime.now(timezone.utc)
    ttl = timedelta(hours=KEEPA_TTL_HOURS)
    stale, new = [], []
    for a in asins:
        if not a or a in stale or a in new:
            continue
        c = low_cache.get(a)
        if not c or "checked" not in c:
            new.append(a)       # never priced: no photo / dot yet
            continue
        fresh = False
        if c and "checked" in c:
            try:
                fresh = (now - datetime.fromisoformat(c["checked"])) < ttl
            except (ValueError, KeyError):
                fresh = False
        if not fresh:
            stale.append(a)
    # Never-priced ASINs go first and may use the whole remaining run pot
    # (new_cap), so a fresh burst gets its photo on first appearance; plain
    # TTL re-checks stay within this tab's fair slice (max_count).
    new = new[:max(max_count, new_cap)]
    stale = new + stale[:max(0, max_count - len(new))]
    done = 0
    for i in range(0, len(stale), 100):
        batch = stale[i:i + 100]
        try:
            r = requests.get("https://api.keepa.com/product",
                             params={"key": KEEPA_API_KEY, "domain": KEEPA_DOMAIN,
                                     "asin": ",".join(batch), "stats": 180, "category": 1}, timeout=60)
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            log.error("keepa low refresh failed: %s", e)
            break
        if "products" not in data:   # out of tokens / error -> stop, retry later
            log.warning("keepa low: no products (tokensLeft %s)", data.get("tokensLeft"))
            break
        prods = {p.get("asin"): p for p in (data.get("products") or [])}
        for a in batch:
            p = prods.get(a) or {}
            st = p.get("stats") or {}
            mn_arr = st.get("min") or []
            cur_arr = st.get("current") or []
            lowest = current = lowtype = None
            for i in KEEPA_PRICE_SERIES:
                m = mn_arr[i][1] if (i < len(mn_arr) and isinstance(mn_arr[i], list)
                                     and isinstance(mn_arr[i][1], int) and mn_arr[i][1] > 0) else None
                c = cur_arr[i] if (i < len(cur_arr) and isinstance(cur_arr[i], int) and cur_arr[i] > 0) else None
                if m is not None and (lowest is None or m < lowest):
                    lowest, lowtype = m, i
                if c is not None and (current is None or c < current):
                    current = c
            low = bool(lowest and current and current <= lowest * (1 + KEEPA_LOW_MARGIN))
            # Sales rank (csv 3) — popularity; lower = more popular, -1 = unranked.
            rank = cur_arr[3] if (len(cur_arr) > 3 and isinstance(cur_arr[3], int) and cur_arr[3] > 0) else None
            # First product image (medium variant) — just the CDN filename; the
            # browser loads the thumb straight from Amazon's image CDN. Free:
            # it rides in the same 1-token response.
            imgs = p.get("images") or []
            img = (imgs[0].get("m") or imgs[0].get("l") or "") if imgs and isinstance(imgs[0], dict) else ""
            t = _clean_name(p.get("title") or "")
            if t:
                _KEEPA_TITLES[a] = t   # same response, no extra token
            low_cache[a] = {"low": low, "checked": now.isoformat(),
                            "cat": p.get("rootCategory"),
                            "min": lowest, "lbl": KEEPA_TYPE_NAMES.get(lowtype, ""),
                            "rank": rank, "i": img, "kx": _keepa_extras(p)}
            done += 1
    kxs = [v.get("kx") or {} for v in low_cache.values()]
    log.info("keepa low: refreshed %d asins, %d now at all-time low (sales tags: %d top, %d sold/month, %d rising)",
             done, sum(1 for v in low_cache.values() if v.get("low")),
             sum(1 for k in kxs if k.get("top")), sum(1 for k in kxs if k.get("ms")),
             sum(1 for k in kxs if k.get("tr")))
    return done


def _keepa_extras(p: dict) -> dict:
    """Deal conditions Keepa already sends in the same response (no extra
    token): clip coupon, Subscribe&Save coupon, Prime-only / flash deal badge
    and the Subscribe&Save promo. Coupon values: >0 = cents off, <0 = % off."""
    kx = {}
    cp = p.get("coupon") or []
    if len(cp) > 0 and isinstance(cp[0], int) and cp[0]:
        kx["cp"] = cp[0]
    if len(cp) > 1 and isinstance(cp[1], int) and cp[1]:
        kx["sc"] = cp[1]
    for d in p.get("deals") or []:
        if not isinstance(d, dict):
            continue
        if "PRIME" in (d.get("accessType") or ""):
            kx["pr"] = 1
        if d.get("badge"):
            kx["db"] = d["badge"]
        break
    for pr in p.get("promotions") or []:
        if isinstance(pr, dict) and pr.get("type") == "SNS" and pr.get("discountPercent"):
            kx["sn"] = pr["discountPercent"]
            break
    kx.update(_keepa_sales(p))
    return kx


def _keepa_sales(p: dict) -> dict:
    """How well the product sells, from the same response: Amazon's 'bought in
    past month' (ms), the best rank in one of its categories (top = [rank, name]),
    and a rising flag (tr) when the current rank is well above its 30-day average."""
    out = {}
    ms = p.get("monthlySold")
    if isinstance(ms, int) and ms >= KEEPA_SOLD_MIN:
        out["ms"] = ms
    names = {c.get("catId"): c.get("name") for c in (p.get("categoryTree") or []) if isinstance(c, dict)}
    root = p.get("salesRankReference")
    best = None
    for cat, hist in (p.get("salesRanks") or {}).items():
        try:
            cat = int(cat)
        except ValueError:
            continue
        r = hist[-1] if isinstance(hist, list) and hist and isinstance(hist[-1], int) else -1
        limit = KEEPA_TOP_ROOT if cat == root else KEEPA_TOP_SUB
        if 0 < r <= limit and (best is None or r < best[0]):
            best = [r, names.get(cat, "")]
    if best:
        out["top"] = best
    st = p.get("stats") or {}
    cur, avg = (st.get("current") or [])[3:4], (st.get("avg30") or [])[3:4]
    if (cur and avg and isinstance(cur[0], int) and isinstance(avg[0], int) and 0 < cur[0] <= KEEPA_TREND_MAX_RANK
            and avg[0] > 0 and cur[0] <= avg[0] * KEEPA_TREND_RATIO):
        out["tr"] = 1
    return out


def keepa_titles(asins: list) -> tuple:
    """Fetch product titles from Keepa (paid) for ASINs we couldn't name any
    other way. history=0 keeps it to ~1 token per product. Returns
    (titles, queried): titles is {asin: name}; queried is the set of ASINs the
    API actually answered for (so callers can avoid ever re-querying them)."""
    titles, queried = {}, set()
    if not KEEPA_API_KEY or not asins:
        return titles, queried
    for i in range(0, len(asins), 100):
        batch = asins[i:i + 100]
        try:
            r = requests.get("https://api.keepa.com/product",
                             params={"key": KEEPA_API_KEY, "domain": KEEPA_DOMAIN,
                                     "asin": ",".join(batch), "history": 0, "stats": 0},
                             timeout=60)
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            log.error("keepa titles request failed: %s", e)
            break   # don't mark as queried — retry next run
        if "products" not in data:   # e.g. out of tokens -> don't mark queried
            log.warning("keepa titles: no products (tokens left: %s)", data.get("tokensLeft"))
            break
        queried.update(batch)
        for p in (data.get("products") or []):
            a = p.get("asin")
            t = _clean_name(p.get("title") or "")
            if a and t:
                titles[a] = t
    log.info("keepa titles: named %d, queried %d", len(titles), len(queried))
    return titles, queried


# We identify ourselves honestly to the reference site (its bot shield lets a
# named client through, and the owner can allow/deny it by name).
REF_UA = {"User-Agent": "DescontosBilbicos/1.0 (+https://descontosbilbicos.com)",
          "Accept-Language": "pt-PT,pt;q=0.9"}


def _reference_via_sitemap(sess, cutoff, origin: str, post_map: dict) -> list:
    """Fallback for when the reference site's REST API is closed to us.
    Its public sitemap carries <lastmod> per post, so we read only the
    sub-sitemaps that changed, then fetch each NEW post page once ever
    (cached by URL) to collect its outbound links. Returns the links."""
    links: list = []
    try:
        idx = sess.get(f"{origin}/wp-sitemap.xml", timeout=40, headers=REF_UA).text
    except requests.RequestException as e:
        log.error("reference sitemap: %s", e)
        return links
    subs = []
    for blk in re.findall(r"<sitemap>(.*?)</sitemap>", idx, re.S):
        loc = re.search(r"<loc>(.*?)</loc>", blk, re.S)
        lm = re.search(r"<lastmod>(.*?)</lastmod>", blk, re.S)
        if not loc or not lm or "post-sitemap" not in loc.group(1):
            continue
        d = _parse_dt(lm.group(1).strip())
        if d and d >= cutoff:
            subs.append(loc.group(1).strip())
    fetched = 0
    used: set = set()
    for sub in subs[:6]:                      # only the ones that changed
        try:
            x = sess.get(sub, timeout=40, headers=REF_UA).text
        except requests.RequestException:
            continue
        for blk in re.findall(r"<url>(.*?)</url>", x, re.S):
            loc = re.search(r"<loc>(.*?)</loc>", blk, re.S)
            lm = re.search(r"<lastmod>(.*?)</lastmod>", blk, re.S)
            if not loc or not lm:
                continue
            d = _parse_dt(lm.group(1).strip())
            if not d or d < cutoff:
                continue
            u = loc.group(1).strip()
            # Cache per URL *and* lastmod: the reference site re-promotes deals by
            # rewriting an OLD post (same URL, new product). Caching by URL alone
            # kept returning the old links, so the new ASIN was never banned.
            ck = u + "|" + lm.group(1).strip()
            used.add(ck)
            if ck in post_map:                # this version already mined
                links += [(x, d.isoformat()) for x in post_map[ck]]
                continue
            if fetched >= 25:                 # cap per run; rest next time
                continue
            fetched += 1
            try:
                h = sess.get(u, timeout=30, headers=REF_UA).text
            except requests.RequestException:
                continue
            # Only the post's OWN article block: related-post cards and widgets
            # link other products, and banning those would hide good deals.
            arts = [m.start() for m in re.finditer(r"<article\b", h)]
            if len(arts) > 1:
                h = h[arts[0]:arts[1]]
            found = extract_amazon_urls(h)
            found += re.findall(r"https?://tidd\.ly/[A-Za-z0-9]+", h)
            found += re.findall(r"https?://(?:www\.)?worten\.pt/[^\s\"'<>\\]+", h)
            post_map[ck] = found
            links += [(x, d.isoformat()) for x in found]
    if subs:                                  # keep only what is still in the window
        for k in [k for k in post_map if k not in used]:
            del post_map[k]
    log.info("reference via sitemap: %d sub-sitemaps, %d pages fetched, %d links",
             len(subs), fetched, len(links))
    return links


def reference_recent_asins(sess, hours: int = REFERENCE_WINDOW_HOURS) -> tuple:
    """What the reference source PUBLISHED *or* UPDATED in the last N hours.
    The source re-promotes old posts by updating them (keeping the original
    date_gmt), so we order by `modified` and treat a post as recent when EITHER
    its date_gmt (published) OR its modified_gmt (updated) is within the window.
    Posts use short links, so expand them. Returns (asins, worten_urls)."""
    base = SOURCES.get("cupo_api", "")
    if not base:
        return set(), set()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    cupo_links: list[str] = []
    wt_short: list[str] = []
    ltime: dict = {}               # link -> the reference post's own time (published/updated)
    stop = False
    rest_ok = True

    def _t(link, iso):
        if iso > ltime.get(link, ""):
            ltime[link] = iso
    for page in range(1, 11):     # up to 1000 posts: covers a 48h window with margin
        if stop:
            break
        try:
            # The reference site only answers REST calls that carry the owner's key
            # in X-Tafixe-Key (its API is closed to everyone else). Sent to that host ONLY.
            _tok = os.environ.get("REF_TOKEN", "").strip()
            _hdr = dict(REF_UA)
            if _tok:
                _hdr["X-Tafixe-Key"] = _tok
            r = sess.get(f"{base}?per_page=100&page={page}&orderby=modified&order=desc",
                         timeout=40, headers=_hdr)
            if r.status_code != 200:
                rest_ok = False
                break
            posts = r.json()
        except (requests.RequestException, ValueError):
            rest_ok = False
            break
        if not posts:
            break
        for p in posts:
            # Recent if published OR updated within the window. *_gmt is UTC
            # without a zone; take the most recent of the two timestamps.
            stamps = []
            for fld in ("modified_gmt", "date_gmt"):
                try:
                    stamps.append(datetime.fromisoformat(p.get(fld) or "").replace(tzinfo=timezone.utc))
                except ValueError:
                    pass
            if not stamps:
                continue
            if max(stamps) < cutoff:   # ordered by modified desc -> the rest are older
                stop = True
                break
            content = (p.get("content", {}) or {}).get("rendered", "")
            ts = max(stamps).isoformat()
            found = extract_amazon_urls(content)
            # Worten deals on the reference source hide behind an Awin short
            # link (tidd.ly) or a direct worten.pt link — collect both.
            wfound = (re.findall(r"https?://tidd\.ly/[A-Za-z0-9]+", content)
                      + re.findall(r"https?://(?:www\.)?worten\.pt/[^\s\"'<>\\]+", content))
            cupo_links += found
            wt_short += wfound
            for x in found + wfound:
                _t(x, ts)
    # Persistent resolution cache: each short link is OPENED AT MOST ONCE, ever.
    # Following a shortener registers a (bot) affiliate click on Amazon/Awin —
    # without this cache the same ~40 links would be re-clicked every 10 min.
    REF_CACHE_KEY = "data/ref_cache.json"
    rc = r2_get_amazon_links(REF_CACHE_KEY)
    amap: dict = rc.get("a", {})   # source link -> ASIN ("" = not a product)
    wmap: dict = rc.get("w", {})   # awin short link -> worten url ("" = not worten)
    pmap: dict = rc.get("p", {})   # post url -> outbound links (sitemap path)
    # REST closed (or failing)? Fall back to the public sitemap — no API needed.
    if not rest_ok and not cupo_links:
        _u = urlparse(base)
        origin = f"{_u.scheme}://{_u.netloc}"
        extra = _reference_via_sitemap(sess, cutoff, origin, pmap)
        cupo_links += [u for u, _ in extra if AMAZON_HOST_RE.match(u)]
        wt_short += [u for u, _ in extra if "tidd.ly" in u or "worten.pt" in u]
        for u, iso in extra:
            _t(u, iso)
    opened = 0
    recent: dict = {}              # asin -> latest reference-post time
    wturls: dict = {}              # clean worten url -> latest reference-post time

    def _keep(dst, key, link):
        t = ltime.get(link, "")
        if t >= dst.get(key, ""):
            dst[key] = t

    for u in dict.fromkeys(cupo_links):
        if u in amap:
            if amap[u]:
                _keep(recent, amap[u], u)
            continue
        short = any(h in u for h in AMAZON_SHORT_HOSTS)
        if short:
            opened += 1               # this one costs a real redirect follow
        rr = resolve_amazon_link(u)
        if rr:
            amap[u] = rr["asin"]
            _keep(recent, rr["asin"], u)
        elif not short:
            amap[u] = ""              # direct non-product link: permanent miss
        # failed short links stay uncached -> retried while inside the window
    for u in dict.fromkeys(wt_short):
        if "tidd.ly" not in u:        # direct worten link, nothing to open
            if re.search(r"worten\.pt/", u):
                _keep(wturls, re.sub(r"[?#].*$", "", html.unescape(u)).rstrip(").,;/"), u)
            continue
        if u in wmap:
            if wmap[u]:
                _keep(wturls, wmap[u], u)
            continue
        try:
            final = sess.get(u, timeout=20, allow_redirects=True).url
            opened += 1
        except requests.RequestException:
            continue                  # retried next run
        wu = (re.sub(r"[?#].*$", "", html.unescape(final)).rstrip(").,;/")
              if re.search(r"worten\.pt/", final) else "")
        wmap[u] = wu
        if wu:
            _keep(wturls, wu, u)
    if len(amap) > 20000:
        amap = dict(list(amap.items())[-20000:])
    if len(wmap) > 20000:
        wmap = dict(list(wmap.items())[-20000:])
    if len(pmap) > 20000:
        pmap = dict(list(pmap.items())[-20000:])
    r2_put_amazon_links({"a": amap, "w": wmap, "p": pmap}, REF_CACHE_KEY)
    log.info("reference source last %dh (published or updated): %d asins, %d worten "
             "(%d links opened this run)", hours, len(recent), len(wturls), opened)
    return recent, wturls


DEZ_PAGES = int(os.environ.get("DEZ_PAGES", "4"))


def _dez_page_promos(sess, base: str) -> list:
    """The site's promotions listing (Next.js): each page embeds its deals in
    the React Server Components payload. Decode them and map the new field
    names onto the old API's (coupon, promoLink, updatedAt/promoDay)."""
    promos: dict = {}
    for page in range(1, DEZ_PAGES + 1):
        try:
            h = sess.get(f"{base}/promocoes" + (f"?page={page}" if page > 1 else ""), timeout=40).text
        except requests.RequestException as e:
            log.warning("dez page %d: %s", page, e)
            break
        chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', h, re.S)
        try:
            rsc = "".join(json.loads('"' + c + '"') for c in chunks)
        except ValueError:
            continue
        found = 0
        for m in re.finditer(r'\{"id":\d+,"discountId":', rsc):
            try:
                o, _ = json.JSONDecoder().raw_decode(rsc[m.start():])
            except ValueError:
                continue
            found += 1
            d = lambda k: re.sub(r"^\$D", "", o.get(k) or "")
            promos[o["id"]] = {"title": o.get("title", ""), "store": o.get("store", ""),
                               "productId": o.get("productId", "") if o.get("productIdKind") == "ASIN" else "",
                               "currentPrice": o.get("currentPrice"),
                               # couponCode (one string) became couponCodes (a list)
                               "coupon": o.get("couponCode") or next(
                                   (c for c in (o.get("couponCodes") or []) if isinstance(c, str) and c.strip()), ""),
                               "promoLink": o.get("affiliateLink") or "",
                               "updatedAt": d("createdAt"), "promoDay": d("updatedAt")}
        if not found:
            break
    return list(promos.values())


def get_dez_items(cupo_recent=None) -> list[tuple[str, str, str, bool]]:
    """Source mirrors the reference source. Read its deals API (the ASIN
    is in productId) and keep only the ones whose ASIN was NOT published on
    the reference source in the last 12 hours. Returns (amazon_url, iso_date, coupon)."""
    out: list[tuple[str, str, str]] = []
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)

    dez_api = SOURCES.get("dez_api", "")
    dez_url = os.environ.get("DEZ_URL", "").rstrip("/")
    if not dez_api and not dez_url:
        return out

    if cupo_recent is None:
        cupo_recent = reference_recent_asins(sess, hours=REFERENCE_WINDOW_HOURS)[0]   # ASINs to exclude

    # Source promotions (productId is the ASIN).
    # The old JSON API is gone since the site's redesign; the listing pages
    # carry the same data. The API is still tried first while configured.
    promos = []
    if dez_api and not dez_url:
        try:
            promos = sess.get(dez_api, timeout=40).json().get("data", [])
        except (requests.RequestException, ValueError) as e:
            log.error("dez: %s", e)
    if dez_url:
        promos = _dez_page_promos(sess, dez_url)
    # Publication date = the last time the promo's PRICE changed (or first
    # sight), persisted per promo. The source's updatedAt is touched on every
    # re-check, which would un-hide opened deals every few minutes; a real
    # price drop still brings them back.
    DEZ_PUB_KEY = "data/dez_pub.json"
    pub: dict = r2_get_amazon_links(DEZ_PUB_KEY).get("p", {})

    def _pubdate(key, price, upd):
        e = pub.get(key)
        if not e or e[0] != price:
            pub[key] = [price, upd or ""]
        return pub[key][1]

    seen = set()
    for p in promos:
        st_raw = (p.get("store") or "").lower()
        if st_raw != "amazon":
            # Everything ELSE the source publishes (AliExpress, Prozis, Worten,
            # any store) joins the DEZ tab too, badged with its store name.
            link = (p.get("promoLink") or "").strip()
            if not link or link in seen:
                continue
            seen.add(link)
            shop = {"aliexpress": "AliExpress", "pccomponentes": "PCComponentes"}.get(
                st_raw, st_raw.capitalize() or "Loja")
            row = {"name": _clean_name(p.get("title", "")), "url": link,
                   "date": _pubdate(link, p.get("currentPrice"),
                                    p.get("updatedAt") or p.get("promoDay") or ""),
                   "shop": shop}
            if _CUR_SRC[0]:
                row["src"] = _CUR_SRC[0]
            if (p.get("coupon") or "").strip():
                row["coupon"] = p["coupon"].strip()
            if shop == "Worten":
                w = resolve_to_worten(link, True)
                if w:
                    row["url"] = w
                    row["wt"] = 1
                    store_add("worten", w, row["date"], row.get("coupon", ""), row["name"])
            _EXTRA_ROWS.setdefault("data/dez.json", []).append(row)
            # Tracked stores also feed their own transversal tabs.
            if st_raw == "aliexpress":
                store_add("aliexpress", link, row["date"], row.get("coupon", ""), row["name"])
            elif "pccomponentes" in st_raw:
                store_add("pcc", link, row["date"], row.get("coupon", ""), row["name"])
            continue
        # productId is the ASIN, sometimes with a variant suffix ("B0XXXXXXXX-2")
        # that used to make the whole promo get dropped — take the ASIN prefix.
        pm = re.match(r"([A-Z0-9]{10})(?:-\d+)?$", (p.get("productId") or "").strip().upper())
        asin = pm.group(1) if pm else ""
        if not asin or asin in seen:
            continue
        if asin in cupo_recent:       # on reference source in last 12h -> skip
            continue
        seen.add(asin)
        # The all-time-low flag is now computed transversally (Keepa, all tabs),
        # so just pass the date/coupon/name here.
        out.append((f"https://www.amazon.es/dp/{asin}",
                    _pubdate(asin, p.get("currentPrice"),
                             p.get("updatedAt") or p.get("promoDay") or ""),
                    (p.get("coupon") or "").strip(), False, _clean_name(p.get("title", ""))))
    if len(pub) > 5000:
        pub = dict(list(pub.items())[-5000:])
    r2_put_amazon_links({"p": pub}, DEZ_PUB_KEY)
    log.info("dez: %d promos -> %d kept (not on reference source last %dh)", len(promos), len(out), REFERENCE_WINDOW_HOURS)
    return out


MI_MAP_KEY = "data/mi_map.json"


def _redirect_target(sess, url: str, stop: str = r"(?:^|\.)amazon\.[a-z.]+$", hops: int = 5) -> str:
    """Follow a short link hop by hop and stop at the first URL whose host
    matches `stop`, WITHOUT requesting that page (no visit to the store).
    Returns '' when the chain does not reach such a host."""
    cur = url
    for _ in range(hops):
        if re.search(stop, urlparse(cur).netloc.lower()):
            return cur
        try:
            r = sess.get(cur, timeout=20, allow_redirects=False)
        except requests.RequestException:
            return ""
        loc = r.headers.get("Location")
        if not loc or r.status_code not in (301, 302, 303, 307, 308):
            return ""
        cur = urljoin(cur, loc)
    return cur if re.search(stop, urlparse(cur).netloc.lower()) else ""


def get_mi_items() -> list[tuple[str, str, str, bool, str]]:
    """Deals from a JS-rendered aggregator's JSON API (newest first). Keep only
    Amazon.es deals, read each offer link's ASIN from its redirect (cached in
    R2, so each link is opened once and the store page is never requested),
    and use the API's own product name, coupon and publish date.
    Returns (amazon_url, iso_date, coupon, low, name)."""
    out: list[tuple[str, str, str, bool, str]] = []
    base = SOURCES.get("mi_api", "")
    if not base:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    sess.headers["Accept"] = "application/json"
    mmap: dict = r2_get_amazon_links(MI_MAP_KEY).get("m", {})
    seen = set()
    resolved = 0

    def _coupon(r: dict) -> str:
        for cp in r.get("coupons") or []:
            code = _code_field((cp or {}).get("code", "") if isinstance(cp, dict) else "")
            if code:
                return code
        return ""

    for page in (1, 2):
        try:
            data = sess.get(f"{base}?page={page}&limit=50", timeout=40).json()
            results = (data.get("deals", {}) or {}).get("results", [])
        except (requests.RequestException, ValueError) as e:
            log.error("mi: %s", e)
            break
        if not results:
            break
        for r in results:
            stores = r.get("store", []) or []
            sdesc = " ".join(((s.get("slug") or "") + " " + (s.get("name") or "")).lower()
                             for s in stores)
            target = ("aliexpress" if "aliexpress" in sdesc
                      else "pcc" if "pccomponentes" in sdesc else None)
            ou = r.get("offer_url", "")
            if not ou:
                continue
            if target:   # tracked non-Amazon store -> the transversal store tab
                final = mmap.get(ou)
                if final is None:
                    if resolved >= 60:
                        continue
                    try:     # store product URL is the end of the chain
                        final = sess.get(ou, timeout=20, allow_redirects=True).url
                    except requests.RequestException:
                        continue
                    resolved += 1
                    mmap[ou] = final
                want = r"aliexpress\." if target == "aliexpress" else r"pccomponentes\."
                if re.search(want, final or ""):
                    store_add(target, final, r.get("created_at") or "", _coupon(r),
                              _clean_name(r.get("name", "")))
                continue
            if not any(s.get("slug") == "amazon-es" or "amazon" in (s.get("name", "").lower()) for s in stores):
                # Any other store: the offer link opens it (badged with the store name).
                sname = next((s.get("name") for s in stores if s.get("name")), "")
                tab_other(sname or "Outra loja", ou, r.get("created_at") or "", _coupon(r),
                          _clean_name(r.get("name", "")))
                continue
            final = mmap.get(ou)
            if final is None:
                if resolved >= 60:
                    continue                      # picked up on a later run
                final = _redirect_target(sess, ou)
                resolved += 1
                mmap[ou] = final
            m = re.search(r"/(?:dp|gp/product|gp/offer-listing)/([A-Z0-9]{10})", final or "")
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            out.append((f"https://www.amazon.es/dp/{m.group(1)}",
                        r.get("created_at") or "", _coupon(r), False, _clean_name(r.get("name", ""))))
    if len(mmap) > 5000:
        mmap = dict(list(mmap.items())[-5000:])
    r2_put_amazon_links({"m": mmap}, MI_MAP_KEY)
    log.info("mi: %d amazon.es deals (%d with coupon, %d links opened)",
             len(out), sum(1 for o in out if o[2]), resolved)
    return out


TITAS_PAGES = int(os.environ.get("TITAS_PAGES", "4"))


def get_titas_items() -> list[tuple[str, str, str, bool, str]]:
    """Source is WordPress; its category pages are JS-rendered, so use the REST
    API. Each post's content has the Amazon ASIN (?asin=ASIN); title is the name.
    Returns (amazon_url, iso_date, "", low, name) — fetched via proxy, fallback direct."""
    out: list[tuple[str, str, str, bool, str]] = []
    seen = set()
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    proxy = SOURCES.get("titas_proxy", "")
    direct = SOURCES.get("titas_direct", "")
    if not proxy and not direct:
        return out
    # The source now mixes many other-store posts in, so read further back to
    # keep roughly the same number of Amazon deals as before.
    for page in range(1, TITAS_PAGES + 1):
        posts = None
        srcs = [s for s in (f"{proxy}?page={page}" if proxy else "",
                            f"{direct}{page}" if direct else "") if s]
        for src in srcs:
            try:
                r = sess.get(src, timeout=40)
                if r.status_code == 200:
                    posts = r.json()
                    if posts:
                        break
            except (requests.RequestException, ValueError) as e:
                log.warning("titas fetch %s: %s", src, e)
        if not posts:
            break
        for p in posts:
            content = (p.get("content", {}) or {}).get("rendered", "")
            store_scan_text(content,
                            (p.get("date_gmt") or "") + "+00:00" if p.get("date_gmt") else "",
                            _clean_name((p.get("title", {}) or {}).get("rendered", "")))
            m = re.search(r"[?&]asin=([A-Z0-9]{10})", content)
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            date = p.get("date_gmt") or p.get("date") or ""
            if date and not date.endswith(("Z", "+00:00")):
                date += "+00:00"
            name = _clean_name((p.get("title", {}) or {}).get("rendered", ""))
            out.append((f"https://www.amazon.es/dp/{m.group(1)}", date, extract_coupon_code(content), False, name))
    log.info("titas: %d amazon.es deals", len(out))
    return out


def get_terapia_items() -> list[tuple[str, str, str, bool, str]]:
    """WordPress source: each post carries an Amazon short link (amzn.to) and the
    post title is the product name. Read the REST API (newest first); the short
    link is expanded to the ASIN downstream. Returns (amazon_url, iso_date,
    coupon, low, name) tuples."""
    out: list[tuple[str, str, str, bool, str]] = []
    seen = set()
    # Endpoint lives in SOURCES_JSON["terapia_api"]; falls back to its own secret
    # so it can be added without rewriting the whole SOURCES_JSON blob.
    base = SOURCES.get("terapia_api", "") or os.environ.get("TERAPIA_API", "")
    if not base:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    sep = "&" if "?" in base else "?"
    for page in (1, 2):
        try:
            r = sess.get(f"{base}{sep}page={page}", timeout=40)
            if r.status_code != 200:
                break
            posts = r.json()
        except (requests.RequestException, ValueError) as e:
            log.warning("terapia fetch p%d: %s", page, e)
            break
        if not posts:
            break
        for p in posts:
            content = (p.get("content", {}) or {}).get("rendered", "")
            date = p.get("date_gmt") or p.get("date") or ""
            if date and not date.endswith(("Z", "+00:00")):
                date += "+00:00"
            name = _clean_name((p.get("title", {}) or {}).get("rendered", ""))
            store_scan_text(content, date, name)   # transversal store tabs
            urls = extract_amazon_urls(content)
            if not urls or urls[0] in seen:
                continue
            seen.add(urls[0])
            out.append((urls[0], date, extract_coupon_code(content), False, name))
    log.info("terapia: %d amazon deals", len(out))
    return out


def get_dib_items() -> list[tuple[str, str, str, bool, str]]:
    """Deals site (Next.js). The homepage no longer renders the cards as HTML:
    the deals list travels in the React Server Components payload, one object
    per deal with its Amazon url, title and createdAt. Returns
    (amazon_url, iso_date, coupon, low, name) tuples."""
    out: list[tuple[str, str, str, bool, str]] = []
    seen = set()
    url = os.environ.get("DIB_URL", "") or SOURCES.get("dib_url", "")
    if not url:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    try:
        h = sess.get(url, timeout=40).text
    except requests.RequestException as e:
        log.error("dib: %s", e)
        return out
    store_scan_text(h)   # transversal AliExpress/PCC collector
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', h, re.S)
    try:
        rsc = "".join(json.loads('"' + c + '"') for c in chunks)
    except ValueError:
        rsc = ""
    dec = json.JSONDecoder()
    for m in re.finditer(r'\{"id":\d{13},"title":', rsc):
        try:
            o, _ = dec.raw_decode(rsc, m.start())
        except ValueError:
            continue
        am = re.search(r"amazon\.[a-z.]+/dp/([A-Z0-9]{10})", o.get("url") or "")
        if o.get("expired") is True:
            continue
        txt = lambda k: o.get(k) if isinstance(o.get(k), str) and o.get(k) != "$undefined" else ""
        if not am:   # another store's deal: badged row in this tab
            if txt("url") and txt("url") not in seen:
                seen.add(txt("url"))
                tab_other(txt("store") or "Outra loja", txt("url"), txt("createdAt"),
                          extract_coupon_code(" ".join(txt(k) for k in ("title", "description", "promoType"))),
                          _clean_name(txt("shortTitle") or txt("title")))
            continue
        if am.group(1) in seen:
            continue
        seen.add(am.group(1))
        date = txt("createdAt")
        if not date and o.get("id"):
            date = datetime.fromtimestamp(int(o["id"]) / 1000, timezone.utc).isoformat()
        coupon = extract_coupon_code(" ".join(txt(k) for k in ("title", "description", "promoType")))
        out.append((f"https://www.amazon.es/dp/{am.group(1)}", date, coupon, False,
                    _clean_name(txt("shortTitle") or txt("title"))))
    log.info("dib: %d amazon.es deals", len(out))
    return out


def get_g4_items() -> list[tuple[str, str, str, bool, str]]:
    """Tech-news site (WordPress, REST API disabled): its RSS feed carries the
    full article HTML, and deal articles link products via Amazon short links —
    several per round-up article. Product name = the longest non-CTA anchor
    text on that link (the same link also appears on the image and on a
    'Comprar' button); date = the article's pubDate.
    Returns (amazon_url, iso_date, coupon, low, name) tuples."""
    out: list[tuple[str, str, str, bool, str]] = []
    feed = SOURCES.get("g4_feed", "") or os.environ.get("G4_FEED", "")
    if not feed:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    try:
        x = sess.get(feed, timeout=40).text
    except requests.RequestException as e:
        log.error("g4 feed: %s", e)
        return out
    seen = set()
    CTA = re.compile(r"^(comprar|compra|ver|aqui|amazon|link|loja|clica)\b", re.I)
    for it in re.findall(r"<item>(.*?)</item>", x, re.S):
        cm = re.search(r"<content:encoded>(.*?)</content:encoded>", it, re.S)
        if not cm:
            continue
        body = html.unescape(cm.group(1))
        pd = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
        date = ""
        if pd:
            try:  # RFC822 -> zoned ISO so it sorts chronologically
                date = email.utils.parsedate_to_datetime(pd.group(1).strip()).astimezone(timezone.utc).isoformat()
            except Exception:
                date = ""
        store_scan_text(body, date)   # transversal AliExpress/PCC collector
        names: dict = {}
        for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', body, re.S):
            href, txt = m.group(1), _clean_name(re.sub(r"<[^>]+>", "", m.group(2)))
            if not AMAZON_HOST_RE.search(href):
                continue
            if len(txt) >= 8 and not CTA.match(txt) and len(txt) > len(names.get(href, "")):
                names[href] = txt
        coupon = extract_coupon_code(body)
        for u in extract_amazon_urls(body):
            if u in seen:
                continue
            seen.add(u)
            out.append((u, date, coupon, False, names.get(u, "")))
    log.info("g4: %d amazon links from feed", len(out))
    return out


# ---------------------------------------------------------------------------
# Bom tab: a coupon/discount site (WordPress). The REST API lists the newest
# offers (title + date; the category IS the store). The coupon code sits on
# each offer's page behind a reveal button (data-clipboard-text), and each
# store page carries the store's real website in JSON-LD — so rows can link
# STRAIGHT to the store, clean. Post/store lookups are cached in R2 so each
# page is fetched once, ever. The UI groups this tab by store, coupons first.
# ---------------------------------------------------------------------------
PG_PAGES = int(os.environ.get("PG_PAGES", "3"))
PG_KEY = "data/pg.json"
PG_MAP_KEY = "data/pg_map.json"
PG_PAGE_FETCH_MAX = int(os.environ.get("PG_PAGE_FETCH_MAX", "20"))


def _pg_cfg() -> dict:
    try:
        return json.loads(os.environ.get("PG_JSON", "") or "{}")
    except ValueError:
        return {}


def get_pg_items() -> list[tuple[str, str, str, bool, str]]:
    """Curated product catalogue (WordPress, custom post type). It shows no
    prices, so the tab keeps only what Keepa says is at its all-time low
    (LOW_ONLY_TABS). Listing cards carry the post id, store name and outbound
    link; the REST API gives each post's exact date. Only Amazon and Worten
    are kept (the rest are brand placements, not deals).
    Config (secret PG_JSON): {"base": site, "rest": post type rest_base,
    "list": listing path}."""
    out: list[tuple[str, str, str, bool, str]] = []
    cfg = _pg_cfg()
    base = (cfg.get("base") or "").rstrip("/")
    if not base:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    dates: dict = {}
    try:
        posts = sess.get(f"{base}/wp-json/wp/v2/{cfg.get('rest', 'posts')}",
                         params={"per_page": 100, "_fields": "id,date_gmt"}, timeout=40).json()
        for p in posts if isinstance(posts, list) else []:
            if p.get("date_gmt"):
                dates[p.get("id")] = p["date_gmt"] + "+00:00"
    except (requests.RequestException, ValueError) as e:
        log.warning("pg rest: %s", e)
    seen = set()
    wt = 0
    pg_map = r2_get_amazon_links(PG_MAP_KEY).get("m") or {}
    fetched = 0
    lst = (cfg.get("list") or "").strip("/")
    for page in range(1, PG_PAGES + 1):
        if page > 1:
            time.sleep(2)   # the site rate-limits bursts (HTTP 429)
        url = f"{base}/{lst}/" + (f"page/{page}/" if page > 1 else "")
        try:
            r = sess.get(url, timeout=40)
        except requests.RequestException as e:
            log.warning("pg page %d: %s", page, e)
            break
        if r.status_code != 200:
            log.warning("pg page %d: HTTP %s (%s)", page, r.status_code, r.headers.get("server", ""))
            break
        cards = re.split(r'<li class="wp-block-post ', r.text)[1:]
        if not cards:
            log.warning("pg page %d: no cards (%d bytes)", page, len(r.text))
            break
        for c in cards:
            m = re.search(r"post-(\d+)", c[:300])
            pid = int(m.group(1)) if m else None
            hrefs = [html.unescape(u) for u in re.findall(r'href="(https?://[^"]+)"', c)]
            outs = [u for u in hrefs
                    if urlparse(u).netloc.lower().removeprefix("www.") != urlparse(base).netloc.lower().removeprefix("www.")]
            if not outs and hrefs:
                # Cards now link only to the product page: its outbound store
                # link is read once per product (cached) and a few per run.
                key = str(pid or hrefs[0])
                if key not in pg_map and fetched < PG_PAGE_FETCH_MAX:
                    fetched += 1
                    time.sleep(3)   # ~12 quick reads in a row get HTTP 429
                    try:
                        pr = sess.get(hrefs[0], timeout=40)
                        if pr.status_code == 200:
                            om = re.search(r'href="(https?://(?:www\.)?(?:amazon\.es/[^"]+|worten\.pt/[^"]+))"', pr.text)
                            pg_map[key] = html.unescape(om.group(1)) if om else ""
                        else:
                            log.warning("pg product page: HTTP %s", pr.status_code)
                            fetched = PG_PAGE_FETCH_MAX   # rate-limited: stop for this run
                    except requests.RequestException as e:
                        log.warning("pg product page: %s", e)
                if pg_map.get(key):
                    outs = [pg_map[key]]
            if not outs:
                continue
            text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c))
            sm = re.search(r"Dispon\w+ na (\S+)", text)
            store = sm.group(1) if sm else ""
            tm = re.search(r"<h[23][^>]*>(.*?)</h[23]>", c, re.S)
            name = _clean_name(html.unescape(re.sub(r"<[^>]+>", "", tm.group(1)))) if tm else ""
            date = dates.get(pid, "")
            am = re.search(r"amazon\.es/(?:[^\s\"]*/)?(?:dp|gp/product)/([A-Z0-9]{10})", outs[0])
            if am:
                if am.group(1) not in seen:
                    seen.add(am.group(1))
                    out.append((f"https://www.amazon.es/dp/{am.group(1)}", date, "", False, name))
            elif store.lower() == "worten":
                tab_other("Worten", outs[0], date, "", name)
                wt += 1
    if fetched:
        if len(pg_map) > 5000:
            pg_map = dict(list(pg_map.items())[-5000:])
        r2_put_amazon_links({"m": pg_map}, PG_MAP_KEY)
    log.info("pg: %d amazon.es products, %d worten (%d dated posts, %d product pages read)",
             len(out), wt, len(dates), fetched)
    return out


CHOLLOES_PAGES = int(os.environ.get("CHOLLOES_PAGES", "3"))
CHOLLOES_MAP_KEY = "data/cholloes_map.json"
_REL_UNITS = {"segundo": 1, "minuto": 60, "hora": 3600, "día": 86400, "dia": 86400,
              "semana": 604800, "mes": 2592000}


def _rel_es(txt: str, now: datetime) -> str:
    """'6 minutos' / 'una hora' / '2 días' (Spanish 'hace ...') -> ISO date."""
    m = re.match(r"\s*(\d+|un|una)\s+([a-zí]+)", txt or "", re.I)
    if not m:
        return ""
    n = 1 if m.group(1).lower() in ("un", "una") else int(m.group(1))
    unit = next((v for k, v in _REL_UNITS.items() if m.group(2).lower().startswith(k)), None)
    return (now - timedelta(seconds=n * unit)).isoformat() if unit else ""


def get_cholloes_items() -> list[tuple[str, str, str, bool, str]]:
    """The source's home page only carries a few direct Amazon links; its
    Amazon-store search listing has every Amazon deal, newest first, each card
    with the /dp/ASIN link, title and 'published N ago'. Same host as the
    configured page (secret), so no name lives here."""
    out: list[tuple[str, str, str, bool, str]] = []
    pages = SOURCES.get("cholloes_pages") or []
    first = pages[0] if isinstance(pages, list) and pages else pages
    u = urlparse(first if isinstance(first, str) else "")
    if not u.netloc:
        return out
    base = f"{u.scheme or 'https'}://{u.netloc}"
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    now = datetime.now(timezone.utc)
    seen = set()
    # 'N hours ago' is coarse: recomputed every run it would drift forward and
    # bring opened deals back. Keep the earliest date ever computed per ASIN.
    dmap: dict = r2_get_amazon_links(CHOLLOES_MAP_KEY).get("d", {})
    for page in range(1, CHOLLOES_PAGES + 1):
        if page > 1:
            time.sleep(1.5)
        try:
            r = sess.get(f"{base}/buscar", params={"store_id": 25, **({"page": page} if page > 1 else {})},
                         timeout=40)
        except requests.RequestException as e:
            log.warning("cholloes page %d: %s", page, e)
            break
        if r.status_code != 200:
            log.warning("cholloes page %d: HTTP %s", page, r.status_code)
            break
        cards = re.split(r'data-deal-id="', r.text)[1:]
        if not cards:
            break
        for c in cards:
            c = html.unescape(c)
            m = re.search(r"amazon\.es\\?/(?:[^\s\"]*/)?dp\\?/([A-Z0-9]{10})", c)
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            t = re.search(r"<h3[^>]*>\s*(.*?)\s*</h3>", c, re.S)
            name = _clean_name(re.sub(r"<[^>]+>", "", t.group(1))) if t else ""
            when = re.search(r"Publicado hace ([^\"<]+)", c)
            d = _rel_es(when.group(1), now) if when else ""
            a = m.group(1)
            if dmap.get(a) and (not d or dmap[a] < d):
                d = dmap[a]
            elif d:
                dmap[a] = d
            out.append((f"https://www.amazon.es/dp/{a}", d, "", False, name))
    if out:
        r2_put_amazon_links({"d": dict(list(dmap.items())[-3000:])}, CHOLLOES_MAP_KEY)
    log.info("cholloes: %d amazon.es deals", len(out))
    return out


SA_KEY = "data/sa.json"

# Uploaded bestseller list ("Lista Amazon" tab): its ASINs are priced on Keepa
# BEFORE every other tab, with the whole run budget, for AMZLIST_DAYS after the
# upload (the total per-run budget is unchanged: other tabs get what is left).
AMZLIST_KEY = "data/amzlist.json"
AMZLIST_DAYS = int(os.environ.get("AMZLIST_DAYS", "7"))
AMZLIST_NEW_PER_RUN = int(os.environ.get("AMZLIST_NEW_PER_RUN", "0"))   # extra burst off: the list uses the normal 15/run

# Cupões tab: Amazon products with an active clip coupon, found on Keepa.
#  - free: every ASIN already priced by any tab whose Keepa data shows a coupon;
#  - Product Finder: every COUPON_HOURS, the best-selling products with a
#    coupon (one query each for % and EUR coupons, ~11 tokens each); new ones
#    are priced COUPON_PRICE_PER_RUN at a time for name/photo/value.
# Rows are kept only while Keepa still shows the coupon.
COUPON_KEY = "data/cupoes.json"
COUPON_MAP_KEY = "data/cupoes_map.json"
COUPON_HOURS = int(os.environ.get("COUPON_HOURS", "6"))
COUPON_PER_QUERY = int(os.environ.get("COUPON_PER_QUERY", "50"))
COUPON_PRICE_PER_RUN = int(os.environ.get("COUPON_PRICE_PER_RUN", "10"))
COUPON_DAYS = int(os.environ.get("COUPON_DAYS", "4"))
_COUPON_CTX: dict = {}      # run context (low_cache, name_map) set before the tabs loop


def _keepa_finder(sel: dict) -> list:
    try:
        r = requests.get("https://api.keepa.com/query", timeout=60, params={
            "key": KEEPA_API_KEY, "domain": KEEPA_DOMAIN, "selection": json.dumps(sel)})
        d = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("cupoes finder: %s", e)
        return None
    log.info("cupoes finder %s: %s results (total %s, tokens left %s)",
             [k for k in sel if k.startswith("coupon")], len(d.get("asinList") or []),
             d.get("totalResults"), d.get("tokensLeft"))
    if "asinList" not in d and d.get("error"):
        log.warning("cupoes finder error: %s", str(d.get("error"))[:200])
    return d.get("asinList") or []


def get_cupoes_items() -> list:
    low_cache = _COUPON_CTX.get("low")
    if low_cache is None:
        return []
    now = datetime.now(timezone.utc)
    st = r2_get_amazon_links(COUPON_MAP_KEY)
    seen = st.get("d") if isinstance(st.get("d"), dict) else {}
    last = st.get("t") or ""
    try:
        due = (now - datetime.fromisoformat(last)) >= timedelta(hours=COUPON_HOURS)
    except ValueError:
        due = True
    if KEEPA_API_KEY and due:
        base = {"current_SALES_gte": 1, "sort": [["current_SALES", "asc"]], "singleVariation": True,
                "perPage": COUPON_PER_QUERY, "page": 0}
        found = []
        for f in ({"couponOneTimePercent_gte": 5}, {"couponOneTimeAbsolute_gte": 100}):
            got = _keepa_finder({**f, **base})
            if got is None:
                break
            found += got
        for a in found:
            seen.setdefault(a, now.isoformat())
        last = now.isoformat()   # even on an error: retried in COUPON_HOURS, not every run
    # Found but never priced: a few per run (own small budget) for the name,
    # photo and coupon value; they show up once priced.
    unpriced = [a for a in seen if not (low_cache.get(a) or {}).get("checked")]
    if KEEPA_API_KEY and unpriced:
        keepa_low_refresh(unpriced, low_cache, COUPON_PRICE_PER_RUN, COUPON_PRICE_PER_RUN)
    # Free source: any priced ASIN (from any tab) showing a coupon.
    for a, e in low_cache.items():
        if (e.get("kx") or {}).get("cp"):
            seen.setdefault(a, now.isoformat())
    cutoff = (now - timedelta(days=COUPON_DAYS)).isoformat()
    seen = {a: d for a, d in seen.items()
            if d >= cutoff or ((low_cache.get(a) or {}).get("kx") or {}).get("cp")}
    r2_put_amazon_links({"t": last, "d": seen}, COUPON_MAP_KEY)
    names = _COUPON_CTX.get("names") or {}
    out = []
    for a, d in seen.items():
        e = low_cache.get(a) or {}
        if e.get("checked") and not (e.get("kx") or {}).get("cp"):
            continue   # priced and no coupon anymore
        out.append((f"https://www.amazon.es/dp/{a}", d, "", False,
                    _KEEPA_TITLES.get(a) or names.get(a) or ""))
    log.info("cupoes: %d products with a coupon", len(out))
    return out



def amzlist_keepa_first(low_cache: dict, price_budget: list, all_asins: set):
    d = r2_get_amazon_links(AMZLIST_KEY)
    links = [l for l in (d.get("links") or []) if isinstance(l, dict) and l.get("url")]
    if not links or not d.get("updated"):
        return
    asins = [_asin_from_url(l["url"]) for l in links]
    all_asins.update(a for a in asins if a)   # keep their cache entries
    try:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(d["updated"])
    except ValueError:
        return
    used = 0
    if KEEPA_API_KEY and age < timedelta(days=AMZLIST_DAYS) and price_budget[0] > 0:
        # Never-priced list ASINs get their own burst (AMZLIST_NEW_PER_RUN) on
        # top of the normal run budget, so a fresh upload is done in hours;
        # only daily re-checks of the list come out of the other tabs' budget.
        new_n = sum(1 for a in set(asins) if a and not (low_cache.get(a) or {}).get("checked"))
        used = keepa_low_refresh(asins, low_cache, price_budget[0], AMZLIST_NEW_PER_RUN)
        price_budget[0] -= max(0, used - min(new_n, AMZLIST_NEW_PER_RUN))
    priced = sum(1 for a in asins if (low_cache.get(a) or {}).get("checked"))
    log.info("[amzlist] keepa first: priced %d this run, %d/%d priced, %d tokens left for the other tabs",
             used, priced, len(asins), price_budget[0])
    if not used and d.get("kp") == priced:
        return
    for l in links:
        e = low_cache.get(_asin_from_url(l["url"])) or {}
        for k in ("img", "kx", "low", "minp", "minlbl", "rk"):
            l.pop(k, None)
        if e.get("i"):
            l["img"] = e["i"]
        if e.get("kx"):
            l["kx"] = e["kx"]
        if e.get("rank"):
            l["rk"] = e["rank"]
        if e.get("low"):
            l["low"] = True
            if e.get("min"):
                l["minp"] = round(e["min"] / 100, 2)
                l["minlbl"] = e.get("lbl", "")
    # Inside each group, best sellers first: Amazon's "bought in past month",
    # then Keepa sales rank; not-yet-priced rows keep their place at the end.
    # The group's own dates are reused, so the group order does not change.
    groups: dict = {}
    for l in links:
        groups.setdefault(l.get("store", ""), []).append(l)
    for rows in groups.values():
        dates = sorted((r.get("date", "") for r in rows), reverse=True)
        rows.sort(key=lambda r: (-((r.get("kx") or {}).get("ms") or 0), r.get("rk") or 10**9))
        for r, dt in zip(rows, dates):
            r["date"] = dt
    if r2_get_amazon_links(AMZLIST_KEY).get("updated") != d["updated"]:
        return   # a new list was uploaded meanwhile: leave it alone
    d["links"] = [r for rows in groups.values() for r in rows]
    d["kp"] = priced
    r2_put_amazon_links(d, AMZLIST_KEY)



def get_sa_items() -> list[tuple[str, str, str, bool, str]]:
    """Automated Amazon-deals site: one public JSON file with every deal
    (title, prices, discount, Amazon link, 'HH:MM DD-MM-YYYY' time). It posts
    hundreds a day, mostly against inflated list prices, so only the ones the
    site itself flags as hot are kept. URL in secret SA_URL."""
    out: list[tuple[str, str, str, bool, str]] = []
    url = os.environ.get("SA_URL", "")
    if not url:
        return out
    try:
        r = requests.get(url, headers=_BROWSER_HEADERS, timeout=60)
        deals = r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("sa: %s", e)
        return out
    seen = set()
    for d in deals if isinstance(deals, list) else []:
        if not d.get("isHot"):
            continue
        m = re.search(r"/dp/([A-Z0-9]{10})", d.get("affiliateUrl") or "")
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        date = ""
        tm = re.match(r"\s*(\d{1,2}):(\d{2})\s+(\d{1,2})-(\d{1,2})-(\d{4})", d.get("expiresIn") or "")
        if tm:
            hh, mi, dd, mo, yy = map(int, tm.groups())
            try:
                # The stamps run ahead of Madrid time (newest ones are up to
                # ~40 min in the future), so they are read as UTC+2.
                dt = datetime(yy, mo, dd, hh, mi, tzinfo=timezone(timedelta(hours=2)))
                date = min(dt, datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
            except ValueError:
                date = ""
        name = _clean_name(d.get("title") or "")
        out.append((f"https://www.amazon.es/dp/{m.group(1)}", date, "", False, name))
    out.sort(key=lambda x: x[1], reverse=True)
    log.info("sa: %d hot amazon.es deals (of %d)", len(out), len(deals) if isinstance(deals, list) else 0)
    return out


BOM_TAB_KEY = "data/bom.json"
BOM_MAP_KEY = "data/bom_map.json"
BOM_MAX_FETCH = int(os.environ.get("BOM_MAX_FETCH", "15"))


def write_bom_tab(cleared: dict):
    base = (os.environ.get("BOM_URL", "") or SOURCES.get("bom_url", "")).rstrip("/")
    if not base:
        return
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    try:
        posts = sess.get(f"{base}/wp-json/wp/v2/posts?per_page=50", timeout=40).json()
    except (requests.RequestException, ValueError) as e:
        log.error("bom posts: %s", e)
        return
    if not isinstance(posts, list) or not posts:
        return

    state = r2_get_amazon_links(BOM_MAP_KEY)
    pmap: dict = state.get("p", {})   # post id -> {"c": code|"", "u": "dd/mm"}
    smap: dict = state.get("s", {})   # category id -> [store_name, store_site]

    # Store names for categories we haven't met yet (one batched request).
    need = sorted({str((p.get("categories") or [0])[0]) for p in posts} - set(smap))
    if need:
        try:
            cats = sess.get(f"{base}/wp-json/wp/v2/categories?include={','.join(need)}"
                            f"&per_page=100", timeout=40).json()
            for c in cats if isinstance(cats, list) else []:
                smap[str(c["id"])] = [c.get("name", ""), "", c.get("slug", "")]
        except (requests.RequestException, ValueError) as e:
            log.warning("bom categories: %s", e)

    fetched = 0
    # Coupon code + validity from each new offer page (cached forever). The
    # offer page also reveals its store-page URL (header data-url), which we
    # keep on the store entry — no site paths hardcoded here.
    for p in posts:
        pid = str(p.get("id"))
        if pid in pmap or fetched >= BOM_MAX_FETCH:
            continue
        fetched += 1
        entry = {"c": "", "u": ""}
        try:
            ph = sess.get(p.get("link", ""), timeout=30).text
            cm = re.search(r'data-code="([^"]+)"', ph)
            # "NO" is the site's sentinel for "no code needed" — not a coupon.
            if cm and html.unescape(cm.group(1)).strip().upper() not in ("NO", "N/A"):
                entry["c"] = html.unescape(cm.group(1)).strip()
            vm = re.search(r"v[aá]lido at[eé] (\d{2}/\d{2})/\d{4}", ph)
            if vm:
                entry["u"] = vm.group(1)
            um = re.search(r'class="href" data-url="(https?://[^"]+)"', ph)
            cid = str((p.get("categories") or [0])[0])
            se = smap.get(cid)
            if um and se is not None and len(se) >= 3 and not se[1]:
                if len(se) == 3:
                    se.append("")
                se[3] = um.group(1)          # store page, discovered not built
        except requests.RequestException as e:
            log.warning("bom post %s: %s", pid, e)
        pmap[pid] = entry

    # Store website (clean outbound link) from each store page's JSON-LD.
    for cid, entry in smap.items():
        if len(entry) >= 4 and entry[3] and not entry[1] and fetched < BOM_MAX_FETCH:
            fetched += 1
            try:
                sh = sess.get(entry[3], timeout=30).text
                m = re.search(r'"sameAs":\s*"(https?://[^"]+)"', sh)
                if m:
                    entry[1] = m.group(1).rstrip("/")
            except requests.RequestException as e:
                log.warning("bom store %s: %s", entry[0], e)

    # Affiliate NETWORK behind each store: the first redirect hop of the site's
    # /go/<slug> outbound reveals the platform (Awin, TradeTracker, CJ, ...).
    # One probe per store, no redirects followed, cached forever.
    NETS = ((r"awin1\.|zenaps", "Awin"), (r"tradetracker", "TradeTracker"),
            (r"anrdoezrs|dpbolvw|jdoqocy|kqzyfj|tkqlhce|dotomi|emjcd", "CJ"),
            (r"tradedoubler", "TradeDoubler"), (r"webgains", "Webgains"),
            (r"linksynergy|rakuten", "Rakuten"), (r"metaffiliation|kwanko", "Kwanko"),
            (r"effiliation", "Effiliation"), (r"daisycon", "Daisycon"),
            (r"belboon", "Belboon"), (r"\.sjv\.io|\.pxf\.io|impact\.com", "Impact"),
            (r"prf\.hn|partnerize", "Partnerize"), (r"admitad", "Admitad"),
            (r"timeone", "TimeOne"), (r"aliexpress", "AliExpress"),
            (r"amazon\.|amzn\.", "Amazon"))
    for cid, entry in smap.items():
        while len(entry) < 5:
            entry.append("")
        if entry[2] and not entry[4] and fetched < BOM_MAX_FETCH:
            fetched += 1
            try:
                r0 = sess.get(f"{base}/go/{entry[2]}", timeout=25, allow_redirects=False)
                host = re.sub(r"^https?://", "", r0.headers.get("Location", "")).split("/")[0].lower()
                entry[4] = (next((n for pat, n in NETS if re.search(pat, host)), "")
                            or ("direto" if host else ""))
            except requests.RequestException as e:
                log.warning("bom net %s: %s", entry[0], e)

    links = []
    for p in posts:
        pid = str(p.get("id"))
        cid = str((p.get("categories") or [0])[0])
        store, site = (smap.get(cid) or ["", ""])[:2]
        date = p.get("date_gmt") or p.get("date") or ""
        if date and not date.endswith(("Z", "+00:00")):
            date += "+00:00"
        # Clean link straight to the store; #fragment keeps it unique per deal
        # (so hide-on-open hides one offer, not the whole store).
        url = f"{site}#bd{pid}" if site else p.get("link", "")
        e = pmap.get(pid) or {}
        l = {"name": _clean_name(html.unescape(re.sub(r"<[^>]+>", "",
                     (p.get("title") or {}).get("rendered", "")))),
             "url": url, "date": date, "store": store or "Outras"}
        se = smap.get(cid) or []
        if len(se) >= 5 and se[4] and se[4] != "direto":
            l["net"] = se[4]       # affiliate platform, for reference
        if e.get("c"):
            l["coupon"] = e["c"]
        if e.get("u"):
            l["val"] = e["u"]      # "dd/mm" validity
        if l["name"] and url and not _hidden(cleared, url, date):
            links.append(l)
    links.sort(key=lambda l: l.get("date", ""), reverse=True)

    # Keep the caches bounded to what still matters.
    if len(pmap) > 600:
        keep = {str(p.get("id")) for p in posts}
        pmap = {k: v for k, v in pmap.items() if k in keep or len(pmap) <= 600}
        pmap = dict(list(pmap.items())[-600:])
    r2_put_amazon_links({"p": pmap, "s": smap}, BOM_MAP_KEY)
    r2_put_amazon_links({"updated": datetime.now(timezone.utc).isoformat(),
                         "links": links}, BOM_TAB_KEY)
    log.info("[%s] bom tab: %d offers, %d with coupon (%d pages fetched)",
             BOM_TAB_KEY, len(links), sum(1 for l in links if l.get("coupon")), fetched)


def get_camel_items() -> list[tuple[str, str, str, bool, str]]:
    """Deals from a price-tracker's RSS feeds (highlights + popular + top drops;
    the feeds escape the site's bot challenge). Each item's /product/<ASIN> link
    carries the ASIN and the <title> is the product name, deduped across feeds.
    Returns (amazon_url, iso_date, "", low, name) tuples."""
    out: list[tuple[str, str, str, bool, str]] = []
    feeds = SOURCES.get("camel_feeds", [])
    if not feeds:
        return out
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    seen = set()
    for feed in feeds:
        try:
            x = sess.get(feed, timeout=40).text
        except requests.RequestException as e:
            log.warning("camel feed %s: %s", feed, e)
            continue
        for it in re.findall(r"<item>(.*?)</item>", x, re.S):
            ln = re.search(r"<link>(.*?)</link>", it, re.S)
            # Only real product ASINs (start with B); skips ISBN-format books.
            m = re.search(r"/product/(B[A-Z0-9]{9})(?:[?/<]|$)", ln.group(1)) if ln else None
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            tt = re.search(r"<title>(.*?)</title>", it, re.S)
            name = _clean_name(re.sub(r"<.*?>", "", tt.group(1))) if tt else ""
            pd = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
            date = ""
            if pd:
                try:  # RFC822 -> zoned ISO so it sorts chronologically
                    date = email.utils.parsedate_to_datetime(pd.group(1).strip()).astimezone(timezone.utc).isoformat()
                except Exception:
                    date = ""
            out.append((f"https://www.amazon.es/dp/{m.group(1)}", date, "", False, name))
    log.info("camel: %d deals from %d feeds", len(out), len(feeds))
    return out


# ---------------------------------------------------------------------------
# Generic article-feed tabs. Deal blogs publish posts whose HTML links Amazon
# products; one provider handles them all, WordPress REST ("wp") or RSS with
# full content ("rss"). Sources live ONLY in the EXTRA_FEEDS_JSON secret:
#   {"f1": {"type": "wp"|"rss", "url": "...", "hours": 48}, ...}
# ---------------------------------------------------------------------------
try:
    EXTRA_FEEDS = json.loads(os.environ.get("EXTRA_FEEDS_JSON", "") or "{}")
except ValueError:
    EXTRA_FEEDS = {}
try:   # second, merged secret for the feeds added later (secrets can't be read back)
    EXTRA_FEEDS.update(json.loads(os.environ.get("EXTRA_FEEDS2_JSON", "") or "{}"))
except ValueError:
    pass
FEED_KEYS = ("f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9")
_FEED_CTA = re.compile(r"^(comprar|compra|ver|aqu[ií]|amazon|link|loja|tienda|clica|haz clic|"
                       r"oferta|chollo|ir a|cons[ií]guelo|lo quiero|m[aá]s info|hoy (en|sin)|"
                       r"sin stock|pvp|precio)\b", re.I)
_FEED_PRICE = re.compile(r"^[\d.,]+\s*(€|euros?)|—\s*[\d.,]+\s*€", re.I)


def _is_amazon_product_host(u: str) -> bool:
    h = urlparse(u).netloc.lower()
    if "media-amazon" in h or "images-amazon" in h or "ssl-images" in h:
        return False                                    # CDN images, not products
    return bool(re.search(r"(^|\.)amazon\.[a-z.]{2,7}$", h)) or \
        any(h == sh or h.endswith("." + sh) for sh in AMAZON_SHORT_HOSTS)


def _unwrap_redirect(u: str) -> str:
    """Affiliate redirectors carry the real target in a query param."""
    try:
        for vals in parse_qs(urlparse(u).query).values():
            for v in vals:
                if v.startswith("http") and _is_amazon_product_host(v):
                    return v
    except ValueError:
        pass
    return u


def _feed_posts(kind: str, url: str, sess) -> list:
    """[(content_html, iso_date, title)] newest first."""
    out = []
    if kind == "wp":
        sep = "&" if "?" in url else "?"
        for page in (1, 2):
            r = sess.get(f"{url}{sep}page={page}", timeout=40)
            if r.status_code != 200:
                break
            posts = r.json()
            if not isinstance(posts, list) or not posts:
                break
            for p in posts:
                d = p.get("date_gmt") or ""
                out.append(((p.get("content") or {}).get("rendered", ""),
                            d + "+00:00" if d else "",
                            _clean_name((p.get("title") or {}).get("rendered", ""))))
    else:
        x = sess.get(url, timeout=40).text
        for it in re.findall(r"<item>(.*?)</item>", x, re.S):
            cm = (re.search(r"<content:encoded>(.*?)</content:encoded>", it, re.S)
                  or re.search(r"<description>(.*?)</description>", it, re.S))
            body = re.sub(r"<!\[CDATA\[|\]\]>", "", cm.group(1)) if cm else ""
            tm = re.search(r"<title>(.*?)</title>", it, re.S)
            title = _clean_name(re.sub(r"<!\[CDATA\[|\]\]>", "", tm.group(1))) if tm else ""
            pd = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
            date = ""
            if pd:
                try:
                    date = email.utils.parsedate_to_datetime(pd.group(1).strip()).astimezone(timezone.utc).isoformat()
                except Exception:
                    date = ""
            out.append((body, date, title))
    return out


def _feed_page_posts(key: str, cfg: dict, sess) -> list:
    """Type "rsspage": the feed only lists articles; the products live in each
    article page. Each page is fetched ONCE (cached in R2 as the Amazon anchors
    of its body region), capped per run. The body region is cut between the
    optional "start"/"end" markers from the config, so sidebar/ad widgets that
    link unrelated products are ignored."""
    try:
        x = sess.get(cfg.get("url", ""), timeout=40).text
    except requests.RequestException as e:
        log.error("feed %s: %s", key, e)
        return []
    ckey = f"data/{key}_pages.json"
    cache: dict = r2_get_amazon_links(ckey).get("p", {})
    cutoff = datetime.now(timezone.utc) - timedelta(hours=int(cfg.get("hours", 48)))
    out, keep, fetched = [], {}, 0
    for it in re.findall(r"<item>(.*?)</item>", x, re.S):
        lm = re.search(r"<link>(.*?)</link>", it, re.S)
        tm = re.search(r"<title>(.*?)</title>", it, re.S)
        pd = re.search(r"<pubDate>(.*?)</pubDate>", it, re.S)
        link = re.sub(r"<!\[CDATA\[|\]\]>", "", lm.group(1)).strip() if lm else ""
        title = _clean_name(re.sub(r"<!\[CDATA\[|\]\]>", "", tm.group(1))) if tm else ""
        date = ""
        if pd:
            try:
                date = email.utils.parsedate_to_datetime(pd.group(1).strip()).astimezone(timezone.utc).isoformat()
            except Exception:
                date = ""
        dt = _parse_dt(date)
        if not link or (dt and dt < cutoff):
            continue
        if link not in cache:
            if fetched >= int(cfg.get("max_pages", 15)):
                continue                           # picked up next run
            fetched += 1
            try:
                h = sess.get(link, timeout=30).text
            except requests.RequestException:
                continue
            a = h.find(cfg["start"]) if cfg.get("start") else 0
            a = max(a, 0)
            b = h.find(cfg["end"], a) if cfg.get("end") else -1
            region = h[a:b] if b > a else h[a:]
            cache[link] = "".join(
                m.group(0) for m in re.finditer(r'<a\b[^>]*href="(https?://[^"]+)"[^>]*>.*?</a>', region, re.S)
                if _is_amazon_product_host(_unwrap_redirect(html.unescape(m.group(1)))))
        keep[link] = cache[link]
        out.append((cache[link], date, title))
    r2_put_amazon_links({"p": keep}, ckey)
    log.info("feed %s: %d articles in window, %d pages fetched", key, len(out), fetched)
    return out


# BC tab: Portuguese community deals site (WordPress, custom "deal" type).
# Only its Amazon store's deals: ids/dates/titles from the REST API, the ASIN
# from the deal's image file name (it is the ASIN), else from the site's own
# "go to store" interstitial (it prints the destination; Amazon is never hit).
# Config (secret BC_JSON): {"base": site, "store": Amazon store term id}.
BC_KEY = "data/bc.json"
BC_MAP_KEY = "data/bc_map.json"
BC_HOURS = int(os.environ.get("BC_HOURS", "48"))
BC_RESOLVE_MAX = int(os.environ.get("BC_RESOLVE_MAX", "15"))
BC_PAGES = int(os.environ.get("BC_PAGES", "2"))


def get_bc_items() -> list:
    try:
        cfg = json.loads(os.environ.get("BC_JSON", "") or "{}")
    except ValueError:
        cfg = {}
    base = (cfg.get("base") or "").rstrip("/")
    if not base:
        return []
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    deals, img = [], {}
    try:
        for page in range(1, BC_PAGES + 1):   # the store posts ~500 a day: 100 per page
            got = sess.get(f"{base}/wp-json/wp/v2/deal", timeout=40, params={
                "gp_loja": cfg.get("store", ""), "per_page": 100, "page": page,
                "_fields": "id,date_gmt,title,link,featured_media"}).json()
            if not isinstance(got, list) or not got:
                break
            deals += got
            ids = ",".join(str(d["featured_media"]) for d in got if d.get("featured_media"))
            media = sess.get(f"{base}/wp-json/wp/v2/media", timeout=40, params={
                "include": ids, "per_page": 100, "_fields": "id,source_url"}).json() if ids else []
            img.update({m.get("id"): m.get("source_url", "") for m in media if isinstance(m, dict)})
    except (requests.RequestException, ValueError, TypeError, KeyError) as e:
        log.warning("bc: %s", e)
        if not deals:
            return []
    bmap = r2_get_amazon_links(BC_MAP_KEY).get("m") or {}
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=BC_HOURS)).isoformat()
    out, resolved = [], 0
    for d in deals if isinstance(deals, list) else []:
        date = (d.get("date_gmt") or "") + "+00:00"
        if date < cutoff:
            continue
        key = str(d.get("id"))
        asin = bmap.get(key, "")
        if not asin:
            m = re.search(r"/([a-z0-9]{10})(?:-\d+)*(?:-\d+x\d+)?\.\w+$", img.get(d.get("featured_media"), ""))
            if m and m.group(1).startswith("b0"):
                asin = m.group(1).upper()
            elif key not in bmap and resolved < BC_RESOLVE_MAX:
                resolved += 1
                try:
                    t = sess.get(f"{base}/?gp_ir_para={key}", timeout=30,
                                 headers={"Referer": d.get("link") or base + "/"}).text
                    am = re.search(r"amazon\.[a-z.]+\\?/(?:[^\"\s]*?\\?/)?dp\\?/([A-Z0-9]{10})", t)
                    asin = am.group(1) if am else ""
                except requests.RequestException as e:
                    log.warning("bc go: %s", e)
                    continue
            bmap[key] = asin
        if asin:
            title = _clean_name(html.unescape((d.get("title") or {}).get("rendered", "")))
            out.append((f"https://www.amazon.es/dp/{asin}", date, extract_coupon_code(title), False, title))
    if len(bmap) > 5000:
        bmap = dict(list(bmap.items())[-5000:])
    r2_put_amazon_links({"m": bmap}, BC_MAP_KEY)
    log.info("bc: %d amazon deals (%d store pages read)", len(out), resolved)
    return out


# SC tab: a price comparator. Only products whose CHEAPEST in-stock offer is at
# one of the owner's affiliate stores are listed (row = that store's own link).
# The comparator's address lives in the CK_JSON secret ({"base": ...}).
CK_KEY = "data/ck.json"
CK_MAP_KEY = "data/ck_map.json"
CK_STORES = {"worten": "Worten", "darty": "Darty", "prozis": "Prozis"}
CK_LISTS = ("/", "/categoria/tecnologia", "/categoria/eletronica", "/categoria/televisores",
            "/categoria/informatica", "/categoria/computadores", "/categoria/telemoveis-smartphones",
            "/categoria/smartphones-e-acessorios", "/categoria/gaming", "/categoria/playstation",
            "/categoria/imagem-e-som", "/categoria/hi-fi", "/categoria/electrodomesticos",
            "/categoria/pequenos-electrodomesticos-de-cozinha",
            "/categoria/grandes-electrodomesticos-de-cozinha",
            "/categoria/electrodomesticos-de-limpeza", "/categoria/relogios")
CK_LISTS_PER_RUN = 3     # list pages read per run (rotating)
CK_PAGES_PER_RUN = 15    # product pages read per run (2 s apart)
CK_RECHECK_H = 12        # a product's offers are re-read after this long
CK_KEEP_DAYS = 3         # products off every list for this long are dropped
CK_KEEPA_PER_RUN = 10    # EAN lookups per run, at the START of the run (tokens are
                         # spent by the other tabs later), out of the shared budget


def _ck_cfg() -> dict:
    try:
        return json.loads(os.environ.get("CK_JSON", "") or "{}")
    except ValueError:
        return {}


def _ck_store(name: str) -> str:
    n = name.strip().lower()
    return next((v for k, v in CK_STORES.items() if n == k or n.startswith(k + " ")), "")


def _ck_clean_url(u: str) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    sp = urlsplit(html.unescape(u))
    q = [(k, v) for k, v in parse_qsl(sp.query, keep_blank_values=True) if not k.startswith("utm_")]
    return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(q), ""))


def _ck_offers(page: str) -> list:
    """Store offers of a product page: name, price, link, cheapest?, unavailable?"""
    i = page.find("Comparar preços")
    if i < 0:
        return []
    sec = page[i:]
    j = sec.find("Grátis para iOS")
    if j > 0:
        sec = sec[:j]
    out = []
    for blk in sec.split('<img alt="')[1:]:
        name = html.unescape(blk.split('"', 1)[0]).strip()
        sp = re.search(r"<span[^>]*>(.*?)</span>", blk, re.S)
        status = re.sub(r"<[^>]+>", "", sp.group(1)) if sp else ""
        pm = re.search(r"<p[^>]*>\s*([\d.]+,\d{2})\s*€\s*</p>", blk[sp.end():] if sp else blk)
        lm = re.search(r'href="(https?://[^"]+)"', blk)
        if not (name and pm):
            continue
        out.append({"s": name, "p": float(pm.group(1).replace(".", "").replace(",", ".")),
                    "u": _ck_clean_url(lm.group(1)) if lm else "",
                    "cheap": "Mais barato" in status, "na": "Indispon" in status})
    return out


def _eur(x: float) -> str:
    return f"{x:.2f}".replace(".", ",") + " €"


def _ck_keepa(entries: list, now_iso: str):
    """Amazon.es price of each product by EAN (1 token per product found):
    k = {"a": asin, "c": current cents, "m": all-time-low cents}."""
    if not KEEPA_API_KEY or not entries:
        return
    try:
        data = requests.get("https://api.keepa.com/product", timeout=60, params={
            "key": KEEPA_API_KEY, "domain": KEEPA_DOMAIN, "stats": 180,
            "code": ",".join(e["ean"] for e in entries)}).json()
    except (requests.RequestException, ValueError) as ex:
        log.warning("ck keepa: %s", ex)
        return
    if "products" not in data:
        log.warning("ck keepa: no products (tokensLeft %s)", data.get("tokensLeft"))
        return
    by_ean: dict = {}
    for p in data.get("products") or []:
        st = p.get("stats") or {}
        mn, cur = st.get("min") or [], st.get("current") or []
        lows = [mn[i][1] for i in KEEPA_PRICE_SERIES if i < len(mn) and isinstance(mn[i], list)
                and isinstance(mn[i][1], int) and mn[i][1] > 0]
        curs = [cur[i] for i in KEEPA_PRICE_SERIES if i < len(cur) and isinstance(cur[i], int) and cur[i] > 0]
        info = {"a": p.get("asin", ""), "c": min(curs) if curs else 0, "m": min(lows) if lows else 0}
        for code in (p.get("eanList") or []) + (p.get("upcList") or []):
            prev = by_ean.get(code)
            if not prev or (info["c"] and (not prev["c"] or info["c"] < prev["c"])):
                by_ean[code] = info
    found = 0
    for e in entries:
        ean = e["ean"]
        k = by_ean.get(ean) or by_ean.get(ean.lstrip("0")) or by_ean.get(ean.zfill(13)) or {}
        e["k"], e["kt"] = k, now_iso
        found += bool(k)
    log.info("ck keepa: %d/%d EANs on Amazon (tokensLeft %s)", found, len(entries), data.get("tokensLeft"))


def ck_keepa_first(price_budget: list):
    """Before the tabs run: Amazon.es price (by EAN) of the SC deals that are
    listed now and were not checked in 24h. Never-checked ones go first."""
    if not KEEPA_API_KEY or not _ck_cfg().get("base") or price_budget[0] <= 0:
        log.info("ck keepa first: off (key %s, base %s, budget %s)", bool(KEEPA_API_KEY),
                 bool(_ck_cfg().get("base")), price_budget[0])
        return
    st = r2_get_amazon_links(CK_MAP_KEY) or {}
    prod = st.get("p") or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    kday = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    due = sorted((e for e in prod.values() if e.get("o") and e.get("ean") and e.get("kt", "") < kday),
                 key=lambda e: e.get("kt", ""))
    batch = due[:min(CK_KEEPA_PER_RUN, price_budget[0])]
    log.info("ck keepa first: %d listed, %d with EAN, %d due, budget %d",
             sum(1 for e in prod.values() if e.get("o")),
             sum(1 for e in prod.values() if e.get("o") and e.get("ean")), len(due), price_budget[0])
    if not batch:
        return
    _ck_keepa(batch, now_iso)
    price_budget[0] -= sum(1 for e in batch if e.get("k"))
    r2_put_amazon_links(st, CK_MAP_KEY)


def get_ck_items() -> list:
    """Queues the SC rows (non-Amazon) for this tab; returns no Amazon items."""
    base = (_ck_cfg().get("base") or "").rstrip("/")
    if not base:
        return []
    st = r2_get_amazon_links(CK_MAP_KEY) or {}
    cand: dict = st.get("c") or {}     # product path -> last seen on a list
    prod: dict = st.get("p") or {}     # product path -> {t, n, o, nx, q}
    i0 = int(st.get("i") or 0)
    wseen: dict = st.get("w") or {}    # worten product id -> {ean, p, t} seen on the comparator
    sess = requests.Session()
    sess.headers.update(_BROWSER_HEADERS)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    for k in range(CK_LISTS_PER_RUN):
        path = CK_LISTS[(i0 + k) % len(CK_LISTS)]
        try:
            r = sess.get(base + path, timeout=40)
            if r.status_code == 429:
                break
            for pid in dict.fromkeys(re.findall(r'href="/produto/(\d+/[^"?#]+)"', r.text)):
                cand[pid] = now_iso
        except requests.RequestException as e:
            log.warning("ck list: %s", e)
        time.sleep(2)
    i0 = (i0 + CK_LISTS_PER_RUN) % len(CK_LISTS)
    keep = (now - timedelta(days=CK_KEEP_DAYS)).isoformat()
    cand = {k: v for k, v in cand.items() if v >= keep}
    prod = {k: v for k, v in prod.items() if k in cand}
    stale = (now - timedelta(hours=CK_RECHECK_H)).isoformat()
    due = sorted((k for k in cand if (prod.get(k) or {}).get("t", "") < stale),
                 key=lambda k: (prod.get(k) or {}).get("t", ""))
    # Listed deals read before EANs were kept: re-read them first (one-off catch-up).
    fix = [k for k in cand if (prod.get(k) or {}).get("o") and not prod[k].get("ean")]
    due = fix[:60] + [k for k in due if k not in fix][:CK_PAGES_PER_RUN]
    read = 0
    for pid in due:
        try:
            r = sess.get(f"{base}/produto/{pid}", timeout=40)
        except requests.RequestException as e:
            log.warning("ck page: %s", e)
            continue
        if r.status_code == 429:
            break
        if r.status_code == 404:
            cand.pop(pid, None)
            prod.pop(pid, None)
            continue
        if r.status_code != 200:
            continue
        read += 1
        offers = [o for o in _ck_offers(r.text) if not o["na"]]
        ours = [o for o in offers if o["cheap"] and o["u"] and _ck_store(o["s"])] if len(offers) >= 2 else []
        others = sorted(o["p"] for o in offers if not o["cheap"])
        em = re.search(r'"gtin(?:8|12|13|14)?"\s*:\s*"(\d{8,14})"', r.text)
        nm = re.search(r'"@type"\s*:\s*"Product"\s*,\s*"name"\s*:\s*"((?:[^"\\]|\\.)*)"', r.text)
        e = prod.get(pid) or {}
        e["t"] = now_iso
        if em:
            e["ean"] = em.group(1)
        if nm:
            try:
                e["n"] = _clean_name(json.loads('"' + nm.group(1) + '"'))
            except ValueError:
                pass
        if ours:
            e["o"] = [[_ck_store(o["s"]), o["u"], o["p"]] for o in ours]
            e["nx"] = others[0] if others else 0
            e.setdefault("q", now_iso)
        else:
            for f in ("o", "nx", "q"):
                e.pop(f, None)
        prod[pid] = e
        if e.get("ean"):
            for o in offers:
                wid = _wt_id(o["u"]) if _ck_store(o["s"]) == "Worten" else ""
                if wid:
                    wseen[wid] = {"ean": e["ean"], "p": o["p"], "t": now_iso}
        time.sleep(2)
    if len(wseen) > 5000:
        wseen = dict(sorted(wseen.items(), key=lambda kv: kv[1].get("t", ""))[-5000:])
    rows = 0
    kst = {"below": 0, "cheaper": 0, "amazon": 0, "none": 0}
    for pid, e in prod.items():
        for shop, url, price in e.get("o") or []:
            if shop not in CK_STORES.values():      # store dropped from the list
                continue
            label = f"{e.get('n') or 'Produto'} · {_eur(price)}"
            if e.get("nx") and e["nx"] > price:
                label += f" (−{_eur(e['nx'] - price)} que a 2.ª loja)"
            k = e.get("k") or {}
            if k.get("m") and price * 100 <= k["m"]:
                label += f" · 🟢 abaixo do mínimo Amazon ({_eur(k['m'] / 100)})"
            elif k.get("c") and price * 100 < k["c"]:
                label += f" · mais barato que a Amazon ({_eur(k['c'] / 100)})"
            elif k.get("c"):
                label += f" · Amazon {_eur(k['c'] / 100)}"
            tab_other(shop, url, e.get("q", ""), "", label)
            if k.get("m") and price * 100 <= k["m"]:     # same green dot as Keepa lows
                for r in _EXTRA_ROWS.get(_CUR_TAB[0] or "", []):
                    if r["url"] == url:
                        r.update(low=True, minp=round(k['m'] / 100, 2), minlbl="Amazon")
            rows += 1
            kst["below" if k.get("m") and price * 100 <= k["m"] else
                "cheaper" if k.get("c") and price * 100 < k["c"] else
                "amazon" if k.get("c") else "none"] += 1
    r2_put_amazon_links({"c": cand, "p": prod, "i": i0, "w": wseen}, CK_MAP_KEY)
    log.info("ck: %d rows, %d candidates, %d product pages read, %d still due; vs Amazon: "
             "%d below its all-time low, %d cheaper, %d Amazon cheaper, %d not on Amazon/unchecked",
             rows, len(cand), read, max(0, len(due) - read),
             kst["below"], kst["cheaper"], kst["amazon"], kst["none"])
    return []


# Worten tab: Amazon.es price of each listed Worten product, by its EAN and
# Worten price as seen on the SC comparator (the store itself blocks the runner). Same green dot as the
# Keepa lows when the Worten price is at/below Amazon's all-time low.
WT_EAN_KEY = "data/wt_ean.json"
WT_KEEPA_PER_RUN = 10    # Keepa EAN lookups per run, out of the shared budget
WT_KEEPA_DAYS = 3        # Amazon side re-checked after this long


def _wt_id(u: str) -> str:
    m = re.search(r"worten\.pt/produtos/[^?#]*?-(\d{5,})/?(?:[?#]|$)", u or "")
    return m.group(1) if m else ""


def wt_keepa_first(price_budget: list):
    if not KEEPA_API_KEY or price_budget[0] <= 0:
        return
    st = r2_get_amazon_links(WT_EAN_KEY) or {}
    m = st.get("m") or {}
    now = datetime.now(timezone.utc)
    cut = (now - timedelta(days=WT_KEEPA_DAYS)).isoformat()
    due = sorted((e for e in m.values() if e.get("ean") and e.get("kt", "") < cut),
                 key=lambda e: e.get("kt", ""))
    batch = due[:min(WT_KEEPA_PER_RUN, price_budget[0])]
    log.info("wt keepa first: %d listed, %d with EAN, %d due, budget %d",
             len(m), sum(1 for e in m.values() if e.get("ean")), len(due), price_budget[0])
    if not batch:
        return
    _ck_keepa(batch, now.isoformat())
    price_budget[0] -= sum(1 for e in batch if e.get("k"))
    r2_put_amazon_links(st, WT_EAN_KEY)


def wt_ean_annotate(links: list):
    """EAN + Worten price from the comparator; mark the listed rows vs Amazon."""
    st = r2_get_amazon_links(WT_EAN_KEY) or {}
    urls = {l["url"] for l in links}
    m = {u: e for u, e in (st.get("m") or {}).items() if u in urls}
    ck_base = _ck_cfg().get("base") or ""
    ck_src = _src_host(ck_base) if ck_base else ""
    own = [l for l in links if not (ck_src and l.get("src") == ck_src)]   # SC rows carry their own
    wseen = (r2_get_amazon_links(CK_MAP_KEY) or {}).get("w") or {} if ck_base else {}
    for l in own:
        w = wseen.get(_wt_id(l["url"]))
        if not w:
            continue
        e = m.setdefault(l["url"], {})
        if e.get("ean") != w["ean"]:
            e.pop("k", None)
            e.pop("kt", None)
        e.update(ean=w["ean"], p=w["p"])
    marked = 0
    for l in own:
        e = m.get(l["url"]) or {}
        k, p = e.get("k") or {}, e.get("p") or 0
        if not p:
            continue
        sfx = f" · {_eur(p)}"
        if k.get("m") and p * 100 <= k["m"]:
            sfx += f" · 🟢 abaixo do mínimo Amazon ({_eur(k['m'] / 100)})"
            l.update(low=True, minp=round(k["m"] / 100, 2), minlbl="Amazon")
            marked += 1
        elif k.get("c") and p * 100 < k["c"]:
            sfx += f" · mais barato que a Amazon ({_eur(k['c'] / 100)})"
        elif k.get("c"):
            sfx += f" · Amazon {_eur(k['c'] / 100)}"
        l["name"] = (l.get("name") or "Produto Worten") + sfx
    r2_put_amazon_links({"m": m}, WT_EAN_KEY)
    log.info("wt ean: %d listed, %d with EAN, %d Amazon-checked, %d below Amazon's all-time low",
             len(own),
             sum(1 for e in m.values() if e.get("ean")), sum(1 for e in m.values() if "kt" in e), marked)


def make_feed_provider(key: str):
    """items_fn for one configured feed tab: (amazon_url, date, coupon, low, name)."""
    def _items():
        cfg = EXTRA_FEEDS.get(key) or {}
        url = cfg.get("url", "")
        if not url:
            return []
        sess = requests.Session()
        sess.headers.update(_BROWSER_HEADERS)
        cutoff = datetime.now(timezone.utc) - timedelta(hours=int(cfg.get("hours", 48)))
        out, seen = [], set()
        try:
            posts = (_feed_page_posts(key, cfg, sess) if cfg.get("type") == "rsspage"
                     else _feed_posts(cfg.get("type", "wp"), url, sess))
        except (requests.RequestException, ValueError) as e:
            log.error("feed %s: %s", key, e)
            return []
        for body, date, title in posts:
            pdt = _parse_dt(date)
            if pdt and pdt < cutoff:
                continue                                 # keep the tab fresh
            body = re.sub(r"<!--.*?-->", "", html.unescape(body), flags=re.S)
            store_scan_text(body, date, title)           # transversal store tabs
            names: dict = {}
            urls: list = []
            for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', body, re.S):
                href = _unwrap_redirect(m.group(1))
                if not _is_amazon_product_host(href):
                    continue
                if any(href.split("/")[2].endswith(sh) for sh in AMAZON_SHORT_HOSTS):
                    href = href.split("?", 1)[0]         # same short link, tracking variants
                if href not in urls:
                    urls.append(href)
                txt = _clean_name(re.sub(r"<[^>]+>", "", m.group(2)))
                if (len(txt) >= 8 and not _FEED_CTA.match(txt) and not _FEED_PRICE.search(txt)
                        and len(txt) > len(names.get(href, ""))):
                    names[href] = txt
            if not urls:   # some blogs paste the product URL as plain text
                for href in re.findall(r"https?://[^\s<>\"']+", re.sub(r"<[^>]+>", " ", body)):
                    href = _unwrap_redirect(href.rstrip(".,;)"))
                    if _is_amazon_product_host(href) and href not in urls:
                        urls.append(href)
            # a coupon in the body only belongs to the product when it is the only one
            coupon = (extract_coupon_code(body) or extract_coupon_code(title)) if len(urls) == 1 else ""
            for u in urls:
                if u in seen:
                    continue
                seen.add(u)
                # Multi-product article without a usable anchor: leave the name to
                # the URL slug / Keepa title instead of repeating the article title.
                out.append((u, date, coupon, False,
                            names.get(u) or (title if len(urls) == 1 else "")))
        log.info("feed %s: %d amazon links", key, len(out))
        return out
    return _items


def scrape_amazon_links():
    """Scan each configured Telegram list into its own JSON, then refresh the page.
    Telegram tab -> data/amazon_links.json ; Descontos tab -> data/descontos.json."""
    log.info("=== Amazon link scan at %s ===", datetime.now().isoformat())
    cleared = r2_get_amazon_cleared()  # admin-cleared / opened URLs, excluded from all lists
    # Links used to carry ?tag=...; hidden/cleared entries recorded back then must
    # keep matching now that URLs are clean. Additive, so store-tab URLs (which
    # legitimately have query strings) are untouched.
    for u in [u for u in cleared if "/dp/" in u and "?" in u]:
        cleared.setdefault(u.split("?", 1)[0], cleared[u])
    for v in _STORE_ITEMS.values():    # fresh transversal store collector this run
        v.clear()
    _EXTRA_ROWS.clear()                # fresh per-tab non-Amazon rows this run
    _SHORT_CACHE.clear()
    _SHORT_CACHE.update(r2_get_amazon_links(SHORT_CACHE_KEY).get("c", {}))
    _SHORT_OPENED[0] = 0

    # Cross-check EVERY list against the reference source on every run. Any
    # product seen there (ASIN or Worten URL) is banned while inside its 12h
    # freshness window (the stamp refreshes each scan it stays fresh). After
    # the window passes, a source re-publishing it with a newer date brings it
    # back to the lists.
    _sess = requests.Session()
    _sess.headers.update(_BROWSER_HEADERS)
    cupo_recent, cupo_worten = reference_recent_asins(_sess, hours=REFERENCE_WINDOW_HOURS)
    now_iso = datetime.now(timezone.utc).isoformat()
    BANNED_KEY = "data/cupo_banned.json"
    # {asin_or_worten_url: time the reference site last published/updated it}
    banned = r2_get_amazon_links(BANNED_KEY).get("b", {})
    for k, t in list(cupo_recent.items()) + list(cupo_worten.items()):
        prev = _parse_dt(banned.get(k, ""))
        new = _parse_dt(t) or datetime.now(timezone.utc)
        if prev is None or new > prev:
            banned[k] = new.isoformat()
    # "On the reference site right now" is derived from the STORED map, not from
    # this run's read: a failed or empty read (site hiccup, shield, timeout)
    # must never be taken as "nothing is on the site" and release live deals.
    _win = timedelta(hours=REFERENCE_WINDOW_HOURS)
    _now = datetime.now(timezone.utc)
    cupo_now = {k for k, t in banned.items() if (_parse_dt(t) or _now - 2 * _win) >= _now - _win}
    if not cupo_recent and not cupo_worten:
        log.warning("reference read returned nothing this run; protecting %d products from the stored map",
                    len(cupo_now))

    # Shared ASIN -> product name map. Sources that expose titles (DEZ/NAS/TITAS/
    # Chollo, and any slug) fill it; bare /dp/ASIN links on other tabs reuse it,
    # so the same deal shows a real name everywhere. Persisted across runs.
    NAMES_KEY = "data/names_by_asin.json"
    _nm = r2_get_amazon_links(NAMES_KEY)
    # Scrub poisoned entries (name == ASIN counts as no name).
    name_map = {a: n for a, n in _nm.get("n", {}).items() if n and n != a}
    keepa_tried = set(_nm.get("tried", []))   # ASINs already looked up on Keepa

    # Transversal all-time-low cache (per ASIN, 24h TTL), shared by every tab.
    # Priced via Keepa BEFORE each tab is written, so the dot is right on first
    # appearance. price_budget is the shared per-run token cap across all tabs.
    LOW_KEY = "data/keepa.json"
    low_cache = r2_get_amazon_links(LOW_KEY).get("k", {})
    all_asins = set()           # every ASIN shown this run -> to bound the cache
    price_budget = [KEEPA_MAX_PRICE_PER_RUN]
    try:
        amzlist_keepa_first(low_cache, price_budget, all_asins)
    except Exception as e:   # the uploaded list must never break the run
        log.error("amzlist keepa: %s", e)
    try:
        ck_keepa_first(price_budget)
    except Exception as e:
        log.error("ck keepa: %s", e)
    try:
        wt_keepa_first(price_budget)
    except Exception as e:
        log.error("wt keepa: %s", e)

    # Deals on several lists are NOT removed anymore: every tab keeps its copy
    # and the UI colors the row, stronger the more lists carry it. `results`
    # holds each tab's written state so multiplicity is stamped after the loop.
    results = {}

    last = None
    TAB_ROWS = [
        (AMAZON_TELEGRAM_CHANNELS, AMAZON_WEB_PAGES, None, "data/amazon_links.json"),
        (SOURCES.get("descontos_channels", []), [], None, "data/descontos.json"),
        ([], SOURCES.get("deluxe_pages", []), None, "data/deluxe.json"),
        ([], [], get_chollo_items, "data/chollo.json"),
        ([], [], lambda: get_dez_items(set()), "data/dez.json"),
        (SOURCES.get("nas_channels", []), [], None, "data/nas.json"),
        ([], [], get_mi_items, "data/mi.json"),
        ([], [], get_cholloes_items, "data/cholloes.json"),
        ([], [], get_camel_items, "data/camel.json"),
        ([], [], get_titas_items, "data/titas.json"),
        (TG_TABS.get("terapia", []), [], get_terapia_items, "data/terapia.json"),
        ([], [], get_dib_items, "data/dib.json"),
        ([], [], get_pg_items, PG_KEY),
        ([], [], get_sa_items, SA_KEY),
        ([], [], get_cupoes_items, COUPON_KEY),
        ([], [], get_g4_items, "data/g4.json"),
        (JP_CHANNELS, [], None, "data/jp.json"),
        ([], [], get_xaxu_items, XAXU_KEY),
    ] + [(TG_TABS[k], [], None, f"data/{k}.json") for k in TG_NEW_TABS if TG_TABS.get(k)] + [([], [], make_feed_provider(k), f"data/{k}.json") for k in FEED_KEYS] + [([], [], get_bc_items, BC_KEY), ([], [], get_ck_items, CK_KEY)]
    _XAXU_CTX["cleared"] = cleared
    _COUPON_CTX.update(low=low_cache, names=name_map)
    for i, (channels, web_pages, items_fn, state_key) in enumerate(TAB_ROWS):
        # The reference-source sticky-ban is applied via `banned`.
        exclude = None
        by_date = state_key in ("data/deluxe.json", "data/chollo.json",
                                "data/dez.json", "data/nas.json", "data/mi.json",
                                "data/cholloes.json", "data/camel.json", "data/titas.json",
                                "data/terapia.json", "data/dib.json", PG_KEY, "data/g4.json", "data/jp.json",
                                XAXU_KEY, "data/super.json", "data/erdc.json", "data/caza.json", "data/china.json",
                                "data/cdc.json", "data/ee.json", "data/bp.json", "data/dn.json", SA_KEY, COUPON_KEY,
                                "data/f1.json", "data/f2.json", "data/f3.json",
                                "data/f4.json", "data/f5.json", "data/f6.json",
                                "data/f7.json", "data/f8.json", "data/f9.json", BC_KEY, CK_KEY)
        # TITAS: only top-1000 most-popular AND at all-time low.
        top_rank = 1000 if state_key == "data/titas.json" else None
        # Fair share of the Keepa token budget: a tab may spend at most its slice
        # of what is still left, so a hungry early tab (e.g. one scanning
        # hundreds of candidates) can't starve the last ones. Whatever a tab
        # does not use stays in the pot for the tabs after it.
        fair = None
        if price_budget:
            tabs_left = len(TAB_ROWS) - i
            fair = [max(1, price_budget[0] // tabs_left), price_budget[0]]
            slice_cap = fair[0]
        try:
            last = scan_amazon_list(channels, web_pages, state_key, cleared, items_fn,
                                    exclude, by_date, name_map, keepa_tried, low_cache, all_asins,
                                    fair, banned, top_rank, cupo_now)
        except Exception as e:   # one broken source must never stop the other tabs
            log.exception("[%s] tab failed: %s", state_key, e)
            continue
        if price_budget and fair is not None:
            price_budget[0] -= slice_cap - fair[0]   # only what this tab spent
        results[state_key] = last

    # Worten tab: every Worten product row from every tab, in one list
    # (deduped by product URL, newest first). Rows already passed the
    # hide-on-open filter in their own tabs. Only real worten.pt product
    # pages — coupon landing pages and shorteners are left out.
    wt_all: dict = {}
    for sk, state in results.items():
        for l in state.get("links", []):
            if not (l.get("wt") or l.get("shop") == "Worten"):
                continue
            if "worten.pt/" not in l.get("url", ""):
                continue
            prev = wt_all.get(l["url"])
            if prev is None or (l.get("date") or "") > (prev.get("date") or ""):
                row = dict(l)
                row["wt"] = 1
                row.pop("x", None)
                wt_all[l["url"]] = row
    # Undated sightings (a page scanned without a post time) keep the date they
    # were FIRST seen, persisted from the previous run; stamping "now" every run
    # made opened deals come back every 10 minutes.
    wt_prev = r2_get_amazon_links("data/worten.json")
    wt_first = {l.get("url"): l.get("date") for l in wt_prev.get("links", [])}
    wt_first.update(wt_prev.get("first", {}))
    first_out: dict = {}
    for it in _STORE_ITEMS.get("worten") or []:
        u = it.get("url", "")
        if not u:
            continue
        date = it.get("date") or wt_first.get(u) or first_out.get(u) or now_iso
        if not it.get("date"):
            first_out[u] = date
        if _hidden(cleared, u, date):
            continue
        row = {"name": it.get("name") or "Produto Worten", "url": u,
               "date": date, "wt": 1}
        if it.get("src"):
            row["src"] = it["src"]
        if it.get("coupon"):
            row["coupon"] = it["coupon"]
        prev = wt_all.get(u)
        if prev is None or (row["date"] or "") > (prev.get("date") or ""):
            if prev and prev.get("name") and not row["name"].startswith("Produto "):
                pass
            elif prev and prev.get("name"):
                row["name"] = prev["name"]
            wt_all[u] = row
    if len(_SHORT_CACHE) > 20000:
        for k in list(_SHORT_CACHE)[:len(_SHORT_CACHE) - 20000]:
            del _SHORT_CACHE[k]
    r2_put_amazon_links({"c": _SHORT_CACHE}, SHORT_CACHE_KEY)
    wt_links = sorted(wt_all.values(), key=lambda l: l.get("date") or "", reverse=True)[:300]
    try:
        wt_ean_annotate(wt_links)
    except Exception as e:   # the Amazon comparison must never break the Worten tab
        log.error("wt ean: %s", e)
    r2_put_amazon_links({"updated": now_iso, "links": wt_links, "first": first_out}, "data/worten.json")
    log.info("[data/worten.json] worten tab: %d links (%d short links opened this run)",
             len(wt_links), _SHORT_OPENED[0])

    # Cupões tab also gathers the coupon deals of every other list: Amazon rows
    # with a coupon code from the post, or a clip / S&S coupon seen on Keepa.
    cup = results.get(COUPON_KEY)
    if cup is not None:
        by_asin = {_asin_from_url(l["url"]): l for l in cup.get("links", [])}
        added = 0
        for sk, state in results.items():
            if sk == COUPON_KEY:
                continue
            for l in state.get("links", []):
                a = _asin_from_url(l.get("url", ""))
                kx = l.get("kx") or {}
                if not a or not (l.get("coupon") or kx.get("cp") or kx.get("sc")):
                    continue
                p = by_asin.get(a)
                if p is None:
                    row = dict(l)
                    row.pop("x", None)
                    by_asin[a] = row
                    added += 1
                else:
                    if l.get("coupon") and not p.get("coupon"):
                        p["coupon"] = l["coupon"]
                    if (l.get("date") or "") > (p.get("date") or ""):
                        p["date"] = l["date"]
        # One row per product: colour/size variants share the title, so keep
        # only the newest row of each name (codes gathered onto it).
        by_name: dict = {}
        for l in sorted(by_asin.values(), key=lambda l: l.get("date") or "", reverse=True):
            k = re.sub(r"\W+", " ", (l.get("name") or "").lower()).strip()[:60] or l["url"]
            p = by_name.get(k)
            if p is None:
                by_name[k] = l
            elif l.get("coupon") and not p.get("coupon"):
                p["coupon"] = l["coupon"]
        cup["links"] = list(by_name.values())
        r2_put_amazon_links(cup, COUPON_KEY)
        log.info("[%s] +%d coupon deals from the other lists (%d rows)", COUPON_KEY, added, len(cup["links"]))

    # Stamp cross-tab multiplicity: x = number of lists carrying the ASIN this
    # run. Only rows with x >= 2 carry the field; the UI tints them (stronger
    # with more lists). Tabs whose links changed are re-written.
    count: dict = {}
    for sk, state in results.items():
        if sk == COUPON_KEY:
            continue   # a copy of the other lists' coupon rows: not one more list
        for a in {_asin_from_url(l["url"]) for l in state.get("links", [])} - {""}:
            count[a] = count.get(a, 0) + 1
    for state_key, state in results.items():
        changed = False
        for l in state.get("links", []):
            x = count.get(_asin_from_url(l["url"]), 1)
            if x >= 2 and l.get("x") != x:
                l["x"] = x
                changed = True
            elif x < 2 and l.pop("x", None) is not None:
                changed = True
        if changed:
            r2_put_amazon_links(state, state_key)

    # Persist the all-time-low cache (already refreshed per-tab before writing),
    # bounded to the ASINs still shown.
    low_cache = {a: low_cache[a] for a in all_asins if a in low_cache}
    r2_put_amazon_links({"k": low_cache}, LOW_KEY)

    # Persist the sticky reference-source ban map (bounded to most recent bans).
    if len(banned) > 100000:
        banned = dict(sorted(banned.items(), key=lambda kv: kv[1])[-100000:])
    r2_put_amazon_links({"b": banned}, BANNED_KEY)

    # Persist the shared ASIN -> name map + the Keepa "already tried" set (bounded).
    if len(name_map) > 80000:
        name_map = dict(list(name_map.items())[-80000:])
    r2_put_amazon_links({"n": name_map, "tried": sorted(keepa_tried)[-100000:]}, NAMES_KEY)

    # xaxu: Amazon cards still without an ASIN keep a row that opens the deal page.
    try:
        xaxu_add_unmapped(results.get(XAXU_KEY), cleared)
    except Exception as e:   # one source must never break the run
        log.error("xaxu unmapped rows: %s", e)

    # Non-Amazon store tabs, fed transversally by every source above.
    write_store_tabs(cleared)

    # Bom tab: coupon/discount site, grouped by store in the UI.
    write_bom_tab(cleared)

    r2_upload_amazon_html()
    return last


def _asin_from_url(u: str) -> str:
    m = re.search(r"/dp/([A-Z0-9]{10})", u or "")
    return m.group(1) if m else ""


def _parse_dt(s):
    """Parse an ISO timestamp (handles trailing Z); return aware datetime or None."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None


def _ban_until(stamp: str) -> str:
    """End of a product's time on the reference site: its post time + window.
    A source must publish AFTER this to bring the deal back."""
    d = _parse_dt(stamp)
    return (d + timedelta(hours=REFERENCE_WINDOW_HOURS)).isoformat() if d else stamp


def _dt_after(a, b) -> bool:
    """True if timestamp a is strictly newer than b (both parseable)."""
    da, db = _parse_dt(a), _parse_dt(b)
    return bool(da and db and da > db)


def scan_amazon_list(channels, web_pages, state_key, cleared, items_fn=None, exclude_asins=None, sort_by_date=False, name_map=None, keepa_tried=None, low_cache=None, all_asins=None, price_budget=None, banned=None, top_rank=None, cupo_now=None):
    """Build the freshest batch of clean affiliate links for one source list."""
    existing = r2_get_amazon_links(state_key)
    # Resolution cache: raw short/long URL -> resolved dict (avoids re-expanding).
    cache = existing.get("cache", {})
    # Persistent real-title cache: link id -> product name (filled over time).
    # A value equal to the id's ASIN is a poisoned entry, not a name.
    names = {k: v for k, v in existing.get("names", {}).items()
             if v and v != k.split("-")[0]}
    # First time we saw each URL (used as the date for web sources like Deluxe,
    # whose pages report "now" as the publish date).
    seen = existing.get("seen", {})

    # Collect posts that contain Amazon links, with their publish time, so we can
    # keep only the most recent batch (posts within N hours of the newest one).
    raw_to_coupon: dict[str, str] = {}   # raw url -> checkout coupon code (if any)
    # Worten deals from the same sources are kept IN this tab's list too,
    # marked differently in the UI (no ASIN -> no Keepa; the row opens the
    # link). Query strings are stripped so the links stay clean.
    WORTEN_RE = re.compile(r"https?://(?:www\.)?worten\.pt/[^\s\"'<>\\]+", re.I)
    wt_rows: list[dict] = []
    wt_seen = set()

    def _wt_collect(text, date="", name=""):
        for u in WORTEN_RE.findall(text or ""):
            u = re.sub(r"[?#].*$", "", html.unescape(u)).rstrip(").,;/")
            path = u.split("/", 3)[-1] if u.count("/") >= 3 else ""
            # product pages carry a numeric id in the path; skip category/home
            if len(path) < 8 or not re.search(r"\d", path) or u in wt_seen:
                continue
            wt_seen.add(u)
            seg = [s for s in path.split("/") if s]
            slug = re.sub(r"[-_]+", " ", seg[-1]).strip() if seg else ""
            wt_rows.append({"url": u, "date": date, "wt": 1, "src": _CUR_SRC[0],
                            "name": name or (_clean_name(slug) if len(slug) > 3 else "Produto Worten"),
                            "coupon": extract_coupon_code(text)})

    # Tabs that show EVERYTHING their channels publish: any other store's
    # product link becomes a badged row too (Amazon/Worten handled elsewhere).
    # Generic shorteners (t.ly, bit.ly, ...) are resolved ONCE (cached per tab);
    # challenge-walled ones keep the short link and take the store name from
    # the post text instead.
    show_all = state_key in OTHER_STORE_TABS
    scache = existing.get("scache", {})   # shortener url -> final url ("" = unresolvable)
    _IMAGE_URL = re.compile(r"\.(?:jpe?g|png|webp|gif|avif)(?:[_?#.]|$)|imgur\.com|alicdn\.com|"
                            r"aliexpress-media\.com|uguu\.se|/media/files/", re.I)
    _OTHER_SKIP = re.compile(r"t\.me/|telegram\.me/|/category/|worten\.pt/|whatsapp|facebook|instagram", re.I)
    busy = state_key in BUSY_TG_TABS
    # tidd.ly is Awin's shortener: resolving it once reveals the real store
    # (e.g. Worten), so the row gets the right badge/red dot and a clean link.
    _GENERIC_SHORT = ("t.ly", "bit.ly", "tinyurl.com", "cutt.ly", "rb.gy", "is.gd",
                      "s.id", "shorturl.at", "tny.im", "rebrand.ly", "tidd.ly")
    _SHOP_WORDS = ("aliexpress", "worten", "prozis", "pccomponentes", "fnac",
                   "mediamarkt", "decathlon", "lidl", "continente", "ikea", "shein",
                   "temu", "notino", "pcdiga", "radiopopular", "auchan", "wells")

    def _shop_label(host_or_text, from_text=False):
        s = host_or_text.lower()
        for w in _SHOP_WORDS:
            if w in s.replace(" ", ""):
                return {"aliexpress": "AliExpress", "pccomponentes": "PCComponentes"}.get(
                    w, w.capitalize())
        if from_text:
            return "Outra loja"
        parts = re.sub(r"^www\.", "", s).split(".")
        return (parts[-2] if len(parts) >= 2 else s).capitalize()

    def _other_collect(h, date="", name=""):
        found_amz = []
        line_names = _line_deal_names(h) if busy else {}
        for u in re.findall(r'href="(https?://[^"]+)"', h or ""):
            u2 = html.unescape(u)
            if AMAZON_HOST_RE.search(u2) or CUSTOM_ASIN_RE.search(u2) or _OTHER_SKIP.search(u2):
                continue
            if busy and _NOT_A_DEAL.search(u2):
                continue
            link_name = line_names.get(u2) or name
            aw = 1 if _is_awin(u2) else 0
            # Affiliate / redirect wrappers (Awin ued=, tracker u=, coupon pages
            # url=, shortener?https://...) carry the store link inside: use the
            # innermost one, before the query string is dropped.
            inner = re.findall(r"https?://[^\s&\"'<>]+", unquote(unquote(html.unescape(u2)))[8:])
            if inner:
                u2 = inner[-1]
            if _IMAGE_URL.search(u2):             # product photo, not a deal link
                continue
            u2 = re.sub(r"[?#&].*$", "", u2).rstrip(").,;/")
            host = re.sub(r"^www\.", "", urlparse(u2).netloc.lower())
            shop = ""
            if host in _GENERIC_SHORT and not show_all and host not in _AWIN_HOSTS:
                continue                          # Amazon-only tab: open Awin links only
            if host in _GENERIC_SHORT:
                final = scache.get(u2)
                if final is None:                 # never tried: open it ONCE
                    try:
                        final = requests.get(u2, headers=_BROWSER_HEADERS, timeout=20,
                                             allow_redirects=True).url
                    except requests.RequestException:
                        continue                  # retried next run
                    fh = re.sub(r"^www\.", "", urlparse(final).netloc.lower())
                    if fh in _GENERIC_SHORT:      # challenge page, went nowhere
                        final = ""
                    scache[u2] = final
                if final:
                    if AMAZON_HOST_RE.search(final):
                        found_amz.append(final)   # joins the normal Amazon flow
                        continue
                    u2 = re.sub(r"[?#].*$", "", final).rstrip(").,;/")
                    host = re.sub(r"^www\.", "", urlparse(u2).netloc.lower())
                else:                             # unresolvable: badge from text
                    shop = _shop_label(re.sub(r"<[^>]+>", " ", h), from_text=True)
            path = u2.split("/", 3)[-1] if u2.count("/") >= 3 else ""
            if (not shop and len(path) < 4) or u2 in wt_seen:   # homepage/nav out
                continue
            wt_seen.add(u2)
            shop = shop or _shop_label(host)
            row = {"url": u2, "date": date, "shop": shop, "src": _CUR_SRC[0],
                   "name": link_name or "Produto " + shop, "coupon": extract_coupon_code(h)}
            if aw:
                row["aw"] = 1
            if shop == "Worten":
                row["wt"] = 1
            if show_all or _featured_row(row):
                wt_rows.append(row)
        return found_amz

    posts: list[tuple[datetime | None, list[str]]] = []
    raw_to_src: dict[str, str] = {}    # raw url -> who published it (channel / site)
    post_names: dict[str, str] = {}    # raw url -> product name written in the post
    src_names = tab_source_names()
    for channel in channels:
        _CUR_SRC[0] = "@" + channel
        for post in get_telegram_link_posts(channel, BUSY_TG_TABS.get(state_key, 1)):
            dt_iso = post["dt"].isoformat() if post["dt"] else ""
            # Tracked non-Amazon stores go to their own transversal tabs.
            store_scan_text(post["html"], dt_iso, _post_text_name(post["html"]))
            _wt_collect(post["html"], dt_iso, _post_text_name(post["html"]))
            extra_amz = _other_collect(post["html"], dt_iso, _post_text_name(post["html"]))
            urls = extract_amazon_urls(post["html"])
            urls += [u for u in extra_amz if u not in urls]
            if busy:
                for u, n in _line_deal_names(post["html"]).items():
                    post_names.setdefault(u, n.rsplit(" · ", 1)[0])
            if urls:
                posts.append((post["dt"], urls))
                for u in urls:
                    raw_to_src.setdefault(u, _CUR_SRC[0])
                cpn = extract_coupon_code(post["html"])   # code is in the post body
                if cpn:
                    for u in _coupon_targets(post["html"], cpn, urls):
                        raw_to_coupon.setdefault(u, cpn)

    dated = [dt for dt, _ in posts if dt]
    window_start = (max(dated) - timedelta(hours=AMAZON_BATCH_WINDOW_HOURS)) if dated else None

    # Ordered, de-duplicated raw URLs from the latest batch only.
    candidates: list[str] = []
    seen_raw = set()
    raw_to_date: dict[str, str] = {}  # raw url -> post publish date (ISO)
    for dt, urls in posts:
        if window_start is not None and (dt is None or dt < window_start):
            continue
        for raw in urls:
            if raw not in seen_raw:
                seen_raw.add(raw)
                candidates.append(raw)
                raw_to_date[raw] = dt.isoformat() if dt else ""
    # Web pages are always included (no batching concept there).
    for page in web_pages:
        _CUR_SRC[0] = _src_host(page)
        try:
            resp = requests.get(page, timeout=30, headers=_BROWSER_HEADERS)
            resp.raise_for_status()
            store_scan_text(resp.text)   # tracked stores -> their own tabs
            _wt_collect(resp.text)       # Worten -> kept in this tab, marked
            for raw in extract_amazon_urls(resp.text):
                raw_to_src.setdefault(raw, _CUR_SRC[0])
                if raw not in seen_raw:
                    seen_raw.add(raw)
                    candidates.append(raw)
                    raw_to_date[raw] = ""
        except requests.RequestException as e:
            log.error("Failed to fetch web page %s: %s", page, e)
    # Custom provider returns (url, date, coupon[, low]) tuples (chollo/dez/titas).
    raw_to_low: dict[str, bool] = {}
    raw_to_name: dict[str, str] = dict(post_names)   # name supplied by the source (for /dp/ASIN links)
    if items_fn:
        _CUR_TAB[0] = state_key
        _CUR_SRC[0] = src_names.get(state_key, "")
        try:
            for item in items_fn():
                raw, date, coupon = item[0], item[1], item[2]
                low = item[3] if len(item) > 3 else False
                iname = item[4] if len(item) > 4 else ""
                raw_to_src.setdefault(raw, _CUR_SRC[0])
                if raw not in seen_raw:
                    seen_raw.add(raw)
                    candidates.append(raw)
                    raw_to_date[raw] = date or ""
                    if coupon:
                        raw_to_coupon[raw] = coupon
                    if low:
                        raw_to_low[raw] = True
                    if iname:
                        raw_to_name[raw] = iname
        except Exception as e:
            log.error("items provider failed for %s: %s", state_key, e)
        _CUR_TAB[0] = None
    _CUR_SRC[0] = ""

    log.info("[%s] latest batch: %d unique raw Amazon URLs (%d with coupon code)",
             state_key, len(candidates), len(raw_to_coupon))

    now_iso = datetime.now(timezone.utc).isoformat()
    resolved_this_run = 0
    deferred = 0
    titles_this_run = 0
    links: list[dict] = []
    seen_ids = set()

    drops = {"notprod": 0, "opened": 0, "onsite": 0, "store": 0}
    for raw_url in candidates:
        # Use cached resolution if we've expanded this URL before.
        # Old-style misses (None) on short links are re-checked once: they may
        # lead to another store (routed below); new misses are stored as False.
        retry = (raw_url in cache and cache[raw_url] is None
                 and any(urlparse(raw_url).netloc.lower().endswith(h) for h in AMAZON_SHORT_HOSTS))
        if raw_url in cache and not retry:
            resolved = cache[raw_url]
        else:
            if resolved_this_run >= AMAZON_MAX_RESOLVE_PER_RUN:
                deferred += 1
                continue  # picked up on a later run
            resolved = resolve_amazon_link(raw_url, keep_other=True)
            resolved_this_run += 1
            cache[raw_url] = resolved if resolved is not None else False  # misses are cached too
        if not resolved:  # not a product link
            drops["notprod"] += 1
            continue
        if resolved.get("other"):   # short link that leads to another store
            _CUR_TAB[0] = state_key
            store_add(resolved["other"], resolved["url"], raw_to_date.get(raw_url, ""),
                      raw_to_coupon.get(raw_url, ""), raw_to_name.get(raw_url, ""))
            _CUR_TAB[0] = None
            drops["store"] += 1
            continue
        # Self-heal: a name that is just the ASIN counts as no name at all
        # (repairs cached entries poisoned by the old slug fallback too).
        if resolved.get("name", "") == resolved.get("asin"):
            resolved["name"] = f"Produto {resolved['asin']}"
        # Self-heal: strip the affiliate tag from resolutions cached before
        # links went clean.
        if "?" in (resolved.get("affiliate_url") or ""):
            resolved["affiliate_url"] = resolved["affiliate_url"].split("?", 1)[0]
        # Always the Spanish store: short links (and the US runner) often land
        # on amazon.com / another marketplace; cached resolutions are fixed too.
        if resolved.get("asin") and resolved.get("marketplace") != "amazon.es":
            es = f"https://www.amazon.es/dp/{resolved['asin']}"
            resolved.update(marketplace="amazon.es", id=f"{resolved['asin']}-amazon.es",
                            clean_url=es, affiliate_url=es)
        # Hidden-on-open, per publication (re-published with a newer date -> back).
        _cd = raw_to_date.get(raw_url) or seen.get(resolved["affiliate_url"]) or now_iso
        if _hidden(cleared, resolved["affiliate_url"], _cd):
            drops["opened"] += 1
            continue
        if exclude_asins and resolved["asin"] in exclude_asins:
            continue   # already on an earlier tab this run — keep tabs unique
        # Reference-source ban with a 12h window: the stamp keeps refreshing
        # while the product stays fresh on the reference source; once that
        # window passes, a source publishing it with a NEWER date brings it
        # back to the lists.
        # On the reference source RIGHT NOW (inside its window): hidden, no
        # exceptions — a source's fresher timestamp must not bring it back.
        if cupo_now and resolved["asin"] in cupo_now:
            drops["onsite"] += 1
            continue
        if banned is not None and resolved["asin"] in banned:
            src_date = raw_to_date.get(raw_url) or seen.get(resolved["affiliate_url"], "")
            if not _dt_after(src_date, _ban_until(banned[resolved["asin"]])):
                drops["onsite"] += 1
                continue                               # published while it was on the site
            banned.pop(resolved["asin"], None)         # re-published after the window -> back

        lid = resolved["id"]
        if lid in seen_ids:
            continue
        seen_ids.add(lid)

        name = resolved["name"]
        asin = resolved["asin"]
        # If the URL carried no slug, the name is "Produto <ASIN>". Prefer (1) a
        # real title we already cached, (2) the name the source gave us, (3) the
        # shared ASIN->name map (same deal seen on a named source), (4) a direct
        # Amazon fetch (off by default — Amazon blocks automated IPs).
        if name.startswith("Produto "):
            if names.get(lid):
                name = names[lid]
            elif raw_to_name.get(raw_url):
                name = raw_to_name[raw_url]
                names[lid] = name
            elif name_map and name_map.get(asin):
                name = name_map[asin]
            elif AMAZON_FETCH_TITLES and titles_this_run < AMAZON_MAX_TITLE_FETCH_PER_RUN:
                titles_this_run += 1
                fetched = fetch_amazon_title(resolved["clean_url"])
                if fetched:
                    names[lid] = fetched
                    name = fetched
        # Feed any real product name back into the shared map for other tabs.
        if name_map is not None and asin and name != asin and not name.startswith("Produto "):
            name_map.setdefault(asin, name)
        if all_asins is not None and asin:
            all_asins.add(asin)   # for the transversal all-time-low refresh
        # Coupon code: structured/Telegram-body first, else always scan the product
        # name itself (cupão/código/cupón/coupon + code) so no source is missed.
        # Stored as its own field -> the UI shows a click-to-copy chip.
        coupon = raw_to_coupon.get(raw_url, "") or extract_coupon_code(name)
        url = resolved["affiliate_url"]
        link_date = raw_to_date.get(raw_url, "")   # Telegram post date when available
        if not link_date:                          # web source: use first-seen date
            link_date = seen.get(url) or now_iso
            seen[url] = link_date
        link = {"name": name, "url": url, "date": link_date}
        if raw_to_src.get(raw_url):
            link["src"] = raw_to_src[raw_url]
        if coupon:
            link["coupon"] = coupon
        if raw_to_low.get(raw_url):
            link["low"] = True   # provider already says it's an all-time low
        links.append(link)

    # Worten / other-store rows join this tab's list (marked; no ASIN so Keepa
    # skips them) only on the tabs that follow other stores.
    if state_key not in OTHER_STORE_TABS:
        wt_rows = [r for r in wt_rows if _featured_row(r)]
    for r in wt_rows:
        if _hidden(cleared, r["url"], r["date"] or seen.get(r["url"]) or now_iso):
            continue
        if not r["date"]:                       # web source: first-seen date
            r["date"] = seen.get(r["url"]) or now_iso
            seen[r["url"]] = r["date"]
        # Worten deals are shown even when they are already on the reference
        # site (owner's choice) and marked with a red dot in the UI. Other
        # stores keep the windowed reference-source ban.
        is_wt = r.get("wt") or r.get("shop") == "Worten"
        if not is_wt:
            if cupo_now and r["url"] in cupo_now:
                continue
            if banned is not None and r["url"] in banned:
                if not _dt_after(r["date"], _ban_until(banned[r["url"]])):
                    continue
                banned.pop(r["url"], None)
        if not r.get("coupon"):
            r.pop("coupon", None)
        links.append(r)
    if wt_rows:
        log.info("[%s] +%d worten/other-store rows (channel posts)", state_key, len(wt_rows))

    # Non-Amazon rows the provider queued for this tab (badged by store).
    extra = [r for r in _EXTRA_ROWS.pop(state_key, [])
             if state_key in OTHER_STORE_TABS or _featured_row(r)]
    for r in extra:
        if not r.get("date"):                   # no source date: first-seen
            r["date"] = seen.get(r["url"]) or now_iso
            seen[r["url"]] = r["date"]
        if _hidden(cleared, r["url"], r["date"]) or any(l["url"] == r["url"] for l in links):
            continue
        if banned is not None and r["url"] in banned and r.get("shop") != "Worten":
            if not _dt_after(r.get("date", ""), _ban_until(banned[r["url"]])):
                continue
            banned.pop(r["url"], None)
        if not r.get("coupon"):
            r.pop("coupon", None)
        links.append(r)
    if extra:
        log.info("[%s] +%d non-amazon store rows", state_key, len(extra))

    # All-time-low (Keepa) BEFORE writing: price this tab's ASINs that aren't
    # fresh in the cache (shared per-run budget protects tokens), so the dot is
    # correct the moment the deal appears — no one-run delay.
    if low_cache is not None and KEEPA_API_KEY:
        cap = price_budget[0] if price_budget else KEEPA_MAX_PRICE_PER_RUN
        pot = price_budget[1] if price_budget and len(price_budget) > 1 else 0
        used = keepa_low_refresh([_asin_from_url(l["url"]) for l in links], low_cache, cap, pot)
        if price_budget:
            price_budget[0] -= used
        for l in links:
            e = low_cache.get(_asin_from_url(l["url"])) or {}
            if e.get("i"):
                l["img"] = e["i"]   # CDN filename; the browser builds the URL
            if e.get("kx"):
                l["kx"] = e["kx"]   # Keepa deal conditions (coupon, Prime, ...)
            if e.get("low"):
                l["low"] = True
                if e.get("min"):
                    l["minp"] = round(e["min"] / 100, 2)   # historical min in €
                    l["minlbl"] = e.get("lbl", "")          # which Keepa series
        # Drop books once Keepa has told us the category (root category in BOOK_CATS).
        if BOOK_CATS:
            links = [l for l in links
                     if (low_cache.get(_asin_from_url(l["url"])) or {}).get("cat") not in BOOK_CATS]
        # Curated tab: keep only all-time lows that are also in the top-N most
        # popular (Keepa sales rank <= top_rank). Needs the ASIN to be priced.
        # Price-less catalogue tabs: keep only all-time lows (no rank needed).
        if state_key == COUPON_KEY:
            links = [l for l in links
                     if ((low_cache.get(_asin_from_url(l["url"])) or {}).get("kx") or {}).get("cp")]
        if top_rank or state_key in LOW_ONLY_TABS:
            kept = []
            for l in links:
                e = (low_cache or {}).get(_asin_from_url(l["url"])) or {}
                rk = e.get("rank")
                if (e.get("low") and (not top_rank or (isinstance(rk, int) and 0 < rk <= top_rank))) or _featured_row(l):
                    kept.append(l)   # featured stores have no Keepa data: kept as on every tab
            links = kept

    # Last resort: fill any still-nameless link from Keepa (paid). Each ASIN is
    # queried at most once ever (tracked in keepa_tried) and capped per run, so
    # tokens are never blown. Found titles go into the shared map (free reuse).
    bare = [l for l in links if l["name"].startswith("Produto ")]
    if bare and KEEPA_API_KEY:
        tried = keepa_tried if keepa_tried is not None else set()
        need = sorted({_asin_from_url(l["url"]) for l in bare} - set(name_map or {}) - tried)
        need = need[:KEEPA_MAX_TITLES_PER_LIST]   # cap new lookups per run
        if need:
            titles, queried = keepa_titles(need)
            tried |= queried                      # never re-query (found or not)
            for a, t in titles.items():
                if name_map is not None:
                    name_map[a] = t
        for l in bare:
            t = (name_map or {}).get(_asin_from_url(l["url"]))
            if t:
                l["name"] = t

    # Keep the caches from growing forever: drop entries no longer shown.
    names = {lid: n for lid, n in names.items() if lid in seen_ids}
    cur_urls = {l["url"] for l in links}
    seen = {u: d for u, d in seen.items() if u in cur_urls}

    # Every tab: newest first by the real publication time (parsed, so mixed
    # timestamp formats like "Z" / "+00:00" / ".000Z" still order correctly).
    _epoch = datetime.min.replace(tzinfo=timezone.utc)
    links.sort(key=lambda l: _parse_dt(l.get("date")) or _epoch, reverse=True)

    if len(scache) > 3000:
        scache = dict(list(scache.items())[-3000:])
    data = {"updated": now_iso, "links": links, "cache": cache, "names": names,
            "seen": seen, "scache": scache}
    r2_put_amazon_links(data, state_key)
    log.info("[%s] complete: %d links, resolved %d new, deferred %d, titles %d",
             state_key, len(links), resolved_this_run, deferred, titles_this_run)
    log.info("[%s] dropped: %d not a product, %d already opened, %d already on the site (%d short links -> other store)",
             state_key, drops["notprod"], drops["opened"], drops["onsite"], drops["store"])
    return data


def r2_upload_amazon_html():
    """Upload the Amazon dashboard page to R2."""
    html_content = generate_amazon_html()
    if not CF_API_TOKEN:
        with open(Path(__file__).parent / "amazon.html", "w", encoding="utf-8") as f:
            f.write(html_content)
        return
    key = "index.html"  # root of the dedicated amazon worker/bucket
    url = f"{AMAZON_API_BASE}/objects/{quote(key, safe='')}"
    headers = {**r2_headers(), "Content-Type": "text/html; charset=utf-8"}
    try:
        resp = requests.put(url, headers=headers, data=html_content.encode("utf-8"), timeout=30)
        if resp.status_code == 200:
            log.info("Uploaded index.html to amazon bucket")
        else:
            log.warning("Failed to upload amazon.html: %s", resp.text[:200])
    except Exception as e:
        log.warning("Failed to upload amazon.html: %s", e)


def generate_amazon_html() -> str:
    """Tabbed dashboard, one live tab per source, with a universal search bar.
    Same clickable row format; tap a row to open the affiliate link (and hide it)."""
    return """<!DOCTYPE html>
<html lang="pt">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Links Amazon</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'><text y='.9em' font-size='90'>\U0001F6D2</text></svg>">
<style>
  :root { --bg:#121212; --row:#1a1a1a; --row-hover:#222; --border:#2a2a2a;
    --text:#ededed; --muted:#8a9099; --brand:#ff9900; --red:#ef4444; --green:#25d366; }
  * { margin:0; padding:0; box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body { font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
    background:var(--bg); color:var(--text); }
  header { position:sticky; top:0; z-index:5; background:var(--bg);
    border-bottom:1px solid var(--border); padding:10px 14px; }
  .top { display:flex; align-items:center; gap:8px; }
  header h1 { font-size:16px; font-weight:700; }
  header .meta { color:var(--muted); font-size:12px; margin-left:auto; }
  .clear-btn { background:transparent; border:1px solid var(--border); color:var(--muted);
    font-size:12px; padding:5px 10px; border-radius:8px; cursor:pointer; }
  .clear-btn:hover { border-color:var(--red); color:var(--red); }
  .sort-btn { background:transparent; border:1px solid var(--border); color:var(--muted);
    font-size:12px; padding:5px 10px; border-radius:8px; cursor:pointer; margin-right:6px; }
  .sort-btn:hover { border-color:var(--brand); color:var(--brand); }
  .sort-btn.active { border-color:var(--brand); color:var(--brand); font-weight:700; }
  /* Two rows of tabs so the menu never stretches the window; scrolls
     sideways inside itself only if even two rows don't fit. */
  .tabs { display:flex; flex-direction:column; gap:6px; margin-top:10px; overflow-x:auto;
    max-width:100%; min-width:0; scrollbar-width:none; }
  .tabs::-webkit-scrollbar { display:none; }
  .tabrow { display:flex; gap:6px; }
  header { max-width:100vw; overflow:hidden; }
  .tab { background:var(--row); border:1px solid var(--border); color:var(--text);
    padding:7px 12px; border-radius:999px; cursor:pointer; font-size:13px; white-space:nowrap; }
  .tab.active { background:var(--brand); border-color:var(--brand); color:#1a1a1a; font-weight:700; }
  .tab.has-new::after { content:""; display:inline-block; width:8px; height:8px;
    border-radius:50%; background:var(--green); margin-left:6px; vertical-align:middle; }
  .search { width:100%; margin-top:10px; padding:9px 12px; border-radius:8px;
    border:1px solid var(--border); background:var(--row); color:var(--text); font-size:14px; }
  ul { list-style:none; max-width:760px; margin:0 auto; }
  li a { display:flex; align-items:center; gap:10px; padding:11px 16px;
    border-bottom:1px solid var(--border); color:var(--text); text-decoration:none;
    background:var(--row); font-size:14px; line-height:1.3; }
  li a:active, li a:hover { background:var(--row-hover); }
  li .name { flex:1 1 0; min-width:45%; word-break:break-word; }
  /* Badges wrap among themselves (right-aligned) instead of squeezing the name. */
  li .tags { display:flex; flex-wrap:wrap; justify-content:flex-end; align-items:center;
             row-gap:4px; flex:0 1 auto; max-width:50%; }
  li .tags > * { margin-top:0; }
  @media (max-width: 640px) {
    li a { flex-wrap:wrap; }
    li .name { flex:1 1 calc(100% - 60px); min-width:0; }
    li .tags { max-width:none; flex:1 1 0; min-width:0; justify-content:flex-start; padding-left:48px; }
  }
  li .tag { color:var(--muted); font-size:11px; flex-shrink:0; white-space:nowrap; }
  li .tag.disc { color:var(--brand); font-weight:700; }
  li .tag.kx { margin-left:6px; border:1px solid var(--border); border-radius:6px; padding:1px 6px; }
  li .tag.kx.cp { border-color:#16a34a; color:#22c55e; font-weight:700; }
  li .tag.kx.prime { border-color:#1d9bf0; color:#38bdf8; font-weight:700; }
  li .tag.kx.sn { opacity:.7; }
  li .tag.kx.hot { border-color:#ea580c; color:#fb923c; font-weight:700; }
  /* Coupon code: the only SOLID chip in the row, so it never blends in with
     the outlined tags (orange sales tags, store badges). */
  li .cpn { flex-shrink:0; margin-left:8px; border:1px solid #db2777; color:#fff;
    background:#db2777; border-radius:6px; padding:2px 9px; font-size:12px; font-weight:800;
    cursor:pointer; white-space:nowrap; font-family:inherit; line-height:1.6; letter-spacing:.3px;
    box-shadow:0 0 8px rgba(219,39,119,.55); }
  li .cpn:hover { background:#be185d; border-color:#be185d; }
  li .cpn.ok { border-color:var(--green); background:var(--green); color:#04130a; box-shadow:none; }
  li .tag.srctab { border:1px solid var(--border); border-radius:6px; padding:1px 7px;
    margin-left:8px; color:var(--muted); font-weight:600; }
  li .thumb { width:38px; height:38px; object-fit:contain; flex-shrink:0;
    margin-right:10px; border-radius:6px; background:#fff; }
  /* Grouped/compact mode (Bom): store header rows + tighter items */
  /* Telegram round-up post (3+ products): hairline with its date/time on top. */
  li.post-sep { display:flex; align-items:center; gap:8px; padding:6px 14px 2px;
    color:var(--muted); font-size:10px; letter-spacing:.3px; }
  li.post-sep::after { content:""; flex:1; height:1px; background:var(--muted); opacity:.45; }
  li.post-end { height:0; border-top:1px solid var(--muted); opacity:.45; margin:0 14px; }
  li.upbar { display:flex; align-items:center; gap:10px; padding:10px 14px; border-bottom:1px solid var(--border); }
  .up-btn { cursor:pointer; border:1px solid var(--brand); color:var(--brand); border-radius:6px; padding:4px 10px; font-size:13px; font-weight:700; }
  .up-btn:hover { background:var(--brand); color:#000; }
  .up-info { color:var(--muted); font-size:12px; }
  li.grp { display:flex; justify-content:space-between; align-items:baseline;
    padding:12px 16px 3px; font-size:11px; text-transform:uppercase;
    letter-spacing:.5px; color:var(--brand); font-weight:800; }
  li.grp .grp-n { color:var(--muted); font-weight:600; text-transform:none; letter-spacing:0; }
  li .stref { color:var(--brand); font-weight:700; margin-right:7px; }
  li .stref::after { content:"·"; color:var(--muted); margin-left:7px; font-weight:400; }
  /* Worten rows: red edge + badge, clearly distinct from Amazon rows */
  li a.wt { box-shadow: inset 3px 0 0 #e11d2e; }
  li .tag.wtag { border:1px solid #e11d2e; color:#ff5a68; border-radius:6px;
    padding:1px 7px; margin-left:8px; font-weight:700; }
  /* Compact rows are two lines: title on top, meta (coupon · validity ·
     publish date) below — so the date is never squeezed off-screen. */
  ul.compact li a { padding:7px 16px; font-size:13px; flex-wrap:wrap; row-gap:3px; }
  ul.compact .name { flex:1 1 100%; overflow:hidden; display:-webkit-box;
    -webkit-line-clamp:2; -webkit-box-orient:vertical; }
  ul.compact .cpn { margin-left:0; }
  ul.compact .tags { max-width:none; justify-content:flex-start; }
  ul.compact .arrow { display:none; }
  li .arrow { color:var(--brand); font-size:13px; font-weight:700; flex-shrink:0; }
  .low-dot { display:inline-block; width:9px; height:9px; border-radius:50%;
    background:#f5b50a; margin-right:7px; vertical-align:middle; flex-shrink:0;
    box-shadow:0 0 6px rgba(245,181,10,.7); }
  .wt-dot { display:inline-block; width:9px; height:9px; border-radius:50%;
    background:#e11d2e; margin-right:7px; vertical-align:middle; flex-shrink:0;
    box-shadow:0 0 6px rgba(225,29,46,.7); }
  .wt-dot.sd-bg  { background:#eab308; box-shadow:0 0 6px rgba(234,179,8,.7); }
  .wt-dot.sd-ali { background:#f97316; box-shadow:0 0 6px rgba(249,115,22,.7); }
  .wt-dot.sd-pcc { background:#3b82f6; box-shadow:0 0 6px rgba(59,130,246,.7); }
  .wt-dot.sd-prz { background:#a855f7; box-shadow:0 0 6px rgba(168,85,247,.7); }
  .wt-dot.sd-aw  { background:#14b8a6; box-shadow:0 0 6px rgba(20,184,166,.7); }
  li a.visited { background:rgba(37,211,102,0.10); }
  li a.visited .name { color:var(--green); }
  li a.visited .arrow { color:var(--green); }
  .more { display:block; width:100%; max-width:760px; margin:14px auto; padding:12px;
    background:var(--row); border:1px solid var(--border); color:var(--text);
    border-radius:10px; font-size:14px; cursor:pointer; }
  .empty { text-align:center; color:var(--muted); padding:50px 20px; font-size:14px; }
  .theme-btn { background:transparent; border:1px solid var(--border); color:var(--muted);
    font:700 12px ui-monospace,Menlo,Consolas,monospace; padding:5px 9px; border-radius:8px;
    cursor:pointer; margin-left:6px; }
  .theme-btn:hover { border-color:var(--brand); color:var(--brand); }
  /* ===== DOS view: same data, one merged list, phosphor-green terminal look ===== */
  body.dos { --bg:#000; --row:#000; --row-hover:#031; --border:#0a5a1e; --text:#00ff41;
    --muted:#00a82b; --brand:#00ff41; --green:#00ff41; --red:#00ff41;
    font-family:"Courier New",ui-monospace,Menlo,Consolas,monospace; }
  body.dos::after { content:""; position:fixed; inset:0; pointer-events:none; z-index:9;
    background:repeating-linear-gradient(0deg,rgba(0,0,0,.22) 0 1px,transparent 1px 3px); }
  body.dos * { border-radius:0 !important; font-family:inherit; }
  body.dos #tabs, body.dos #clearBtn, body.dos #sortBtn { display:none !important; }
  body.dos header { border-bottom:1px dashed var(--border); }
  body.dos header h1 { font-size:0; }
  body.dos header h1::before { content:"C:\\\\DEALS>"; font-size:14px; letter-spacing:1px; }
  body.dos header h1::after { content:"_"; font-size:14px; animation:dosblink 1s steps(1) infinite; }
  @keyframes dosblink { 50% { opacity:0; } }
  body.dos .search { background:#000; border:1px dashed var(--border); color:var(--text); }
  body.dos .search::placeholder { color:var(--muted); }
  body.dos li a { background:#000; border-bottom:1px dashed #063d14; font-size:13px; padding:8px 12px; }
  body.dos li a:hover { background:#00ff41 !important; }
  body.dos li a:hover, body.dos li a:hover * { color:#000 !important; border-color:#000 !important; }
  body.dos header { z-index:20; }
  /* Thumbs stay untouched by the theme: real colours, no border, and above
     the scanline overlay so the CRT effect never covers them. */
  body.dos li .thumb { width:60px; height:60px; background:#fff;
    position:relative; z-index:10; margin-right:12px; }
  body.dos li .xn { color:var(--text); font-weight:700; margin-right:6px; }
  body.dos li a.wt { box-shadow:inset 3px 0 0 #00ff41; }
  body.dos li .tag.wtag { border-color:var(--border); color:var(--text); }
  body.dos li .cpn { background:#00ff41; border-color:#00ff41; color:#000; box-shadow:none; }
  body.dos .low-dot { background:#00ff41; box-shadow:none; }
  body.dos .theme-btn { border-color:var(--text); color:var(--text); }
</style>
</head>
<body>
<header>
  <div class="top">
    <h1>\U0001F6D2 Links Amazon</h1>
    <span class="meta" id="meta"></span>
    <button class="clear-btn" id="clearBtn" title="Limpar esta lista">Limpar tudo</button>
    <button class="theme-btn" id="themeBtn" title="Mudar tipo de lista">&gt;_</button>
  </div>
  <div class="tabs" id="tabs"></div>
  <input class="search" id="search" placeholder="Pesquisar em todas as tabs...">
</header>
<ul id="list"></ul>
<button class="more" id="moreBtn" style="display:none">Mostrar mais</button>
<script>
const TABS = [
  { id:"tg",   label:"Telegram",     src:"/data/amazon_links.json", kind:"tg", others:true },
  { id:"desc", label:"Descontos",    src:"/data/descontos.json",    kind:"tg", others:true },
  { id:"deluxe", label:"Deluxe",     src:"/data/deluxe.json",       kind:"tg" },
  { id:"chollo", label:"Chollo",     src:"/data/chollo.json",       kind:"tg" },
  { id:"dez",    label:"DEZ",        src:"/data/dez.json",          kind:"tg", others:true },
  { id:"nas",    label:"NAS",        src:"/data/nas.json",          kind:"tg", others:true },
  { id:"mi",     label:"Mi",         src:"/data/mi.json",           kind:"tg" },
  { id:"cholloes", label:"cholloes", src:"/data/cholloes.json",     kind:"tg" },
  { id:"camel",  label:"Camel",      src:"/data/camel.json",        kind:"tg" },
  { id:"titas",  label:"TITAS",      src:"/data/titas.json",        kind:"tg" },
  { id:"terapia", label:"Terapia",   src:"/data/terapia.json",      kind:"tg" },
  { id:"dib",    label:"Dib",        src:"/data/dib.json",          kind:"tg", others:true },
  { id:"pg",     label:"PG",         src:"/data/pg.json",           kind:"tg" },
  { id:"g4",     label:"4G",         src:"/data/g4.json",           kind:"tg" },
  { id:"jp",     label:"JP",         src:"/data/jp.json",           kind:"tg" },
  { id:"xaxu",   label:"xaxu",       src:"/data/xaxu.json",         kind:"tg" },
  { id:"super",  label:"Super",      src:"/data/super.json",        kind:"tg" },
  { id:"erdc",   label:"ERdC",       src:"/data/erdc.json",         kind:"tg" },
  { id:"caza",   label:"Caza",       src:"/data/caza.json",         kind:"tg" },
  { id:"china",  label:"China",      src:"/data/china.json",        kind:"tg" },
  { id:"cdc",    label:"CdC",        src:"/data/cdc.json",          kind:"tg" },
  { id:"ee",     label:"EE",         src:"/data/ee.json",           kind:"tg" },
  { id:"bp",     label:"BP",         src:"/data/bp.json",           kind:"tg" },
  { id:"dn",     label:"DN",         src:"/data/dn.json",           kind:"tg" },
  { id:"sa",     label:"SA",         src:"/data/sa.json",           kind:"tg" },
  { id:"cupoes", label:"Cupões",     src:"/data/cupoes.json",       kind:"tg" },
  { id:"f1",     label:"Blog",       src:"/data/f1.json",           kind:"tg" },
  { id:"f2",     label:"Nolo",       src:"/data/f2.json",           kind:"tg" },
  { id:"f3",     label:"Tus",        src:"/data/f3.json",           kind:"tg" },
  { id:"f4",     label:"ProRev",     src:"/data/f4.json",           kind:"tg" },
  { id:"f5",     label:"Compra",     src:"/data/f5.json",           kind:"tg" },
  { id:"f6",     label:"El",         src:"/data/f6.json",           kind:"tg" },
  { id:"f7",     label:"CB",         src:"/data/f7.json",           kind:"tg" },
  { id:"f8",     label:"MP",         src:"/data/f8.json",           kind:"tg" },
  { id:"f9",     label:"CG",         src:"/data/f9.json",           kind:"tg" },
  { id:"bc",     label:"BC",         src:"/data/bc.json",           kind:"tg" },
  { id:"ck",     label:"SC",         src:"/data/ck.json",           kind:"tg" },
  { id:"bom",    label:"Bom",        src:"/data/bom.json",          kind:"tg", group:true },
  { id:"amzl",   label:"Lista Amazon", src:"/data/amzlist.json",    kind:"tg", group:true, upload:true, nomerge:true },
  { id:"alix",   label:"AliExpress", src:"/data/aliexpress.json",   kind:"tg" },
  { id:"pcc",    label:"PCComponentes", src:"/data/pccomponentes.json", kind:"tg" },
  { id:"worten", label:"Worten",     src:"/data/worten.json",       kind:"tg" },
];
const PAGE = 200;
let current = TABS[0];
let shown = PAGE;
let query = "";
let sortByDate = localStorage.getItem("amzSortTg") === "1";  // Telegram: sort by date
const cache = {};   // id -> normalized [{name,url,extra,disc}]
const NEW = {};     // id -> has unseen links (green dot)
// DOS view: same data, no tabs — ONE merged list, most-shared product first.
let dosMode = false;
try { dosMode = localStorage.getItem("amzTheme") === "dos"; } catch(e) {}
function applyTheme(){
  document.body.classList.toggle("dos", dosMode);
  document.getElementById("search").placeholder = dosMode ? "C:\\\\> procurar_" : "Pesquisar em todas as tabs...";
  document.title = dosMode ? "C:\\\\>" : "Links Amazon";
}
let serverHidden = new Map();   // url -> date of the row when hidden (all devices)
// Hidden only while the row's publication date is not newer than the stamp:
// a re-publish by the source (newer date) brings the deal back.
function isHidden(l){ const d = serverHidden.get(l.url); if (d === undefined) return false; if (!l.date || !d) return true; return l.date <= d; }

function esc(s){ return (s||"").replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function lsGet(k){ try { return new Set(JSON.parse(localStorage.getItem(k)||"[]")); } catch(e){ return new Set(); } }
function lsAdd(k, urls){ const s=lsGet(k); urls.forEach(u=>s.add(u)); localStorage.setItem(k, JSON.stringify([...s])); }
// Static tabs: opened links stay but turn green (shared key).
function visitedSet(){ return lsGet("amzOpened"); }
function markVisited(url){ lsAdd("amzOpened", [url]); }
// Hidden links, per tab (Telegram-style hide + "Limpar tudo" on any tab).
function hiddenSet(id){ return lsGet("amzHidden_"+id); }
// Links already seen on a tab (used to decide the green "new" dot), per tab.
function knownSet(id){ return lsGet("amzKnown_"+id); }
function fmtDate(iso){ if(!iso) return ""; const d=new Date(iso); if(isNaN(d)) return ""; const p=n=>String(n).padStart(2,"0"); return p(d.getDate())+"/"+p(d.getMonth()+1)+" "+p(d.getHours())+":"+p(d.getMinutes()); }

function normalize(tab, raw){
  if (tab.kind === "tg") {
    const once = new Set();   // uploaded lists: an ASIN only once (first = Top 100 / best category)
    return (raw.links||[]).filter(l => !tab.upload || (!once.has(l.url) && once.add(l.url))).map(l => ({ name:l.name, url:l.url, date:l.date||"", extra:tab.upload ? "" : fmtDate(l.date), t100:l.t100||0, disc:false, low:!!l.low, minp:l.minp, minlbl:l.minlbl, coupon:l.coupon||"", img:l.img||"", store:l.store||"", val:l.val||"", net:l.net||"", x:l.x||1, wt:!!l.wt, aw:!!l.aw, shop:l.shop||"", kx:l.kx||null, src:l.src||"" }));
  }
  return (raw||[]).map(l => ({
    name:l.name, url:l.url,
    extra: (l.disc ? ("-"+l.disc+"%") : (l.mkt||"")),
    disc: !!l.disc, low:!!l.low,
  }));
}
function urlsOf(id){ return (cache[id]||[]).map(l => l.url); }

// Feed versions come from /api/stamp (R2 etags). "?v=<etag>" makes each
// version cacheable by the browser, so a reload or a tab switch re-uses it.
const seen = {};        // "data/x.json" -> etag of the copy in `cache`
let lastStamp = {};     // last /api/stamp answer
function keyOf(src){ return src.slice(1); }   // "/data/x.json" -> "data/x.json"
async function fetchTab(tab, etag){
  try {
    const r = await fetch(tab.src + (etag ? "?v=" + encodeURIComponent(etag) : "?t=" + Date.now()));
    if (r.ok) {
      const j = await r.json();
      if (j && j.title) listInfo[tab.id] = j.title + (j.updated ? " · carregada " + new Date(j.updated).toLocaleString("pt-PT", {day:"2-digit", month:"2-digit", hour:"2-digit", minute:"2-digit"}) : "");
      cache[tab.id] = normalize(tab, j);
      if (etag) seen[keyOf(tab.src)] = etag;
    }
  } catch(e) { cache[tab.id] = cache[tab.id] || []; }
}

// Server-side hidden URLs (links opened/cleared on any device). Reuses the same
// list the scraper already excludes, so hidden deals never come back.
async function loadHidden(etag){
  try {
    const r = await fetch("/data/cleared.json" + (etag ? "?v=" + encodeURIComponent(etag) : "?t=" + Date.now()));
    if (r.ok) {
      const j = await r.json();
      if (etag) seen["data/cleared.json"] = etag;
      serverHidden = Array.isArray(j) ? new Map(j.map(u => [u, ""])) : new Map(Object.entries(j || {}));
      // Re-assert hides made on this device that the server does not carry.
      const lost = [];
      for (const [u, rec] of Object.entries(recentHides())) {
        const sd = serverHidden.get(u);
        if (sd === undefined || (rec.d && sd < rec.d)) { serverHidden.set(u, rec.d); lost.push({ url:u, date:rec.d }); }
      }
      if (lost.length) { hideQueue.push(...lost); pumpHides(); }
    }
  } catch(e) {}
}
// Hides go through ONE serialized queue: parallel requests were racing on the
// server's read-modify-write and the last writer could drop another click's
// hide (the deal then came back on the next refresh). Recent hides are also
// remembered locally and re-asserted if the server ever lacks them.
let hideQueue = [], hideBusy = false;
// Browser "back" brings back the last deal hidden by opening it: every hide
// adds a history entry; going back pops it and restores the previous stamp.
function undoStack(){ try { return JSON.parse(sessionStorage.getItem("amzUndo")||"[]"); } catch(e){ return []; } }
function pushUndo(url, prev){
  try { const st = undoStack(); st.push({ url, prev: prev === undefined ? null : prev });
    sessionStorage.setItem("amzUndo", JSON.stringify(st.slice(-50))); } catch(e) {}
  try { history.pushState({ amzUndo: 1 }, ""); } catch(e) {}
}
// Cmd/Ctrl+Z does the same (goes back one entry -> popstate below).
document.addEventListener("keydown", e => {
  if (!(e.metaKey || e.ctrlKey) || e.shiftKey || (e.key || "").toLowerCase() !== "z") return;
  if (e.target.closest && e.target.closest("input, textarea, [contenteditable]")) return;
  if (!undoStack().length) return;
  e.preventDefault();
  history.back();
});
window.addEventListener("popstate", () => {
  const st = undoStack(), it = st.pop();
  if (!it) return;
  try { sessionStorage.setItem("amzUndo", JSON.stringify(st)); } catch(e) {}
  if (it.prev === null) serverHidden.delete(it.url); else serverHidden.set(it.url, it.prev);
  try { const r = recentHides(); delete r[it.url]; localStorage.setItem("amzRecentHides", JSON.stringify(r)); } catch(e) {}
  hideQueue.push({ url: it.url, date: it.prev || "", undo: 1 });   // same queue: runs after the hide
  pumpHides();
  render();
});
function recentHides(){ try { return JSON.parse(localStorage.getItem("amzRecentHides")||"{}"); } catch(e){ return {}; } }
function rememberHides(items){
  try {
    const r = recentHides(), now = Date.now();
    for (const it of items) r[it.url] = { d: it.date || new Date().toISOString(), t: now };
    for (const u of Object.keys(r)) if (now - (r[u].t||0) > 48*3600*1000) delete r[u];
    localStorage.setItem("amzRecentHides", JSON.stringify(r));
  } catch(e) {}
}
function hideOnServer(items){
  rememberHides(items);
  hideQueue.push(...items);
  pumpHides();
}
async function pumpHides(){
  if (hideBusy || !hideQueue.length) return;
  hideBusy = true;
  const batch = hideQueue.splice(0, hideQueue.length);
  try {
    const r = await fetch("/api/hide", { method:"POST", credentials:"same-origin",
      headers:{ "Content-Type":"application/json" }, body: JSON.stringify({ items: batch }) });
    if (!r.ok) hideQueue.unshift(...batch);
  } catch(e) { hideQueue.unshift(...batch); }
  hideBusy = false;
  if (hideQueue.length) setTimeout(pumpHides, 500);
}

async function loadTab(tab){
  // Freshness comes from poll(); a tab switch only downloads a feed the page
  // has never loaded (normally none — the first poll loads every feed).
  if (!cache[tab.id]) await fetchTab(tab, lastStamp[keyOf(tab.src)]);
  // Viewing a tab marks its links as seen -> clears its green dot.
  lsAdd("amzKnown_"+tab.id, urlsOf(tab.id));
  NEW[tab.id] = false;
  render(); applyDots();
}

// DOS view is Amazon-only: other stores (AliExpress, PCComponentes, Worten,
// coupon offers, ...) stay in the normal tabbed view.
function asinOf(u){ const m = /:\/\/www\.amazon\.[^/]+\/(?:.*\/)?dp\/([A-Z0-9]{10})/.exec(u || ""); return m ? m[1] : ""; }
// Real-time ordering: parse dates (mixed formats) — newest first everywhere.
function dateMs(l){ const t = Date.parse(l.date || ""); return isNaN(t) ? 0 : t; }
const byNewest = (a, b) => dateMs(b) - dateMs(a);
// Featured stores (shown on every tab): one dot colour each; Awin = any other store via Awin.
const SHOP_DOTS = { "Worten":"sd-wt", "AliExpress":"sd-ali", "PCComponentes":"sd-pcc", "Prozis":"sd-prz", "Banggood":"sd-bg" };
function shopDot(l){
  if (l.wt || l.shop === "Worten") return "sd-wt";
  return SHOP_DOTS[l.shop] || (l.aw ? "sd-aw" : "");
}
function isAmazon(l){ return l.url.indexOf("://www.amazon.") > 0 && l.url.indexOf("/dp/") > 0; }
function visibleItems(){
  if (dosMode && !query) {   // one merged list: most-shared first, then newest
    const best = new Map();
    for (const t of TABS) {
      if (t.nomerge) continue;   // reference lists (Amazon bestsellers) stay in their own tab
      const th = hiddenSet(t.id);
      for (const l of (cache[t.id]||[])) {
        if (!t.others && !isAmazon(l) && !shopDot(l)) continue;   // other stores: featured ones everywhere, the rest only from the tabs that follow them
        if (t.kind === "tg" ? isHidden(l) : th.has(l.url)) continue;
        const p = best.get(l.url);
        if (!p) { best.set(l.url, Object.assign({}, l, { coupons: l.coupon ? [l.coupon] : [] })); continue; }
        // Same product in several tabs: one row that gathers what each copy knows
        // (every distinct coupon code, photo, all-time low, Keepa tags, newest date).
        if (l.coupon && !p.coupons.includes(l.coupon)) p.coupons.push(l.coupon);
        if ((l.x||1) > (p.x||1)) p.x = l.x;
        if (!p.img && l.img) p.img = l.img;
        if (!p.low && l.low) { p.low = true; p.minp = l.minp; p.minlbl = l.minlbl; }
        if (!p.kx && l.kx) p.kx = l.kx;
        if (l.src && (p.src||"").split(", ").indexOf(l.src) < 0) p.src = p.src ? p.src+", "+l.src : l.src;
        if (dateMs(l) > dateMs(p)) { p.date = l.date; p.extra = l.extra; }
      }
    }
    return [...best.values()].sort((a, b) => ((b.x||1) - (a.x||1)) || byNewest(a, b));
  }
  if (query) {   // transversal search: matches from EVERY tab, tagged with origin
    const q = query.toLowerCase(), seenUrl = new Set(), out = [];
    for (const t of TABS) {
      const th = hiddenSet(t.id);
      for (const l of (cache[t.id]||[])) {
        if ((t.kind === "tg" ? isHidden(l) : th.has(l.url)) || seenUrl.has(l.url)) continue;
        if (!(l.name||"").toLowerCase().includes(q)) continue;
        seenUrl.add(l.url);
        out.push(Object.assign({}, l, { srcTab: t.label }));
      }
    }
    return out.sort(byNewest);
  }
  const h = hiddenSet(current.id);
  let items = (cache[current.id]||[]).filter(l => current.kind === "tg" ? !isHidden(l) : !h.has(l.url));
  return items.slice().sort(byNewest);
}

function updateSortBtn(){}   // everything is newest-first now; no toggle

function render(){
  updateSortBtn();
  const items = visibleItems();
  document.getElementById("meta").textContent = items.length + " links";
  const box = document.getElementById("list");
  const upBar = (current.upload && !query && !dosMode) ? '<li class="upbar"><label class="up-btn">📄 Carregar lista (.xlsx)'+
    '<input type="file" accept=".xlsx,.xls" onchange="uploadAmzList(this)" hidden></label>'+
    '<span class="up-info" id="upInfo">'+esc(listInfo[current.id] || "")+'</span></li>' : '';
  if (!items.length) { box.innerHTML = upBar + '<div class="empty">Sem links.</div>';
    document.getElementById("moreBtn").style.display="none"; return; }
  const visited = visitedSet();
  const useGreen = current.kind !== "tg";
  // Grouped mode (e.g. Bom): compact rows bucketed by store — stores ordered
  // by their newest offer, coupons first inside each store.
  const grouping = !!current.group && !query && !dosMode;
  box.classList.toggle("compact", grouping && !current.upload);   // uploaded list: same rows as the deal tabs
  let ordered = items, counts = {};
  if (grouping) {
    const newest = {};
    items.forEach(l => { const s = l.store || "Outras";
      if (!(s in newest)) newest[s] = l.date || "";
      counts[s] = counts[s] || {n:0, c:0}; counts[s].n++; if (l.coupon) counts[s].c++; });
    ordered = items.slice().sort((a, b) => {
      const sa = a.store || "Outras", sb = b.store || "Outras";
      if (sa !== sb) return (newest[sb]||"").localeCompare(newest[sa]||"") || sa.localeCompare(sb);
      const d = (b.coupon?1:0) - (a.coupon?1:0);
      return d || byNewest(a, b);
    });
  }
  const slice = ordered.slice(0, shown);
  let lastStore = null;
  // Rows from one Telegram post with 3+ products (a round-up list) share the
  // channel and the post time: mark where each list starts and ends.
  const postKey = l => (!grouping && !query && !dosMode && (l.src||"").charAt(0) === "@" && l.date)
    ? l.src.split(", ")[0] + "|" + l.date : "";
  const postN = {};
  slice.forEach(l => { const k = postKey(l); if (k) postN[k] = (postN[k]||0) + 1; });
  const isList = l => { const k = postKey(l); return k && postN[k] >= 3 ? k : ""; };
  const fmtPost = iso => { const d = new Date(iso); const z = n => String(n).padStart(2, "0");
    return isNaN(d) ? "" : z(d.getDate())+"/"+z(d.getMonth()+1)+" "+z(d.getHours())+":"+z(d.getMinutes()); };
  box.innerHTML = upBar + slice.map((l, i) => {
    const dotTitle = l.low ? ('Mínimo de sempre'+(l.minp?': '+l.minp+'€':'')+(l.minlbl?' ('+l.minlbl+')':'')) : '';
    const dot = (l.low ? '<span class="low-dot" title="'+esc(dotTitle)+'"></span>' : '') +
      (shopDot(l) ? '<span class="wt-dot '+shopDot(l)+'" title="'+esc(l.shop || 'Worten')+(l.aw ? ' (Awin)' : '')+'"></span>' : '');
    // All-time-low rows show the historical min price AND the publish time.
    const tag = ((l.low && l.minp)
      ? '<span class="tag disc" title="'+esc(dotTitle)+'">mín '+l.minp+'€</span>' : '') +
      (l.extra ? '<span class="tag'+(l.disc?' disc':'')+'" title="Data de publicação">'+
          (l.store?'pub. ':'')+esc(l.extra)+'</span>' : '');
    // Keepa deal conditions: clip coupon, Prime-only deal, flash deal, S&S coupon.
    const kv = v => v > 0 ? '-'+(v/100).toFixed(2).replace(/\.00$/,'')+'€' : v+'%';
    const k = l.kx || {};
    const kxt = (k.pr ? '<span class="tag kx prime" title="'+esc(k.db||'Oferta exclusiva Prime')+'">Prime</span>' : '') +
      (!k.pr && k.db ? '<span class="tag kx" title="'+esc(k.db)+'">⚡ '+esc(k.db)+'</span>' : '') +
      (k.cp ? '<span class="tag kx cp" title="Cupão Amazon (marcar na página)">cupão '+kv(k.cp)+'</span>' : '') +
      (k.sc ? '<span class="tag kx" title="Cupão Subscreve e Poupa">S&amp;P '+kv(k.sc)+'</span>' : '') +
      (k.sn && !k.sc ? '<span class="tag kx sn" title="Subscreve e Poupa">S&amp;P -'+k.sn+'%</span>' : '') +
      (k.top ? '<span class="tag kx hot" title="Top vendas'+(k.top[1] ? ' em '+esc(k.top[1]) : '')+' na Amazon">🏆 #'+k.top[0]+(k.top[1] ? ' '+esc(k.top[1]) : '')+'</span>' : '') +
      (k.ms ? '<span class="tag kx hot" title="Comprados no último mês (Amazon)">🔥 '+(k.ms >= 1000 ? Math.floor(k.ms/1000)+'K' : k.ms)+'+/mês</span>' : '') +
      (k.tr ? '<span class="tag kx hot" title="Ranking de vendas a subir (bem melhor que a média de 30 dias)">📈 a subir</span>' : '');
    // Validity of a coupon/offer ("até dd/mm"), when the source states it.
    const val = (l.val ? '<span class="tag">até '+esc(l.val)+'</span>' : '') +
      (l.t100 && l.store !== TOP100 ? '<span class="tag kx hot" title="Está no Top 100 geral da lista Amazon">🏆 Top 100</span>' : '');
    // Click-to-copy coupon chip (stops the row link from opening).
    const cpn = (l.coupons || (l.coupon ? [l.coupon] : [])).map(c =>
      '<button type="button" class="cpn" data-code="'+esc(c)+'" title="Copiar cupão" onclick="copyCoupon(event,this)">🎟️ '+esc(c)+'</button>').join('');
    // During transversal search, show which tab the result came from.
    const src = (l.srcTab && !dosMode) ? '<span class="tag srctab">'+esc(l.srcTab)+'</span>' : '';
    // Tiny product thumb, loaded by the browser straight from Amazon's CDN
    // (._SL96_ = small variant). Hidden automatically if it fails to load.
    const th = l.img ? '<img class="thumb" loading="lazy" alt="" src="'+(/^https?:/.test(l.img) ? esc(l.img)
      : 'https://m.media-amazon.com/images/I/'+esc(l.img.replace(/\\.([A-Za-z]+)$/, '._SL96_.$1')))+'" onerror="this.remove()">'
      // Not priced by Keepa yet: Amazon's ASIN image (a 1x1 gif when it has none).
      : (asinOf(l.url) ? '<img class="thumb" loading="lazy" alt="" src="https://m.media-amazon.com/images/P/'+
        asinOf(l.url)+'.01._SL96_.jpg" onload="if(this.naturalWidth<2)this.remove()" onerror="this.remove()">' : '');
    // Affiliate platform (Awin, TradeTracker, CJ, ...) up front, for reference.
    const stref = l.net ? '<span class="stref" title="Plataforma de afiliação">'+esc(l.net)+'</span>' : '';
    // Deal on several lists: tint the row, stronger the more lists carry it.
    const dupStyle = l.x > 1
      ? ' style="background:rgba('+(dosMode?'0,255,65':'255,153,0')+','+Math.min(0.10 + (l.x-2)*0.09, 0.40).toFixed(2)+')" title="Em '+l.x+' listas"'
      : '';
    // Non-Amazon deal: marked differently (red edge + store-name badge).
    const shopName = l.shop || (l.wt ? 'Worten' : '');
    const wbadge = shopName ? '<span class="tag wtag">'+esc(shopName)+'</span>' : '';
    const row = '<li data-url="'+esc(l.url)+'" data-date="'+esc(l.date||"")+'"><a'+dupStyle+' class="'+(useGreen && visited.has(l.url)?'visited':'')+(shopName?' wt':'')+'" href="'+esc(l.url)+'" target="_blank" rel="noopener">'+
      th + '<span class="name"'+(l.src ? ' title="Publicado por: '+esc(l.src)+'"' : '')+'>'+(dosMode && l.x>1 ? '<span class="xn">['+l.x+'x]</span>' : '')+dot+stref+esc(l.name)+'</span>'+
      ((wbadge + cpn + kxt + val + src) ? '<span class="tags">'+wbadge + cpn + kxt + val + src+'</span>' : '') + tag +
      '<span class="arrow">&rsaquo;</span></a></li>';
    const lk = isList(l), prevK = i ? isList(slice[i-1]) : "", nextK = i + 1 < slice.length ? isList(slice[i+1]) : "";
    if (lk && lk !== prevK) {
      const head = '<li class="post-sep" title="Lista publicada por '+esc(l.src.split(", ")[0])+'">'+
        esc(fmtPost(l.date))+' · '+postN[lk]+' produtos</li>';
      return head + row;
    }
    if (lk && nextK !== lk && !nextK) return row + '<li class="post-end"></li>';
    if (grouping) {
      const s = l.store || "Outras";
      if (s !== lastStore) {
        lastStore = s;
        const c = counts[s];
        return '<li class="grp"><span>'+esc(s)+'</span><span class="grp-n">'+c.n+
               (c.c ? ' · '+c.c+' 🎟️' : '')+'</span></li>' + row;
      }
    }
    return row;
  }).join("");
  document.getElementById("moreBtn").style.display = items.length > shown ? "" : "none";
}

// "Lista Amazon": the bestseller workbook Amazon sends. Parsed here (SheetJS,
// loaded only when needed) and saved through the worker for every device.
const listInfo = {};
const TOP100 = "🏆 Top 100 geral";
function loadXlsxLib(){
  return window.XLSX ? Promise.resolve() : new Promise((ok, ko) => {
    const s = document.createElement("script");
    s.src = "https://cdnjs.cloudflare.com/ajax/libs/xlsx/0.18.5/xlsx.full.min.js";
    s.onload = ok; s.onerror = ko; document.head.appendChild(s);
  });
}
async function uploadAmzList(input){
  const f = input.files && input.files[0];
  const info = document.getElementById("upInfo");
  if (!f) return;
  info.textContent = "A ler " + f.name + "…";
  try {
    await loadXlsxLib();
    const wb = XLSX.read(await f.arrayBuffer(), { type: "array" });
    const rowsOf = n => XLSX.utils.sheet_to_json(wb.Sheets[n], { header: 1, defval: "" });
    const isAsin = v => /^[A-Z0-9]{10}$/.test(String(v).trim());
    const items = n => rowsOf(n).filter(r => isAsin(r[0])).map(r => ({ asin: String(r[0]).trim(), name: String(r[1] || "").trim() }));
    // Category order: by revenue (first column of the ranking sheet).
    const rankSheet = wb.SheetNames.find(n => /ranking/i.test(n) && /gl/i.test(n));
    const topSheet = wb.SheetNames.find(n => /ranking/i.test(n) && /asin/i.test(n));
    const order = rankSheet ? rowsOf(rankSheet).slice(2).map(r => String(r[0]).trim()).filter(Boolean) : [];
    const cats = wb.SheetNames.filter(n => n !== rankSheet && n !== topSheet)
      .sort((a, b) => { const ia = order.indexOf(a), ib = order.indexOf(b);
        return (ia < 0 ? 999 : ia) - (ib < 0 ? 999 : ib); });
    const top = topSheet ? items(topSheet) : [];
    const topSet = new Set(top.map(i => i.asin));
    const now = Date.now(), links = [], used = new Set();   // each ASIN once: Top 100 first, then the best-selling category
    // Dates only order the groups (Top 100 first, then categories by revenue)
    // and, inside a category, the Top 100 products first.
    const push = (grp, gi, list) => list
      .filter(it => !used.has(it.asin) && used.add(it.asin))
      .sort((a, b) => (topSet.has(b.asin) ? 1 : 0) - (topSet.has(a.asin) ? 1 : 0))
      .forEach((it, k) => links.push({ url: "https://www.amazon.es/dp/" + it.asin, name: it.name || it.asin,
        store: grp, t100: topSet.has(it.asin) ? 1 : 0, date: new Date(now - (gi * 1000 + k) * 1000).toISOString() }));
    const PT = { "Home":"Casa", "Toys":"Brinquedos", "Computers":"Informática", "Electronics":"Eletrónica",
      "Kitchen":"Cozinha", "Cell Phones & Accessories":"Telemóveis e acessórios", "Health & Personal Care":"Saúde e cuidado pessoal",
      "Home Improvement":"Bricolage", "Furniture":"Mobiliário", "Beauty":"Beleza", "Softlines Private Label":"Moda (marcas Amazon)",
      "Sports":"Desporto", "Baby":"Bebé", "Pet Products":"Animais", "Grocery":"Supermercado", "Apparel":"Moda", "Shoes":"Calçado",
      "Video Games":"Videojogos", "Books":"Livros", "Office Products":"Escritório", "Automotive":"Automóvel", "Lawn & Garden":"Jardim" };
    push(TOP100, 0, top);
    cats.forEach((c, i) => push(PT[c] || c, i + 1, items(c)));
    if (!links.length) throw new Error("sem ASINs no ficheiro");
    const title = String((rowsOf(wb.SheetNames[0])[0] || [])[0] || f.name).replace(/\.$/, "");
    const r = await fetch("/api/amzlist", { method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title, links }) });
    if (!r.ok) throw new Error("HTTP " + r.status);
    const j = { title, updated: new Date().toISOString(), links };
    listInfo[current.id] = title + " · carregada agora (" + links.length + " produtos, " + cats.length + " categorias)";
    cache[current.id] = normalize(current, j);
    render();
  } catch (e) {
    info.textContent = "Erro: " + (e.message || e);
  }
  input.value = "";
}

function copyCoupon(ev, el){
  ev.preventDefault(); ev.stopPropagation();   // don't open the Amazon link
  const code = el.dataset.code;
  const restore = () => { el.textContent = '🎟️ ' + code; el.classList.remove('ok'); };
  const ok = () => { el.classList.add('ok'); el.textContent = 'copiado ✓'; setTimeout(restore, 1200); };
  if (navigator.clipboard && navigator.clipboard.writeText)
    navigator.clipboard.writeText(code).then(ok, () => fallbackCopy(code, ok));
  else fallbackCopy(code, ok);
}
function fallbackCopy(text, cb){
  const t = document.createElement('textarea');
  t.value = text; t.style.position = 'fixed'; t.style.opacity = '0';
  document.body.appendChild(t); t.focus(); t.select();
  try { document.execCommand('copy'); } catch(e) {}
  document.body.removeChild(t); if (cb) cb();
}

function applyDots(){
  document.querySelectorAll("#tabs .tab").forEach(b => {
    b.classList.toggle("has-new", !!NEW[b.dataset.id] && b.dataset.id !== current.id);
  });
}

// Green dot: a live (tg) tab has links the user hasn't seen yet. Local only.
function recomputeDots(){
  for (const t of TABS) {
    if (t.kind !== "tg" || !cache[t.id]) continue;
    const known = knownSet(t.id);
    NEW[t.id] = cache[t.id].some(l => !known.has(l.url) && !isHidden(l));
  }
  applyDots();
}

// ── Refresh policy ─────────────────────────────────────────────────────────
// Every request counts against the Cloudflare free plan: 100k Worker requests
// per day for the WHOLE account, shared with ofertasninja.com. The old loop
// re-downloaded cleared.json + all ~30 feeds every 30 s (~90k requests/day
// per open tab) and blew the account limit on 2026-10-28. The feeds only
// change when the scan runs (every 10 min), so now:
//   - one GET /api/stamp per check (etag of every data file);
//   - download only the files whose etag changed;
//   - check every 60 s and never while the tab is hidden; coming back to the
//     tab checks at once if the last check is older than 60 s.
const POLL_MS = 60000;
let lastPoll = 0;
let polling = false;
async function poll(force){
  if (polling || (!force && document.hidden)) return;
  polling = true; lastPoll = Date.now();
  try {
    let st = null;
    try { const r = await fetch("/api/stamp", { cache: "no-store" }); if (r.ok) st = await r.json(); } catch(e) {}
    let changedIds = [];
    if (!st) {
      // Stamp unavailable (worker not updated yet / network blip): refresh
      // only what is on screen, never the whole set.
      await loadHidden();
      if (current.kind === "tg") { await fetchTab(current); changedIds = [current.id]; }
    } else {
      lastStamp = st;
      const ck = "data/cleared.json";
      if (st[ck] && st[ck] !== seen[ck]) { await loadHidden(st[ck]); changedIds.push("*hidden*"); }
      const changed = TABS.filter(t => { const k = keyOf(t.src); return st[k] && st[k] !== seen[k]; });
      await Promise.all(changed.map(t => fetchTab(t, st[keyOf(t.src)])));
      changedIds = changedIds.concat(changed.map(t => t.id));
    }
    if (!changedIds.length) return;
    // The tab on screen counts as seen (clears its own dot), as before.
    if (current.kind === "tg" && cache[current.id]) {
      lsAdd("amzKnown_"+current.id, urlsOf(current.id));
      NEW[current.id] = false;
    }
    recomputeDots();
    render();
  } finally { polling = false; }
}

function buildTabs(){
  const box = document.getElementById("tabs");
  // Two compact rows, split where the label widths balance (not by count),
  // so neither row is much longer than the other.
  const w = t => t.label.length + 4;
  const total = TABS.reduce((a, t) => a + w(t), 0);
  let acc = 0, cut = TABS.length;
  for (let i = 0; i < TABS.length; i++) { acc += w(TABS[i]); if (acc >= total / 2) { cut = i + 1; break; } }
  const btn = t => '<button class="tab'+(t.id===current.id?' active':'')+'" data-id="'+t.id+'">'+t.label+'</button>';
  box.innerHTML = '<div class="tabrow">'+TABS.slice(0, cut).map(btn).join("")+'</div>' +
                  '<div class="tabrow">'+TABS.slice(cut).map(btn).join("")+'</div>';
  box.querySelectorAll(".tab").forEach(b => b.addEventListener("click", () => {
    current = TABS.find(t => t.id === b.dataset.id);
    shown = PAGE; query = ""; document.getElementById("search").value = "";
    buildTabs(); loadTab(current);
  }));
  applyDots();
}

document.getElementById("list").addEventListener("click", function(e){
  const a = e.target.closest("a"); if(!a) return;
  const li = a.closest("li");
  if (!li || !li.dataset.url) return;
  if (current.kind === "tg") {                                       // hide everywhere
    const u = li.dataset.url;
    // The same product sits on several tabs with different dates; stamp the
    // NEWEST of them so no other copy can bring it back (merged list included).
    let d = li.dataset.date || "";
    for (const t of TABS) for (const l of (cache[t.id]||[]))
      if (l.url === u && (l.date||"") > d) d = l.date;
    // Uploaded list: rows get re-ordered (dates swapped) as Keepa ranks them,
    // so stamp the list's newest date: the row stays gone until a new upload.
    if (current.upload) for (const l of (cache[current.id]||[])) if ((l.date||"") > d) d = l.date;
    pushUndo(u, serverHidden.get(u));
    serverHidden.set(u, d || new Date().toISOString());
    hideOnServer([{url:u, date:d}]); li.remove();
    document.getElementById("meta").textContent = visibleItems().length + " links";
  } else { markVisited(li.dataset.url); a.classList.add("visited"); }  // static: green
});
document.getElementById("moreBtn").addEventListener("click", () => { shown += PAGE; render(); });
document.getElementById("search").addEventListener("input", function(){ query = this.value.trim(); shown = PAGE; render(); });

// "Limpar tudo" on every tab: hide all links currently in this tab (this browser).
document.getElementById("clearBtn").addEventListener("click", function(){
  if (!confirm("Limpar todos os links desta lista?")) return;
  const items = (cache[current.id]||[]).map(l => ({ url:l.url, date:l.date||"" }));
  lsAdd("amzKnown_"+current.id, items.map(i => i.url));
  if (current.kind === "tg" && items.length) {                     // hide everywhere
    items.forEach(i => serverHidden.set(i.url, i.date || new Date().toISOString()));
    hideOnServer(items);
  } else { lsAdd("amzHidden_"+current.id, items.map(i => i.url)); }
  render();
});

document.getElementById("themeBtn").addEventListener("click", () => {
  dosMode = !dosMode;
  try { localStorage.setItem("amzTheme", dosMode ? "dos" : ""); } catch(e) {}
  shown = PAGE; applyTheme(); render();
});
applyTheme();
buildTabs();
poll(true);
setInterval(() => poll(false), POLL_MS);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && Date.now() - lastPoll > POLL_MS) poll(false);
});
</script>
</body>
</html>"""


if __name__ == "__main__":
    if "--amazon" in sys.argv:
        scrape_amazon_links()
    else:
        log.info("Usage: python scraper.py --amazon")
