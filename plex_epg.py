#!/usr/bin/env python3

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import random
import re
import sys
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

EPG_OUTPUT_DIR      = "./PlexTV"                    # Zielverzeichnis für EPG-Dateien
CHANNELS_CACHE_FILE = "./PlexTV/channels.json"      # Zielverzeichnis für Kanal-Cache
SENDERLISTE_FILE    = "./PlexTV/Senderliste.txt"    # Änderungsprotokoll & Senderübersicht
OVERRIDES_FILE      = "./PlexTV/epg.json"           # Optionale EPG-Ersetzungen zwischen Regionen
CACHE_MAX_AGE_HOURS = 11.5                          # EPG/Kanalliste nach dieser Stundenzahl erneuern
CHANGELOG_DAYS      = 5                             # Aufbewahrungsdauer für +/- Änderungen in Tagen
MAX_WORKERS         = 12                            # Parallele Threads für EPG-Abruf (optimiert)
EPG_DAYS            = 6                             # Anzahl der EPG-Tage (heute + N-1)
REQUEST_TIMEOUT     = 30
LOCAL_TZ            = ZoneInfo("Europe/Berlin")

# Geografische Spoofing-IPs – aktualisieren, falls eine Region keine Kanäle mehr liefert
GEO_IPS = {
    "de": "217.0.117.58",
    "at": "2.18.68.0",
    "ch": "5.144.31.245",
}

BASE_HEADERS = {
    "Accept":              "application/json, text/plain, */*",
    "Accept-Language":     "de-DE,de;q=0.9,en;q=0.8",
    "Connection":          "keep-alive",
    "Origin":              "https://app.plex.tv",
    "Referer":             "https://app.plex.tv/",
    "Sec-Fetch-Dest":      "empty",
    "Sec-Fetch-Mode":      "cors",
    "Sec-Fetch-Site":      "same-site",
    "User-Agent":          (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    ),
    "sec-ch-ua":           '"Not A(Brand";v="8", "Chromium";v="132", "Google Chrome";v="132"',
    "sec-ch-ua-mobile":    "?0",
    "sec-ch-ua-platform":  '"Windows"',
}

BASE_PARAMS = {
    "X-Plex-Product":                  "Plex Web",
    "X-Plex-Version":                  "4.145.1",
    "X-Plex-Platform":                 "Chrome",
    "X-Plex-Platform-Version":         "132.0",
    "X-Plex-Features":                 "external-media,indirect-media,hub-style-list",
    "X-Plex-Model":                    "standalone",
    "X-Plex-Device":                   "Windows",
    "X-Plex-Device-Screen-Resolution": "1920x1080",
    "X-Plex-Provider-Version":         "7.2",
    "X-Plex-Text-Format":              "plain",
    "X-Plex-Language":                 "de",
}

_thread_local = threading.local()

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

class _InfoFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < logging.WARNING

class _BerlinFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=LOCAL_TZ)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.isoformat()

_formatter = _BerlinFormatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

_stdout_handler = logging.StreamHandler(sys.stdout)
_stdout_handler.setLevel(logging.INFO)
_stdout_handler.addFilter(_InfoFilter())
_stdout_handler.setFormatter(_formatter)

_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setLevel(logging.WARNING)
_stderr_handler.setFormatter(_formatter)

logger = logging.getLogger("plex-gen")
logger.setLevel(logging.INFO)
logger.addHandler(_stdout_handler)
logger.addHandler(_stderr_handler)

# ---------------------------------------------------------------------------
# Hilfsfunktionen & Session-Handling
# ---------------------------------------------------------------------------

def _make_session(retries: int = 3, backoff: float = 1.5) -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=retries,
        backoff_factor=backoff,
        status_forcelist=[429, 500, 502, 503, 504],
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session

def _get_thread_session() -> requests.Session:
    """Gibt eine wiederverwendbare Session pro Thread zurück (Keep-Alive)."""
    if not hasattr(_thread_local, "session"):
        _thread_local.session = _make_session(retries=3, backoff=1.5)
    return _thread_local.session

def _new_client_id() -> str:
    return str(uuid.uuid4()).replace("-", "")

def _sanitize(text: str) -> str:
    """Entfernt ungültige XML-Steuerzeichen."""
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", str(text) if text is not None else "")

def cleanup_output_dir():
    """Erstellt das Zielverzeichnis falls nötig und bereinigt alte EPG-Dateien."""
    if os.path.exists(EPG_OUTPUT_DIR):
        logger.info("Bereinige alte EPG-Dateien in %s …", os.path.abspath(EPG_OUTPUT_DIR))
        for name in os.listdir(EPG_OUTPUT_DIR):
            if (name.startswith("plex_") or name.startswith("epg-")) and name.endswith(".xml.gz"):
                fp = os.path.join(EPG_OUTPUT_DIR, name)
                try:
                    if os.path.isfile(fp) or os.path.islink(fp):
                        os.unlink(fp)
                except Exception as exc:
                    logger.warning("Konnte %s nicht löschen: %s", fp, exc)
    else:
        os.makedirs(EPG_OUTPUT_DIR, exist_ok=True)
        logger.info("EPG-Verzeichnis erstellt: %s", os.path.abspath(EPG_OUTPUT_DIR))

def write_epg_file(filename: str, content: str):
    """Schreibt eine XML-Datei mit schneller Gzip-Kompression (Stufe 6) in EPG_OUTPUT_DIR."""
    os.makedirs(EPG_OUTPUT_DIR, exist_ok=True)
    filepath = os.path.join(EPG_OUTPUT_DIR, filename + ".gz")
    with gzip.open(filepath, "wt", encoding="utf-8", compresslevel=6) as fh:
        fh.write(content)
    logger.info("Gespeichert: %s  (%d Bytes komprimiert)", filepath, os.path.getsize(filepath))

