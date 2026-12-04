"""Immutable bulk scope and per-dispatch bounds; no DB or storage operations."""
import hashlib
from dataclasses import dataclass
from datetime import datetime,timezone

REMAINING_DIGEST="215d4605d4fd6bf2648d27a760c4ac52be78202757d7f614c9bcd9aa73672f8b"
FIRST_DIGEST="003d5654b9ecfd8ad8af0d0ff039f78ac43e723402ce32d7b51110bec5f0aea7"
REMAINING_ROWS=35794
REMAINING_RECEIPTS=654
MAX_RECEIPTS=100
MAX_PAYLOAD=40_000_000
MAX_WAL=64_000_000
READ_ALLOWANCE=20_000_000
MAX_SECONDS=20*60

def fixed_scope(full):
    scope=sorted((r for r in full if r["manifest_sha256"]!=FIRST_DIGEST),
                 key=lambda r:r["manifest_sha256"])
    serialized="\n".join(r["manifest_sha256"]+":"+str(r["row_count"]) for r in scope)
    if (len(scope)!=REMAINING_RECEIPTS or sum(r["row_count"] for r in scope)!=REMAINING_ROWS
        or hashlib.sha256(serialized.encode()).hexdigest()!=REMAINING_DIGEST):
        raise ValueError("Remaining removal scope changed")
    return scope

def select_tranche(pending,sizes):
    """Deterministic prefix; never split a receipt or exceed a tranche limit."""
    if set(sizes)!={r["manifest_sha256"] for r in pending}:
        raise ValueError("Payload inventory differs from pending receipts")
    selected=[]
    total=0
    for r in pending:
        d=r["manifest_sha256"]
        size=sizes[d]
        if type(size) is not int or not 0<size<=MAX_PAYLOAD:
            raise ValueError("Invalid receipt payload measurement")
        if len(selected)>=MAX_RECEIPTS or total+size>MAX_PAYLOAD:
            break
        selected.append(r)
        total+=size
    return selected,total

@dataclass(frozen=True)
class Tranche:
    """Receipt hashes and exact IDs bound to a reviewed plan and fresh checkpoint."""
    plan_digest: str
    entries: tuple
    deadline: datetime
    wal_start: str

    def authorize(self,digest,ids,deadline):
        if (self.plan_digest!=REMAINING_DIGEST or digest==FIRST_DIGEST
            or not 1<=len(self.entries)<=MAX_RECEIPTS
            or sum(e[2] for e in self.entries)>MAX_PAYLOAD
            or len({e[0] for e in self.entries})!=len(self.entries)
            or deadline!=self.deadline or deadline is None
            or datetime.now(timezone.utc)>=deadline):
            raise RuntimeError("Invalid bulk tranche authorization")
        matches=[e for e in self.entries if e[0]==digest and e[1]==tuple(ids)]
        if len(matches)!=1 or not 0<matches[0][2]<=MAX_PAYLOAD:
            raise RuntimeError("Receipt outside approved tranche")
        return matches[0][2]

def make_tranche(full,pending,sizes,deadline,wal_start):
    allowed=fixed_scope(full)
    mapping={r["manifest_sha256"]:r for r in allowed}
    if any(mapping.get(r["manifest_sha256"])!=r for r in pending):
        raise ValueError("Pending receipt outside fixed scope")
    if len({r["manifest_sha256"] for r in pending})!=len(pending):
        raise ValueError("Duplicate pending receipt")
    selected,total=select_tranche(pending,sizes)
    entries=tuple((r["manifest_sha256"],tuple(e["id"] for e in r["entries"]),
                   sizes[r["manifest_sha256"]]) for r in selected)
    return selected,Tranche(REMAINING_DIGEST,entries,deadline,wal_start),total

def wal_delta(conn,start):
    row=conn.execute("SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(),%s::pg_lsn)::bigint AS bytes",(start,)).fetchone()
    value=row["bytes"]
    if type(value) is not int or value<0:
        raise ValueError("Invalid WAL growth measurement")
    return value
