"""
Раз в час запускается через GitHub Actions.
1. GET https://proxy.thermos.gifts/api/v1/collections
   — получает список всех подарков (названия).
2. Для каждого подарка отдельным запросом
   GET https://proxy.thermos.gifts/api/v1/collections/{collection_name}
   — получает список всех его моделей (скинов) с floor-ценой по каждой.
3. Берёт курс TON/USDT.
4. Пишет всё в лист "Catalog" гугл-таблицы: одна строка = один скин
   конкретного подарка с его floor-ценой.
Авторизация не требуется — публичный Thermos Proxy API.
"""

import os
import json
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests
import gspread
from google.oauth2.service_account import Credentials

SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_CREDS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]

BASE = "https://proxy.thermos.gifts/api/v1/collections"
HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (compatible; ThermosPriceFetcher/1.0)",
}

# сколько раз пробовать запрос к /collections/{name} прежде чем сдаться
GIFT_FETCH_RETRIES = 3
GIFT_FETCH_RETRY_DELAY = 1.5  # сек, между попытками

CATALOG_SHEET_NAME = "Catalog"
CONFIG_SHEET_NAME = "Config"


def fetch_ton_usdt_rate() -> float:
    url = "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=usd"
    try:
        r = requests.get(url, timeout=15)
        r.raise_for_status()
        return float(r.json()["the-open-network"]["usd"])
    except (requests.RequestException, KeyError, ValueError, TypeError) as e:
        raise RuntimeError(f"Не удалось получить курс TON/USDT: {e}") from e


def fetch_gift_names():
    try:
        r = requests.get(BASE, headers=HEADERS, timeout=20)
        r.raise_for_status()
        payload = r.json()
    except requests.RequestException as e:
        raise RuntimeError(f"Не удалось получить список подарков: {e}") from e
    except ValueError as e:
        raise RuntimeError(f"Список подарков пришёл не в JSON: {e}") from e

    if not isinstance(payload, (list, dict)):
        raise RuntimeError(f"Список подарков пришёл в неожиданном формате: {type(payload).__name__}")

    items = payload if isinstance(payload, list) else (payload.get("items") or payload.get("data") or [])
    names = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = it.get("name")
        if isinstance(name, str) and name.strip():
            names.append(name.strip())
    # убираем дубликаты названий (API иногда отдаёт один и тот же подарок
    # дважды), сохраняя исходный порядок
    seen = set()
    unique_names = []
    for n in names:
        if n not in seen:
            seen.add(n)
            unique_names.append(n)
    return unique_names


def safe_count(stats: dict):
    """Возвращает count как int, либо '' если отсутствует/некорректен —
    сознательно допускаем разные типы в колонке (число или пустая строка),
    чтобы отсутствие count было явно видно, а не превращалось в 0 или NaN."""
    v = (stats or {}).get("count")
    try:
        return int(v)
    except (TypeError, ValueError):
        return ""


def nanoton_to_ton(raw):
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v < 0:
        return None
    return v / 1_000_000_000


class GiftFetchFailed(Exception):
    """Не удалось получить данные по подарку после всех попыток."""


