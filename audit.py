#!/usr/bin/env python3
"""
check_site.py — Пассивный аудит сайта на соответствие 152-ФЗ.

Проверяет технические признаки нарушений:
- Отсутствие политики обработки персональных данных
- Заранее проставленные галочки согласия
- Трекеры без cookie-баннера
- Виджеты онлайн-записи, передающие данные третьим лицам

Использует Playwright для рендеринга JS. Все действия — ТОЛЬКО чтение.
"""

import asyncio
import csv
import ipaddress
import logging
import re
import socket
import sys
import tempfile
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, urlunparse

from playwright.async_api import async_playwright, Page, BrowserContext

# ─── Настройки ───────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stderr)],
)
logger = logging.getLogger("check_site")

DEFAULT_TIMEOUT_MS = 30_000
NAVIGATION_TIMEOUT_MS = 45_000
ALLOWED_PORTS = {80, 443}
ALLOWED_SCHEMES = {"http", "https"}

# ─── Безопасность URL ───────────────────────────────────────────────────────


class URLSecurityError(Exception):
    """Исключение при обнаружении небезопасного URL."""
    pass


def _is_private_ip(ip_str: str) -> bool:
    """Проверяет, является ли IP-адрес приватным/локальным."""
    try:
        addr = ipaddress.ip_address(ip_str)
        return not addr.is_global
    except ValueError:
        return True  # Неизвестный формат — блокируем


def _resolve_and_check(hostname: str) -> bool:
    """
    Резолвит хост в IP и проверяет, что ВСЕ адреса — публичные (is_global).
    Возвращает True, если хост безопасен.
    """
    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror:
        logger.warning("DNS resolution failed for %s", hostname)
        return False

    if not infos:
        return False

    for info in infos:
        ip_str = info[4][0]
        if _is_private_ip(ip_str):
            logger.warning(
                "Host %s resolves to non-global IP %s — BLOCKED",
                hostname, ip_str,
            )
            return False

    return True


def _normalize_idn(hostname: str) -> str:
    """Нормализует IDN-домен (кириллический → punycode)."""
    try:
        # Если хост уже в unicode — конвертируем в IDNA
        if any(ord(c) > 127 for c in hostname):
            return hostname.encode("idna").decode("ascii")
    except (UnicodeError, UnicodeDecodeError):
        pass
    return hostname


def is_public(url: str) -> bool:
    """
    Полная проверка URL на публичную доступность.

    Проверяет:
    - Схему (только http/https)
    - Порт (только 80/443)
    - Отсутствие username/password
    - IDN-нормализацию
    - Отсечение localhost и одноуровневых хостов
    - DNS-резолв ВСЕХ адресов в is_global
    """
    try:
        parsed = urlparse(url)
    except Exception:
        return False

    # 1. Схема
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        logger.warning("Blocked scheme: %s", scheme)
        return False

    # 2. Хост
    hostname = parsed.hostname
    if not hostname:
        return False

    hostname = hostname.lower()

    # 3. Блокировка localhost и одноуровневых хостов
    blocked_hosts = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "[::]"}
    if hostname in blocked_hosts:
        logger.warning("Blocked localhost variant: %s", hostname)
        return False

    # Одноуровневые хосты (без точки) — блокируем
    if "." not in hostname:
        logger.warning("Blocked single-level hostname: %s", hostname)
        return False

    # 4. Порт
    port = parsed.port
    if port is not None and port not in ALLOWED_PORTS:
        logger.warning("Blocked non-standard port: %d", port)
        return False

    # 5. Credentials
    if parsed.username or parsed.password:
        logger.warning("Blocked URL with credentials: %s", url)
        return False

    # 6. IDN-нормализация
    hostname = _normalize_idn(hostname)

    # 7. DNS-резолв всех адресов в is_global
    if not _resolve_and_check(hostname):
        return False

    return True


