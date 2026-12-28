"""reply_count.py — every AI Agent reply is counted (28 Dec 2026).

usage_events holds one row for each reply; the plan's monthly limit is counted from it. Its list of key types had only
'paid' and 'trial', so the row of a business with a 'whatsapp' key (api_keys allows all three) was refused and its
replies were never counted. Replies from before this change are not added afterwards.
"""
from db import get_db_connection


def ensure_key_types():
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("""SELECT pg_get_constraintdef(oid) FROM pg_constraint
                        WHERE conrelid='usage_events'::regclass AND conname='usage_events_key_type_check'""")
        r = cur.fetchone()
        if r and "'whatsapp'" not in r[0]:
            cur.execute("SET LOCAL lock_timeout = '3s'")
            cur.execute("""ALTER TABLE usage_events DROP CONSTRAINT usage_events_key_type_check,
                             ADD CONSTRAINT usage_events_key_type_check CHECK (key_type IN ('paid', 'trial', 'whatsapp'))""")
        conn.commit()
    except Exception as e:
        conn.rollback(); print("⚠️ reply_count migration error:", e)
    finally:
        cur.close(); conn.close()
