import hashlib
import hmac
import os
import html as _html
from urllib.parse import unquote
import json
import re
import time
import threading
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
import psycopg2.extras
import bcrypt
import requests
from openai import OpenAI
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field
from dotenv import load_dotenv

# ─────────────────────────────────────────────────────────────────────
# PhiXtra Data Sync — pgvector edition
#
# Same HTTP API contract as before — WordPress plugin unchanged.
# Products/content now stored in PostgreSQL `documents` table
# with OpenAI embeddings (text-embedding-3-small, dim=1536).
# ─────────────────────────────────────────────────────────────────────

load_dotenv()

PG_HOST = os.getenv("PG_HOST", "localhost")
PG_PORT = int(os.getenv("PG_PORT", "5432"))
PG_USER = os.getenv("PG_USER")
PG_PASS = os.getenv("PG_PASSWORD")
PG_DB   = os.getenv("PG_DB")

OPENAI_API_KEY   = os.getenv("OPENAI_API_KEY", "")
OPENAI_EMBED_MODEL = os.getenv("OPENAI_EMBED_MODEL", "text-embedding-3-small")

SYNC_BATCH_SIZE  = int(os.getenv("SYNC_BATCH_SIZE", "500"))
INTERNAL_ADMIN_SECRET = os.getenv("INTERNAL_ADMIN_SECRET", os.getenv("INTERNAL_CRON_SECRET", "")).strip()

app = FastAPI(title="PhiXtra Data Sync (pgvector)")

SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9_\-=]+$")

_progress_lock = threading.Lock()
_progress: Dict[str, Dict[str, Any]] = {}
_last_sync_error: Dict[str, str] = {}

_openai_client: Optional[OpenAI] = None


def _get_openai() -> OpenAI:
    global _openai_client
    if _openai_client is None:
        _openai_client = OpenAI(api_key=OPENAI_API_KEY)
    return _openai_client


# ─────────────────────────────────────────────────────────────────────
# DB helpers
# ─────────────────────────────────────────────────────────────────────

def _pg():
    try:
        return psycopg2.connect(
            host=PG_HOST, port=PG_PORT, user=PG_USER,
            password=PG_PASS, dbname=PG_DB,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"DB connection failed: {str(e)}")


def clean_domain(domain: str) -> str:
    d = (domain or "").strip().lower()
    d = d.replace("https://", "").replace("http://", "").split("/")[0]
    return d


def _bare(domain: str) -> str:
    """Domain without a leading "www." — the shop's WordPress address and the
    website saved on its PhiXtra account may differ only by www (2026-10-06)."""
    d = clean_domain(domain)
    return d[4:] if d.startswith("www.") else d


def validate_bearer(authorization: Optional[str], x_phixtra_tenant: Optional[str] = None) -> Dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing/invalid Authorization Bearer token")

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty Bearer token")

    tenant_domain = clean_domain(x_phixtra_tenant) if x_phixtra_tenant else None

    try:
        conn = _pg()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        if tenant_domain:
            cur.execute("""
                SELECT k.id, k.tenant_id, k.is_active, k.api_key_hash, t.domain, t.status
                FROM api_keys k
                JOIN tenants t ON t.id = k.tenant_id
                WHERE k.is_active = TRUE AND t.status IN ('active', 'pending')
                  AND regexp_replace(LOWER(t.domain), '^www\\.', '') = %s
                LIMIT 500
            """, (_bare(tenant_domain),))
        else:
            cur.execute("""
                SELECT k.id, k.tenant_id, k.is_active, k.api_key_hash, t.domain, t.status
                FROM api_keys k
                JOIN tenants t ON t.id = k.tenant_id
                WHERE k.is_active = TRUE AND t.status IN ('active', 'pending')
                LIMIT 2000
            """)
        rows = cur.fetchall() or []
        cur.close()
        conn.close()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"DB query failed: {str(e)}")

    token_bytes = token.encode("utf-8")
    for row in rows:
        h = row.get("api_key_hash") or ""
        try:
            if bcrypt.checkpw(token_bytes, h.encode("utf-8")):
                return dict(row)
        except Exception:
            continue

    raise HTTPException(status_code=401, detail="Invalid or inactive API key")


# ── Changing a shop's products (31 Dec 2026, security) ───────────────────────
# The plugin's API key can be read in the web page. Once a shop has shown it holds its private key
# (given on Connect to PhiXtra), its products only change with calls signed by that key. A shop whose
# plugin can't sign yet works as before. The portal's Shopify sync sends PhiXtra's own password.

async def _raw_body(request: Request) -> bytes:
    return await request.body()