def normalize_url(url: str) -> str:
    """
    Нормализует URL с проверками безопасности.

    Блокирует:
    - Пробелы в URL
    - Нестандартные порты
    - Credentials в URL
    - Не-HTTP схемы
    """
    if not url or not url.strip():
        raise URLSecurityError("Empty URL")
    # Автодобавление схемы, если её нет (OSM отдаёт голые домены)
    if "://" not in url:
        url = "https://" + url

    # Пробелы в URL — потенциальная инъекция
    if " " in url or "\t" in url or "\n" in url or "\r" in url:
        raise URLSecurityError(f"Whitespace in URL: {url!r}")

    try:
        parsed = urlparse(url)
    except Exception as e:
        raise URLSecurityError(f"Cannot parse URL: {e}")

    # Схема
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise URLSecurityError(f"Disallowed scheme: {scheme}")

    # Хост
    hostname = parsed.hostname
    if not hostname:
        raise URLSecurityError("No hostname in URL")

    hostname = hostname.lower()

    # Порт
    port = parsed.port
    if port is not None and port not in ALLOWED_PORTS:
        raise URLSecurityError(f"Non-standard port: {port}")

    # Credentials
    if parsed.username or parsed.password:
        raise URLSecurityError("URL contains credentials")

    # IDN
    hostname = _normalize_idn(hostname)

    # Пересобираем URL
    normalized = urlunparse((
        scheme,
        hostname + (f":{port}" if port else ""),
        parsed.path,
        parsed.params,
        parsed.query,
        parsed.fragment,
    ))

    return normalized


# ─── Результат аудита ────────────────────────────────────────────────────────


@dataclass
class AuditFinding:
    """Одно нарушение/находка."""
    code: str           # Краткий код: NO_PRIVACY_POLICY, PRECHECKED_CONSENT и т.д.
    severity: str       # "high", "medium", "low", "info"
    description: str    # Описание для человека
    evidence: str = ""  # Конкретные данные (CSS-селектор, URL и т.д.)


@dataclass
class AuditResult:
    """Полный результат аудита одного сайта."""
    url: str
    site_name: str
    niche: str
    reachable: bool = False
    final_url: str = ""
    findings: list = field(default_factory=list)
    error: str = ""
    checked_at: str = ""


# ─── Аудит ───────────────────────────────────────────────────────────────────


async def _check_privacy_policy(page: Page) -> list[AuditFinding]:
    """Проверяет наличие ссылки на политику обработки ПДн."""
    findings = []

    # Паттерны для ссылок на политику конфиденциальности
    privacy_patterns = [
        r"политик.*конфиденциальност",
        r"политик.*персональн.*данн",
        r"обработк.*персональн.*данн",
        r"privacy\s*policy",
        r"privacy\s*notice",
        r"data\s*protection",
    ]

    combined_pattern = "|".join(privacy_patterns)

    # Ищем ссылки в футере и на странице
    links = await page.query_selector_all("a[href]")
    found_policy = False

    for link in links:
        try:
            text = await link.inner_text()
            href = await link.get_attribute("href") or ""
            combined_text = f"{text} {href}".lower()
            if re.search(combined_pattern, combined_text, re.IGNORECASE):
                found_policy = True
                break
        except Exception:
            continue

    if not found_policy:
        findings.append(AuditFinding(
            code="NO_PRIVACY_POLICY",
            severity="high",
            description="Не найдена ссылка на политику обработки персональных данных",
        ))

    return findings


async def _check_prechecked_consent(page: Page) -> list[AuditFinding]:
    """Ищет заранее проставленные галочки согласия на обработку ПДн."""
    findings = []

    # Ищем checkbox'ы, связанные с согласием
    checkboxes = await page.query_selector_all(
        'input[type="checkbox"]:checked, input[type="checkbox"][checked]'
    )

    consent_keywords = [
        "соглас", "согласи", "персональн", "обработк",
        "consent", "agree", "privacy", "personal data",
    ]

    for cb in checkboxes:
        try:
            # Проверяем связанный label или родительский элемент
            parent = await cb.evaluate_handle(
                "el => el.closest('label') || el.parentElement"
            )
            parent_text = await parent.evaluate("el => el.textContent || ''")
            parent_text_lower = parent_text.lower()

            if any(kw in parent_text_lower for kw in consent_keywords):
                findings.append(AuditFinding(
                    code="PRECHECKED_CONSENT",
                    severity="high",
                    description="Обнаружена заранее проставленная галочка согласия на обработку ПДн",
                    evidence=f"Текст: {parent_text[:100]}",
                ))
                break
        except Exception:
            continue

    return findings


