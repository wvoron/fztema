# Аудит сайтов на соответствие 152-ФЗ

Система для поиска сайтов малого бизнеса Санкт-Петербурга и проверки их на
технические признаки нарушений Федерального закона №152-ФЗ «О персональных данных».

## Архитектура

```
┌─────────────────────────────────────────────────────────────────┐
│                    collect_sites.py (Оркестратор)                │
│                                                                  │
│  ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌──────────┐ ┌────────┐│
│  │   OSM    │ │  Yandex  │ │   2GIS   │ │  Google  │ │ ЕГРЮЛ  ││
│  │Collector │ │Collector │ │Collector │ │Collector │ │Collector││
│  └────┬─────┘ └────┬─────┘ └────┬─────┘ └────┬─────┘ └───┬────┘│
│       │            │            │            │            │      │
│       └────────────┴────────────┴────────────┴────────────┘      │
│                              │                                    │
│                     Дедупликация + Merge                          │
│                              │                                    │
│                    sites_info.csv                                 │
└─────────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────────┐
│                    check_site.py (Аудитор)                       │
│                                                                  │
│  • Пассивный рендеринг через Playwright                          │
│  • Проверка политики конфиденциальности                          │
│  • Поиск pre-checked consent checkboxes                          │
│  • Обнаружение трекеров без cookie-баннера                       │
│  • Виджеты онлайн-записи (третьи стороны)                        │
│                                                                  │
│  Безопасность:                                                   │
│  • is_public() — проверка схемы, портов, DNS, credentials        │
│  • normalize_url() — блокировка пробелов, нестандартных портов   │
│  • Повторная проверка URL после каждого page.goto()              │
└─────────────────────────────────────────────────────────────────┘
```

## Модульная система коллекторов

Каждый коллектор наследуется от `BaseCollector` и реализует:
- Настраиваемые задержки между запросами (throttling)
- Единый формат данных `CollectedSite`
- Логирование ошибок без падения пайплайна
- Retry с exponential backoff

### Источники

| Источник | Класс | API | Ключ |
|----------|-------|-----|------|
| OpenStreetMap | `OSMCollector` | Overpass API | Нет |
| Яндекс.Бизнес | `YandexBusinessCollector` | HTML парсинг | Нет |
| 2GIS | `DoubleGISCollector` | Catalog API | Опционально |
| Google Places | `GooglePlacesCollector` | Places API | Да |
| Реестр МСП | `EGRYULCollector` | ФНС | Нет |

## Использование

### Шаг 1: Сбор сайтов

```bash
# Все источники
python collect_sites.py

# Конкретные источники
python collect_sites.py --sources osm,yandex,2gis

# С настройками
python collect_sites.py --delay 3.0 --max-per-source 200 --output my_sites.csv

# Параллельный запуск
python collect_sites.py --parallel

# Со статистикой
python collect_sites.py --stats collection_stats.json
```

### Шаг 2: Аудит

```bash
# Аудит всех сайтов из CSV
python check_site.py sites_info.csv audit_results.csv
```

### Формат выходного CSV

```csv
Сайт;Название;Ниша
https://example-stom.ru;Стоматология Улыбка;Стоматология
https://autoservice-spb.ru;АвтоМастер;Автосервис
```

## Безопасность

### Защита от SSRF (Server-Side Request Forgery)

Функция `is_public()` проверяет:
- ✅ Схема: только http/https
- ✅ Порты: только 80/443
- ✅ Отсутствие username/password в URL
- ✅ IDN-нормализация (кириллица → punycode)
- ✅ Блокировка localhost и одноуровневых хостов
- ✅ DNS-резолв ВСЕХ адресов в `is_global`
- ✅ Повторная проверка после каждого редиректа

### Пассивное чтение

- ❌ Не отправляются формы
- ❌ Не кликаются кнопки
- ❌ Не совершаются действия, меняющие состояние
- ✅ Только GET-запросы и чтение DOM

### Атомарная запись

Все файлы пишутся атомарно: сначала в `.tmp`, затем `.replace()`.
Это предотвращает повреждение данных при прерывании.

### Юридическая этика

- Уважение robots.txt для агрессивных источников
- Настраиваемые задержки (не DDoS)
- Не обходятся капчи или paywall
- Используются только открытые данные и API

## Создание нового коллектора

```python
from collectors.base import BaseCollector, CollectedSite, CollectorConfig

class MyCollector(BaseCollector):
    SOURCE_NAME = "my_source"

    def __init__(self, config=None):
        super().__init__(config or CollectorConfig(
            request_delay=2.0,
            max_results=300,
        ))

    async def collect(self) -> list[CollectedSite]:
        results = []

        # Ваш код сбора данных
        # Используйте self._throttle() перед каждым запросом
        # Используйте self._request_with_retry() для HTTP

        return results
```

Затем зарегистрируйте в `collect_sites.py`:

```python
COLLECTOR_REGISTRY["my_source"] = MyCollector
```

## Переменные окружения

| Переменная | Описание |
|-----------|----------|
| `DGIS_API_KEY` | API-ключ 2GIS (опционально) |
| `GOOGLE_PLACES_API_KEY` | API-ключ Google Places |

## Зависимости

```bash
pip install -r requirements.txt
playwright install chromium
```

## Лицензия

Только для образовательных и исследовательских целей.
Соблюдайте robots.txt и условия использования API.
