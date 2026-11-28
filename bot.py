#!/usr/bin/env python3
"""
Telegram seat-check bot. You send the route every time; nothing is hardcoded.

Examples (any order, case-insensitive):
  SC TUNI 30-12-2026                  -> trains listed for that route in config.json
  TUNI SC 30 dec                      -> same, reverse direction
  SC TUNI 12740 30-12-2026            -> one train
  SC TUNI 12740 30-12-2026 3A         -> one train, one class
  SC TUNI 12740 30-12-2026 tatkal     -> Tatkal quota
Defaults: classes SL, 3A, 2A; quota General.

Run: python3 bot.py
"""

import hashlib
import html
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
import json
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import train_alert as ta

CLASSES = ["SL", "3A", "2A"]
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
MONTH_WORDS = set(MONTHS) | {"january", "february", "march", "april", "june", "july", "august",
                             "september", "october", "november", "december"}
QUOTAS = {"tatkal": "TQ", "tq": "TQ", "ptatkal": "PT", "premium": "PT", "pt": "PT",
          "general": "GN", "gn": "GN", "ladies": "LD", "ld": "LD"}
CLASS_WORDS = {"sl", "cc", "ec"}
STOP = {"credits", "topup", "balance", "board", "menu", "start", "check", "my", "help", "dash", "dashboard", "home", "watch", "watches", "unwatch", "cal", "calendar", "list", "fresh", "refresh", "live", "latest", "usage", "to", "on", "for", "from", "the", "train", "trains", "seat", "seats", "ticket", "tickets",
        "hi", "hello", "hey", "start", "help", "and", "in", "check", "status"}
ALIASES = {"hyd": "SC", "hyderabad": "SC", "secunderabad": "SC", "sec": "SC", "tuni": "TUNI",
           "vizag": "VSKP", "visakhapatnam": "VSKP", "visakapatnam": "VSKP", "vishakapatnam": "VSKP",
           "vijayawada": "BZA", "rajahmundry": "RJY", "rajamahendravaram": "RJY"}


def parse_date(t):
    now = datetime.now()
    m = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b", t)
    if m:
        d, mo, y, has_year = int(m[1]), int(m[2]), int(m[3]), True
    else:
        has_year = False
        m = re.search(r"\b(\d{1,2})[-/.](\d{1,2})\b", t)
        if m:
            d, mo, y = int(m[1]), int(m[2]), now.year
        else:
            m = re.search(r"\b(\d{1,2})\s*([a-z]{3})[a-z]*\b", t)
            m2 = re.search(r"\b([a-z]{3})[a-z]*\s*(\d{1,2})\b", t)
            if m and m[2] in MONTHS:
                d, mo, y = int(m[1]), MONTHS[m[2]], now.year
            elif m2 and m2[1] in MONTHS:
                d, mo, y = int(m2[2]), MONTHS[m2[1]], now.year
            else:
                return None
    try:
        dt = datetime(y, mo, d)
    except ValueError:
        return None
    if not has_year and dt.date() < now.date():
        dt = datetime(y + 1, mo, d)
    return dt.strftime("%d-%m-%Y")


def parse(text):
    t = text.lower()
    q = next((v for k, v in QUOTAS.items() if re.search(rf"\b{k}\b", t)), None)
    classes = [c.upper() for c in dict.fromkeys(re.findall(r"\b(sl|[123]a|3e|cc)c?\b", t))]
    date = parse_date(t)
    scrubbed = re.sub(r"\b\d{1,2}[-/.]\d{1,2}([-/.]\d{4})?\b", " ", t)
    n = re.search(r"\b(\d{5})\b", scrubbed)

    stations, unknown = [], []
    for tok in re.findall(r"[a-z0-9]+", t):
        if not tok.isalpha() or tok in STOP or tok in MONTH_WORDS or tok in QUOTAS or tok in CLASS_WORDS:
            continue
        if tok in ALIASES:
            stations.append(ALIASES[tok])
        elif 2 <= len(tok) <= 5:
            stations.append(tok.upper())
        else:
            unknown.append(tok)
    return {"unknown": unknown, "fresh": bool(re.search(r"\b(fresh|refresh|live|latest)\b", t)), "train": n[1] if n else None, "date": date, "quota": q, "classes": classes,
            "src": stations[0] if len(stations) > 0 else None,
            "dst": stations[1] if len(stations) > 1 else None}


def icon(status, rac):
    s = (status or "").upper().strip()
    if s.startswith("RAC"):
        return "🟡" if rac else "❌"
    return "✅" if ta.bookable(status, rac) else "❌"


CACHE_FILE = ta.os.path.join(ta.DIR, "cache.json")
SETTINGS_FILE = ta.os.path.join(ta.DIR, "settings.json")
BOARD_FILE = ta.os.path.join(ta.DIR, "board.json")
BOARD_MAX = 6
_mem = None
_cache_lock = threading.RLock()


def _db():
    """Disk-backed cache (survives restarts). Entries older than 24h are dropped on load."""
    global _mem
    with _cache_lock:
        if _mem is None:
            _mem = ta.load_json(CACHE_FILE, {})
            _mem.setdefault("avail", {})
            _mem.setdefault("search", {})
            old = time.time() - 24 * 3600
            for k in list(_mem["avail"]):
                _mem["avail"][k] = [e for e in _mem["avail"][k] if e["ts"] > old]
                if not _mem["avail"][k]:
                    del _mem["avail"][k]
            _mem["search"] = {k: v for k, v in _mem["search"].items() if v["ts"] > old - 6 * 24 * 3600}
        return _mem


def _save():
    ta.save_json(CACHE_FILE, _mem)


def setting(key, default=False):
    return ta.load_json(SETTINGS_FILE, {}).get(key, default)


def toggle_setting(key):
    d = ta.load_json(SETTINGS_FILE, {})
    d[key] = not d.get(key, False)
    ta.save_json(SETTINGS_FILE, d)
    return d[key]


def pmap(cfg, fn, items):
    """Run fn over items in parallel (API calls are I/O bound). Order of results is preserved."""
    items = list(items)
    n = max(1, int(cfg.get("parallel_calls", 4)))
    if n == 1 or len(items) < 2:
        return [fn(i) for i in items]
    with ThreadPoolExecutor(max_workers=min(n, len(items))) as ex:
        return list(ex.map(fn, items))


def plan_anchors(dates, span=13):
    """Fewest start dates so every date lies inside one 14-day API window."""
    out = []
    for d in sorted(set(dates), key=lambda x: datetime.strptime(x, "%d-%m-%Y")):
        if not out or (datetime.strptime(d, "%d-%m-%Y") - datetime.strptime(out[-1], "%d-%m-%Y")).days > span:
            out.append(d)
    return out


def gkey(w):
    return (w["train"], w["src"], w["dst"], w["cls"], w["quota"])


def window_fetch(cfg, ws):
    """One API call per (train, route, class, quota) per 14-day window, shared by every watch inside it.
    Returns {group: [responses]}."""
    groups = {}
    for w in ws:
        groups.setdefault(gkey(w), []).append(w["date"])
    jobs = [(g, a) for g, dates in groups.items() for a in plan_anchors(dates)]

    def run(job):
        (no, src, dst, cls, quota), anchor = job
        return get(cfg, {"no": no, "name": f"Train {no}", "from": src, "to": dst}, cls, anchor, quota, True)[0]

    by_base = {}
    for (g, _a), data in zip(jobs, pmap(cfg, run, jobs)):
        by_base.setdefault(g, []).append(data)
    return by_base


def window_pick(by_base, w, strict=False):
    """The fetched response that contains this watch's date. Non-strict falls back to any response
    (so errors such as 'invalid class' are still seen)."""
    resp = [d for d in by_base.get(gkey(w), []) if isinstance(d, dict)]
    for d in resp:
        if d.get("success") is not False and w["date"] in ta.by_date(d):
            return d
    return None if strict else (resp[0] if resp else None)


def steps(act):
    return {"badd": ["s", "d", "n", "c"], "bview": ["t"]}.get(act, ORDER)


def get(cfg, train, cls, date, quota, fresh=False):
    """One API response covers ~14 consecutive days, so any date inside a recent response is a cache hit."""
    base = "|".join([train["no"], train["from"], train["to"], cls, quota])
    ttl = cfg.get("cache_minutes", 1) * 60
    now = time.time()
    with _cache_lock:
        entries = [e for e in _db()["avail"].get(base, []) if now - e["ts"] < ttl]
        if not fresh:
            for e in entries:
                if date in ta.by_date(e["data"]):
                    return e["data"], True
    data = ta.fetch(cfg, train, cls, date, quota)          # network call: outside the lock
    if isinstance(data, dict) and data.get("success") is not False and data.get("availability"):
        with _cache_lock:
            cur = [e for e in _db()["avail"].get(base, []) if now - e["ts"] < ttl and e["start"] != date]
            _db()["avail"][base] = cur[-3:] + [{"ts": now, "start": date, "data": data}]
            _save()
    return data, False