# ---------------------------------------------------------------------------
# EPG-Overrides (epg_overrides.json inkl. // und # Kommentar-Unterstützung)
# ---------------------------------------------------------------------------

def load_epg_overrides() -> dict:
    """Lädt optionale EPG-Ersetzungsregeln aus epg_overrides.json (unterstützt // und # Kommentare)."""
    if not os.path.exists(OVERRIDES_FILE):
        return {}
    try:
        with open(OVERRIDES_FILE, encoding="utf-8") as fh:
            lines = [
                line for line in fh
                if not line.lstrip().startswith(("//", "#"))
            ]
        data = json.loads("".join(lines))
        logger.info("epg_overrides.json geladen (%d Ziel-Regionen konfiguriert)", len(data))
        return data
    except Exception as exc:
        logger.warning("Konnte epg_overrides.json nicht lesen: %s", exc)
        return {}

def _find_by_id(channels: dict[str, dict], cid: str) -> dict | None:
    """Sucht einen Kanal anhand seines gridKeys oder seiner Kanal-ID."""
    if cid in channels:
        return channels[cid]
    return next((ch for ch in channels.values() if str(ch.get("id")) == str(cid)), None)

# ---------------------------------------------------------------------------
# channels.json Cache & Senderliste.txt (inkl. 5-Tage-Änderungshistorie)
# ---------------------------------------------------------------------------

