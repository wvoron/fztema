#!/usr/bin/env python3
"""
collect_sites.py — Оркестратор сбора сайтов из 5 различных источников.

Запускает модульные коллекторы, объединяет результаты, дедуплицирует
и сохраняет в единый CSV-файл формата: Сайт; Название; Ниша

Источники:
1. OSM (Overpass API) — OpenStreetMap
2. Yandex Business — Яндекс.Бизнес/Карты
3. 2GIS — Каталог 2GIS
4. Google Places — Google Places API
5. EGRYUL/MSP — Реестр МСП ФНС

Использование:
    python collect_sites.py [output.csv]
    python collect_sites.py --sources osm,yandex --max-per-source 100
    python collect_sites.py --delay 3.0 --output sites_info.csv

Все записи в файл производятся АТОМАРНО (.tmp + replace).
"""

import argparse
import asyncio
import csv
import logging
import sys
import tempfile
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Set

from collectors import (
    BaseCollector,
    CollectedSite,
    CollectorConfig,
    OSMCollector,
    YandexBusinessCollector,
    DoubleGISCollector,
    GooglePlacesCollector,
    EGRYULCollector,
)

# ─── Настройки ───────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("orchestrator")

# Реестр всех доступных коллекторов
COLLECTOR_REGISTRY: Dict[str, type] = {
    "osm": OSMCollector,
    "yandex": YandexBusinessCollector,
    "2gis": DoubleGISCollector,
    "google": GooglePlacesCollector,
    "egryul": EGRYULCollector,
}


# ─── Оркестратор ─────────────────────────────────────────────────────────────


class SiteCollectorOrchestrator:
    """
    Оркестратор: запускает коллекторы, объединяет и дедуплицирует результаты.

    Особенности:
    - Параллельный или последовательный запуск коллекторов
    - Дедупликация по URL (нормализованному)
    - Приоритизация источников (OSM > Yandex > 2GIS > Google > ЕГРЮЛ)
    - Атомарная запись результата
    - Детальная статистика по каждому источнику
    """

    def __init__(
        self,
        sources: List[str] = None,
        config: CollectorConfig = None,
        parallel: bool = False,
    ):
        self.config = config or CollectorConfig()
        self.parallel = parallel
        self.sources = sources or list(COLLECTOR_REGISTRY.keys())

        # Валидация источников
        for src in self.sources:
            if src not in COLLECTOR_REGISTRY:
                raise ValueError(
                    f"Unknown source: {src}. "
                    f"Available: {list(COLLECTOR_REGISTRY.keys())}"
                )

        self._stats: Dict[str, dict] = {}

    def _create_collector(self, source_name: str) -> BaseCollector:
        """Создаёт экземпляр коллектора по имени."""
        collector_class = COLLECTOR_REGISTRY[source_name]
        return collector_class(config=self.config)

    def _normalize_url_for_dedup(self, url: str) -> str:
        """
        Нормализует URL для дедупликации.

        Убирает:
        - www. prefix
        - trailing slash
        - приводит к нижнему регистру
        - убирает http/https (для сравнения)
        """
        normalized = url.lower().strip()
        normalized = normalized.replace("www.", "")
        normalized = normalized.rstrip("/")
        # Убираем схему для сравнения
        for scheme in ["https://", "http://"]:
            if normalized.startswith(scheme):
                normalized = normalized[len(scheme):]
                break
        return normalized

    async def _run_single(self, source_name: str) -> List[CollectedSite]:
        """Запускает один коллектор и собирает статистику."""
        collector = self._create_collector(source_name)

        start_time = datetime.now()
        results = await collector.safe_collect()
        end_time = datetime.now()

        self._stats[source_name] = {
            "count": len(results),
            "duration": (end_time - start_time).total_seconds(),
            "status": "ok" if results else "empty_or_failed",
        }

        return results

    async def run(self) -> List[CollectedSite]:
        """
        Запускает все коллекторы и объединяет результаты.

        Возвращает дедуплицированный список CollectedSite.
        """
        logger.info(
            "Starting orchestrator with sources: %s (parallel=%s)",
            self.sources, self.parallel,
        )

        all_results: List[CollectedSite] = []

        if self.parallel:
            # Параллельный запуск
            tasks = [self._run_single(src) for src in self.sources]
            results_per_source = await asyncio.gather(*tasks, return_exceptions=True)

            for source_name, result in zip(self.sources, results_per_source):
                if isinstance(result, Exception):
                    logger.error(
                        "Collector '%s' raised exception: %s",
                        source_name, result,
                    )
                    self._stats[source_name] = {
                        "count": 0,
                        "duration": 0,
                        "status": f"error: {result}",
                    }
                elif isinstance(result, list):
                    all_results.extend(result)
        else:
            # Последовательный запуск
            for source_name in self.sources:
                try:
                    results = await self._run_single(source_name)
                    all_results.extend(results)
                except Exception as e:
                    logger.error(
                        "Collector '%s' failed: %s", source_name, e,
                        exc_info=True,
                    )
                    self._stats[source_name] = {
                        "count": 0,
                        "duration": 0,
                        "status": f"error: {e}",
                    }

        # Дедупликация
        deduplicated = self._deduplicate(all_results)

        logger.info(
            "Orchestrator complete: %d total -> %d after dedup",
            len(all_results), len(deduplicated),
        )

        return deduplicated

    def _deduplicate(self, sites: List[CollectedSite]) -> List[CollectedSite]:
        """
        Дедуплицирует список сайтов по URL.

        При совпадении URL — сохраняет запись от более приоритетного источника.
        Приоритет: osm > yandex > 2gis > google > egryul
        """
        priority_order = {"osm": 0, "yandex": 1, "2gis": 2, "google": 3, "egryul": 4}

        seen: Dict[str, CollectedSite] = {}

        for site in sites:
            key = self._normalize_url_for_dedup(site.url)

            if key not in seen:
                seen[key] = site
            else:
                # Заменяем если новый источник приоритетнее
                existing_priority = priority_order.get(seen[key].source, 99)
                new_priority = priority_order.get(site.source, 99)

                if new_priority < existing_priority:
                    # Сохраняем URL от нового, но дополняем данные
                    merged = CollectedSite(
                        url=site.url,
                        name=site.name or seen[key].name,
                        niche=site.niche or seen[key].niche,
                        source=site.source,
                        address=site.address or seen[key].address,
                        phone=site.phone or seen[key].phone,
                        extra={**seen[key].extra, **site.extra},
                    )
                    seen[key] = merged

        return list(seen.values())

    def get_stats(self) -> Dict[str, dict]:
        """Возвращает статистику по каждому коллектору."""
        return self._stats