def get_search(cfg, src, dst, date, fresh=False):
    """Trains running on a route+date (running days differ by weekday, so it is cached per date)."""
    ttl = cfg.get("search_cache_hours", 24) * 3600
    key = f"{src}|{dst}|{date}"
    with _cache_lock:
        e = _db()["search"].get(key)
        if e and not fresh and time.time() - e["ts"] < ttl:
            return e["data"], True
    data = ta.search_trains(cfg, src, dst, date)
    if isinstance(data, dict) and data.get("success") is not False:
        with _cache_lock:
            _db()["search"][key] = {"ts": time.time(), "data": data}
            _save()
    return data, False


LEARN_FILE = ta.os.path.join(ta.DIR, "learned.json")


def learned():
    return ta.load_json(LEARN_FILE, {"routes": {}, "trains": {}})


def bad_classes(no):
    return set(learned().get("bad_classes", {}).get(no, []))


def mark_bad_class(no, cls):
    db = learned()
    lst = db.setdefault("bad_classes", {}).setdefault(no, [])
    if cls not in lst:
        lst.append(cls)
        ta.save_json(LEARN_FILE, db)


def learn(src, dst, no, name):
    """Remember a train/route that the API confirmed, so later 'train+date' or 'route+date' just works."""
    db = learned()
    lst = db["routes"].setdefault(f"{src}-{dst}", [])
    if not any(t["no"] == no for t in lst):
        lst.append({"no": no, "name": name})
    db["trains"][no] = {"from": src, "to": dst, "name": name}
    ta.save_json(LEARN_FILE, db)


def route_trains(cfg, src, dst):
    out = {t["no"]: dict(t) for t in cfg.get("routes", {}).get(f"{src}-{dst}", [])}
    for t in learned()["routes"].get(f"{src}-{dst}", []):
        out.setdefault(t["no"], dict(t))
    return list(out.values())


def train_route(cfg, no):
    for key, lst in cfg.get("routes", {}).items():
        if any(t["no"] == no for t in lst):
            src, dst = key.split("-", 1)
            return src, dst
    t = learned()["trains"].get(no)
    return (t["from"], t["to"]) if t else (None, None)


