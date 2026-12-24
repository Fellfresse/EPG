import gzip
import os
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, time, timedelta


def ensure_packages():
    """Prüft, ob benötigte Pakete installiert sind, und installiert sie bei Bedarf nach."""
    required = {
        "lxml": "lxml",
        "pytz": "pytz",
        "requests": "requests",
    }
    missing = []
    for module_name, pkg_name in required.items():
        try:
            __import__(module_name)
        except ImportError:
            missing.append(pkg_name)

    if missing:
        print(f"Fehlende Pakete werden installiert: {', '.join(missing)}...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", *missing])


ensure_packages()

from lxml import etree
import pytz
import requests

NUM_DAYS = 5
HISTORY_DAYS = 5
PAST_HOURS = 2

# Konfiguration für alle DACH-Länder mit individuellen Parametern
COUNTRIES = {
    "DE": {
        "name": "Deutschland",
        "tz": "Europe/Berlin",
        "classification_id": "307",
        "market_code": "de",
        "locale": "de",
        "per_page": 25,
    },
    "AT": {
        "name": "Österreich",
        "tz": "Europe/Vienna",
        "classification_id": "300",
        "market_code": "at",
        "locale": "de",
        "per_page": 25,
    },
    "CH": {
        "name": "Schweiz",
        "tz": "Europe/Zurich",
        "classification_id": "319",
        "market_code": "ch",
        "locale": "de",
        "per_page": 25,
    },
}


def remove_control_characters(s: str) -> str:
    """Entfernt unsichtbare Steuerzeichen aus einem Text, um XML-Fehler zu vermeiden."""
    if not s:
        return ""
    return "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")


def get_day_windows(tz: pytz.BaseTzInfo, num_days: int = NUM_DAYS, past_hours: int = PAST_HOURS) -> list:
    """Erstellt Zeitfenster (Start- und Endzeit) ab X Stunden rückwirkend für die nächsten Y Tage in der jeweiligen Zeitzone."""
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    start_first_day = now - timedelta(hours=past_hours)
    midnight = tz.localize(datetime.combine(now.date(), time(0, 0)))

    windows = []
    for i in range(num_days):
        # Für den heutigen Tag X Stunden rückwirkend starten, danach jeweils ab 00:00 Uhr
        start = start_first_day if i == 0 else midnight + timedelta(days=i)
        end = midnight + timedelta(days=i + 1)
        windows.append((start, end))

    return windows


def build_xmltv(channels: list, programmes: list, tz: pytz.BaseTzInfo, generator_name: str) -> bytes:
    """Erstellt aus den gesammelten Sender- und Programmdaten ein standardkonformes XMLTV-Dokument."""
    dt_format = "%Y%m%d%H%M%S %z"
    generated_at = datetime.now(tz).strftime("%d.%m.%Y %H:%M:%S %Z")

    # Root-Element <tv> anlegen
    data = etree.Element("tv")
    data.set("generator-info-name", generator_name)
    data.set("generated", generated_at)

    # Alle Sender (<channel>) in das XML einfügen
    for ch in channels:
        channel = etree.SubElement(data, "channel", id=str(ch.get("id")))

        lang_raw = ch.get("language") or "de"
        lang_code = lang_raw[:2].lower()

        name = etree.SubElement(channel, "display-name", lang=lang_code)
        name.text = ch.get("name")

        if ch.get("icon"):
            etree.SubElement(channel, "icon", src=ch.get("icon"))

    # Alle Sendungen (<programme>) in das XML einfügen
    for pr in programmes:
        start_time = datetime.fromtimestamp(pr["starts_at"], tz).strftime(dt_format)
        end_time = datetime.fromtimestamp(pr["ends_at"], tz).strftime(dt_format)

        programme = etree.SubElement(
            data,
            "programme",
            channel=str(pr["channel_id"]),
            start=start_time,
            stop=end_time,
        )

        title = etree.SubElement(programme, "title", lang="de")
        title.text = remove_control_characters(pr.get("title", ""))

        if pr.get("subtitle"):
            subtitle = etree.SubElement(programme, "sub-title", lang="de")
            subtitle.text = remove_control_characters(pr["subtitle"])

        if pr.get("description"):
            description = etree.SubElement(programme, "desc", lang="de")
            description.text = remove_control_characters(pr["description"])

        for tag in pr.get("tags") or []:
            tag_name = tag.get("name")
            if tag_name:
                category = etree.SubElement(programme, "category", lang="de")
                category.text = remove_control_characters(tag_name)

    return etree.tostring(data, pretty_print=True, encoding="utf-8", xml_declaration=True)


