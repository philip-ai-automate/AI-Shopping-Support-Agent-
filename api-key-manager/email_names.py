"""email_names.py — the customer's name on an email (10 Dec 2026).

An email's "From" name is the ACCOUNT's name (e.g. a shared or someone else's
Gmail), not always the person writing. Approved fix:
1 The email is signed with a name → that name (greeting + saved customer name).
  The account name is kept when it is the same person (same first name).
2 No signature → the account name, as before.
3 A name all in capitals (or all small letters) is written normally: PHILIP → Philip.
Only clear signatures count; anything unsure falls back to the account name.
"""
import re

_SIGNOFF = re.compile(
    r"^(?:(?:kind|best|warm|warmest|many|with)\s+)?(?:regards|wishes|thanks|thank you|thanks again|cheers|"
    r"sincerely|respectfully|best|yours(?:\s+(?:sincerely|faithfully|truly))?|br|kr)\s*[,.!]?$", re.I)
_DEVICE = re.compile(r"^(?:sent from|get outlook|sent via|sent with)\b", re.I)
_NOT_NAME = {"sent", "iphone", "android", "team", "sales", "ltd", "limited", "inc", "llc", "plc", "company", "co",
             "department", "support", "office", "customer", "customers", "service", "services", "manager",
             "director", "regards", "thanks", "thank", "you", "the", "from", "my", "of", "and", "for", "to",
             "dear", "hello", "hi", "best", "kind", "group", "procurement", "purchasing", "admin", "info",
             "accounts", "enquiries", "management", "solutions", "international", "global", "trading"}
_WORD = re.compile(r"^[A-ZÀ-Þ][a-zà-ÿ'’\-]+$|^[A-ZÀ-Þ]\.$|^[A-ZÀ-Þ][A-ZÀ-Þ'’\-]+$")


def tidy(name: str) -> str:
    """PHILIP IBEKWE → Philip Ibekwe; mixed case (McDonald) stays as written."""
    n = " ".join((name or "").split())
    letters = [c for c in n if c.isalpha()]
    if letters and (all(c.isupper() for c in letters) or all(c.islower() for c in letters)):
        n = n.title().replace("’S ", "’s ").replace("'S ", "'s ")
    return n


def _name_like(line: str, words_min: int) -> bool:
    if not line or len(line) > 40 or any(ch.isdigit() for ch in line) or "@" in line or "/" in line:
        return False
    words = line.rstrip(",.").split()
    if not (words_min <= len(words) <= 4):
        return False
    return all(_WORD.match(w) and w.lower().strip(".'’") not in _NOT_NAME for w in words)


def signed_name(body: str) -> str:
    """The name the email is signed with, or '' when not clear."""
    lines = [l.strip() for l in (body or "").splitlines() if l.strip()]
    while lines and _DEVICE.match(lines[-1]):
        lines.pop()
    tail = lines[-8:]
    # A sign-off line ("Kind regards,") followed by a name line.
    for i in range(len(tail) - 1, -1, -1):
        if _SIGNOFF.match(tail[i]) and i + 1 < len(tail):
            cand = tail[i + 1].rstrip(",.")
            return cand if _name_like(cand, 1) else ""
    # No sign-off: the very last line is a full name (two words or more) after a sentence.
    if len(tail) >= 2 and _name_like(tail[-1], 2) and re.search(r"[.!?:]$", tail[-2]):
        return tail[-1].rstrip(",.")
    return ""


def best(account_name: str, body: str) -> str:
    """The name to greet and save for this email."""
    acct = tidy(account_name or "") if account_name and "@" not in account_name else ""
    signed = tidy(signed_name(body))
    if not signed:
        return acct
    if acct and acct.split()[0].lower() == signed.split()[0].lower():
        return acct if len(acct.split()) >= len(signed.split()) else signed   # same person: the fuller name
    return signed