def fetch_models_for_gift(gift_name: str):
    """Возвращает список строк [{gift_name, model, floor_ton, count, icon_url}]
    для одного подарка, включая floor всего подарка целиком (модель="").

    Бросает GiftFetchFailed, если после нескольких попыток так и не удалось
    получить и распарсить ответ — это транзиентный сбой, а не "у подарка
    нет моделей", и вызывающий код должен отличать эти два случая, чтобы
    не затирать в таблице последние известные цены."""
    url = f"{BASE}/{quote(gift_name, safe='')}"
    payload = None
    last_err = None
    for attempt in range(1, GIFT_FETCH_RETRIES + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
        except requests.RequestException as e:
            last_err = f"сетевая ошибка ({e})"
            r = None
        if r is not None:
            if not r.ok:
                last_err = f"HTTP {r.status_code}"
            else:
                try:
                    payload = r.json()
                    last_err = None
                    break
                except ValueError:
                    last_err = "ответ не JSON"
        if attempt < GIFT_FETCH_RETRIES:
            time.sleep(GIFT_FETCH_RETRY_DELAY)

    if last_err is not None:
        print(f"  {gift_name}: {last_err} после {GIFT_FETCH_RETRIES} попыток, пропускаю")
        raise GiftFetchFailed(f"{gift_name}: {last_err}")

    if not isinstance(payload, dict):
        print(f"  {gift_name}: неожиданный формат ответа, пропускаю")
        raise GiftFetchFailed(f"{gift_name}: неожиданный формат ответа")

    rows = []
    try:
        collection = payload.get("collection") or {}
        if not isinstance(collection, dict):
            collection = {}
        floor_ton = nanoton_to_ton((collection.get("stats") or {}).get("floor"))
        if floor_ton is not None:
            rows.append({
                "gift_name": gift_name,
                "model": "",  # пусто = floor всего подарка целиком
                "floor_ton": floor_ton,
                "count": safe_count(collection.get("stats")),
                "icon_url": collection.get("image_url", ""),
            })

        attributes = payload.get("attributes") or {}
        if not isinstance(attributes, dict):
            attributes = {}
        models = attributes.get("models") or []
        if not isinstance(models, list):
            models = []
        seen_models = set()
        for m in models:
            if not isinstance(m, dict):
                continue
            model_name = m.get("name")
            if not isinstance(model_name, str) or not model_name.strip():
                continue
            model_name = model_name.strip()
            if model_name in seen_models:
                # API иногда отдаёт одну и ту же модель дважды — пропускаем дубль
                continue
            m_floor_ton = nanoton_to_ton((m.get("stats") or {}).get("floor"))
            if m_floor_ton is None:
                continue
            seen_models.add(model_name)
            rows.append({
                "gift_name": gift_name,
                "model": model_name,
                "floor_ton": m_floor_ton,
                "count": safe_count(m.get("stats")),
                "icon_url": m.get("image_url", ""),
            })
    except (AttributeError, TypeError, KeyError) as e:
        print(f"  {gift_name}: неожиданная структура ответа ({e}), пропускаю")
        raise GiftFetchFailed(f"{gift_name}: неожиданная структура ответа ({e})") from e

    return rows


def fetch_catalog_rows():
    """Возвращает (all_rows, failed_gift_names).

    failed_gift_names — подарки, по которым не удалось получить данные
    даже после ретраев. Это не значит "у подарка нет моделей" — это значит
    "не знаем", и вызывающий код не должен затирать по ним старые цены."""
    gift_names = fetch_gift_names()
    print(f"Найдено подарков: {len(gift_names)}")
    all_rows = []
    failed_gift_names = []
    for i, name in enumerate(gift_names, 1):
        try:
            rows = fetch_models_for_gift(name)
        except GiftFetchFailed:
            failed_gift_names.append(name)
            continue
        all_rows.extend(rows)
        print(f"  [{i}/{len(gift_names)}] {name}: {len(rows)} позиций")
        time.sleep(0.2)  # не долбим API слишком часто
    if failed_gift_names:
        print(f"Не удалось получить {len(failed_gift_names)} подарков: {', '.join(failed_gift_names)}")
    return all_rows, failed_gift_names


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


def carry_over_stale_rows(catalog_ws, header, failed_gift_names):
    """Для подарков, которые не удалось получить в этом запуске, берёт их
    последние строки из текущего листа — чтобы транзиентный сбой по паре
    подарков не стирал их цены при перезаписи диапазона. Возвращает список
    строк (в формате values, той же ширины что и header)."""
    if not failed_gift_names:
        return []

    try:
        existing = catalog_ws.get_all_values()
    except Exception as e:
        print(f"  Не смог прочитать текущий лист для carry-over старых цен ({e}), "
              f"эти подарки будут пропущены в этом запуске: {', '.join(failed_gift_names)}")
        return []

    if not existing:
        return []

    old_header, old_data = existing[0], existing[1:]
    try:
        gift_col = old_header.index("gift_name")
    except ValueError:
        return []

    # какие колонки нужно вернуть из текста обратно в числа, чтобы не
    # получить в одной колонке смесь чисел (свежие строки) и текста
    # (подмешанные) — gspread.get_all_values() отдаёт всё строками
    float_cols = {"floor_ton", "floor_usdt"}
    int_cols = {"count"}
    col_kind = {}
    for idx, col_name in enumerate(header):
        if col_name in float_cols:
            col_kind[idx] = "float"
        elif col_name in int_cols:
            col_kind[idx] = "int"

    def coerce(idx, value):
        kind = col_kind.get(idx)
        if kind is None or value == "":
            return value
        try:
            return float(value) if kind == "float" else int(value)
        except (TypeError, ValueError):
            return value

    failed_set = set(failed_gift_names)
    carried = []
    for row in old_data:
        if len(row) > gift_col and row[gift_col] in failed_set:
            # приводим к текущей ширине header, чтобы формат строки совпадал
            padded = row + [""] * (len(header) - len(row))
            padded = padded[: len(header)]
            padded = [coerce(i, v) for i, v in enumerate(padded)]
            carried.append(padded)

    if carried:
        print(f"  Подмешиваю {len(carried)} старых строк по {len(failed_set)} "
              f"недоступным подаркам, чтобы не потерять последние цены.")
    return carried


def main():
    print("Тянем курс TON/USDT...")
    rate = fetch_ton_usdt_rate()
    print(f"Курс: 1 TON = {rate} USDT")

    print("Тянем каталог и floor-цены по моделям с Thermos Proxy...")
    rows, failed_gift_names = fetch_catalog_rows()
    print(f"Всего строк: {len(rows)}")
    if not rows and not failed_gift_names:
        print("Каталог пуст — оставляем последние известные цены.")
        return
    if not rows and failed_gift_names:
        print("Не удалось получить ни одного подарка — оставляем последние известные цены.")
        return

    gc = get_client()
    sh = gc.open_by_key(SHEET_ID)

    catalog_ws = get_or_create_ws(sh, CATALOG_SHEET_NAME)
    header = ["gift_name", "model", "floor_ton", "floor_usdt", "count", "icon_url"]
    values = [header]
    for r in rows:
        values.append([
            r["gift_name"],
            r["model"],
            r["floor_ton"],
            round(r["floor_ton"] * rate, 4),
            r["count"],
            r["icon_url"],
        ])
    # для подарков, которые не удалось получить в этом запуске, подмешиваем
    # их последние известные строки, а не стираем при перезаписи диапазона
    values.extend(carry_over_stale_rows(catalog_ws, header, failed_gift_names))
    needed_rows = len(values) + 10
    needed_cols = len(header)
    if catalog_ws.row_count < needed_rows or catalog_ws.col_count < needed_cols:
        catalog_ws.resize(rows=needed_rows, cols=max(needed_cols, catalog_ws.col_count))
    # Пишем новые данные ДО очистки: если что-то упадёт по пути
    # (сеть/лимиты Google Sheets), в таблице останутся старые цены,
    # а не пустой лист.
    catalog_ws.update(range_name="A1", values=values, value_input_option="RAW")
    stale_from_row = len(values) + 1
    if stale_from_row <= catalog_ws.row_count:
        stale_range = f"A{stale_from_row}:{gspread.utils.rowcol_to_a1(catalog_ws.row_count, catalog_ws.col_count)}"
        catalog_ws.batch_clear([stale_range])

    config_ws = get_or_create_ws(sh, CONFIG_SHEET_NAME, rows=10, cols=2)
    now = datetime.now(timezone.utc).isoformat()
    config_values = [
        ["key", "value"],
        ["ton_usdt_rate", rate],
        ["updated_at", now],
    ]
    config_ws.update(range_name="A1", values=config_values, value_input_option="RAW")
    config_stale_from_row = len(config_values) + 1
    if config_stale_from_row <= config_ws.row_count:
        config_stale_range = f"A{config_stale_from_row}:{gspread.utils.rowcol_to_a1(config_ws.row_count, config_ws.col_count)}"
        config_ws.batch_clear([config_stale_range])

    print("Готово. Таблица обновлена:", now)


if __name__ == "__main__":
    main()
