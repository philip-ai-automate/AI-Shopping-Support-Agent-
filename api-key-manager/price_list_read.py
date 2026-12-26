"""price_list_read.py — reading a business's own product list (23 Dec 2026).

One price reader for the uploaded Excel/CSV list, Excel on OneDrive and Google
Sheets, and the CSV reader for files saved by Excel. A price that isn't clear
is None (Price on request), never a guess: "10-12" is not 1012, "1,50" is not 150.
"""
import csv
import io
import re

# A number, with , . ' or a space inside it, not part of a word or code (m2, HB-M8).
_NUM = re.compile(r"(?<![A-Za-z\d.,])\d+(?:[.,'’ \u00a0\u202f]\d+)*")
# Straight after the number: pence, thousands, per cent = not a plain price.
_NOT_PLAIN = re.compile(r"\s?(?:%|p\b|k\b|c\b|m\b|pence\b)", re.I)


def _number(t: str):
    """'1,250.00' '1.250,00' '1 250' '1,50' '0.42' → float, or None when the marks make no sense."""
    t = re.sub(r"['’ \u00a0\u202f]", " ", t)
    if " " in t:
        if not re.fullmatch(r"\d{1,3}(?: \d{3})+(?:[.,]\d{1,2})?", t):
            return None
        t = t.replace(" ", "")
    if "," in t and "." in t:
        dec = "," if t.rfind(",") > t.rfind(".") else "."
        whole, _, part = t.rpartition(dec)
        other = "." if dec == "," else ","
        if dec in whole or not re.fullmatch(r"\d{1,3}(?:%s\d{2,3})*" % re.escape(other), whole):
            return None
        return float(whole.replace(other, "") + "." + part)
    if "," in t:
        if re.fullmatch(r"\d+,\d{1,2}", t) or re.fullmatch(r"0,\d+", t):
            return float(t.replace(",", "."))               # 1,50 = 1.50
        if re.fullmatch(r"\d{1,3}(?:,\d{2,3})*,\d{3}", t):
            return float(t.replace(",", ""))                # 1,250 = 1250
        return None
    if t.count(".") > 1:
        return float(t.replace(".", "")) if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", t) else None
    return float(t)


def read_price(v):
    """The price in one cell, or None: empty, POA, a range, two prices, a minus price, 0."""
    t = str(v if v is not None else "").strip()
    if not t:
        return None
    if re.fullmatch(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", t):   # a plain Excel number
        n = float(t)
        return n if n > 0 else None
    found = list(_NUM.finditer(t))
    if len(found) != 1:
        return None
    m = found[0]
    before, after = t[:m.start()], t[m.end():]
    if re.search(r"[-−–(]\s*(?:[£$€₦]|[A-Z]{3})?\s*$", before) or _NOT_PLAIN.match(after):
        return None
    n = _number(m.group(0))
    return n if n and n > 0 else None


def read_csv(data: bytes) -> list:
    """Rows of a CSV as {column name in small letters: text}. Handles Excel's own
    ways of saving: UTF-8 or Windows letters (£ é), Unicode text, and commas,
    semicolons or tabs between columns."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    if "\x00" in text:
        raise ValueError("not a CSV file")
    first = re.match(r"sep=(.)\r?\n", text)
    if first:
        delim, text = first.group(1), text[first.end():]
    else:
        head = re.sub(r'"[^"]*"', "", text.lstrip("\r\n").split("\n", 1)[0])
        delim = max(",;\t", key=head.count) if any(d in head for d in ",;\t") else ","
    rows = [r for r in csv.reader(io.StringIO(text, newline=""), delimiter=delim) if any(c.strip() for c in r)]
    if len(rows) < 2:
        return []
    heads = [h.strip().lower() for h in rows[0]]
    return [{h: (r[i] if i < len(r) else "") for i, h in enumerate(heads) if h} for r in rows[1:]]
