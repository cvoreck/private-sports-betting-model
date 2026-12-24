"""Read-only production campaign summary; never export raw rows or print IDs."""
import json
import os
from archive_campaign import build_plan,summary

def main():
    import psycopg
    from psycopg.rows import dict_row
    try:
        with psycopg.connect(os.environ["DATABASE_URL"],connect_timeout=20,row_factory=dict_row) as source:
            report=summary(build_plan(source))
        report.update({"source_payloads_exported":False,"source_deleted_rows":0,
                       "reclamation_authorized":False,"campaign_persisted":False})
        print(json.dumps(report,sort_keys=True))
    except Exception:
        raise SystemExit("Read-only campaign plan failed; no production writes attempted") from None

if __name__=="__main__":
    main()
