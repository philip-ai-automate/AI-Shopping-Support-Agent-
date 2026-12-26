"""quote_by_hand.py — RFQ Agent › New request (26 Dec 2026, mock-up VZKJdNtoNSPKM3gGzSdVKB): a request that came by
phone or in person. The buyer's own words, photos and lists are read into lines, so your AI Agent can draft from them."""
import io
import uuid

import psycopg2.extras

from db import get_db_connection

MAX_FILES, MAX_FILE = 10, 10 * 1024 * 1024
MAX_ROWS = 1000          # the most lines one quotation holds (quote_requests.MAX_LINES)
PART = 25                # lines read in one go; a longer list is read in parts at the same time
LISTS = ("pdf", "docx", "xlsx", "csv", "txt")
ACCEPT = "image/*,.heic," + ",".join("." + e for e in LISTS)


def _list_text(ext: str, data: bytes) -> str:
    """The words in a list or document."""
    if ext == "pdf":
        from pypdf import PdfReader
        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
    if ext == "docx":
        from docx import Document
        d = Document(io.BytesIO(data))
        return "\n".join([p.text for p in d.paragraphs] + ["\t".join(c.text for c in r.cells) for t in d.tables for r in t.rows])
    if ext == "xlsx":
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        return "\n".join("\t".join("" if v is None else str(v) for v in row) for ws in wb.worksheets
                         for row in ws.iter_rows(values_only=True) if any(v is not None for v in row))
    for enc in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def from_words(tenant_id: int, words: str, products: dict) -> list:
    """The products and quantities in the buyer's words, as request lines."""
    import lead_qualify as LQ
    import quote_requests as QR
    import rfq_agent
    from concurrent.futures import ThreadPoolExecutor
    s, rows = LQ.settings(tenant_id), [x for x in words.split("\n") if x.strip()]
    parts = ["\n".join(rows[k:k + PART]) for k in range(0, len(rows), PART)]

    def one(text):
        text = "Please send us a quotation for these.\n" + text      # it is a request: a bare list counts too
        for go in (1, 2):
            try:
                r = LQ.read(tenant_id, "email", text, s)
                if r:
                    return r.get("items") or []
            except Exception as e:
                print(f"⚠️ quote_by_hand part ({go}):", e)
        raise RuntimeError("part of the list couldn't be read")       # never a list with lines missing
    if len(parts) > 1:           # what the list says at its top (heading, columns) goes with every part
        parts = [parts[0]] + [f"(More lines of the same list. It started with: {rows[0][:200]})\n{p}" for p in parts[1:]]
    with ThreadPoolExecutor(max_workers=8) as ex:
        items = [i for got in ex.map(one, parts) for i in got]
    lines = QR.lines_from_items(items, products)
    if rfq_agent.allowed(tenant_id):
        rfq_agent.apply_to_lines(tenant_id, lines, items)
    return lines


def read_files(tenant_id: int, files, who: str) -> dict:
    """{"words": [text of each list], "photos": the photo set's id or None, "problems": [...]}"""
    import photo_intake as PI
    out, key = {"words": [], "photos": None, "problems": []}, "request:" + uuid.uuid4().hex
    files = [f for f in files if f and f.filename]
    if len(files) > MAX_FILES:
        out["problems"].append(f"Only the first {MAX_FILES} files were used.")
    for f in files[:MAX_FILES]:
        data, name = f.read(MAX_FILE + 1), f.filename
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if len(data) > MAX_FILE:
            out["problems"].append(f"{name} is over 10 MB, so it wasn\u2019t used.")
        elif ext in LISTS:
            try:
                text = _list_text(ext, data).strip()
            except Exception as e:
                print("⚠️ quote_by_hand list:", e)
                text = ""
            if text:
                rows = [x for x in text.split("\n") if x.strip()]
                if len(rows) > MAX_ROWS:
                    out["problems"].append(f"{name} has {len(rows):,} lines. Only the first {MAX_ROWS:,} were read.")
                out["words"].append(f"From {name}:\n" + "\n".join(rows[:MAX_ROWS]))
            else:
                out["problems"].append(f"No words could be read in {name}. If it\u2019s a scan, add it as a photo.")
        else:
            got = PI.add_photo(tenant_id, "manual", key, name, data, customer_ref=who)
            if got.get("ok") and got.get("kept"):
                out["photos"] = got["enquiry_id"]
            else:
                out["problems"].append(f"{name} wasn\u2019t added: {got.get('problem') or 'too many photos'}.")
    return out


def from_photos(tenant_id: int, enquiry_id: int, products: dict) -> list:
    """What your AI Agent sees in the photos, as request lines. Nobody is asked anything: what isn't sure
    stays on the line for the salesperson."""
    import photo_intake as PI
    import quote_requests as QR
    enq = PI.close(enquiry_id) or PI.enquiry(enquiry_id)
    if not enq or enq.get("unread_quota"):
        return []
    reading = PI.reading(enq)
    if not reading:
        return []
    try:
        fit = PI._fit_call(tenant_id, "start", reading=reading, timeout=30).get("fit") or {}
        for it in fit.get("items") or []:                 # nobody to ask: the salesperson settles these
            if it.get("state") == "open":
                it["state"] = "manual" if it.get("options") else "team"
            elif it.get("state") == "unmatched":
                it["state"] = "team"
        lines = PI._fit_call(tenant_id, "lines", fit=fit, timeout=30).get("lines") or []
    except Exception as e:
        print("⚠️ quote_by_hand photos:", e)
        return []
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("UPDATE photo_enquiries SET fit=%s, fit_seq=reading_seq, fit_status='done' WHERE id=%s",
                    (psycopg2.extras.Json(fit), int(enquiry_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return QR.photo_rows([dict(ln, enquiry_id=int(enquiry_id)) for ln in lines], products)


def link_photos(enquiry_id: int, request_id: int) -> None:
    conn = get_db_connection(); cur = conn.cursor()
    try:
        cur.execute("UPDATE photo_enquiries SET quote_request_id=%s, status='quoted' WHERE id=%s", (int(request_id), int(enquiry_id)))
        conn.commit()
    finally:
        cur.close(); conn.close()
    try:
        import i2q_billing
        i2q_billing.count(enquiry_id)
    except Exception as e:
        print("⚠️ quote_by_hand count:", e)


def join(typed: list, read: list, most: int) -> list:
    """The typed lines first; a product already typed isn't added again."""
    key = lambda ln: (ln.get("product_id") or (ln.get("name") or "").strip().lower(), ln.get("variant_id"))   # noqa: E731
    have = {key(ln) for ln in typed}
    have |= {(k[0], None) for k in have}
    out = list(typed)
    for ln in read:
        if key(ln) not in have:
            have.add(key(ln)); out.append(ln)
    return out[:most]