async def _check_cookie_banner(page: Page) -> list[AuditFinding]:
    """Проверяет наличие cookie-баннера при наличии трекеров."""
    findings = []

    # Проверяем наличие известных трекеров
    tracker_patterns = [
        "google-analytics.com",
        "googletagmanager.com",
        "yandex.ru/metrika",
        "mc.yandex.ru",
        "facebook.net",
        "vk.com/js/api",
    ]

    # Получаем список загруженных скриптов
    scripts = await page.evaluate("""
        () => {
            return Array.from(document.querySelectorAll('script[src]'))
                .map(s => s.src);
        }
    """)

    has_trackers = False
    for script_url in scripts:
        for pattern in tracker_patterns:
            if pattern in script_url:
                has_trackers = True
                break

    if not has_trackers:
        return findings

    # Проверяем наличие cookie-баннера
    cookie_selectors = [
        '[class*="cookie"]',
        '[id*="cookie"]',
        '[class*="consent"]',
        '[id*="consent"]',
        '[class*="gdpr"]',
        '[data-cookie]',
    ]

    has_banner = False
    for selector in cookie_selectors:
        try:
            el = await page.query_selector(selector)
            if el:
                visible = await el.is_visible()
                if visible:
                    has_banner = True
                    break
        except Exception:
            continue

    if has_trackers and not has_banner:
        findings.append(AuditFinding(
            code="TRACKERS_NO_BANNER",
            severity="medium",
            description="Обнаружены трекеры (аналитика), но отсутствует cookie-баннер",
            evidence=f"Скрипты: {[s for s in scripts if any(p in s for p in tracker_patterns)][:3]}",
        ))

    return findings


async def _check_online_booking_widgets(page: Page) -> list[AuditFinding]:
    """Ищет виджеты онлайн-записи, потенциально передающие данные третьим лицам."""
    findings = []

    booking_indicators = [
        "yclients.com",
        "dikidi.ru",
        "onlinebooking.ru",
        "almeida.ru",
        "leadia.ru",
        "moysklad.ru",
        "bitrix24",
        "amoCRM",
    ]

    # Проверяем iframe'ы и скрипты
    frames_and_scripts = await page.evaluate("""
        () => {
            const iframes = Array.from(document.querySelectorAll('iframe'))
                .map(f => f.src);
            const scripts = Array.from(document.querySelectorAll('script[src]'))
                .map(s => s.src);
            return { iframes, scripts };
        }
    """)

    all_urls = frames_and_scripts.get("iframes", []) + frames_and_scripts.get("scripts", [])

    for url in all_urls:
        for indicator in booking_indicators:
            if indicator in url:
                findings.append(AuditFinding(
                    code="THIRD_PARTY_BOOKING",
                    severity="medium",
                    description=f"Виджет онлайн-записи от третьей стороны: {indicator}",
                    evidence=url[:200],
                ))
                break

    return findings


async def audit_site(url: str, site_name: str, niche: str) -> AuditResult:
    """
    Полный аудит одного сайта.

    Все действия — пассивное чтение. Никаких форм, кнопок, кликов.
    """
    from datetime import datetime

    result = AuditResult(
        url=url,
        site_name=site_name,
        niche=niche,
        checked_at=datetime.now().isoformat(),
    )

    # Нормализация URL
    try:
        safe_url = normalize_url(url)
    except URLSecurityError as e:
        result.error = f"URL security error: {e}"
        return result

    if not is_public(safe_url):
        result.error = f"URL is not public: {safe_url}"
        return result

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            ignore_https_errors=True,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1920, "height": 1080},
        )
        page = await context.new_page()

        try:
            # Навигация — только GET
            await page.goto(
                safe_url,
                wait_until="domcontentloaded",
                timeout=NAVIGATION_TIMEOUT_MS,
            )

            # КРИТИЧНО: повторная проверка URL после редиректов
            current_url = page.url
            if not is_public(current_url):
                result.error = f"Redirect to non-public URL: {current_url}"
                return result

            result.reachable = True
            result.final_url = current_url

            # Задержка для полной загрузки JS
            await page.wait_for_timeout(2000)

            # Запускаем все проверки параллельно
            findings_tasks = [
                _check_privacy_policy(page),
                _check_prechecked_consent(page),
                _check_cookie_banner(page),
                _check_online_booking_widgets(page),
            ]

            findings_results = await asyncio.gather(*findings_tasks, return_exceptions=True)

            for res in findings_results:
                if isinstance(res, list):
                    result.findings.extend(res)
                elif isinstance(res, Exception):
                    logger.warning("Check failed: %s", res)

        except Exception as e:
            result.error = str(e)
            logger.error("Audit failed for %s: %s", url, e)

        finally:
            await browser.close()

    return result


