"""Fetch only allowlisted public RSS/Atom feeds. No database or application secrets."""
import argparse,calendar,concurrent.futures,datetime as dt,email.utils,hashlib,html,json,os,re,tempfile
from pathlib import Path
from urllib.parse import urlsplit,urlunsplit
from urllib.request import Request,urlopen,build_opener,HTTPRedirectHandler
from html.parser import HTMLParser
import xml.etree.ElementTree as ET

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
try:
    MOSCOW = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:
    # Windows may omit IANA tzdata. Moscow uses UTC+03:00 year-round at this release.
    MOSCOW = timezone(timedelta(hours=3), "Europe/Moscow")

def window(now):
    current=datetime.fromtimestamp(now,MOSCOW).date()
    start=datetime.combine(current-timedelta(days=2),time.min,MOSCOW)
    end=datetime.combine(current+timedelta(days=1),time.min,MOSCOW)
    return int(start.timestamp()),int(end.timestamp())

def dates(now):
    current=datetime.fromtimestamp(now,MOSCOW).date()
    return [(current-timedelta(days=i)).isoformat() for i in range(3)]

def date_key(timestamp):
    return datetime.fromtimestamp(timestamp,MOSCOW).date().isoformat()

def within(timestamp,now):
    try:
        v=int(timestamp);start,end=window(now)
        return start<=v<end and v<=now
    except (TypeError,ValueError,OverflowError,OSError):
        return False

def main_by_day(items,now,priority):
    """Top story per source and recently published stories, independently for each day."""
    # All stories remain present in the uncurated feed; no arbitrary storage cap.
    result=[]
    for day in dates(now):
        rows=[r for r in items if within(r.get("published"),now) and date_key(int(r["published"]))==day]
        if not rows:continue
        from datetime import date
        edge=min(now,int(datetime.combine(date.fromisoformat(day)+timedelta(days=1),time.min,MOSCOW).timestamp()))
        rank=lambda r:int(r["published"])+priority.get(r["source"],0)*1800
        first={}
        for row in sorted(rows,key=rank,reverse=True):first.setdefault(row["source"],row)
        featured={r["id"]:r for r in first.values()}
        for row in rows:
            if int(row["published"])>=edge-14400:featured[row["id"]]=row
        result.extend(sorted(featured.values(),key=lambda r:(-int(r["published"]),str(r["id"]))))
    return result

FEEDS=[
 ("РБК","https://rssexport.rbc.ru/rbcnews/news/30/full.rss","Россия и мир",("rbc.ru",),4),
 ("ТАСС","https://tass.ru/rss/v2.xml","События",("tass.ru",),2),
 ("BBC World","https://feeds.bbci.co.uk/news/world/rss.xml","Мир",("bbc.co.uk","bbc.com","bbci.co.uk"),5),
 ("NASA","https://www.nasa.gov/feed/","Космос",("nasa.gov",),4),
 ("MIT News","https://news.mit.edu/rss/feed","Наука",("mit.edu",),4),
]
DOMAINS={f[0]:f[3] for f in FEEDS}
LIMIT=4_000_000
def allowed(url,domains):
    try:
        p=urlsplit(url)
        return p.scheme in ("https","http") and p.hostname and not p.username and not p.password and p.port in (None,80,443) and any(p.hostname==d or p.hostname.endswith("."+d) for d in domains)
    except ValueError:return False
class Redirect(HTTPRedirectHandler):
    def __init__(self,domains):self.domains=domains
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed(newurl,self.domains) or urlsplit(newurl).scheme!="https":raise ValueError("unexpected redirect")
        return super().redirect_request(req,fp,code,msg,headers,newurl)
class Plain(HTMLParser):
    def __init__(self):super().__init__(convert_charrefs=True);self.bits=[];self.hidden=0
    def handle_starttag(self,tag,attrs):
        if tag in ("script","style"):self.hidden+=1
    def handle_endtag(self,tag):
        if tag in ("script","style") and self.hidden:self.hidden-=1
    def handle_data(self,data):
        if not self.hidden:self.bits.append(data)
def plain(s,limit):
    p=Plain();p.feed(s or "");p.close();return " ".join(" ".join(p.bits).split())[:limit].strip()
def tag(e):return e.tag.rsplit("}",1)[-1].lower()
def field(e,*names):
    for name in names:
        for x in e:
            if tag(x)==name:
                value="".join(x.itertext()).strip()
                if value:return value
    return ""
def parse_time(s,now):
    if not s:return None
    try:
        try:d=email.utils.parsedate_to_datetime(s)
        except (ValueError,TypeError):d=dt.datetime.fromisoformat(s.replace("Z","+00:00"))
        if not d or d.tzinfo is None:return None
        timestamp=int(d.timestamp())
        return timestamp if 0<timestamp<=now else None
    except (ValueError,OverflowError,OSError,TypeError):return None
def parse(body,feed,now):
    if len(body)>LIMIT or re.search(br"<!\s*(DOCTYPE|ENTITY)",body,re.I):raise ValueError("unsupported XML")
    root=ET.fromstring(body)
    name,_,category,domains,_=feed
    entries=[x for x in root.iter() if tag(x) in ("item","entry")]
    records=[]
    for item in entries:
        title=plain(field(item,"title"),240)
        url=field(item,"link")
        if not url:
            url=next((x.get("href","") for x in item if tag(x)=="link" and x.get("rel","alternate")=="alternate"),"")
        if not allowed(url,domains) or not title:continue
        parts=urlsplit(url);url=urlunsplit((parts.scheme,parts.netloc,parts.path,parts.query,""))
        when=parse_time(field(item,"pubdate","published","date"),now)
        # Missing or future dates never become current headlines.
        if when is None:continue
        summary=plain(field(item,"description","summary"),220)
        records.append(dict(title=title,url=url,published=str(when),summary=summary,category=category,source=name))
    if not records:raise ValueError("no valid dated items")
    return records