def _may_change_products(tenant_id: int, body: bytes, internal: Optional[str], ts: Optional[str], sig: Optional[str]) -> None:
    want = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
    if want and internal and hmac.compare_digest(internal.encode(), want.encode()):
        return
    rows = []
    try:
        conn = _pg()
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("SELECT to_regclass('shop_secrets') IS NOT NULL AS there")
            if cur.fetchone()["there"]:
                cur.execute("""SELECT s.api_key_id, s.secret, s.confirmed_at FROM shop_secrets s JOIN api_keys k ON k.id = s.api_key_id
                                WHERE s.tenant_id = %s AND k.is_active""", (tenant_id,))
                rows = cur.fetchall()
            if not rows:
                return
            if ts and sig and re.fullmatch(r"[0-9]{1,12}", ts) and abs(time.time() - int(ts)) <= 300:
                import data_crypto
                for row in rows:
                    secret = data_crypto.dec(row["secret"]) or ""
                    good = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
                    if secret and hmac.compare_digest(good.encode(), sig.strip().lower().encode()):
                        if not row["confirmed_at"]:
                            cur.execute("UPDATE shop_secrets SET confirmed_at = NOW() WHERE api_key_id = %s AND confirmed_at IS NULL", (row["api_key_id"],))
                            conn.commit()
                        return
        finally:
            conn.close()
    except HTTPException:
        raise
    except Exception as e:
        print(f"[SYNC] private key check tenant_id={tenant_id}: {e}")
        raise HTTPException(status_code=503, detail="Please try again in a moment")
    if any(row["confirmed_at"] for row in rows):
        print(f"[SYNC] refused: products of tenant_id={tenant_id} without the shop's private key")
        raise HTTPException(status_code=401, detail="private_key_needed")


def make_safe_doc_key(original_id: str, doc_type: str, wp_id: int) -> str:
    if original_id and SAFE_KEY_RE.match(original_id):
        return original_id
    if original_id and ":" in original_id:
        candidate = original_id.replace(":", "-")
        if SAFE_KEY_RE.match(candidate):
            return candidate
    t = re.sub(r"[^A-Za-z0-9_\-=]+", "-", (doc_type or "doc"))
    if not t:
        t = "doc"
    return f"{t}-{wp_id}"