def filter_recent_history_blocks(blocks: list, now_berlin: datetime, max_days: int = HISTORY_DAYS) -> list:
    """Behält nur Änderungsblöcke, die nicht älter als max_days Tage sind."""
    cutoff = now_berlin - timedelta(days=max_days)
    filtered = []

    for block in blocks:
        first_line = block.splitlines()[0].strip() if block.strip() else ""
        ts_match = re.search(r"(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2})", first_line)
        if ts_match:
            try:
                naive_dt = datetime.strptime(ts_match.group(1), "%d.%m.%Y %H:%M")
                block_dt = now_berlin.tzinfo.localize(naive_dt)
                if block_dt >= cutoff:
                    filtered.append(block)
            except ValueError:
                filtered.append(block)
        else:
            filtered.append(block)

    return filtered


def write_channels_txt(channels: list, output_path: str, history_days: int = HISTORY_DAYS) -> None:
    """
    Schreibt den Kopfbereich exakt im Format:
    === Erstellt: TT.MM.JJJJ HH:MM:SS CET ===

    === Änderung TT.MM.JJJJ HH:MM CET ===
    + Sender (DE, AT, CH)
    - Sender (DE, AT, CH)

    === Alle Sender (X Sender) ===
    Sender (DE, AT, CH)
    """
    berlin_tz = pytz.timezone("Europe/Berlin")
    now_berlin = datetime.now(berlin_tz)
    created_header = f"=== Erstellt: {now_berlin.strftime('%d.%m.%Y %H:%M:%S %Z')} ==="

    sorted_channels = sorted(
        channels,
        key=lambda x: (x.get("name") or "").lower()
    )

    current_lines = []
    for ch in sorted_channels:
        name = ch.get("name", "Unbekannt")
        countries = ", ".join(ch.get("countries", []))
        current_lines.append(f"{name} ({countries})")

    previous_lines = []
    history_blocks = []

    if os.path.exists(output_path):
        with open(output_path, "r", encoding="utf-8") as f:
            raw_content = f.read().strip()

        if raw_content:
            all_channels_match = re.search(r"\n=== Alle Sender \(\d+ Sender\) ===\n", raw_content)
            legacy_split = re.split(r"\n={10,}\n", raw_content, maxsplit=1)

            if all_channels_match:
                history_section = raw_content[:all_channels_match.start()]
                channels_section = raw_content[all_channels_match.end():]
                previous_lines = [line.strip() for line in channels_section.splitlines() if line.strip()]

                lines = [
                    line for line in history_section.splitlines()
                    if not line.startswith("=== Erstellt:")
                ]

                current_block = []
                for line in lines:
                    if not line.strip():
                        if current_block:
                            history_blocks.append("\n".join(current_block))
                            current_block = []
                    else:
                        current_block.append(line)
                if current_block:
                    history_blocks.append("\n".join(current_block))

            elif len(legacy_split) > 1:
                history_section = legacy_split[0]
                previous_lines = [line.strip() for line in legacy_split[1].splitlines() if line.strip()]

                lines = history_section.splitlines()
                if lines and lines[0].startswith("=== Änderungen"):
                    lines = lines[1:]

                current_block = []
                for line in lines:
                    if not line.strip():
                        if current_block:
                            history_blocks.append("\n".join(current_block))
                            current_block = []
                    else:
                        current_block.append(line)
                if current_block:
                    history_blocks.append("\n".join(current_block))
            else:
                previous_lines = [line.strip() for line in raw_content.splitlines() if line.strip()]

    # Änderungen vergleichen (nur wenn bereits eine vorherige Liste existiert)
    if previous_lines:
        prev_set = set(previous_lines)
        curr_set = set(current_lines)

        added = sorted(curr_set - prev_set, key=str.lower)
        removed = sorted(prev_set - curr_set, key=str.lower)

        if added or removed:
            change_ts = now_berlin.strftime("%d.%m.%Y %H:%M %Z")
            block_lines = [f"=== Änderung {change_ts} ==="]
            for item in added:
                block_lines.append(f"+ {item}")
            for item in removed:
                block_lines.append(f"- {item}")

            history_blocks.insert(0, "\n".join(block_lines))

    # Nur Änderungsblöcke der letzten 5 Tage behalten
    history_blocks = filter_recent_history_blocks(history_blocks, now_berlin, max_days=history_days)

    # Ausgabe exakt im gewünschten Layout zusammensetzen
    output_parts = [created_header, ""]

    if history_blocks:
        output_parts.append("\n\n".join(history_blocks))
        output_parts.append("")

    output_parts.append(f"=== Alle Sender ({len(sorted_channels)} Sender) ===")
    output_parts.extend(current_lines)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(output_parts) + "\n")

    print(f"Senderliste {output_path} erfolgreich gespeichert ({len(sorted_channels)} Sender).")


