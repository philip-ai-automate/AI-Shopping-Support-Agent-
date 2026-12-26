"""
crm_mirror.py — the copy of a connected app's data that PhiXtra keeps (25 Dec 2026).

From the owner's design "New Phixtra and HubSpot integration architecture" (25 Dec 2026),
section "Data model and mapping". Nothing in here knows about HubSpot, so another CRM or
ERP can use the same tables (build step 5). The HubSpot side is hubspot_mirror.py.

  connections          the business's account, encrypted sign-in, sync status
  object_definitions   objects, labels, pipelines
  field_definitions    field name, label, type, options
  records              the app's ID, all field values as JSON, last modified, deleted flag
  record_links         which records are associated            (used from build step 3)
  match_data           aliases, image fingerprints, buyer part numbers   (used from step 2)
  connector_state      one row per app: how far the change feed has been read

Every table with a business's data has row-level security that also applies to the
portal's own database user: a query sees only the business named with db(tenant_id).
Without a business named, it sees nothing. db(system=True) is for the background jobs
that go through all businesses.
"""
import contextlib
import json
import secrets
from datetime import datetime, timezone

import psycopg2.extras

from db import get_db_connection

TABLES = ("connections", "object_definitions", "field_definitions", "records", "record_links", "match_data")

DDL = """
CREATE TABLE IF NOT EXISTS connections (
    tenant_id    INTEGER PRIMARY KEY,
    provider     VARCHAR(30) NOT NULL DEFAULT 'hubspot',
    account_id   BIGINT,
    account_name VARCHAR(200),
    scopes       JSONB,
    access_enc   TEXT,
    refresh_enc  TEXT,
    expires_at   TIMESTAMPTZ,
    status       VARCHAR(20) NOT NULL DEFAULT 'active',
    last_error   TEXT,
    settings     JSONB NOT NULL DEFAULT '{}'::jsonb,
    sync_state   JSONB NOT NULL DEFAULT '{}'::jsonb,
    connected_by VARCHAR(200),
    connected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE INDEX IF NOT EXISTS connections_account ON connections (provider, account_id);

CREATE TABLE IF NOT EXISTS object_definitions (
    tenant_id    INTEGER NOT NULL,
    object_type  VARCHAR(100) NOT NULL,
    label        TEXT,
    label_plural TEXT,
    pipelines    JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, object_type));

CREATE TABLE IF NOT EXISTS field_definitions (
    tenant_id     INTEGER NOT NULL,
    object_type   VARCHAR(100) NOT NULL,
    name          VARCHAR(200) NOT NULL,
    label         TEXT,
    type          VARCHAR(40),
    field_type    VARCHAR(40),
    group_name    TEXT,
    options       JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_custom     BOOLEAN NOT NULL DEFAULT FALSE,
    is_hidden     BOOLEAN NOT NULL DEFAULT FALSE,
    display_order INTEGER,
    removed       BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, object_type, name));

CREATE TABLE IF NOT EXISTS records (
    tenant_id   INTEGER NOT NULL,
    object_type VARCHAR(100) NOT NULL,
    external_id VARCHAR(100) NOT NULL,
    data        JSONB NOT NULL DEFAULT '{}'::jsonb,
    modified_at TIMESTAMPTZ,
    deleted     BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_id, object_type, external_id));

CREATE TABLE IF NOT EXISTS record_links (
    tenant_id  INTEGER NOT NULL,
    from_type  VARCHAR(100) NOT NULL,
    from_id    VARCHAR(100) NOT NULL,
    to_type    VARCHAR(100) NOT NULL,
    to_id      VARCHAR(100) NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (tenant_id, from_type, from_id, to_type, to_id));

CREATE TABLE IF NOT EXISTS match_data (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   INTEGER NOT NULL,
    external_id VARCHAR(100) NOT NULL,
    kind        VARCHAR(30) NOT NULL,
    value       TEXT NOT NULL,
    extra       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_id, external_id, kind, value));

CREATE TABLE IF NOT EXISTS connector_state (
    provider   VARCHAR(30) PRIMARY KEY,
    feed_pos   TEXT,
    read_at    TIMESTAMPTZ,
    error      TEXT);
"""

_RULE = ("(current_setting('phixtra.system', true) = 'on' "
         "OR tenant_id::text = current_setting('phixtra.tenant_id', true))")

_ready = False


