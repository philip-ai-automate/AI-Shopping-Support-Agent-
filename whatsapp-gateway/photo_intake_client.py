"""
photo_intake_client.py — the gateway's side of the photo intake (Image to
Quotation phase 2, 13 Dec 2026). Photos go to the portal's one intake
(api-key-manager/photo_intake.py, /internal/photo-intake/*), which keeps
them like Inbox files.

No timers or rules (Philip's decision 13 Dec): after photos arrive the AI
decides to ask "have you sent all the photos?", stay quiet or go ahead; the
customer's reply is read by the AI (answer()).
"""
import os

import httpx

_BASE = os.getenv("PORTAL_INTERNAL_URL", "http://127.0.0.1:5055").rstrip("/")


def _headers():
    return {"Authorization": "Bearer " + os.getenv("PHIXTRA_INTERNAL_TOKEN", "")}


async def intake_on(tenant_id: int) -> dict:
    """{on, max_photos}; off when the portal can't be reached."""
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.post(_BASE + "/internal/photo-intake/on", json={"tenant_id": int(tenant_id)},
                             headers=_headers())
            if r.status_code == 200:
                return r.json()
    except Exception as e:
        print(f"⚠️ [PHOTO INTAKE] on check tenant={tenant_id}: {str(e)[:120]}")
    return {"on": False}


async def add(tenant_id: int, channel: str, conv_key: str, filename: str, data: bytes,
              customer_ref: str = "", source_ref: str = "", caption: str = "", decide: bool = True) -> dict:
    try:
        async with httpx.AsyncClient(timeout=150) as c:      # decide (~40 s) + reading the photos (70 s)
            r = await c.post(_BASE + "/internal/photo-intake/add", headers=_headers(),
                             data={"tenant_id": str(int(tenant_id)), "channel": channel, "conv_key": conv_key,
                                   "customer_ref": customer_ref or "", "source_ref": source_ref or "",
                                   "caption": caption or "", "decide": "1" if decide else "0"},
                             files={"file": (filename or "photo.jpg", data, "application/octet-stream")})
            return r.json() if r.status_code == 200 else {"ok": False, "problem": f"portal {r.status_code}"}
    except Exception as e:
        print(f"⚠️ [PHOTO INTAKE] add tenant={tenant_id}: {str(e)[:120]}")
        return {"ok": False, "problem": "portal unreachable"}


async def answer(tenant_id: int, channel: str, conv_key: str, text: str) -> dict:
    """The customer wrote: if a set of photos waits for "have you sent them all?",
    the AI reads the reply. {awaiting: False} or {awaiting: True, outcome, note}."""
    try:
        async with httpx.AsyncClient(timeout=150) as c:
            r = await c.post(_BASE + "/internal/photo-intake/answer", headers=_headers(),
                             json={"tenant_id": int(tenant_id), "channel": channel, "conv_key": conv_key,
                                   "text": (text or "")[:1000]})
            return r.json() if r.status_code == 200 else {"awaiting": False}
    except Exception as e:
        print(f"⚠️ [PHOTO INTAKE] answer tenant={tenant_id}: {str(e)[:120]}")
        return {"awaiting": False}



async def due() -> list:
    try:
        async with httpx.AsyncClient(timeout=240) as c:      # up to 2 carry-ons, each reads its photos
            r = await c.post(_BASE + "/internal/photo-intake/due", json={}, headers=_headers())
            if r.status_code == 200:
                return (r.json() or {}).get("due") or []
    except Exception as e:
        print(f"⚠️ [PHOTO INTAKE] nudge check: {str(e)[:120]}")
    return []


async def followups_once() -> int:
    """Send each nudge / carry-on that's due (WhatsApp, Messenger). Returns how many."""
    sent = 0
    for d in await due():
        try:
            tid, key = int(d["tenant_id"]), d.get("conv_key") or ""
            if d["channel"] == "whatsapp" and key.startswith("wa:"):
                pnid, phone = key[3:].split(":", 1)
                from tenant_router import get_tenant_by_phone_number_id
                tenant = get_tenant_by_phone_number_id(pnid)
                if not tenant or int(tenant["tenant_id"]) != tid:
                    continue
                import meta_webhook
                await meta_webhook._photo_reply_wa(d, tid, tenant["phixtra_api_key"], pnid, tenant["access_token"],
                                                   phone, f"wa-meta-{pnid}-{phone}",
                                                   "(The customer hasn't replied yet.)")
                sent += 1
            elif d["channel"] == "messenger" and key.startswith("fb:"):
                page_id, psid = key[3:].split(":", 1)
                import messenger_ai
                messenger_ai.start(tid, page_id, psid, "(The customer hasn't replied yet.)", False,
                                   photo_note=d.get("note") or "", photo_extra=d)
                sent += 1
            print(f"   [PHOTO INTAKE] {d['action']} sent enquiry={d['enquiry_id']} ({d['channel']})")
        except Exception as ex:
            print(f"⚠️ [PHOTO INTAKE] {d.get('action')} enquiry={d.get('enquiry_id')}: {ex}")
    return sent


async def followup_loop(every: int = 60) -> None:
    import asyncio
    while True:
        await asyncio.sleep(every)
        try:
            await followups_once()
        except Exception as e:
            print(f"⚠️ [PHOTO INTAKE] nudge loop: {e}")
