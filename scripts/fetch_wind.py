import csv
import gzip
import io
import json
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

TZ_AT = ZoneInfo("Europe/Vienna")
HISTORY_POINTS = 193  # 48 Stunden in 15-Minuten-Schritten (0..192)
SLOT_MINUTES = 15
CACHE_FILE = Path("wind_history_cache.json")

GEOSPHERE_CURRENT_BASE = (
    "https://dataset.api.hub.geosphere.at/v1/station/current/tawes-v1-10min"
)
GEOSPHERE_HIST_BASE = (
    "https://dataset.api.hub.geosphere.at/v1/station/historical/tawes-v1-10min"
)
# Laut GeoSphere-Metadata für tawes-v1-10min: FF = Windgeschwindigkeit, FFX = Windspitze, DD = Windrichtung
GEOSPHERE_PARAMS = "FF,FFX,DD"

DWD_ZUGSPITZE_ZIP_URL = (
    "https://opendata.dwd.de/climate_environment/CDC/observations_germany/"
    "climate/10_minutes/wind/now/10minutenwerte_wind_05792_now.zip"
)
DWD_ZUGSPITZE_EXTREME_ZIP_URL = (
    "https://opendata.dwd.de/climate_environment/CDC/observations_germany/"
    "climate/10_minutes/extreme_wind/now/10minutenwerte_extrema_wind_05792_now.zip"
)

LAWINEN_GEOJSON_URL = "https://lawinen.report/eaws_weather_stations/linea.geojson"
LAWINEN_SMET_WOCHE_URL = (
    "https://wiski.tirol.gv.at/lawine/grafiken/smet/woche/{short}.smet.gz"
)

STATIONS_META = [
    {
        "id": "zugspitze",
        "name": "Zugspitze",
        "source": "DWD Open Data",
        "interval": "10 min",
    },
    {
        "id": "hohe_munde",
        "name": "Hohe Munde",
        "source": "LWD Tirol / lawinen.report",
        "interval": "3 h",
        "match_names": ("hohe munde",),
        "match_shorts": ("TRAU1",),
        "smet_short": "TRAU1",
    },
    {
        "id": "gehrenspitze",
        "name": "Gehrenspitze",
        "source": "LWD Tirol / lawinen.report",
        "interval": "3 h",
        "match_names": ("gehrenspitze",),
        "match_shorts": ("LPUI1",),
        "smet_short": "LPUI1",
    },
    {
        "id": "patscherkofel",
        "name": "Patscherkofel",
        "source": "GeoSphere Austria TAWES",
        "interval": "10 min",
        "geosphere_id": "11126",
    },
    {
        "id": "rosshuette",
        "name": "Rosshütte",
        "source": "LWD Tirol / lawinen.report",
        "interval": "3 h",
        "match_names": ("rosshütte", "rosshuette"),
        "match_shorts": ("SROS1",),
        "smet_short": "SROS1",
    },
    {
        "id": "seefeld_ort",
        "name": "Seefeld Ort",
        "source": "GeoSphere Austria TAWES",
        "interval": "10 min",
        "geosphere_id": "11119",
    },
]


