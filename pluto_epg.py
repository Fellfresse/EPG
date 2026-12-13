import os
import uuid
import requests
import pytz
import gzip
import re
from datetime import datetime, timedelta
import xml.etree.ElementTree as ET


class PlutoEPGClient:
    def __init__(self, epg_dir="./PlutoTV"):
        self.session = requests.Session()
        self.client_id = str(uuid.uuid4())
        self.epg_dir = epg_dir

        os.makedirs(self.epg_dir, exist_ok=True)

        self.response_list = {}
        self.session_at = {}
        self.epg_data = {}
        self.all_channels = {}

        self.x_forward = {
            "de": {"X-Forwarded-For": "85.214.132.117"},
            "at": {"X-Forwarded-For": "2.18.68.0"},
            "ch": {"X-Forwarded-For": "5.144.31.245"},
        }

        self.timezones = {
            "de": pytz.timezone("Europe/Berlin"),
            "at": pytz.timezone("Europe/Vienna"),
            "ch": pytz.timezone("Europe/Zurich"),
        }

        self.category_translations = {
            "featured": "Highlights",
            "new on pluto tv": "Neu auf Pluto TV",
            "movies": "Filme",
            "movie": "Spielfilm",
            "action": "Action",
            "action & adventure": "Action & Abenteuer",
            "adventure": "Abenteuer",
            "animated": "Animation",
            "comedy": "Comedy",
            "drama": "Drama",
            "thriller": "Thriller",
            "thrillers": "Thriller",
            "horror": "Horror",
            "sci-fi": "Sci-Fi",
            "science fiction": "Science-Fiction",
            "sci-fi & fantasy": "Sci-Fi & Fantasy",
            "romance": "Romantik",
            "western": "Western",
            "westerns": "Western",
            "series": "Serie",
            "tv series": "Serien",
            "classic tv": "TV-Klassiker",
            "crime": "Krimi",
            "crime drama": "Krimiserie",
            "crime & mystery": "Krimi & Mystery",
            "true crime": "True Crime",
            "reality": "Reality",
            "entertainment": "Unterhaltung",
            "educational": "Bildung",
            "biography": "Biografie",
            "talk": "Talkshow",
            "variety": "Unterhaltung & Show",
            "lifestyle": "Lifestyle",
            "home improvement": "Heimwerken",
            "house/garden": "Haus & Garten",
            "home & food": "Wohnen & Genuss",
            "home + food": "Wohnen & Genuss",
            "cooking": "Kochen",
            "travel": "Reisen",
            "documentaries": "Dokus",
            "documentary": "Dokumentation",
            "history": "Geschichte",
            "history & science": "Geschichte & Wissenschaft",
            "politics": "Politik",
            "military": "Militär & Geschichte",
            "science": "Wissenschaft",
            "nature": "Natur",
            "news": "Nachrichten",
            "news + opinion": "Nachrichten & Meinung",
            "news & information": "Nachrichten & Info",
            "sports": "Sport",
            "poker & gambling": "Poker & Glücksspiel",
            "gaming": "Gaming",
            "gaming + anime": "Gaming & Anime",
            "anime": "Anime",
            "music": "Musik",
            "kids": "Kinder",
            "children": "Kinder",
            "family": "Familie",
            "kids & family": "Kinder & Familie",
            "daytime + soaps": "Daytime & Soaps",
            "game show": "Gameshow",
            "game shows": "Gameshows",
            "parody & satire": "Parodie & Satire",
            "stand-up": "Stand-Up",
            "lgbtq": "LGBTQ+",
            "lgbtq+": "LGBTQ+",
            "international": "International",
            "en español": "Spanisch",
            "music & radio": "Musik & Radio",
            "motor": "Motor",
            "motorsport": "Motorsport",
        }

    @staticmethod
    def _normalize_codes(country_codes):
        if isinstance(country_codes, str):
            return [country_codes], None
        if isinstance(country_codes, list):
            return country_codes, None
        return None, "Ungültiger Typ für country_codes (erwartet str oder list)."

    def _translate_category(self, category_name):
        """Übersetzt englische EPG-Genres ins Deutsche, falls vorhanden."""
        if not category_name:
            return "Pluto TV"
        clean_name = category_name.strip()
        return self.category_translations.get(clean_name.lower(), clean_name)

    def _get_timezone(self, country_code):
        return self.timezones.get(country_code.lower(), pytz.timezone("Europe/Berlin"))

    def _boot(self, country_code):
        """Holt oder erneuert das Session-Token für das jeweilige Land."""
        current_date = datetime.now(pytz.utc)

        if (self.response_list.get(country_code) is not None and
                (current_date - self.session_at.get(country_code, datetime.min.replace(tzinfo=pytz.utc))) < timedelta(hours=1)):
            return self.response_list[country_code], None

        boot_headers = {
            'authority': 'boot.pluto.tv',
            'accept': '*/*',
            'accept-language': 'de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7',
            'origin': 'https://pluto.tv',
            'referer': 'https://pluto.tv/',
            'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
            **self.x_forward.get(country_code, {}),
        }

        boot_params = {
            'appName': 'web',
            'appVersion': '8.0.0-111b2b9dc00bd0bea9030b30662159ed9e7c8bc6',
            'deviceVersion': '122.0.0',
            'deviceModel': 'web',
            'deviceMake': 'chrome',
            'deviceType': 'web',
            'clientID': self.client_id,
            'clientModelNumber': '1.0.0',
            'serverSideAds': 'false',
            'drmCapabilities': 'widevine:L3',
        }

        try:
            response = self.session.get('https://boot.pluto.tv/v4/start', headers=boot_headers, params=boot_params)
        except Exception as e:
            return None, f"Error Exception type: {type(e).__name__}"

        if 200 <= response.status_code <= 201:
            resp = response.json()
            self.response_list[country_code] = resp
            self.session_at[country_code] = current_date
            return resp, None
        return None, f"HTTP failure {response.status_code}: {response.text}"

    def _api_headers(self, country_code, token):
        return {
            'authority': 'service-channels.clusters.pluto.tv',
            'accept': '*/*',
            'accept-language': 'de-DE,de;q=0.9,en-US;q=0.8,en;q=0.7',
            'authorization': f'Bearer {token}',
            'origin': 'https://pluto.tv',
            'referer': 'https://pluto.tv/',
            **self.x_forward.get(country_code, {}),
        }

    def get_channels(self, country_code):
        """Lädt die Senderliste inklusive Logos für XMLTV und Senderliste.txt."""
        if country_code in self.all_channels:
            return self.all_channels[country_code], None

        resp, error = self._boot(country_code)
        if error:
            return None, error

        token = resp.get('sessionToken')
        if not token:
            return None, "Kein Session-Token erhalten"

        url = "https://service-channels.clusters.pluto.tv/v2/guide/channels"
        headers = self._api_headers(country_code, token)
        params = {'channelIds': '', 'offset': '0', 'limit': '1000', 'sort': 'number:asc'}

        try:
            response = self.session.get(url, params=params, headers=headers)
        except Exception as e:
            return None, f"Error Exception type: {type(e).__name__}"

        if response.status_code != 200:
            return None, f"HTTP failure {response.status_code}: {response.text}"

        stations = []
        for elem in response.json().get("data", []):
            color_logo_png = next(
                (image["url"] for image in elem.get("images", []) if image["type"] == "colorLogoPNG"),
                None,
            )
            stations.append({
                'id': elem.get('id'),
                'name': elem.get('name'),
                'logo': color_logo_png,
            })

        self.all_channels[country_code] = stations
        return stations, None

    @staticmethod
    def _strip_illegal_characters(xml_string):
        if not xml_string:
            return ""
        return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', xml_string)

    def update_epg(self, country_code, range_count=3, hours_back=2):
        """Lädt die Programmdaten (Timelines) inkl. Rückblick (Standard: 2h zurück, dann 3 * 12h = 36h)."""
        if country_code in self.epg_data:
            return None

        resp, error = self._boot(country_code)
        if error:
            return error

        token = resp.get('sessionToken')
        if not token:
            return "Kein Session-Token erhalten"

        station_list, error = self.get_channels(country_code)
        if error:
            return error

        start_time = (datetime.now(pytz.utc) - timedelta(hours=hours_back)).strftime("%Y-%m-%dT%H:00:00.000Z")
        url = "https://service-channels.clusters.pluto.tv/v2/guide/timelines"
        epg_headers = self._api_headers(country_code, token)
        epg_params = {'start': start_time, 'channelIds': '', 'duration': '720'}

        id_values = [d['id'] for d in station_list]
        grouped_id_values = [id_values[i:i + 100] for i in range(0, len(id_values), 100)]
        country_data = []

        for _ in range(range_count):
            epg_params['start'] = start_time
            print(f'Retrieving {country_code} EPG data for {start_time}')

            for group in grouped_id_values:
                epg_params['channelIds'] = ','.join(map(str, group))
                try:
                    response = self.session.get(url, params=epg_params, headers=epg_headers)
                except Exception as e:
                    return f"Error Exception type: {type(e).__name__}"

                if response.status_code != 200:
                    return f"HTTP failure {response.status_code}: {response.text}"
                country_data.append(response.json())

            start_time = (
                datetime.strptime(response.json()["meta"]["endDateTime"], "%Y-%m-%dT%H:%M:%S.%fZ")
                .replace(tzinfo=pytz.utc)
                .strftime("%Y-%m-%dT%H:00:00.000Z")
            )

        self.epg_data[country_code] = country_data
        return None

    @staticmethod
    def _find_tuples_by_value(dictionary, target_value):
        result_list = []
        for key, values in dictionary.items():
            if target_value in values:
                result_list.extend(key)
        return result_list if result_list else [target_value]

    def _read_epg_data(self, resp, root, target_tz):
        series_genres = {
            ("Animation",): ["Family Animation", "Cartoons"],
            ("Bildung",): ["Education & Guidance", "Instructional & Educational"],
            ("Nachrichten",): ["News and Information", "General News", "News + Opinion"],
            ("Geschichte",): ["History & Social Studies"],
            ("Politik",): ["Politics"],
            ("Action",): [
                "Action & Adventure", "Action Classics", "Martial Arts", "Crime Action",
                "Family Adventures", "Action Sci-Fi & Fantasy", "Action Thrillers", "African-American Action",
            ],
            ("Abenteuer",): ["Action & Adventure", "Adventures", "Sci-Fi Adventure"],
            ("Reality",): ["Reality", "Reality Drama", "Courtroom Reality", "Occupational Reality", "Celebrity Reality"],
            ("Dokumentation",): [
                "Documentaries", "Social & Cultural Documentaries", "Science and Nature Documentaries",
                "Miscellaneous Documentaries", "Crime Documentaries", "Travel & Adventure Documentaries",
                "Sports Documentaries", "Military Documentaries", "Political Documentaries", "Foreign Documentaries",
                "Religion & Mythology Documentaries", "Historical Documentaries", "Biographical Documentaries",
                "Faith & Spirituality Documentaries",
            ],
            ("Biografie",): ["Biographical Documentaries", "Inspirational Biographies"],
            ("Science-Fiction",): ["Sci-Fi Thrillers", "Sci-Fi Adventure", "Action Sci-Fi & Fantasy"],
            ("Thriller",): ["Sci-Fi Thrillers", "Thrillers", "Crime Thrillers"],
            ("Talkshow",): ["Talk & Variety", "Talk Show"],
            ("Unterhaltung & Show",): ["Sketch Comedies"],
            ("Heimwerken",): ["Art & Design", "DIY & How To", "Home Improvement"],
            ("Haus & Garten",): ["Home & Garden"],
            ("Kochen",): ["Cooking Instruction", "Food & Wine", "Food Stories"],
            ("Reisen",): ["Travel & Adventure Documentaries", "Travel"],
            ("Western",): ["Westerns", "Classic Westerns"],
            ("LGBTQ+",): ["Gay & Lesbian", "Gay & Lesbian Dramas", "Gay"],
            ("Gameshow",): ["Game Show"],
            ("Militär & Geschichte",): ["Classic War Stories"],
            ("Comedy",): [
                "Cult Comedies", "Spoofs and Satire", "Slapstick", "Classic Comedies", "Stand-Up",
                "Sports Comedies", "African-American Comedies", "Showbiz Comedies", "Sketch Comedies",
                "Teen Comedies", "Latino Comedies", "Family Comedies",
            ],
            ("Krimi",): ["Crime Action", "Crime Drama", "Crime Documentaries"],
            ("Sport",): ["Sports", "Sports & Sports Highlights", "Sports Documentaries", "Poker & Gambling"],
            ("Poker & Glücksspiel",): ["Poker & Glücksspiel"],
            ("Krimiserie",): ["Crime Drama"],
            ("Drama",): ["Classic Dramas", "Family Drama", "Indie Drama", "Romantic Drama", "Crime Drama"],
            ("Kinder",): ["Kids", "Children & Family", "Kids' TV", "Cartoons", "Animals", "Family Animation", "Ages 2-4", "Ages 11-12"],
        }

        for entry in resp.get("data", []):
            for timeline in entry.get("timelines", []):
                start_dt = datetime.strptime(timeline["start"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=pytz.utc).astimezone(target_tz)
                stop_dt = datetime.strptime(timeline["stop"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=pytz.utc).astimezone(target_tz)

                programme = ET.SubElement(root, "programme", attrib={
                    "channel": entry["channelId"],
                    "start": start_dt.strftime("%Y%m%d%H%M%S %z"),
                    "stop": stop_dt.strftime("%Y%m%d%H%M%S %z"),
                })
                ET.SubElement(programme, "title").text = self._strip_illegal_characters(timeline["title"])

                episode = timeline.get("episode", {})
                series = episode.get("series", {})
                stype = series.get("type", "")

                if stype == "live":
                    if episode.get("clip", {}).get("originalReleaseDate") == timeline["start"]:
                        ET.SubElement(programme, "live")
                    if episode.get("season"):
                        ET.SubElement(programme, "episode-num", attrib={"system": "onscreen"}).text = f'S{episode["season"]:02d}E{episode["number"]:02d}'
                        ET.SubElement(programme, "episode-num", attrib={"system": "pluto"}).text = episode["_id"]
                elif stype == "tv":
                    if episode.get("season") and episode.get("number"):
                        ET.SubElement(programme, "episode-num", attrib={"system": "onscreen"}).text = f'S{episode["season"]:02d}E{episode["number"]:02d}'
                    ET.SubElement(programme, "episode-num", attrib={"system": "pluto"}).text = episode["_id"]

                orig_date = episode.get("clip", {}).get("originalReleaseDate")
                if orig_date:
                    parsed_date_utc = datetime.strptime(orig_date, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=pytz.utc)
                    ET.SubElement(programme, "episode-num", attrib={"system": "original-air-date"}).text = (
                        parsed_date_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + 'Z'
                    )
                    ET.SubElement(programme, "date").text = parsed_date_utc.astimezone(target_tz).strftime("%Y%m%d")

                ET.SubElement(programme, "desc").text = self._strip_illegal_characters(episode.get("description", "")).replace('&quot;', '"')

                tile_path = series.get("tile", {}).get("path")
                if tile_path:
                    ET.SubElement(programme, "icon", attrib={"src": tile_path})

                if series.get("_id"):
                    ET.SubElement(programme, "series-id", attrib={"system": "pluto"}).text = series["_id"]

                ep_name = episode.get("name", "")
                if ep_name and timeline["title"].lower() != ep_name.lower():
                    ET.SubElement(programme, "sub-title").text = self._strip_illegal_characters(ep_name)

                categories = []
                if episode.get("genre"):
                    categories.extend(self._find_tuples_by_value(series_genres, episode["genre"]))
                if stype == "tv":
                    categories.append("Serie")
                elif stype == "film":
                    categories.append("Spielfilm")
                if episode.get("subGenre"):
                    categories.extend(self._find_tuples_by_value(series_genres, episode["subGenre"]))

                for category in dict.fromkeys(self._translate_category(cat) for cat in categories):
                    ET.SubElement(programme, "category").text = category

        return root

    def create_xml_file(self, country_codes, range_count=3, hours_back=2, output_name=None):
        """Erstellt die komprimierte XMLTV-GZ-Datei im Ordner ./PlutoTV."""
        codes, err = self._normalize_codes(country_codes)
        if err:
            return err

        if isinstance(country_codes, str):
            base_name = output_name or f"epg-{country_codes}.xml"
            region_label = country_codes.upper()
        else:
            base_name = output_name or "epg-dach.xml"
            region_label = "DACH" if {c.lower() for c in codes} == {"de", "at", "ch"} else ", ".join(c.upper() for c in codes)

        file_name = base_name if base_name.endswith(".gz") else f"{base_name}.gz"
        compressed_file_path = os.path.join(self.epg_dir, os.path.basename(file_name))

        generated_ts = datetime.now(pytz.timezone("Europe/Berlin")).strftime("%d.%m.%Y %H:%M:%S %Z")
        root = ET.Element("tv", attrib={"generator-info-name": f"Fellfresse Pluto {region_label} EPG", "generated-ts": generated_ts})
        seen_channels = set()
        seen_programmes = set()
        all_program_data = []

        for code in codes:
            error = self.update_epg(code, range_count=range_count, hours_back=hours_back)
            if error:
                return error

            stations, error = self.get_channels(code)
            if error:
                return error

            target_tz = self._get_timezone(code)

            for station in stations:
                if station["id"] not in seen_channels:
                    seen_channels.add(station["id"])
                    channel = ET.SubElement(root, "channel", attrib={"id": station["id"]})
                    ET.SubElement(channel, "display-name").text = self._strip_illegal_characters(station["name"])
                    if station["logo"]:
                        ET.SubElement(channel, "icon", attrib={"src": station["logo"]})

            for resp in self.epg_data.get(code, []):
                filtered_data = []
                for entry in resp.get("data", []):
                    ch_id = entry["channelId"]
                    unique_timelines = [
                        tl for tl in entry.get("timelines", [])
                        if (ch_id, tl["start"]) not in seen_programmes and not seen_programmes.add((ch_id, tl["start"]))
                    ]
                    if unique_timelines:
                        filtered_data.append({"channelId": ch_id, "timelines": unique_timelines})
                all_program_data.append((target_tz, {"data": filtered_data}))

        for target_tz, elem in all_program_data:
            root = self._read_epg_data(elem, root, target_tz)

        ET.indent(ET.ElementTree(root), '  ')
        header = (
            f'<?xml version="1.0" encoding="latin-1"?>\n'
            f'<!-- Automatisch erstellt von Fellfresse am {generated_ts} -->\n'
            f'<!DOCTYPE tv SYSTEM "xmltv.dtd">\n'
        )
        with gzip.open(compressed_file_path, 'wt', encoding='latin-1', errors='xmlcharrefreplace') as f_out:
            f_out.write(header + ET.tostring(root, encoding='unicode'))

        print(f"Erfolgreich erstellt: {compressed_file_path} ({len(seen_channels)} Sender)")
        return None

    def create_channel_list_txt(self, country_codes=None, output_name="Senderliste.txt", max_updates=15):
        """Erstellt eine zusammengefasste Textdatei mit Changelog der letzten 5 Tage und allen Sendern."""
        codes, err = self._normalize_codes(["de", "at", "ch"] if country_codes is None else country_codes)
        if err:
            return err

        txt_file_path = os.path.join(self.epg_dir, os.path.basename(output_name))
        previous_entries = set()
        previous_update_blocks = []

        if os.path.exists(txt_file_path):
            with open(txt_file_path, "r", encoding="utf-8") as f:
                raw_lines = [line.rstrip("\r\n") for line in f]

            current_block = []
            in_update = False

            for line in raw_lines:
                stripped = line.strip()
                if stripped.startswith("=== Erstellt:") or stripped.startswith("=== Alle Sender"):
                    if current_block:
                        previous_update_blocks.append("\n".join(current_block))
                        current_block = []
                    in_update = False
                elif stripped.startswith(("=== Änderung ", "=== Update ")) and stripped.endswith(" ==="):
                    if current_block:
                        previous_update_blocks.append("\n".join(current_block))
                    current_block = [stripped]
                    in_update = True
                elif in_update and (stripped.startswith("+ ") or stripped.startswith("- ")):
                    current_block.append(stripped)
                else:
                    if current_block:
                        previous_update_blocks.append("\n".join(current_block))
                        current_block = []
                    in_update = False
                    if stripped and not stripped.startswith(("===", "+ ", "- ")):
                        previous_entries.add(stripped)

            if current_block:
                previous_update_blocks.append("\n".join(current_block))

        channels_map = {}
        for code in codes:
            stations, error = self.get_channels(code)
            if error:
                return error

            for station in stations:
                ch_id = station["id"]
                name = self._strip_illegal_characters(station["name"]).strip()
                entry = channels_map.setdefault(ch_id, {"name": name, "countries": []})
                if code.upper() not in entry["countries"]:
                    entry["countries"].append(code.upper())

        sorted_channels = sorted(channels_map.values(), key=lambda x: (len(x["countries"]), x["name"].lower()))
        current_lines = [f"{ch['name']} ({', '.join(ch['countries'])})" for ch in sorted_channels]
        current_entries = set(current_lines)

        added = sorted(current_entries - previous_entries, key=str.lower) if previous_entries else []
        removed = sorted(previous_entries - current_entries, key=str.lower) if previous_entries else []

        cet_tz = pytz.timezone("Europe/Berlin")
        now_cet = datetime.now(cet_tz)
        created_ts = now_cet.strftime("%d.%m.%Y %H:%M:%S %Z")

        if added or removed:
            ts = now_cet.strftime("%d.%m.%Y %H:%M %Z")
            new_block = [f"=== Änderung {ts} ==="]
            new_block.extend(f"+ {item}" for item in added)
            new_block.extend(f"- {item}" for item in removed)
            previous_update_blocks.insert(0, "\n".join(new_block))

        cutoff_dt = now_cet - timedelta(days=5)
        filtered_blocks = []
        for block in previous_update_blocks:
            match = re.search(r"=== (?:Änderung|Update) (\d{2}\.\d{2}\.\d{4} \d{2}:\d{2})", block.splitlines()[0])
            if match:
                try:
                    if cet_tz.localize(datetime.strptime(match.group(1), "%d.%m.%Y %H:%M")) >= cutoff_dt:
                        filtered_blocks.append(block)
                except ValueError:
                    filtered_blocks.append(block)
            else:
                filtered_blocks.append(block)

        recent_blocks = filtered_blocks[:max_updates] if max_updates else filtered_blocks
        output_lines = [f"=== Erstellt: {created_ts} ==="]
        if recent_blocks:
            output_lines.extend(["", "\n\n".join(recent_blocks)])
        output_lines.extend(["", f"=== Alle Sender ({len(current_lines)} Sender) ===", *current_lines])

        with open(txt_file_path, "w", encoding="utf-8") as f:
            f.write("\n".join(output_lines) + "\n")

        diff_info = f" | +{len(added)} neu, -{len(removed)} entfernt" if (added or removed) else (" | Keine Senderänderungen" if previous_entries else "")
        print(f"Erfolgreich erstellt: {txt_file_path} ({len(current_lines)} Sender{diff_info})")
        for item in added:
            print(f"  + {item}")
        for item in removed:
            print(f"  - {item}")

        return None


if __name__ == "__main__":
    client = PlutoEPGClient()
    dach_countries = ["de", "at", "ch"]

    for label, err in [
        ("EPG", client.create_xml_file(dach_countries, range_count=3, hours_back=2, output_name="epg-dach.xml.gz")),
        ("TXT", client.create_channel_list_txt(dach_countries)),
    ]:
        if err:
            print(f"{label}-Fehler bei DACH:", err)
