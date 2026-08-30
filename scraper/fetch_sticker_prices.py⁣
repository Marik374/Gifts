"""
Раз в час запускается через GitHub Actions.
1. GET https://api.dune.com/api/v1/query/5129531/results
   — забирает готовую таблицу "Sticker Packs Stats" (Dune, дашборд
   dune.com/telegram/stickers): по каждому стикеру — коллекция, название,
   текущая цена (медиана последних 10 продаж после комиссий), запас,
   число продаж и объём в USD.
   Требует платный/бесплатный API-ключ Dune (секрет DUNE_API_KEY).
2. Пишет всё в лист "StickerCatalog" той же гугл-таблицы, что и подарки:
   одна строка = один стикер-пак.
"""

import os
import json
from datetime import datetime, timezone

import requests
import gspread
from google.oauth2.service_account import Credentials

SHEET_ID = os.environ["GOOGLE_SHEET_ID"]
GOOGLE_CREDS_JSON = os.environ["GOOGLE_CREDENTIALS_JSON"]
DUNE_API_KEY = os.environ["DUNE_API_KEY"]

DUNE_QUERY_ID = 5129531
DUNE_URL = f"https://api.dune.com/api/v1/query/{DUNE_QUERY_ID}/results"
HEADERS = {"x-dune-api-key": DUNE_API_KEY}

STICKER_CATALOG_SHEET_NAME = "StickerCatalog"
STICKER_CONFIG_SHEET_NAME = "StickerConfig"

PAGE_LIMIT = 1000  # с запасом — сейчас в таблице Dune ~288 строк


def fetch_all_rows():
    """Dune отдаёт результаты постранично (next_uri/next_offset) — тянем
    все страницы, пока next_uri не закончится."""
    all_rows = []
    url = DUNE_URL
    params = {"limit": PAGE_LIMIT}
    while url:
        try:
            r = requests.get(url, headers=HEADERS, params=params, timeout=30)
            r.raise_for_status()
            payload = r.json()
        except requests.RequestException as e:
            raise RuntimeError(f"Не удалось получить данные с Dune: {e}") from e
        except ValueError as e:
            raise RuntimeError(f"Ответ Dune пришёл не в JSON: {e}") from e

        result = payload.get("result") or {}
        rows = result.get("rows") or []
        all_rows.extend(rows)

        next_uri = payload.get("next_uri")
        if next_uri:
            url = next_uri
            params = None  # next_uri уже содержит все нужные параметры
        else:
            url = None
    return all_rows


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return ""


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
    print("Тянем таблицу Sticker Packs Stats с Dune...")
    raw_rows = fetch_all_rows()
    print(f"Получено строк: {len(raw_rows)}")
    if not raw_rows:
        print("Пусто — оставляем последние известные данные, ничего не трогаем.")
        return

    rows = []
    skipped = 0
    for r in raw_rows:
        collection = r.get("collection")
        sticker = r.get("Sticker")
        cur_price = to_float(r.get("cur_price"))
        if not collection or not sticker or cur_price is None:
            skipped += 1
            continue
        rows.append({
            "collection": str(collection).strip(),
            "sticker": str(sticker).strip(),
            "cur_price_usd": cur_price,
            "initial_price_usd": to_float(r.get("Initial price")),
            "supply": to_int(r.get("supply")),
            "sales_count": to_int(r.get("sales_count")),
            "sales_volume_usd": to_float(r.get("sales_volume_usd")) or 0,
            "issuer": str(r.get("Issuer") or ""),
        })
    if skipped:
        print(f"Пропущено строк без обязательных полей: {skipped}")

    gc = get_client()
    sh = gc.open_by_key(SHEET_ID)

    catalog_ws = get_or_create_ws(sh, STICKER_CATALOG_SHEET_NAME)
    header = [
        "collection", "sticker", "cur_price_usd", "initial_price_usd",
        "supply", "sales_count", "sales_volume_usd", "issuer",
    ]
    values = [header]
    for r in rows:
        values.append([
            r["collection"], r["sticker"], r["cur_price_usd"],
            r["initial_price_usd"], r["supply"], r["sales_count"],
            r["sales_volume_usd"], r["issuer"],
        ])

    needed_rows = len(values) + 10
    needed_cols = len(header)
    if catalog_ws.row_count < needed_rows or catalog_ws.col_count < needed_cols:
        catalog_ws.resize(rows=needed_rows, cols=max(needed_cols, catalog_ws.col_count))

    catalog_ws.update(range_name="A1", values=values, value_input_option="RAW")
    stale_from_row = len(values) + 1
    if stale_from_row <= catalog_ws.row_count:
        stale_range = f"A{stale_from_row}:{gspread.utils.rowcol_to_a1(catalog_ws.row_count, catalog_ws.col_count)}"
        catalog_ws.batch_clear([stale_range])

    config_ws = get_or_create_ws(sh, STICKER_CONFIG_SHEET_NAME, rows=10, cols=2)
    now = datetime.now(timezone.utc).isoformat()
    config_values = [
        ["key", "value"],
        ["updated_at", now],
        ["source", "dune.com/telegram/stickers (query " + str(DUNE_QUERY_ID) + ")"],
    ]
    config_ws.update(range_name="A1", values=config_values, value_input_option="RAW")

    print(f"Готово. Записано строк: {len(rows)}. Таблица обновлена: {now}")


if __name__ == "__main__":
    main()