def _http_get_bytes(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AlpinWindDashboard/1.0", "Accept": "*/*"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def _http_get_json(url: str) -> dict:
    return json.loads(_http_get_bytes(url).decode("utf-8"))


def _parse_float(raw, nodata_values: set[str] | None = None) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    val = str(raw).strip()
    extra = nodata_values or set()
    if not val or val in ("-999", "-999.0", "-777", "-777.0", "NA", "nan") or val in extra:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_dwd_mess_datum(raw: str | None) -> datetime | None:
    if not raw:
        return None
    val = raw.strip()
    if len(val) == 12 and val.isdigit():
        try:
            return datetime.strptime(val, "%Y%m%d%H%M").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    return None


def _load_cache() -> dict[str, dict[str, dict]]:
    if not CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, dict[str, dict]]) -> None:
    CACHE_FILE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def _record_observation(
    cache: dict,
    station_id: str,
    dt_utc: datetime,
    avg_kmh: int,
    gust_kmh: int | None,
    dir_deg: int | None,
) -> None:
    key = dt_utc.astimezone(timezone.utc).isoformat()
    station_map = cache.setdefault(station_id, {})
    station_map[key] = {
        "avgKmh": avg_kmh,
        "gustKmh": gust_kmh,
        "dirDeg": dir_deg,
    }


def _prune_cache(cache: dict, cutoff_utc: datetime) -> None:
    for station_id in list(cache.keys()):
        station_map = cache[station_id]
        cleaned = {}
        for ts_str, obs in station_map.items():
            dt = _parse_iso_utc(ts_str)
            if dt and dt >= cutoff_utc:
                cleaned[dt.isoformat()] = obs
        cache[station_id] = cleaned


def fetch_geosphere_history(station_id: str, start_utc: datetime, end_utc: datetime) -> list[dict]:
    """Lädt echte 10-Minuten-Historie inkl. Zeitstempeln und FFX-Spitzen von GeoSphere Austria."""
    start_q = start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_q = end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    param_candidates = [GEOSPHERE_PARAMS]
    if "FF,DD" not in param_candidates:
        param_candidates.append("FF,DD")

    for params_q in param_candidates:
        url = (
            f"{GEOSPHERE_HIST_BASE}?parameters={params_q}&station_ids={station_id}"
            f"&start={start_q}&end={end_q}&output_format=geojson"
        )
        try:
            data = _http_get_json(url)
            timestamps = data.get("timestamps") or []
            rows = []
            for feat in data.get("features", []):
                props = feat.get("properties") or {}
                if str(props.get("station", "")) != station_id:
                    continue
                params = props.get("parameters") or {}
                ff_list = (params.get("FF") or {}).get("data") or []
                ffx_list = (params.get("FFX") or {}).get("data") or []
                dd_list = (params.get("DD") or {}).get("data") or []

                for i, ts_raw in enumerate(timestamps):
                    dt = _parse_iso_utc(ts_raw)
                    ff = _parse_float(ff_list[i]) if i < len(ff_list) else None
                    if not dt or ff is None:
                        continue
                    ffx = _parse_float(ffx_list[i]) if i < len(ffx_list) else None
                    dd = _parse_float(dd_list[i]) if i < len(dd_list) else None
                    rows.append({
                        "dt": dt,
                        "avgKmh": round(ff * 3.6),
                        "gustKmh": round(ffx * 3.6) if ffx is not None else None,
                        "dirDeg": round(dd) if dd is not None else None,
                    })
            if rows:
                return rows
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")[:180]
            except Exception:
                pass
            print(
                f"Warnung: GeoSphere Historie {station_id} ({params_q}) HTTP {exc.code}"
                f"{f' ({detail})' if detail else ''}."
            )
        except Exception as exc:
            print(f"Warnung: GeoSphere Historie {station_id} ({params_q}) fehlgeschlagen ({exc}).")
    return []


def _fetch_dwd_extreme_map(cutoff_utc: datetime) -> dict[datetime, float]:
    """Lädt optional Spitzenböen aus dem DWD-Extrema-ZIP für Station 05792, falls vorhanden."""
    try:
        raw_zip = _http_get_bytes(DWD_ZUGSPITZE_EXTREME_ZIP_URL)
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            txt_names = [n for n in zf.namelist() if n.lower().endswith(".txt")]
            if not txt_names:
                return {}
            content = zf.read(txt_names[0]).decode("latin-1", errors="replace")

        reader = csv.DictReader(io.StringIO(content), delimiter=";")
        out: dict[datetime, float] = {}
        for row in reader:
            clean = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            dt = _parse_dwd_mess_datum(clean.get("MESS_DATUM"))
            if not dt or dt < cutoff_utc:
                continue
            fx = _parse_float(clean.get("FX_10"))
            if fx is None:
                fx = _parse_float(clean.get("HX_10"))
            if fx is not None:
                out[dt] = fx
        return out
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            print(f"Warnung: DWD Zugspitze Extrema-Wind HTTP {exc.code}.")
        return {}
    except Exception as exc:
        print(f"Warnung: DWD Zugspitze Extrema-Wind fehlgeschlagen ({exc}).")
        return {}


def fetch_dwd_zugspitze_history(cutoff_utc: datetime) -> list[dict]:
    """Liest alle gültigen 10-Minuten-Zeilen der letzten 48h aus dem DWD-ZIP (inkl. optionaler Böen)."""
    extreme_map = _fetch_dwd_extreme_map(cutoff_utc)
    try:
        raw_zip = _http_get_bytes(DWD_ZUGSPITZE_ZIP_URL)
        with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
            txt_names = [n for n in zf.namelist() if n.lower().endswith(".txt")]
            if not txt_names:
                return []
            content = zf.read(txt_names[0]).decode("latin-1", errors="replace")

        reader = csv.DictReader(io.StringIO(content), delimiter=";")
        rows = []
        for row in reader:
            clean = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            dt = _parse_dwd_mess_datum(clean.get("MESS_DATUM"))
            ff = _parse_float(clean.get("FF_10"))
            if not dt or dt < cutoff_utc or ff is None:
                continue
            fx = _parse_float(clean.get("FX_10"))
            if fx is None:
                fx = extreme_map.get(dt)
            dd = _parse_float(clean.get("DD_10"))
            rows.append({
                "dt": dt,
                "avgKmh": round(ff * 3.6),
                "gustKmh": round(fx * 3.6) if fx is not None else None,
                "dirDeg": round(dd) if dd is not None else None,
            })
        return rows
    except Exception as exc:
        print(f"Warnung: DWD Zugspitze Historie fehlgeschlagen ({exc}).")
        return []


def fetch_lawinen_smet_history(short_name: str, cutoff_utc: datetime) -> list[dict]:
    """Lädt und parst die SMET-Wochendaten (.smet.gz) für eine LWD-Station."""
    url = LAWINEN_SMET_WOCHE_URL.format(short=short_name.upper())
    try:
        raw_gz = _http_get_bytes(url)
        text = gzip.decompress(raw_gz).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        print(f"Warnung: LWD SMET {short_name} HTTP {exc.code}.")
        return []
    except Exception as exc:
        print(f"Warnung: LWD SMET {short_name} fehlgeschlagen ({exc}).")
        return []

    fields: list[str] = []
    nodata_raw = "-777"
    in_data = False
    rows: list[dict] = []

    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s == "[DATA]":
            in_data = True
            continue
        if not in_data:
            if s.startswith("fields"):
                fields = s.split("=", 1)[1].split()
            elif s.startswith("nodata"):
                nodata_raw = s.split("=", 1)[1].strip()
            continue

        if not fields:
            continue
        parts = s.split()
        if len(parts) < len(fields):
            continue

        rec = dict(zip(fields, parts))
        dt = _parse_iso_utc(rec.get("timestamp"))
        if not dt or dt < cutoff_utc:
            continue

        nodata_set = {nodata_raw}
        vw = _parse_float(rec.get("VW"), nodata_set)
        if vw is None:
            continue
        vw_max = _parse_float(rec.get("VW_MAX"), nodata_set)
        dw = _parse_float(rec.get("DW"), nodata_set)

        rows.append({
            "dt": dt,
            "avgKmh": round(vw * 3.6),
            "gustKmh": round(vw_max * 3.6) if vw_max is not None else None,
            "dirDeg": round(dw) if dw is not None else None,
        })

    return rows


def fetch_lawinen_current() -> dict[str, dict]:
    """Liest aktuelle LWD-Werte inkl. tatsächlichem Messzeitstempel und Diagnose-Logging."""
    try:
        data = _http_get_json(LAWINEN_GEOJSON_URL)
        features = data.get("features") or []
        out = {}

        for meta in STATIONS_META:
            match_names = meta.get("match_names") or ()
            match_shorts = tuple(s.upper() for s in (meta.get("match_shorts") or ()))
            if not match_names and not match_shorts:
                continue

            matched_feats = []
            for feat in features:
                props = feat.get("properties") or {}
                name_lc = str(props.get("name") or "").lower()
                short_uc = str(props.get("shortName") or "").upper()
                if any(t in name_lc for t in match_names) or (short_uc and short_uc in match_shorts):
                    matched_feats.append(props)

            if not matched_feats:
                print(f"LWD-Info [{meta['id']}]: Kein Feature im GeoJSON gefunden (shorts={match_shorts}).")
                continue

            reasons = []
            chosen = None
            for props in matched_feats:
                raw_vw = props.get("VW")
                raw_ts = props.get("date") or props.get("timestamp")
                vw = _parse_float(raw_vw)
                dt = _parse_iso_utc(raw_ts)
                label = props.get("shortName") or props.get("name") or meta["id"]

                if vw is None:
                    reasons.append(f"{label}: VW ungültig ({raw_vw!r})")
                    continue
                if dt is None:
                    reasons.append(f"{label}: Zeitstempel ungültig ({raw_ts!r})")
                    continue

                vw_max = _parse_float(props.get("VW_MAX"))
                dw = _parse_float(props.get("DW"))
                chosen = {
                    "dt": dt,
                    "avgKmh": round(vw * 3.6),
                    "gustKmh": round(vw_max * 3.6) if vw_max is not None else None,
                    "dirDeg": round(dw) if dw is not None else None,
                }
                break

            if chosen:
                out[meta["id"]] = chosen
                if reasons:
                    print(f"LWD-Info [{meta['id']}]: Treffer nach Überspringen von {', '.join(reasons)}.")
            else:
                print(f"LWD-Warnung [{meta['id']}]: Verworfen -> {'; '.join(reasons)}.")

        return out
    except Exception as exc:
        print(f"Warnung: Lawinen.report GeoJSON fehlgeschlagen ({exc}).")
        return {}


def build_48h_grid(station_map: dict[str, dict], anchor_utc: datetime) -> dict:
    """Ordnet vorhandene echte Messungen auf die 193 15-Minuten-Slots (ohne Interpolation)."""
    floored_min = (anchor_utc.minute // SLOT_MINUTES) * SLOT_MINUTES
    end_slot = anchor_utc.replace(minute=floored_min, second=0, microsecond=0)
    start_slot = end_slot - timedelta(minutes=SLOT_MINUTES * (HISTORY_POINTS - 1))

    buckets: dict[datetime, tuple[datetime, dict]] = {}
    for ts_str, obs in station_map.items():
        dt = _parse_iso_utc(ts_str)
        if not dt or dt < start_slot - timedelta(minutes=SLOT_MINUTES) or dt > end_slot + timedelta(minutes=SLOT_MINUTES):
            continue
        diff_min = (dt - start_slot).total_seconds() / 60.0
        idx = round(diff_min / SLOT_MINUTES)
        if 0 <= idx < HISTORY_POINTS:
            slot_dt = start_slot + timedelta(minutes=idx * SLOT_MINUTES)
            prev = buckets.get(slot_dt)
            if prev is None or abs((dt - slot_dt).total_seconds()) < abs((prev[0] - slot_dt).total_seconds()):
                buckets[slot_dt] = (dt, obs)

    labels = []
    avg_series = []
    gust_series = []
    dir_series = []
    times_series = []

    for i in range(HISTORY_POINTS):
        slot_dt = start_slot + timedelta(minutes=i * SLOT_MINUTES)
        local_dt = slot_dt.astimezone(TZ_AT)
        wd = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][local_dt.weekday()]
        labels.append(f"{wd} {local_dt.strftime('%H:%M')}")

        hit = buckets.get(slot_dt)
        if hit is None:
            avg_series.append(None)
            gust_series.append(None)
            dir_series.append(None)
            times_series.append(None)
        else:
            real_dt, obs = hit
            avg_series.append(obs.get("avgKmh"))
            gust_series.append(obs.get("gustKmh"))
            dir_series.append(obs.get("dirDeg"))
            times_series.append(real_dt.isoformat())

    return {
        "labels": labels,
        "avgSeries": avg_series,
        "gustSeries": gust_series,
        "dirSeries": dir_series,
        "timesSeries": times_series,
    }


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=48, minutes=30)

    cache = _load_cache()
    _prune_cache(cache, cutoff_utc)

    # 1. GeoSphere Historie (48h)
    for meta in STATIONS_META:
        geo_id = meta.get("geosphere_id")
        if not geo_id:
            continue
        rows = fetch_geosphere_history(geo_id, cutoff_utc, now_utc)
        for r in rows:
            _record_observation(cache, meta["id"], r["dt"], r["avgKmh"], r["gustKmh"], r["dirDeg"])

    # 2. DWD Zugspitze Historie (48h)
    for r in fetch_dwd_zugspitze_history(cutoff_utc):
        _record_observation(cache, "zugspitze", r["dt"], r["avgKmh"], r["gustKmh"], r["dirDeg"])

    # 3. Lawinen.report SMET-Wochendaten (gefiltert auf 48h)
    for meta in STATIONS_META:
        smet_short = meta.get("smet_short")
        if not smet_short:
            continue
        rows = fetch_lawinen_smet_history(smet_short, cutoff_utc)
        for r in rows:
            _record_observation(cache, meta["id"], r["dt"], r["avgKmh"], r["gustKmh"], r["dirDeg"])

    # 4. Lawinen.report aktueller Snapshot (falls mit echter Messzeit)
    lawinen_now = fetch_lawinen_current()
    for st_id, r in lawinen_now.items():
        _record_observation(cache, st_id, r["dt"], r["avgKmh"], r["gustKmh"], r["dirDeg"])

    _save_cache(cache)

    stations_out = []
    latest_times = []

    for meta in STATIONS_META:
        st_id = meta["id"]
        st_map = cache.get(st_id) or {}
        if not st_map:
            print(f"Ausgabe [{st_id}]: fehlt (weder Live-LWD/SMET/GeoSphere/DWD noch Cache-Eintrag).")
            continue

        latest_ts = max(st_map.keys())
        latest_obs = st_map[latest_ts]
        latest_dt = _parse_iso_utc(latest_ts)
        if not latest_dt or latest_obs.get("avgKmh") is None:
            print(f"Ausgabe [{st_id}]: übersprungen (ungültige letzte Messung).")
            continue

        latest_times.append(latest_dt.isoformat())
        history = build_48h_grid(st_map, latest_dt)

        stations_out.append({
            "id": st_id,
            "name": meta["name"],
            "avgKmh": latest_obs["avgKmh"],
            "gustKmh": latest_obs["gustKmh"],
            "dirDeg": latest_obs["dirDeg"],
            "time": latest_dt.isoformat(),
            "source": meta["source"],
            "interval": meta["interval"],
            "status": "live",
            "history": history,
        })

    payload = {
        "timestamp": max(latest_times) if latest_times else None,
        "stations": stations_out,
    }

    Path("winddata.json").write_text(
        json.dumps(payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"winddata.json gespeichert: {len(stations_out)} Station(en) mit 48h-Historie.")


if __name__ == "__main__":
    main()