def stamp_sync_complete(tenant_id: int):
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("UPDATE tenants SET last_full_sync_at = NOW() WHERE id = %s", (tenant_id,))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"[SYNC] stamp_sync_complete failed (non-fatal): {e}")
        return

    # Notify the portal so it can upgrade this tenant to its real Pro trial —
    # this is the actual "channel connected" signal for web merchants (as
    # opposed to a self-reported onboarding-wizard checkbox). Best-effort:
    # a portal outage must never break the sync response.
    try:
        portal_url = os.getenv("PORTAL_INTERNAL_URL", "").rstrip("/")
        token      = os.getenv("PHIXTRA_INTERNAL_TOKEN", "")
        if portal_url and token:
            requests.post(
                f"{portal_url}/internal/grant-trial-upgrade",
                json={"tenant_id": tenant_id},
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
    except Exception as e:
        print(f"[SYNC] grant-trial-upgrade notify failed (non-fatal): {e}")


def update_tenant_search_settings(tenant_id: int, index_name: str, semantic_config_name: str = "phixtra-semantic"):
    """No-op in pgvector mode — tenant uses documents table directly via tenant_id."""
    pass


# ─────────────────────────────────────────────────────────────────────
# Embedding
# ─────────────────────────────────────────────────────────────────────

def _embed_texts(texts: List[str]) -> List[List[float]]:
    """Generate embeddings for a list of texts.

    Retries up to 3 times with exponential backoff before giving up.
    On total failure returns empty vectors so documents still save (without
    semantic search) and the re-embed worker picks them up later.
    """
    if not texts:
        return []
    if not OPENAI_API_KEY:
        return [[] for _ in texts]

    safe_texts = [(t or "empty")[:8000] for t in texts]
    last_err = None
    max_attempts = 3
    for attempt in range(max_attempts):
        try:
            resp = _get_openai().embeddings.create(
                model=OPENAI_EMBED_MODEL,
                input=safe_texts,
            )
            items = sorted(resp.data, key=lambda x: x.index)
            return [[float(v) for v in item.embedding] for item in items]
        except Exception as e:
            last_err = e
            if attempt < max_attempts - 1:
                wait = 2 ** attempt  # 1s, 2s
                print(f"[SYNC] embedding attempt {attempt + 1}/{max_attempts} failed: {e}. Retrying in {wait}s…")
                time.sleep(wait)
    print(f"[SYNC] embedding failed after {max_attempts} attempts — documents stored without embeddings. Error: {last_err}")
    return [[] for _ in texts]


def _ensure_hybrid_search_schema() -> None:
    """Idempotent migration: add search_vector column + GIN index + trigger.

    Also backfills any existing rows that have search_vector IS NULL so the
    keyword side of hybrid search works immediately after a deploy.
    """
    try:
        conn = psycopg2.connect(
            host=PG_HOST, port=PG_PORT, user=PG_USER,
            password=PG_PASS, dbname=PG_DB,
        )
        cur = conn.cursor()
        cur.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS currency VARCHAR(3)")
        cur.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS search_vector tsvector")
        cur.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS options JSONB")   # a store product's options (26 Dec 2026)
        cur.execute("ALTER TABLE documents ADD COLUMN IF NOT EXISTS option_of JSONB")   # the product this one is an option of
        # Shops number their products themselves, so two businesses can both have a product 123: a product is
        # known by its business and its number (26 Dec 2026). portal_migrations.py then retires the old key.
        cur.execute("""SELECT 1 FROM pg_index i WHERE i.indrelid='documents'::regclass AND i.indisunique
                         AND pg_get_indexdef(i.indexrelid) LIKE '%(tenant_id, id)'""")
        if not cur.fetchone():
            cur.execute("CREATE UNIQUE INDEX documents_tenant_id_id_key ON documents (tenant_id, id)")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_documents_search_vector ON documents USING GIN(search_vector)"
        )
        cur.execute("""
            CREATE OR REPLACE FUNCTION documents_search_vector_trigger()
            RETURNS trigger AS $$
            BEGIN
                NEW.search_vector := to_tsvector('english',
                    COALESCE(NEW.title, '')          || ' ' ||
                    COALESCE(NEW.content, '')        || ' ' ||
                    COALESCE(NEW.sku, '')            || ' ' ||
                    COALESCE(NEW.brand, '')          || ' ' ||
                    COALESCE(NEW.categories_text, '')
                );
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
        """)
        cur.execute("""
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_trigger
                    WHERE tgname = 'tsvector_update'
                      AND tgrelid = 'documents'::regclass
                ) THEN
                    CREATE TRIGGER tsvector_update
                    BEFORE INSERT OR UPDATE ON documents
                    FOR EACH ROW EXECUTE FUNCTION documents_search_vector_trigger();
                END IF;
            END;
            $$
        """)
        # Backfill rows written before this migration
        cur.execute("""
            UPDATE documents
               SET search_vector = to_tsvector('english',
                       COALESCE(title, '')          || ' ' ||
                       COALESCE(content, '')        || ' ' ||
                       COALESCE(sku, '')            || ' ' ||
                       COALESCE(brand, '')          || ' ' ||
                       COALESCE(categories_text, ''))
             WHERE search_vector IS NULL
        """)
        conn.commit()
        cur.close()
        conn.close()
        print("[STARTUP] hybrid search schema ready (search_vector + GIN index + trigger)")
    except Exception as e:
        print(f"[STARTUP] _ensure_hybrid_search_schema warning (non-fatal): {e}")


_ensure_hybrid_search_schema()


_CODE_NOISE_SYMBOLS = set("{}();=<>`$@#%^&*+~|\\[]")

_CODE_NOISE_KEYWORDS = re.compile(
    r'(function|const|var|let|document\.|window\.|typeof|import|export|'
    r'addEventListener|getElementById|querySelector|classList|innerHTML|textContent|'
    r'tailwind\.config|cubic-bezier|@media|@keyframes|px;|em;|rem;|vh;|vw;|'
    r'rgba?\(|#[0-9a-fA-F]{3,8}\b|url\(|!important)', re.I
)


def _is_code_token(tok: str) -> bool:
    if not tok:
        return False
    symbol_count = sum(1 for c in tok if c in _CODE_NOISE_SYMBOLS)
    if symbol_count and symbol_count / len(tok) > 0.2:
        return True
    if _CODE_NOISE_KEYWORDS.search(tok):
        return True
    if re.match(r'^[a-zA-Z][a-zA-Z0-9]*\.[a-zA-Z]', tok):
        return True
    return False


