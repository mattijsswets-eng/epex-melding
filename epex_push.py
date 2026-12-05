"""Dagelijkse pushmelding (ntfy) voor een warmtepompboiler: welk blok van 8 uur je morgen
moet programmeren. De boiler stookt aan het begin van het blok (RUN uur), dus het blok
begint bij de goedkoopste RUN aaneengesloten uren. Omdat de boiler buitenlucht gebruikt,
wordt de prijs gecorrigeerd voor de COP op basis van de verwachte buitentemperatuur.
Bronnen: Frank Energie (EPEX day-ahead NL, met Energy-Charts als reserve), Open-Meteo (temperatuur)."""
import json
import os
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import sys

sys.stdout.reconfigure(line_buffering=True)  # logregels direct tonen in GitHub
_opener = urllib.request.build_opener()
_opener.addheaders = [("User-Agent", "Mozilla/5.0 (epex-melding)")]  # sommige sites weigeren Python
urllib.request.install_opener(_opener)

TZ = ZoneInfo("Europe/Amsterdam")
HOURS = 8   # lengte van het blok dat de app eist
RUN = int(os.environ.get("RUN_HOURS", "4"))  # uren dat de boiler echt stookt
TOPIC = os.environ["NTFY_TOPIC"]
DAY_OFFSET = int(os.environ.get("DAY_OFFSET", "1"))  # 1 = morgen, 0 = vandaag (om te testen)
LAT, LON = 51.92, 4.48   # Rotterdam
COP_PER_GRAAD = float(os.environ.get("COP_PER_GRAAD", "0.025"))  # COP stijgt ~2,5% per graad
# Vaste opslag per kWh incl. btw (energiebelasting + inkoopvergoeding leverancier).
# Telt mee omdat je die ook betaalt per kWh, en een betere COP bespaart dus ook daarop.
OPSLAG = float(os.environ.get("OPSLAG_CT", "13"))
# Verwarmingsadvies: morgen vergeleken met het gemiddelde van de afgelopen HISTORIE dagen.
HISTORIE = int(os.environ.get("HISTORIE_DAGEN", "14"))
MARGE = float(os.environ.get("MARGE_PROCENT", "15")) / 100  # zoveel % boven/onder = duur/goedkoop
# Seizoen: onder VERWARM_GRENS verwarmingsadvies, boven KOEL_GRENS koeladvies (daggemiddelde buitentemp)
VERWARM_GRENS = float(os.environ.get("VERWARM_GRENS", "15"))
KOEL_GRENS = float(os.environ.get("KOEL_GRENS", "22"))
# Weekvooruitblik (zondag): punten voor wind (NL-kust, Noord- en Midden-Duitsland) en zon/temperatuur
WIND_PUNTEN = [(53.2, 5.5), (54.0, 9.0), (51.5, 10.0)]
DAGEN = ["ma", "di", "wo", "do", "vr", "za", "zo"]


def _to_hourly(points, s0, s1):
    """points: lijst (unix_ts, prijs in EUR/MWh). Middelt kwartieren naar uren; None als de dag niet compleet is."""
    buckets = defaultdict(list)
    for ts, p in points:
        if p is not None and s0 <= ts < s1:
            buckets[ts - ts % 3600].append(p)
    expected = (s1 - s0) // 3600  # 23, 24 of 25 bij zomer/wintertijd
    hours = sorted(buckets)
    if len(hours) < expected:
        return None
    return [(h, sum(buckets[h]) / len(buckets[h])) for h in hours]


FRANK_URLS = ["https://graphql.frankenergie.nl/", "https://www.frankenergie.nl/graphql",
              "https://frank-graphql-prod.graphcdn.app/"]


