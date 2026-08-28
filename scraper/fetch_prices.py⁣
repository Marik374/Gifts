"""
Раз в час запускается через GitHub Actions.
1. Логинится в Thermos Market API (агрегатор Tonnel + Portals + MRKT) и
   получает JWT по постоянному API-токену.
2. Тянет каталог подарков/скинов с лучшей (минимальной) ценой среди всех
   маркетов, которые агрегирует Thermos.
3. Берёт курс TON/USDT.
4. Пишет всё в лист "Catalog" гугл-таблицы (служебный лист, каталог+цены).
Веб-апп (Apps Script) читает этот лист и ничего сам не парсит.

Важно: точная схема каталожного эндпоинта Thermos не описана в публичной
документации (только в Swagger UI, который открывается уже под вашим JWT).
Поэтому скрипт по очереди пробует несколько вероятных путей и печатает
понятную ошибку, если ни один не подошёл — см. README, раздел
"Если каталог не находится".
"""

import os
import sys
import json
from datetime import datetime, timezone

import requests
import gspread
from google.oauth2.service_account import Credentials

THERMOS_API_TOKEN = os.environ["THERMOS_API_TOKEN"]
SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_CREDS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]

THERMOS_BASE = "https://backend.thermos.gifts/api/v1"

CATALOG_SHEET_NAME = "Catalog"
CONFIG_SHEET_NAME = "Config"

# Вероятные пути каталога, пробуем по очереди (см. докстринг выше).
# Если ни один не сработает — открой https://backend.thermos.gifts/swagger-ui
# под своим JWT, найди правильный GET-эндпоинт каталога и впиши его сюда
# первым в списке.
CATALOG_ENDPOINT_CANDIDATES = [
    "/gifts/catalog",
    "/gifts/market",
    "/catalog",
    "/gifts",
]


# слаг для иконки: превью с CDN Fragment (там лежат официальные картинки NFT-подарков телеграма)
def icon_url_for(gift_name: str) -> str:
    slug = gift_name.lower().replace(" ", "").replace("'", "").replace("-", "")
    return f"https://nft.fragment.com/gift/{slug}.medium.jpg"


def fetch_ton_usdt_rate() -> float:
    # CoinGecko, публичный запрос, без ключа
    url = "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd"
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    return float(r.json()["the-open-network"]["usd"])


def thermos_login() -> str:
    """Обменивает постоянный API_TOKEN на JWT (валиден 24ч, каждый запуск получаем новый)."""
    url = f"{THERMOS_BASE}/auth/api-token"
    # По документации Thermos API токен передаётся именно как query-параметр
    # (POST .../auth/api-token?api_token=...) — это официальная схема,
    # а не что-то, что можно поменять на body без поломки авторизации.
    r = requests.post(url, params={"api_token": THERMOS_API_TOKEN}, timeout=15)
    r.raise_for_status()
    data = r.json()
    token = data.get("token")
    if not token:
        raise RuntimeError(f"Thermos auth: в ответе нет token: {data}")
    return token