def _strip_code_noise(text: str, window: int = 12, threshold: float = 0.35) -> str:
    """
    Strip contiguous runs of JS/CSS-like tokens out of synced page/post content.

    Some page builders (Elementor "Custom HTML" widgets, embedded scripts) store
    raw JavaScript/CSS directly in WordPress's post_content with no <script>/<style>
    tags around it — wp_strip_all_tags() on the plugin side can't remove it because
    there's no markup to strip, just code. Left in, that code can push a page's
    real text (address, hours, policy details, etc.) past the character cap used
    when building AI answers, so the AI never sees it even though the page was
    synced. This is a best-effort token-density filter, not a parser: it keeps
    natural-language runs and drops dense code runs. Verified against real synced
    content to leave normal prose (prices, emails, phone numbers) untouched.
    """
    if not text:
        return text
    tokens = text.split(' ')
    if len(tokens) < window:
        return text

    flags = [_is_code_token(t) for t in tokens]
    n = len(tokens)
    half = window // 2
    in_code = [False] * n
    for i in range(n):
        lo = max(0, i - half)
        hi = min(n, i + half + 1)
        seg = flags[lo:hi]
        if sum(seg) / len(seg) >= threshold:
            in_code[i] = True

    kept = [tok for tok, bad in zip(tokens, in_code) if not bad]
    result = ' '.join(kept)
    return re.sub(r'\s{2,}', ' ', result).strip()


def _store_options(d: Dict[str, Any]) -> List[Dict[str, Any]]:
    """A store product's options (26 Dec 2026), each with its own price and code. WooCommerce sends
    {id, sku, price, stock_status, attributes}; Shopify {id, sku, price, in_stock, title}."""
    slug = lambda v: re.sub(r"[^a-z0-9]+", "-", str(v).lower()).strip("-")   # noqa: E731
    names: Dict[str, str] = {}
    for vals in (d.get("attributes") or {}).values() if isinstance(d.get("attributes"), dict) else []:
        for v in vals if isinstance(vals, list) else [vals]:
            if str(v) != slug(v):          # the name as written; otherwise the web form "200-x-150-mm" is made readable
                names[slug(v)] = str(v)
    out = []
    for v in (d.get("variants") or [])[:250] if isinstance(d.get("variants"), list) else []:
        if not isinstance(v, dict) or not v.get("id"):
            continue
        try:
            price = float(v.get("price"))
            price = price if price > 0 else None
        except (TypeError, ValueError):
            price = None
        if v.get("title"):
            title = _html.unescape(str(v["title"])).strip()
            values = [x.strip() for x in title.split(" / ") if x.strip()]
            if title.lower() == "default title":
                continue
        else:
            attrs = v.get("attributes") if isinstance(v.get("attributes"), dict) else {}
            shown = [(str(k), _html.unescape(names.get(slug(x), str(x).replace("-", " "))).strip() if x else "") for k, x in attrs.items()]
            values = [x for _, x in shown if x]
            title = ", ".join(x or f"any {k.lower()}" for k, x in shown)
        if not title:
            continue
        stock = v["in_stock"] if "in_stock" in v else str(v.get("stock_status") or "") != "outofstock"
        out.append({"id": str(v["id"]), "title": title[:200], "sku": str(v.get("sku") or "")[:100], "price": price,
                    "in_stock": bool(stock), "values": [x[:120] for x in values]})
    return out


def _option_of(d: Dict[str, Any], title: str) -> Optional[Dict[str, Any]]:
    """Newer WooCommerce plugins (2.5 and up) send every option as a product of its own, called
    "Product - 200-x-150-mm / galvanised" (26 Dec 2026): the product it belongs to, and which option it is.
    Quotations use this to put the options together again."""
    label = str(d.get("attributes_text") or "").strip()
    if d.get("product_type") != "variation" or not d.get("parent_wp_id") or not label:
        return None
    end = " - " + label
    if not title.endswith(end) or not title[:-len(end)].strip():
        return None
    values, unclear = [], False
    for v in label.split(" / "):
        v = v.strip()
        if re.fullmatch(r"[a-z0-9%]+([-_]+[a-z0-9%]+)*", v):      # the web form of the words
            # "1-5-mm" can be 1.5 mm or 1/5 mm: your AI Agent never guesses, staff choose it
            unclear = unclear or bool(re.search(r"\d-\d", v))
            v = re.sub(r"(?<!\d)-|-(?!\d)", " ", unquote(v))
        v = _html.unescape(v).strip()
        if v:
            values.append(v[:120])
    if not values:
        return None
    return {"id": f"product-{int(d['parent_wp_id'])}", "name": _html.unescape(title[:-len(end)]).strip()[:300],
            "title": ", ".join(values)[:200], "values": values, **({"unclear": True} if unclear else {})}


def _options_text(options: List[Dict[str, Any]], currency: str) -> str:
    """What your AI Agent reads: every option with its own price."""
    if len(options) < 2 or len({o["price"] for o in options}) < 2:
        return ""
    lines = [f"{o['title']}: " + (f"{currency} {o['price']:,.2f}".strip() if o["price"] is not None else "no price")
             + ("" if o["in_stock"] else " (sold out)") for o in options[:30]]
    more = len(options) - 30
    return "Options:\n" + "\n".join(lines) + (f"\n…and {more} more options" if more > 0 else "")


