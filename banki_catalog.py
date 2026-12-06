"""Read public debit-card listings and product terms published by Banki.ru."""

import json
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from tariff_documents import DirectoryLinks, normalized


ORIGIN = "https://www.banki.ru"
CATALOG = f"{ORIGIN}/products/debitcards/"
CARD_PATH = re.compile(r"/products/debitcards/card/([1-9][0-9]*)/?")
PRODUCTS = {
    "vtb": (6930, "vtb", "ВТБ", ("Карта для жизни", "Космическая карта для жизни")),
    "sber": (8285, "sberbank", "Сбербанк", ("СберКарта",)),
    "tbank": (7425, "tcs", "Т-Банк", ("Black",)),
}
AMOUNT = r"\d[\d ]*(?:[.,]\d+)?"


def catalog_card_url(card_id):
    return f"{CATALOG}card/{card_id}/"


def find_catalog_card(data, bank_id):
    _, _, _, names = PRODUCTS[bank_id]
    parser = DirectoryLinks()
    parser.feed(data.decode("utf-8"))
    candidates = set()
    for href, label in parser.items:
        if label not in names:
            continue
        url = urlsplit(urljoin(CATALOG, href))
        match = CARD_PATH.fullmatch(url.path)
        if url.scheme == "https" and url.netloc == "www.banki.ru" and match:
            candidates.add(catalog_card_url(int(match[1])))
    return next(iter(candidates)) if len(candidates) == 1 else None


class ProductDetails(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = []

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        options = dict(attrs).get("data-module-options") or ""
        if '"tabsContent"' not in options:
            return
        try:
            payload = json.loads(options)
        except json.JSONDecodeError:
            return
        if isinstance(payload, dict) and payload.get("productType") == "debitcards":
            self.cards.append(payload.get("data"))


def read_catalog_card(data, url, bank_id, today):
    requested = CARD_PATH.fullmatch(urlsplit(url).path)
    if not requested:
        return None
    _, _, bank_name, names = PRODUCTS[bank_id]
    parser = ProductDetails()
    parser.feed(data.decode("utf-8"))
    for card in parser.cards:
        if (not isinstance(card, dict) or card.get("id") != int(requested[1])
                or card.get("bankName") != bank_name or card.get("isActive") is not True):
            continue
        title = card.get("cardName")
        if not isinstance(title, str):
            continue
        name = re.search(r"«([^»]+)»", title)
        if not name or name[1] not in names:
            continue
        updated = card.get("updatedAt")
        try:
            published = datetime.strptime(updated, "%d.%m.%Y %H:%M")
        except (TypeError, ValueError):
            continue
        if published.date() <= today and isinstance(card.get("tabsContent"), list):
            return card, published.strftime("%d.%m.%Y %H:%M")
    return None


def labelled(items, label):
    return next((item for item in items if item.get("label") == label), {})


def product_terms(card, bank_id):
    tabs = {tab["code"]: tab.get("items", []) for tab in card["tabsContent"]}
    fees = labelled(tabs.get("tariffs", []), "Общие условия").get("items", [])
    result = {}
    for key, label in (("issue", "Выпуск карты"), ("service", "Обслуживание карты")):
        field = labelled(fees, label)
        value = field.get("value")
        if not isinstance(value, str) or not re.fullmatch(rf"бесплатно|(?:от {AMOUNT} до )?{AMOUNT} ₽", value, re.I):
            continue
        comment = normalized(field.get("comment"))
        if value.casefold() == "бесплатно":
            shown = "0 ₽"
        elif key == "service" and (monthly := re.match(rf"({AMOUNT} ₽)/мес\.", comment)):
            free = " или бесплатно при выполнении условий" if "обслуживание бесплатно" in comment.casefold() else ""
            shown = f"{monthly[1]} в месяц{free}"
        else:
            shown = value
        result[key] = {"value": shown, "evidence": f"{label} · {shown}"}

    bonuses = tabs.get("bonuses", [])
    if bank_id == "sber":
        rewards = labelled(bonuses, "Баллы").get("items", [])
        program = labelled(rewards, "Программа лояльности «СберСпасибо»").get("items", [])
        accrual = labelled(labelled(program, "Как копить").get("items", []), "Порядок начисления")
        text = normalized(accrual.get("comment"))
        rate = re.match(r"(до \d{1,2}(?:[.,]\d+)?%)", accrual.get("value") or "")
        categories = re.search(r"начисляются в (\d{1,2}) выбранных категориях", text, re.I)
        cap = re.search(r"стандартный тариф\s*—\s*до (\d[\d ]*) баллов", text, re.I)
        count = f"{categories[1]} на стандартных условиях" if categories else ""
        limit = f"до {format(int(cap[1].replace(' ', '')), ',').replace(',', ' ')} баллов в месяц" if cap else ""
        maximum = rate[1] if rate else ""
    else:
        groups = labelled(bonuses, "Кэшбэк").get("items", [])
        terms = next((group["items"] for group in groups if group.get("type") == "block"), [])
        amounts = labelled(terms, "Размер кэшбэка").get("value", [])
        base = next((item for item in amounts if re.fullmatch(
            r"(?:до |\d{1,2}%\s*[—–-]\s*)\d{1,2}(?:[.,]\d+)?%", item.get("value") or "",
        )), {})
        text = normalized(base.get("comment"))
        categories = re.search(r"базовый кэшбэк начисляется за покупки в (\d{1,2}) категориях", text, re.I)
        count = f"{categories[1]} на базовом уровне" if categories else ""
        if bank_id == "tbank":
            choices = list(dict.fromkeys(re.findall(r"в (\d{1,2}) выбранных категориях", text, re.I)))
            count = " или ".join(choices) + " в зависимости от варианта начисления" if choices else ""
        cap = labelled(terms, "Максимальное вознаграждение в месяц").get("value") or ""
        limit = f"до {cap} в месяц" if re.fullmatch(rf"{AMOUNT} ₽", cap) else ""
        maximum = base.get("value") or ""
    if count:
        result["cashback_categories"] = {"value": count, "evidence": f"Категории в описании программы · {count}"}
    if maximum or limit:
        result["cashback_amount"] = {"rate": maximum, "limit": limit, "evidence": " · ".join(filter(None, (maximum, limit)))}
    return result
