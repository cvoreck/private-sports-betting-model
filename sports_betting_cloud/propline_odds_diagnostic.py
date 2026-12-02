import os,json,math,statistics
from datetime import datetime,timezone,timedelta
from zoneinfo import ZoneInfo
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.parse import urlencode
from collections import Counter
import psycopg
from espn_event_match import build_index,lookup,scoreboard_params,norm
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs): return None
opener=build_opener(NoRedirect())
now=datetime.now(timezone.utc)
pt=ZoneInfo("America/Los_Angeles")
day=now.astimezone(pt).date()
books={"draftkings","fanduel"}
markets={"h2h","spreads","totals"}
def dt(v):
    try:
        d=datetime.fromisoformat(str(v).replace("Z","+00:00"))
        return d.astimezone(timezone.utc) if d.tzinfo else None
    except (ValueError,TypeError): return None
def upcoming(e):
    s=dt(e.get("commence_time"))
    return s is not None and s>now and s.astimezone(pt).date()==day and not e.get("live")
def get(url,headers,cap):
    with opener.open(Request(url,headers=headers),timeout=18) as r:
        if "api.prop-line.com" in url:
            print("RESPONSE_HEADERS",json.dumps({k:r.headers.get(k) for k in ("Content-Type","Content-Length","X-Daily-Limit","X-Daily-Used","X-Daily-Remaining")}),flush=True)
        raw=r.read(cap+1)
        if len(raw)>cap: raise OverflowError("response exceeds bounded size")
        return json.loads(raw),len(raw),dict((k.lower(),v) for k,v in r.headers.items())
def probs(p):
    return 100/(100+p) if p>0 else -p/(100-p)
def quotes(e):
    out={}
    for b in e.get("bookmakers",[]):
        bk=b.get("key")
        if bk not in books: continue
        for m in b.get("markets",[]):
            mk=m.get("key")
            if mk not in markets or m.get("period") not in (None,"full","game") or m.get("team") or m.get("line_type") not in (None,"main"): continue
            u=dt(m.get("last_update") or b.get("last_update"))
            os_=m.get("outcomes",[])
            if len(os_)!=2: continue
            if any(not isinstance(o.get("price"),(int,float)) or isinstance(o.get("price"),bool) or not math.isfinite(o["price"]) or abs(o["price"])<100 for o in os_): continue
            names={norm(o.get("name")) for o in os_}
            if mk in ("h2h","spreads") and names!={norm(e.get("home_team")),norm(e.get("away_team"))}: continue
            if mk=="totals" and names!={"over","under"}: continue
            if mk=="spreads" and (not all(isinstance(o.get("point"),(int,float)) for o in os_) or abs(sum(o["point"] for o in os_))>1e-6): continue
            if mk=="totals" and (not all(isinstance(o.get("point"),(int,float)) for o in os_) or os_[0]["point"]!=os_[1]["point"]): continue
            for o in os_:
                k=(bk,mk,norm(o["name"]),o.get("point"))
                out[k]=(o["price"],u)
    return out
def summary(vals):
    return {"n":len(vals),"median":round(statistics.median(vals),2),"max":round(max(vals),2)} if vals else {"n":0}
key=os.environ.get("PROPLINE_API_KEY")
if not key or day.isoformat()!="2026-12-02": raise SystemExit("No key or outside approved diagnostic date")
specs=[("basketball_ncaab","basketball_ncaab","basketball","mens-college-basketball"),("basketball_nba","basketball_nba","basketball","nba")]
# At most two cached snapshot reads, read-only transaction, cap response bytes in SQL.
cached={}
try:
    with psycopg.connect(os.environ["DATABASE_URL"],connect_timeout=10,options="-c default_transaction_read_only=on -c statement_timeout=10000") as c:
        for sport in ("basketball_nba",):
            row=c.execute("""SELECT CASE WHEN octet_length(payload::text)<=524288 THEN payload ELSE NULL END, octet_length(payload::text) FROM historical_snapshots WHERE source='the-odds-api' AND sport=%s AND category='daily_odds_cache' AND item_key=%s ORDER BY collected_at DESC LIMIT 1""",(sport,day.isoformat())).fetchone()
            cached[sport]=(row[0] or {}).get("events",[]) if row else []
            print("CACHE",sport,"bytes",row[1] if row else 0,"events",len(cached[sport]),flush=True)
except Exception as e:
    print("CACHE_READ_FAILED",type(e).__name__,flush=True)