def _answer(cfg, p, ctx):
    ts = cfg["travel_settings"]
    quota = p["quota"] or "GN"
    classes = p["classes"] or cfg.get("default_classes", CLASSES)
    src, dst, date, no = p["src"], p["dst"], p["date"], p["train"]
    note = ""
    hits = 0
    synced = []
    used0, _ = ta.calls_left(cfg)

    if p.get("unknown"):
        return ("🚉 ఈ station పేరు గుర్తించలేదు: <b>" + ", ".join(p["unknown"]) + "</b>\n"
                "Station code వాడండి (ఉదా. <code>VSKP SC 17015 28-12-2026</code>).")

    if not date:
        return "📅 తేదీ చెప్పండి. ఉదా: <code>12740 30-12-2026</code> లేదా <code>TUNI SC 30-12-2026</code>"

    if no and not (src and dst):
        src, dst = train_route(cfg, no)
        if not src:
            return (f"🚉 {no} ఏ route లో అడుగుతున్నారు? ఒక్కసారి చెప్పండి, తర్వాత గుర్తుంచుకుంటాను:\n"
                    f"<code>SC TUNI {no} {date}</code>")
        note = f"\n<i>({no} route గుర్తుంచుకున్నది: {src}➔{dst})</i>"

    if not (src and dst):
        return "🚉 Route లేదా రైలు నంబర్ చెప్పండి. ఉదా: <code>TUNI SC 30-12-2026</code> లేదా <code>12740 30-12-2026</code>"

    if no:
        trains = [{"no": no, "name": f"Train {no}"}]
    else:
        trains, how = [], ""
        sdata, shit = get_search(cfg, src, dst, date, p.get("fresh"))
        hits += 1 if shit else 0
        if sdata is not None:
            trains = [{"no": n, "name": nm} for n, nm in ta.extract_trains(sdata)]
            how = "search"
        if not trains:
            trains, how = route_trains(cfg, src, dst), "known"
            if trains:
                note = "\n<i>(search లో రైళ్లు కనబడలేదు; నాకు తెలిసిన రైళ్లు చూపిస్తున్నాను)</i>"
        if not trains:
            return (f"ℹ️ {src}➔{dst} కి నా దగ్గర రైళ్ల జాబితా లేదు. ఒక్కసారి రైలు నంబర్‌తో అడగండి, తర్వాత గుర్తుంచుకుంటాను:\n"
                    f"<code>{src} {dst} 12740 {date}</code>")
    trains = [{**t, "from": src, "to": dst} for t in trains]
    cap = cfg.get("max_trains_per_query", 6)
    if len(trains) > cap:
        note += f"\n<i>({len(trains)} రైళ్లలో మొదటి {cap} మాత్రమే చూపిస్తున్నాను)</i>"
        trains = trains[:cap]

    need = sum(len([c for c in classes if c not in bad_classes(t["no"])]) for t in trains)
    left, _ = ta.calls_left(cfg)
    if ta.calls_left(cfg)[1].get("exhausted"):
        return NO_CREDITS_MSG

    ctx.update(trains=trains, src=src, dst=dst, date=date, quota=quota, classes=classes, no=no)
    only = setting("only")
    out = [f"📍 <b>{src} ➔ {dst}</b>   📅 {date}   🎫 Quota: <b>{quota}</b>" + ("   ✅ సీట్లున్నవే" if only else "") + note]
    pairs = [(t, c) for t in trains for c in classes if c not in bad_classes(t["no"])]
    got = dict(zip([(t["no"], c) for t, c in pairs],
                   pmap(cfg, lambda tc: get(cfg, tc[0], tc[1], date, quota, p.get("fresh")), pairs)))
    hidden = 0
    for t in trains:
        name, lines, confirmed, any_ok = t["name"], [], False, False
        for cls in classes:
            if (t["no"], cls) not in got:
                lines.append((False, f"  {cls}: ➖ ఈ రైలులో లేదు"))
                continue
            data, hit = got[(t["no"], cls)]
            hits += 1 if hit else 0
            if isinstance(data, dict) and data.get("syncedAt"):
                synced.append(data["syncedAt"])
            if data is None:
                lines.append((False, f"  {cls}: ❔ API error (terminal లో చూడండి)"))
                continue
            if data.get("code") == "NO_CREDITS":
                return NO_CREDITS_MSG
            if data.get("success") is False:
                err = str(data.get("error") or data.get("message") or "")
                if "invalid journey class" in err.lower():
                    mark_bad_class(t["no"], cls)
                    lines.append((False, f"  {cls}: ➖ ఈ రైలులో లేదు"))
                else:
                    lines.append((False, f"  {cls}: ❔ {html.escape(err or 'ఈ రైలుకు అందుబాటులో లేదు')}"))
                continue
            if data.get("trainName"):
                name, confirmed = data["trainName"], True
            st = ta.by_date(data).get(date)
            if st is None:
                lines.append((False, f"  {cls}: ❔ ఈ తేదీ response లో లేదు"))
            else:
                ok = ta.bookable(st, ts["alert_on_rac"])
                any_ok = any_ok or ok
                lines.append((ok, f"  {cls}: {icon(st, ts['alert_on_rac'])} <code>{html.escape(st)}</code>"))
        if confirmed:
            learn(src, dst, t["no"], name)
        if only and not any_ok:
            hidden += 1
            continue
        shown = [txt for ok, txt in lines if ok or not only]
        out.append(f"\n🚆 <b>{html.escape(name)} ({t['no']})</b>\n" + "\n".join(shown))
    if only and hidden:
        out.append(f"\n<i>సీట్లు లేని {hidden} రైళ్లు దాచాను (✅ ఫిల్టర్ ఆన్)</i>")
    left, _ = ta.calls_left(cfg)
    if synced:
        try:
            from datetime import timezone, timedelta
            ts_ = max(datetime.fromisoformat(x.replace("Z", "+00:00")) for x in synced)
            ist = ts_.astimezone(timezone(timedelta(hours=5, minutes=30)))
            age = int((datetime.now(timezone.utc) - ts_).total_seconds() // 60)
            out.append(f"\n🕒 API డేటా సమయం: {ist.strftime('%H:%M:%S')} IST ({age} నిమిషాల క్రితం)")
        except Exception:
            pass
    out.append(f"\n<i>ఈ ప్రశ్నకు API calls: {used0 - left} · cache నుంచి: {hits} · credits: {ta.credit_str(cfg)}</i>")
    if quota in ("TQ", "PT"):
        out.append("<i>Tatkal సాధారణంగా journey కి ముందు రోజు మాత్రమే తెరుచుకుంటుంది; ముందు తేదీలకు ❌/error రావచ్చు.</i>")
    return "\n".join(out)


HELP = ("🚆 <b>Train seat checker</b>\n\n"
        "టైప్ చేయక్కర్లేదు: <code>menu</code> పంపండి లేదా కింద బటన్లు వాడండి.\n"
        "ఇష్టమైతే ఇలా కూడా టైప్ చేయవచ్చు:\n\n"
        "<b>అడగడం</b>\n"
        "• <code>TUNI SC 30-12-2026</code>  (route + తేదీ)\n"
        "• <code>12740 30-12-2026</code>  (రైలు + తేదీ)\n"
        "• <code>SC TUNI 12740 30-12-2026 3A</code>  (class: SL / 3A / 2A)\n"
        "• చివర <code>tatkal</code> = Tatkal, <code>fresh</code> = cache వదిలి కొత్త డేటా\n\n"
        "<b>Dashboard</b>: <code>dash</code> (watch లు + 14 రోజుల రంగుల వరుస, ఒకే మెసేజ్ లో బటన్లతో)\n\n"
        "<b>14 రోజుల పట్టిక</b> (1 call)\n"
        "• <code>cal 12740 SC TUNI 30-12-2026 3A</code>\n\n"
        "<b>Watch alerts</b> (సీట్లు వస్తే మెసేజ్)\n"
        "• <code>watch 12740 SC TUNI 30-12-2026 3A</code>\n"
        "• <code>watches</code> · <code>unwatch 2</code> · <code>unwatch all</code>\n\n"
        "• <code>/credits</code> = credits లెక్క · <code>/topup 100000</code> = recharge తర్వాత కలుపు\n"
        "✅ సీట్లు  🟡 RAC  ❌ లేవు  ➖ ఆ class లేదు  ❔ సమాచారం లేదు\n"
        "ప్రతి జవాబు కింద బటన్లు ఉంటాయి (Refresh · Calendar · Watch).")

DEFAULT_CLASS = "3A"
WATCH_FILE = ta.os.path.join(ta.DIR, "watches.json")


# ---------- buttons ----------

def btn(text, data):
    assert len(data.encode()) <= 64, data  # Telegram limit for callback_data
    return {"text": text, "callback_data": data}


def keyboard(ctx):
    """Buttons under an answer: Refresh, filter, plus Calendar and Watch for each train shown."""
    if not ctx.get("trains"):
        return None
    src, dst, date, q = ctx["src"], ctx["dst"], ctx["date"], ctx["quota"]
    cl = ",".join(ctx["classes"])
    tail = f"{ctx['no'] or '-'}|{src}|{dst}|{date}|{cl}|{q}"
    rows = [[btn("🔄 Refresh", f"r|{tail}"),
             btn(f"✅ సీట్లున్నవే: {'ఆన్' if setting('only') else 'ఆఫ్'}", f"f|{tail}")]]
    for t in ctx["trains"]:
        ok = [c for c in ctx["classes"] if c not in bad_classes(t["no"])] or ctx["classes"]
        c1 = DEFAULT_CLASS if DEFAULT_CLASS in ok else ok[0]
        rows.append([btn(f"📅 {t['no']}", f"c|{t['no']}|{src}|{dst}|{date}|{c1}|{q}"),
                     btn(f"👁 {t['no']} {c1}", f"w|{t['no']}|{src}|{dst}|{date}|{c1}|{q}")])
    return {"inline_keyboard": rows}


def answer(cfg, p):
    """(text, keyboard) for a parsed query."""
    ctx = {}
    text = _answer(cfg, p, ctx)
    return text, keyboard(ctx)


def sync_note(synced):
    if not synced:
        return ""
    try:
        from datetime import timezone, timedelta
        ts_ = max(datetime.fromisoformat(x.replace("Z", "+00:00")) for x in synced)
        ist = ts_.astimezone(timezone(timedelta(hours=5, minutes=30)))
        age = int((datetime.now(timezone.utc) - ts_).total_seconds() // 60)
        return f"🕒 API డేటా సమయం: {ist.strftime('%H:%M:%S')} IST ({age} నిమిషాల క్రితం)"
    except Exception:
        return ""


# ---------- 14-day calendar ----------

def cal_mark(status):
    s = (status or "").upper().strip()
    if s.startswith(("AVAILABLE", "AVL", "CURR_AVBL")):
        return "✅"
    return "🟡" if s.startswith("RAC") else "❌"


def calendar(cfg, no, src, dst, date, cls, quota, fresh=False):
    if cls in bad_classes(no):
        return f"➖ {no} లో {cls} లేదు."
    t = {"no": no, "name": f"Train {no}", "from": src, "to": dst}
    used0, _ = ta.calls_left(cfg)
    data, _hit = get(cfg, t, cls, date, quota, fresh)
    if data is None:
        return "❔ API error (terminal లో చూడండి)"
    if data.get("success") is False:
        err = str(data.get("error") or data.get("message") or "")
        if "invalid journey class" in err.lower():
            mark_bad_class(no, cls)
            return f"➖ {no} లో {cls} లేదు."
        return "❔ " + html.escape(err or "అందుబాటులో లేదు")
    days = ta.by_date(data)
    if not days:
        return "❔ response లో తేదీలు లేవు"
    rows = []
    for d, st in days.items():
        try:
            label = datetime.strptime(d, "%d-%m-%Y").strftime("%d %b %a")
        except ValueError:
            label = d
        rows.append(f"{cal_mark(st)} {label}  {st}")
    left, _ = ta.calls_left(cfg)
    parts = [f"📅 <b>{html.escape(data.get('trainName') or t['name'])} ({no})</b>  {src}➔{dst}  💺 {cls}/{quota}",
             "<pre>" + html.escape("\n".join(rows)) + "</pre>"]
    note = sync_note([data["syncedAt"]] if data.get("syncedAt") else [])
    if note:
        parts.append(note)
    parts.append(f"<i>API calls: {used0 - left} · credits: {ta.credit_str(cfg)}</i>")
    return "\n".join(parts)


def calendar_cmd(cfg, p):
    no, date = p["train"], p["date"]
    if not no or not date:
        return "📅 ఉదా: <code>cal 12740 SC TUNI 30-12-2026 3A</code>"
    src, dst = p["src"], p["dst"]
    if not (src and dst):
        src, dst = train_route(cfg, no)
    if not src:
        return "🚉 మొదటిసారి route కూడా చెప్పండి: <code>cal 12740 SC TUNI 30-12-2026 3A</code>"
    return calendar(cfg, no, src, dst, date, (p["classes"] or [DEFAULT_CLASS])[0], p["quota"] or "GN", p.get("fresh"))


# ---------- watches ----------

def load_watches():
    return ta.load_json(WATCH_FILE, [])


def save_watches(ws):
    ta.save_json(WATCH_FILE, ws)


def interval_for(cfg, date):
    """Poll often only when the journey is near: saves credits for far-off dates."""
    base = cfg.get("watch_interval_minutes", 5)
    if not cfg.get("watch_scale_by_distance", True):
        return base
    days = (datetime.strptime(date, "%d-%m-%Y").date() - datetime.now().date()).days
    return base * 6 if days > 7 else base * 2 if days > 2 else base


def add_watches(cfg, chat, p):
    no, date = p["train"], p["date"]
    if not no or not date:
        return "👁 ఉదా: <code>watch 12740 SC TUNI 30-12-2026 3A</code>"
    if datetime.strptime(date, "%d-%m-%Y").date() < datetime.now().date():
        return "📅 ఆ తేదీ గడిచిపోయింది."
    src, dst = p["src"], p["dst"]
    if not (src and dst):
        src, dst = train_route(cfg, no)
    if not src:
        return f"🚉 మొదటిసారి route కూడా చెప్పండి: <code>watch {no} SC TUNI {date} 3A</code>"
    quota = p["quota"] or "GN"
    ws, cap, msgs = load_watches(), cfg.get("max_watches", 12), []
    for cls in (p["classes"] or [DEFAULT_CLASS]):
        if cls in bad_classes(no):
            msgs.append(f"➖ {no} లో {cls} లేదు")
            continue
        if any(w["chat"] == chat and (w["train"], w["src"], w["dst"], w["date"], w["cls"], w["quota"]) ==
               (no, src, dst, date, cls, quota) for w in ws):
            msgs.append(f"ℹ️ {cls} ఇప్పటికే watch లో ఉంది")
            continue
        if len(ws) >= cap:
            msgs.append(f"⚠️ గరిష్టంగా {cap} watch లు మాత్రమే. ముందు కొన్ని తీసివేయండి (unwatch)")
            break
        wid = max([w["id"] for w in ws], default=0) + 1
        ws.append({"id": wid, "chat": chat, "train": no, "src": src, "dst": dst, "date": date,
                   "cls": cls, "quota": quota, "last": None, "checked": 0})
        every = interval_for(cfg, date)
        per_day = int(24 * 60 / every)
        msgs.append(f"👁 Watch #{wid}: {no} {src}➔{dst} {date} {cls}/{quota}\n"
                    f"   ప్రతి {every} నిమిషాలకు చూస్తాను (రోజుకు సుమారు {per_day} calls)")
    save_watches(ws)
    msgs.append("సీట్లు లేదా RAC వస్తే మెసేజ్ పంపుతాను. ఆపడానికి: <code>unwatch &lt;నంబర్&gt;</code>")
    return "\n".join(msgs)


def list_watches(chat):
    ws = [w for w in load_watches() if w["chat"] == chat]
    if not ws:
        return "👁 Watch లు లేవు.\nఉదా: <code>watch 12740 SC TUNI 30-12-2026 3A</code>", None
    lines = ["👁 <b>మీ watch లు</b>"]
    for w in ws:
        last = f"<code>{html.escape(w['last'])}</code>" if w.get("last") else "ఇంకా చూడలేదు"
        lines.append(f"#{w['id']}  {w['train']} {w['src']}➔{w['dst']} {w['date']} {w['cls']}/{w['quota']} — {last}")
    kb = {"inline_keyboard": [[btn(f"❌ #{w['id']}", f"u|{w['id']}") for w in ws[i:i + 4]]
                              for i in range(0, len(ws), 4)]}
    return "\n".join(lines), kb


def remove_watches(chat, what):
    ws = load_watches()
    mine = [w for w in ws if w["chat"] == chat]
    if what == "all":
        gone = mine
    elif what.isdigit():
        gone = [w for w in mine if w["id"] == int(what)]
    else:
        return "ఉదా: <code>unwatch 2</code> లేదా <code>unwatch all</code>"
    if not gone:
        return "ఆ నంబర్ watch లేదు."
    ids = {w["id"] for w in gone}
    save_watches([w for w in ws if w["id"] not in ids])
    return "🗑 తీసివేశాను: " + ", ".join(f"#{i}" for i in sorted(ids))


def check_watches(cfg, send):
    """Called every loop. One API call serves every watch of the same train/class inside a 14-day window."""
    ws = load_watches()
    if not ws:
        return
    now, today = time.time(), datetime.now().date()
    rac = cfg["travel_settings"]["alert_on_rac"]
    live, changed = [], False
    for w in ws:
        if datetime.strptime(w["date"], "%d-%m-%Y").date() < today:
            send(w["chat"], f"⌛ Watch #{w['id']} ముగిసింది (తేదీ గడిచింది): {w['train']} {w['date']} {w['cls']}")
            changed = True
        else:
            live.append(w)
    due = [w for w in live if now - w["checked"] >= interval_for(cfg, w["date"]) * 60]
    due_ids = {w["id"] for w in due}
    by_base = window_fetch(cfg, due) if due else {}
    keep = []
    for w in live:
        is_due = w["id"] in due_ids
        data = window_pick(by_base, w, strict=not is_due) if by_base else None
        if not is_due and data is None:
            keep.append(w)
            continue
        w["checked"], changed = now, True
        keep.append(w)
        if data is None:
            continue
        if data.get("success") is False:
            if "invalid journey class" in str(data.get("error") or "").lower():
                mark_bad_class(w["train"], w["cls"])
                keep.remove(w)
                send(w["chat"], f"➖ Watch #{w['id']} తీసివేశాను: {w['train']} లో {w['cls']} లేదు.")
            continue
        st = ta.by_date(data).get(w["date"])
        if st is None:
            continue
        was = w.get("last")
        w["last"] = st
        if ta.bookable(st, rac) and not (was and ta.bookable(was, rac)):
            tail = "ఇప్పటికే ఉన్నాయి" if was is None else f"ఇంతకు ముందు: {was}"
            note = sync_note([data["syncedAt"]] if data.get("syncedAt") else [])
            send(w["chat"],
                 f"🚨 <b>సీట్లు వచ్చాయి!</b> (Watch #{w['id']})\n"
                 f"🚆 {html.escape(data.get('trainName') or w['train'])} ({w['train']})  {w['src']}➔{w['dst']}\n"
                 f"📅 {w['date']}   💺 {w['cls']}/{w['quota']}\n"
                 f"📊 <code>{html.escape(st)}</code>  ({tail})\n{note}\n\n"
                 f"👉 <a href='https://www.irctc.co.in/nget/train-search'>IRCTC లో సరిచూసి బుక్ చేయండి</a>",
                 {"inline_keyboard": [[btn("🔄 Refresh", f"r|{w['train']}|{w['src']}|{w['dst']}|{w['date']}|{w['cls']}|{w['quota']}"),
                                       btn("📅 Calendar", f"c|{w['train']}|{w['src']}|{w['dst']}|{w['date']}|{w['cls']}|{w['quota']}")]]})
    if changed:
        save_watches(keep)


# ---------- routing ----------

def respond(cfg, chat, text, send):
    """(reply_text, keyboard) for one incoming message."""
    words = text.lower().lstrip("/").split()
    first = words[0] if words else ""
    if first in ("usage", "credits", "topup", "balance"):
        return (credits_cmd(cfg, ["topup" if first == "topup" else "credits"] + words[1:])
                if len(words) > 1 else usage_text(cfg)), None
    if first in ("watches", "list"):
        return list_watches(chat)
    if first == "unwatch":
        return remove_watches(chat, words[1] if len(words) > 1 else ""), None
    p = parse(text)
    if first == "watch":
        return add_watches(cfg, chat, p), None
    if first in ("cal", "calendar"):
        return calendar_cmd(cfg, p), None
    if text.startswith("/") or not (p["src"] or p["dst"] or p["date"] or p["train"]):
        return HELP, None
    ta.log(f"Parsed: {p}")
    if not p["train"] or not p["classes"]:
        send(chat, "⏳ చూస్తున్నాను... ఒక్కో రైలుకు కొన్ని సెకన్లు పడుతుంది. త్వరగా కావాలంటే class కూడా చెప్పండి (ఉదా. 3A).")
    return answer(cfg, p)


# ---------- guided menus: every input offered as buttons ----------

WIZ_FILE = ta.os.path.join(ta.DIR, "wizard.json")
RECENT_FILE = ta.os.path.join(ta.DIR, "recent.json")
ORDER = ["s", "d", "t", "n", "c"]            # from, to, date, train, class
ACT_TITLE = {"check": "🔍 సీట్లు చూడండి", "watch": "👁 Watch పెట్టండి", "cal": "📅 14 రోజుల పట్టిక",
             "bview": "🗂 Board · తేదీ ఎంచుకోండి", "badd": "➕ Board కి route జోడించండి"}
# Station codes I am confident about; others can be typed, and every route you use is remembered.
STATIONS = {"SC": "Secunderabad", "HYB": "Hyderabad", "KCG": "Kacheguda", "TUNI": "Tuni",
            "RJY": "Rajahmundry", "BZA": "Vijayawada", "VSKP": "Visakhapatnam"}
MENU_LABELS = {"🗂 board": "board", "🔍 check": "check", "👁 watch": "watch", "📅 calendar": "cal",
               "📊 dashboard": "dash", "👁 my watches": "watches", "🏠 menu": "menu"}
MENU_WORDS = {"start", "menu", "help", "hi", "hello", "hey", "?", "home"}
REPLY_KEYBOARD = {"keyboard": [[{"text": "🔍 Check"}, {"text": "👁 Watch"}],
                               [{"text": "📅 Calendar"}, {"text": "🗂 Board"}],
                               [{"text": "📊 Dashboard"}],
                               [{"text": "👁 My watches"}, {"text": "🏠 Menu"}]],
                  "resize_keyboard": True, "is_persistent": True}
COMMANDS = [("menu", "బటన్ల మెనూ"), ("check", "సీట్లు చూడండి"), ("watch", "సీట్లు వస్తే చెప్పు"),
            ("calendar", "14 రోజుల పట్టిక"), ("board", "అన్ని routes ఒకేచోట"), ("dash", "Dashboard"), ("watches", "నా watch లు"),
            ("credits", "Credits లెక్క"), ("topup", "Recharge తర్వాత credits కలుపు"), ("help", "సహాయం")]


def grid(buttons, n):
    return [buttons[i:i + n] for i in range(0, len(buttons), n)]


def wz_all():
    return ta.load_json(WIZ_FILE, {})


def wz_get(chat):
    return wz_all().get(chat)


def wz_put(chat, st):
    d = wz_all()
    if st is None:
        d.pop(chat, None)
    else:
        d[chat] = st
    ta.save_json(WIZ_FILE, d)


def recent():
    return ta.load_json(RECENT_FILE, {"st": [], "dt": [], "q": []})


def note_recent(src, dst, date, train, cls, quota):
    r = recent()
    for code in (dst, src):
        if code:
            r["st"] = [code] + [c for c in r["st"] if c != code]
    r["st"] = r["st"][:8]
    if date:
        r["dt"] = ([date] + [d for d in r["dt"] if d != date])[:4]
    q = {"src": src, "dst": dst, "date": date, "train": train or "", "cls": cls or "", "quota": quota or "GN"}
    r["q"] = ([q] + [x for x in r["q"] if x != q])[:3]
    ta.save_json(RECENT_FILE, r)


def live_date(d):
    try:
        return datetime.strptime(d, "%d-%m-%Y").date() >= datetime.now().date()
    except (ValueError, TypeError):
        return False


def known_pairs(cfg):
    pairs = set()
    for key in list(cfg.get("routes", {})) + list(learned().get("routes", {})):
        if "-" in key:
            a, b = key.split("-", 1)
            pairs.add((a, b))
    return pairs


def station_label(code):
    return f"{code} · {STATIONS[code]}" if code in STATIONS else code


def station_options(cfg, field, st):
    pairs = sorted(known_pairs(cfg))
    src = st.get("s")
    if field == "s":
        pref = [a for a, b in pairs] + [b for a, b in pairs]
    else:
        pref = [b for a, b in pairs if a == src] + [a for a, b in pairs if b == src]
    out = []
    for c in pref + recent()["st"] + list(STATIONS):
        if c and c not in out and not (field == "d" and c == src):
            out.append(c)
    return out[:10]


def chips(st):
    parts = []
    if st.get("s"):
        parts.append(st["s"] + (f"➔{st['d']}" if st.get("d") else ""))
    if st.get("t"):
        parts.append("📅 " + st["t"])
    if st.get("n"):
        parts.append("🚆 " + ("అన్ని రైళ్లు" if st["n"] == "ALL" else st["n"]))
    if st.get("c"):
        parts.append("💺 " + ("అన్నీ" if st["c"] == "ALL" else st["c"]))
    if not parts:
        return ""
    return (parts[0] if parts[0].startswith(("📅", "🚆", "💺")) else "📍 " + parts[0]) + "".join(" · " + p for p in parts[1:])


def nav_row():
    return [btn("⬅️ వెనక్కి", "z|b"), btn("✖️ రద్దు", "m|home")]


def date_page(st):
    page = max(0, min(4, int(st.get("pg", 0))))           # ~60 days ahead
    today = datetime.now().date()
    days = [today + timedelta(days=page * 12 + i) for i in range(12)]
    btns = []
    for d in days:
        lab = "ఈరోజు" if d == today else "రేపు" if d == today + timedelta(days=1) else d.strftime("%d %a")
        btns.append(btn(lab, f"z|t|{d.strftime('%d-%m-%Y')}"))
    rows = []
    rec = [d for d in recent()["dt"] if live_date(d)]
    if rec:
        rows.append([btn("🕘 " + d, f"z|t|{d}") for d in rec[:3]])
    rows += grid(btns, 4)
    nav = []
    if page > 0:
        nav.append(btn("⬅️ ముందు తేదీలు", f"z|p|{page - 1}"))
    if page < 4:
        nav.append(btn("తర్వాత తేదీలు ➡️", f"z|p|{page + 1}"))
    rows.append(nav)
    rows.append([btn("✍️ వేరే తేదీ టైప్ చేయండి", "z|x|t")])
    return rows


def train_options(cfg, st):
    found = {}
    if st.get("t"):                       # search needs a date; the Board setup has none, so it skips this
        try:
            sdata, _ = get_search(cfg, st["s"], st["d"], st["t"])
            if isinstance(sdata, dict) and sdata.get("success") is not False:
                for n, nm in ta.extract_trains(sdata):
                    found[n] = nm
        except Exception as e:
            ta.log(f"Train list failed: {e}")
    for t in route_trains(cfg, st["s"], st["d"]):
        found.setdefault(t["no"], t.get("name") or f"Train {t['no']}")
    return list(found.items())[:10]


def wz_render(cfg, chat, st):
    step = next((f for f in steps(st["act"]) if not st.get(f)), None)
    if step is None:
        wz_put(chat, None)
        return wz_run(cfg, chat, st)
    wz_put(chat, st)
    head, ch = f"<b>{ACT_TITLE[st['act']]}</b>", chips(st)
    kb = []
    if step in ("s", "d"):
        q = "🚉 <b>ఎక్కడ నుంచి?</b> (From)" if step == "s" else "🚉 <b>ఎక్కడికి?</b> (To)"
        kb = grid([btn(station_label(c), f"z|{step}|{c}") for c in station_options(cfg, step, st)], 2)
        kb.append([btn("✍️ వేరే station టైప్ చేయండి", f"z|x|{step}")])
    elif step == "t":
        q = "📅 <b>ఏ తేదీ?</b> (సుమారు 60 రోజుల వరకు)"
        kb = date_page(st)
    elif step == "n":
        q = "🚆 <b>ఏ రైలు?</b>"
        opts = train_options(cfg, st)
        if st["act"] in ("check", "badd"):
            kb.append([btn("🚆 అన్ని రైళ్లు", "z|n|ALL")])
        kb += grid([btn(f"{n} {nm[:16]}", f"z|n|{n}") for n, nm in opts], 2)
        if not opts and st["act"] not in ("check", "badd"):
            q += "\n<i>ఈ route కి రైళ్ల జాబితా లేదు. రైలు నంబర్ టైప్ చేయండి.</i>"
        kb.append([btn("✍️ రైలు నంబర్ టైప్ చేయండి", "z|x|n")])
    else:  # class
        q = "💺 <b>ఏ class?</b>"
        if st["act"] == "check" and st["n"] == "ALL":
            n_tr = min(len(train_options(cfg, st)), cfg.get("max_trains_per_query", 6))
            q += f"\n<i>అన్ని classes ≈ {n_tr * 3} calls · ఒక class ≈ {n_tr} calls</i>"
        bad = bad_classes(st["n"]) if st["n"] != "ALL" else set()
        opts = [c for c in CLASSES if c not in bad]
        row = [btn(c, f"z|c|{c}") for c in opts]
        if st["act"] == "check":
            row.insert(0, btn("🎯 అన్నీ", "z|c|ALL"))
        kb.append(row)
        if st["act"] != "badd":
            kb.append([btn(f"🎫 Quota: {'General' if st.get('q', 'GN') == 'GN' else 'Tatkal'} (మార్చు)", "z|q")])
    kb.append(nav_row())
    return "\n".join(x for x in (head, ch, "", q) if x is not None), {"inline_keyboard": kb}


def wz_run(cfg, chat, st):
    act, tail = st["act"], [btn("🏠 Menu", "m|home")]
    if act == "bview":
        return board_view(cfg, chat, st["t"])
    if act == "badd":
        res = board_add(chat, st["s"], st["d"], st["n"], st["c"])
        label = f"{st['s']}➔{st['d']} · {'అన్ని రైళ్లు' if st['n'] == 'ALL' else st['n']} · {st['c']}"
        msg = {"ok": f"✅ Board కి జోడించాను: {label}", "dup": "ℹ️ ఇది ఇప్పటికే Board లో ఉంది.",
               "full": f"⚠️ Board లో గరిష్టంగా {BOARD_MAX} routes మాత్రమే. కొన్ని తీసివేయండి (🗑 Manage)."}[res]
        return msg, {"inline_keyboard": [[btn("🗂 Board చూడండి", "b|d"), btn("➕ ఇంకోటి", "b|a")], tail]}
    quota, cls = st.get("q", "GN"), st["c"]
    train = None if st["n"] == "ALL" else st["n"]
    note_recent(st["s"], st["d"], st["t"], train, cls, quota)
    p = {"train": train, "src": st["s"], "dst": st["d"], "date": st["t"], "quota": quota,
         "classes": cfg.get("default_classes", CLASSES) if cls == "ALL" else [cls], "fresh": False, "unknown": []}
    if act == "check":
        text, kb = answer(cfg, p)
        kb = kb or {"inline_keyboard": []}
        kb["inline_keyboard"].append(tail)
        return text, kb
    if act == "watch":
        return add_watches(cfg, chat, p), {"inline_keyboard": [[btn("📊 Dashboard", "d|home")] + tail]}
    text = calendar(cfg, train, st["s"], st["d"], st["t"], cls, quota)
    return text, {"inline_keyboard": [[btn("👁 ఈ రైలును watch చేయి", f"w|{train}|{st['s']}|{st['d']}|{st['t']}|{cls}|{quota}")], tail]}


def start_wizard(cfg, chat, act, pre=None):
    st = {"act": act, "q": "GN"}
    pre = pre or {}
    for k, key in (("s", "src"), ("d", "dst"), ("t", "date"), ("n", "train")):
        if pre.get(key):
            st[k] = pre[key]
    if pre.get("quota"):
        st["q"] = pre["quota"]
    if pre.get("classes") and act != "check":
        st["c"] = pre["classes"][0]
    elif pre.get("classes") and len(pre["classes"]) == 1:
        st["c"] = pre["classes"][0]
    if st.get("n") and not (st.get("s") and st.get("d")):
        src, dst = train_route(cfg, st["n"])
        if src:
            st["s"], st["d"] = src, dst
    return wz_render(cfg, chat, st)


def wz_text(cfg, chat, text):
    """Typed answer while a wizard step is waiting for text. Returns (text, kb)."""
    st = wz_get(chat)
    f, t = st["await"], text.strip()
    val = None
    if f in ("s", "d"):
        tok = re.sub(r"[^a-z]", "", t.lower())
        val = ALIASES.get(tok) or (tok.upper() if 2 <= len(tok) <= 5 else None)
    elif f == "t":
        val = parse_date(t.lower())
    elif f == "n":
        m = re.fullmatch(r"\d{5}", t)
        val = m[0] if m else None
    if f == "d" and val == st.get("s"):
        val = None
    if not val:
        hint = {"s": "Station code (ఉదా. SC) లేదా పేరు (ఉదా. Vizag)", "d": "Station code (From కి వేరుగా)",
                "t": "తేదీ (ఉదా. 30-12-2026 లేదా 30 dec)", "n": "5 అంకెల రైలు నంబర్ (ఉదా. 12740)"}[f]
        return f"❌ అర్థం కాలేదు. {hint} టైప్ చేయండి, లేదా ⬅️ వెనక్కి నొక్కండి.", {"inline_keyboard": [nav_row()]}
    st[f] = val
    st.pop("await", None)
    return wz_render(cfg, chat, st)


def menu_text(cfg, chat):
    left, _u = ta.calls_left(cfg)
    n = len([w for w in load_watches() if w["chat"] == chat])
    return ("🚆 <b>Train seat checker</b>\nఏం చేయాలనుకుంటున్నారు? బటన్ నొక్కండి 👇\n\n"
            f"👁 Watch లు: {n} · 💳 credits: {ta.credit_str(cfg)}")


def menu_kb(cfg, chat):
    rows = [[btn("🔍 సీట్లు చూడండి", "m|check"), btn("👁 Watch పెట్టండి", "m|watch")],
            [btn("📅 14 రోజుల పట్టిక", "m|cal"), btn("📊 Dashboard", "d|home")],
            [btn("🗂 Board (అన్ని routes)", "b|d")],
            [btn("👁 నా watch లు", "m|watches"), btn("💳 Usage", "d|u")]]
    for i, q in enumerate(recent()["q"][:3]):
        if live_date(q.get("date")):
            rows.append([btn(f"🕘 {q['src']}➔{q['dst']} {q['date'][:5]} {q['train'] or 'అన్ని రైళ్లు'}", f"h|{i}")])
    rows.append([btn("❓ సహాయం", "m|help")])
    return {"inline_keyboard": rows}


def wiz_callback(cfg, chat, mid, f, send, edit):
    """Buttons: m|… menu, z|… wizard step, h|i re-run a recent query."""
    def put(text, kb=None):
        edit(chat, mid, text, kb)

    if f[0] == "m":
        sub = f[1] if len(f) > 1 else "home"
        if sub == "home":
            wz_put(chat, None)
            put(menu_text(cfg, chat), menu_kb(cfg, chat))
        elif sub in ACT_TITLE:
            put(*start_wizard(cfg, chat, sub))
        elif sub == "watches":
            text, kb = list_watches(chat)
            kb = kb or {"inline_keyboard": []}
            kb["inline_keyboard"].append([btn("🏠 Menu", "m|home")])
            put(text, kb)
        elif sub == "help":
            put(HELP, {"inline_keyboard": [[btn("🏠 Menu", "m|home")]]})
        return
    if f[0] == "h":
        try:
            q = recent()["q"][int(f[1])]
        except (ValueError, IndexError):
            put("⚠️ ఇది పాత బటన్. మెనూ తెరవండి.", {"inline_keyboard": [[btn("🏠 Menu", "m|home")]]})
            return
        st = {"act": "check", "s": q["src"], "d": q["dst"], "t": q["date"], "n": q["train"] or "ALL",
              "c": q["cls"] or "ALL", "q": q["quota"]}
        put(*wz_run(cfg, chat, st))
        return
    st = wz_get(chat)
    if not st:
        put("⌛ ఈ ఎంపిక గడువు ముగిసింది. మెనూ నుంచి మళ్లీ మొదలుపెట్టండి.", {"inline_keyboard": [[btn("🏠 Menu", "m|home")]]})
        return
    sub = f[1] if len(f) > 1 else ""
    if sub in ORDER and len(f) > 2:
        if sub == "d" and f[2] == st.get("s"):
            return
        st[sub] = f[2]
        st.pop("await", None)
        if sub == "t":
            st.pop("pg", None)
    elif sub == "p" and len(f) > 2:
        st["pg"] = int(f[2])
    elif sub == "q":
        st["q"] = "TQ" if st.get("q", "GN") == "GN" else "GN"
    elif sub == "x" and len(f) > 2:
        st["await"] = f[2]
        wz_put(chat, st)
        what = {"s": "From station", "d": "To station", "t": "తేదీ", "n": "రైలు నంబర్"}[f[2]]
        ex = {"s": "SC లేదా Vizag", "d": "TUNI", "t": "30-12-2026 లేదా 30 dec", "n": "12740"}[f[2]]
        put(f"✍️ <b>{what}</b> టైప్ చేసి పంపండి (ఉదా. <code>{ex}</code>)", {"inline_keyboard": [nav_row()]})
        return
    elif sub == "b":
        if st.pop("await", None):
            pass
        else:
            filled = [k for k in ORDER if st.get(k)]
            if not filled:
                wz_put(chat, None)
                put(menu_text(cfg, chat), menu_kb(cfg, chat))
                return
            st.pop(filled[-1])
    put(*wz_render(cfg, chat, st))


def route_text(cfg, chat, text, send, edit):
    """Every typed message. Missing pieces are asked as buttons instead of failing."""
    raw = text.strip()
    low = raw.lower()
    words = low.lstrip("/").split()
    first = re.sub(r"@\w+$", "", words[0]) if words else ""
    alone = len(words) == 1

    def menu(note=""):
        wz_put(chat, None)
        send(chat, (note + "\n\n" if note else "") + menu_text(cfg, chat), menu_kb(cfg, chat))

    action = MENU_LABELS.get(low) or (first if alone else None)
    if action == "start":
        send(chat, "👇 కింద ఎప్పుడూ ఈ బటన్లు ఉంటాయి", REPLY_KEYBOARD)
    if action in MENU_WORDS or action in ("menu", "start"):
        return menu()
    if action == "board":
        t, kb = start_wizard(cfg, chat, "bview") if not board_load(chat) is None else (None, None)
        if board_load(chat):
            t, kb = start_wizard(cfg, chat, "bview")
        else:
            t, kb = board_view(cfg, chat, datetime.now().strftime("%d-%m-%Y"))
        return send(chat, t, kb)
    if action in ("dash", "dashboard"):
        t, kb = dashboard(cfg, chat, fresh=False)
        return remember_dash(chat, send(chat, t, kb), t)
    if action in ("watches", "list"):
        t, kb = list_watches(chat)
        return send(chat, t, kb)
    if action in ("check", "watch", "cal", "calendar"):
        t, kb = start_wizard(cfg, chat, {"calendar": "cal"}.get(action, action))
        return send(chat, t, kb)
    if action in ("usage", "credits", "topup"):
        return send(chat, usage_text(cfg))
    if first in ("credits", "topup", "balance"):
        return send(chat, credits_cmd(cfg, [first if first != "balance" else "credits"] + words[1:]))

    st = wz_get(chat)
    if st and st.get("await"):
        t, kb = wz_text(cfg, chat, raw)
        return send(chat, t, kb)

    if first in ("unwatch",):
        return send(chat, remove_watches(chat, words[1] if len(words) > 1 else ""))

    p = parse(raw)
    act = {"watch": "watch", "cal": "cal", "calendar": "cal"}.get(first, "check")
    if not (p["src"] or p["dst"] or p["date"] or p["train"] or p["unknown"]):
        return menu("🤔 అర్థం కాలేదు. కింద బటన్లు వాడండి:")
    if not (p["date"] or p["train"]):
        # no date and no train number: only treat the text as stations if I really know them
        known = set(STATIONS) | set(ALIASES.values()) | set(recent()["st"]) | {c for pr in known_pairs(cfg) for c in pr}
        if not any(c in known for c in (p["src"], p["dst"]) if c):
            return menu("🤔 అర్థం కాలేదు. కింద బటన్లు వాడండి:")
    src, dst = p["src"], p["dst"]
    if p["train"] and not (src and dst):
        src, dst = train_route(cfg, p["train"])
    need_train = act in ("watch", "cal")
    missing = p["unknown"] or not (src and dst) or not p["date"] or (need_train and not p["train"])
    if missing:
        pre = dict(p, src=src, dst=dst)
        if p["unknown"]:
            send(chat, "🚉 ఈ station పేరు గుర్తించలేదు: <b>" + html.escape(", ".join(p["unknown"])) + "</b>. కింద నుంచి ఎంచుకోండి:")
            pre["src"] = pre["dst"] = None
        t, kb = start_wizard(cfg, chat, act, pre)
        return send(chat, t, kb)
    wz_put(chat, None)
    reply, kb = respond(cfg, chat, raw, send)
    if kb:
        kb["inline_keyboard"].append([btn("🏠 Menu", "m|home")])
    note_recent(src, dst, p["date"], p["train"], (p["classes"] or [""])[0], p["quota"])
    send(chat, reply, kb)


# ---------- board: several routes, one message ----------

def board_load(chat):
    return ta.load_json(BOARD_FILE, {}).get(chat, [])


def board_save(chat, items):
    d = ta.load_json(BOARD_FILE, {})
    d[chat] = items
    ta.save_json(BOARD_FILE, d)


def board_add(chat, s, d, n, c):
    items = board_load(chat)
    e = {"s": s, "d": d, "n": "" if n == "ALL" else n, "c": c}
    if e in items:
        return "dup"
    if len(items) >= BOARD_MAX:
        return "full"
    board_save(chat, items + [e])
    return "ok"


def board_kb(date, only):
    return {"inline_keyboard": [
        [btn("🔄 Refresh", f"b|v|{date}|1"), btn(f"✅ సీట్లున్నవే: {'ఆన్' if only else 'ఆఫ్'}", f"b|f|{date}")],
        [btn("📅 తేదీ మార్చు", "b|d"), btn("➕ Route", "b|a"), btn("🗑 Manage", "b|m")],
        [btn("🏠 Menu", "m|home")]]}


def board_view(cfg, chat, date, fresh=False):
    """Status of every saved route on one date, in one message."""
    items = board_load(chat)
    only, rac = setting("only"), cfg["travel_settings"]["alert_on_rac"]
    if not items:
        return "🗂 <b>BOARD</b> ఖాళీగా ఉంది.\n➕ Route నొక్కి From, To, రైలు, class ఎంచుకోండి.", board_kb(date, only)
    used0, _ = ta.calls_left(cfg)
    cap = cfg.get("max_trains_per_query", 6)

    def trains_for(e):
        if e["n"]:
            return [{"no": e["n"], "name": f"Train {e['n']}"}]
        sdata, _hit = get_search(cfg, e["s"], e["d"], date, fresh)
        tr = ([{"no": n, "name": nm} for n, nm in ta.extract_trains(sdata)]
              if isinstance(sdata, dict) and sdata.get("success") is not False else [])
        return (tr or route_trains(cfg, e["s"], e["d"]))[:cap]

    per = pmap(cfg, trains_for, items)
    jobs = {}
    for e, trs in zip(items, per):
        for t in trs:
            jobs.setdefault((t["no"], e["s"], e["d"], e["c"]), {**t, "from": e["s"], "to": e["d"]})
    keys = [k for k in jobs if k[3] not in bad_classes(k[0])]
    got = dict(zip(keys, pmap(cfg, lambda k: get(cfg, jobs[k], k[3], date, "GN", fresh), keys)))
    lines, synced, hits = [f"🗂 <b>BOARD</b> · 📅 {date}" + ("  ✅ సీట్లున్నవే" if only else ""), BAR], [], 0
    for e, trs in zip(items, per):
        block = []
        for t in trs:
            k = (t["no"], e["s"], e["d"], e["c"])
            name, mark, ok, txt = t["name"], "❔", False, "API error"
            if k not in got:
                mark, txt = "➖", f"{e['c']} ఈ రైలులో లేదు"
            else:
                data, hit = got[k]
                hits += 1 if hit else 0
                if isinstance(data, dict) and data.get("syncedAt"):
                    synced.append(data["syncedAt"])
                if isinstance(data, dict) and data.get("success") is False:
                    err = str(data.get("error") or data.get("message") or "")
                    if "invalid journey class" in err.lower():
                        mark_bad_class(t["no"], e["c"])
                        mark, txt = "➖", f"{e['c']} ఈ రైలులో లేదు"
                    else:
                        txt = err[:40] or "అందుబాటులో లేదు"
                elif isinstance(data, dict):
                    name = data.get("trainName") or name
                    st = ta.by_date(data).get(date)
                    if st is None:
                        txt = "ఈ తేదీ response లో లేదు"
                    else:
                        mark, ok, txt = icon(st, rac), ta.bookable(st, rac), st
            if ok or not only:
                block.append(f"{mark} <b>{t['no']}</b> {html.escape(name)[:20]} · <code>{html.escape(txt)}</code>")
        head = f"📍 <b>{e['s']} ➔ {e['d']}</b> · {e['c']}"
        lines += [head] + (block or [f"   <i>{'సీట్లు లేవు' if only and trs else 'రైళ్లు కనబడలేదు'}</i>"])
    left, u = ta.calls_left(cfg)
    clock = sync_clock(synced)
    lines += [BAR, f"<i>API calls: {used0 - left} · cache: {hits} · credits: {ta.credit_str(cfg)}</i>"]
    if clock:
        lines.append(f"🕒 API డేటా: {clock} IST")
    return "\n".join(lines), board_kb(date, only)


def board_callback(cfg, chat, mid, f, send, edit):
    sub = f[1] if len(f) > 1 else "d"
    if sub in ("v", "f") and len(f) > 2:
        if sub == "f":
            toggle_setting("only")
        edit(chat, mid, *board_view(cfg, chat, f[2], fresh=(sub == "v" and len(f) > 3 and f[3] == "1")))
    elif sub == "d":
        edit(chat, mid, *start_wizard(cfg, chat, "bview"))
    elif sub == "a":
        edit(chat, mid, *start_wizard(cfg, chat, "badd"))
    elif sub in ("m", "x"):
        items = board_load(chat)
        if sub == "x" and len(f) > 2 and f[2].isdigit() and int(f[2]) < len(items):
            gone = items.pop(int(f[2]))
            board_save(chat, items)
            ta.log(f"Board entry removed: {gone}")
        rows = [f"🗂 <b>Board routes ({len(items)})</b>"] + [
            f"#{i + 1}  {e['s']}➔{e['d']} · {e['n'] or 'అన్ని రైళ్లు'} · {e['c']}" for i, e in enumerate(items)]
        kb = grid([btn(f"❌ #{i + 1}", f"b|x|{i}") for i in range(len(items))], 4)
        kb.append([btn("🗂 Board", "b|d"), btn("🏠 Menu", "m|home")])
        edit(chat, mid, "\n".join(rows) if items else "🗂 Board ఖాళీగా ఉంది.", {"inline_keyboard": kb})


# ---------- dashboard (one message, edited in place) ----------

IST = timezone(timedelta(hours=5, minutes=30))
DASH_FILE = ta.os.path.join(ta.DIR, "dashboard.json")
BAR = "━━━━━━━━━━━━━━"


def peek(cfg, t, cls, date, quota):
    """Newest cached response that contains `date`, whatever its age. Never calls the API."""
    base = "|".join([t["no"], t["from"], t["to"], cls, quota])
    best = None
    for e in _db()["avail"].get(base, []):
        if date in ta.by_date(e["data"]) and (best is None or e["ts"] > best["ts"]):
            best = e
    return best["data"] if best else None


def sync_clock(synced):
    try:
        t = max(datetime.fromisoformat(x.replace("Z", "+00:00")) for x in synced)
        return t.astimezone(IST).strftime("%H:%M")
    except Exception:
        return ""


NO_CREDITS_MSG = ("⛔ <b>API credits అయిపోయాయి.</b>\n"
                  "Recharge చేసిన తర్వాత ఏమీ మార్చక్కర్లేదు: తర్వాతి ప్రశ్నతోనే bot తిరిగి ప్రయత్నిస్తుంది. "
                  "లెక్క సరిచేయాలంటే <code>/topup 100000</code> లేదా <code>/credits 109980</code>.")


def usage_text(cfg):
    left, u = ta.calls_left(cfg)
    if u.get("exhausted"):
        return NO_CREDITS_MSG
    if u.get("live"):
        return (f"💳 <b>Credits: {max(left, 0):,}</b>  ✅ API నుంచి నేరుగా ({u.get('source', '')})\n"
                f"{u.get('since', '')} నుంచి వాడినవి: {u['calls']}")
    return (f"💳 <b>Credits ≈ {max(left, 0):,}</b>  (అంచనా: నేను చేసిన calls లెక్కించాను)\n"
            f"{u.get('since', '')} నుంచి వాడినవి: {u['calls']} · మొదలు: {u['credits_at_start']:,}\n\n"
            f"Recharge చేసినప్పుడు: <code>/topup 100000</code>\n"
            f"లేదా dashboard సంఖ్యతో సరిచేయడానికి: <code>/credits 109980</code>")


def credits_cmd(cfg, words):
    """/credits N  (set to the dashboard number)  |  /topup N  (add after a recharge)."""
    cmd = words[0]
    if len(words) < 2 or not words[1].replace(",", "").isdigit():
        return usage_text(cfg)
    n = int(words[1].replace(",", ""))
    if cmd == "topup":
        ta.add_credits(n)
        return f"✅ {n:,} credits కలిపాను.\n\n" + usage_text(cfg)
    ta.set_balance(n, "manual")
    return f"✅ Credits {n:,} గా సెట్ చేశాను.\n\n" + usage_text(cfg)


def dashboard(cfg, chat, fresh=False, prefix=""):
    """(text, keyboard). fresh=False reads only the cache, so it costs no API calls."""
    rac = cfg["travel_settings"]["alert_on_rac"]
    ws = [w for w in load_watches() if w["chat"] == chat]
    seen, groups, synced, rows = set(), {}, [], []
    for w in ws:
        t = {"no": w["train"], "name": f"Train {w['train']}", "from": w["src"], "to": w["dst"]}
        base = (w["train"], w["src"], w["dst"], w["cls"], w["quota"])
        if fresh:
            data, _hit = get(cfg, t, w["cls"], w["date"], w["quota"], fresh=base not in seen)
            seen.add(base)
        else:
            data = peek(cfg, t, w["cls"], w["date"], w["quota"])
        if not isinstance(data, dict) or data.get("success") is False:
            data = None
        st = w.get("last")
        if data:
            st = ta.by_date(data).get(w["date"], st)
            groups.setdefault(base, data)
            if data.get("syncedAt"):
                synced.append(data["syncedAt"])
        label = datetime.strptime(w["date"], "%d-%m-%Y").strftime("%d %b")
        q = "" if w["quota"] == "GN" else f" {w['quota']}"
        rows.append(f"{icon(st, rac) if st else '❔'} <b>#{w['id']}</b> {w['train']} {w['src']}➔{w['dst']} · {label} · {w['cls']}{q}\n"
                    f"      <code>{html.escape(st) if st else 'ఇంకా చూడలేదు'}</code>")

    out = [f"🚆 <b>DASHBOARD</b> · {datetime.now(IST).strftime('%d %b %H:%M')} IST", BAR]
    if prefix:
        out.insert(1, prefix.strip())
    if rows:
        out += [f"👁 <b>Watches ({len(ws)})</b>"] + rows
    else:
        out += ["👁 Watch లు లేవు.",
                "ఉదా: <code>watch 12740 SC TUNI 30-12-2026 3A</code>"]
    strips = []
    for base, data in groups.items():
        days = ta.by_date(data)
        if days:
            d0, d1 = list(days)[0], list(days)[-1]
            f = lambda d: datetime.strptime(d, "%d-%m-%Y").strftime("%d %b")
            strips.append(f"<b>{base[0]} {base[1]}➔{base[2]} {base[3]}</b>  {f(d0)} → {f(d1)}\n"
                          + "".join(cal_mark(s) for s in days.values()))
    if strips:
        out += [BAR, "📅 <b>14 రోజులు</b>"] + strips
    left, u = ta.calls_left(cfg)
    clock = sync_clock(synced)
    out += [BAR, f"💳 {ta.credit_str(cfg)} credits · వాడినవి {u['calls']:,}"]
    if clock:
        out.append(f"🕒 API డేటా: {clock} IST")
    if not fresh and ws:
        out.append("<i>(cache నుంచి; కొత్త డేటాకు 🔄 నొక్కండి)</i>")

    kb = [[btn("🔄 Refresh", "d|r"), btn("🗑 Manage", "d|m")], [btn("💳 Usage", "d|u")]]
    cals = [btn(f"📅 #{w['id']}", f"k|{w['train']}|{w['src']}|{w['dst']}|{w['date']}|{w['cls']}|{w['quota']}")
            for w in ws[:8]]
    kb += [cals[i:i + 4] for i in range(0, len(cals), 4)]
    return "\n".join(out), {"inline_keyboard": kb}


def dash_hash(text):
    """Hash of the body only, so the header clock alone never triggers an edit."""
    return hashlib.md5(text.split("\n", 1)[-1].encode()).hexdigest()


def remember_dash(chat, mid, text):
    if mid:
        st = ta.load_json(DASH_FILE, {})
        st[chat] = {"id": mid, "hash": dash_hash(text), "ts": time.time()}
        ta.save_json(DASH_FILE, st)


def refresh_dashboards(cfg, edit):
    """After each watch poll: update the tracked dashboard message if its content changed. No API calls."""
    st = ta.load_json(DASH_FILE, {})
    changed = False
    for chat, info in list(st.items()):
        text, kb = dashboard(cfg, chat)
        h = dash_hash(text)
        if h == info.get("hash") or time.time() - info.get("ts", 0) < 30:
            continue
        mid = edit(chat, info["id"], text, kb)
        st[chat] = {"id": mid or info["id"], "hash": h, "ts": time.time()}
        changed = True
    if changed:
        ta.save_json(DASH_FILE, st)


# ---------- buttons ----------

def on_callback(cfg, cq, send, edit):
    msg = cq.get("message") or {}
    chat = str((msg.get("chat") or {}).get("id", ""))
    mid = msg.get("message_id")
    try:
        tg_api(cfg, "answerCallbackQuery", {"callback_query_id": cq["id"]})
    except Exception:
        pass
    if chat != str(cfg["telegram"]["chat_id"]):
        return
    f = (cq.get("data") or "").split("|")
    ta.log(f"Button: {f}")
    if f[0] in ("m", "z", "h"):
        wiz_callback(cfg, chat, mid, f, send, edit)
        return
    if f[0] == "b":
        board_callback(cfg, chat, mid, f, send, edit)
        return
    back = {"inline_keyboard": [[btn("⬅️ Dashboard", "d|home")], [btn("🏠 Menu", "m|home")]]}

    def show_dash(fresh=False, prefix=""):
        text, kb = dashboard(cfg, chat, fresh, prefix)
        remember_dash(chat, edit(chat, mid, text, kb), text)

    if f[0] == "d":
        sub = f[1] if len(f) > 1 else "home"
        if sub in ("home", "r"):
            show_dash(sub == "r")
        elif sub == "u":
            edit(chat, mid, usage_text(cfg), back)
        elif sub == "m":
            text, kb = list_watches(chat)
            kb = kb or {"inline_keyboard": []}
            kb["inline_keyboard"].append([btn("⬅️ Dashboard", "d|home")])
            edit(chat, mid, text, kb)
        return
    if f[0] == "u" and len(f) > 1:
        show_dash(False, remove_watches(chat, f[1]))
        return
    if len(f) < 7:
        send(chat, "⚠️ ఈ బటన్ పాతది. మళ్లీ అడగండి.")
        return
    act, no, src, dst, date, cls, quota = f[:7]
    p = {"train": None if no == "-" else no, "src": src, "dst": dst, "date": date, "quota": quota,
         "classes": cls.split(","), "fresh": act == "r", "unknown": []}
    if act in ("r", "f"):
        if act == "f":
            toggle_setting("only")
        text, kb = answer(cfg, p)
        kb = kb or {"inline_keyboard": []}
        kb["inline_keyboard"].append([btn("🏠 Menu", "m|home")])
        edit(chat, mid, text, kb)
    elif act == "c":
        send(chat, calendar(cfg, no, src, dst, date, cls.split(",")[0], quota))
    elif act == "k":
        edit(chat, mid, calendar(cfg, no, src, dst, date, cls.split(",")[0], quota), back)
    elif act == "w":
        send(chat, add_watches(cfg, chat, p))


def tg_api(cfg, method, payload):
    url = f"https://api.telegram.org/bot{cfg['telegram']['bot_token']}/{method}"
    req = urllib.request.Request(url, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60, context=ta.CTX) as r:
        return json.loads(r.read().decode())


def make_senders(cfg):
    def send(chat, text, kb=None):
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if kb:
            payload["reply_markup"] = kb
        try:
            return (tg_api(cfg, "sendMessage", payload).get("result") or {}).get("message_id")
        except Exception as e:
            ta.log(f"Send failed: {e}")
            return None

    def edit(chat, mid, text, kb=None):
        """Edit in place; falls back to a new message if the old one can't be edited."""
        payload = {"chat_id": chat, "message_id": mid, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if kb:
            payload["reply_markup"] = kb
        try:
            tg_api(cfg, "editMessageText", payload)
            return mid
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            if "not modified" in body:
                return mid
            ta.log(f"Edit failed ({e.code}): {body[:120]}; sending a new message instead")
        except Exception as e:
            ta.log(f"Edit failed: {e}")
        return send(chat, text, kb)

    return send, edit


def main():
    cfg = ta.apply_env(ta.load_json(ta.CONFIG_FILE, None) or {})
    if not cfg.get("telegram", {}).get("bot_token") or not cfg.get("telegram", {}).get("chat_id"):
        raise SystemExit("Telegram token/chat id missing: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or config.json)")
    try:
        ta.api_key(cfg)
    except Exception:
        raise SystemExit("API key missing: set IRCTC_API_KEY (or key_file in config.json)")
    stop = {"now": False}

    def _term(signum, _frame):
        ta.log(f"Signal {signum}: finishing the current step, then stopping.")
        stop["now"] = True

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)
    allowed, offset = str(cfg["telegram"]["chat_id"]), None
    send, edit = make_senders(cfg)

    try:
        me = tg_api(cfg, "getMe", {}).get("result", {})
        ta.log(f"Connected as @{me.get('username')} ({me.get('first_name')}). Allowed chat_id: {allowed}")
        hook = tg_api(cfg, "getWebhookInfo", {}).get("result", {})
        if hook.get("url"):
            ta.log(f"Webhook is set ({hook['url']}); removing it so polling works.")
            tg_api(cfg, "deleteWebhook", {})
    except Exception as e:
        ta.log(f"Startup check failed: {e}")
    try:
        tg_api(cfg, "setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
    except Exception as e:
        ta.log(f"setMyCommands failed: {e}")
    ta.log(f"Bot running. {len(load_watches())} watch(es) active. Ctrl+C to stop.")

    last_beat = 0.0
    while not stop["now"]:
        try:
            if time.time() - last_beat > 3600:
                last_beat = time.time()
                ta.log(f"heartbeat: {len(load_watches())} watch(es), credits {ta.credit_str(cfg)}")
            res = tg_api(cfg, "getUpdates", {"timeout": 20, "offset": offset,
                                             "allowed_updates": ["message", "callback_query"]})
            for u in res.get("result", []):
                offset = u["update_id"] + 1
                try:
                    if u.get("callback_query"):
                        on_callback(cfg, u["callback_query"], send, edit)
                        continue
                    msg = u.get("message") or {}
                    chat = str((msg.get("chat") or {}).get("id", ""))
                    text = (msg.get("text") or "").strip()
                    ta.log(f"Update from chat {chat}: {text!r}")
                    if chat != allowed:
                        send(chat, f"⛔ ఈ chat ID ({chat}) అనుమతి లేదు. config.json లోని chat_id ను {chat} గా మార్చండి.")
                        continue
                    if not text:
                        continue
                    route_text(cfg, chat, text, send, edit)
                    ta.log("Replied.")
                except Exception as e:
                    import traceback
                    traceback.print_exc()
                    send(allowed, f"⚠️ Bot error: {html.escape(str(e))}")
            check_watches(cfg, send)
            refresh_dashboards(cfg, edit)
        except KeyboardInterrupt:
            break
        except Exception as e:
            ta.log(f"Bot error: {e}")
            time.sleep(5)
    ta.log("Bot stopped cleanly.")


if __name__ == "__main__":
    main()
