"""Fails when a wording the code depends on no longer matches. No AI calls, changes nothing.
Run: cd /srv/phixtra/ai-backend && sudo -u phixtra-svc venv/bin/python /srv/phixtra/ai-backend/tests/test_wording.py"""
import inspect, os, re, sys
sys.path.insert(0, "/srv/phixtra/ai-backend"); os.chdir("/srv/phixtra/ai-backend")
from dotenv import load_dotenv; load_dotenv("/srv/phixtra/ai-backend/.env")
bad = 0
def ok(name, cond, more=""):
    global bad; bad += not cond; print(("PASS " if cond else "FAIL ") + name + ("" if cond else "  " + str(more)[:300]))

import rfq_note, quote_process, guardrail, handoff, customer_hold, photo_fit, ask_email, one_instruction
src = lambda m: open(m.__file__, encoding="utf-8").read()

# 1. the first words quote_process takes from the made-to-order lines
want = re.findall(r'\bg\(\s*"((?:[^"\\]|\\.)+)"', src(quote_process))
ok("quote_process looks up made-to-order lines", len(want) >= 5, want)
lines = [l for l in rfq_note.GENERAL.split("\n")]
for w in want:
    ok(f"made-to-order line: {w[:60]}", any(l.lstrip("- ").startswith(w.lstrip("- ")) for l in lines), "not found in rfq_note.GENERAL")
# 2. a customer on hold is never promised a time: the real text goes through the real function
qp = re.sub(r'"\s*\n\s*f?"', "", src(quote_process) + open("lead_qualify_ai.py", encoding="utf-8").read())
sent = "THIS CUSTOMER'S QUOTATION: it has been handed to Ada, who is preparing the quotation. If they ask about it, say it is being prepared and will be sent to them by 3 pm tomorrow. You may"
ok("on hold: the promised time is taken out (after the request)", "3 pm" not in customer_hold.without_time(sent) and "who is preparing the quotation. If they ask about it, say it is being prepared and will be sent to them" in qp)
one = re.search(r"tell them, in their language, that you are preparing their quotation.*?This is not a hand-over", quote_process.build.__doc__ or "" , re.S) or re.search(r"tell them, in their language, that you are preparing their quotation.*?This is not a hand-over", qp, re.S)
ok("on hold: the promised time is taken out (while collecting)", bool(one) and "preparing their quotation" not in customer_hold.without_time(re.sub(r"\s+", " ", one.group(0) if one else "")))
# 3. labels
for lab, mods in (("PRODUCT NOTE —", ("rfq_note.py", "guardrail.py")), ("PRICE FROM THE PRICE RULES —", ("guardrail.py",)),
                  ("[HANDOFF RULES — READ CAREFULLY]", ("handoff.py",)), ("<<<TEAM_REPLY>>>", ("guardrail.py",))):
    for m in mods: ok(f"label {lab} in {m}", lab in open(m, encoding="utf-8").read())
wr = "".join(open(f, encoding="utf-8").read() for f in os.listdir(".") if f.endswith(".py"))
ok("label PRICE FROM THE PRICE RULES written and read", wr.count("PRICE FROM THE PRICE RULES —") >= 2)
# 4. lines guardrail takes out because they clash
clash = [(n, getattr(guardrail, n)) for n in dir(guardrail) if n.startswith("_CLASH")]
ok("guardrail has its clash lists", bool(clash))
import about_business_prompt
hay = "\n".join([src(handoff), src(about_business_prompt), src(one_instruction), open("main.py", encoding="utf-8").read(), wr,
                 open("/srv/phixtra/api-key-manager/email_channel.py", encoding="utf-8").read()])
flat = re.sub(r'"\s*\n\s*f?r?"', "", hay).replace('\\"', '"').replace("\\n", "\n").replace("\\'", "'")
for n, v in clash:
    for old in (list(v.keys()) if isinstance(v, dict) else [x[0] if isinstance(x, (tuple, list)) else x for x in (v if isinstance(v, (list, tuple)) else [v])]):
        if isinstance(old, str) and old.strip():
            # counted without guardrail's own copy
            ok(f"{n}: {old.strip()[:70]}", flat.count(old.strip()) >= 2, "no longer written anywhere")
# 5. no sketch offered anywhere
for f in ("rfq_note.py", "quote_process.py"):
    ok(f"{f}: no 'photo or sketch'", "photo or sketch" not in open(f, encoding="utf-8").read())
# 6. step 4 (31 Dec 2026): list prices only, special prices handed over, the business's own out-of-stock reply
import customer_identity, handover_standard, unavailable
ok("part 7 hands over a special price", "- asks for a discount, a price match, a special price or their account price" in src(handoff))
ok("account line for everyone", "If they ask for a special price, set " in customer_identity.LINE and "Give list prices" in customer_identity.LINE)
ok("always-on rule has the special price", any("a price match or a special price" in r for r in handover_standard.rules()))
ok("both copies of the always-on rules are the same", src(handover_standard) == open("/srv/phixtra/api-key-manager/handover_standard.py", encoding="utf-8").read())
ok("out of stock: part 3 and the reply check use the same words", "marked out of stock" in src(about_business_prompt) and "OUT OF STOCK AT THE MOMENT" in src(guardrail) and "stock_reply" in src(unavailable))
print("\n" + ("ALL PASS" if not bad else f"{bad} FAILED")); sys.exit(bool(bad))