# ─── Атомарная запись CSV ────────────────────────────────────────────────────


def write_csv_atomic(sites: List[CollectedSite], output_path: str):
    """
    Атомарная запись результатов в CSV.

    Сначала пишет в .tmp файл, затем атомарно заменяет целевой.
    """
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = output.with_suffix(".tmp")

    with open(tmp_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(["Сайт", "Название", "Ниша"])

        for site in sites:
            writer.writerow([site.url, site.name, site.niche])

    # Атомарная замена
    tmp_path.replace(output)
    logger.info("Results written atomically to %s (%d sites)", output_path, len(sites))


def write_stats_atomic(stats: Dict[str, dict], output_path: str):
    """Атомарная запись статистики в JSON."""
    import json

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = output.with_suffix(".tmp")

    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, ensure_ascii=False, indent=2)

    tmp_path.replace(output)
    logger.info("Stats written to %s", output_path)


# ─── CLI ─────────────────────────────────────────────────────────────────────


def parse_args():
    """Парсит аргументы командной строки."""
    parser = argparse.ArgumentParser(
        description="Оркестратор сбора сайтов для аудита 152-ФЗ",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры:
  python collect_sites.py
  python collect_sites.py --output my_sites.csv
  python collect_sites.py --sources osm,yandex,2gis
  python collect_sites.py --delay 3.0 --max-per-source 200
  python collect_sites.py --parallel
        """,
    )

    parser.add_argument(
        "--output", "-o",
        default="sites_info.csv",
        help="Путь к выходному CSV-файлу (default: sites_info.csv)",
    )

    parser.add_argument(
        "--sources", "-s",
        default=None,
        help="Список источников через запятую (default: все). "
             f"Доступные: {', '.join(COLLECTOR_REGISTRY.keys())}",
    )

    parser.add_argument(
        "--delay", "-d",
        type=float,
        default=2.0,
        help="Задержка между запросами в секундах (default: 2.0)",
    )

    parser.add_argument(
        "--max-per-source", "-m",
        type=int,
        default=500,
        help="Максимум результатов на один источник (default: 500)",
    )

    parser.add_argument(
        "--parallel", "-p",
        action="store_true",
        help="Запускать коллекторы параллельно",
    )

    parser.add_argument(
        "--stats",
        default=None,
        help="Путь к файлу статистики (JSON). Если не задан — не сохраняется.",
    )

    parser.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="Таймаут HTTP-запроса в секундах (default: 30)",
    )

    return parser.parse_args()


async def main():
    """Главная функция."""
    args = parse_args()

    # Парсим источники
    if args.sources:
        sources = [s.strip() for s in args.sources.split(",")]
    else:
        sources = list(COLLECTOR_REGISTRY.keys())

    # Конфигурация
    config = CollectorConfig(
        request_delay=args.delay,
        max_results=args.max_per_source,
        timeout=args.timeout,
    )

    # Создаём оркестратор
    orchestrator = SiteCollectorOrchestrator(
        sources=sources,
        config=config,
        parallel=args.parallel,
    )

    # Запуск
    start_time = datetime.now()
    sites = await orchestrator.run()
    elapsed = (datetime.now() - start_time).total_seconds()

    # Запись результатов
    if sites:
        write_csv_atomic(sites, args.output)
    else:
        logger.warning("No sites collected. Empty CSV not written.")

    # Статистика
    stats = orchestrator.get_stats()
    stats["_meta"] = {
        "total_sites": len(sites),
        "elapsed_seconds": round(elapsed, 1),
        "sources_used": sources,
        "timestamp": datetime.now().isoformat(),
    }

    if args.stats:
        write_stats_atomic(stats, args.stats)

    # Выводим итоговую статистику
    logger.info("=" * 60)
    logger.info("COLLECTION SUMMARY")
    logger.info("=" * 60)
    for source, stat in stats.items():
        if source == "_meta":
            continue
        logger.info(
            "  %-15s: %4d sites (%.1fs) [%s]",
            source, stat["count"], stat["duration"], stat["status"],
        )
    logger.info("-" * 60)
    logger.info("  TOTAL: %d unique sites in %.1fs", len(sites), elapsed)
    logger.info("=" * 60)


if __name__ == "__main__":
    asyncio.run(main())
