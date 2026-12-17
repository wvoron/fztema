"""
collectors/google_places_collector.py — Сбор сайтов через Google Places API.

Использует Google Places API (New) для поиска организаций в Санкт-Петербурге.

Источник: https://places.googleapis.com/v1/places:searchText

ВАЖНО:
- Требует API-ключ Google Cloud с активированным Places API
- Если ключ не задан — коллектор пропускается с предупреждением
- Уважает квоты Google API
"""

import os
import re
from typing import List, Optional
from urllib.parse import urlencode

from collectors.base import BaseCollector, CollectedSite, CollectorConfig


# Поисковые запросы для Google Places
SEARCH_QUERIES = {
    "стоматология Санкт-Петербург Россия": "Стоматология",
    "автосервис Санкт-Петербург Россия": "Автосервис",
    "детский развивающий центр Санкт-Петербург Россия": "Детский центр",
    "школа иностранных языков Санкт-Петербург Россия": "Языковая школа",
}

# Типы Google Places API для фильтрации
PLACE_TYPES = {
    "Стоматология": "dentist",
    "Автосервис": "car_repair",
    "Детский центр": "child_care_agency",
    "Языковая школа": "school",
}


class GooglePlacesCollector(BaseCollector):
    """
    Коллектор сайтов через Google Places API.

    Особенности:
    - Использует Places API (New) — searchText
    - Требует GOOGLE_PLACES_API_KEY
    - Уважает квоты (задержка между запросами)
    - Graceful skip если ключ не задан
    """

    SOURCE_NAME = "google_places"
    API_BASE = "https://places.googleapis.com/v1/places:searchText"

    def __init__(self, config: CollectorConfig = None, api_key: str = None):
        super().__init__(config or CollectorConfig(
            request_delay=1.5,  # Google API квоты
            max_retries=3,
            timeout=30,
            max_results=400,
        ))
        self.api_key = api_key or os.environ.get("GOOGLE_PLACES_API_KEY", "")

    async def _api_request(self, url: str, json_body: dict) -> Optional[dict]:
        """Выполняет запрос к Google Places API."""
        import aiohttp

        if not self.api_key:
            return None

        await self._throttle()

        try:
            timeout = aiohttp.ClientTimeout(total=self.config.timeout)
            headers = {
                "Content-Type": "application/json",
                "X-Goog-Api-Key": self.api_key,
                "X-Goog-FieldMask": (
                    "places.displayName,places.websiteUri,"
                    "places.formattedAddress,places.nationalPhoneNumber,"
                    "places.types,places.id,places.location"
                ),
            }

            async with aiohttp.ClientSession(
                timeout=timeout, headers=headers
            ) as session:
                async with session.post(url, json=json_body) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    elif resp.status == 403:
                        self.logger.warning("Google Places API: 403 Forbidden (quota or key issue)")
                        return None
                    elif resp.status == 429:
                        self.logger.warning("Google Places API: 429 Too Many Requests")
                        return None
                    else:
                        self.logger.warning(
                            "Google Places API: HTTP %d", resp.status
                        )
                        return None
        except Exception as e:
            self.logger.warning("Google Places request failed: %s", e)
            return None

    def _parse_place(self, place: dict, niche: str) -> Optional[CollectedSite]:
        """Парсит один объект Place из ответа API."""
        # URL сайта
        website = place.get("websiteUri", "").strip()
        if not website:
            return None

        # Валидация
        if not re.match(r'^https?://[^\s]+$', website):
            return None

        # Название
        display_name = place.get("displayName", {})
        name = display_name.get("text", "").strip()
        if not name:
            return None

        # Адрес
        address = place.get("formattedAddress", "").strip()

        # Телефон
        phone = place.get("nationalPhoneNumber", "").strip()

        return CollectedSite(
            url=website,
            name=name,
            niche=niche,
            source=self.SOURCE_NAME,
            address=address,
            phone=phone,
            extra={
                "google_place_id": place.get("id"),
                "types": place.get("types", []),
                "lat": place.get("location", {}).get("latitude"),
                "lng": place.get("location", {}).get("longitude"),
            },
        )

    async def collect(self) -> List[CollectedSite]:
        """
        Собирает сайты через Google Places API.

        Алгоритм:
        1. Проверяет наличие API-ключа
        2. Для каждой категории делает searchText-запрос
        3. Обрабатывает пагинацию через nextPageToken
        4. Извлекает сайты, имена, адреса
        """
        if not self.api_key:
            self.logger.warning(
                "Google Places API key not set. "
                "Set GOOGLE_PLACES_API_KEY env var. Skipping."
            )
            return []

        all_results: List[CollectedSite] = []
        seen_urls = set()

        for query, niche in SEARCH_QUERIES.items():
            if self._check_limit():
                break

            self.logger.info("Google Places search: %s", query)

            # Начальный запрос
            body = {
                "textQuery": query,
                "languageCode": "ru",
                "regionCode": "RU",
                "maxResultCount": 20,
                "locationRestriction": {
                    "circle": {
                        "center": {
                            "latitude": 59.9343,
                            "longitude": 30.3351,
                        },
                        "radius": 25000.0,  # 25 км от центра СПб
                    }
                },
            }

            # Пагинация
            page_token = None
            max_pages = 5

            for page_num in range(max_pages):
                if self._check_limit():
                    break

                if page_token:
                    body = {"pageToken": page_token}

                response = await self._api_request(self.API_BASE, body)

                if not response:
                    break

                places = response.get("places", [])

                for place in places:
                    if self._check_limit():
                        break

                    site = self._parse_place(place, niche)
                    if site and site.url not in seen_urls:
                        seen_urls.add(site.url)
                        all_results.append(site)
                        self._results_count += 1

                # Проверяем nextPageToken
                page_token = response.get("nextPageToken")
                if not page_token:
                    break

        return all_results