def ensure_tables():
    global _ready
    if _ready:
        return
    conn = get_db_connection()
    cur = conn.cursor()
    try:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute("SELECT pg_advisory_xact_lock(80301060)")      # two workers start at the same time
        cur.execute(DDL)
        for t in TABLES:
            cur.execute("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = %s::regclass", (t,))
            if not cur.fetchone()[0]:
                cur.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
                cur.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
            cur.execute("SELECT 1 FROM pg_policies WHERE schemaname = current_schema() AND tablename = %s "
                        "AND policyname = 'own_business'", (t,))
            if not cur.fetchone():
                cur.execute(f"CREATE POLICY own_business ON {t} USING {_RULE} WITH CHECK {_RULE}")
        # The HubSpot sign-ins made before this table existed. hubspot_links is left as it was.
        cur.execute("SELECT to_regclass('hubspot_links') IS NOT NULL")
        if cur.fetchone()[0]:
            cur.execute("SELECT set_config('phixtra.system', 'on', true)")
            cur.execute("""INSERT INTO connections (tenant_id, provider, account_id, account_name, scopes, access_enc,
                                  refresh_enc, expires_at, status, last_error, settings, connected_by, connected_at, updated_at)
                           SELECT tenant_id, 'hubspot', hub_id, hub_domain, scopes, access_enc, refresh_enc, expires_at,
                                  status, last_error, settings, connected_by, connected_at, updated_at
                             FROM hubspot_links ON CONFLICT (tenant_id) DO NOTHING""")
        conn.commit()
        _ready = True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()


def name_business(cur, tenant_id=None, system: bool = False):
    """Say on an open database connection which business is being worked on."""
    cur.execute("SELECT set_config('phixtra.tenant_id', %s, false), set_config('phixtra.system', %s, false)",
                ("" if tenant_id is None else str(int(tenant_id)), "on" if system else ""))


@contextlib.contextmanager
def db(tenant_id=None, system: bool = False):
    """(connection, cursor) that sees one business only. Saved at the end, undone on an error."""
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        name_business(cur, tenant_id, system)
        conn.commit()                       # so that a later rollback can't undo it
        yield conn, cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close(); conn.close()


# ── sync status ─────────────────────────────────────────────────────────────

def state(tenant_id: int) -> dict:
    with db(tenant_id) as (_, cur):
        cur.execute("SELECT sync_state FROM connections WHERE tenant_id=%s", (int(tenant_id),))
        r = cur.fetchone()
    return dict(r["sync_state"] or {}) if r else {}


class Ended(Exception):
    """The connection this work was started for has ended: disconnected, or signed in again."""


def set_state(tenant_id: int, link=None, **kw):
    """link = the connection the work was started for: nothing is written once that one has ended."""
    with db(tenant_id) as (_, cur):
        cur.execute("UPDATE connections SET sync_state = sync_state || %s WHERE tenant_id=%s"
                    + (" AND status <> 'disconnected' AND connected_at=%s" if link else ""),
                    (psycopg2.extras.Json(kw), int(tenant_id)) + ((link["connected_at"],) if link else ()))


# Work still to do is kept as a mark in sync_state until it has been done, so nothing is
# forgotten after a failure or a restart (25 Dec 2026):
#   needs_check     compare every product with the app again
#   needs_all       read every product in full again (the app has a new field)
#   needs_project   bring the copy into the business's products
PENDING = ("needs_check", "needs_all", "needs_project", "feed_problem")
_NOTHING_PENDING = " AND ".join(f"COALESCE(sync_state->>'{k}', 'false') = 'false'" for k in PENDING)


def new_mark() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds") + "|" + secrets.token_hex(4)


def mark(tenant_id: int, key: str) -> str:
    """The mark as it is now ('' = nothing to do). Read BEFORE doing the work, given to done()."""
    with db(tenant_id) as (_, cur):
        cur.execute("SELECT sync_state->>%s AS v FROM connections WHERE tenant_id=%s", (key, int(tenant_id)))
        r = cur.fetchone()
    return "" if not r or r["v"] in (None, "false") else r["v"]


def done(tenant_id: int, key: str, was: str, link=None):
    """The work is done. A mark set again in the meantime stays: that work is still to come."""
    if was:
        with db(tenant_id) as (_, cur):
            cur.execute("UPDATE connections SET sync_state = sync_state - %s WHERE tenant_id=%s AND sync_state->>%s = %s"
                        + (" AND connected_at=%s" if link else ""),
                        (key, int(tenant_id), key, was) + ((link["connected_at"],) if link else ()))


