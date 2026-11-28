#!/usr/bin/env python3
"""
Seat availability monitor -> Telegram, using api.irctc.dev.
Modes: test | probe | once | daemon      (standard library only)

  test   : send a Telegram test message
  probe  : ONE API call, prints + saves the raw response (use to verify format)
  once   : one scan
  daemon : repeat every check_interval_seconds
"""

import json
import os
import threading
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

CODE_DIR = os.path.dirname(os.path.abspath(__file__))
DIR = os.environ.get("TRAINBOT_DATA_DIR") or CODE_DIR      # state files (cache, watches, usage...)
os.makedirs(DIR, exist_ok=True)
CONFIG_FILE = os.environ.get("TRAINBOT_CONFIG") or os.path.join(CODE_DIR, "config.json")
STATE_FILE = os.path.join(DIR, "seen_status.json")
USAGE_FILE = os.path.join(DIR, "api_usage.json")
HEADERS_FILE = os.path.join(DIR, "last_headers.json")
RAW_FILE = os.path.join(DIR, "last_response.json")

# TLS is verified by default (correct on a server). Only on a network that re-signs TLS
# (e.g. a corporate proxy, which is why the Mac needed it) set TRAINBOT_INSECURE_TLS=1.
CTX = ssl.create_default_context()
if os.environ.get("TRAINBOT_INSECURE_TLS") == "1":
    CTX.check_hostname = False
    CTX.verify_mode = ssl.CERT_NONE

STATUS_RE = re.compile(
    r"^\s*(AVAILABLE|AVL|CURR_AVBL|RAC|WL|GNWL|RLWL|PQWL|RQWL|TQWL|NOT AVAILABLE|REGRET|"
    r"TRAIN DEPARTED|CANCELLED|NA)(?![A-Za-z])", re.I)