def _make_embed_text(d: Dict[str, Any], doc_type: str, title: str) -> str:
    """Build the text to embed for a document."""
    parts = []
    if title:
        parts.append(title)
    sku = (d.get("sku") or "").strip()
    brand = (d.get("brand") or "").strip()
    cats = (d.get("categories_text") or "").strip()
    content = (d.get("content") or "").strip()
    if brand:
        parts.append(f"Brand: {brand}")
    if sku:
        parts.append(f"SKU: {sku}")
    if cats:
        parts.append(cats)
    if content:
        # Products: the start says it all. Pages/posts/store info: index
        # (nearly) the whole text so plans, FAQs etc. further down can be
        # found too (2026-10-01; was 2,000 characters for everything).
        info = doc_type in ("page", "post", "store_info")
        parts.append(content[:7000] if info else content[:2000])
    return " | ".join(parts) or "empty"


# ─────────────────────────────────────────────────────────────────────
# PostgreSQL upsert
# ─────────────────────────────────────────────────────────────────────

def _pg_upsert_docs(tenant_id: int, site_url: str, docs: List[Dict[str, Any]], tenant_domain: str) -> None:
    """Upsert documents into PostgreSQL documents table with embeddings."""
    total = len(docs)
    if total == 0:
        return

    with _progress_lock:
        _progress[tenant_domain] = {
            "status": "running",
            "total_docs": total,
            "uploaded_docs": 0,
            "total_chunks": 1,
            "done_chunks": 0,
            "failed_chunks": 0,
            "last_error": "",
            "updated_at": time.time(),
        }

    try:
        # Build embedding texts
        embed_texts = [d["_embed_text"] for d in docs]
        vectors = _embed_texts(embed_texts)

        conn = _pg()
        cur = conn.cursor()

        upsert_sql = """
            INSERT INTO documents
                (id, tenant_id, type, title, content, url, sku, brand,
                 price_min, price_max, in_stock, categories_text, site_url,
                 image_url, currency, options, option_of, embedding, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::vector, NOW())
            ON CONFLICT (tenant_id, id) DO UPDATE SET
                type = EXCLUDED.type,
                title = EXCLUDED.title,
                content = EXCLUDED.content,
                url = EXCLUDED.url,
                sku = EXCLUDED.sku,
                brand = EXCLUDED.brand,
                price_min = EXCLUDED.price_min,
                price_max = EXCLUDED.price_max,
                in_stock = EXCLUDED.in_stock,
                categories_text = EXCLUDED.categories_text,
                site_url = EXCLUDED.site_url,
                image_url = EXCLUDED.image_url,
                currency = EXCLUDED.currency,
                options = EXCLUDED.options,
                option_of = EXCLUDED.option_of,
                embedding = EXCLUDED.embedding,
                updated_at = NOW()
        """

        upsert_sql_no_vec = """
            INSERT INTO documents
                (id, tenant_id, type, title, content, url, sku, brand,
                 price_min, price_max, in_stock, categories_text, site_url,
                 image_url, currency, options, option_of, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, NOW())
            ON CONFLICT (tenant_id, id) DO UPDATE SET
                type = EXCLUDED.type,
                title = EXCLUDED.title,
                content = EXCLUDED.content,
                url = EXCLUDED.url,
                sku = EXCLUDED.sku,
                brand = EXCLUDED.brand,
                price_min = EXCLUDED.price_min,
                price_max = EXCLUDED.price_max,
                in_stock = EXCLUDED.in_stock,
                categories_text = EXCLUDED.categories_text,
                site_url = EXCLUDED.site_url,
                image_url = EXCLUDED.image_url,
                currency = EXCLUDED.currency,
                options = EXCLUDED.options,
                option_of = EXCLUDED.option_of,
                updated_at = NOW()
        """

        for i, doc in enumerate(docs):
            vec = vectors[i] if i < len(vectors) else []
            price_min = doc.get("price_min")
            price_max = doc.get("price_max")
            in_stock = doc.get("in_stock")
            currency = (doc.get("currency") or "").strip().upper()[:3] or None

            options = json.dumps(doc["options"]) if doc.get("options") else None
            option_of = json.dumps(doc["option_of"]) if doc.get("option_of") else None

            if vec:
                vec_literal = "[" + ",".join(str(x) for x in vec) + "]"
                cur.execute(upsert_sql, (
                    doc["id"], tenant_id, doc["type"],
                    doc["title"], doc["content"], doc["url"],
                    doc["sku"], doc["brand"],
                    price_min, price_max, in_stock,
                    doc["categories_text"], site_url,
                    doc["image_url"], currency, options, option_of, vec_literal,
                ))
            else:
                cur.execute(upsert_sql_no_vec, (
                    doc["id"], tenant_id, doc["type"],
                    doc["title"], doc["content"], doc["url"],
                    doc["sku"], doc["brand"],
                    price_min, price_max, in_stock,
                    doc["categories_text"], site_url,
                    doc["image_url"], currency, options, option_of,
                ))

        conn.commit()
        cur.close()
        conn.close()

        with _progress_lock:
            st = _progress.get(tenant_domain) or {}
            st["uploaded_docs"] = total
            st["done_chunks"] = 1
            st["status"] = "completed"
            st["updated_at"] = time.time()
            _progress[tenant_domain] = st

    except Exception as e:
        with _progress_lock:
            st = _progress.get(tenant_domain) or {}
            st["status"] = "failed"
            st["failed_chunks"] = 1
            st["last_error"] = str(e)[:2000]
            st["updated_at"] = time.time()
            _progress[tenant_domain] = st
        raise HTTPException(status_code=500, detail=f"pgvector upsert failed: {e}")