def _extract_items(payload):
    """Каталог может прийти как список, либо как {"items": [...]}/{"data": [...]}/{"gifts": [...]}."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("items", "data", "gifts", "results", "catalog"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return None


def _first(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] is not None:
            return d[k]
    return default


def _nanoton_to_ton(value):
    """Цены у Thermos, как и у Tonnel/Portals, обычно в nanotons (1 TON = 1e9).

    Порог 1_000_000 — эвристика: минимальная цена продажи на Tonnel/Portals
    задокументирована как 0.5-2 TON (т.е. >= 5e8 nanoton), так что реальные
    nanoton-значения всегда далеко выше порога, а реальные "уже-в-TON"
    значения (даже дорогие лоты) обычно далеко ниже него. Тем не менее это
    угадывание масштаба, а не проверка по схеме ответа — при первой
    возможности стоит свериться со Swagger UI, какое поле/формат отдаёт
    Thermos на самом деле, и убрать эту эвристику.
    """
    v = float(value)
    return v / 1_000_000_000 if v > 1_000_000 else v


def _sanity_check_price_ton(price_ton, gift_name):
    """Подстраховка от того, что _nanoton_to_ton угадала масштаб неверно:
    если после конвертации цена получилась абсурдной, лучше выкинуть эту
    позицию и продолжить с остальными, чем молча записать в таблицу
    "1234567 TON" за подарок."""
    if price_ton <= 0 or price_ton > 1_000_000:
        print(f"  пропускаю {gift_name!r}: подозрительная цена после конвертации ({price_ton} TON)")
        return False
    return True


def fetch_catalog_rows(jwt_token: str):
    headers = {"Authorization": f"Bearer {jwt_token}"}
    last_error = None

    for path in CATALOG_ENDPOINT_CANDIDATES:
        url = f"{THERMOS_BASE}{path}"
        try:
            r = requests.get(url, headers=headers, timeout=20)
        except requests.RequestException as e:
            last_error = f"{url} -> сетевая ошибка: {e}"
            continue

        if r.status_code == 404:
            last_error = f"{url} -> 404 Not Found"
            continue
        if not r.ok:
            last_error = f"{url} -> HTTP {r.status_code}: {r.text[:300]}"
            continue

        try:
            payload = r.json()
        except ValueError:
            last_error = f"{url} -> ответ не JSON"
            continue

        items = _extract_items(payload)
        if items is None:
            last_error = f"{url} -> нет списка подарков в ответе: {str(payload)[:300]}"
            continue
        if len(items) == 0:
            # структура ответа распознана (это тот самый путь), но лотов
            # сейчас просто нет ни на одном маркете — это не повод перебирать
            # остальные кандидаты и не ошибка; отдаём пустой список как есть
            print(f"Путь {url} рабочий, но каталог сейчас пуст (0 лотов)")
            return []

        rows = []
        best_by_key = {}  # (gift_name, model) -> лучшая (минимальная) цена среди всех маркетов
        for it in items:
            gift_name = _first(it, "gift_name", "collection", "name", "collection_name")
            # схема каталога не задокументирована — на случай, если поле
            # придёт не строкой (например вложенный объект атрибута),
            # пропускаем позицию вместо падения всего скрипта с AttributeError
            if not isinstance(gift_name, str) or not gift_name.strip():
                continue
            model_field = _first(it, "model", "attribute", "skin", default="")
            if model_field is not None and not isinstance(model_field, str):
                continue
            model_raw = (model_field or "").strip()
            # каноничная капитализация (как и для gift_name), чтобы написание
            # модели не "прыгало" между запусками в зависимости от того, у
            # какого маркета в этот раз оказалась минимальная цена
            model = model_raw.title() if model_raw else ""
            price_raw = _first(it, "floor_price", "price", "min_price", "floorPrice")
            if price_raw is None:
                continue
            try:
                if float(price_raw) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            price_ton = _nanoton_to_ton(price_raw)
            if not _sanity_check_price_ton(price_ton, gift_name):
                continue
            market = _first(it, "market_source", "market", "source", default="")

            # ключ для дедупликации регистронезависимый (Thermos может
            # вернуть один и тот же скин с разным написанием у разных
            # маркетов); отображаемые gift_name и model приводим к одной и
            # той же капитализации, чтобы написание не менялось от запуска
            # к запуску в зависимости от того, у какого маркета в этот раз
            # оказалась минимальная цена
            dedup_key = (str(gift_name).title(), model.lower())
            prev = best_by_key.get(dedup_key)
            if prev is None or price_ton < prev["floor_ton"]:
                best_by_key[dedup_key] = {
                    "gift_name": str(gift_name).title(),
                    "model": model,
                    "floor_ton": price_ton,
                    "market_source": market,
                    "icon_url": icon_url_for(str(gift_name)),
                }

        rows = list(best_by_key.values())
        if rows:
            print(f"Каталог получен через {url} ({len(rows)} позиций)")
            return rows
        last_error = f"{url} -> список пришёл пустым после разбора"

    raise RuntimeError(
        "Не удалось получить каталог ни по одному из известных путей. "
        f"Последняя ошибка: {last_error}\n"
        "Открой https://backend.thermos.gifts/swagger-ui, найди правильный "
        "GET-эндпоинт каталога и добавь его первым в CATALOG_ENDPOINT_CANDIDATES."
    )


def get_client():
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    creds_dict = json.loads(GOOGLE_CREDS_JSON)
    creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    return gspread.authorize(creds)


def get_or_create_ws(sh, title, rows=1000, cols=10):
    try:
        return sh.worksheet(title)
    except gspread.WorksheetNotFound:
        return sh.add_worksheet(title=title, rows=rows, cols=cols)


def main():
    print("Тянем курс TON/USDT...")
    rate = fetch_ton_usdt_rate()
    print(f"Курс: 1 TON = {rate} USDT")

    print("Логинимся в Thermos...")
    jwt_token = thermos_login()

    print("Тянем каталог и лучшие цены с Thermos (по всем маркетам)...")
    rows = fetch_catalog_rows(jwt_token)
    print(f"Получено строк: {len(rows)}")
    if not rows:
        # это легитимное состояние (см. fetch_catalog_rows: путь верный,
        # просто лотов сейчас нет), а не ошибка авторизации/схемы — поэтому
        # выходим успешно, но лист не трогаем, чтобы не стереть последние
        # известные цены нулями
        print("Каталог пуст — оставляем в таблице последние известные цены, не перезаписываем.")
        sys.exit(0)

    gc = get_client()
    sh = gc.open_by_key(SHEET_ID)

    catalog_ws = get_or_create_ws(sh, CATALOG_SHEET_NAME)
    header = ["gift_name", "model", "floor_ton", "floor_usdt", "market_source", "icon_url"]
    values = [header]
    for r in rows:
        values.append([
            r["gift_name"],
            r["model"],
            r["floor_ton"],
            round(r["floor_ton"] * rate, 4),
            r["market_source"],
            r["icon_url"],
        ])
    catalog_ws.clear()
    # ВАЖНО: в gspread 6.x аргументы update() поменялись местами
    # (values теперь первый, range_name — второй), поэтому передаём
    # именованными аргументами, чтобы не зависеть от версии.
    catalog_ws.update(range_name="A1", values=values, value_input_option="RAW")

    config_ws = get_or_create_ws(sh, CONFIG_SHEET_NAME, rows=10, cols=2)
    now = datetime.now(timezone.utc).isoformat()
    config_ws.clear()
    config_ws.update(range_name="A1", values=[
        ["key", "value"],
        ["ton_usdt_rate", rate],
        ["updated_at", now],
    ], value_input_option="RAW")

    print("Готово. Таблица обновлена:", now)


if __name__ == "__main__":
    main()
