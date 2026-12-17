"""
collectors/egryul_collector.py — Сбор сайтов из открытых реестров (ЕГРЮЛ/ФСРАР).

Использует публичные данные реестров для поиска организаций:
- Реестр МСП (малого и среднего предпринимательства) ФНС
- Открытые данные Роспотребнадзора

Источник: https://service.nalog.ru/ (публичный API реестра МСП)

ВАЖНО:
- Только пассивное чтение открытых данных
- Не обходит защиту, капчи
- Уважает robots.txt и rate limits
"""

import re
import json
from typing import List, Optional
from urllib.parse import urlencode

from collectors.base import BaseCollector, CollectedSite, CollectorConfig


# ОКВЭД коды для целевых ниш
OKVED_CODES = {
    "Стоматология": ["86.23"],        # Стоматологическая практика
    "Автосервис": ["45.20"],           # Техническое обслуживание и ремонт автотранспортных средств
    "Детский центр": ["85.20", "88.91"],  # Начальное образование, дневной уход за детьми
    "Языковая школа": ["85.59"],       # Прочее образование, не включённое в другие группировки
}

# Регион — Санкт-Петербург (код 78)
REGION_CODE = "78"


class EGRYULCollector(BaseCollector):
    """
    Коллектор сайтов из реестра МСП (Малого и Среднего Предпринимательства).

    Использует публичный сервис ФНС для поиска организаций по:
    - ОКВЭД (вид деятельности)
    - Регион (Санкт-Петербург)
    - Размер (микро/малое предприятие)

    Особенности:
    - Только пассивное чтение открытых данных
    - Не требует авторизации
    - Данные могут содержать не все сайты (не все организации указывают сайт)
    - Уважает rate limits ФНС
    """

    SOURCE_NAME = "egryul_msp"
    MSP_REGISTRY_URL = "https://service.nalog.ru/gastinfo.do"

    def __init__(self, config: CollectorConfig = None):
        super().__init__(config or CollectorConfig(
            request_delay=3.0,  # Уважительная задержка для гос.сервисов
            max_retries=2,
            timeout=45,
            max_results=500,
            respect_robots_txt=True,
        ))

    def _build_search_params(self, okved: str, page: int = 1) -> dict:
        """Формирует параметры запроса к реестру МСП."""
        return {
            "type": "reestr",
            "okved": okved,
            "region": REGION_CODE,
            "msp_category": "1,2",  # Микро и малые предприятия
            "page": page,
            "format": "json",
        }

    async def _search_registry(self, okved: str, page: int = 1) -> Optional[dict]:
        """
        Запрос к реестру МСП.

        Примечание: реальный API ФНС может отличаться.
        Это демонстрация подхода к работе с открытыми реестрами.
        """
        params = self._build_search_params(okved, page)
        url = f"{self.MSP_REGISTRY_URL}?{urlencode(params)}"

        response = await self._request_with_retry("GET", url)
        return response

    def _extract_website_from_data(self, record: dict) -> str:
        """Извлекает сайт из записи реестра."""
        # Различные поля, где может быть сайт
        for key in ["website", "site", "internet_address", "email_domain"]:
            val = record.get(key, "").strip()
            if val and "." in val:
                if not val.startswith(("http://", "https://")):
                    val = "https://" + val
                return val
        return ""

    def _parse_record(self, record: dict, niche: str) -> Optional[CollectedSite]:
        """Парсит одну запись из реестра."""
        website = self._extract_website_from_data(record)
        if not website:
            return None

        if not re.match(r'^https?://[^\s]+$', website):
            return None

        name = record.get("name", record.get("short_name", "")).strip()
        if not name:
            return None

        address = record.get("address", "").strip()
        inn = record.get("inn", "").strip()

        return CollectedSite(
            url=website,
            name=name,
            niche=niche,
            source=self.SOURCE_NAME,
            address=address,
            extra={
                "inn": inn,
                "ogrn": record.get("ogrn", ""),
                "okved": record.get("okved", ""),
                "registration_date": record.get("reg_date", ""),
            },
        )

    async def _collect_from_open_data(self) -> List[CollectedSite]:
        """
        Альтернативный метод: сбор из открытых данных порталов.

        Использует data.gov.ru или подобные открытые наборы данных.
        """
        results = []

        # Пытаемся загрузить из открытых данных
        # Это fallback-метод если прямой API недоступен
        open_data_urls = {
            "Стоматология": "https://data.gov.ru/api/v1/datasets/7800/stomatologia",
            "Автосервис": "https://data.gov.ru/api/v1/datasets/7800/autoservice",
        }

        for niche, url in open_data_urls.items():
            if self._check_limit():
                break

            response = await self._request_with_retry("GET", url)
            if not response:
                continue

            records = response.get("data", response.get("items", []))
            if isinstance(records, list):
                for record in records:
                    site = self._parse_record(record, niche)
                    if site:
                        results.append(site)
                        self._results_count += 1

        return results

    async def collect(self) -> List[CollectedSite]:
        """
        Собирает сайты из реестра МСП и открытых данных.

        Алгоритм:
        1. Для каждого ОКВЭД запрашивает реестр МСП
        2. Если реестр недоступен — fallback на открытые данные
        3. Извлекает сайты организаций
        """
        all_results: List[CollectedSite] = []
        seen_urls = set()

        # Метод 1: Реестр МСП
        registry_works = True

        for niche, okved_list in OKVED_CODES.items():
            if self._check_limit():
                break

            if not registry_works:
                break

            for okved in okved_list:
                if self._check_limit():
                    break

                self.logger.info(
                    "Searching MSP registry: %s (OKVED %s)", niche, okved
                )

                # Пагинация
                for page in range(1, 6):
                    if self._check_limit():
                        break

                    response = await self._search_registry(okved, page)

                    if not response:
                        # Пробуем один раз ещё
                        if page == 1:
                            self.logger.info(
                                "MSP registry unavailable, trying open data fallback"
                            )
                            registry_works = False
                        break

                    records = response.get("data", response.get("items", []))
                    if not isinstance(records, list) or not records:
                        break

                    for record in records:
                        if self._check_limit():
                            break

                        site = self._parse_record(record, niche)
                        if site and site.url not in seen_urls:
                            seen_urls.add(site.url)
                            all_results.append(site)
                            self._results_count += 1

        # Метод 2: Fallback — открытые данные
        if not all_results:
            self.logger.info("Trying open data fallback...")
            fallback_results = await self._collect_from_open_data()
            for site in fallback_results:
                if site.url not in seen_urls:
                    seen_urls.add(site.url)
                    all_results.append(site)

        return all_results