def fetch_country_data(session: requests.Session, country_code: str, config: dict, headers: dict, num_days: int = NUM_DAYS) -> tuple:
    """Ruft die EPG-Rohdaten für ein bestimmtes Land ab und gibt Sender- und Programmdaten zurück."""
    tz = pytz.timezone(config["tz"])
    windows = get_day_windows(tz=tz, num_days=num_days, past_hours=PAST_HOURS)
    url = "https://gizmo.rakuten.tv/v3/live_channels"

    print(f"\nStarte Datenabruf für {num_days} Tage (inkl. {PAST_HOURS}h rückwirkend) ({country_code} - {config['name']}, per_page={config['per_page']})...")
    channels_map = {}
    programmes_map = {}

    for day_idx, (win_start, win_end) in enumerate(windows, start=1):
        start_utc = win_start.astimezone(pytz.utc)
        end_utc = win_end.astimezone(pytz.utc)

        base_params = {
            "classification_id": config["classification_id"],
            "device_identifier": "web",
            "device_stream_audio_quality": "2.0",
            "device_stream_hdr_type": "NONE",
            "device_stream_video_quality": "FHD",
            "epg_ends_at": end_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "epg_ends_at_timestamp": int(end_utc.timestamp()),
            "epg_starts_at": start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "epg_starts_at_timestamp": int(start_utc.timestamp()),
            "locale": config["locale"],
            "market_code": config["market_code"],
            "per_page": str(config["per_page"]),
        }

        page = 1
        while True:
            params = base_params.copy()
            params["page"] = str(page)

            res = session.get(url, params=params, headers=headers, timeout=15)
            if res.status_code != 200:
                raise ConnectionError(f"[{country_code}] HTTP-Fehler {res.status_code}: {res.text}")

            page_data = res.json().get("data", [])
            if not page_data:
                break

            print(f"[{country_code}] Tag {day_idx}/{num_days} - Seite {page} ({len(page_data)} Sender)")

            for channel in page_data:
                ch_id = channel.get("id")
                ch_name = channel.get("title")
                if not ch_id or not ch_name:
                    continue

                images = channel.get("images") or {}
                ch_icon = images.get("artwork_negative") or images.get("artwork")

                labels = channel.get("labels") or {}
                languages = labels.get("languages") or []
                ch_language = languages[0].get("id") if languages else "de"
                ch_tags = labels.get("tags") or []

                if ch_id not in channels_map:
                    channels_map[ch_id] = {
                        "name": ch_name,
                        "epg_number": channel.get("channel_number"),
                        "id": ch_id,
                        "icon": ch_icon,
                        "language": ch_language,
                        "tags": ch_tags,
                    }

                for item in channel.get("live_programs") or []:
                    if not item.get("starts_at") or not item.get("ends_at"):
                        continue

                    start = datetime.strptime(item["starts_at"], "%Y-%m-%dT%H:%M:%S.000%z").timestamp()
                    end = datetime.strptime(item["ends_at"], "%Y-%m-%dT%H:%M:%S.000%z").timestamp()

                    prog_key = (ch_id, start)
                    if prog_key not in programmes_map:
                        programmes_map[prog_key] = {
                            "title": item.get("title", "Unbekannt"),
                            "subtitle": item.get("subtitle"),
                            "description": item.get("description"),
                            "starts_at": start,
                            "ends_at": end,
                            "channel_id": ch_id,
                            "language": ch_language,
                            "tags": ch_tags,
                        }

            page += 1

    print(f"[{country_code}] {len(channels_map)} Sender und {len(programmes_map)} Sendungen abgerufen.")
    return channels_map, programmes_map