def fetch_frank(start, end):
    """Zelfde bron als de Frank-app (nieuwe API sinds aug 2026). marketPrice is EUR/kWh excl. btw."""
    query = """query MarketPrices($date: String!, $resolution: PriceResolution!) {
      marketPrices(date: $date, resolution: $resolution) {
        electricityPrices { from till marketPrice } } }"""
    payload = json.dumps({"query": query, "operationName": "MarketPrices", "variables": {
        "date": start.date().isoformat(), "resolution": "PT15M"}}).encode()
    fouten = []
    for url in FRANK_URLS:
        try:
            req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                resp = json.load(r)
            data = (resp.get("data") or {}).get("marketPrices") or {}
            rows = data.get("electricityPrices") or []
            if not rows:
                fouten.append(f"{url}: {resp.get('errors') or 'geen prijzen'}")
                continue
            factor = 1 if max(abs(x["marketPrice"]) for x in rows) > 5 else 1000  # naar EUR/MWh
            return [(int(datetime.fromisoformat(x["from"].replace("Z", "+00:00")).timestamp()),
                     x["marketPrice"] * factor) for x in rows]
        except Exception as e:
            fouten.append(f"{url}: {e}")
    raise RuntimeError(" | ".join(fouten))


def fetch_energycharts(start, end):
    q = urllib.parse.urlencode({"bzn": "NL", "start": start.isoformat(), "end": end.isoformat()})
    with urllib.request.urlopen(f"https://api.energy-charts.info/price?{q}", timeout=30) as r:
        data = json.load(r)
    return list(zip(data.get("unix_seconds", []), data.get("price", [])))


def fetch_hourly(day, stil=False):
    start = datetime(day.year, day.month, day.day, tzinfo=TZ)
    end = start + timedelta(days=1)
    s0, s1 = int(start.timestamp()), int(end.timestamp())
    for name, fn in (("Frank", fetch_frank), ("Energy-Charts", fetch_energycharts)):
        try:
            hourly = _to_hourly(fn(start, end), s0, s1)
            if hourly:
                if not stil:
                    print("Prijzen via", name)
                return hourly
        except Exception as e:
            if not stil:
                print(f"{name} mislukt:", e)
    return None


def fetch_temps(day, hours_ts):
    """Verwachte buitentemperatuur per uur; None als het ophalen mislukt."""
    q = urllib.parse.urlencode({"latitude": LAT, "longitude": LON, "hourly": "temperature_2m",
                                "timeformat": "unixtime", "timezone": "Europe/Amsterdam",
                                "start_date": day.isoformat(), "end_date": day.isoformat()})
    try:
        with urllib.request.urlopen(f"https://api.open-meteo.com/v1/forecast?{q}", timeout=30) as r:
            h = json.load(r)["hourly"]
        t = dict(zip(h["time"], h["temperature_2m"]))
        temps = [t.get(ts) for ts in hours_ts]
        return None if None in temps else temps
    except Exception as e:
        print("Temperatuur ophalen mislukt:", e)
        return None


def cop_factor(temp):
    """Relatieve COP t.o.v. 7 graden. Alleen de verhouding telt voor de keuze."""
    return max(0.5, 1 + COP_PER_GRAAD * (temp - 7))


def best_start(prices):
    """Startuur waarbij de eerste RUN uren het goedkoopst zijn en het blok van 8 nog in de dag past."""
    n = len(prices)
    return min(range(n - HOURS + 1), key=lambda i: sum(prices[i:i + RUN]))


def referentie(day):
    """Gemiddelde all-in prijs (ct/kWh) over de afgelopen HISTORIE dagen; None als dat niet lukt."""
    gemiddelden = []
    for k in range(1, HISTORIE + 1):
        h = fetch_hourly(day - timedelta(days=k), stil=True)
        if h:
            gemiddelden.append(sum(p / 10 * 1.21 + OPSLAG for _, p in h) / len(h))
    if len(gemiddelden) < HISTORIE // 2:
        print(f"Te weinig historie: {len(gemiddelden)} dagen")
        return None
    return sum(gemiddelden) / len(gemiddelden)


