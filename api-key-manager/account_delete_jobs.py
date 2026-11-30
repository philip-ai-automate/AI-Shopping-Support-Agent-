"""Owner-asked account deletes — hourly job (account_delete.py).

  cd /root/phixtra-app/api-key-manager && ./venv/bin/python3 account_delete_jobs.py

Sends the reminder 3 days before, and deletes each business whose 14 days
are up. Not linked to the Inactive accounts switch: the owner asked.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import account_delete as ad


def run():
    now = datetime.now(timezone.utc)
    done = 0
    for r in ad.due():
        try:
            if r["delete_on"] <= now:
                ad.delete_now(r)
                print(f"account_delete: deleted tenant {r['tenant_id']}")
                done += 1
            elif not r["reminded_at"] and r["delete_on"] - now <= timedelta(days=ad.REMIND_DAYS):
                ad.remind(r)
                print(f"account_delete: reminded tenant {r['tenant_id']}")
                done += 1
        except Exception as e:
            print(f"⚠️ account_delete tenant {r['tenant_id']}: {e}")
    if done:
        print(f"account_delete: {done} actions at {now.isoformat(timespec='seconds')}")


if __name__ == "__main__":
    run()