def _get_cache_age_seconds(data: dict | None = None) -> float | None:
    """Ermittelt das Alter der channels.json bevorzugt über das JSON-Feld 'generated'."""
    if data is None:
        if not os.path.exists(CHANNELS_CACHE_FILE):
            return None
        try:
            with open(CHANNELS_CACHE_FILE, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return None

    gen_str = data.get("generated") if isinstance(data, dict) else None
    if gen_str:
        try:
            gen_dt = datetime.fromisoformat(gen_str)
            if gen_dt.tzinfo is None:
                gen_dt = gen_dt.replace(tzinfo=LOCAL_TZ)
            return max(0.0, (datetime.now(LOCAL_TZ) - gen_dt).total_seconds())
        except ValueError:
            pass

    if os.path.exists(CHANNELS_CACHE_FILE):
        return max(0.0, time.time() - os.path.getmtime(CHANNELS_CACHE_FILE))
    return None

def _cache_is_fresh() -> bool:
    """Prüft anhand des 'generated'-Zeitstempels in channels.json (inkl. 15 Min. Puffer), ob der Cache gültig ist."""
    age_seconds = _get_cache_age_seconds()
    if age_seconds is None:
        return False
    cache_hours = float(CACHE_MAX_AGE_HOURS[0] if isinstance(CACHE_MAX_AGE_HOURS, (tuple, list)) else CACHE_MAX_AGE_HOURS)
    max_age_seconds = max(0.0, (cache_hours - 0.25) * 3600)
    return age_seconds < max_age_seconds

def load_channels_cache() -> dict | None:
    """Lädt channels.json von der Festplatte."""
    if not os.path.exists(CHANNELS_CACHE_FILE):
        return None
    try:
        with open(CHANNELS_CACHE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        channels_data = data.get("channels", {})
        total = sum(len(v) for v in channels_data.values())
        age_seconds = _get_cache_age_seconds(data) or 0.0
        age_hours = age_seconds / 3600
        logger.info(
            "channels.json geladen – %d Regionen, %d Kanäle insgesamt (Alter: %.1f Std.)",
            len(channels_data),
            total,
            age_hours,
        )
        return channels_data
    except Exception as exc:
        logger.warning("Konnte channels.json nicht lesen: %s", exc)
        return None

def _aggregate_channels(channels_by_region: dict) -> dict[str, dict]:
    """Führt Kanäle aller Regionen zusammen: {gridKey: {'name': str, 'regions': list[str]}}."""
    region_order = ["de", "at", "ch"]
    aggregated: dict[str, dict] = {}
    for region, reg_channels in channels_by_region.items():
        reg_up = region.upper()
        for gk, ch in reg_channels.items():
            if gk not in aggregated:
                aggregated[gk] = {
                    "name": ch.get("name", gk),
                    "regions": [reg_up],
                }
            else:
                if reg_up not in aggregated[gk]["regions"]:
                    aggregated[gk]["regions"].append(reg_up)

    for info in aggregated.values():
        info["regions"].sort(key=lambda r: region_order.index(r.lower()) if r.lower() in region_order else 99)

    return aggregated

def _format_channel_label(info: dict) -> str:
    """Formatiert einen Sender als 'Sendername (DE, AT, CH)'."""
    regions_str = ", ".join(info["regions"])
    return f"{info['name']} ({regions_str})"

def _format_update_entry(sign: str, label: str) -> str:
    """Formatiert eine Update-Zeile im kompakten Status-Spalten-Stil (Variante 2)."""
    tag = "[+ NEU]" if sign == "+" else "[- WEG]"
    return f"  {tag}  {label}"

def _merge_update_entries(entries: list[str]) -> list[str]:
    """Fasst gleiche Sendernamen pro +/- Typ in einer Zeile zusammen: '  [+ NEU]  Sendername (DE, AT, CH)'."""
    region_order = ["de", "at", "ch"]
    grouped: dict[tuple[str, str], dict] = {}
    entry_re = re.compile(r"^(?:\[([+-])\s*(?:NEU|WEG)\]|([+-]))\s+(.+?)\s+\(([A-Za-z0-9_,\s]+)\)$")

    for entry in entries:
        m = entry_re.match(entry.strip())
        if not m:
            continue
        sign = m.group(1) or m.group(2)
        name, regs_raw = m.group(3).strip(), m.group(4)
        key = (sign, name.lower())
        if key not in grouped:
            grouped[key] = {"sign": sign, "name": name, "regions": []}
        for r in regs_raw.split(","):
            r_up = r.strip().upper()
            if r_up and r_up not in grouped[key]["regions"]:
                grouped[key]["regions"].append(r_up)

    result: list[str] = []
    for item in grouped.values():
        item["regions"].sort(key=lambda r: region_order.index(r.lower()) if r.lower() in region_order else 99)
        regs_str = ", ".join(item["regions"])
        result.append(_format_update_entry(item["sign"], f"{item['name']} ({regs_str})"))

    result.sort(key=lambda s: (0 if "[+ NEU]" in s else 1, s.lower()))
    return result

def _parse_existing_update_blocks(filepath: str, cutoff_dt: datetime) -> list[tuple[datetime, str, list[str]]]:
    """Liest bestehende Update-Blöcke aus Senderliste.txt und behält Einträge der letzten CHANGELOG_DAYS Tage."""
    if not os.path.exists(filepath):
        return []

    try:
        with open(filepath, encoding="utf-8") as fh:
            raw_lines = [line.rstrip("\r\n") for line in fh]
    except Exception as exc:
        logger.warning("Konnte bestehende Senderliste.txt nicht lesen: %s", exc)
        return []

    blocks: list[tuple[datetime, str, list[str]]] = []
    current_dt: datetime | None = None
    current_header: str | None = None
    current_entries: list[str] = []

    header_re = re.compile(r"^=== Update (\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2})(?:\s+([A-Za-z_/+\-0-9]+))? ===$")

    for line in raw_lines:
        if line == "=== Gesamtliste ===":
            break

        m = header_re.match(line)
        if m:
            if current_dt is not None and current_header is not None and current_entries:
                if current_dt >= cutoff_dt:
                    blocks.append((current_dt, current_header, _merge_update_entries(current_entries)))

            ts_part = m.group(1)
            try:
                parsed_dt = datetime.strptime(ts_part, "%d.%m.%Y %H:%M:%S").replace(tzinfo=LOCAL_TZ)
                current_dt = parsed_dt
                current_header = line
                current_entries = []
            except ValueError:
                current_dt = None
                current_header = None
                current_entries = []
        elif current_header is not None:
            stripped = line.strip()
            if stripped.startswith(("+ ", "- ", "[+ NEU]", "[- WEG]")):
                current_entries.append(stripped)

    if current_dt is not None and current_header is not None and current_entries:
        if current_dt >= cutoff_dt:
            blocks.append((current_dt, current_header, _merge_update_entries(current_entries)))

    return blocks

def write_senderliste(old_channels: dict, new_channels: dict):
    """Vergleicht alte und neue Senderlisten pro Region und pflegt eine 5-Tage-Historie in Senderliste.txt."""
    now_dt = datetime.now(LOCAL_TZ)
    now_str = now_dt.strftime("%d.%m.%Y %H:%M:%S %Z")
    cutoff_dt = now_dt - timedelta(days=CHANGELOG_DAYS)

    existing_blocks = _parse_existing_update_blocks(SENDERLISTE_FILE, cutoff_dt)

    new_agg = _aggregate_channels(new_channels)
    new_keys = set(new_agg.keys())

    region_order = ["de", "at", "ch"]
    all_regions = sorted(
        set(old_channels.keys()) | set(new_channels.keys()),
        key=lambda r: region_order.index(r.lower()) if r.lower() in region_order else 99,
    )

    added_grouped: dict[str, dict] = {}
    removed_grouped: dict[str, dict] = {}

    if old_channels:
        for reg in all_regions:
            reg_up = reg.upper()
            old_reg = old_channels.get(reg, {})
            new_reg = new_channels.get(reg, {})

            old_reg_keys = set(old_reg.keys())
            new_reg_keys = set(new_reg.keys())

            for k in new_reg_keys - old_reg_keys:
                name = new_reg[k].get("name", k).strip()
                norm = name.lower()
                if norm not in added_grouped:
                    added_grouped[norm] = {"name": name, "regions": [reg_up]}
                elif reg_up not in added_grouped[norm]["regions"]:
                    added_grouped[norm]["regions"].append(reg_up)

            for k in old_reg_keys - new_reg_keys:
                name = old_reg[k].get("name", k).strip()
                norm = name.lower()
                if norm not in removed_grouped:
                    removed_grouped[norm] = {"name": name, "regions": [reg_up]}
                elif reg_up not in removed_grouped[norm]["regions"]:
                    removed_grouped[norm]["regions"].append(reg_up)

    for grp in (added_grouped, removed_grouped):
        for info in grp.values():
            info["regions"].sort(key=lambda r: region_order.index(r.lower()) if r.lower() in region_order else 99)

    added_items = sorted(
        (_format_channel_label(info) for info in added_grouped.values()),
        key=lambda s: s.lower(),
    )
    removed_items = sorted(
        (_format_channel_label(info) for info in removed_grouped.values()),
        key=lambda s: s.lower(),
    )

    current_items = sorted(
        (_format_channel_label(new_agg[k]) for k in new_keys),
        key=lambda s: s.lower(),
    )

    if added_items or removed_items:
        new_entries = (
            [_format_update_entry("+", item) for item in added_items]
            + [_format_update_entry("-", item) for item in removed_items]
        )
        existing_blocks.insert(0, (now_dt, f"=== Update {now_str} ===", new_entries))

    existing_blocks.sort(key=lambda b: b[0], reverse=True)

    total_unique = len(new_agg)
    count_de = len(new_channels.get("de", {}))
    count_at = len(new_channels.get("at", {}))
    count_ch = len(new_channels.get("ch", {}))

    lines = [
        "====================================================================",
        f"PLEX LIVE TV SENDERLISTE (DACH) – Aktualisiert: {now_str}",
        f"Gesamt: {total_unique} Sender ({count_de} DE) ({count_at} AT) ({count_ch} CH)",
        "====================================================================",
        "",
    ]

    if not old_channels and not existing_blocks:
        lines.append("(Erster Abruf – noch keine Vergleichsdaten vorhanden)")
        lines.append("")
    elif not existing_blocks:
        lines.append("=== Änderungen ===")
        lines.append(f"(Keine Änderungen in den letzten {CHANGELOG_DAYS} Tagen)")
        lines.append("")
    else:
        for _, header, entries in existing_blocks:
            lines.append(header)
            lines.extend(entries)
            lines.append("")

    lines.append("=== Gesamtliste ===")
    for item in current_items:
        lines.append(item)

    os.makedirs(os.path.dirname(os.path.abspath(SENDERLISTE_FILE)), exist_ok=True)
    with open(SENDERLISTE_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")

    logger.info("Senderliste.txt aktualisiert (%s)", os.path.abspath(SENDERLISTE_FILE))

def save_channels_cache(channels_by_region: dict):
    """Speichert channels.json mit nur den 4 für EPG & Senderliste benötigten Feldern."""
    minimal_channels: dict[str, dict[str, dict]] = {}
    for region, reg_channels in channels_by_region.items():
        minimal_channels[region] = {
            gk: {
                "id":      ch.get("id", ""),
                "gridKey": ch.get("gridKey", gk),
                "name":    ch.get("name", ""),
                "logo":    ch.get("logo", ""),
            }
            for gk, ch in reg_channels.items()
        }

    payload = {
        "generated": datetime.now(LOCAL_TZ).isoformat(),
        "channels":  minimal_channels,
    }
    os.makedirs(os.path.dirname(os.path.abspath(CHANNELS_CACHE_FILE)), exist_ok=True)
    with open(CHANNELS_CACHE_FILE, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    logger.info("channels.json gespeichert – %d Regionen", len(minimal_channels))

# ---------------------------------------------------------------------------
# Plex-Token (wird parallel für alle Regionen geholt)
# ---------------------------------------------------------------------------

def get_anonymous_token(region: str = "de") -> tuple[str | None, str | None]:
    """Gibt (authToken, client_id) oder (None, None) zurück."""
    client_id = _new_client_id()
    headers   = {**BASE_HEADERS, "X-Forwarded-For": GEO_IPS.get(region, GEO_IPS["de"])}
    params    = {**BASE_PARAMS, "X-Plex-Client-Identifier": client_id}

    session = _make_session()
    try:
        for attempt in range(4):
            try:
                resp = session.post(
                    "https://clients.plex.tv/api/v2/users/anonymous",
                    headers=headers,
                    params=params,
                    timeout=15,
                )
                if resp.status_code == 429:
                    wait = (2 ** attempt) * 5 + random.uniform(0, 3)
                    logger.warning("HTTP 429 beim Token-Abruf (Versuch %d) – warte %.0f Sek.", attempt + 1, wait)
                    time.sleep(wait)
                    continue
                if resp.status_code not in (200, 201):
                    logger.warning("Token HTTP %d (%s): %s", resp.status_code, region, resp.text[:200])
                    time.sleep(2)
                    continue

                content_type = resp.headers.get("Content-Type", "")
                token = None

                if "json" in content_type:
                    try:
                        token = resp.json().get("authToken")
                    except ValueError:
                        pass
                elif "xml" in content_type:
                    try:
                        token = ET.fromstring(resp.text).attrib.get("authToken")
                    except ET.ParseError as exc:
                        logger.warning(
                            "Token-Versuch %d fehlgeschlagen (%s): XML-Parse-Fehler: %s",
                            attempt + 1, region, exc,
                        )
                        time.sleep(2)
                        continue
                else:
                    try:
                        token = resp.json().get("authToken")
                    except ValueError:
                        try:
                            token = ET.fromstring(resp.text).attrib.get("authToken")
                        except ET.ParseError:
                            logger.warning(
                                "Token-Versuch %d fehlgeschlagen (%s): unbekanntes Format bei HTTP %d",
                                attempt + 1, region, resp.status_code,
                            )
                            time.sleep(2)
                            continue

                if token:
                    logger.info("Token erfolgreich für Region=%s", region)
                    return token, client_id

                logger.warning("Token-Versuch %d fehlgeschlagen (%s): kein authToken erhalten.", attempt + 1, region)
                time.sleep(2)
            except Exception as exc:
                logger.warning("Token-Versuch %d fehlgeschlagen (%s): %s", attempt + 1, region, exc)
                time.sleep(2)
    finally:
        session.close()

    logger.error("Konnte keinen Token für Region=%s abrufen", region)
    return None, None

# ---------------------------------------------------------------------------
# Kanalsuche (läuft parallel über Genres, nur wenn Cache veraltet ist)
# ---------------------------------------------------------------------------

def _fetch_genres(session: requests.Session, token: str, client_id: str, ip: str) -> dict[str, str]:
    """GET epg.provider.plex.tv/ → {genre_slug: genre_title}"""
    headers = {**BASE_HEADERS, "X-Forwarded-For": ip}
    params  = {**BASE_PARAMS, "X-Plex-Token": token, "X-Plex-Client-Identifier": client_id}
    try:
        resp = session.get("https://epg.provider.plex.tv/", headers=headers,
                           params=params, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            logger.warning("Genre-API HTTP %d", resp.status_code)
            return {}
        genres: dict[str, str] = {}
        for feature in resp.json().get("MediaProvider", {}).get("Feature", []):
            if "GridChannelFilter" in feature:
                for g in feature["GridChannelFilter"]:
                    genres[g["identifier"]] = g["title"]
                break
        logger.info("  %d Genre-Kategorien gefunden", len(genres))
        return genres
    except Exception as exc:
        logger.warning("Fehler beim Abrufen der Genres: %s", exc)
        return {}

def _fetch_channels_for_genre(
    genre_slug: str, token: str, client_id: str, ip: str
) -> list[dict]:
    """GET epg.provider.plex.tv/lineups/plex/channels?genre={slug}"""
    url     = f"https://epg.provider.plex.tv/lineups/plex/channels?genre={genre_slug}"
    headers = {**BASE_HEADERS, "X-Forwarded-For": ip}
    params  = {**BASE_PARAMS, "X-Plex-Token": token, "X-Plex-Client-Identifier": client_id}
    session = _get_thread_session()
    try:
        resp = session.get(url, headers=headers, params=params, timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return []
        raw = resp.json().get("MediaContainer", {}).get("Channel", [])
        results = []
        for ch in raw:
            if any(m.get("drm") for m in ch.get("Media", [])):
                continue   # DRM-geschützte Kanäle überspringen
            results.append({
                "id":      ch.get("id", ""),
                "gridKey": ch.get("gridKey", ""),
                "name":    ch.get("title", ""),
                "logo":    ch.get("thumb", ""),
            })
        return results
    except Exception as exc:
        logger.warning("Fehler beim Kanalabruf (Genre=%s): %s", genre_slug, exc)
        return []

def fetch_channels_from_api(token: str, client_id: str, region: str) -> dict[str, dict]:
    """Findet alle Kanäle für *region* parallel über alle Genre-Kategorien mit fortlaufendem Log."""
    ip      = GEO_IPS.get(region, GEO_IPS["de"])
    session = _make_session()
    try:
        genres = _fetch_genres(session, token, client_id, ip)
        if not genres:
            genres = {"all": "Alle", "news": "Nachrichten", "sports": "Sport", "movies": "Filme"}

        channels: dict[str, dict] = {}
        total_genres = len(genres)
        completed_genres = 0
        start_ts = time.time()

        logger.info("[%s] Starte parallele Kanalsuche über %d Genres …", region.upper(), total_genres)

        with ThreadPoolExecutor(max_workers=min(8, total_genres)) as pool:
            futures = {
                pool.submit(_fetch_channels_for_genre, slug, token, client_id, ip): title
                for slug, title in genres.items()
            }
            for future in as_completed(futures):
                title = futures[future]
                completed_genres += 1
                for ch in future.result():
                    gk = ch["gridKey"]
                    if gk and gk not in channels:
                        channels[gk] = ch

                logger.info(
                    "[%s] Kanalsuche %d/%d (Genre: %s) – %d Kanäle bisher",
                    region.upper(), completed_genres, total_genres, title, len(channels)
                )

        elapsed = time.time() - start_ts
        logger.info("[%s] Kanalsuche abgeschlossen: %d eindeutige Kanäle (%.1fs)", region.upper(), len(channels), elapsed)
        return channels
    finally:
        session.close()

def get_channels_for_regions(
    regions: list[str],
    tokens_by_region: dict[str, tuple[str, str]],
    force_refresh: bool = False,
) -> dict[str, dict]:
    """
    Gibt {region: {gridKey: channel_dict}} zurück und vergleicht bei jedem Start.
    Nutzt die bereits abgerufenen Tokens aus *tokens_by_region*.
    """
    existing_cache = load_channels_cache() or {}

    if not force_refresh and _cache_is_fresh() and existing_cache:
        missing = [r for r in regions if r not in existing_cache]
        if not missing:
            logger.info("Alle Regionen aus dem channels.json-Cache geladen.")
            write_senderliste(existing_cache, existing_cache)
            return {r: existing_cache[r] for r in regions}
        logger.info("Fehlende Regionen im Cache: %s – werden nachgeladen.", missing)
        channels_by_region = {r: existing_cache[r] for r in regions if r in existing_cache}
        regions_to_fetch   = missing
    else:
        if force_refresh:
            logger.info("--refresh aktiv – lade Kanallisten für alle Regionen neu.")
        else:
            logger.info("channels.json veraltet oder fehlt – lade alle Regionen neu.")
        channels_by_region = {}
        regions_to_fetch   = regions

    for region in regions_to_fetch:
        logger.info("Rufe Kanalliste für Region=%s ab …", region)
        token_pair = tokens_by_region.get(region)
        if not token_pair:
            logger.error("  Überspringe %s – kein gültiger Token vorhanden", region)
            continue
        token, client_id = token_pair
        chs = fetch_channels_from_api(token, client_id, region)
        if chs:
            channels_by_region[region] = chs

    if channels_by_region:
        merged = {**existing_cache, **channels_by_region}
        write_senderliste(existing_cache, merged)
        if regions_to_fetch:
            save_channels_cache(merged)

    return channels_by_region

# ---------------------------------------------------------------------------
# EPG / XMLTV-Generierung
# ---------------------------------------------------------------------------

def _build_programme_elements(video_data: dict, channel_id: str) -> list[ET.Element]:
    """Erstellt aus normalisierten Video-Metadaten XMLTV <programme>-Elemente."""
    video_type = video_data.get("type", "").lower()
    genres     = [_sanitize(g) for g in video_data.get("genres", []) if g]
    directors  = [_sanitize(d) for d in video_data.get("directors", []) if d]
    actors     = [
        (_sanitize(a.get("tag", "")), _sanitize(a.get("role", "")))
        for a in video_data.get("actors", [])
        if a.get("tag")
    ]

    if video_type == "movie":
        title = _sanitize(video_data.get("title", "")) or "Unbekannt"
        subtitle, season, episode, art = None, None, None, None
    else:
        title    = _sanitize(video_data.get("grandparentTitle") or video_data.get("title") or "Unbekannt")
        subtitle = _sanitize(video_data.get("title", ""))
        season   = video_data.get("parentIndex")
        episode  = video_data.get("index")
        art      = video_data.get("grandparentArt") or video_data.get("art") or ""

    desc           = _sanitize(video_data.get("summary", ""))
    content_rating = _sanitize(video_data.get("contentRating", ""))
    orig_date      = video_data.get("originallyAvailableAt", "")

    programmes: list[ET.Element] = []

    for media in video_data.get("media", []):
        begins_at = media.get("beginsAt")
        ends_at   = media.get("endsAt")
        if not begins_at or not ends_at:
            continue
        try:
            start = datetime.fromtimestamp(int(begins_at), tz=LOCAL_TZ).strftime("%Y%m%d%H%M%S %z")
            stop  = datetime.fromtimestamp(int(ends_at),   tz=LOCAL_TZ).strftime("%Y%m%d%H%M%S %z")
        except (ValueError, OSError):
            continue

        prog = ET.Element("programme", channel=channel_id, start=start, stop=stop)

        t_el = ET.SubElement(prog, "title", lang="de")
        t_el.text = title

        if subtitle:
            sub_el = ET.SubElement(prog, "sub-title", lang="de")
            sub_el.text = subtitle

        if desc:
            desc_el = ET.SubElement(prog, "desc", lang="de")
            desc_el.text = desc

        if directors or actors:
            credits_el = ET.SubElement(prog, "credits")
            for director in directors:
                dir_el = ET.SubElement(credits_el, "director")
                dir_el.text = director
            for actor_name, role_name in actors:
                if role_name:
                    act_el = ET.SubElement(credits_el, "actor", role=role_name)
                else:
                    act_el = ET.SubElement(credits_el, "actor")
                act_el.text = actor_name

        for genre in genres:
            cat_el = ET.SubElement(prog, "category", lang="de")
            cat_el.text = genre

        if art:
            ET.SubElement(prog, "icon", src=art)

        if orig_date:
            date_el = ET.SubElement(prog, "date")
            date_el.text = orig_date[:10].replace("-", "")

        if season is not None and episode is not None:
            ep_on = ET.SubElement(prog, "episode-num", system="onscreen")
            ep_on.text = f"S{season}E{episode}"
            try:
                s_idx = max(0, int(season) - 1)
                e_idx = max(0, int(episode) - 1)
                ep_ns = ET.SubElement(prog, "episode-num", system="xmltv_ns")
                ep_ns.text = f"{s_idx}.{e_idx}."
            except (ValueError, TypeError):
                pass
        elif episode is not None:
            ep_on = ET.SubElement(prog, "episode-num", system="onscreen")
            ep_on.text = f"E{episode}"

        if content_rating:
            rating_el = ET.SubElement(prog, "rating")
            val_el = ET.SubElement(rating_el, "value")
            val_el.text = content_rating

        programmes.append(prog)

    return programmes

def _extract_json_media_times(video: dict) -> list[dict]:
    """Extrahiert beginsAt/endsAt aus Media-Objekten oder deren Part-Unterobjekten."""
    media_entries: list[dict] = []
    for m in video.get("Media", []):
        if m.get("beginsAt") and m.get("endsAt"):
            media_entries.append(m)
        else:
            for p in m.get("Part", []):
                if p.get("beginsAt") and p.get("endsAt"):
                    media_entries.append(p)
    return media_entries

def _extract_xml_media_times(video: ET.Element) -> list[dict]:
    """Extrahiert beginsAt/endsAt aus <Media>-Tags oder deren <Part>-Unterelementen."""
    media_entries: list[dict] = []
    for m in video.findall("Media"):
        if m.attrib.get("beginsAt") and m.attrib.get("endsAt"):
            media_entries.append(m.attrib)
        else:
            for p in m.findall("Part"):
                if p.attrib.get("beginsAt") and p.attrib.get("endsAt"):
                    media_entries.append(p.attrib)
    return media_entries

def _parse_video_from_json(video: dict, channel_id: str) -> list[ET.Element]:
    normalized = {
        "type":                  video.get("type", ""),
        "title":                 video.get("title", ""),
        "grandparentTitle":      video.get("grandparentTitle", ""),
        "year":                  video.get("year", ""),
        "parentIndex":           video.get("parentIndex"),
        "index":                 video.get("index"),
        "grandparentArt":        video.get("grandparentArt", ""),
        "art":                   video.get("art", ""),
        "summary":               video.get("summary", ""),
        "contentRating":         video.get("contentRating", ""),
        "originallyAvailableAt": video.get("originallyAvailableAt", ""),
        "genres":                [g.get("tag", "") for g in video.get("Genre", [])],
        "directors":             [d.get("tag", "") for d in video.get("Director", [])],
        "actors":                [
            {"tag": r.get("tag", ""), "role": r.get("role", "")}
            for r in video.get("Role", [])
        ],
        "media":                 _extract_json_media_times(video),
    }
    return _build_programme_elements(normalized, channel_id)

def _parse_video_to_programme(video: ET.Element, channel_id: str) -> list[ET.Element]:
    normalized = {
        "type":                  video.attrib.get("type", ""),
        "title":                 video.attrib.get("title", ""),
        "grandparentTitle":      video.attrib.get("grandparentTitle", ""),
        "year":                  video.attrib.get("year", ""),
        "parentIndex":           video.attrib.get("parentIndex"),
        "index":                 video.attrib.get("index"),
        "grandparentArt":        video.attrib.get("grandparentArt", ""),
        "art":                   video.attrib.get("art", ""),
        "summary":               video.attrib.get("summary", ""),
        "contentRating":         video.attrib.get("contentRating", ""),
        "originallyAvailableAt": video.attrib.get("originallyAvailableAt", ""),
        "genres":                [g.attrib.get("tag", "") for g in video.findall("Genre")],
        "directors":             [d.attrib.get("tag", "") for d in video.findall("Director")],
        "actors":                [
            {"tag": r.attrib.get("tag", ""), "role": r.attrib.get("role", "")}
            for r in video.findall("Role")
        ],
        "media":                 _extract_xml_media_times(video),
    }
    return _build_programme_elements(normalized, channel_id)

def _fetch_epg_for_channel(
    channel: dict,
    date_str: str,
    token: str,
    client_id: str,
    ip: str,
    target_channel_id: str | None = None,
) -> list[ET.Element]:
    """GET epg.provider.plex.tv/grid?channelGridKey={gk}&date={YYYY-MM-DD}"""
    grid_key   = channel["gridKey"]
    channel_id = target_channel_id or str(channel.get("id") or grid_key)

    headers = {
        **BASE_HEADERS,
        "Accept":                   "application/json",
        "X-Forwarded-For":          ip,
        "x-plex-client-identifier": client_id,
        "x-plex-platform-version":  "132.0",
        "x-plex-provider-version":  "7.2",
        "x-plex-token":             token,
        "x-plex-version":           "4.145.1",
    }
    params = {"channelGridKey": grid_key, "date": date_str}

    session = _get_thread_session()
    try:
        time.sleep(random.uniform(0.01, 0.03))
        resp = session.get(
            "https://epg.provider.plex.tv/grid",
            headers=headers, params=params, timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return []

        raw = resp.text.strip()
        if not raw:
            return []

        ct = resp.headers.get("Content-Type", "")
        programmes: list[ET.Element] = []

        if "json" in ct or raw.startswith("{"):
            try:
                data   = resp.json()
                mc     = data.get("MediaContainer", {})
                videos = mc.get("Metadata", []) or mc.get("Video", [])
                for v in videos:
                    programmes.extend(_parse_video_from_json(v, channel_id))
            except Exception:
                pass
            return programmes

        try:
            root = ET.fromstring(raw)
            for v in root.findall(".//Video"):
                programmes.extend(_parse_video_to_programme(v, channel_id))
        except ET.ParseError:
            pass
        return programmes

    except Exception as exc:
        logger.debug("EPG-Abruffehler für %s/%s: %s", grid_key, date_str, exc)
        return []

def _create_tv_root(region: str) -> ET.Element:
    """Erstellt das XMLTV <tv>-Wurzelelement mit Regionsnamen und aktuellem Zeitstempel."""
    timestamp = datetime.now(LOCAL_TZ).strftime("%d.%m.%Y %H:%M:%S %Z")
    return ET.Element(
        "tv",
        {
            "generator-info-name": f"Fellfresse Plex {region.upper()} EPG",
            "generator-info":      timestamp,
        },
    )

def serialize_xmltv(tv_root: ET.Element, pretty: bool = False) -> str:
    """Serialisiert ein <tv>-Element (ohne langsames Einrücken für maximale Geschwindigkeit)."""
    if pretty:
        ET.indent(tv_root, space="  ")
    xml_body = ET.tostring(tv_root, encoding="unicode")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
        f"{xml_body}\n"
    )

def build_epg_tree(
    channels:           dict[str, dict],
    token:              str,
    client_id:          str,
    region:             str,
    days:               int = EPG_DAYS,
    overrides:          dict | None = None,
    channels_by_region: dict | None = None,
    tokens_by_region:   dict | None = None,
) -> ET.Element:
    """Erstellt den XMLTV-ElementTree für *region* über *days* Tage inkl. optionaler Overrides."""
    ip    = GEO_IPS.get(region, GEO_IPS["de"])
    today = datetime.now(LOCAL_TZ)
    dates = [(today + timedelta(days=d)).strftime("%Y-%m-%d") for d in range(days)]

    tv_root = _create_tv_root(region)

    for gk, ch in channels.items():
        cid  = str(ch.get("id") or gk)
        name = _sanitize(ch.get("name", gk))
        logo = ch.get("logo", "")

        ch_el   = ET.SubElement(tv_root, "channel", id=cid)
        disp_el = ET.SubElement(ch_el, "display-name")
        disp_el.text = name
        if logo:
            ET.SubElement(ch_el, "icon", src=logo)

    tasks = []
    reg_overrides      = (overrides or {}).get(region, {})
    all_region_chs     = channels_by_region or {}
    all_region_tokens  = tokens_by_region or {}

    for gk, ch in channels.items():
        target_cid = str(ch.get("id") or gk)
        fetch_ch, f_tok, f_cid, f_ip = ch, token, client_id, ip

        rule = reg_overrides.get(target_cid) or reg_overrides.get(gk)
        if rule and isinstance(rule, (list, tuple)) and len(rule) >= 2:
            src_reg, src_id = str(rule[0]).lower(), str(rule[1])
            src_ch = _find_by_id(all_region_chs.get(src_reg, {}), src_id)
            if src_ch and src_reg in all_region_tokens:
                fetch_ch = src_ch
                f_tok, f_cid = all_region_tokens[src_reg]
                f_ip = GEO_IPS.get(src_reg, ip)
                logger.info(
                    "[%s] Override: '%s' (%s) nutzt EPG von '%s' (%s)",
                    region.upper(), ch.get("name", target_cid), target_cid,
                    src_ch.get("name", src_id), src_reg.upper(),
                )
            else:
                logger.warning(
                    "[%s] Override für '%s' (%s) -> '%s' (%s) konnte nicht aufgelöst werden.",
                    region.upper(), ch.get("name", target_cid), target_cid, src_id, src_reg.upper(),
                )

        for date in dates:
            tasks.append((fetch_ch, target_cid, date, f_tok, f_cid, f_ip))

    total_tasks = len(tasks)
    logger.info("[%s] Starte EPG-Abruf: %d Kanäle × %d Tage = %d Anfragen …",
                region.upper(), len(channels), days, total_tasks)

    all_progs: list[ET.Element] = []
    completed_tasks = 0
    start_ts = time.time()
    log_step = max(1, total_tasks // 10)  # Alle 10 % eine fortlaufende Log-Zeile

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = [
            pool.submit(_fetch_epg_for_channel, fetch_ch, date, f_tok, f_cid, f_ip, target_cid)
            for fetch_ch, target_cid, date, f_tok, f_cid, f_ip in tasks
        ]
        for future in as_completed(futures):
            progs = future.result()
            completed_tasks += 1

            if progs:
                all_progs.extend(progs)

            if completed_tasks % log_step == 0 or completed_tasks == total_tasks:
                percent = (completed_tasks / total_tasks) * 100
                elapsed = time.time() - start_ts
                logger.info(
                    "[%s] Fortschritt: %d/%d (%.0f%%) – %d Sendungen (%.1fs)",
                    region.upper(), completed_tasks, total_tasks, percent, len(all_progs), elapsed
                )

    seen: set[tuple[str, str, str]] = set()
    unique_progs: list[ET.Element] = []
    for prog in all_progs:
        key = (prog.attrib["channel"], prog.attrib["start"], prog.attrib["stop"])
        if key not in seen:
            seen.add(key)
            unique_progs.append(prog)

    unique_progs.sort(key=lambda p: (p.attrib["channel"], p.attrib["start"]))
    tv_root.extend(unique_progs)

    logger.info("[%s] Abgeschlossen: %d eindeutige Sendungen gesammelt", region.upper(), len(unique_progs))
    return tv_root

def _process_region(
    region:             str,
    channels:           dict[str, dict],
    token_pair:         tuple[str, str],
    days:               int,
    overrides:          dict,
    channels_by_region: dict,
    tokens_by_region:   dict,
):
    """Generiert und speichert die XMLTV-Datei für eine einzelne Region."""
    token, client_id = token_pair
    logger.info("=== %s (%d Kanäle) ===", region.upper(), len(channels))
    tv_tree = build_epg_tree(
        channels, token, client_id, region,
        days=days,
        overrides=overrides,
        channels_by_region=channels_by_region,
        tokens_by_region=tokens_by_region,
    )
    xml_str = serialize_xmltv(tv_tree, pretty=False)
    write_epg_file(f"epg-{region}.xml", xml_str)

# ---------------------------------------------------------------------------
# Hauptprogramm
# ---------------------------------------------------------------------------

def parse_args():
    p = argparse.ArgumentParser(description="Generiert kostenlose Plex Live-TV-EPG-Dateien")
    p.add_argument(
        "--regions", nargs="+", default=list(GEO_IPS.keys()),
        choices=list(GEO_IPS.keys()),
        help="Zu generierende Regionscodes (Standard: alle)",
    )
    p.add_argument(
        "--days", type=int, default=EPG_DAYS,
        help=f"Anzahl der EPG-Tage (Standard: {EPG_DAYS})",
    )
    p.add_argument(
        "--refresh", action="store_true",
        help="Erzwingt das Neuladen der channels.json unabhängig vom Cache-Alter",
    )
    args = p.parse_args()
    if args.days < 1:
        p.error("--days muss mindestens 1 sein.")
    return args

def main():
    args = parse_args()
    overrides = load_epg_overrides()

    # Sicherstellen, dass Quellregionen aus epg_overrides.json ebenfalls geladen werden
    regions_needed = list(args.regions)
    for target_reg in args.regions:
        for rule in overrides.get(target_reg, {}).values():
            if isinstance(rule, (list, tuple)) and len(rule) >= 2:
                src_reg = str(rule[0]).lower()
                if src_reg in GEO_IPS and src_reg not in regions_needed:
                    regions_needed.append(src_reg)

    start_run = time.time()
    logger.info("Starte Plex EPG-Generierung (Regionen: %s, Tage: %d)", ", ".join(args.regions), args.days)
    cleanup_output_dir()

    # ── 1. Frische anonyme Tokens parallel für alle benötigten Regionen abrufen ──
    tokens_by_region: dict[str, tuple[str, str]] = {}
    with ThreadPoolExecutor(max_workers=len(regions_needed)) as pool:
        future_to_region = {
            pool.submit(get_anonymous_token, region): region
            for region in regions_needed
        }
        for future in as_completed(future_to_region):
            region = future_to_region[future]
            token, client_id = future.result()
            if token and client_id:
                tokens_by_region[region] = (token, client_id)

    # ── 2. Kanal-Metadaten laden (Cache oder API) ─────────────────────────
    channels_by_region = get_channels_for_regions(
        regions_needed, tokens_by_region, force_refresh=args.refresh
    )

    if not channels_by_region:
        logger.error("Keine Kanaldaten vorhanden – Abbruch.")
        sys.exit(1)

    # ── 3. Regionale EPG-Dateien parallel erstellen ───────────────────────
    valid_regions = []
    for region in args.regions:
        channels = channels_by_region.get(region)
        if not channels:
            logger.warning("Keine Kanäle für Region=%s gefunden – überspringe.", region)
            continue
        token_pair = tokens_by_region.get(region)
        if not token_pair:
            logger.error("Kein anonymer Token für Region=%s verfügbar – überspringe.", region)
            continue
        valid_regions.append((region, channels, token_pair))

    with ThreadPoolExecutor(max_workers=len(valid_regions) or 1) as pool:
        futures = [
            pool.submit(
                _process_region,
                region,
                channels,
                token_pair,
                args.days,
                overrides,
                channels_by_region,
                tokens_by_region,
            )
            for region, channels, token_pair in valid_regions
        ]
        for future in as_completed(futures):
            future.result()

    elapsed = int(time.time() - start_run)
    mins, secs = divmod(elapsed, 60)
    logger.info("Fertig in %02d:%02d Min. – EPG unter %s", mins, secs, os.path.abspath(EPG_OUTPUT_DIR))

if __name__ == "__main__":
    main()