for provider,sport,domain,league in specs:
    try:
        data,size,h=get("https://api.prop-line.com/v1/sports/"+provider+"/odds?"+urlencode({"markets":"h2h,spreads,totals","bookmakers":",".join(sorted(books)),"max_age":"900"}),{"X-API-Key":key,"Accept":"application/json"},4*1024*1024)
        try:
            cap,used,left=[int(h.get("x-daily-"+x,"-1")) for x in ("limit","used","remaining")]
        except ValueError:
            print("STOP malformed quota headers",provider,flush=True);break
        print("QUOTA",provider,cap,used,left,"bytes",size,flush=True)
        if not (0<cap<=1000 and 0<=used<=cap and left==cap-used and left>=100): print("STOP quota guard",flush=True);break
        if not isinstance(data,list): print("UNEXPECTED_SHAPE",provider,type(data).__name__,flush=True);break
        today=[e for e in data if isinstance(e,dict) and upcoming(e)]
        boards=[]
        for d in (day,day+timedelta(days=1)):
            try:
                board,_,_=get("https://site.api.espn.com/apis/site/v2/sports/"+domain+"/"+league+"/scoreboard?"+urlencode(scoreboard_params(league,d.strftime("%Y%m%d"))),{"Accept":"application/json"},8*1024*1024)
                boards.extend(board.get("events",[]))
            except Exception as exc: print("ESPN_READ_FAILED",provider,type(exc).__name__,flush=True)
        idx=build_index(boards)
        compact=[];matched=0;ranked=0;ids=set();unique=set();qcounts=Counter();gamecounts=Counter();bookcounts=Counter();ages=[];missing_ts=0;fresh_counts=Counter();delta=[];near_delta=[];same=0;compared=0;matched_cache=0;gaps=0
        for e in today:
            start=dt(e["commence_time"])
            match=lookup(idx,e.get("home_team"),e.get("away_team"),start)
            if match:
                matched+=1;ids.add(str(match[0].get("id")))
                if any(1<=int(c.get("curatedRank",{}).get("current",99) or 99)<=25 for c in (match[1],match[2])): ranked+=1
            if e.get("id") is not None: unique.add(str(e["id"]))
            qs=quotes(e)
            if match:
                fresh=[{"book":k[0],"market":k[1],"selection":k[2],"point":k[3],"price":p,"last_update":u.isoformat()} for k,(p,u) in qs.items() if u and -120<=(now-u).total_seconds()<=900]
                if fresh:
                    compact.append({"provider_id":str(e.get("id")),"espn_id":str(match[0]["id"]),"home_team":e.get("home_team"),"away_team":e.get("away_team"),"start":start.isoformat(),"quotes":fresh})
            for m in {k[1] for k in qs}: gamecounts[m]+=1
            for k,(p,u) in qs.items():
                qcounts[k[1]]+=1;bookcounts[k[0]]+=1
                if u:
                    age=(now-u).total_seconds()/60
                    ages.append(age)
                    if -2<=age<=15: fresh_counts[k[1]]+=1
                else: missing_ts+=1
            cands=[c for c in cached.get(sport,[]) if upcoming(c) and norm(c.get("home_team"))==norm(e.get("home_team")) and norm(c.get("away_team"))==norm(e.get("away_team")) and abs((dt(c["commence_time"])-start).total_seconds())<=3600]
            if len(cands)==1:
                matched_cache+=1;cq=quotes(cands[0])
                for k in qs.keys()&cq.keys():
                    p,u=qs[k];p0,u0=cq[k]
                    diff=abs(probs(p)-probs(p0))*100;delta.append(diff);compared+=1;same+=p==p0
                    if u and u0 and abs((u-u0).total_seconds())<=300: near_delta.append(diff)
                gaps+=len(qs.keys()-cq.keys())
        print("RESULT",provider,json.dumps({"compact_verified_bytes":len(json.dumps(compact,separators=(",",":")).encode()),"compact_verified_games":len(compact),"raw_bytes":size,"events_all":len(data),"today_future":len(today),"unique_ids":len(unique),"espn_exact_matches":matched,"espn_unique_ids":len(ids),"espn_ranked_heuristic":ranked,"games_by_market":dict(gamecounts),"quotes_by_market":dict(qcounts),"book_quotes":dict(bookcounts),"timestamp_age_min":summary(ages),"missing_timestamps":missing_ts,"fresh_15min_quotes":dict(fresh_counts),"matched_cached_games":matched_cache,"same_book_line_quotes_compared":compared,"exact_price_agreement":same,"abs_implied_probability_difference_pp":summary(delta),"within_5min_timestamp_difference_pp":summary(near_delta),"additional_quote_keys":gaps}),flush=True)
    except Exception as exc:
        print("STOP",provider,type(exc).__name__,getattr(exc,"code",""),flush=True);break
