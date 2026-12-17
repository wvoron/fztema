"""Собирает сайты организаций Санкт-Петербурга из OpenStreetMap через Overpass API.

Запуск:
    python collect_sites.py

Результат:
    sites.txt       — адреса для check_site.py
    sites_info.csv  — адрес, название и ниша

Источник данных: OpenStreetMap (© OpenStreetMap contributors), лицензия ODbL.
Скрипт не обходит защиту сайтов и не проверяет их содержимое.
"""

import csv
import ipaddress
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


PER_NICHE = 25
SERVERS = (
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
)
NICHES = {
    "стоматология": ['["amenity"="dentist"]', '["healthcare"="dentist"]'],
    "автосервис": ['["shop"="car_repair"]'],
    "детский центр": ['["amenity"="childcare"]', '["amenity"="kindergarten"]'],
    "языковая школа": ['["amenity"="language_school"]'],
}

# Домены и их поддомены, которые обычно являются каталогами, соцсетями или платформами.
SKIP_DOMAINS = (
    "vk.com", "vk.ru", "t.me", "instagram.com", "facebook.com",
    "wa.me", "ok.ru", "2gis.ru", "yandex.ru", "yclients.com",
    "dikidi.net", "sonline.su", "bukza.com", "google.com",
    "youtube.com", "tiktok.com", "telegram.me", "dzen.ru",
    "gov.ru", "gov.spb.ru", "edu.ru",
)


def normalize_site(value):
    """Возвращает нормализованный домен или None для некорректного/неподходящего URL."""
    if not value:
        return None

    value = str(value).strip()
    # OSM иногда хранит несколько адресов в одном поле.
    value = value.split(";")[0].strip()
    if not value:
        return None
    if "://" not in value:
        value = "https://" + value

    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        if not parsed.hostname or parsed.username or parsed.password:
            return None
        if parsed.port not in (None, 80, 443):
            return None

        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        if host.startswith("www."):
            host = host[4:]
        if "." not in host or host == "localhost":
            return None

        try:
            address = ipaddress.ip_address(host)
            if not address.is_global:
                return None
            return str(address)
        except ValueError:
            return host
    except (ValueError, UnicodeError):
        return None


def is_skipped_domain(host):
    return any(host == blocked or host.endswith("." + blocked) for blocked in SKIP_DOMAINS)


def pick(elements):
    """Дедуплицирует организации по домену и исключает явные каталоги/платформы."""
    candidates = []
    for element in elements:
        tags = element.get("tags") or {}
        website = tags.get("website") or tags.get("contact:website") or tags.get("url")
        host = normalize_site(website)
        if not host or is_skipped_domain(host):
            continue
        if tags.get("operator:type", "").lower() in ("public", "government"):
            continue

        name = (tags.get("name") or tags.get("brand") or "").strip()
        candidates.append((host, name))

    # Один и тот же домен у нескольких объектов может означать филиальную сеть.
    # Порог — эвристика, а не доказательство принадлежности одной компании.
    counts = Counter(host for host, _ in candidates)
    unique = {}
    for host, name in candidates:
        if counts[host] >= 3:
            continue
        if host not in unique or (not unique[host] and name):
            unique[host] = name

    return sorted(unique.items(), key=lambda item: item[0])


def evenly_spaced(items, limit):
    """Детерминированно выбирает точки по всему отсортированному списку."""
    if len(items) <= limit:
        return list(items)
    if limit <= 0:
        return []
    count = len(items)
    indexes = [min(count - 1, int((i + 0.5) * count / limit)) for i in range(limit)]
    return [items[index] for index in indexes]


def build_query(filters):
    selectors = "".join(f"nwr{item}(area.spb);" for item in filters)
    return (
        '[out:json][timeout:90];'
        'area["ISO3166-2"="RU-SPE"]->.spb;'
        f'({selectors});'
        'out tags;'
    )


def fetch(api, filters):
    query = build_query(filters)
    for server in SERVERS:
        try:
            response = api.post(server, form={"data": query}, timeout=120_000)
            if response.ok:
                payload = response.json()
                elements = payload.get("elements", [])
                if not isinstance(elements, list):
                    print(f"  {server}: неожиданный формат ответа")
                    continue
                return elements
            print(f"  {server}: HTTP {response.status}")
        except Exception as error:
            print(f"  {server}: {str(error).splitlines()[0]}")
    return []


def write_outputs(rows):
    sites_path = Path("sites.txt")
    csv_path = Path("sites_info.csv")
    sites_tmp = sites_path.with_suffix(".txt.tmp")
    csv_tmp = csv_path.with_suffix(".csv.tmp")

    sites_tmp.write_text(
        "".join(f"{host}\n" for host, _name, _niche in rows),
        encoding="utf-8",
    )
    with csv_tmp.open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file, delimiter=";")
        writer.writerow(["Сайт", "Название", "Ниша"])
        writer.writerows(rows)

    sites_tmp.replace(sites_path)
    csv_tmp.replace(csv_path)


def main():
    rows = []
    seen = set()

    with sync_playwright() as playwright:
        api = playwright.request.new_context(
            user_agent="local-site-research/1.0 (OpenStreetMap Overpass client)"
        )
        try:
            for index, (niche, filters) in enumerate(NICHES.items()):
                if index:
                    time.sleep(1)  # не создаём серию мгновенных запросов к Overpass

                found = pick(fetch(api, filters))
                available = [item for item in found if item[0] not in seen]
                chosen = evenly_spaced(available, PER_NICHE)
                seen.update(host for host, _name in chosen)

                print(f"{niche}: найдено {len(available)}, выбрано {len(chosen)}")
                rows.extend((host, name, niche) for host, name in chosen)
        finally:
            api.dispose()

    if not rows:
        print("Сайты не получены. Существующие sites.txt и sites_info.csv не изменены.")
        return

    write_outputs(rows)
    print(f"\nГотово: {len(rows)} сайтов.")
    print("Созданы sites.txt и sites_info.csv.")
    print("Источник: OpenStreetMap, © OpenStreetMap contributors, ODbL.")


if __name__ == "__main__":
    main()