def weekvooruitblik(maandag):
    """Grove schatting van dure/goedkope dagen ma-zo op basis van wind, zon en temperatuur.
    Ongekalibreerd: bedoeld om uitschieters te zien, niet om prijzen te voorspellen."""
    eind = maandag + timedelta(days=6)
    lats = ",".join(str(p[0]) for p in WIND_PUNTEN + [(LAT, LON)])
    lons = ",".join(str(p[1]) for p in WIND_PUNTEN + [(LAT, LON)])
    q = urllib.parse.urlencode({"latitude": lats, "longitude": lons,
                                "hourly": "wind_speed_100m,shortwave_radiation,temperature_2m",
                                "timeformat": "unixtime", "timezone": "Europe/Amsterdam",
                                "start_date": maandag.isoformat(), "end_date": eind.isoformat()})
    try:
        with urllib.request.urlopen(f"https://api.open-meteo.com/v1/forecast?{q}", timeout=30) as r:
            res = json.load(r)
    except Exception as e:
        print("Weekvooruitblik mislukt:", e)
        return None
    if isinstance(res, dict):
        res = [res]
    wind = defaultdict(list)
    zon = defaultdict(list)
    temp = defaultdict(list)
    for n, loc in enumerate(res):
        h = loc["hourly"]
        for t, w, sw, tc in zip(h["time"], h["wind_speed_100m"], h["shortwave_radiation"], h["temperature_2m"]):
            dt = datetime.fromtimestamp(t, TZ)
            if w is not None and n < len(WIND_PUNTEN):
                wind[dt.date()].append(w)
            if n == len(WIND_PUNTEN):  # Rotterdam
                if sw is not None and 8 <= dt.hour < 20:
                    zon[dt.date()].append(sw)
                if tc is not None:
                    temp[dt.date()].append(tc)
    duur, goedkoop = [], []
    for k in range(7):
        d = maandag + timedelta(days=k)
        if not wind[d]:
            continue
        w = sum(wind[d]) / len(wind[d])          # km/u op 100 m
        z = sum(zon[d]) / len(zon[d]) if zon[d] else 0   # W/m2 overdag
        t = sum(temp[d]) / len(temp[d]) if temp[d] else 10
        index = w / 30 + z / 400 + (0.3 if d.weekday() >= 5 else 0) - (0.2 if t < 3 else 0)
        naam = DAGEN[d.weekday()] + ("" if k < 4 else "*")
        if index < 0.7:
            reden = ["weinig wind"] + (["weinig zon"] if z < 150 else []) + (["koud"] if t < 3 else [])
            duur.append(f"{naam} ({', '.join(reden)})")
        elif index > 1.2:
            reden = (["veel wind"] if w > 30 else []) + (["zonnig"] if z > 250 else []) + (["weekend"] if d.weekday() >= 5 else [])
            goedkoop.append(f"{naam} ({', '.join(reden) or 'gunstig'})")
    regels = ["", "Vooruitblik komende week (schatting):"]
    regels.append("Dure dagen: " + (", ".join(duur) if duur else "geen duidelijke uitschieters"))
    regels.append("Waarschijnlijk goedkoop: " + (", ".join(goedkoop) if goedkoop else "geen duidelijke uitschieters"))
    regels.append("* = onzeker (5+ dagen vooruit)")
    return regels


