#!/usr/bin/env python3
"""Fetch and validate the Sushiro HK menu used by the static PWA."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import Request, urlopen

REPO_URL = "https://github.com/Ed-Lam-11111010010/sushiro-counter"
MENU_PATH = Path(__file__).resolve().parents[1] / "menu.json"
INDEX_PATH = MENU_PATH.parent / "index.html"
PROMOTIONS_PATH = MENU_PATH.parent / "data" / "promotions.json"
SOURCE_URLS = {
    "麵類・湯類": "https://sushirohk.com.hk/tc/menu.php?cid=11&wid=5",
    "副餐類": "https://sushirohk.com.hk/tc/menu.php?cid=13&wid=5",
    "甜品・飲料": "https://sushirohk.com.hk/tc/menu.php?cid=15&wid=5",
}

FETCH_ATTEMPTS = 3
HONG_KONG_TZ = timezone(timedelta(hours=8), "Asia/Hong_Kong")
SPECIAL_SOURCE_URLS = (
    "https://www.instagram.com/sushiro.hk/",
    "https://sushirohk.com.hk/tc/index.php",
)

NAV_LABELS = {
    "Sushiro HK", "菜單", "握壽司", "軍艦・卷物", "麵類・湯類",
    "副餐類", "甜品・飲料", "外賣自取", "嚴選二貫", "店舖一覽",
    "香港", "九龍", "新界", "人才招募", "立即訂位",
}
PRICE_RE = re.compile(r"^(?:HK\s*\$|\$)\s*(\d+(?:\.\d+)?)$", re.IGNORECASE)
DRINK_KEYWORDS = (
    "可樂", "美年達", "七喜", "檸檬茶", "蘋果汁", "可爾必思",
    "纖解茶", "菊正宗", "Horoyoi", "啤酒", "梅酒", "威士忌", "梳打",
)
KNOWN_IDS = {
    "出汁蒸蜆": "steamed_clams",
    "蜆肉海苔麵豉湯": "clam_miso",
    "腐皮烏冬": "tofu_udon",
    "釜玉烏冬": "kamadama_udon",
    "炸蝦天婦羅烏冬": "tempura_udon",
    "豚骨拉麵": "tonkotsu_ramen",
    "辣豚骨拉麵": "spicy_ramen",
    "牛肉烏冬": "beef_udon",
    "明太子沙律醬": "mentaiko",
    "溫泉蛋": "onsen_tamago",
    "脆脆炸雞塊 1塊": "chicken_karaage_1",
    "黃金脆薯": "golden_fries",
    "南瓜天婦羅": "pumpkin_tempura",
    "炸蝦天婦羅拼盤(半份)": "shrimp_tempura_half",
    "炸蝦天婦羅": "shrimp_tempura",
    "炸雞軟骨": "fried_cartilage",
    "茶碗蒸": "chawanmushi",
    "炸蝦天婦羅拼盤": "shrimp_tempura_full",
    "脆脆炸雞塊 2塊": "chicken_karaage_2",
    "店內特製鰻魚茶碗蒸": "unagi_chawanmushi",
    "北寄貝刺身": "akagai_sashimi",
    "甜蝦刺身": "sweet_shrimp_sashimi",
    "海螺刺身": "conch_sashimi",
    "吞拿魚2種刺身": "tuna_sashimi_set",
    "生三文魚刺身盛": "salmon_sashimi_set",
    "赤蝦刺身": "akaebi_sashimi",
    "日本產帆立貝刺身": "hotate_sashimi",
    "生三文魚腩刺身": "salmon_belly_sashimi",
    "生三文魚腩刺身・油甘魚腩刺身": "salmon_hamachi_sashimi",
    "蜜瓜味雪葩": "melon_sorbet",
    "冷凍芒果": "frozen_mango",
    "黃豆粉蕨餅": "soy_warabimochi",
    "朱古力蒙布朗蛋糕": "choco_montblanc",
    "牛奶味軟雪糕(有曲奇)": "milk_soft_cream_cookie",
    "牛奶味軟雪糕": "milk_soft_cream",
    "卡達拉娜": "crema_catalana",
    "壽司郎經典布甸": "sushiro_pudding",
    "千層蛋糕": "crepe_cake",
    "黃豆粉蕨餅芭菲": "soy_warabi_parfait",
    "朱古力香莓芭菲": "choco_berry_parfait",
    "百事可樂(無糖)": "pepsi_zero",
    "百事可樂": "pepsi",
    "美年達橙汁": "mirinda_orange",
    "七喜": "7up",
    "維他氣泡檸檬茶": "vita_lemon_tea",
    "100％蘋果汁": "apple_juice",
    "可爾必思": "calpico",
    "纖解茶": "sunsay_tea",
    "菊正宗": "kikumasamune",
    "Horoyoi(葡萄味)": "horoyoi_grape",
    "Horoyoi(檸檬蜜柑味)": "horoyoi_yuzu",
    "三得利頂級啤酒": "suntory_beer",
    "梅酒(含梅子)": "umeshu",
    "威士忌梳打": "whisky_soda",
    "菊正宗(大吟釀)": "kikumasamune_daiginjo",
}


class TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[str] = []
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"}:
            self.skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"} and self.skip_depth:
            self.skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        text = re.sub(r"\s+", " ", html.unescape(data)).strip()
        if text:
            self.tokens.append(text)


def normalize(text: str) -> str:
    return " ".join(text.replace("\xa0", " ").split())


def parse_items(page: str) -> list[dict[str, int | str]]:
    parser = TextCollector()
    parser.feed(page)
    items: list[dict[str, int | str]] = []
    previous: str | None = None
    pending_currency = False

    def add_item(name: str | None, price_text: str) -> None:
        if not name:
            return
        name = normalize(name)
        if not name or name.lower() == "image" or name in NAV_LABELS:
            return
        if name.startswith("菜單 >") or "各分店所提供" in name:
            return
        price = float(price_text)
        item = {"name": name, "price": int(price) if price.is_integer() else price}
        if item not in items:
            items.append(item)

    for raw_token in parser.tokens:
        token = normalize(raw_token)
        compact = token.replace(" ", "")
        match = PRICE_RE.match(compact)
        if match:
            add_item(previous, match.group(1))
            previous = None
            pending_currency = False
            continue
        if compact in {"HK$", "$"}:
            pending_currency = True
            continue
        if pending_currency and re.fullmatch(r"\d+(?:\.\d+)?", compact):
            add_item(previous, compact)
            previous = None
            pending_currency = False
            continue
        if token.lower() == "image" or token in NAV_LABELS:
            continue
        previous = token

    if len(items) < 3:
        raise ValueError(f"Only found {len(items)} priced menu items")
    return items


def fetch(url: str) -> str:
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; sushiro-counter-menu-updater/1.0)",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "zh-HK,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
        },
    )
    with urlopen(request, timeout=30) as response:
        return response.read().decode("utf-8", errors="strict")


def fetch_items(url: str) -> list[dict[str, int | str]]:
    last_error: Exception | None = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return parse_items(fetch(url))
        except (OSError, UnicodeError, ValueError) as exc:
            last_error = exc
            if attempt < FETCH_ATTEMPTS:
                time.sleep(2 ** (attempt - 1))
    raise ValueError(
        f"Could not parse {url} after {FETCH_ATTEMPTS} attempts: {last_error}"
    )


def split_desserts_and_drinks(items: list[dict[str, int | str]]) -> dict[str, list[dict[str, int | str]]]:
    desserts: list[dict[str, int | str]] = []
    drinks: list[dict[str, int | str]] = []
    for item in items:
        if any(keyword in str(item["name"]) for keyword in DRINK_KEYWORDS):
            drinks.append(item)
        else:
            desserts.append(item)
    if not desserts or not drinks:
        raise ValueError("Could not split dessert and drink menu into two non-empty categories")
    return {"甜品": desserts, "飲料": drinks}


def load_existing_data() -> dict[str, object]:
    if not MENU_PATH.exists():
        return {}
    try:
        data = json.loads(MENU_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_existing_ids(data: dict[str, object]) -> dict[str, str]:
    result: dict[str, str] = {}
    for items in data.get("categories", {}).values():
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and item.get("name") and item.get("id"):
                result[str(item["name"])] = str(item["id"])
    return result


def parse_iso_date(value: object, field: str, *, allow_none: bool = False) -> date | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {field}: expected YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Invalid {field}: expected YYYY-MM-DD") from exc


def validate_promotion_data(data: dict[str, object]) -> None:
    if data.get("schemaVersion") != 1 or not isinstance(data.get("promotions"), list):
        raise ValueError("Invalid promotions schema")

    promotion_ids: set[str] = set()
    categories: set[str] = set()
    item_ids: set[str] = set()
    valid_statuses = {"verified", "needs_review", "rejected", "expired", "unavailable"}

    for promotion in data["promotions"]:
        if not isinstance(promotion, dict):
            raise ValueError("Promotion is not an object")
        promotion_id = promotion.get("id")
        category = promotion.get("category")
        status = promotion.get("verificationStatus")
        source_urls = promotion.get("sourceUrls")
        items = promotion.get("items")
        if not isinstance(promotion_id, str) or not promotion_id.strip():
            raise ValueError("Promotion has no id")
        if promotion_id in promotion_ids:
            raise ValueError(f"Duplicate promotion id: {promotion_id}")
        if not isinstance(category, str) or not category.strip():
            raise ValueError(f"Promotion {promotion_id} has no category")
        if category in categories:
            raise ValueError(f"Duplicate promotion category: {category}")
        if status not in valid_statuses:
            raise ValueError(f"Invalid promotion verification status: {promotion_id}")
        if (
            not isinstance(source_urls, list)
            or not source_urls
            or any(not isinstance(url, str) or not url.strip() for url in source_urls)
        ):
            raise ValueError(f"Promotion {promotion_id} has no valid source URLs")
        announcement_date = promotion.get("announcementDate")
        if announcement_date is not None:
            parse_iso_date(announcement_date, f"announcementDate for {promotion_id}")
        start_date = parse_iso_date(promotion.get("startDate"), f"startDate for {promotion_id}")
        end_date = parse_iso_date(
            promotion.get("endDate"),
            f"endDate for {promotion_id}",
            allow_none=True,
        )
        if start_date is None:
            raise ValueError(f"Promotion {promotion_id} has no start date")
        if end_date is not None and end_date < start_date:
            raise ValueError(f"Promotion {promotion_id} ends before it starts")
        if "lifecycle" in promotion and (
            promotion.get("supplyCondition") != "until-sold-out"
            or promotion["lifecycle"] != {"revalidationIntervalDays": 1}
        ):
            raise ValueError(f"Invalid stock lifecycle: {promotion_id}")
        validate_withdrawal(promotion.get("withdrawal"), start_date, promotion_id)
        if not isinstance(items, list) or not items:
            raise ValueError(f"Promotion {promotion_id} has no items")

        promotion_ids.add(promotion_id)
        categories.add(category)
        for item in items:
            if not isinstance(item, dict):
                raise ValueError(f"Promotion {promotion_id} item is not an object")
            item_id = item.get("id")
            name = item.get("name")
            price = item.get("price")
            if not isinstance(item_id, str) or not item_id.strip():
                raise ValueError(f"Promotion {promotion_id} item has no id")
            if item_id in item_ids:
                raise ValueError(f"Duplicate promotion item id: {item_id}")
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"Promotion {promotion_id} item has no name")
            if isinstance(price, bool) or not isinstance(price, (int, float)) or price < 0:
                raise ValueError(f"Invalid promotion price for {item_id}")
            if isinstance(price, float) and not math.isfinite(price):
                raise ValueError(f"Invalid promotion price for {item_id}")
            item_status = item.get("verificationStatus")
            if item_status not in valid_statuses:
                raise ValueError(f"Invalid promotion item verification status: {item_id}")
            validate_withdrawal(item.get("withdrawal"), start_date, item_id)
            display_until = parse_iso_date(item.get("displayUntil"), f"displayUntil for {item_id}", allow_none=True)
            if display_until is not None and display_until < start_date:
                raise ValueError(f"Promotion item display window ends before it starts: {item_id}")
            item_ids.add(item_id)


def validate_withdrawal(value: object, start: date | None, label: str) -> None:
    if value is None:
        return
    if not isinstance(value, dict) or not all(
        isinstance(value.get(key), str) and value[key].strip()
        for key in ("effectiveDate", "sourceUrl", "reason")
    ):
        raise ValueError(f"Invalid withdrawal record: {label}")
    effective = parse_iso_date(value["effectiveDate"], "withdrawal effectiveDate")
    if not value["sourceUrl"].startswith("https://") or (start and effective < start):
        raise ValueError(f"Invalid withdrawal evidence/date: {label}")


def withdrawn(entry: dict, today: date) -> bool:
    record = entry.get("withdrawal")
    return isinstance(record, dict) and date.fromisoformat(record["effectiveDate"]) <= today


def display_elapsed(item: dict, today: date) -> bool:
    """displayUntil is our own listing limit, not an official end date."""
    value = item.get("displayUntil")
    return isinstance(value, str) and date.fromisoformat(value) < today


def load_promotion_data() -> tuple[dict[str, object], bool]:
    """Load structured promotions without making official sync depend on them."""
    empty: dict[str, object] = {"schemaVersion": 1, "promotions": []}
    if not PROMOTIONS_PATH.exists():
        print(f"Promotions file not found; keeping existing seasonal data: {PROMOTIONS_PATH}", file=sys.stderr)
        return empty, False
    try:
        data = json.loads(PROMOTIONS_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Promotions root is not an object")
        validate_promotion_data(data)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"Promotions file ignored ({exc}); official menu sync will continue", file=sys.stderr)
        return empty, False
    return data, True


def promotion_is_active(promotion: dict[str, object], today: date) -> bool:
    if promotion.get("verificationStatus") != "verified" or withdrawn(promotion, today):
        return False
    items = promotion.get("items")
    if not isinstance(items, list) or not any(
        isinstance(item, dict) and item.get("verificationStatus") == "verified"
        for item in items
    ):
        return False
    start_date = parse_iso_date(promotion.get("startDate"), "promotion startDate")
    end_date = parse_iso_date(promotion.get("endDate"), "promotion endDate", allow_none=True)
    return start_date is not None and start_date <= today and (end_date is None or today <= end_date)


def active_promotion_categories(data: dict[str, object], today: date) -> dict[str, list[dict[str, int | str]]]:
    categories: dict[str, list[dict[str, int | str]]] = {}
    for promotion in data.get("promotions", []):
        if not isinstance(promotion, dict) or not promotion_is_active(promotion, today):
            continue
        category = str(promotion["category"])
        verified_items = [
            {
                "id": str(item["id"]),
                "name": str(item["name"]),
                "price": item["price"],
            }
            for item in promotion["items"]
            if isinstance(item, dict) and item.get("verificationStatus") == "verified"
            and not withdrawn(item, today) and not display_elapsed(item, today)
        ]
        if verified_items:
            categories[category] = verified_items
    return categories


def promotion_has_verified_item(promotion: dict[str, object]) -> bool:
    return any(
        isinstance(item, dict) and item.get("verificationStatus") == "verified"
        for item in promotion.get("items", [])
    )


def managed_promotion_categories(data: dict[str, object], today: date) -> set[str]:
    return {
        str(promotion["category"])
        for promotion in data.get("promotions", [])
        if (
            isinstance(promotion, dict)
            and promotion.get("verificationStatus") == "verified"
            and isinstance(promotion.get("category"), str)
            and promotion_has_verified_item(promotion)
            and (start_date := parse_iso_date(promotion.get("startDate"), "promotion startDate")) is not None
            and start_date <= today
        )
    }


def pending_promotion_categories(data: dict[str, object], today: date) -> set[str]:
    categories: set[str] = set()
    managed = managed_promotion_categories(data, today)
    for promotion in data.get("promotions", []):
        if not isinstance(promotion, dict) or not isinstance(promotion.get("category"), str):
            continue
        if promotion["category"] in managed:
            continue
        status = promotion.get("verificationStatus")
        start_date = parse_iso_date(promotion.get("startDate"), "promotion startDate")
        if status in {"needs_review", "unavailable"}:
            categories.add(promotion["category"])
        elif status == "verified" and (
            (start_date is not None and start_date > today) or not promotion_has_verified_item(promotion)
        ):
            categories.add(promotion["category"])
    return categories


def promotion_source_urls(data: dict[str, object]) -> list[str]:
    urls: list[str] = []
    for promotion in data.get("promotions", []):
        if not isinstance(promotion, dict):
            continue
        for url in promotion.get("sourceUrls", []):
            if isinstance(url, str) and url not in urls:
                urls.append(url)
    return urls


def stable_id(name: str, existing_ids: dict[str, str]) -> str:
    return (
        existing_ids.get(name)
        or KNOWN_IDS.get(name)
        or "item_" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:10]
    )


def seasonal_is_active(category: str, today: date) -> bool:
    range_match = re.search(
        r"(\d{4})年(\d{1,2})月(\d{1,2})日至(\d{4})年(\d{1,2})月(\d{1,2})日",
        category,
    )
    if range_match:
        start = date(*(int(range_match.group(index)) for index in (1, 2, 3)))
        end = date(*(int(range_match.group(index)) for index in (4, 5, 6)))
        return start <= today <= end

    match = re.search(r"(\d{4})年(\d{1,2})月", category)
    if not match:
        return True
    year, month = int(match.group(1)), int(match.group(2))
    next_month = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return today < next_month


def make_menu(existing: dict[str, object], *, today: date | None = None) -> dict[str, object]:
    existing_ids = load_existing_ids(existing)
    today = today if today is not None else datetime.now(HONG_KONG_TZ).date()
    promotion_data, promotion_config_valid = load_promotion_data()
    noodles = fetch_items(SOURCE_URLS["麵類・湯類"])
    sides = fetch_items(SOURCE_URLS["副餐類"])
    dessert_drink = fetch_items(SOURCE_URLS["甜品・飲料"])

    raw_categories = {
        "麵類・湯類": noodles,
        "副餐類": sides,
        **split_desserts_and_drinks(dessert_drink),
        **active_promotion_categories(promotion_data, today),
    }
    categories: dict[str, list[dict[str, int | str]]] = {}
    for category, items in raw_categories.items():
        categories[category] = [
            {
                "id": str(item.get("id") or stable_id(str(item["name"]), existing_ids)),
                "name": str(item["name"]),
                "price": item["price"],
            }
            for item in items
        ]

    managed_categories = managed_promotion_categories(promotion_data, today) if promotion_config_valid else set()
    pending_categories = pending_promotion_categories(promotion_data, today) if promotion_config_valid else set()
    for category, items in existing.get("categories", {}).items():
        if (
            category.startswith("期間限定")
            and isinstance(items, list)
            and (
                not promotion_config_valid
                or (
                    category not in managed_categories
                    and (category in pending_categories or seasonal_is_active(category, today))
                )
            )
        ):
            categories[category] = items

    source_urls: list[str] = []
    for url in (*SOURCE_URLS.values(), *SPECIAL_SOURCE_URLS, *promotion_source_urls(promotion_data)):
        if url not in source_urls:
            source_urls.append(url)

    return {
        "schemaVersion": 1,
        "region": "hk",
        "currency": "HKD",
        "updatedAt": today.isoformat(),
        "source": source_urls,
        "categories": categories,
    }


def format_fallback_menu(categories: dict[str, object]) -> str:
    lines = ["{"]
    category_items = list(categories.items())
    for category_index, (category, items) in enumerate(category_items):
        if not isinstance(items, list):
            raise ValueError(f"Invalid fallback category: {category}")
        category_json = json.dumps(category, ensure_ascii=False)
        lines.append(f"  {category_json}: [")
        for item_index, item in enumerate(items):
            item_json = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            comma = "," if item_index < len(items) - 1 else ""
            lines.append(f"    {item_json}{comma}")
        category_comma = "," if category_index < len(category_items) - 1 else ""
        lines.append(f"  ]{category_comma}")
    lines.append("}")
    return "\n".join(lines)


def sync_fallback_menu(data: dict[str, object]) -> bool:
    """Keep the entire offline fallback in sync with the validated live menu.

    Older versions replaced only the seasonal suffix and expected a closing
    brace followed by a semicolon. Current index.html can use a plain closing
    brace before the next declaration. Replace only the explicit fallback
    assignment and leave the rest of the calculator unchanged.
    """
    if not INDEX_PATH.exists():
        return False

    categories = data.get("categories")
    if not isinstance(categories, dict) or not categories:
        raise ValueError("Cannot sync fallback without menu categories")

    text = INDEX_PATH.read_text(encoding="utf-8")
    begin = list(re.finditer(r"(?m)^const FALLBACK_OTHER_ITEMS = ", text))
    ends = list(re.finditer(r"(?m)^let OTHER_ITEMS = FALLBACK_OTHER_ITEMS;[ \t]*$", text))
    if len(begin) != 1 or len(ends) != 1 or begin[0].end() >= ends[0].start():
        raise ValueError("Could not locate the offline menu fallback in index.html")

    updated_fallback = (
        "const FALLBACK_OTHER_ITEMS = "
        + format_fallback_menu(categories)
        + ";\n\n"
    )
    updated = text[:begin[0].start()] + updated_fallback + text[ends[0].start():]
    if updated == text:
        return False

    INDEX_PATH.write_text(updated, encoding="utf-8")
    return True

def validate_menu(data: dict[str, object]) -> None:
    if data.get("schemaVersion") != 1 or not isinstance(data.get("categories"), dict):
        raise ValueError("Invalid menu schema")
    ids: set[str] = set()
    for category, items in data["categories"].items():
        if not isinstance(category, str) or not isinstance(items, list) or not items:
            raise ValueError(f"Invalid category: {category}")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("Menu item is not an object")
            item_id = item.get("id")
            name = item.get("name")
            price = item.get("price")
            if not isinstance(item_id, str) or not item_id.strip():
                raise ValueError("Menu item has no id")
            if item_id in ids:
                raise ValueError(f"Duplicate item id: {item_id}")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Menu item has no name")
            if isinstance(price, bool) or not isinstance(price, (int, float)) or price < 0:
                raise ValueError(f"Invalid price for {item_id}")
            if isinstance(price, float) and not math.isfinite(price):
                raise ValueError(f"Invalid price for {item_id}")
            ids.add(item_id)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Validate the existing menu.json without fetching")
    args = parser.parse_args()
    existing = load_existing_data()

    if args.check:
        try:
            validate_menu(existing)
        except ValueError as exc:
            print(f"menu.json validation failed: {exc}", file=sys.stderr)
            return 1
        print("menu.json validation passed")
        return 0

    try:
        new_menu = make_menu(existing)
        validate_menu(new_menu)
        fallback_changed = sync_fallback_menu(new_menu)
    except Exception as exc:
        print(f"Menu update failed: {exc}", file=sys.stderr)
        return 1

    menu_changed = existing.get("categories") != new_menu.get("categories")
    if not menu_changed and not fallback_changed:
        print("No menu item, price, or fallback changes found")
        return 0

    if menu_changed:
        MENU_PATH.write_text(
            json.dumps(new_menu, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    total_items = sum(len(items) for items in new_menu["categories"].values())
    changed_files = [
        path
        for path, changed in (("menu.json", menu_changed), ("index.html", fallback_changed))
        if changed
    ]
    print(
        f"Updated {', '.join(changed_files)} "
        f"({total_items} items across {len(new_menu['categories'])} categories)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
