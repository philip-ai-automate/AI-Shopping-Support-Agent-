"""Ask PhiXtra: the automatic check (29 Dec 2026).

Runs every few minutes. When any portal page changed since the last run it:
  1. reads every page again, so the running portal uses the new list at once;
  2. notes what was added, moved or removed;
  3. checks that every field, section and button on every page can still be found.
No AI is used, so it costs nothing. Results are kept in ask_phixtra_checks.
  python ask_phixtra_check.py          only when something changed
  python ask_phixtra_check.py --now    always"""
import json
import sys

import psycopg2.extras

import ask_phixtra as A
from db import get_db_connection

KINDS = ("Fields", "Sections", "Buttons")


def not_findable(pages: dict) -> tuple:
    """(how many were checked, [those that lead to no page showing them])"""
    seen, missing = set(), []
    for pg in pages.values():
        for kind, text in pg["items"]:
            q = A._words(text)
            if kind not in KINDS or not 2 <= len(q) <= 9 or text in seen:
                continue
            seen.add(text)
            if not any(text in p["text"] for p in A._relevant(pages, text, "")):
                missing.append({"page": pg["path"], "kind": kind, "text": text[:160]})
    return len(seen), missing


def where(pages: dict) -> dict:
    out = {}
    for pg in pages.values():
        for kind, text in pg["items"]:
            if kind in ("Fields", "Sections"):
                out.setdefault(text[:160], set()).add(pg["path"])
    return out


def changes(old: dict, new: dict) -> list:
    out = []
    for t in sorted(set(old) | set(new)):
        a, b = set(old.get(t, ())), new.get(t, set())
        if a != b:
            out.append({"text": t, "what": "added" if not a else "removed" if not b else "moved",
                        "from": sorted(a - b), "to": sorted(b - a)})
    return out


def ensure_table(cur):
    cur.execute("""CREATE TABLE IF NOT EXISTS ask_phixtra_checks (
        id BIGSERIAL PRIMARY KEY, at TIMESTAMPTZ NOT NULL DEFAULT NOW(), sig TEXT NOT NULL,
        pages INTEGER NOT NULL, checked INTEGER NOT NULL, missing JSONB NOT NULL, changes JSONB NOT NULL, places JSONB NOT NULL)""")
    # ran_at: the last time it looked, also when nothing had changed. error: the last run didn't finish.
    cur.execute("""SELECT 1 FROM information_schema.columns WHERE table_name = 'ask_phixtra_checks' AND column_name = 'ran_at'""")
    if not cur.fetchone():
        cur.execute("ALTER TABLE ask_phixtra_checks ADD COLUMN IF NOT EXISTS ran_at TIMESTAMPTZ, ADD COLUMN IF NOT EXISTS error TEXT")


def main():
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    ensure_table(cur)
    conn.commit()
    try:
        check(conn, cur)
    except Exception as e:
        conn.rollback()
        cur.execute("""UPDATE ask_phixtra_checks SET error = %s, ran_at = NOW()
                        WHERE id = (SELECT MAX(id) FROM ask_phixtra_checks)""", (f"{type(e).__name__}: {e}"[:500],))
        if not cur.rowcount:
            cur.execute("""INSERT INTO ask_phixtra_checks (sig, pages, checked, missing, changes, places, ran_at, error)
                           VALUES ('', 0, 0, '[]', '[]', '{}', NOW(), %s)""", (f"{type(e).__name__}: {e}"[:500],))
        conn.commit()
        raise


def check(conn, cur):
    cur.execute("SELECT id, sig, places, error FROM ask_phixtra_checks ORDER BY id DESC LIMIT 1")
    last = cur.fetchone()
    if last and last["sig"] == A._sig() and "--now" not in sys.argv and not last["error"]:
        cur.execute("UPDATE ask_phixtra_checks SET ran_at = NOW() WHERE id = %s", (last["id"],))
        conn.commit()
        return
    # Only when something changed: it is slow to load. The portal's own background jobs (reminders, syncs)
    # must not run a second time from here, so nothing may start in the background while it loads.
    import threading
    threading.Thread.start = lambda self: None
    import portal_app
    with portal_app.app.test_request_context():
        pages = A.portal_map()
        n, missing = not_findable(pages)
    new = where(pages)
    diff = changes(last["places"], new) if last and last["places"] else []
    cur.execute("""INSERT INTO ask_phixtra_checks (sig, pages, checked, missing, changes, places, ran_at) VALUES (%s,%s,%s,%s,%s,%s,NOW())""",
                (A._MAP["sig"], len(pages), n, json.dumps(missing), json.dumps(diff), json.dumps({k: sorted(v) for k, v in new.items()})))
    conn.commit()
    print(f"Ask PhiXtra check: {len(pages)} pages, {n} fields, sections and buttons, {len(missing)} not findable, {len(diff)} changes")
    for m in missing[:20]:
        print("  not findable:", m["page"], "|", m["text"])


if __name__ == "__main__":
    main()