def _pg_delete_docs(tenant_id: int, doc_ids: List[str]) -> None:
    """Delete documents from the documents table by id list."""
    if not doc_ids:
        return
    conn = _pg()
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM documents WHERE tenant_id = %s AND id = ANY(%s)",
        (tenant_id, doc_ids),
    )
    conn.commit()
    cur.close()
    conn.close()


# ─────────────────────────────────────────────────────────────────────
# Request models
# ─────────────────────────────────────────────────────────────────────

class SyncItem(BaseModel):
    id: str
    type: str
    wp_id: int
    updated_at_utc: str
    doc: Dict[str, Any] = Field(default_factory=dict)
    raw: Dict[str, Any] = Field(default_factory=dict)


class BatchRequest(BaseModel):
    tenant_id: str
    site_url: str
    mode: str = Field(default="upsert")
    items: List[SyncItem]


# ─────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────

@app.post("/sync/test")
def sync_test(
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
):
    auth = validate_bearer(authorization, x_phixtra_tenant)
    return {"ok": True, "message": "Authorized", "tenant_domain": auth["domain"]}


@app.get("/health")
def health():
    """Public health check — no auth required."""
    issues = []
    pg_ok = False
    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM documents")
        doc_count = cur.fetchone()[0]
        cur.close()
        conn.close()
        pg_ok = True
    except Exception as e:
        issues.append(f"PostgreSQL unavailable: {e}")
        doc_count = None

    if not OPENAI_API_KEY:
        issues.append("OPENAI_API_KEY missing — embeddings disabled")

    return {
        "ok": pg_ok,
        "status": "ready" if pg_ok else "misconfigured",
        "document_count": doc_count,
        "issues": issues,
    }


@app.get("/sync/progress")
def sync_progress(
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
):
    auth = validate_bearer(authorization, x_phixtra_tenant)
    tenant_domain = clean_domain(auth["domain"])
    with _progress_lock:
        return _progress.get(tenant_domain, {"status": "idle"})


@app.get("/sync/status")
def sync_status(
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
):
    """Returns document count for this tenant from the documents table."""
    auth = validate_bearer(authorization, x_phixtra_tenant)
    tenant_domain = clean_domain(auth["domain"])
    tenant_id = int(auth.get("tenant_id") or 0)

    doc_count = None
    last_error = _last_sync_error.get(tenant_domain, "")

    try:
        conn = _pg()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM documents WHERE tenant_id = %s", (tenant_id,))
        doc_count = cur.fetchone()[0]
        cur.close()
        conn.close()
    except Exception as e:
        last_error = str(e)

    return {
        "ok": True,
        "tenant_domain": tenant_domain,
        "index_name": f"pg-tenant-{tenant_id}",
        "index_exists": doc_count is not None,
        "document_count": doc_count,
        "last_error": last_error,
    }


@app.post("/sync/complete")
def sync_complete(
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
):
    auth = validate_bearer(authorization, x_phixtra_tenant)
    tenant_id = int(auth.get("tenant_id") or 0)
    tenant_domain = clean_domain(auth["domain"])

    stamp_sync_complete(tenant_id)

    with _progress_lock:
        st = _progress.get(tenant_domain) or {}
        st["status"] = "completed"
        st["updated_at"] = time.time()
        _progress[tenant_domain] = st

    print(f"[SYNC] /sync/complete tenant_id={tenant_id} domain={tenant_domain}")
    return {"ok": True, "tenant_domain": tenant_domain}


def _uses_product_list(tenant_id: int) -> bool:
    """True when the business's products come from a list in the portal."""
    try:
        conn = _pg(); cur = conn.cursor()
        cur.execute("""SELECT 1 FROM data_sources WHERE tenant_id=%s AND is_active
                         AND column_map IS NOT NULL LIMIT 1""", (tenant_id,))
        found = cur.fetchone() is not None
        cur.close(); conn.close()
        return found
    except Exception as e:
        print("⚠️ _uses_product_list:", e)
        return False


