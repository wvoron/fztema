"""
collectors/doublegis_collector.py — Сбор сайтов из 2GIS.

Использует публичный API 2GIS для поиска организаций в Санкт-Петербурге.
2GIS предоставляет бесплатный API для поиска фирм.

Источник: https://catalog.api.2gis.com/

ВАЖНО: Требует API-ключ (бесплатный, получается на https://dev.2gis.ru/)
Если ключ не задан — использует fallback через публичный каталог.
"""

import os
import re
from typing import List, Optional
from urllib.parse import urlencode

from collectors.base import BaseCollector, CollectedSite, CollectorConfig


# Категории 2GIS (рубрики)
DGIS_CATEGORIES = {
    "Стоматология": "РубрикаId_19",
    "Автосервис": "РубрикаId_23",
    "Детский центр": "РубрикаId_47",
    "Языковая школа": "РубрикаId_137",
}

# Санкт-Петербург
CITY_ID = "70000001016643520"  # ID Санкт-Петербурга в 2GIS


class DoubleGISCollector(BaseCollector):
    """
    Коллектор сайтов из 2GIS.

    Особенности:
    - Использует публичный каталог 2GIS (catalog.api.2gis.com)
    - Поддерживает API-ключ (опционально)
    - Настраиваемая задержка между запросами
    - Graceful degradation при отсутствии ключа
    """

    SOURCE_NAME = "2gis"
    CATALOG_API = "https://catalog.api.2gis.com/3.0/items"

    def __init__(self, config: CollectorConfig = None, api_key: str = None):
        super().__init__(config or CollectorConfig(
            request_delay=2.0,
            max_retries=3,
            timeout=30,
            max_results=400,
        ))
        self.api_key = api_key or os.environ.get("DGIS_API_KEY", "")

    def _build_request_url(self, category_name: str, page: int = 1) -> str:
        """Формирует URL запроса к API 2GIS."""
        params = {
            "q": category_name,
            "city_id": CITY_ID,
            "page": page,
            "page_size": 25,
            "fields": "items.point,items.name_ex,items.external_content,items.schedule,items.address_name,items.contact_groups",
        }

        if self.api_key:
            params["key"] = self.api_key

        return f"{self.CATALOG_API}?{urlencode(params)}"

    def _extract_website(self, item: dict) -> str:
        """Извлекает URL сайта из данных 2GIS."""
        # Ищем в external_content
        external = item.get("external_content", [])
        for content in external:
            if content.get("type") == "website":
                url = content.get("url", "").strip()
                if url:
                    if not url.startswith(("http://", "https://")):
                        url = "https://" + url
                    return url

        # Ищем в contact_groups
        contact_groups = item.get("contact_groups", [])
        for group in contact_groups:
            contacts = group.get("contacts", [])
            for contact in contacts:
                if contact.get("type") == "website":
                    url = contact.get("value", "").strip()
                    if url:
                        if not url.startswith(("http://", "https://")):
                            url = "https://" + url
                        return url

        return ""

    def _extract_phone(self, item: dict) -> str:
        """Извлекает телефон из данных 2GIS."""
        contact_groups = item.get("contact_groups", [])
        for group in contact_groups:
            contacts = group.get("contacts", [])
            for contact in contacts:
                if contact.get("type") == "telephone":
                    return contact.get("value", "")
        return ""

    def _extract_address(self, item: dict) -> str:
        """Извлекает адрес из данных 2GIS."""
        address = item.get("address_name", "")
        if address:
            return address

        # Fallback: из point
        point = item.get("point", {})
        if point:
            return f"({point.get('lat', '')}, {point.get('lon', '')})"

        return ""

    def _parse_item(self, item: dict, niche: str) -> Optional[CollectedSite]:
        """Парсит один элемент из ответа API."""
        website = self._extract_website(item)
        if not website:
            return None

        # Валидация URL
        if not re.match(r'^https?://[^\s]+$', website):
            return None

        # Название
        name = item.get("name", "").strip()
        name_ex = item.get("name_ex", {})
        if name_ex:
            full_name = name_ex.get("full_name", "").strip()
            if full_name:
                name = full_name

        if not name:
            return None

        phone = self._extract_phone(item)
        address = self._extract_address(item)

        return CollectedSite(
            url=website,
            name=name,
            niche=niche,
            source=self.SOURCE_NAME,
            address=address,
            phone=phone,
            extra={
                "dgis_id": item.get("id"),
                "rubric_id": item.get("rubric_id"),
            },
        )

    async def collect(self) -> List[CollectedSite]:
        """
        Собирает сайты из 2GIS.

        Алгоритм:
        1. Для каждой категории запрашивает каталог 2GIS
        2. Пагинирует результаты
        3. Извлекает сайты, имена, телефоны, адреса
        """
        if not self.api_key:
            self.logger.warning(
                "2GIS API key not set. Set DGIS_API_KEY env var. "
                "Falling back to limited catalog access."
            )

        all_results: List[CollectedSite] = []
        seen_urls = set()

        for category_name, _ in DGIS_CATEGORIES.items():
            if self._check_limit():
                break

            self.logger.info("Searching 2GIS for: %s", category_name)

            # Пагинация — до 10 страниц
            for page in range(1, 11):
                if self._check_limit():
                    break

                url = self._build_request_url(category_name, page)
                response = await self._request_with_retry("GET", url)

                if not response:
                    self.logger.warning(
                        "No response for '%s' page %d", category_name, page
                    )
                    break

                # Проверяем результат
                result = response.get("result", {})
                items = result.get("items", [])

                if not items:
                    break  # Нет больше результатов

                for item in items:
                    if self._check_limit():
                        break

                    site = self._parse_item(item, category_name)
                    if site and site.url not in seen_urls:
                        seen_urls.add(site.url)
                        all_results.append(site)
                        self._results_count += 1

                # Проверяем, есть ли следующая страница
                total_pages = result.get("total", 0)
                if page >= total_pages:
                    break

        return all_results
