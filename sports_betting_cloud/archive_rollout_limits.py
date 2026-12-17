"""Exact two-batch production rollout scope. No general activation."""
from datetime import datetime, timezone

PROJECT = "gnouhompkhhmyufopoyf"
EXPIRES = datetime(2026,12,4,7,54,tzinfo=timezone.utc)
APPROVED = (
    ((1173,1174,1175,1176,1177,1445,1478,1479,1480,1481,1482,1483,1536,1550,1551,1552,1555,1556,1893,2054,2055,2058,2149,2150,2547,4324,4555,4773,4774,4775),534897),
    ((1178,1179,1180,1181,1182,1484,1485,1486,1487,1488,1557,1558,1559,1560,1561,2151,2152,2362,2363,2364,2548,2549,2550,2552,2553,4776,4777,4778,4779,4780),513129),
)


def check_scope(batch):
    if (tuple(batch["ids"]),batch["raw_bytes"]) not in APPROVED:
        raise ValueError("Outside reviewed rollout scope")


def check_window(now):
    if now.tzinfo is None or now >= EXPIRES:
        raise ValueError("Rollout authorization expired")


def check_connection(conn, *, registry=False):
    info=conn.info
    host,user,port=info.host,info.user,str(info.port)
    if info.dbname!="postgres" or port not in (("5432",) if registry else ("5432","6543")):
        raise ValueError("Unexpected production connection")
    if host==f"db.{PROJECT}.supabase.co" and port=="5432":
        return
    if host.endswith(".pooler.supabase.com") and user.endswith("."+PROJECT):
        return
    raise ValueError("Unexpected production target")