def log(msg):
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, obj):
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def telegram(cfg, text):
    tg = cfg["telegram"]
    url = f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage"
    body = json.dumps({"chat_id": tg["chat_id"], "text": text, "parse_mode": "HTML",
                       "disable_web_page_preview": True}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        log(f"Telegram HTTP {e.code}: {e.read().decode(errors='ignore')}")
    except Exception as e:
        log(f"Telegram error: {e}")
    return False


# ---------- API call budget (free plans have hard monthly limits) ----------

def calls_left(cfg):
    """Credits are one running balance (not reset monthly).
    credits_left = credits_at_start - calls counted since 'since'."""
    usage = load_json(USAGE_FILE, None)
    if not usage or "credits_at_start" not in usage:
        usage = {"credits_at_start": cfg["api"].get("credits_at_start", 0), "calls": 0,
                 "since": datetime.now().strftime("%Y-%m-%d %H:%M")}
    left = usage["credits_at_start"] - usage["calls"]
    usage["month"] = usage.get("since", "")  # label used in /usage text
    return left, usage


_usage_lock = threading.Lock()


def count_call(usage):
    """Thread-safe: re-reads the file so parallel calls never lose a count."""
    with _usage_lock:
        cur = load_json(USAGE_FILE, None) or {k: v for k, v in usage.items() if k != "month"}
        cur["calls"] = cur.get("calls", 0) + 1
        save_json(USAGE_FILE, cur)
        usage["calls"] = cur["calls"]


def api_key(cfg):
    """IRCTC_API_KEY env var first (server), else the file named in config (laptop)."""
    k = os.environ.get("IRCTC_API_KEY", "").strip()
    if k:
        return k
    with open(cfg["api"]["key_file"], encoding="utf-8") as f:
        return f.read().strip()


def apply_env(cfg):
    """Secrets and IDs from the environment override config.json, so no secret needs to live in a file."""
    tg = cfg.setdefault("telegram", {})
    tg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or tg.get("bot_token", "")
    tg["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID") or tg.get("chat_id", "")
    cfg.setdefault("api", {})
    return cfg


_last_call = [0.0]
_pace_lock = threading.Lock()


REMAIN_RE = re.compile(r"remain|left|balance|available", re.I)
USED_RE = re.compile(r"used|consum|spent|cost", re.I)
_warned = [False]


def _num(v):
    try:
        return int(float(str(v).replace(",", "").strip()))
    except (ValueError, TypeError):
        return None


def _credit_key(k):
    """Only keys that clearly mean 'remaining credits'. Rate-limit counters and 'used' counters are ignored."""
    k = str(k)
    return bool(re.search(r"credit|balance", k, re.I) and REMAIN_RE.search(k) and not USED_RE.search(k))


def find_balance(hdrs, data):
    for k, v in (hdrs or {}).items():
        if _credit_key(k) and _num(v) is not None:
            return _num(v), f"header {k}"

    def walk(node, depth, path):
        if isinstance(node, dict):
            for k, v in node.items():
                if _credit_key(k) and not isinstance(v, (dict, list)) and _num(v) is not None:
                    return _num(v), f"body {path}{k}"
                if depth < 2 and isinstance(v, dict):
                    r = walk(v, depth + 1, f"{path}{k}.")
                    if r:
                        return r
        return None
    return walk(data, 0, "")


def _no_credit(code, text):
    """True when the API says the account is out of credits (never for plain rate limits)."""
    t = str(text or "")
    if re.search(r"rate.?limit|per minute|requests/min", t, re.I):
        return False
    return code == 402 or (code in (None, 401, 403, 429) and bool(re.search(r"credit", t, re.I)))


def _patch_usage(**kv):
    with _usage_lock:
        u = load_json(USAGE_FILE, None) or {"credits_at_start": 0, "calls": 0, "since": datetime.now().strftime("%Y-%m-%d %H:%M")}
        u.update(kv)
        save_json(USAGE_FILE, u)


def set_balance(n, source="manual", live=False):
    """Replace the balance (e.g. the number from the dashboard). Counting restarts from here."""
    _patch_usage(credits_at_start=int(n), calls=0, since=datetime.now().strftime("%Y-%m-%d %H:%M"),
                 live=bool(live), source=source, exhausted=False)


def add_credits(n):
    """Top-up: new balance = what is left now (never below 0) + n."""
    left, u = calls_left({"api": {}})
    set_balance(max(left, 0) + int(n), "top-up", live=False)


def mark_exhausted(flag):
    u = load_json(USAGE_FILE, None)
    if u is not None and bool(u.get("exhausted")) != bool(flag):
        _patch_usage(exhausted=bool(flag))


def note_response(hdrs, data):
    """After every good call: save headers for inspection, clear the 'out of credits' flag,
    and adopt the balance if the API reports one."""
    try:
        if hdrs:
            save_json(HEADERS_FILE, {"saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "headers": hdrs})
    except Exception:
        pass
    found = find_balance(hdrs, data)
    u = load_json(USAGE_FILE, None)
    if u is None:
        return
    patch = {}
    if u.get("exhausted"):
        patch["exhausted"] = False
    if found and (not u.get("live") or u.get("credits_at_start", 0) - u.get("calls", 0) != found[0]):
        patch.update(credits_at_start=found[0], calls=0, live=True, source=found[1],
                     since=datetime.now().strftime("%Y-%m-%d %H:%M"))
    if patch:
        _patch_usage(**patch)


def is_live():
    return bool((load_json(USAGE_FILE, None) or {}).get("live"))


def credit_str(cfg):
    left, u = calls_left(cfg)
    if u.get("exhausted"):
        return "0 ⛔"
    return f"{max(left, 0):,}" if u.get("live") else f"≈{max(left, 0):,}"


def api_get(cfg, url, label, timeout=30):
    """Paced GET. Returns parsed JSON (also for HTTP 400 bodies). The local credit count is only an
    estimate, so it never blocks a call: the API itself decides, and says so when credits run out."""
    gap = cfg["api"].get("min_seconds_between_calls", 0.5)
    for attempt in (1, 2):
        left, usage = calls_left(cfg)
        if left <= 0 and not usage.get("live") and not _warned[0]:
            _warned[0] = True
            log("Local credit estimate is 0 (only an estimate). Trying the call anyway; the API decides.")
        with _pace_lock:                       # reserve a start slot; the sleep happens outside the lock
            now = time.time()
            start = max(now, _last_call[0] + gap)
            _last_call[0] = start
        if start > now:
            time.sleep(start - now)
        req = urllib.request.Request(url, headers={"x-api-key": api_key(cfg), "accept": "application/json",
                                                   "User-Agent": "train-alert/1.0 (personal use)"})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                raw = r.read().decode("utf-8", errors="ignore")
                hobj = getattr(r, "headers", None)
                hdrs = dict(hobj.items()) if hobj is not None else {}
            data = json.loads(raw)
            if isinstance(data, dict) and data.get("success") is False and _no_credit(
                    None, f"{data.get('error', '')} {data.get('message', '')}"):
                mark_exhausted(True)
                data["code"] = "NO_CREDITS"
                return data
            count_call(usage)
            note_response(hdrs, data)
            return data
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            if _no_credit(e.code, body):
                mark_exhausted(True)
                return {"success": False, "code": "NO_CREDITS",
                        "error": "API credits అయిపోయాయి (లేదా plan ఆగింది). Recharge చేశాక bot దానంతట తిరిగి పనిచేస్తుంది."}
            if e.code == 429:
                if attempt == 1:
                    log(f"  {label}: rate limited, waiting 30s then retrying once")
                    time.sleep(30)
                    continue
                return {"success": False, "error": "Rate limit. కాసేపు ఆగి మళ్లీ అడగండి."}
            if e.code == 400:
                try:
                    data = json.loads(body)
                    if isinstance(data, dict):
                        count_call(usage)
                        return data
                except ValueError:
                    pass
            log(f"  API HTTP {e.code} ({label}): {body[:200]}")
            return None
        except Exception as e:
            log(f"  API error ({label}): {e}")
            return None
    return None


def fetch(cfg, train, cls, date, quota=None):
    q = urllib.parse.urlencode({"from": train["from"], "to": train["to"], "date": date, "class": cls,
                                "quota": quota or cfg["travel_settings"]["quota"]})
    data = api_get(cfg, f"{cfg['api']['base_url']}/trains/{train['no']}/availability?{q}", f"{train['no']} {cls}")
    if isinstance(data, dict) and data.get("availability"):
        save_json(RAW_FILE, data)
    return data


def search_trains(cfg, src, dst, date):
    """GET /trains/search for a route+date (input DD-MM-YYYY; API wants YYYY-MM-DD)."""
    iso = datetime.strptime(norm_date(date), "%d-%m-%Y").strftime("%Y-%m-%d")
    q = urllib.parse.urlencode({"from": src, "to": dst, "date": iso})
    data = api_get(cfg, f"{cfg['api']['base_url']}/trains/search?{q}", f"search {src}-{dst}")
    if isinstance(data, dict) and data.get("success") is not False:
        save_json(os.path.join(DIR, "last_search.json"), data)
    return data


def endpoint_url(cfg, kind, a):
    """URLs for the chart / timetable / live endpoints. Dates are given as DD-MM-YYYY, sent as YYYY-MM-DD."""
    iso = lambda d: datetime.strptime(norm_date(d), "%d-%m-%Y").strftime("%Y-%m-%d")
    base = cfg["api"]["base_url"]
    if kind == "chart":      # chart <train> <boardingStation> <date> [class]
        q = urllib.parse.urlencode({"boardingStation": a[1].upper(), "date": iso(a[2]),
                                    "class": (a[3] if len(a) > 3 else "ALL").upper()})
        return f"{base}/trains/{a[0]}/chart-vacant?{q}"
    if kind == "timetable":  # timetable <station> <date>
        return f"{base}/trains/stations/{a[0].upper()}/timetable/{iso(a[1])}"
    if kind == "live":       # live <train> <date>
        return f"{base}/live/{a[0]}?" + urllib.parse.urlencode({"date": iso(a[1])})
    raise ValueError(kind)


def extract_trains(data):
    """Find (number, name) pairs anywhere in an unknown-shaped response."""
    found = {}

    def pick(d, pattern):
        for k, v in d.items():
            if re.search(pattern, k, re.I) and isinstance(v, (str, int)):
                return str(v).strip()
        return None

    def walk(node):
        if isinstance(node, dict):
            no = pick(node, r"^(train)?[_ ]?(no|num|number)$|trainno|trainnumber|train_number")
            if no and re.fullmatch(r"\d{5}", no):
                found.setdefault(no, pick(node, r"train.?name|^name$") or f"Train {no}")
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return list(found.items())


def find_statuses(node, path=""):
    """Walk any JSON; yield (path, text) for strings that look like availability statuses."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from find_statuses(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from find_statuses(v, f"{path}[{i}]")
    elif isinstance(node, str) and STATUS_RE.match(node):
        yield path, node.strip()


def norm_date(s):
    """Normalise 'D-M-YYYY' / 'DD-MM-YYYY' to 'DD-MM-YYYY'; return input if not a date."""
    try:
        return datetime.strptime(s.strip(), "%d-%m-%Y").strftime("%d-%m-%Y")
    except (ValueError, AttributeError):
        return s


def by_date(data):
    """{DD-MM-YYYY: status} from the API's availability list (dates arrive as YYYY-MM-DD)."""
    out = {}
    for d in (data.get("availability") or []):
        raw = str(d.get("date", ""))
        try:
            key = datetime.strptime(raw, "%Y-%m-%d").strftime("%d-%m-%Y")
        except ValueError:
            key = norm_date(raw)
        out[key] = d.get("status", "")
    return out


def bookable(status, rac):
    s = (status or "").upper().strip()
    if s.startswith(("AVAILABLE", "AVL", "CURR_AVBL")):
        return True
    return rac and s.startswith("RAC")


def run_once(cfg):
    ts = cfg["travel_settings"]
    state = load_json(STATE_FILE, {})
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    left, _ = calls_left(cfg)
    log(f"\n=== Scan {now} (API calls left this month: {left}) ===")

    for train in cfg["trains"]:
        for date in ts["dates"]:
            for cls in ts["classes"]:
                data = fetch(cfg, train, cls, date)
                if data is None:
                    continue
                sts = by_date(data)
                nd = norm_date(date)
                found = [(nd, sts[nd])] if nd in sts else []
                if not found:
                    log(f"  {train['no']} {cls} {date}: no status found in response. Run 'probe'.")
                    continue
                for path, status in found:
                    key = f"{train['no']}|{cls}|{date}|{path}"
                    was = state.get(key, {}).get("status", "")
                    log(f"  {train['no']} {train['name']} {cls} {date}: {status}")
                    if bookable(status, ts["alert_on_rac"]) and not bookable(was, ts["alert_on_rac"]):
                        ok = telegram(cfg,
                            f"🚨 <b>TICKETS AVAILABLE</b>\n\n"
                            f"🚆 {train['name']} ({train['no']})\n"
                            f"🚉 {train['from']} ➔ {train['to']}\n"
                            f"📅 {date}   💺 {cls} / {ts['quota']}\n"
                            f"📊 <code>{status}</code>\n⏰ {now}\n\n"
                            f"👉 <a href='https://www.irctc.co.in/nget/train-search'>Book on IRCTC</a>")
                        log("  -> alert sent" if ok else "  -> alert FAILED")
                    state[key] = {"status": status, "at": now}
                time.sleep(1)
    save_json(STATE_FILE, state)
    log("=== Scan done ===")


def main():
    cfg = apply_env(load_json(CONFIG_FILE, None) or {})
    if not cfg:
        sys.exit("config.json missing or invalid")
    mode = sys.argv[1].lstrip("-").lower() if len(sys.argv) > 1 else "once"
    ts = cfg["travel_settings"]

    if mode == "test":
        log("Telegram OK" if telegram(cfg, "🟢 Train alert bot connected") else "Telegram FAILED")
    elif mode == "probe":
        t = cfg["trains"][0]
        data = fetch(cfg, t, ts["classes"][0], ts["dates"][0])
        if data is not None:
            log(json.dumps(data, indent=2)[:3000])
            log(f"\nFull response saved to {RAW_FILE}")
    elif mode in ("chart", "timetable", "live"):
        url = endpoint_url(cfg, mode, sys.argv[2:])
        log(f"GET {url}")
        data = api_get(cfg, url, mode)
        if data is not None:
            save_json(os.path.join(DIR, f"last_{mode}.json"), data)
            log(json.dumps(data, indent=2, ensure_ascii=False)[:3500])
            log(f"\nFull response saved to last_{mode}.json")
    elif mode == "search":
        src, dst, date = sys.argv[2], sys.argv[3], sys.argv[4]
        data = search_trains(cfg, src.upper(), dst.upper(), date)
        if data is not None:
            log(json.dumps(data, indent=2)[:3500])
            log(f"\nTrains found: {extract_trains(data)}")
            log(f"Full response saved to {os.path.join(DIR, 'last_search.json')}")
    elif mode == "daemon":
        while True:
            try:
                run_once(cfg)
            except Exception as e:
                log(f"Scan error: {e}")
            time.sleep(ts["check_interval_seconds"])
    else:
        run_once(cfg)


if __name__ == "__main__":
    main()