def fmt(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


def main():
    day = datetime.now(TZ).date() + timedelta(days=DAY_OFFSET)
    hourly = None
    for attempt in range(13):  # max ~1 uur wachten op publicatie
        try:
            hourly = fetch_hourly(day)
        except Exception as e:
            print("Ophalen mislukt:", e)
        if hourly:
            break
        time.sleep(300)

    if not hourly:
        body, title = "Prijzen voor morgen nog niet beschikbaar. Check later zelf.", "EPEX: geen data"
    else:
        ts = [h for h, _ in hourly]
        ct = [p / 10 for _, p in hourly]  # EUR/MWh -> ct/kWh
        temps = fetch_temps(day, ts)
        if temps:
            eff = [(p * 1.21 + OPSLAG) / cop_factor(t) for p, t in zip(ct, temps)]  # all-in per eenheid warmte
        else:
            eff = ct
        i = best_start(eff)
        j = best_start(ct)  # keuze zonder COP-correctie, ter vergelijking
        run_avg = sum(ct[i:i + RUN]) / RUN
        lines = [
            f"Programmeer: {fmt(ts[i])}-{fmt(ts[i + HOURS - 1] + 3600)}",
            f"Boiler stookt ca. {fmt(ts[i])}-{fmt(ts[i + RUN - 1] + 3600)}, gem {run_avg:.1f} ct",
        ]
        if temps:
            lines.append(f"Buitentemp tijdens stoken: gem {sum(temps[i:i + RUN]) / RUN:.0f} °C")
            lines.append(f"Buitentemp etmaal: gem {sum(temps) / len(temps):.0f} °C")
            if j != i:
                lines.append(f"(Alleen op prijs was {fmt(ts[j])} gekozen; door COP nu {fmt(ts[i])})")
        else:
            lines.append("Geen temperatuurdata, gekozen op prijs alleen")
        lines.append(f"Daggemiddelde: {sum(ct) / len(ct):.1f} ct")
        lines.append("(kale EPEX-prijs, excl. belasting)")
        # Seizoensadvies: all-in daggemiddelde t.o.v. de afgelopen weken
        dag = sum(p * 1.21 + OPSLAG for p in ct) / len(ct)
        d = max(range(len(ct) - 2), key=lambda k: sum(ct[k:k + 3]))
        duurste = f"{fmt(ts[d])}-{fmt(ts[d + 2] + 3600)}"
        if temps:
            gemtemp = sum(temps) / len(temps)
        else:
            gemtemp = 10 if day.month in (10, 11, 12, 1, 2, 3, 4) else 18
        seizoen = "verwarmen" if gemtemp < VERWARM_GRENS else ("koelen" if gemtemp > KOEL_GRENS else None)
        ref = referentie(day) if seizoen else None
        if seizoen and ref:
            afw = dag / ref - 1
            kop = "Verwarming" if seizoen == "verwarmen" else "Koeling"
            if afw > MARGE:
                advies = "dure dag, thermostaat 1 graad lager" if seizoen == "verwarmen" else "dure dag, airco 1 graad hoger"
            elif afw < -MARGE:
                advies = "goedkope dag, ruim stoken mag" if seizoen == "verwarmen" else "goedkope dag, koelen mag"
            else:
                advies = "normale dag"
            lines.append(f"{kop}: {advies}")
            lines.append(f"(all-in gem {dag:.0f} ct, {afw:+.0%} t.o.v. {ref:.0f} ct afgelopen {HISTORIE} dagen)")
        if seizoen == "verwarmen":
            lines.append(f"Duurste uren: {duurste}, airco dan lager")
        elif seizoen == "koelen":
            mid = [k for k in range(len(ct) - 2) if 10 <= datetime.fromtimestamp(ts[k], TZ).hour <= 15]
            v = min(mid, key=lambda k: sum(ct[k:k + 3]))
            lines.append(f"Voorkoelen: {fmt(ts[v])}-{fmt(ts[v + 2] + 3600)} (goedkoopst overdag)")
            lines.append(f"Duurste uren: {duurste}, airco dan hoger of uit")
        else:
            lines.append(f"Duurste uren: {duurste}")
        w = min(range(len(ct) - 2), key=lambda k: sum(ct[k:k + 3]))
        lines.append(f"Vaatwasser (3 u, hele dag): {fmt(ts[w])}-{fmt(ts[w + 2] + 3600)}, gem {sum(ct[w:w + 3]) / 3:.1f} ct")
        dagstart = [k for k in range(len(ct) - 1) if 8 <= datetime.fromtimestamp(ts[k], TZ).hour <= 18]
        w2 = min(dagstart, key=lambda k: ct[k] + ct[k + 1])
        lines.append(f"Wasmachine overdag (8-20 u): {fmt(ts[w2])}-{fmt(ts[w2 + 1] + 3600)}, gem {(ct[w2] + ct[w2 + 1]) / 2:.1f} ct")
        # Zondag (of handmatige run): vooruitblik maandag t/m zondag
        if datetime.now(TZ).weekday() == 6 or os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
            vandaag = datetime.now(TZ).date()
            maandag = vandaag + timedelta(days=(7 - vandaag.weekday()) % 7 or 7)
            extra = weekvooruitblik(maandag)
            if extra:
                lines += extra
        body = "\n".join(lines)
        title = f"Boiler {DAGEN[day.weekday()]} {day.day}-{day.month}"

    req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=body.encode(),
                                 headers={"Title": title, "Tags": "zap"})
    urllib.request.urlopen(req, timeout=30)
    print(title, "\n", body)


if __name__ == "__main__":
    main()