def clear_errors(tenant_id: int):
    """Syncing works again: the errors go, unless something is still to be done."""
    with db(tenant_id) as (_, cur):
        cur.execute("""UPDATE connections SET sync_state = sync_state || '{"error": null, "error_at": null, "errors": []}'::jsonb
                        WHERE tenant_id=%s AND """ + _NOTHING_PENDING, (int(tenant_id),))


def note_error(text: str, tenant_id=None):
    """A line for the sync status page (None = every connected business). Said once per
    problem; the list is emptied when syncing works again."""
    row = psycopg2.extras.Json([{"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "text": text[:300]}])
    same = psycopg2.extras.Json([{"text": text[:300]}])
    with db(tenant_id, system=tenant_id is None) as (_, cur):
        cur.execute("""UPDATE connections SET sync_state = sync_state
                              || jsonb_build_object('errors', COALESCE(sync_state->'errors', '[]'::jsonb) || %s::jsonb)
                        WHERE NOT COALESCE(sync_state->'errors', '[]'::jsonb) @> %s::jsonb AND """
                    + ("tenant_id=%s AND status <> 'disconnected'" if tenant_id is not None else "status='active'"),
                    (row, same) + ((int(tenant_id),) if tenant_id is not None else ()))


# ── structure ───────────────────────────────────────────────────────────────

def fields(tenant_id: int, object_type: str) -> list:
    """The business's own field list for an object, as last read from its app."""
    with db(tenant_id) as (_, cur):
        cur.execute("""SELECT name, label, type, field_type, group_name, options, is_custom, is_hidden
                         FROM field_definitions WHERE tenant_id=%s AND object_type=%s AND NOT removed
                        ORDER BY is_custom DESC, lower(label)""", (int(tenant_id), object_type))
        return [dict(r) for r in cur.fetchall()]


def save_structure(tenant_id: int, object_type: str, label: str, label_plural: str, defs: list, link=None) -> dict:
    """Store an object's definition. Returns {'new': [...], 'removed': [...]} field names."""
    tenant_id = int(tenant_id)
    with db(tenant_id) as (_, cur):
        if not _still_connected(cur, tenant_id, link, change=True):
            return {"new": [], "removed": []}
        cur.execute("SELECT name, label, options FROM field_definitions WHERE tenant_id=%s AND object_type=%s AND NOT removed",
                    (tenant_id, object_type))
        before = {r["name"]: (r["label"], r["options"]) for r in cur.fetchall()}
        have = set(before)
        cur.execute("""INSERT INTO object_definitions (tenant_id, object_type, label, label_plural) VALUES (%s,%s,%s,%s)
                       ON CONFLICT (tenant_id, object_type) DO UPDATE SET label=EXCLUDED.label,
                              label_plural=EXCLUDED.label_plural, updated_at=NOW()""",
                    (tenant_id, object_type, label, label_plural))
        psycopg2.extras.execute_values(cur, """
            INSERT INTO field_definitions (tenant_id, object_type, name, label, type, field_type, group_name, options,
                                           is_custom, is_hidden, display_order) VALUES %s
            ON CONFLICT (tenant_id, object_type, name) DO UPDATE SET label=EXCLUDED.label, type=EXCLUDED.type,
                   field_type=EXCLUDED.field_type, group_name=EXCLUDED.group_name, options=EXCLUDED.options,
                   is_custom=EXCLUDED.is_custom, is_hidden=EXCLUDED.is_hidden, display_order=EXCLUDED.display_order,
                   removed=FALSE, updated_at=NOW()""",
            [(tenant_id, object_type, d["name"], d["label"], d["type"], d["field_type"], d["group"],
              json.dumps(d["options"]), d["custom"], d["hidden"], d["order"]) for d in defs], page_size=500)
        now = {d["name"] for d in defs}
        gone = sorted(have - now)
        if gone:
            cur.execute("""UPDATE field_definitions SET removed=TRUE, updated_at=NOW()
                            WHERE tenant_id=%s AND object_type=%s AND name = ANY(%s)""", (tenant_id, object_type, gone))
        # Saved together with the new structure, so a failure or a restart after this can't lose the work.
        due = {}
        if before and before != {d["name"]: (d["label"], d["options"]) for d in defs}:
            due["needs_project"] = new_mark()
        if before and now - have:
            due["needs_all"] = new_mark()
        if due:
            cur.execute("UPDATE connections SET sync_state = sync_state || %s WHERE tenant_id=%s",
                        (psycopg2.extras.Json(due), tenant_id))
    return {"new": sorted(now - have), "removed": gone}


# ── records ─────────────────────────────────────────────────────────────────

def clock(tenant_id: int):
    """The database's time: taken BEFORE reading from the app, given to save_records."""
    with db(tenant_id) as (_, cur):
        cur.execute("SELECT clock_timestamp() AS t")
        return cur.fetchone()["t"]


def save_records(tenant_id: int, object_type: str, rows: list, read_at, link=None) -> list:
    """rows = [{id, data, modified_at, deleted}]. A record that was written again after
    read_at is left alone (what is stored is newer). Returns the ids written."""
    if not rows:
        return []
    with db(tenant_id) as (_, cur):
        if not _still_connected(cur, tenant_id, link):
            return []
        got = psycopg2.extras.execute_values(cur, """
            INSERT INTO records (tenant_id, object_type, external_id, data, modified_at, deleted, updated_at) VALUES %s
            ON CONFLICT (tenant_id, object_type, external_id) DO UPDATE SET
                   data = CASE WHEN EXCLUDED.deleted THEN records.data ELSE EXCLUDED.data END,
                   modified_at = COALESCE(EXCLUDED.modified_at, records.modified_at),
                   deleted = EXCLUDED.deleted, updated_at = EXCLUDED.updated_at
             WHERE records.updated_at <= %s
            RETURNING external_id""".replace("WHERE records.updated_at <= %s",
                                             "WHERE records.updated_at <= " + cur.mogrify("%s", (read_at,)).decode()),
            [(int(tenant_id), object_type, str(r["id"]), json.dumps(r.get("data") or {}), r.get("modified_at"),
              bool(r.get("deleted"))) for r in rows],
            template="(%s,%s,%s,%s,%s,%s,clock_timestamp())", page_size=200, fetch=True)
    return [r["external_id"] for r in got]


def known(tenant_id: int, object_type: str) -> dict:
    """{id: (modified_at, deleted)} of every stored record."""
    with db(tenant_id) as (_, cur):
        cur.execute("SELECT external_id, modified_at, deleted FROM records WHERE tenant_id=%s AND object_type=%s",
                    (int(tenant_id), object_type))
        return {r["external_id"]: (r["modified_at"], r["deleted"]) for r in cur.fetchall()}


def records(tenant_id: int, object_type: str, ids=None) -> list:
    with db(tenant_id) as (_, cur):
        cur.execute("SELECT external_id, data, deleted, modified_at FROM records WHERE tenant_id=%s AND object_type=%s"
                    + (" AND external_id = ANY(%s)" if ids is not None else ""),
                    (int(tenant_id), object_type) + ((list(ids),) if ids is not None else ()))
        return [dict(r) for r in cur.fetchall()]


def count(tenant_id: int, object_type: str) -> int:
    with db(tenant_id) as (_, cur):
        cur.execute("SELECT COUNT(*) AS n FROM records WHERE tenant_id=%s AND object_type=%s AND NOT deleted",
                    (int(tenant_id), object_type))
        return cur.fetchone()["n"]


def _wipe(cur, tenant_id: int):
    for t in ("record_links", "match_data", "records", "field_definitions", "object_definitions"):
        cur.execute(f"DELETE FROM {t} WHERE tenant_id=%s", (int(tenant_id),))


def end_connection(tenant_id: int):
    """The business disconnected its app: PhiXtra's copy and its access go at once (25 Dec 2026).
    UK GDPR Article 28(3)(g): the data is deleted when the service it was held for ends.
    It is no longer where the products come from: after connecting again an admin confirms the fields again."""
    with db(tenant_id) as (_, cur):
        cur.execute("""UPDATE connections SET status='disconnected', access_enc=NULL, refresh_enc=NULL, expires_at=NULL,
                              last_error=NULL, updated_at=NOW(),
                              sync_state = jsonb_build_object('disconnected_at', NOW()),
                              settings = settings - 'items_synced_at' - 'items_count' - 'products_from' - 'field_map_at'
                                         - 'field_map_by' - 'go_live_waiting' - 'sync'
                        WHERE tenant_id=%s""", (int(tenant_id),))
        _wipe(cur, tenant_id)


def _still_connected(cur, tenant_id: int, link=None, change: bool = False) -> bool:
    """Held until this save ends: an update already running can't write a copy back after a disconnect.
    With link: only while that same connection is the one in use (Ended otherwise), so an update
    for an old account can't write into a new one."""
    cur.execute("SELECT connected_at FROM connections WHERE tenant_id=%s AND status <> 'disconnected' "
                + ("FOR UPDATE" if change else "FOR SHARE"), (int(tenant_id),))
    r = cur.fetchone()
    if link and (not r or r["connected_at"] != link["connected_at"]):
        raise Ended()
    return bool(r)