def _back_in_stock(tenant_id: int) -> None:
    """After a shop's product update: when someone waits for a product that is in stock again, PhiXtra's AI service
    sends the emails (31 Dec 2026). In the background; never stops the update. Missed once = done at the next update."""
    def go():
        try:
            conn = _pg()
            try:
                cur = conn.cursor()
                cur.execute("""SELECT 1 FROM stock_notifications n JOIN documents d ON d.tenant_id = n.tenant_id AND d.id = 'product-' || n.product_id
                                WHERE n.tenant_id = %s AND n.status = 'pending' AND d.type = 'product' AND d.in_stock IS TRUE LIMIT 1""", (tenant_id,))
                due = cur.fetchone()
            finally:
                conn.close()
            if due:
                r = requests.post(os.getenv("AI_BACKEND_URL", "http://127.0.0.1:8000").rstrip("/") + "/internal/stock-back-in",
                                  json={"tenant_id": tenant_id}, timeout=600,
                                  headers={"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")})
                r.raise_for_status()
        except Exception as e:
            print(f"[SYNC] back in stock tenant_id={tenant_id}: {e}")
    threading.Thread(target=go, daemon=True).start()


@app.post("/sync/batch")
def sync_batch(
    req: BatchRequest,
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
    x_phixtra_internal: Optional[str] = Header(default=None),
    x_phixtra_ts: Optional[str] = Header(default=None),
    x_phixtra_sig: Optional[str] = Header(default=None),
    body: bytes = Depends(_raw_body),
):
    auth = validate_bearer(authorization, x_phixtra_tenant)

    tenant_domain = clean_domain(auth["domain"])
    if _bare(req.tenant_id) != _bare(tenant_domain):
        raise HTTPException(status_code=403, detail="tenant_id mismatch")

    tenant_id = int(auth.get("tenant_id") or 0)
    _may_change_products(tenant_id, body, x_phixtra_internal, x_phixtra_ts, x_phixtra_sig)

    if req.mode not in ("upsert", "delete"):
        raise HTTPException(status_code=400, detail="mode must be upsert or delete")

    if req.mode == "delete":
        doc_ids = [make_safe_doc_key(it.id, it.type, it.wp_id) for it in req.items]
        try:
            _pg_delete_docs(tenant_id, doc_ids)
            _last_sync_error[tenant_domain] = ""
        except Exception as e:
            _last_sync_error[tenant_domain] = str(e)[:600]
            raise HTTPException(status_code=500, detail=str(e))
        return {"ok": True, "index": f"pg-tenant-{tenant_id}", "count": len(doc_ids), "queue_has_more": False}

    # One product source at a time (2026-10-18): while the business uses an
    # uploaded list (Excel / CSV / Google Sheets) in the portal, products sent
    # from the shop are refused. Removals above still go through.
    if any((it.type or "") == "product" for it in req.items) and _uses_product_list(tenant_id):
        raise HTTPException(status_code=409, detail="product_list_in_use")

    # Build document rows for upsert
    pg_docs: List[Dict[str, Any]] = []
    for it in req.items:
        d = it.doc or {}

        safe_key = make_safe_doc_key(it.id, it.type, it.wp_id)
        title = (d.get("title") or it.raw.get("name") or it.raw.get("title") or "").strip()
        content = _strip_code_noise((d.get("content") or "").strip())
        categories_text = (
            d.get("categories_text")
            or ", ".join([str(c) for c in (d.get("categories") or []) if c])
        ).strip()

        price_min_raw = d.get("price_min")
        price_max_raw = d.get("price_max")
        try:
            price_min = float(price_min_raw) if price_min_raw not in (None, "", 0, "0") else None
        except Exception:
            price_min = None
        try:
            price_max = float(price_max_raw) if price_max_raw not in (None, "", 0, "0") else None
        except Exception:
            price_max = None

        in_stock = bool(d.get("in_stock")) if it.type == "product" else None
        options = _store_options(d) if it.type == "product" else []
        opt_text = _options_text(options, (d.get("currency") or "").strip().upper()[:3])
        if opt_text and "Options:\n" not in content:       # Shopify's text already has them
            content = (content + "\n\n" + opt_text).strip()
            d = dict(d, content=content)

        pg_docs.append({
            "id": safe_key,
            "type": it.type,
            "title": title,
            "content": content,
            "url": (d.get("url") or it.raw.get("permalink") or "").strip(),
            "sku": (d.get("sku") or "").strip(),
            "brand": (d.get("brand") or "").strip(),
            "price_min": price_min,
            "price_max": price_max,
            "in_stock": in_stock,
            "categories_text": categories_text,
            "image_url": (d.get("image_url") or "").strip(),
            "currency": (d.get("currency") or "").strip().upper()[:3],
            "options": options,
            "option_of": _option_of(d, title) if it.type == "product" else None,
            "_embed_text": _make_embed_text(d, it.type, title),
        })

    # "Offer this product" switched off in the portal (2026-11-02): keep it
    # as type 'product_off' so a store update never turns it back on.
    try:
        _off_ids = [d["id"] for d in pg_docs if d["type"] == "product"]
        if _off_ids:
            _oc = _pg(); _ocur = _oc.cursor()
            _ocur.execute("SELECT doc_id FROM store_product_off WHERE tenant_id=%s AND doc_id = ANY(%s)",
                          (tenant_id, _off_ids))
            _off = {r[0] for r in _ocur.fetchall()}
            _ocur.close(); _oc.close()
            for d in pg_docs:
                if d["id"] in _off:
                    d["type"] = "product_off"
    except Exception as e:
        print("⚠️ store_product_off check:", e)

    try:
        _pg_upsert_docs(tenant_id, req.site_url, pg_docs, tenant_domain)
        _last_sync_error[tenant_domain] = ""
    except HTTPException as e:
        _last_sync_error[tenant_domain] = str(e.detail)[:600]
        raise

    if any(x["type"] == "product" and x["in_stock"] for x in pg_docs):
        _back_in_stock(tenant_id)

    queue_has_more = (req.mode == "upsert" and len(pg_docs) >= SYNC_BATCH_SIZE)

    if not queue_has_more:
        stamp_sync_complete(tenant_id)

    resp: Dict[str, Any] = {
        "ok": True,
        "index": f"pg-tenant-{tenant_id}",
        "count": len(pg_docs),
        "queue_has_more": queue_has_more,
    }
    if queue_has_more:
        resp["warning"] = f"Batch was very large ({len(pg_docs)} items). Consider reducing batch size."
    return resp


