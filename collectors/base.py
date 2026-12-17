"""
collectors/base.py — Базовый класс для всех коллекторов сайтов.

Определяет:
- CollectedSite: единый формат данных
- CollectorConfig: настраиваемые параметры
- BaseCollector: абстрактный базовый класс с настраиваемыми задержками
"""

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional
from datetime import datetime


@dataclass
class CollectedSite:
    """
    Единый формат данных для всех коллекторов.

    Атрибуты:
        url: URL сайта (без scheme или с — зависит от источника)
        name: Название организации
        niche: Ниша (стоматология, автосервис и т.д.)
        source: Источник данных (osm, yandex, 2gis, ...)
        address: Физический адрес (если есть)
        phone: Телефон (если есть)
        extra: Дополнительные данные (dict)
        collected_at: Время сбора
    """
    url: str
    name: str
    niche: str
    source: str
    address: str = ""
    phone: str = ""
    extra: dict = field(default_factory=dict)
    collected_at: str = field(
        default_factory=lambda: datetime.now().isoformat()
    )

    def to_csv_row(self) -> dict:
        """Конвертирует в формат CSV-строки."""
        return {
            "Сайт": self.url,
            "Название": self.name,
            "Ниша": self.niche,
        }


@dataclass
class CollectorConfig:
    """
    Конфигурация коллектора.

    Атрибуты:
        request_delay: Задержка между запросами в секундах
        max_retries: Максимальное число повторов при ошибке
        timeout: Таймаут HTTP-запроса в секундах
        max_results: Максимальное число результатов
        user_agent: User-Agent для запросов
        respect_robots_txt: Учитывать robots.txt
    """
    request_delay: float = 2.0
    max_retries: int = 3
    timeout: int = 30
    max_results: int = 500
    user_agent: str = (
        "Mozilla/5.0 (compatible; 152FZ-Audit-Bot/1.0; "
        "+https://github.com/audit-152fz)"
    )
    respect_robots_txt: bool = True


class BaseCollector(ABC):
    """
    Абстрактный базовый класс для всех коллекторов.

    Каждый коллектор обязан:
    - Наследоваться от BaseCollector
    - Реализовать метод collect() -> List[CollectedSite]
    - Иметь настраиваемые задержки между запросами
    - Логировать ошибки, НЕ роняя общий пайплайн
    - Возвращать единый формат List[CollectedSite]

    Использование:
        config = CollectorConfig(request_delay=3.0)
        collector = MyCollector(config=config)
        sites = await collector.collect()
    """

    # Имя источника — переопределяется в подклассах
    SOURCE_NAME: str = "base"

    def __init__(self, config: Optional[CollectorConfig] = None):
        self.config = config or CollectorConfig()
        self.logger = logging.getLogger(f"collector.{self.SOURCE_NAME}")
        self._last_request_time: float = 0.0
        self._results_count: int = 0

    async def _throttle(self):
        """
        Обеспечивает настраиваемую задержку между запросами.
        Вызывается перед каждым HTTP-запросом.
        """
        now = time.monotonic()
        elapsed = now - self._last_request_time
        if elapsed < self.config.request_delay:
            wait_time = self.config.request_delay - elapsed
            self.logger.debug(
                "Throttling: waiting %.1fs before next request", wait_time
            )
            await asyncio.sleep(wait_time)
        self._last_request_time = time.monotonic()

    async def _request_with_retry(self, method: str, url: str, **kwargs):
        """
        HTTP-запрос с повторами и throttling.

        Логирует ошибки, но НЕ роняет пайплайн.
        """
        import aiohttp

        last_error = None

        for attempt in range(1, self.config.max_retries + 1):
            await self._throttle()

            try:
                timeout = aiohttp.ClientTimeout(total=self.config.timeout)
                headers = {
                    "User-Agent": self.config.user_agent,
                    "Accept": "application/json, text/html, */*",
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
                }

                async with aiohttp.ClientSession(
                    timeout=timeout,
                    headers=headers,
                ) as session:
                    async with session.request(method, url, **kwargs) as resp:
                        resp.raise_for_status()
                        return await resp.json(content_type=None)

            except asyncio.TimeoutError:
                last_error = f"Timeout on attempt {attempt}"
                self.logger.warning(
                    "[%s] Timeout on attempt %d/%d for %s",
                    self.SOURCE_NAME, attempt, self.config.max_retries, url,
                )
            except Exception as e:
                last_error = str(e)
                self.logger.warning(
                    "[%s] Error on attempt %d/%d for %s: %s",
                    self.SOURCE_NAME, attempt, self.config.max_retries, url, e,
                )

            if attempt < self.config.max_retries:
                backoff = 2 ** attempt
                self.logger.debug("Backing off %ds before retry", backoff)
                await asyncio.sleep(backoff)

        self.logger.error(
            "[%s] All %d attempts failed for %s: %s",
            self.SOURCE_NAME, self.config.max_retries, url, last_error,
        )
        return None

    def _check_limit(self) -> bool:
        """Проверяет, не превышен ли лимит результатов."""
        if self._results_count >= self.config.max_results:
            self.logger.info(
                "[%s] Reached max_results limit (%d)",
                self.SOURCE_NAME, self.config.max_results,
            )
            return True
        return False

    @abstractmethod
    async def collect(self) -> List[CollectedSite]:
        """
        Основной метод сбора данных.

        Возвращает: List[CollectedSite]
        При ошибках — логирует и возвращает то, что удалось собрать.
        НИКОГДА не должен поднимать исключение наружу.
        """
        ...

    async def safe_collect(self) -> List[CollectedSite]:
        """
        Безопасная обёртка над collect().
        Ловит все исключения, логирует, возвращает пустой список при крахе.
        """
        self.logger.info(
            "[%s] Starting collection (delay=%.1fs, max=%d)",
            self.SOURCE_NAME,
            self.config.request_delay,
            self.config.max_results,
        )

        try:
            results = await self.collect()
            self.logger.info(
                "[%s] Collection complete: %d sites found",
                self.SOURCE_NAME, len(results),
            )
            return results
        except Exception as e:
            self.logger.error(
                "[%s] Collection FAILED: %s", self.SOURCE_NAME, e,
                exc_info=True,
            )
            return []

    def __repr__(self):
        return (
            f"<{self.__class__.__name__} "
            f"source={self.SOURCE_NAME} "
            f"delay={self.config.request_delay}s>"
        )
