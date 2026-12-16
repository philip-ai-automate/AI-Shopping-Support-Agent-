"""fit_read_job.py — nightly: your AI Agent reads fit details from product text
that changed, for every business with photo enquiries on (Image to Quotation,
13 Dec 2026). Only values printed in the text are kept; typed values are never
replaced.      venv/bin/python fit_read_job.py"""
import os, sys
os.chdir(os.path.dirname(os.path.abspath(__file__))); sys.path.insert(0, ".")
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
from db import get_db_connection
import photo_enquiries as pe

conn = get_db_connection(); cur = conn.cursor()
cur.execute("""SELECT t.id FROM tenants t JOIN plans p ON p.id = t.plan_id
                WHERE p.feat_visual_match AND t.status <> 'cancelled'""")
ids = [r[0] for r in cur.fetchall()]; cur.close(); conn.close()
for tid in ids:
    try:
        n, f = pe.fill_for_tenant(tid, limit=500)
        print(f"business {tid}: read {n} products, {f} details added or updated")
    except Exception as e:
        print(f"business {tid}: {e}")