@app.post("/sync/clear")
def sync_clear(
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
    x_phixtra_internal: Optional[str] = Header(default=None),
    x_phixtra_ts: Optional[str] = Header(default=None),
    x_phixtra_sig: Optional[str] = Header(default=None),
    body: bytes = Depends(_raw_body),
):
    """
    Delete all product/content documents for this tenant (keeps verified_spec rows).
    Authenticated with the same bearer token used for /sync/batch.
    Called by the export plugin's Clean Rebuild action before re-sending all products.
    """
    auth = validate_bearer(authorization, x_phixtra_tenant)
    tenant_id = int(auth.get("tenant_id") or 0)
    _may_change_products(tenant_id, body, x_phixtra_internal, x_phixtra_ts, x_phixtra_sig)
    tenant_domain = clean_domain(auth.get("domain") or "")

    conn = _pg()
    cur = conn.cursor()
    cur.execute(
        "DELETE FROM documents WHERE tenant_id = %s AND type != 'verified_spec'",
        (tenant_id,),
    )
    conn.commit()
    deleted = cur.rowcount
    cur.close()
    conn.close()

    with _progress_lock:
        _progress[tenant_domain] = {"status": "idle", "updated_at": time.time()}

    print(f"[SYNC] /sync/clear tenant_id={tenant_id} deleted={deleted} docs")
    return {"ok": True, "deleted": deleted, "index": f"pg-tenant-{tenant_id}"}


@app.post("/sync/rebuild-index")
def rebuild_index(
    authorization: Optional[str] = Header(default=None),
    x_phixtra_tenant: Optional[str] = Header(default=None),
    x_internal_admin_secret: Optional[str] = Header(default=None),
):
    """Delete all documents for this tenant and reset progress."""
    if not INTERNAL_ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="INTERNAL_ADMIN_SECRET is not set")
    if x_internal_admin_secret != INTERNAL_ADMIN_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    auth = validate_bearer(authorization, x_phixtra_tenant)
    tenant_domain = clean_domain(auth["domain"])
    tenant_id = int(auth.get("tenant_id") or 0)

    conn = _pg()
    cur = conn.cursor()
    cur.execute("DELETE FROM documents WHERE tenant_id = %s AND type != 'verified_spec'", (tenant_id,))
    conn.commit()
    deleted = cur.rowcount
    cur.close()
    conn.close()

    with _progress_lock:
        _progress[tenant_domain] = {"status": "idle", "updated_at": time.time()}

    return {"ok": True, "message": f"Deleted {deleted} documents for tenant {tenant_id}", "index": f"pg-tenant-{tenant_id}"}
