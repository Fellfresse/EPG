import gzip
import os
import re
import unicodedata
from datetime import datetime, time, timedelta
from lxml import etree
import pytz
import requests

# Konfiguration für alle DACH-Länder mit individuellen Parametern
COUNTRIES = {
    "DE": {
        "name": "Deutschland",
        "tz": "Europe/Berlin",
        "classification_id": "307",
        "market_code": "de",
        "locale": "de",
        "per_page": 25,  # Individuelle Seitengröße für DE
        "generator": "Fellfresse Rakuten TV DE EPG",
        "filename": "Rakuten_DE_epg.xml.gz",
    },
    "AT": {
        "name": "Österreich",
        "tz": "Europe/Vienna",
        "classification_id": "300",
        "market_code": "at",
        "locale": "de",
        "per_page": 25,  # Individuelle Seitengröße für AT
        "generator": "Fellfresse Rakuten TV AT EPG",
        "filename": "Rakuten_AT_epg.xml.gz",
    },
    "CH": {
        "name": "Schweiz",
        "tz": "Europe/Zurich",
        "classification_id": "319",
        "market_code": "ch",
        "locale": "de",
        "per_page": 25,  # Individuelle Seitengröße für CH
        "generator": "Fellfresse Rakuten TV CH EPG",
        "filename": "Rakuten_CH_epg.xml.gz",
    },
}


def remove_control_characters(s: str) -> str:
    """Entfernt unsichtbare Steuerzeichen aus einem Text, um XML-Fehler zu vermeiden."""
    if not s:
        return ""
    return "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")


def get_day_windows(tz: pytz.BaseTzInfo, num_days: int = 5) -> list:
    """Erstellt Zeitfenster (Start- und Endzeit) für die nächsten X Tage in der jeweiligen Zeitzone."""
    now = datetime.now(tz).replace(minute=0, second=0, microsecond=0)
    midnight = tz.localize(datetime.combine(now.date(), time(0, 0)))

    windows = []
    for i in range(num_days):
        # Für den heutigen Tag ab der aktuellen Stunde starten, danach jeweils ab 00:00 Uhr
        start = now if i == 0 else midnight + timedelta(days=i)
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
    data.set("generated-ts", generated_at)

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


def write_channels_txt(channels: list, output_path: str) -> None:
    """
    Schreibt die letzten 3 Änderungsblöcke (ohne Überschrift) oben und darunter
    alle eindeutigen Sender alphabetisch sortiert inklusive Länderkürzel.
    """
    sorted_channels = sorted(
        channels,
        key=lambda x: (x.get("name") or "").lower()
    )

    current_lines = []
    for ch in sorted_channels:
        name = ch.get("name", "Unbekannt")
        countries = ", ".join(ch.get("countries", []))
        current_lines.append(f"{name} [{countries}]")

    previous_lines = []
    history_blocks = []

    if os.path.exists(output_path):
        with open(output_path, "r", encoding="utf-8") as f:
            raw_content = f.read().strip()

        if raw_content:
            # Prüfe auf Trennlinie (mind. 10 Gleichheitszeichen)
            parts = re.split(r"\n={10,}\n", raw_content, maxsplit=1)
            if len(parts) > 1:
                history_section = parts[0]
                previous_lines = [line.strip() for line in parts[1].splitlines() if line.strip()]

                # Bestehende Update-Blöcke extrahieren (optional alte Überschrift überspringen)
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
                # Falls Datei noch ohne Änderungsblock existiert
                previous_lines = [line.strip() for line in raw_content.splitlines() if line.strip()]

    # Änderungen vergleichen (nur wenn bereits eine vorherige Liste existiert)
    if previous_lines:
        prev_set = set(previous_lines)
        curr_set = set(current_lines)

        added = sorted(curr_set - prev_set, key=str.lower)
        removed = sorted(prev_set - curr_set, key=str.lower)

        if added or removed:
            timestamp = datetime.now(pytz.timezone("Europe/Berlin")).strftime("%d.%m.%Y %H:%M")
            block_lines = [f"[{timestamp}]"]
            for item in added:
                block_lines.append(f"+ {item}")
            for item in removed:
                block_lines.append(f"- {item}")

            history_blocks.insert(0, "\n".join(block_lines))
            history_blocks = history_blocks[:3]

    output_parts = []
    if history_blocks:
        output_parts.append("\n\n".join(history_blocks))
        output_parts.append("=" * 35)

    output_parts.extend(current_lines)

    with open(output_path, "w", encoding="utf-8") as f:
        f.write("\n".join(output_parts) + "\n")

    print(f"Senderliste {output_path} erfolgreich gespeichert ({len(sorted_channels)} Sender).")


