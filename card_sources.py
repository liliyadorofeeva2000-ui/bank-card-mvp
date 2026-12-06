"""Read public product pages and extract comparable facts by explicit rules."""

import argparse
import asyncio
import io
import json
import logging
import os
import re
import ssl
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import lru_cache
from html import unescape
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

import banki_catalog
from tariff_documents import alfa_card_fees, select_publication, vtb_package_issue


logger = logging.getLogger(__name__)


PARAMETERS = {
    "issue": "Стоимость выпуска",
    "service": "Тариф обслуживания",
    "cashback_categories": "Количество категорий кешбэка",
    "cashback_amount": "Размер кешбэка и лимит",
}
REPORT_PARAMETER_LABELS = {
    **PARAMETERS,
    "offers": "Акции",
    "designs": "Количество дизайнов",
}


@dataclass(frozen=True)
class Bank:
    name: str
    product: str
    url: str
    domains: tuple[str, ...]
    product_pattern: str


BANKS = {
    "vtb": Bank("ВТБ", "Дебетовая карта «Мир»",
                "https://www.vtb.ru/personal/karty/debetovye/multikarta/",
                ("vtb.ru",), r"мультикарт|дебетов[а-я ]{0,8}карт.{0,8}мир|мир.{0,8}дебетов"),
    "sber": Bank("Сбер", "СберКарта",
                 "https://www.sberbank.ru/ru/person/bank_cards/debit/sberkarta",
                 ("sberbank.ru", "sber.ru"), r"сбер\s*карт"),
    "alfa": Bank("Альфа-Банк", "Альфа-Карта",
                 "https://alfabank.ru/everyday/debit-cards/alfacard/",
                 ("alfabank.ru",), r"альфа[\s‑–-]*карт"),
    "tbank": Bank("Т-Банк", "Black",
                  "https://www.tbank.ru/cards/debit-cards/tinkoff-black/",
                  ("tbank.ru", "tinkoff.ru"), r"\bblack\b"),
}
ACTIVE_BANKS = {bank_id: BANKS[bank_id] for bank_id in ("vtb", "sber", "tbank")}
BANKI_RU = Bank("Банки.ру", "", banki_catalog.CATALOG, ("www.banki.ru",), "")

MISSING = {"status": "unconfirmed", "value": "Не удалось подтвердить", "evidence": ""}
UNAVAILABLE = {"status": "unavailable", "value": "Источник недоступен", "evidence": ""}
PRICE = r"(?:\d[\d \u00a0\u202f]*(?:[.,]\d{1,2})?\s*(?:₽|руб\.?))"
FREE = r"(?:бесплатн[а-я]*|без\s+комиссии|без\s+платы)"
ISSUE = re.compile(r"(?:первичный\s+)?выпуск(?:\s+(?:основной|дебетовой|пластиковой))*\s+карт[а-я]*", re.I)
SERVICE = re.compile(r"^(?:(?:плата|комиссия)\s+за\s+)?обслуживание\b|\bза\s+обслуживание\b", re.I)
OFFER = re.compile(r"\b(?:акци[яиюей]|розыгрыш[а-я]*|промокод[а-я]*|спецпредложение|выиграйте|выигрывайте|как получить скидку)\b", re.I)
DATE = re.compile(r"\b\d{1,2}[./]\d{1,2}[./]\d{4}\b")
DESIGN = re.compile(r"\b(?:дизайн(?:ов|а)?|вариант(?:ов|а)?\s+оформления)\b", re.I)
TBANK_TARIFF_HELP = ("https://www.tbank.ru/bank/help/debit-cards/tinkoff-black/"
                     "get-tinkoff-black/service-fee/")
TBANK_CASHBACK_HELP = ("https://www.tbank.ru/bank/help/debit-cards/tinkoff-black/"
                       "earn-with-card/regular-cashback/")
SBER_CASHBACK_RULES = "https://digital.sber.ru/common/img/spasibo/docs/loyalty/rules_011126.pdf"
VTB_CASHBACK_PROGRAM = "https://www.vtb.ru/personal/karty/programma-loyalnosti/"
VTB_CASHBACK_RULES = ("https://rabota.vtb.ru/media-files/vtb.ru/sitepages/personal/karty/"
                      "programma-loyalnosti/usloviya_pl.pdf")
