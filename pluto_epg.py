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
            'accept-language': 'en-US,en;q=0.9',
            'origin': 'https://pluto.tv',
            'referer': 'https://pluto.tv/',
            'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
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

        if country_code in self.x_forward:
            boot_headers.update(self.x_forward[country_code])

        try:
            response = self.session.get('https://boot.pluto.tv/v4/start', headers=boot_headers, params=boot_params)
        except Exception as e:
            return None, f"Error Exception type: {type(e).__name__}"

        if 200 <= response.status_code <= 201:
            resp = response.json()
            self.response_list[country_code] = resp
            self.session_at[country_code] = current_date
            return resp, None
        else:
            return None, f"HTTP failure {response.status_code}: {response.text}"

    def get_channels(self, country_code):
        """Lädt die Senderliste inklusive EPG-Metadaten."""
        if country_code in self.all_channels:
            return self.all_channels[country_code], None

        resp, error = self._boot(country_code)
        if error:
            return None, error

        token = resp.get('sessionToken')
        if not token:
            return None, "Kein Session-Token erhalten"

        url = "https://service-channels.clusters.pluto.tv/v2/guide/channels"
        headers = {
            'authority': 'service-channels.clusters.pluto.tv',
            'accept': '*/*',
            'authorization': f'Bearer {token}',
            'origin': 'https://pluto.tv',
            'referer': 'https://pluto.tv/',
        }
        params = {'channelIds': '', 'offset': '0', 'limit': '1000', 'sort': 'number:asc'}

        if country_code in self.x_forward:
            headers.update(self.x_forward[country_code])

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

    def _strip_illegal_characters(self, xml_string):
        if not xml_string:
            return ""
        illegal_char_pattern = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
        return illegal_char_pattern.sub('', xml_string)

    def update_epg(self, country_code, range_count=3, hours_back=2):
        """Lädt die Programmdaten (Timelines) rückwirkend ab hours_back für den angegebenen Zeitraum (3 * 12h = 36h)."""
        if country_code in self.epg_data:
            return None

        resp, error = self._boot(country_code)
        if error:
            return error

        token = resp.get('sessionToken')
        if not token:
            return "Kein Session-Token erhalten"

        start_dt_utc = datetime.now(pytz.utc) - timedelta(hours=hours_back)
        start_time = start_dt_utc.strftime("%Y-%m-%dT%H:00:00.000Z")
        end_time = start_time

        url = "https://service-channels.clusters.pluto.tv/v2/guide/timelines"
        epg_headers = {
            'authority': 'service-channels.clusters.pluto.tv',
            'accept': '*/*',
            'authorization': f'Bearer {token}',
            'origin': 'https://pluto.tv',
            'referer': 'https://pluto.tv/',
        }
        epg_params = {'start': start_time, 'channelIds': '', 'duration': '720'}

        if country_code in self.x_forward:
            epg_headers.update(self.x_forward[country_code])

        station_list, error = self.get_channels(country_code)
        if error:
            return error

        id_values = [d['id'] for d in station_list]
        grouped_id_values = [id_values[i:i + 100] for i in range(0, len(id_values), 100)]
        country_data = []

        for _ in range(range_count):
            if end_time != start_time:
                start_time = end_time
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

            end_time = (
                datetime.strptime(response.json()["meta"]["endDateTime"], "%Y-%m-%dT%H:%M:%S.%fZ")
                .replace(tzinfo=pytz.utc)
                .strftime("%Y-%m-%dT%H:00:00.000Z")
            )

        self.epg_data[country_code] = country_data
        return None

    def _find_tuples_by_value(self, dictionary, target_value):
        result_list = []
        for key, values in dictionary.items():
            if target_value in values:
                result_list.extend(key)
        return result_list if result_list else [target_value]

    def _read_epg_data(self, resp, root, target_tz):
        series_genres = {
            ("Animated",): ["Family Animation", "Cartoons"],
            ("Educational",): ["Education & Guidance", "Instructional & Educational"],
            ("News",): ["News and Information", "General News", "News + Opinion"],
            ("History",): ["History & Social Studies"],
            ("Politics",): ["Politics"],
            ("Action",): [
                "Action & Adventure", "Action Classics", "Martial Arts", "Crime Action",
                "Family Adventures", "Action Sci-Fi & Fantasy", "Action Thrillers", "African-American Action",
            ],
            ("Adventure",): ["Action & Adventure", "Adventures", "Sci-Fi Adventure"],
            ("Reality",): ["Reality", "Reality Drama", "Courtroom Reality", "Occupational Reality", "Celebrity Reality"],
            ("Documentary",): [
                "Documentaries", "Social & Cultural Documentaries", "Science and Nature Documentaries",
                "Miscellaneous Documentaries", "Crime Documentaries", "Travel & Adventure Documentaries",
                "Sports Documentaries", "Military Documentaries", "Political Documentaries", "Foreign Documentaries",
                "Religion & Mythology Documentaries", "Historical Documentaries", "Biographical Documentaries",
                "Faith & Spirituality Documentaries",
            ],
            ("Biography",): ["Biographical Documentaries", "Inspirational Biographies"],
            ("Science Fiction",): ["Sci-Fi Thrillers", "Sci-Fi Adventure", "Action Sci-Fi & Fantasy"],
            ("Thriller",): ["Sci-Fi Thrillers", "Thrillers", "Crime Thrillers"],
            ("Talk",): ["Talk & Variety", "Talk Show"],
            ("Variety",): ["Sketch Comedies"],
            ("Home Improvement",): ["Art & Design", "DIY & How To", "Home Improvement"],
            ("House/garden",): ["Home & Garden"],
            ("Cooking",): ["Cooking Instruction", "Food & Wine", "Food Stories"],
            ("Travel",): ["Travel & Adventure Documentaries", "Travel"],
            ("Western",): ["Westerns", "Classic Westerns"],
            ("LGBTQ",): ["Gay & Lesbian", "Gay & Lesbian Dramas", "Gay"],
            ("Game show",): ["Game Show"],
            ("Military",): ["Classic War Stories"],
            ("Comedy",): [
                "Cult Comedies", "Spoofs and Satire", "Slapstick", "Classic Comedies", "Stand-Up",
                "Sports Comedies", "African-American Comedies", "Showbiz Comedies", "Sketch Comedies",
                "Teen Comedies", "Latino Comedies", "Family Comedies",
            ],
            ("Crime",): ["Crime Action", "Crime Drama", "Crime Documentaries"],
            ("Sports",): ["Sports", "Sports & Sports Highlights", "Sports Documentaries", "Poker & Gambling"],
            ("Poker & Gambling",): ["Poker & Gambling"],
            ("Crime drama",): ["Crime Drama"],
            ("Drama",): ["Classic Dramas", "Family Drama", "Indie Drama", "Romantic Drama", "Crime Drama"],
            ("Children",): ["Kids", "Children & Family", "Kids' TV", "Cartoons", "Animals", "Family Animation", "Ages 2-4", "Ages 11-12"],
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
                title = ET.SubElement(programme, "title")
                title.text = self._strip_illegal_characters(timeline["title"])

                episode = timeline.get("episode", {})
                series = episode.get("series", {})
                stype = series.get("type", "")

                if stype == "live":
                    if episode.get("clip", {}).get("originalReleaseDate") == timeline["start"]:
                        ET.SubElement(programme, "live")
                    if episode.get("season"):
                        ep = ET.SubElement(programme, "episode-num", attrib={"system": "onscreen"})
                        ep.text = f'S{episode["season"]:02d}E{episode["number"]:02d}'
                        ep2 = ET.SubElement(programme, "episode-num", attrib={"system": "pluto"})
                        ep2.text = episode["_id"]
                elif stype == "tv":
                    if episode.get("season") and episode.get("number"):
                        ep = ET.SubElement(programme, "episode-num", attrib={"system": "onscreen"})
                        ep.text = f'S{episode["season"]:02d}E{episode["number"]:02d}'
                    ep2 = ET.SubElement(programme, "episode-num", attrib={"system": "pluto"})
                    ep2.text = episode["_id"]

                orig_date = episode.get("clip", {}).get("originalReleaseDate")
                if orig_date:
                    parsed_date_utc = datetime.strptime(orig_date, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=pytz.utc)
                    parsed_date_local = parsed_date_utc.astimezone(target_tz)
                    air = ET.SubElement(programme, "episode-num", attrib={"system": "original-air-date"})
                    air.text = parsed_date_utc.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + 'Z'

                    date = ET.SubElement(programme, "date")
                    date.text = parsed_date_local.strftime("%Y%m%d")

                desc = ET.SubElement(programme, "desc")
                desc.text = self._strip_illegal_characters(episode.get("description", "")).replace('&quot;', '"')

                tile_path = series.get("tile", {}).get("path")
                if tile_path:
                    ET.SubElement(programme, "icon", attrib={"src": tile_path})

                if series.get("_id"):
                    sid = ET.SubElement(programme, "series-id", attrib={"system": "pluto"})
                    sid.text = series["_id"]

                ep_name = episode.get("name", "")
                if ep_name and timeline["title"].lower() != ep_name.lower():
                    sub = ET.SubElement(programme, "sub-title")
                    sub.text = self._strip_illegal_characters(ep_name)

                categories = []
                if episode.get("genre"):
                    categories.extend(self._find_tuples_by_value(series_genres, episode["genre"]))
                if stype == "tv":
                    categories.append("Series")
                elif stype == "film":
                    categories.append("Movie")
                if episode.get("subGenre"):
                    categories.extend(self._find_tuples_by_value(series_genres, episode["subGenre"]))

                for category in dict.fromkeys(categories):
                    cat_elem = ET.SubElement(programme, "category")
                    cat_elem.text = category

        return root

    def create_xml_file(self, country_codes, range_count=3, hours_back=2, output_name=None):
        """
        Erstellt ausschließlich die komprimierte XMLTV-GZ-Datei im Ordner ./PlutoTV
        für ein einzelnes Land (str) oder mehrere Länder kombiniert (list).
        """
        if isinstance(country_codes, str):
            codes = [country_codes]
            base_name = output_name or f"epg-{country_codes}.xml"
            region_label = country_codes.upper()
        elif isinstance(country_codes, list):
            codes = country_codes
            base_name = output_name or "epg-dach.xml"
            if {c.lower() for c in codes} == {"de", "at", "ch"}:
                region_label = "DACH"
            else:
                region_label = ", ".join(c.upper() for c in codes)
        else:
            return "Ungültiger Typ für country_codes (erwartet str oder list)."

        file_name = base_name if base_name.endswith(".gz") else f"{base_name}.gz"
        compressed_file_path = os.path.join(self.epg_dir, os.path.basename(file_name))

        cet_tz = pytz.timezone("Europe/Berlin")
        generated_ts = datetime.now(cet_tz).strftime("%d.%m.%Y %H:%M:%S %Z")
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
                    display_name = ET.SubElement(channel, "display-name")
                    display_name.text = self._strip_illegal_characters(station["name"])
                    if station["logo"]:
                        ET.SubElement(channel, "icon", attrib={"src": station["logo"]})

            for resp in self.epg_data.get(code, []):
                filtered_data = []
                for entry in resp.get("data", []):
                    ch_id = entry["channelId"]
                    unique_timelines = []
                    for tl in entry.get("timelines", []):
                        prog_key = (ch_id, tl["start"])
                        if prog_key not in seen_programmes:
                            seen_programmes.add(prog_key)
                            unique_timelines.append(tl)
                    if unique_timelines:
                        filtered_data.append({"channelId": ch_id, "timelines": unique_timelines})
                all_program_data.append((target_tz, {"data": filtered_data}))

        for target_tz, elem in all_program_data:
            root = self._read_epg_data(elem, root, target_tz)

        tree = ET.ElementTree(root)
        ET.indent(tree, '  ')

        doctype = '<!DOCTYPE tv SYSTEM "xmltv.dtd">'
        xml_declaration = "<?xml version='1.0' encoding='utf-8'?>"
        output_content = xml_declaration + '\n' + doctype + '\n' + ET.tostring(root, encoding='utf-8').decode('utf-8')

        with gzip.open(compressed_file_path, 'wt', encoding='utf-8') as f_out:
            f_out.write(output_content)

        print(f"Erfolgreich erstellt: {compressed_file_path} ({len(seen_channels)} Sender)")
        return None

    def create_channel_list_txt(self, country_codes=None, output_name="Senderliste.txt", max_updates=3):
        """
        Erstellt eine zusammengefasste Textdatei im Ordner ./PlutoTV mit allen Sendern
        und den zugehörigen Ländern hinter dem Sendernamen.
        Schreibt neue (+) und entfernte (-) Sender mit Zeitstempel nach vorne
        und behält die Historie der letzten max_updates Aktualisierungen bei.
        """
        if country_codes is None:
            country_codes = ["de", "at", "ch"]
        elif isinstance(country_codes, str):
            country_codes = [country_codes]

        txt_file_path = os.path.join(self.epg_dir, os.path.basename(output_name))

        previous_entries = set()
        existing_updates = []

        if os.path.exists(txt_file_path):
            with open(txt_file_path, "r", encoding="utf-8") as f:
                content = f.read()

            if "=== Gesamtliste ===" in content:
                updates_part, list_part = content.split("=== Gesamtliste ===", 1)
                for line in list_part.splitlines():
                    line = line.strip()
                    if line:
                        previous_entries.add(line)

                raw_blocks = re.split(r'(?==== Update )', updates_part.strip())
                for block in raw_blocks:
                    block = block.strip()
                    if block.startswith("=== Update "):
                        existing_updates.append(block)
            else:
                for line in content.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith(("=== Neue Sender ===", "=== Entfernte Sender ===")):
                        break
                    if not line.startswith(("+", "-")):
                        previous_entries.add(line)

        channels_map = {}

        for code in country_codes:
            stations, error = self.get_channels(code)
            if error:
                return error

            for station in stations:
                ch_id = station["id"]
                name = self._strip_illegal_characters(station["name"]).strip()

                if ch_id not in channels_map:
                    channels_map[ch_id] = {
                        "name": name,
                        "countries": []
                    }
                if code.upper() not in channels_map[ch_id]["countries"]:
                    channels_map[ch_id]["countries"].append(code.upper())

        sorted_channels = sorted(channels_map.values(), key=lambda x: x["name"].lower())

        current_lines = [
            f"{ch['name']} ({', '.join(ch['countries'])})"
            for ch in sorted_channels
        ]
        current_entries = set(current_lines)

        added = sorted(current_entries - previous_entries, key=lambda x: x.lower()) if previous_entries else []
        removed = sorted(previous_entries - current_entries, key=lambda x: x.lower()) if previous_entries else []

        if added or removed:
            cet_tz = pytz.timezone("Europe/Berlin")
            ts = datetime.now(cet_tz).strftime("%d.%m.%Y %H:%M %Z")
            new_block_lines = [f"=== Update {ts} ==="]
            for item in added:
                new_block_lines.append(f"+ {item}")
            for item in removed:
                new_block_lines.append(f"- {item}")
            existing_updates.insert(0, "\n".join(new_block_lines))

        kept_updates = existing_updates[:max_updates]

        output_lines = []
        if kept_updates:
            output_lines.append("\n\n".join(kept_updates))
            output_lines.append("")
            output_lines.append("=== Gesamtliste ===")

        output_lines.extend(current_lines)

        with open(txt_file_path, "w", encoding="utf-8") as f:
            f.write("\n".join(output_lines) + "\n")

        diff_info = ""
        if previous_entries:
            diff_info = f" | +{len(added)} neu, -{len(removed)} entfernt"
        print(f"Erfolgreich erstellt: {txt_file_path} ({len(sorted_channels)} Sender{diff_info})")
        return None


if __name__ == "__main__":
    client = PlutoEPGClient(epg_dir="./PlutoTV")
    dach_countries = ["de", "at", "ch"]

    # 1. Getrennte EPG-Dateien (.xml.gz in ./PlutoTV) pro Land erstellen (inkl. 2h Rückblick)
    for country in dach_countries:
        err = client.create_xml_file(country, hours_back=2)
        if err:
            print(f"EPG-Fehler bei {country}:", err)

    # 2. Kombinierte DACH-EPG-Datei (./PlutoTV) erstellen (inkl. 2h Rückblick)
    err = client.create_xml_file(dach_countries, hours_back=2, output_name="epg-dach.xml.gz")
    if err:
        print("EPG-Fehler bei DACH:", err)

    # 3. Senderliste als TXT nur für DACH mit Land hinter dem Sender + Historie der letzten 3 Updates
    err = client.create_channel_list_txt(dach_countries, output_name="DACH_Senderliste.txt", max_updates=3)
    if err:
        print("TXT-Fehler bei DACH:", err)