def fetch_country_epg(session: requests.Session, country_code: str, config: dict, headers: dict, output_dir: str) -> tuple:
    """Ruft die EPG-Daten für ein bestimmtes Land ab, speichert die Landes-XML und gibt die Rohdaten zurück."""
    tz = pytz.timezone(config["tz"])
    windows = get_day_windows(tz=tz, num_days=5)
    url = "https://gizmo.rakuten.tv/v3/live_channels"

    print(f"\nStarte Datenabruf für 5 Tage ({country_code} - {config['name']}, per_page={config['per_page']})...")
    channels_map = {}
    programmes_map = {}

    # Alle Tagesfenster durchlaufen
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

        # Paginierung: Alle Seiten der API abrufen, bis keine Daten mehr zurückkommen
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

            print(f"[{country_code}] Tag {day_idx}/5 - Seite {page} ({len(page_data)} Sender)")

            for channel in page_data:
                ch_id = channel.get("id")
                ch_name = channel.get("title")
                if not ch_id or not ch_name:
                    continue

                # Sender-Metadaten (Logo, Sprache, Tags) extrahieren
                images = channel.get("images") or {}
                ch_icon = images.get("artwork_negative") or images.get("artwork")

                labels = channel.get("labels") or {}
                languages = labels.get("languages") or []
                ch_language = languages[0].get("id") if languages else "de"
                ch_tags = labels.get("tags") or []

                # Sender nur einmalig im Dictionary speichern
                if ch_id not in channels_map:
                    channels_map[ch_id] = {
                        "name": ch_name,
                        "epg_number": channel.get("channel_number"),
                        "id": ch_id,
                        "icon": ch_icon,
                        "language": ch_language,
                        "tags": ch_tags,
                    }

                # Einzelne Sendungen des Senders verarbeiten
                for item in channel.get("live_programs") or []:
                    if not item.get("starts_at") or not item.get("ends_at"):
                        continue

                    start = datetime.strptime(item["starts_at"], "%Y-%m-%dT%H:%M:%S.000%z").timestamp()
                    end = datetime.strptime(item["ends_at"], "%Y-%m-%dT%H:%M:%S.000%z").timestamp()

                    # Eindeutiger Schlüssel aus Sender-ID und Startzeit verhindert Duplikate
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

    channels_data = list(channels_map.values())
    programme_data = sorted(programmes_map.values(), key=lambda x: (str(x["channel_id"]), x["starts_at"]))

    print(f"[{country_code}] {len(channels_data)} Sender und {len(programme_data)} Sendungen abgerufen.")

    # Einzelne Länder-XMLTV-Datei GZIP-komprimiert speichern
    channel_xml = build_xmltv(channels_data, programme_data, tz=tz, generator_name=config["generator"])
    output_path = os.path.join(output_dir, config["filename"])

    with gzip.open(output_path, "wb", compresslevel=9) as f:
        f.write(channel_xml)
    print(f"[{country_code}] Datei {output_path} erfolgreich gespeichert.")

    return channels_map, programmes_map


def main():
    """Hauptfunktion: Ruft EPG-Daten für DE, AT und CH ab, speichert Einzel- und DACH-XML sowie DACH_Senderliste.txt."""
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0",
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://rakuten.tv",
        "Referer": "https://rakuten.tv/",
    }

    output_dir = "./RakutenTV"
    os.makedirs(output_dir, exist_ok=True)

    # Gesamtspeicher für die kombinierte DACH-XML ohne Duplikate
    dach_channels_map = {}
    dach_programmes_map = {}

    # Gemeinsame Session für schnellere HTTP-Verbindungen (Keep-Alive)
    with requests.Session() as session:
        for country_code, config in COUNTRIES.items():
            try:
                ch_map, prog_map = fetch_country_epg(session, country_code, config, headers, output_dir)

                # Sender ohne Duplikate (anhand channel_id) in DACH-Gesamtliste übernehmen
                for ch_id, ch_data in ch_map.items():
                    if ch_id not in dach_channels_map:
                        entry = ch_data.copy()
                        entry["countries"] = [country_code]
                        dach_channels_map[ch_id] = entry
                    else:
                        if country_code not in dach_channels_map[ch_id]["countries"]:
                            dach_channels_map[ch_id]["countries"].append(country_code)

                # Sendungen ohne Duplikate (anhand channel_id + UTC-Startzeit) in DACH-Gesamtliste übernehmen
                for prog_key, prog_data in prog_map.items():
                    if prog_key not in dach_programmes_map:
                        dach_programmes_map[prog_key] = prog_data

            except Exception as e:
                print(f"Fehler bei der Verarbeitung von {country_code}: {e}")

    # Kombinierte DACH-XML erstellen und speichern
    if dach_channels_map:
        print("\nErstelle kombinierte DACH-EPG-Datei ohne doppelte Einträge...")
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

        dach_output_path = os.path.join(output_dir, "Rakuten_DACH_epg.xml.gz")
        with gzip.open(dach_output_path, "wb", compresslevel=9) as f:
            f.write(dach_xml)

        print(
            f"DACH-Gesamtdatei {dach_output_path} erfolgreich gespeichert "
            f"({len(dach_channels)} eindeutige Sender, {len(dach_programmes)} eindeutige Sendungen)."
        )

        # DACH_Senderliste.txt direkt ins RakutenTV-Verzeichnis schreiben
        write_channels_txt(dach_channels, os.path.join(output_dir, "DACH_Senderliste.txt"))


if __name__ == "__main__":
    main()