ALFA_CASHBACK_PROGRAM = "https://alfabank.ru/lp/Loyalty/"
VTB_TARIFF_INDEX = "https://www.vtb.ru/tarify/chastnim-licam/"
ALFA_TARIFF_INDEX = "https://alfabank.ru/retail/tariffs/"
PUBLIC_SITE_HEADERS = {"User-Agent": "Signal/1.0", "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
TARIFF_KEYS = {"issue", "service"}
CASHBACK_KEYS = {"cashback_categories", "cashback_amount"}
PERCENT = r"до\s+\d{1,2}(?:[.,]\d+)?\s*%"
COUNT = r"\d[\d \u00a0\u202f]*"


@dataclass
class Snapshot:
    url: str
    text: str
    links: list[tuple[str, str]] = field(default_factory=list)
    designs: list[str] = field(default_factory=list)
    headings: list[tuple[str, str]] = field(default_factory=list)


class SourceHTTPError(RuntimeError):
    def __init__(self, status):
        prefix = "Сайт ограничил доступ" if status in {401, 403, 429} else "Сайт вернул ошибку"
        super().__init__(f"{prefix} (HTTP {status})")


def allowed_url(url, bank):
    p = urlsplit(url)
    host = p.hostname or ""
    return (
        p.scheme == "https"
        and p.username is None
        and p.port in (None, 443)
        and any(host == d or host.endswith("." + d) for d in bank.domains)
    )


class BankRedirects(HTTPRedirectHandler):
    def __init__(self, bank):
        self.bank = bank

    def redirect_request(self, req, fp, code, message, headers, new_url):
        if not allowed_url(new_url, self.bank):
            raise HTTPError(new_url, code, "Ссылка ведёт за пределы доменов банка", headers, fp)
        return super().redirect_request(req, fp, code, message, headers, new_url)


@lru_cache(maxsize=1)
def source_trust():
    cert_path = Path(__file__).with_name("certificates") / "bank-ca.pem"
    trust = ssl.create_default_context()
    trust.load_verify_locations(cert_path)
    return trust


def verified_fetch(bank, url, method="GET", headers=None, max_bytes=5_000_000):
    """Trust the official Russian CA only for permitted, public bank requests."""
    if not allowed_url(url, bank) or method not in {"GET", "HEAD"}:
        raise ValueError("Недопустимый адрес источника")
    opener = build_opener(HTTPSHandler(context=source_trust()), BankRedirects(bank))
    request = Request(url, method=method, headers={"Accept-Encoding": "identity", **(headers or {})})
    with opener.open(request, timeout=7) as response:
        data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("Превышен размер источника")
        allowed_headers = {"content-type", "content-encoding", "access-control-allow-origin",
                           "content-security-policy", "x-content-type-options"}
        response_headers = {k.lower(): v for k, v in response.headers.items()
                            if k.lower() in allowed_headers}
        return response.status, response_headers, data


def distinct(items):
    return list(dict.fromkeys(items))


def clean(text):
    return " ".join(text.split())


def evidence(value, fragment):
    return {"status": "confirmed", "value": clean(value)[:520], "evidence": clean(fragment)[:600]}


def cashback_size(rate, limit, fragment):
    value = f"{rate or 'Ставка не подтверждена'} · {limit or 'Лимит не подтверждён'}"
    return {
        **evidence(value, fragment),
        "status": "confirmed" if rate and limit else "unconfirmed",
        "rate": rate,
        "limit": limit,
    }


def is_source_timeout(error):
    return isinstance(getattr(error, "reason", error), TimeoutError)


def bundled_free_card_fees(lines):
    for i, line in enumerate(lines):
        if not (ISSUE.search(line) or re.match(r"[—–-]?\s*выпуск,\s*обслуживание", line, re.I)):
            continue
        if "обслужив" not in line.casefold():
            continue
        for marker in reversed(lines[max(0, i - 2):i]):
            if re.fullmatch(r"вс[её]\s+бесплатно[.!]?", marker, re.I):
                return f"{marker} {line}"
    return ""


def find_price(lines, label, *, issue=False):
    for i, line in enumerate(lines):
        if not label.search(line) or len(line) > 160:
            continue
        if issue and re.search(r"перевыпуск|дополнительн", line, re.I):
            continue
        following = lines[i + 1:i + (2 if issue else 5)]
        if issue and following and not re.fullmatch(rf"{FREE}|{PRICE}\s*", following[0], re.I):
            following = []
        if not issue:
            following = [
                s for s in following
                if re.match(rf"{FREE}|{PRICE}|если\b|при\b|иначе\b|в прочих\b|в остальных\b|да[л]ее\b|без условий", s, re.I)
            ]
        fragment = " ".join([line, *following])
        if issue:
            amount = re.search(PRICE, fragment, re.I)
            if amount and not re.search(r"кэшб[еэ]к|покупк|перевыпуск|доставк", fragment, re.I):
                return evidence(amount.group(), fragment)
            if re.search(FREE, fragment, re.I):
                conditional = re.search(r"\b(?:если|при|только)\b", fragment, re.I)
                return evidence("0 ₽ при условиях" if conditional else "0 ₽", fragment)
        elif re.search(rf"{PRICE}|{FREE}", fragment, re.I):
            return evidence(fragment, fragment)
    return None


def dated_offer(title, nearby, now):
    line = clean(nearby)
    dates = DATE.findall(line)
    if not dates:
        return f"{title} · срок не указан"
    try:
        end = datetime.strptime(dates[-1].replace("/", "."), "%d.%m.%Y").date()
        start = datetime.strptime(dates[0].replace("/", "."), "%d.%m.%Y").date() if len(dates) > 1 else None
    except ValueError:
        return f"{title} · срок не подтверждён"
    if end < now.date() or (start and start > now.date()):
        return None
    return f"{title} · до {end:%d.%m.%Y}"


def extract_offers(page, now):
    offers = []
    excerpts = []
    for title, nearby in page.headings:
        title = clean(title)
        if len(title) < 12 or not OFFER.search(title):
            continue
        entry = dated_offer(title, nearby, now)
        if entry:
            offers.append(entry)
            excerpts.append(clean(nearby)[:200] or title)
    if offers:
        return evidence(" • ".join(distinct(offers)[:3]), " • ".join(excerpts[:3]))
    return None


def extract_designs(page):
    choices = distinct(clean(x).casefold() for x in page.designs if clean(x))
    if choices:
        return evidence(f"{len(choices)}", "Варианты в форме оформления: " + ", ".join(choices))
    for line in page.text.splitlines():
        if DESIGN.search(line) and re.search(r"\b(?:цифров|коллекц|стикер)", line, re.I):
            continue
        match = re.search(r"(?:выберите|на\s+выбор)\s+(\d{1,2})\s+дизайн(?:а|ов)?\b", line, re.I)
        if match and "карт" in line.casefold():
            return evidence(match.group(1), line)
    return None


def extract_landing_cashback(page):
    text = clean(page.text)
    if page.url.rstrip("/") in {BANKS["sber"].url.rstrip("/"),
                               "https://digital.sber.ru/ru/person/bank_cards/debit/sberkarta"}:
        results = {}
        categories = re.search(
            r"без подписки.{0,220}?(\d{1,2})\s+категори[ийя]\s+к[еэ]шб[еэ]ка на выбор каждый месяц", text, re.I,
        )
        if categories:
            results["cashback_categories"] = evidence(f"{categories[1]} на выбор в месяц без подписки", categories[0])
        rate = re.search(rf"получайте\s+({PERCENT})\s+в категориях месяца\b", text, re.I)
        if rate:
            results["cashback_amount"] = cashback_size(rate[1], "", rate[0])
        return results
    if page.url.rstrip("/") == BANKS["vtb"].url.rstrip("/"):
        amount = re.search(rf"({PERCENT})\s+в категориях,?\s+максимально\s+({PRICE})\s+в месяц", text, re.I)
        if amount:
            return {"cashback_amount": cashback_size(amount[1], f"до {amount[2]} в месяц", amount[0])}
    return {}


def extract(page, keys, now):
    lines = [clean(line) for line in page.text.splitlines() if clean(line)]
    bundled = bundled_free_card_fees(lines)
    rules = {
        "issue": lambda: evidence("0 ₽", bundled) if bundled else find_price(lines, ISSUE, issue=True),
        "service": lambda: evidence("Бесплатно", bundled) if bundled else find_price(lines, SERVICE),
        "offers": lambda: extract_offers(page, now),
        "designs": lambda: extract_designs(page),
    }
    results = {}
    cashback = extract_landing_cashback(page) if CASHBACK_KEYS.intersection(keys) else {}
    for key in keys:
        result = cashback.get(key) if key in CASHBACK_KEYS else rules[key]()
        if result:
            results[key] = {**result, "source": page.url}
    return results


def document_links(page, bank, missing):
    candidates = []
    for name, href in page.links:
        url = urljoin(page.url, href)
        if not allowed_url(url, bank) or url.split("#")[0] == page.url.split("#")[0]:
            continue
        name = clean(name)
        target = urlsplit(url)
        score = 0
        if {"issue", "service"}.intersection(missing):
            if re.search(r"тариф|подробн\w+\s+услови|условия обслуживания|условия по карт|стоимость выпуска|\bpdf\b", name, re.I):
                score = 4
            elif re.search(r"/tariffs?(?:/|$)|\.pdf$", target.path, re.I):
                score = 2 if re.search(r"тариф|услови", name, re.I) else 0
        if "designs" in missing and (
            re.search(r"выбр\w*\s+дизайн|оформ\w*\s+карту", name, re.I)
            or re.search(r"/order(?:/|$)", target.path, re.I)
        ):
            score = max(score, 3)
        if score:
            if target.path.startswith(urlsplit(bank.url).path.rstrip("/") + "/"):
                score += 4
            candidates.append((-score, url))
    return distinct(url for _, url in sorted(candidates))[:3]


DOM_FIELDS = r"""() => {
    const root = document.querySelector('main') || document.body;
    const nodes = [...root.querySelectorAll('h1,h2,h3,h4,h5,[role=heading]')];
    const designTitle = /выб(?:ерите|ор)\s+(?:свой\s+)?дизайн|дизайн\s+карты/i;
    const designs = [];
    for (const title of nodes) {
        if (!designTitle.test(title.innerText || '') || /цифров/i.test(title.innerText)) continue;
        const group = title.closest('fieldset,[role=radiogroup]') || title.parentElement?.parentElement;
        if (!group || /цифров/i.test(group.innerText || '')) continue;
        for (const item of group.querySelectorAll('input[type=radio],[role=radio],[role=option]')) {
            if (item.disabled || item.getAttribute('aria-disabled') === 'true') continue;
            const label = item.getAttribute('aria-label') || item.labels?.[0]?.innerText ||
                item.innerText || item.getAttribute('title') || '';
            if (label.trim()) designs.push(label.trim());
        }
    }
    return {
        text: root.innerText || '',
        links: [...root.querySelectorAll('a[href]')].map(a => [a.innerText || a.getAttribute('aria-label') || '', a.href]),
        designs,
        headings: nodes.map(n => [n.innerText || '', (n.parentElement?.innerText || '').slice(0, 420)])
    };
}"""


async def read_html(context, bank, url):
    page = await context.new_page()
    try:
        response = await page.goto(url, wait_until="domcontentloaded", timeout=10_000)
        if not response or not allowed_url(page.url, bank):
            raise RuntimeError("Страница недоступна")
        if response.status >= 400:
            raise SourceHTTPError(response.status)
        # If only a shell is available, wait briefly for site scripts to render the product.
        await page.locator("body").wait_for(timeout=2_000)
        dom = await page.evaluate(DOM_FIELDS)
        if not re.search(bank.product_pattern, clean(dom["text"][:150_000]), re.I):
            await page.wait_for_timeout(650)
            dom = await page.evaluate(DOM_FIELDS)
        return Snapshot(page.url, dom["text"][:180_000], dom["links"], dom["designs"], dom["headings"])
    finally:
        await page.close()


def pdf_text(data):
    import pdfplumber

    fragments = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for page in pdf.pages[:10]:
            text = page.extract_text() or ""
            fragments.append(text)
            for table in page.extract_tables():
                for row in table:
                    fragments.append(" ".join(clean(cell) for cell in row if cell))
    return "\n".join(fragments)


def sber_tariff_values(data, url, keys):
    import pdfplumber

    def page_for(document, entries, prefix):
        entry = next((line for line in entries if line.startswith(prefix + " ")), "")
        number = re.search(r"\s(\d{1,2})\s*$", entry)
        if not number or not 1 <= int(number.group(1)) <= len(document.pages):
            return None
        return document.pages[int(number.group(1)) - 1]

    def rows(page):
        return [
            (clean(" ".join(cell for cell in row[:-1] if cell)), clean(row[-1] or ""))
            for table in page.extract_tables() for row in table if len(row) >= 2
        ]

    with pdfplumber.open(io.BytesIO(data)) as doc:
        if len(doc.pages) < 2:
            return {}, []
        front = clean(doc.pages[0].extract_text() or "")
        if not front.startswith("Дебетовые карты и Платёжный счёт"):
            return {}, []
        entries = (doc.pages[1].extract_text() or "").splitlines()
        card_page = page_for(doc, entries, "ТП-231П")
        if card_page is None:
            return {}, []
        card_text = clean(card_page.extract_text() or "")
        if "МИР СберКарта для Платежных счетов" not in card_text or "ТП-231П" not in card_text:
            return {}, []
        tariff_rows = rows(card_page)
        card_url = f"{url}#page={card_page.page_number}"
        values, sources = {}, []
        if "issue" in keys:
            for label, amount in tariff_rows:
                if label == "1.1.1. пластик" and re.fullmatch(PRICE, amount, re.I):
                    values["issue"] = {
                        **evidence(re.sub(r"\s*руб\.?$", " ₽", amount, flags=re.I), f"ТП-231П, {label}: {amount}"),
                        "source": card_url,
                    }
                    sources.append(card_url)
                    break
        if "service" in keys:
            card_rate = next(
                (rate for label, rate in tariff_rows
                 if "2.1.1." in label and "СберКарта 3.0" in label and rate == "без комиссии"),
                "",
            )
            account_page = page_for(doc, entries, "ТП-3001")
            if card_rate and account_page is not None and "ТП-3001" in card_text:
                account_rows = rows(account_page)
                for label, rate in account_rows:
                    condition = re.search(r"при выпуске карты МИР СберКарта с \d{2}\.\d{2}\.\d{4}", label, re.I)
                    if label.startswith("1.1.1.") and rate == "без комиссии" and condition:
                        account_url = f"{url}#page={account_page.page_number}"
                        values["service"] = {
                            **evidence(
                                "Карта — без комиссии. Платёжный счёт — без комиссии для СберКарты 3.0.",
                                f"ТП-231П, основная СберКарта 3.0: {card_rate}. ТП-3001: {rate} {condition[0]}.",
                            ),
                            "source": card_url,
                        }
                        sources.extend([card_url, account_url])
                        break
        return values, distinct(sources)


def complete_sber_tariffs(bank, result, keys, now):
    missing = {key for key in keys if key in {"issue", "service"}
               and result["cells"][key]["status"] != "confirmed"}
    if not missing:
        return result
    url = ("https://digital.sber.ru/common/img/uploaded/files/pdf/person/"
           f"bank_cards/debetovye_karty_tarify_{now:%m_%Y}.pdf")
    try:
        _, _, data = verified_fetch(bank, url)
        if data.startswith(b"%PDF"):
            values, sources = sber_tariff_values(data, url, missing)
            result["cells"].update(values)
            result["sources"] = distinct(result["sources"] + sources)
    except (OSError, ValueError):
        pass
    return result


def plain_html(fragment):
    without_hints = re.sub(r"<hint\b[^>]*>.*?</hint\s*>", "", fragment, flags=re.I | re.S)
    return clean(unescape(re.sub(r"<[^>]+>", "", without_hints)))


def visible_html(data):
    html = re.sub(r"<(script|style|template|noscript)\b[^>]*>.*?</\1\s*>", " ",
                  data.decode("utf-8"), flags=re.I | re.S)
    return clean(unescape(re.sub(r"<[^>]+>", " ", html)))


def faq_paragraphs(data):
    script = re.search(
        rb"""<script\b[^>]*\btype\s*=\s*(["'])application/ld\+json\1[^>]*>(.*?)</script\s*>""",
        data, re.I | re.S,
    )
    if script is None:
        return {}
    document = json.loads(script[2])
    graph = document.get("@graph", [document])
    faq = next((node for node in graph if node.get("@type") == "FAQPage"), {})
    paragraphs = {}
    for question in faq.get("mainEntity", []):
        answer = question.get("acceptedAnswer", {}).get("text", "")
        paragraph = re.search(r"<p\b[^>]*>(.*?)</p\s*>", answer, re.I | re.S)
        if paragraph:
            paragraphs[clean(question["name"]).casefold()] = plain_html(paragraph[1])
    return paragraphs


def tbank_tariff_values(data, keys):
    paragraphs = faq_paragraphs(data)
    service = paragraphs.get("сколько стоит обслуживание карты black?", "")
    if not service:
        return {}
    values = {}
    if "issue" in keys:
        issue = next((answer for question, answer in paragraphs.items()
                      if question.startswith("сколько стоит выпуск и доставка дебетовой карты")), "")
        if re.match(r"выпустим и привез[её]м карту бесплатно\b", issue, re.I):
            values["issue"] = evidence("0 ₽", issue)
    if "service" in keys:
        rate = re.match(
            rf"обслуживание рубл[её]вого сч[её]та и всех привязанных к нему карт\s*[—–-]\s*"
            rf"({PRICE}\s+(?:за расч[её]тный период|в месяц)(?: или бесплатно)?)\.",
            service, re.I,
        )
        if rate:
            values["service"] = evidence(rate[1], service)
    return {key: {**value, "source": TBANK_TARIFF_HELP} for key, value in values.items()}


def complete_tbank_tariffs(bank, result, keys):
    missing = {key for key in ("issue", "service") if key in keys
               and result["cells"][key]["status"] != "confirmed"}
    if not missing:
        return result
    try:
        _, headers, data = verified_fetch(bank, TBANK_TARIFF_HELP)
        if headers.get("content-type", "").split(";", 1)[0].lower() != "text/html":
            return result
        values = tbank_tariff_values(data, missing)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return result
    if values:
        result["cells"].update(values)
        result["sources"] = distinct([*result["sources"], TBANK_TARIFF_HELP])
    return result


def tbank_cashback_values(data, keys):
    answers = faq_paragraphs(data)
    selection = next((answer for question, answer in answers.items()
                      if re.fullmatch(r"как получать повышенный к[еэ]шб[еэ]к за покупки по карте black\?", question)), "")
    if not selection:
        return {}
    values = {}
    category_count = re.search(
        r"выбирайте\s+(\d{1,2}|одну|две|три|четыре|пять|шесть|семь|восемь|девять)\s+категори[ийю]",
        selection, re.I,
    )
    if "cashback_categories" in keys and category_count:
        count = category_count[1].casefold()
        names = dict(zip(("одну", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"), range(1, 10)))
        values["cashback_categories"] = evidence(f"{names.get(count, count)} на выбор в месяц", selection)
    if "cashback_amount" in keys:
        heading = re.search(rb"<h1\b[^>]*>(.*?)</h1\s*>", data, re.I | re.S)
        label = plain_html(heading[1].decode("utf-8")) if heading else ""
        rate = re.fullmatch(rf"к[еэ]шб[еэ]к\s+({PERCENT})\s+за обычные покупки", label, re.I)
        limit_text = next((answer for question, answer in answers.items()
                           if re.fullmatch(r"сколько к[еэ]шб[еэ]ка можно получить за расч[её]тный период\?", question)), "")
        limit = re.match(rf"лимит к[еэ]шб[еэ]ка\s*[—–-]\s*({PRICE})\s+за расч[её]тный период\b", limit_text, re.I)
        if rate and limit:
            values["cashback_amount"] = cashback_size(rate[1], f"до {limit[1]} за расчётный период",
                                                     f"{label}. {limit[0]}.")
    return values


def sber_cashback_values(data, keys, now):
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as pdf:
        cover = clean(pdf.pages[0].extract_text() or "")
        edition = re.search(r"редакция документа с\s+(\d{2}\.\d{2}\.\d{4})", cover, re.I)
        if not edition or datetime.strptime(edition[1], "%d.%m.%Y").date() > now.date():
            return {}, SBER_CASHBACK_RULES
        for page in pdf.pages[30:52]:
            text = page.extract_text() or ""
            if "КАРТА СБЕРКАРТА и/или ПЛАТЕЖНЫЙ СЧЕТ" not in text:
                continue
            table = page.extract_table() or []
            for heading, row in zip(table, table[1:]):
                if len(row) != 10 or "КАРТА СБЕРКАРТА и/или ПЛАТЕЖНЫЙ СЧЕТ" not in clean(" ".join(filter(None, heading))):
                    continue
                if not re.fullmatch(r"\d{1,2}", row[1] or "") or not re.fullmatch(COUNT, row[7] or ""):
                    continue
                count, limit = row[1], clean(row[7])
                source = f"{SBER_CASHBACK_RULES}#page={page.page_number}"
                fragment = (f"Правила СберСпасибо, редакция с {edition[1]}. СберКарта: "
                            f"{count} категории, суммарный лимит {limit} бонусов за расчётный период.")
                values = {
                    "cashback_categories": evidence(f"{count} на выбор за расчётный период", fragment),
                    "cashback_amount": cashback_size("", f"до {limit} бонусов за расчётный период", fragment),
                }
                return {key: value for key, value in values.items() if key in keys}, source
    return {}, SBER_CASHBACK_RULES


def program_cashback_values(bank_id, text):
    values = {}
    if bank_id == "vtb":
        card = re.search(r"дебетовая карта для жизни(.{0,450}?)зарплатная карта ВТБ", text, re.I)
        if not card:
            return values
        categories = re.search(r"(\d{1,2})\s+категори[ийя]\s+доступн[ыо]\s+клиенту на базовом уровне", text, re.I)
        rate = re.search(rf"({PERCENT})\s+к[еэ]шб[еэ]к в категориях", card[1], re.I)
        cap = re.search(rf"к[еэ]шб[еэ]к рублями\s+(до\s+({PRICE})\s+в месяц)", text, re.I)
        listed_limit = re.search(rf"до\s+({PRICE})\s+к[еэ]шб[еэ]к за покупки (?:по карте|ежемесячно)", card[1], re.I)
        if categories:
            values["cashback_categories"] = evidence(f"{categories[1]} на базовом уровне", categories[0])
        elif categories := re.search(r"(\d{1,2}\s+из\s+\d{1,2})\s+категорий на выбор", card[1], re.I):
            values["cashback_categories"] = evidence(categories[1], categories[0])
        if cap and listed_limit and cap[2] == listed_limit[1]:
            values["cashback_amount"] = cashback_size(rate[1] if rate else "", cap[1], card[1])
    elif bank_id == "alfa":
        categories = re.search(r"выберите\s+(\d{1,2})\s+категори[ийя]\s+с к[еэ]шб[еэ]ком", text, re.I)
        rate = re.search(rf"вы можете получать к[еэ]шб[еэ]к\s+({PERCENT}),\s+а по картам Alfa Only", text, re.I)
        cap = re.search(rf"всего можно получить до\s+({COUNT})\s+в месяц, с картой Alfa Only", text, re.I)
        units = re.search(rf"до\s+({COUNT})\s+или\s+{COUNT}\s+рублей по категорийному к[еэ]шб[еэ]ку", text, re.I)
        if categories:
            values["cashback_categories"] = evidence(f"{categories[1]} на выбор в месяц", categories[0])
        if rate and cap and units and cap[1] == units[1]:
            values["cashback_amount"] = cashback_size(rate[1], f"до {cap[1]} ₽ в месяц", f"{rate[0]}. {cap[0]}. {units[0]}.")
    return values


def complete_vtb_cashback_document(bank, result, keys):
    import pdfplumber

    _, _, data = verified_fetch(bank, VTB_CASHBACK_RULES, headers=PUBLIC_SITE_HEADERS)
    if not data.startswith(b"%PDF"):
        return result
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        if not pdf.pages or not re.search(
            r"правила программы лояльности [«\"]мультибонус[»\"] банка втб",
            clean(pdf.pages[0].extract_text() or ""), re.I,
        ):
            return result
        pending = set(keys)
        for page in pdf.pages[:45]:
            content = clean(page.extract_text() or "").casefold()
            source = f"{VTB_CASHBACK_RULES}#page={page.page_number}"
            if "cashback_categories" in pending and (
                "предельное количество одновременно действующих категорий" in content
                and "стандартные" in content
            ):
                field, pattern = "cashback_categories", r"(\d{1,2})\s+категори[ийя]"
            elif "cashback_amount" in pending and (
                "предельный размер поощрения (в отчетном периоде)" in content
                and "начисленных в отчетном периоде" in content
            ):
                field, pattern = "cashback_amount", f"({COUNT})"
            else:
                continue
            for table in page.extract_tables():
                for row in table:
                    cells = [clean(cell) for cell in row if cell and clean(cell)]
                    if len(cells) < 2 or cells[0] != "«Мультикарта»":
                        continue
                    match = re.fullmatch(pattern, cells[1], re.I)
                    if not match:
                        continue
                    fragment = f"Правила «Мультибонус», стр. {page.page_number}. «Мультикарта»: {cells[1]}."
                    value = (
                        evidence(f"{match[1]} на стандартных условиях", fragment)
                        if field == "cashback_categories"
                        else cashback_size("", f"до {match[1]} ₽ за отчётный период", fragment)
                    )
                    update_from_source(result, {field: value}, source)
                    pending.discard(field)
                    break
                if field not in pending:
                    break
            if not pending:
                break
    return result


def update_from_source(result, values, url):
    if values:
        result["cells"].update({key: {**value, "source": url} for key, value in values.items()})
        result["sources"] = distinct([*result["sources"], url])
    return result


def complete_published_tariffs(bank_id, result, keys, now):
    if not TARIFF_KEYS.intersection(keys):
        return result
    bank = BANKS[bank_id]
    directory = VTB_TARIFF_INDEX if bank_id == "vtb" else ALFA_TARIFF_INDEX
    _, headers, data = verified_fetch(bank, directory, headers=PUBLIC_SITE_HEADERS)
    if headers.get("content-type", "").split(";", 1)[0].lower() != "text/html":
        return result
    document_bank = bank if bank_id == "vtb" else replace(bank, domains=(*bank.domains, "alfabank.servicecdn.ru"))
    publication = select_publication(
        data, directory, now.date(), bank_id, lambda url: allowed_url(url, document_bank),
    )
    if bank_id == "vtb" and "service" in keys:
        service = re.search(
            rf"комиссии за обслуживание дебетовой карты\s+пакет услуг [«\"]мультикарта[»\"]\s+"
            rf"обслуживание карты\s+({PRICE})\s+независимо от суммы покупок",
            visible_html(data), re.I,
        )
        if service:
            update_from_source(result, {"service": evidence(f"{service[1]} за обслуживание карты", service[0])}, directory)
    if publication is None or (bank_id == "vtb" and "issue" not in keys):
        return result
    file_url = publication.url
    try:
        _, _, document = verified_fetch(document_bank, file_url, headers=PUBLIC_SITE_HEADERS)
    except (TimeoutError, URLError) as exc:
        path = urlsplit(file_url).path
        if (bank_id != "vtb" or not path.startswith("/media-files/vtb.ru/")
                or not is_source_timeout(exc)):
            raise
        file_url = urljoin("https://rabota.vtb.ru", path)
        _, _, document = verified_fetch(document_bank, file_url, headers=PUBLIC_SITE_HEADERS)
    if bank_id == "vtb" and document.startswith(b"PK"):
        issue = vtb_package_issue(document, publication)
        return update_from_source(result, {"issue": evidence(*issue)} if issue else {}, file_url)
    if bank_id == "alfa" and document.startswith(b"%PDF"):
        values, source = alfa_card_fees(document, publication)
        return update_from_source(result, {key: evidence(*fee) for key, fee in values.items() if key in keys}, source)
    return result


def complete_tbank_cashback(bank, result, keys):
    if not CASHBACK_KEYS.intersection(keys):
        return result
    _, headers, data = verified_fetch(bank, TBANK_CASHBACK_HELP)
    if headers.get("content-type", "").split(";", 1)[0].lower() != "text/html":
        return result
    return update_from_source(result, tbank_cashback_values(data, keys), TBANK_CASHBACK_HELP)


def complete_program_cashback(bank_id, result, keys, now):
    if not CASHBACK_KEYS.intersection(keys):
        return result
    bank = BANKS[bank_id]
    if bank_id == "tbank":
        return complete_tbank_cashback(bank, result, keys)
    if bank_id == "sber":
        _, _, data = verified_fetch(bank, SBER_CASHBACK_RULES)
        if data.startswith(b"%PDF"):
            values, source = sber_cashback_values(data, keys, now)
            return update_from_source(result, values, source)
        return result
    source = VTB_CASHBACK_PROGRAM if bank_id == "vtb" else ALFA_CASHBACK_PROGRAM
    try:
        _, headers, data = verified_fetch(bank, source, headers=PUBLIC_SITE_HEADERS)
    except (TimeoutError, URLError) as exc:
        if bank_id != "vtb" or not is_source_timeout(exc):
            raise
        logger.warning("Тайм-аут при подключении к %s, проверяем Правила «Мультибонус»", source)
        return complete_vtb_cashback_document(bank, result, CASHBACK_KEYS.intersection(keys))
    if headers.get("content-type", "").split(";", 1)[0].lower() != "text/html":
        return result
    values = {key: value for key, value in program_cashback_values(bank_id, visible_html(data)).items() if key in keys}
    update_from_source(result, values, source)
    if bank_id == "vtb" and "cashback_amount" in keys and result["cells"]["cashback_amount"]["status"] != "confirmed":
        _, headers, landing = verified_fetch(bank, bank.url, headers=PUBLIC_SITE_HEADERS)
        if headers.get("content-type", "").split(";", 1)[0].lower() == "text/html":
            page = Snapshot(bank.url, visible_html(landing))
            confirmed = extract_landing_cashback(page)
            if confirmed:
                update_from_source(result, confirmed, bank.url)
    return result


async def read_pdf(context, bank, url, verified):
    if verified:
        _, _, data = await asyncio.to_thread(verified_fetch, bank, url)
    else:
        response = await context.request.get(url, timeout=7_000, max_redirects=0)
        if not response.ok or not allowed_url(response.url, bank):
            return None
        content_length = response.headers.get("content-length", "")
        if content_length.isdigit() and int(content_length) > 5_000_000:
            return None
        data = await response.body()
    if not data.startswith(b"%PDF") or len(data) > 5_000_000:
        return None
    return Snapshot(url, (await asyncio.to_thread(pdf_text, data))[:180_000])


def missing_result(bank, keys, issue="Сайт банка недоступен"):
    return {"cells": {key: {**UNAVAILABLE} for key in keys}, "sources": [bank.url], "issue": issue}


async def collect_bank(browser, bank, keys, now):
    from playwright.async_api import TimeoutError as BrowserTimeoutError

    context = await browser.new_context(locale="ru-RU", service_workers="block")
    use_verified_transport = False
    connections = asyncio.Semaphore(4)
    remaining_resources = 18

    async def route_request(route):
        nonlocal remaining_resources
        req = route.request
        if not allowed_url(req.url, bank) or req.resource_type in {"font", "media", "image"}:
            await route.abort()
            return
        if not use_verified_transport:
            await route.continue_()
            return
        if req.resource_type != "document":
            if remaining_resources <= 0:
                await route.abort()
                return
            remaining_resources -= 1
        allowed = {"accept", "accept-language", "user-agent"}
        headers = {k: v for k, v in req.headers.items() if k in allowed}
        try:
            async with connections:
                status, received, body = await asyncio.to_thread(
                    verified_fetch, bank, req.url, req.method, headers,
                )
        except HTTPError as exc:
            if 400 <= exc.code <= 599:
                await route.fulfill(status=exc.code, body="")
            else:
                await route.abort()
            return
        except (ValueError, OSError) as exc:
            if req.resource_type == "document":
                logger.warning("Ошибка HTTPS документа %s: %s", bank.name, getattr(exc, "reason", exc))
            await route.abort()
            return
        await route.fulfill(status=status, headers=received, body=body)

    await context.route("**/*", route_request)
    try:
        try:
            landing = await read_html(context, bank, bank.url)
        except BrowserTimeoutError:
            logger.warning("Тайм-аут при открытии %s", bank.url)
            return missing_result(bank, keys, "Истекло время ожидания ответа от сайта банка")
        except SourceHTTPError as exc:
            return missing_result(bank, keys, str(exc))
        except Exception as exc:
            if "ERR_CERT" not in str(exc):
                logger.warning("Не удалось открыть посадочную страницу %s: %s", bank.name, exc)
                return missing_result(bank, keys)
            use_verified_transport = True
            try:
                landing = await read_html(context, bank, bank.url)
            except SourceHTTPError as exc:
                return missing_result(bank, keys, str(exc))
            except Exception:
                return missing_result(bank, keys, "Не удалось загрузить страницу по HTTPS")
        page_text = clean(landing.text)
        if "проблема при открытии сайта Сбербанка" in page_text and "сертификат" in page_text:
            return missing_result(bank, keys, "Сайт вернул служебную страницу с предупреждением о сертификатах")
        if not re.search(bank.product_pattern, page_text, re.I):
            return {"cells": {key: {**MISSING} for key in keys}, "sources": [landing.url],
                    "issue": "Не удалось прочитать страницу продукта"}
        cells = extract(landing, keys, now)
        links = document_links(landing, bank, set(keys) - cells.keys())
        sources = [landing.url]
        for url in links:
            missing = set(keys) - cells.keys()
            if not missing:
                break
            try:
                path = urlsplit(url).path.lower()
                page = await (
                    read_pdf(context, bank, url, use_verified_transport)
                    if path.endswith(".pdf") or path.rstrip("/").endswith("/download")
                    else read_html(context, bank, url)
                )
                if not page:
                    continue
                matches_card = re.search(bank.product_pattern, clean(page.text), re.I)
                if not matches_card:
                    continue
                found = extract(page, missing, now)
                if found:
                    cells.update(found)
                    sources.append(page.url)
            except Exception:
                continue
        return {"cells": {key: cells.get(key, {**MISSING}) for key in keys},
                "sources": distinct(sources), "issue": ""}
    finally:
        await context.close()


async def collect_direct_sources(bank_id, keys, now):
    bank = BANKS[bank_id]
    result = missing_result(bank, keys, "")
    try:
        if bank_id == "sber":
            result = await asyncio.to_thread(complete_sber_tariffs, bank, result, keys, now)
        elif bank_id == "tbank":
            result = await asyncio.to_thread(complete_tbank_tariffs, bank, result, keys)
        else:
            result = await asyncio.to_thread(complete_published_tariffs, bank_id, result, keys, now)
    except HTTPError as exc:
        logger.warning("Источник тарифов %s вернул HTTP %s", bank.name, exc.code)
    except (TimeoutError, URLError) as exc:
        logger.warning("Не удалось подключиться к источнику тарифов %s: %s", bank.name, exc)
        if is_source_timeout(exc):
            result["issue"] = "Истекло время ожидания ответа от источника тарифов"
    except Exception:
        logger.exception("Не удалось прочитать тарифы %s", bank.name)

    try:
        return await asyncio.to_thread(complete_program_cashback, bank_id, result, keys, now)
    except HTTPError as exc:
        logger.warning("Источник кешбэка %s вернул HTTP %s", bank.name, exc.code)
    except (TimeoutError, URLError) as exc:
        logger.warning("Не удалось подключиться к источнику кешбэка %s: %s", bank.name, exc)
        if is_source_timeout(exc) and not result["issue"]:
            result["issue"] = "Истекло время ожидания ответа от источника кешбэка"
    except Exception:
        logger.exception("Не удалось прочитать условия кешбэка %s", bank.name)
    return result


def merge_cashback_amount(outcome, direct):
    key = "cashback_amount"
    initial = direct["cells"].get(key, {})
    page = outcome["cells"].get(key, {})
    if not initial.get("evidence") or page.get("status") == "confirmed":
        return
    if not page.get("evidence"):
        outcome["cells"][key] = initial
        return
    rate = page.get("rate") or initial.get("rate", "")
    limit = page.get("limit") or initial.get("limit", "")
    outcome["cells"][key] = {
        **cashback_size(rate, limit, f'{page["evidence"]} {initial["evidence"]}'),
        "source": page.get("source") or initial.get("source"),
    }


def fetch_banki_card(bank_id, today):
    card_id, slug, *_ = banki_catalog.PRODUCTS[bank_id]
    url = banki_catalog.catalog_card_url(card_id)
    try:
        _, _, data = verified_fetch(BANKI_RU, url, headers=PUBLIC_SITE_HEADERS)
    except HTTPError as exc:
        if exc.code not in {404, 410}:
            raise
    else:
        if card := banki_catalog.read_catalog_card(data, url, bank_id, today):
            return url, card
    _, _, listing = verified_fetch(BANKI_RU, f"{banki_catalog.CATALOG}{slug}/", headers=PUBLIC_SITE_HEADERS)
    if (candidate := banki_catalog.find_catalog_card(listing, bank_id)) and candidate != url:
        _, _, data = verified_fetch(BANKI_RU, candidate, headers=PUBLIC_SITE_HEADERS)
        if card := banki_catalog.read_catalog_card(data, candidate, bank_id, today):
            return candidate, card
    return None


def fill_from_banki(bank_id, outcome, today):
    pending = {
        key for key, cell in outcome["cells"].items()
        if cell["status"] == "unavailable" or (cell["status"] == "unconfirmed" and outcome["issue"])
    }
    if not pending.intersection(TARIFF_KEYS | CASHBACK_KEYS) or bank_id not in banki_catalog.PRODUCTS:
        return
    try:
        fetched = fetch_banki_card(bank_id, today)
        if not fetched:
            return
        url, (card, updated) = fetched
        terms = banki_catalog.product_terms(card, bank_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("Карточка Банки.ру для %s недоступна: %s", BANKS[bank_id].name, exc)
        return

    for key in pending.intersection(terms):
        term = terms[key]
        previous = outcome["cells"][key]
        if key == "cashback_amount":
            rate = previous.get("rate") or term["rate"]
            limit = previous.get("limit") or term["limit"]
            if (rate, limit) == (previous.get("rate", ""), previous.get("limit", "")):
                continue
            fragment = clean(f'{previous.get("evidence", "")} Банки.ру · {term["evidence"]}')
            cell = {**cashback_size(rate, limit, fragment), "source": previous.get("source") or url}
        else:
            cell = {**evidence(term["value"], term["evidence"]), "source": url}
        outcome["cells"][key] = {**cell, "catalog_bank": bank_id}
        outcome["fallback"] = {"url": url, "updated": updated, "product": card["cardName"]}


async def collect_live(bank_ids, keys, now):
    direct_banks = bank_ids if (TARIFF_KEYS | CASHBACK_KEYS).intersection(keys) else ()
    direct_results = dict(zip(direct_banks, await asyncio.gather(*(
        collect_direct_sources(bank_id, keys, now) for bank_id in direct_banks
    ))))
    confirmed = {
        bank_id: {key: cell for key, cell in result["cells"].items() if cell["status"] == "confirmed"}
        for bank_id, result in direct_results.items()
    }
    remaining = {
        bank_id: [key for key in keys if key not in confirmed.get(bank_id, {})]
        for bank_id in bank_ids
    }
    pending = [bank_id for bank_id in bank_ids if remaining[bank_id]]
    if not pending:
        return direct_results

    from playwright.async_api import Error, async_playwright

    options = {}
    if os.environ.get("MVP_BROWSER_CHANNEL"):
        options["channel"] = os.environ["MVP_BROWSER_CHANNEL"]
    if os.environ.get("MVP_CHROMIUM_SANDBOX") == "1":
        options["chromium_sandbox"] = True
    browser_limit = asyncio.Semaphore(2)
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(**options)
        except Error:
            logger.exception("Не удалось запустить браузер для проверки источников")
            page_results = {
                bank_id: missing_result(BANKS[bank_id], remaining[bank_id], "Не удалось запустить проверку сайта")
                for bank_id in pending
            }
        else:
            async def visit(bank_id):
                bank = BANKS[bank_id]
                selected = remaining[bank_id]
                async with browser_limit:
                    try:
                        return await asyncio.wait_for(collect_bank(browser, bank, selected, now), timeout=24)
                    except (TimeoutError, RuntimeError, Error):
                        return missing_result(bank, selected)

            try:
                page_results = dict(zip(pending, await asyncio.gather(*(visit(bank_id) for bank_id in pending))))
            finally:
                await browser.close()

    for bank_id in pending:
        outcome = page_results[bank_id]
        if bank_id in direct_results:
            outcome["cells"].update(confirmed[bank_id])
            merge_cashback_amount(outcome, direct_results[bank_id])
            outcome["sources"] = distinct(outcome["sources"] + direct_results[bank_id]["sources"])
            issue = direct_results[bank_id]["issue"]
            if issue and any(outcome["cells"][key]["status"] == "unavailable" for key in remaining[bank_id]):
                outcome["issue"] = issue
        direct_results[bank_id] = outcome
    await asyncio.gather(*(
        asyncio.to_thread(fill_from_banki, bank_id, direct_results[bank_id], now.date())
        for bank_id in pending
    ))
    return {bank_id: direct_results[bank_id] for bank_id in bank_ids}


def collect(bank_ids, keys, now):
    return asyncio.run(collect_live(bank_ids, keys, now))


if __name__ == "__main__":
    from zoneinfo import ZoneInfo

    parser = argparse.ArgumentParser(description="Проверка официальных страниц банков")
    bank_names = ", ".join(ACTIVE_BANKS)
    parser.add_argument("banks", nargs="*", metavar="BANK", help=bank_names)
    args = parser.parse_args()
    if not set(args.banks) <= ACTIVE_BANKS.keys():
        parser.error(f"Допустимые банки: {bank_names}")
    print(json.dumps(collect(args.banks or list(ACTIVE_BANKS), list(PARAMETERS),
                             datetime.now(ZoneInfo("Europe/Moscow"))),
                     ensure_ascii=False, indent=2))
