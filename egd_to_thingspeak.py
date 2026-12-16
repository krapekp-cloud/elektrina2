#!/usr/bin/env python3
"""
EG.D Distribuce24 (OpenAPI) -> ThingSpeak

Stáhne čtvrthodinovou spotřebu elektřiny z portálu Distribuce24 a zapíše ji do kanálu ThingSpeak
(field1 = kWh za čtvrthodinu, čas záznamu = začátek čtvrthodiny). Spouští se ručně, třeba jednou denně
z Termuxu. Při každém spuštění naváže tam, kde skončilo předchozí (stav je v souboru egd_state.json).

Použití:
  python egd_to_thingspeak.py              # stáhne nová data a zapíše je na ThingSpeak
  python egd_to_thingspeak.py --dry-run    # jen vypíše, co by zapsal, nic neodešle ani neuloží
  python egd_to_thingspeak.py --days 7     # při prvním spuštění stáhne jen posledních 7 dní (výchozí 30)

Konfigurace je v souboru egd_config.json vedle skriptu (vzor: egd_config.example.json).
Skript používá jen standardní knihovnu Pythonu, nic se neinstaluje.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.environ.get("EGD_CONFIG", os.path.join(BASE_DIR, "egd_config.json"))
STATE_FILE = os.environ.get("EGD_STATE", os.path.join(BASE_DIR, "egd_state.json"))

TOKEN_URL = os.environ.get("EGD_TOKEN_URL", "https://idm.distribuce24.cz/oauth/token")
DATA_URL = os.environ.get("EGD_DATA_URL", "https://data.distribuce24.cz/rest/spotreby")
TS_URL = os.environ.get("TS_URL", "https://api.thingspeak.com")
TS_PAUSE = float(os.environ.get("TS_PAUSE", "16"))   # ThingSpeak: jeden zápis za 15 s a kanál

CHUNK_DAYS = 28          # max. 3000 hodnot na dotaz, 28 dní * 96 = 2688
TS_BATCH = 900           # počet záznamů v jednom hromadném zápisu na ThingSpeak
# stavy hodnot, které se nezapisují (nepotvrzené nebo chybějící); ostatní se berou jako platné
BAD_STATUS = {"F", "G", "V", "IU010", "IU011"}


# ---------- pražský čas bez závislosti na databázi časových pásem ----------
def _last_sunday(year, month):
    d = datetime(year, month, 31, tzinfo=timezone.utc)
    while d.weekday() != 6:
        d -= timedelta(days=1)
    return d


def prague_offset(utc_dt):
    start = _last_sunday(utc_dt.year, 3).replace(hour=1)
    end = _last_sunday(utc_dt.year, 10).replace(hour=1)
    return timedelta(hours=2) if start <= utc_dt < end else timedelta(hours=1)


def prague_midnight_utc(day):
    for hours in (1, 2):
        cand = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(hours=hours)
        if prague_offset(cand) == timedelta(hours=hours):
            return cand
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) - timedelta(hours=1)


def prague_today():
    now = datetime.now(timezone.utc)
    return (now + prague_offset(now)).date()


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


# ---------- HTTP ----------
def http(method, url, headers=None, body=None, timeout=90):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    h = {"Accept": "application/json"}
    if body is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except urllib.error.URLError as e:
        raise SystemExit(f"Chyba spojení s {urllib.parse.urlparse(url).netloc}: {e.reason}")


ENV_KEYS = {   # proměnné prostředí mají přednost před souborem (využívá GitHub Actions)
    "EGD_EAN": "ean", "EGD_CLIENT_ID": "client_id", "EGD_CLIENT_SECRET": "client_secret", "EGD_PROFILE": "profile",
    "TS_CHANNEL_ID": "thingspeak_channel_id", "TS_WRITE_KEY": "thingspeak_write_key", "TS_READ_KEY": "thingspeak_read_key",
    "EGD_STATE_SOURCE": "state_source",
}


def load_config():
    cfg = {}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        if not any(os.environ.get(k) for k in ENV_KEYS):
            raise SystemExit(f"Chybí konfigurace {CONFIG_FILE}. Zkopírujte egd_config.example.json a vyplňte ji.")
    for env, key in ENV_KEYS.items():
        if os.environ.get(env):
            cfg[key] = os.environ[env].strip()
    need = ["ean", "client_id", "client_secret", "thingspeak_channel_id", "thingspeak_write_key"]
    missing = [k for k in need if not str(cfg.get(k, "")).strip() or "DOPLNIT" in str(cfg.get(k))]
    if missing:
        raise SystemExit("V konfiguraci chybí: " + ", ".join(missing))
    cfg.setdefault("profile", "DCQC")
    return cfg


def thingspeak_last(cfg):
    """Čas posledního záznamu v kanálu ThingSpeak (UTC), nebo None, když je kanál prázdný."""
    url = f"{TS_URL}/channels/{cfg['thingspeak_channel_id']}/feeds/last.json"
    if cfg.get("thingspeak_read_key"):
        url += "?api_key=" + urllib.parse.quote(cfg["thingspeak_read_key"])
    code, text = http("GET", url)
    if code == 404 or text.strip() in ("-1", ""):
        return None
    if code != 200:
        raise SystemExit(f"Nepodařilo se zjistit poslední záznam na ThingSpeaku (HTTP {code}). U soukromého kanálu je potřeba Read API Key.")
    try:
        created = json.loads(text).get("created_at")
    except ValueError:
        return None
    return parse_ts(created) if created else None


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def get_token(cfg):
    code, text = http("POST", TOKEN_URL, body={
        "grant_type": "client_credentials",
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "scope": "namerena_data_openapi",
    })
    if code != 200:
        raise SystemExit(f"Přihlášení k Distribuce24 selhalo (HTTP {code}). Zkontrolujte client_id a client_secret. {text[:200]}")
    try:
        return json.loads(text)["access_token"]
    except (ValueError, KeyError):
        raise SystemExit("Odpověď serveru neobsahuje access_token.")


def fetch(cfg, token, start, end):
    """Vrátí seznam (čas, kWh) pro interval [start, end), čas = začátek čtvrthodiny (UTC).
    Parametr "to" se posílá o sekundu dřív: API odmítá datum, které není nejpozději včerejšek (půlnoc dnešního dne už je dnes)."""
    q = urllib.parse.urlencode({"ean": cfg["ean"], "profile": cfg["profile"], "from": iso(start), "to": iso(end - timedelta(seconds=1)), "pageSize": 3000})
    code, text = http("GET", DATA_URL + "?" + q, headers={"Authorization": "Bearer " + token})
    if code != 200:
        raise SystemExit(f"Stažení dat selhalo (HTTP {code}) pro {start:%Y-%m-%d} až {end:%Y-%m-%d}. {text[:300]}")
    payload = json.loads(text)
    if isinstance(payload, dict):
        payload = [payload]
    out, stats = [], {}
    for block in payload:
        units = str(block.get("units", "")).upper()
        divisor = 4.0 if (units.startswith("KW") and not units.startswith("KWH")) else 1.0   # kW (průměrný výkon) -> kWh za čtvrthodinu
        for row in block.get("data", []):
            st = str(row.get("status", ""))
            stats[st] = stats.get(st, 0) + 1
            if st in BAD_STATUS or row.get("value") is None:
                continue
            out.append((parse_ts(row["timestamp"]), float(row["value"]) / divisor))
    out.sort(key=lambda x: x[0])
    print(f"  přijato {sum(stats.values())} hodnot, platných {len(out)}, jednotky {units or '?'}, stavy {stats}")
    return out


def post_thingspeak(cfg, rows):
    updates = [{"created_at": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "field1": round(v, 4)} for t, v in rows]
    url = f"{TS_URL}/channels/{cfg['thingspeak_channel_id']}/bulk_update.json"
    code, text = http("POST", url, body={"write_api_key": cfg["thingspeak_write_key"], "updates": updates})
    if code not in (200, 202):
        raise SystemExit(f"Zápis na ThingSpeak selhal (HTTP {code}): {text[:300]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="nic nezapisovat ani neukládat")
    ap.add_argument("--days", type=int, default=30, help="kolik dní zpět stáhnout při prvním spuštění (výchozí 30)")
    args = ap.parse_args()

    cfg = load_config()
    ts_state = cfg.get("state_source") == "thingspeak"      # místo souboru se čas posledního záznamu čte z ThingSpeaku
    state = {} if ts_state or (args.dry_run and not os.path.exists(STATE_FILE)) else load_state()
    today = prague_today()
    end = prague_midnight_utc(today)                       # data jsou jen do včerejška včetně
    last = thingspeak_last(cfg) if ts_state else None
    if last:
        start = last + timedelta(minutes=15)
    elif state.get("next_from"):
        start = parse_ts(state["next_from"])
    else:
        start = prague_midnight_utc(today - timedelta(days=args.days))
    print(f"Kanál ThingSpeak {cfg['thingspeak_channel_id']}, zdroj stavu: {'ThingSpeak' if ts_state else 'soubor'}, "
          f"poslední záznam: {last.strftime('%Y-%m-%d %H:%M UTC') if last else 'žádný'}")
    print(f"Dnes (Praha) {today}, konec úseku {end:%Y-%m-%d %H:%M} UTC, začátek {start:%Y-%m-%d %H:%M} UTC")
    if start >= end:
        print("Nic nového ke stažení, data jsou aktuální.")
        return
    print(f"Stahuji {start.astimezone(timezone.utc):%Y-%m-%d %H:%M} až {end:%Y-%m-%d %H:%M} (UTC), profil {cfg['profile']}")

    token = get_token(cfg)
    total_sent, total_kwh = 0, 0.0
    cur = start
    while cur < end:
        chunk_end = min(cur + timedelta(days=CHUNK_DAYS), end)
        rows = fetch(cfg, token, cur, chunk_end)
        if not rows:
            print("  V tomto období zatím nejsou platná data. Zkuste to později (data se aktualizují jednou denně odpoledne).")
            break
        if args.dry_run:
            for t, v in rows[:4] + (rows[-2:] if len(rows) > 6 else []):
                print("   ", t.strftime("%Y-%m-%d %H:%M UTC"), f"{v:.4f} kWh")
        else:
            for i in range(0, len(rows), TS_BATCH):
                batch = rows[i:i + TS_BATCH]
                if total_sent:
                    time.sleep(TS_PAUSE)
                post_thingspeak(cfg, batch)
                total_sent += len(batch)
                if not ts_state:
                    state["next_from"] = iso(batch[-1][0] + timedelta(minutes=15))
                    save_state(state)
                print(f"  zapsáno {total_sent} záznamů na ThingSpeak")
        total_kwh += sum(v for _, v in rows)
        cur = rows[-1][0] + timedelta(minutes=15)
        if rows[-1][0] + timedelta(minutes=15) < chunk_end:
            break                                           # data končí dřív než je konec úseku, nepokračovat
    print(f"Hotovo: celkem {total_kwh:.2f} kWh" + (" (zkušební běh, nic se nezapsalo)" if args.dry_run else f", zapsáno {total_sent} záznamů"))


if __name__ == "__main__":
    main()
