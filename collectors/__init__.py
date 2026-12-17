"""
collectors/ — Модульная система сбора сайтов из различных источников.

Каждый коллектор наследуется от BaseCollector и возвращает
единый формат List[CollectedSite].
"""

from collectors.base import BaseCollector, CollectedSite, CollectorConfig
from collectors.osm_collector import OSMCollector
from collectors.yandex_business_collector import YandexBusinessCollector
from collectors.doublegis_collector import DoubleGISCollector
from collectors.google_places_collector import GooglePlacesCollector
from collectors.egryul_collector import EGRYULCollector

__all__ = [
    "BaseCollector",
    "CollectedSite",
    "CollectorConfig",
    "OSMCollector",
    "YandexBusinessCollector",
    "DoubleGISCollector",
    "GooglePlacesCollector",
    "EGRYULCollector",
]
