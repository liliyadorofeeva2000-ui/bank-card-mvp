"""Find current bank publications and read card fees from their dated editions."""

import io
import re
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from zipfile import ZipFile


MONTHS = {
    name: index for index, name in enumerate(
        ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
         "сентября", "октября", "ноября", "декабря"), 1
    )
}


@dataclass(frozen=True)
class Publication:
    url: str
    effective: date


class DirectoryLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pending = None
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (href := dict(attrs).get("href")):
            self.pending = (href, [])

    def handle_data(self, data):
        if self.pending:
            self.pending[1].append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.pending:
            href, parts = self.pending
            self.items.append((href, normalized(" ".join(parts))))
            self.pending = None


def normalized(value):
    return " ".join(str(value).split()) if value is not None else ""


def effective_date(text):
    numeric = re.search(
        r"(?:действует\s+с|редакция\s+от)\s*[:\-]?\s*(\d{1,2})\.(\d{1,2})\.(\d{4})", text, re.I,
    )
    written = re.search(
        r"(?:действует\s+с|редакция\s+от)\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})", text, re.I,
    )
    try:
        if numeric:
            day, month, year = numeric.groups()
            return date(int(year), int(month), int(day))
        if written:
            day, month, year = written.groups()
            return date(int(year), MONTHS[month.casefold()], int(day))
    except (ValueError, KeyError):
        return None
    return None


def select_publication(data, directory, today, kind, is_allowed):
    parser = DirectoryLinks()
    parser.feed(data.decode("utf-8"))
    candidates = []
    for href, label in parser.items:
        url = urljoin(directory, href)
        path = urlsplit(url).path.lower()
        if not is_allowed(url) or "archive" in path or "архив" in label.casefold():
            continue
        if kind == "vtb":
            relevant = re.fullmatch(r"t_pbu(?:_[\d_]+)?\.xlsx", path.rsplit("/", 1)[-1]) and "по пакетам банковских услуг" in label.casefold()
        else:
            relevant = re.fullmatch(r"all_tariffs_u_[\d_]+\.pdf", path.rsplit("/", 1)[-1]) and "универсальной линейки карт" in label.casefold()
        effective = effective_date(label) if relevant else None
        if effective and effective <= today:
            candidates.append(Publication(url, effective))
    if not candidates:
        return None
    latest = max(item.effective for item in candidates)
    winners = {item for item in candidates if item.effective == latest}
    return next(iter(winners)) if len(winners) == 1 else None


def vtb_package_issue(data, publication):
    from openpyxl import load_workbook

    with ZipFile(io.BytesIO(data)) as archive:
        if sum(item.file_size for item in archive.infolist()) > 30_000_000:
            return None
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        if "Мультикарта" not in workbook.sheetnames:
            return None
        sheet = workbook["Мультикарта"]
        rows = [tuple(text for value in row if (text := normalized(value)))
                for row in sheet.iter_rows(max_row=55, max_col=14, values_only=True)]
        if not any("пакет банковских услуг мультикарта" in " ".join(row).casefold() for row in rows[:8]):
            return None
        edition = next((value for row in rows[:8] if (value := effective_date(" ".join(row)))), None)
        if edition != publication.effective:
            return None
        by_number = {row[0].removesuffix("."): " ".join(row[1:]) for row in rows if row}
        connection = by_number.get("1.1", "").casefold()
        included = by_number.get("4.1", "").casefold()
        standard = by_number.get("4.1.1", "")
        if ("подключение пакета банковских услуг" not in connection
                or "без взимания вознаграждения" not in connection
                or "включены в стоимость пакета банковских услуг" not in included
                or not re.match(r"мультикарта,", standard, re.I)
                or not re.search(r"\bдо\s+[1-9]\d?\s+карт", standard, re.I)):
            return None
        return ("0 ₽ в рамках пакета «Мультикарта»",
                f"Тарифный лист «Мультикарта» с {edition:%d.%m.%Y}, пп. 1.1, 4.1 и 4.1.1. "
                "Подключение пакета бесплатно. Выпуск основной карты включён в пакет.")
    finally:
        workbook.close()


def alfa_card_fees(data, publication):
    import pdfplumber

    with pdfplumber.open(io.BytesIO(data)) as document:
        cover = normalized(document.pages[0].extract_text()) if document.pages else ""
        if "универсальной линейки карт" not in cover.casefold() or effective_date(cover) != publication.effective:
            return {}, publication.url
        for index, page in enumerate(document.pages[:45]):
            if "1.1.1. ВЫПУСК И ОБСЛУЖИВАНИЕ РАСЧЕТНЫХ КАРТ" not in normalized(page.extract_text()).upper():
                continue
            if not any(re.search(r"^\s*Альфа[-‑]Карта с преимуществами Мир\s*$", cell, re.I | re.M)
                       for table in page.extract_tables() for row in table for cell in row if cell):
                continue
            tables = []
            for candidate in document.pages[index:index + 5]:
                for table in candidate.extract_tables():
                    tables.extend((candidate.page_number, row) for row in table)
            values = {}
            source = publication.url
            for row_index, (page_number, row) in enumerate(tables):
                if len(row) < 3 or normalized(row[0]) != "1.1.1.1." or not normalized(row[1]).startswith("Выпуск карты"):
                    continue
                fees = [normalized(value).casefold() for value in row[2:] if normalized(value)]
                if len(fees) >= 2 and all(value == "комиссия не установлена" for value in fees):
                    fragment = f"Универсальная линейка карт, редакция от {publication.effective:%d.%m.%Y}, п. 1.1.1.1. Выпуск: комиссия не установлена."
                    values["issue"] = ("0 ₽", fragment)
                    source = f"{publication.url}#page={page_number}"
                end = next((pos for pos in range(row_index + 1, len(tables))
                            if tables[pos][1] and normalized(tables[pos][1][0]) == "1.1.1.3."), None)
                section = tables[row_index + 1:end] if end is not None else []
                annual_for_standard_card = any(
                    len(details) >= 2 and re.search(
                        r"ежегодн.*обслужив.*альфа[-‑]карта с преимуществами мир(?:\b|$)",
                        normalized(details[1]), re.I,
                    )
                    for _, details in section
                )
                for _, service_row in section if not annual_for_standard_card else []:
                    if len(service_row) < 3 or not normalized(service_row[1]).casefold().startswith(
                        "ежемесячное обслуживание расчетной карты"
                    ):
                        continue
                    rates = [value.splitlines()[0].strip().casefold() for value in service_row[2:] if value and value.strip()]
                    if len(rates) >= 2 and all(rate == "комиссия не установлена" for rate in rates):
                        fragment = (f"Универсальная линейка карт, редакция от {publication.effective:%d.%m.%Y}, "
                                    "п. 1.1.1.2. Альфа-Карта с преимуществами Мир: ежемесячная комиссия не установлена.")
                        values["service"] = ("0 ₽ в месяц", fragment)
                    break
                return values, source
    return {}, publication.url
