"""Заглушка Яндекс.Бизнес коллектора."""
import logging
from typing import List
from collectors.base import BaseCollector, CollectedSite

logger = logging.getLogger("collector.yandex")

class YandexBusinessCollector(BaseCollector):
    SOURCE_NAME = "yandex"

    async def collect(self) -> List[CollectedSite]:
        logger.warning("[yandex] Не реализовано — нужен API-ключ")
        return []