def fetch(feed,now):
    try:
        opener=build_opener(Redirect(feed[3]))
        with opener.open(Request(feed[1],headers={"User-Agent":"PersonalOS/1.0 RSS reader","Accept":"application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9,*/*;q=0.2"}),timeout=14) as res:
            if not allowed(res.geturl(),feed[3]):raise ValueError("unexpected URL")
            body=res.read(LIMIT+1)
        return parse(body,feed,now),"Обновлено"
    except Exception as exc:
        # Keep previous public data; never make error bodies into stories.
        code=getattr(exc,"code",None)
        return [],f"Недоступен ({code})" if isinstance(code,int) else "Недоступен (проверка RSS)"
def read(path,default):
    try:return json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:return default
def write(path,payload):
    # same-directory atomic replace
    with tempfile.NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,delete=False) as t:
        json.dump(payload,t,ensure_ascii=False,separators=(",",":"));t.write("\n");tmp=t.name
    os.replace(tmp,path)
def iso(t):return dt.datetime.fromtimestamp(t,dt.timezone.utc).isoformat()
def valid_existing(row,now):
    try:
        return type(row["id"]) is int and 0<row["id"]<2**53 and 0<int(row["published"])<=now and row["source"] in DOMAINS and allowed(row["url"],DOMAINS[row["source"]]) and bool(row["title"].strip())
    except (KeyError,ValueError,TypeError,AttributeError):return False
def signature(t):return re.sub(r"[\W_]+"," ",t.casefold()).strip()
def stable_id(url,used):
    n=int.from_bytes(hashlib.sha256(url.encode()).digest()[:6],"big") or 1
    while n in used and used[n]!=url:n+=1
    used[n]=url;return n
def snapshot(folder,results,now):
    folder=Path(folder)
    old=read(folder/"news.json",[]);oldmain=read(folder/"main.json",[])
    former=read(folder/"sources.json",[]);prev_meta=read(folder/"news-meta.json",{})
    seen={};successes=[]
    previous={r["url"]:r for r in old if valid_existing(r,now)}
    used={r["id"]:r["url"] for r in previous.values()}
    for feed,(items,status) in zip(FEEDS,results):
        if items:successes.append(feed[0])
        for item in items:
            if not within(item.get("published"),now):continue
            original=previous.get(item["url"])
            item={**item,"id":original["id"] if original else stable_id(item["url"],used)}
            previous_seen=seen.get(item["url"])
            if previous_seen is None or int(item["published"])>int(previous_seen["published"]):seen[item["url"]]=item
    all_items=sorted([*seen.values(),*(v for k,v in previous.items() if k not in seen)],key=lambda r:(-int(r["published"]),r["url"]))
    filtered=[];titles=set()
    for entry in all_items:
        if not within(entry.get("published"),now):continue
        # Keep distinct publications on different calendar dates.
        title=(date_key(int(entry["published"])),signature(entry["title"]))
        if title in titles:continue
        titles.add(title);filtered.append({k:entry[k] for k in ("id","title","url","published","summary","category","source")})
    priority={f[0]:f[4] for f in FEEDS}
    main=main_by_day(filtered,now,priority)
    # Expire only the active three-day snapshots, even when every source fails.
    # Existing public Git history is not rewritten; no local database touched.
    translations_path=folder/"ru.json"
    if translations_path.is_file():
        old_translations=read(translations_path,{})
        retained={str(r["id"]) for r in filtered if r["url"] in previous
                  and r["title"]==previous[r["url"]]["title"] and r["summary"]==previous[r["url"]].get("summary","")}
        translations={k:v for k,v in old_translations.items() if k in retained}
        if translations!=old_translations:write(translations_path,translations)
    if old!=filtered or not (folder/"news.json").exists():write(folder/"news.json",filtered)
    if oldmain!=main or not (folder/"main.json").exists():write(folder/"main.json",main)
    published=max((int(r["published"]) for r in filtered),default=None)
    statuses=[]
    for ix,(feed,(items,status)) in enumerate(zip(FEEDS,results),1):
        previous_source=next((s for s in former if s.get("name")==feed[0]),{})
        statuses.append(dict(id=previous_source.get("id",ix),categories_id=previous_source.get("categories_id",ix),name=feed[0],url=feed[1],category=feed[2],status=status))
    write(folder/"sources.json",statuses)
    start,end=window(now)
    meta={"schema":2,"timezone":"Europe/Moscow","window_start":iso(start),"window_end":iso(end),"calendar_days":dates(now),"checked_at":iso(now),"last_success_at":iso(now) if successes else prev_meta.get("last_success_at"),"latest_published_at":iso(published) if published else None,"successful_sources":len(successes),"total_sources":len(FEEDS)}
    write(folder/"news-meta.json",meta)
    return meta
def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data",type=Path,required=True)
    arg=parser.parse_args()
    if not arg.data.is_dir():raise SystemExit("Data folder must already exist")
    now=int(dt.datetime.now(dt.timezone.utc).timestamp())
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        results=list(pool.map(lambda f:fetch(f,now),FEEDS))
    meta=snapshot(arg.data,results,now)
    print(json.dumps(meta,ensure_ascii=True))
if __name__=="__main__":main()