def main():
    """Hauptfunktion: Ruft EPG-Daten für DE, AT und CH für 5 Tage (inkl. 2 Stunden rückwirkend) ab und speichert die DACH-XML sowie DACH_Senderliste.txt."""
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://rakuten.tv",
        "Referer": "https://rakuten.tv/",
    }

    output_dir = "./RakutenTV"
    os.makedirs(output_dir, exist_ok=True)

    dach_channels_map = {}
    dach_programmes_map = {}

    with requests.Session() as session:
        for country_code, config in COUNTRIES.items():
            try:
                ch_map, prog_map = fetch_country_data(session, country_code, config, headers, num_days=NUM_DAYS)

                for ch_id, ch_data in ch_map.items():
                    if ch_id not in dach_channels_map:
                        entry = ch_data.copy()
                        entry["countries"] = [country_code]
                        dach_channels_map[ch_id] = entry
                    else:
                        if country_code not in dach_channels_map[ch_id]["countries"]:
                            dach_channels_map[ch_id]["countries"].append(country_code)

                for prog_key, prog_data in prog_map.items():
                    if prog_key not in dach_programmes_map:
                        dach_programmes_map[prog_key] = prog_data

            except Exception as e:
                print(f"Fehler bei der Verarbeitung von {country_code}: {e}")

    if dach_channels_map:
        print("\nErstelle DACH-EPG-Datei...")
        dach_channels = list(dach_channels_map.values())
        dach_programmes = sorted(
            dach_programmes_map.values(),
            key=lambda x: (str(x["channel_id"]), x["starts_at"])
        )

        dach_tz = pytz.timezone("Europe/Berlin")
        dach_xml = build_xmltv(
            dach_channels,
            dach_programmes,
            tz=dach_tz,
            generator_name="Fellfresse Rakuten TV DACH EPG",
        )

        dach_output_path = os.path.join(output_dir, "epg-dach.xml.gz")
        with gzip.open(dach_output_path, "wb", compresslevel=9) as f:
            f.write(dach_xml)

        print(
            f"DACH-EPG in {dach_output_path} erfolgreich gespeichert "
            f"({len(dach_channels)} Sender, {len(dach_programmes)} Sendungen)."
        )

        write_channels_txt(
            dach_channels,
            os.path.join(output_dir, "DACH_Senderliste.txt"),
            history_days=HISTORY_DAYS,
        )


if __name__ == "__main__":
    main()