# ─── Запись результатов (атомарно) ──────────────────────────────────────────


def write_results_atomic(results: list[AuditResult], output_path: str):
    """Атомарная запись результатов аудита в CSV."""
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = output.with_suffix(".tmp")

    with open(tmp_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow([
            "URL", "Название", "Ниша", "Доступен",
            "Финальный URL", "Найдено нарушений", "Ошибки", "Дата проверки",
        ])
        for r in results:
            writer.writerow([
                r.url, r.site_name, r.niche,
                "Да" if r.reachable else "Нет",
                r.final_url,
                len(r.findings),
                r.error,
                r.checked_at,
            ])

    # Атомарная замена
    tmp_path.replace(output)
    logger.info("Results written to %s", output_path)


# ─── CLI ─────────────────────────────────────────────────────────────────────


async def main():
    """Запуск аудита из CSV-файла с параллельной обработкой."""
    if len(sys.argv) < 2:
        print("Usage: python audit.py <sites.csv> [output.csv]")
        sys.exit(1)

    input_path = sys.argv[1]
    output_path = sys.argv[2] if len(sys.argv) > 2 else "audit_results.csv"

    # Читаем список сайтов (utf-8-sig для совместимости с collect_sites_osm.py)
    sites = []
    with open(input_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f, delimiter=";")
        for row in reader:
            sites.append({
                "url": row.get("Сайт", "").strip(),
                "name": row.get("Название", "").strip(),
                "niche": row.get("Ниша", "").strip(),
            })

    logger.info("Starting audit of %d sites (parallel=5)", len(sites))

    # Семафор ограничивает количество одновременных браузеров
    sem = asyncio.Semaphore(5)

    # Обёртка: берёт семафор, вызывает audit_site, ловит все исключения
    async def audit_with_semaphore(site):
        async with sem:
            try:
                if not site["url"]:
                    return AuditResult(
                        url=site["url"],
                        name=site["name"],
                        niche=site["niche"],
                        available=False,
                        final_url="",
                        findings=[],
                        error="Empty URL",
                        timestamp=datetime.now().isoformat(),
                    )
                return await audit_site(site["url"], site["name"], site["niche"])
            except Exception as e:
                logger.warning("Audit failed for %s: %s", site["url"], e)
                return AuditResult(
                    url=site["url"],
                    name=site["name"],
                    niche=site["niche"],
                    available=False,
                    final_url="",
                    findings=[],
                    error=str(e),
                    timestamp=datetime.now().isoformat(),
                )

    # Создаём задачи для всех сайтов
    tasks = [audit_with_semaphore(site) for site in sites]

    # Запускаем все задачи параллельно, return_exceptions=True чтобы один сбой не ронял всё
    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Обрабатываем результаты: превращаем исключения в AuditResult
    final_results = []
    for site, result in zip(sites, results):
        if isinstance(result, Exception):
            logger.error("Unhandled exception for %s: %s", site["url"], result)
            final_results.append(AuditResult(
                url=site["url"],
                name=site["name"],
                niche=site["niche"],
                available=False,
                final_url="",
                findings=[],
                error=f"Unhandled: {result}",
                timestamp=datetime.now().isoformat(),
            ))
        else:
            final_results.append(result)

    # Фильтруем пустые (если были пропущены)
    final_results = [r for r in final_results if r is not None]

    logger.info("Audit complete: %d sites processed", len(final_results))

    write_results_atomic(final_results, output_path)


if __name__ == "__main__":
    asyncio.run(main())
