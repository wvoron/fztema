"""
collectors/osm_collector.py — Сбор сайтов из OpenStreetMap через Overpass API.

Использует Overpass API для поиска организаций в Санкт-Петербурге
по категориям: стоматологии, автосервисы, детские центры, языковые школы.

Источник: https://overpass-api.de/api/
"""

import re
from typing import List
from urllib.parse import quote

from collectors.base import BaseCollector, CollectedSite, CollectorConfig


# Категории OSM и соответствующие ниши
OSM_CATEGORIES = {
    "amenity=dentist": "Стоматология",
    "amenity=clinic+healthcare=dentist": "Стоматология",
    "shop=car_repair": "Автосервис",
    "amenity=car_repair": "Автосервис",
    "amenity=childcare": "Детский центр",
    "amenity=kindergarten": "Детский центр",
    "amenity=language_school": "Языковая школа",
}

# Overpass-запрос для Санкт-Петербурга (приблизительные границы)
OVERPASS_QUERY_TEMPLATE = """
[out:json][timeout:60];
area["name"="Санкт-Петербург"]["admin_level"="4"]->.spb;
(
  {queries}
);
out body;
"""


class OSMCollector(BaseCollector):
    """
    Коллектор сайтов из OpenStreetMap через Overpass API.

    Особенности:
    - Пассивный запрос к Overpass API (GET)
    - Не требует API-ключей
    - Данные могут быть неполными (зависит от активности мапперов)
    - Уважает rate limits Overpass API
    """

    SOURCE_NAME = "osm"
    OVERPASS_ENDPOINT = "https://overpass-api.de/api/interpreter"

    def __init__(self, config: CollectorConfig = None):
        super().__init__(config or CollectorConfig(
            request_delay=5.0,  # Overpass просит не частить
            max_retries=2,
            timeout=120,  # Overpass-запросы могут быть долгими
            max_results=1000,
        ))

    def _build_overpass_query(self) -> str:
        """Формирует Overpass QL-запрос для всех категорий."""
        queries = []

        for tag, _ in OSM_CATEGORIES.items():
            if "+" in tag:
                # Составной тег: amenity=clinic + healthcare=dentist
                parts = tag.split("+")
                tag_parts = " ".join(f'["{p.split("=")[0]}"="{p.split("=")[1]}"]' for p in parts)
                queries.append(f'  node{tag_parts}(area.spb);')
                queries.append(f'  way{tag_parts}(area.spb);')
            else:
                key, value = tag.split("=")
                queries.append(f'  node["{key}"="{value}"](area.spb);')
                queries.append(f'  way["{key}"="{value}"](area.spb);')

        return OVERPASS_QUERY_TEMPLATE.format(queries="\n".join(queries))

    def _extract_website(self, tags: dict) -> str:
        """Извлекает URL сайта из тегов OSM."""
        # Приоритет: website > contact:website > url
        for key in ["website", "contact:website", "url"]:
            url = tags.get(key, "").strip()
            if url:
                # Убираем префиксы типа "http://" если дублируются
                url = url.strip().rstrip("/")
                if url and not url.startswith(("http://", "https://")):
                    url = "https://" + url
                return url
        return ""

    def _extract_name(self, tags: dict, niche: str) -> str:
        """Извлекает название организации."""
        # Приоритет: name > name:ru > operator > brand
        for key in ["name", "name:ru", "operator", "brand"]:
            name = tags.get(key, "").strip()
            if name:
                return name

        # Fallback: используем нишу + тип
        amenity = tags.get("amenity", tags.get("shop", ""))
        return f"{niche} ({amenity})"

    def _extract_phone(self, tags: dict) -> str:
        """Извлекает телефон."""
        for key in ["phone", "contact:phone"]:
            phone = tags.get(key, "").strip()
            if phone:
                return phone
        return ""

    def _extract_address(self, tags: dict) -> str:
        """Извлекает адрес."""
        addr_parts = []
        for key in ["addr:street", "addr:housenumber", "addr:city"]:
            val = tags.get(key, "").strip()
            if val:
                addr_parts.append(val)
        return ", ".join(addr_parts) if addr_parts else ""

    def _parse_element(self, element: dict, niche: str) -> CollectedSite | None:
        """Парсит один элемент из ответа Overpass."""
        tags = element.get("tags", {})

        website = self._extract_website(tags)
        if not website:
            return None  # Нет сайта — пропускаем

        # Базовая валидация URL
        if not re.match(r'^https?://[^\s]+$', website):
            self.logger.debug("Invalid URL format: %s", website)
            return None

        name = self._extract_name(tags, niche)
        phone = self._extract_phone(tags)
        address = self._extract_address(tags)

        return CollectedSite(
            url=website,
            name=name,
            niche=niche,
            source=self.SOURCE_NAME,
            address=address,
            phone=phone,
            extra={
                "osm_id": element.get("id"),
                "osm_type": element.get("type"),
                "lat": element.get("lat"),
                "lon": element.get("lon"),
            },
        )

    async def collect(self) -> List[CollectedSite]:
        """
        Собирает сайты из OpenStreetMap через Overpass API.

        Алгоритм:
        1. Формирует Overpass QL-запрос
        2. Отправляет GET-запрос к Overpass API
        3. Парсит ответ и извлекает сайты
        """
        query = self._build_overpass_query()

        self.logger.info("Sending Overpass query (%d bytes)", len(query))

        response = await self._request_with_retry(
            "POST",
            self.OVERPASS_ENDPOINT,
            data={"data": query},
        )

        if not response:
            self.logger.error("Overpass API returned no data")
            return []

        elements = response.get("elements", [])
        self.logger.info("Overpass returned %d elements", len(elements))

        results: List[CollectedSite] = []
        seen_urls = set()

        for element in elements:
            if self._check_limit():
                break

            tags = element.get("tags", {})

            # Определяем нишу по тегам
            niche = None
            for tag, n in OSM_CATEGORIES.items():
                if "+" in tag:
                    parts = dict(p.split("=") for p in tag.split("+"))
                    if all(tags.get(k) == v for k, v in parts.items()):
                        niche = n
                        break
                else:
                    key, value = tag.split("=")
                    if tags.get(key) == value:
                        niche = n
                        break

            if not niche:
                continue

            site = self._parse_element(element, niche)
            if site and site.url not in seen_urls:
                seen_urls.add(site.url)
                results.append(site)
                self._results_count += 1

        # Удаляем дубликаты по URL
        return results
