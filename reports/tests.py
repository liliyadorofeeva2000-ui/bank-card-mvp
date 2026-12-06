import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch
from urllib.error import URLError
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from card_sources import (BANKS, TBANK_TARIFF_HELP, VTB_CASHBACK_RULES, Snapshot, collect,
                          complete_program_cashback, complete_published_tariffs, complete_tbank_tariffs,
                          allowed_url, document_links, evidence, extract, missing_result, program_cashback_values,
                          tbank_cashback_values)
from tariff_documents import select_publication
from .models import Report, ReportEvent
from .services import available, claim, finish, process, reserve
from .views import metrics_for


class ExtractionTests(TestCase):
    def test_select_latest_effective_package_instead_of_future_or_other_tariffs(self):
        directory = "https://www.vtb.ru/tarify/chastnim-licam/"
        html = """
          <a href="/files/t_pbu.xlsx">По пакетам банковских услуг</a>
          <a href="/files/t_pbu_01_12_2026.xlsx">По пакетам банковских услуг. Действует с 01.12.2026</a>
          <a href="/files/t_pbu_05_12_2026.xlsx"><strong>По пакетам банковских услуг</strong> <span>Действует с 05.12.2026</span></a>
          <a href="/files/t_pbu_07_12_2026.xlsx">По пакетам банковских услуг. Действует с 07.12.2026</a>
          <a href="/files/t_karty_06_12_2026.xlsx">По банковским картам. Действует с 06.12.2026</a>
          <a href="/archive/t_pbu_06_12_2026.xlsx">По пакетам банковских услуг. Действует с 06.12.2026</a>
          <a href="https://example.org/t_pbu_06_12_2026.xlsx">По пакетам банковских услуг. Действует с 06.12.2026</a>
        """
        publication = select_publication(html.encode(), directory, date(2026, 12, 6), "vtb",
                                         lambda url: allowed_url(url, BANKS["vtb"]))
        self.assertEqual(publication.url, "https://www.vtb.ru/files/t_pbu_05_12_2026.xlsx")
        self.assertEqual(publication.effective, date(2026, 12, 5))

    def test_vtb_downloads_the_same_dated_tariff_from_its_document_host(self):
        primary = "https://www.vtb.ru/media-files/vtb.ru/t_pbu_05_12_2026.xlsx"
        mirror = primary.replace("www.vtb.ru", "rabota.vtb.ru", 1)
        directory = f'<a href="{primary}">По пакетам банковских услуг. Действует с 05.12.2026</a>'
        now = datetime(2026, 12, 6, tzinfo=ZoneInfo("Europe/Moscow"))
        with patch("card_sources.verified_fetch", side_effect=[
            (200, {"content-type": "text/html"}, directory.encode()),
            URLError(TimeoutError()),
            (200, {}, b"PK"),
        ]) as fetch, patch("card_sources.vtb_package_issue", return_value=("0 ₽", "Тариф ВТБ")) as parse:
            result = complete_published_tariffs(
                "vtb", missing_result(BANKS["vtb"], ["issue"]), ["issue"], now,
            )
        self.assertEqual([call.args[1] for call in fetch.call_args_list][1:], [primary, mirror])
        self.assertEqual(parse.call_args.args[1].effective, date(2026, 12, 5))
        self.assertEqual(result["cells"]["issue"]["source"], mirror)

    def test_vtb_loyalty_pdf_recovers_categories_and_cap_after_timeout(self):
        cover = Mock(page_number=1)
        cover.extract_text.return_value = "Правила программы лояльности «Мультибонус» Банка ВТБ"
        caps = Mock(page_number=25)
        caps.extract_text.return_value = (
            "Начисленных в Отчетном периоде. Предельный размер Поощрения (в Отчетном периоде)"
        )
        caps.extract_tables.return_value = [[["«Привилегия-Мультикарта»", "30 000"], ["«Мультикарта»", "3 000"]]]
        categories = Mock(page_number=27)
        categories.extract_text.return_value = (
            "Предельное количество одновременно действующих Категорий. Стандартные условия."
        )
        categories.extract_tables.return_value = [[["«Мультикарта»", "3 Категории", "Дополнительная 1 категория"]]]
        keys = ["cashback_categories", "cashback_amount"]
        with patch("card_sources.verified_fetch", side_effect=[
            URLError(TimeoutError()), (200, {}, b"%PDF"),
        ]) as fetch, patch("pdfplumber.open") as reader:
            reader.return_value.__enter__.return_value.pages = [cover, caps, categories]
            result = complete_program_cashback("vtb", missing_result(BANKS["vtb"], keys), keys, timezone.now())
        self.assertEqual(fetch.call_args.args[1], VTB_CASHBACK_RULES)
        self.assertEqual(result["cells"]["cashback_categories"]["value"], "3 на стандартных условиях")
        amount = result["cells"]["cashback_amount"]
        self.assertEqual(amount["status"], "unconfirmed")
        self.assertEqual(amount["limit"], "до 3 000 ₽ за отчётный период")
        self.assertEqual(amount["source"], VTB_CASHBACK_RULES + "#page=25")

    def test_alfa_tariff_directory_uses_the_dated_universal_card_edition(self):
        directory = "https://alfabank.ru/retail/tariffs/"
        html = """
          <a href="/all_tariffs_u_04122026.pdf">Тарифы в рамках Универсальной линейки карт (редакция от 4 декабря 2026 года)</a>
          <a href="/all_tariffs_u_07122026.pdf">Тарифы в рамках Универсальной линейки карт (редакция от 7 декабря 2026 года)</a>
          <a href="/all_tariffs_premium_05122026.pdf">Тарифы Alfa Only (редакция от 5 декабря 2026 года)</a>
        """
        publication = select_publication(html.encode(), directory, date(2026, 12, 6), "alfa",
                                         lambda url: allowed_url(url, BANKS["alfa"]))
        self.assertEqual(publication.url, "https://alfabank.ru/all_tariffs_u_04122026.pdf")
        self.assertEqual(publication.effective, date(2026, 12, 4))

    def test_scoped_rules_use_explicit_values(self):
        snapshot = Snapshot(
            BANKS["tbank"].url,
            "Black\nПервичный выпуск основной карты\nБесплатно\nОбслуживание\n99 ₽ в месяц\n"
            "Бесплатно при выполнении условий\nВыберите 8 тематических коллекций",
            designs=["Графит", "Синий", "Графит"],
            headings=[
                ("Акция для новых держателей", "С 01.12.2026 по 31.12.2026"),
                ("Розыгрыш для держателей", "С 01.09.2026 по 10.09.2026"),
            ],
        )
        values = extract(snapshot, ("issue", "service", "offers", "designs"),
                         datetime(2026, 12, 5, tzinfo=ZoneInfo("Europe/Moscow")))
        self.assertEqual(values["issue"]["value"], "0 ₽")
        self.assertIn("99 ₽", values["service"]["value"])
        self.assertIn("31.12.2026", values["offers"]["value"])
        self.assertNotIn("Розыгрыш", values["offers"]["value"])
        self.assertEqual(values["designs"]["value"], "2")

    def test_collections_and_unrelated_tariffs_are_not_extracted(self):
        bank = BANKS["vtb"]
        snapshot = Snapshot(bank.url, "Выберите цифровой дизайн карты из 8 коллекций",
                            links=[("Тарифы", "https://example.org/tariff.pdf"),
                                   ("Тарифы", "/legal/tariff.pdf")])
        self.assertEqual(extract(snapshot, ("designs",), timezone.now()), {})
        self.assertEqual(document_links(snapshot, bank, {"issue"}),
                         ["https://www.vtb.ru/legal/tariff.pdf"])

    def test_tbank_tariff_help_confirms_only_supported_missing_values(self):
        faq = {"@graph": [{"@type": "FAQPage", "mainEntity": [
            {"name": "Сколько стоит выпуск и доставка дебетовой карты Т-Банка?",
             "acceptedAnswer": {"text": "<p>Выпустим и привезем карту бесплатно.</p>"}},
            {"name": "Сколько стоит обслуживание карты Black?",
             "acceptedAnswer": {"text": "<p><b>Обслуживание рублевого счета и всех привязанных "
                                        "к нему карт</b> — 99 ₽ за расчетный период или бесплатно.</p>"}},
        ]}]}
        document = f'<script type="application/ld+json">{json.dumps(faq)}</script>'.encode()
        bank = BANKS["tbank"]
        keys = ["issue", "service", "offers", "designs"]
        unavailable = missing_result(bank, keys)
        with patch("card_sources.verified_fetch", return_value=(200, {"content-type": "text/html"}, document)) as fetch:
            result = complete_tbank_tariffs(bank, unavailable, keys)
            fetch.assert_called_once_with(bank, TBANK_TARIFF_HELP)
        self.assertEqual(result["cells"]["issue"]["value"], "0 ₽")
        self.assertEqual(result["cells"]["service"]["value"], "99 ₽ за расчетный период или бесплатно")
        self.assertEqual(result["cells"]["designs"]["status"], "unavailable")
        self.assertEqual(result["cells"]["offers"]["status"], "unavailable")
        self.assertEqual(result["sources"], [bank.url, TBANK_TARIFF_HELP])

    def test_confirmed_tariff_comparison_does_not_launch_a_browser(self):
        banks = ["sber", "tbank"]
        keys = ["issue", "service"]
        outcomes = {
            bank_id: {
                "cells": {key: evidence("0 ₽", "Тестовый ответ банка") for key in keys},
                "sources": [BANKS[bank_id].url], "issue": "",
            }
            for bank_id in banks
        }
        with patch("card_sources.collect_direct_sources", side_effect=lambda bank_id, *_: outcomes[bank_id]), \
                patch("playwright.async_api.async_playwright") as browser:
            result = collect(banks, keys, timezone.now())
        browser.assert_not_called()
        self.assertEqual(result, outcomes)

    def test_cashback_uses_regular_card_limit_and_categories(self):
        faq = {"@graph": [{"@type": "FAQPage", "mainEntity": [
            {"name": "Как получать повышенный кэшбэк за покупки по карте Black?",
             "acceptedAnswer": {"text": "<p>В конце месяца выбирайте четыре категории.</p>"}},
            {"name": "Сколько кэшбэка можно получить за расчетный период?",
             "acceptedAnswer": {"text": "<p>Лимит кэшбэка — 3 000 ₽ за расчетный период"
                                        "<hint>Как считается период</hint>. По подписке — 30 000 ₽.</p>"}},
        ]}]}
        document = (f'<h1>Кэшбэк до 15% за обычные покупки</h1>'
                    f'<script type="application/ld+json">{json.dumps(faq)}</script>').encode()
        values = tbank_cashback_values(document, ["cashback_categories", "cashback_amount"])
        self.assertEqual(values["cashback_categories"]["value"], "4 на выбор в месяц")
        self.assertEqual(values["cashback_amount"]["value"], "до 15% · до 3 000 ₽ за расчётный период")

    def test_vtb_cashback_uses_standard_card_section(self):
        text = ("Кешбэк рублями до 3 000 ₽ в месяц. Карты под любые задачи. Дебетовая карта для жизни "
                "До 3 000 ₽ Кешбэк за покупки по карте 3 из 8 Категорий на выбор До 15% Кешбэк в категориях "
                "Оформить Подробнее. Зарплатная карта ВТБ 0 ₽. До 50% от партнёров.")
        values = program_cashback_values("vtb", text)
        self.assertEqual(values["cashback_categories"]["value"], "3 из 8")
        self.assertEqual(values["cashback_amount"]["value"], "До 15% · до 3 000 ₽ в месяц")

    def test_vtb_cashback_does_not_count_partner_discount_as_rate(self):
        text = ("Кешбэк рублями до 3 000 ₽ в месяц или до 30 000 ₽ в год. "
                "3 категории доступны клиенту на базовом уровне. Дебетовая карта для жизни "
                "До 6% на WB Скидка с картой ВТБ До 3 000 ₽ Кешбэк за покупки ежемесячно "
                "Оформить Подробнее. Зарплатная карта ВТБ.")
        values = program_cashback_values("vtb", text)
        self.assertEqual(values["cashback_categories"]["value"], "3 на базовом уровне")
        self.assertEqual(values["cashback_amount"]["status"], "unconfirmed")
        self.assertEqual(values["cashback_amount"]["value"], "Ставка не подтверждена · до 3 000 ₽ в месяц")


class UserFlowTests(TestCase):
    def setUp(self):
        self.alice = get_user_model().objects.create_user("+79000000011", password="Local-Test-1!")
        self.client.force_login(self.alice)
        self.form = {"bank": ["vtb", "sber"], "parameter": ["issue"]}

    def submit(self, key=None, **changes):
        key = key or uuid4()
        response = self.client.post(reverse("start_report"), {**self.form, "key": key, **changes})
        return key, response

    def process_success(self):
        result = {
            bank_id: {
                "cells": {"issue": evidence("0 ₽", "Тестовый ответ банка")},
                "sources": [BANKS[bank_id].url],
                "issue": "",
            }
            for bank_id in self.form["bank"]
        }
        with patch("reports.services.collect", return_value=result):
            process(claim())

    def test_register_log_out_and_in(self):
        self.client.post(reverse("logout"))
        user = {"name": "Тестовый пользователь", "phone": "8 (900) 000-00-12",
                "password": "Card-demo-password!"}
        self.assertRedirects(self.client.post(reverse("register"), user), reverse("home"))
        account = get_user_model().objects.get(username="+79000000012")
        self.assertNotEqual(account.password, user["password"])
        self.client.post(reverse("logout"))
        self.assertContains(self.client.post(reverse("login"), {**user, "password": "wrong"}),
                            "Проверьте номер телефона и пароль")
        self.assertContains(self.client.post(reverse("register"), user), "уже зарегистрирован")
        self.assertRedirects(self.client.post(reverse("login"), user), reverse("home"))

    def test_quota_idempotency_history_and_ownership(self):
        key, response = self.submit()
        self.assertRedirects(response, reverse("report", args=[key]))
        self.assertRedirects(self.submit(key)[1], reverse("report", args=[key]))
        pending = self.client.get(reverse("report", args=[key]))
        self.assertContains(pending, "ВТБ, Сбер")
        self.assertContains(pending, "Стоимость выпуска")
        self.process_success()
        self.assertContains(self.client.get(reverse("report", args=[key])), "Отчёт сохранён")
        history = self.client.get(reverse("history"))
        self.assertContains(history, reverse("report", args=[key]))
        self.assertContains(history, "ВТБ, Сбер")
        self.assertContains(history, "Стоимость выпуска")
        self.assertNotContains(history, "Сформировать отчёт")
        self.assertNotContains(history, 'href="/metrics/"')
        home = self.client.get(reverse("home"))
        self.assertNotContains(home, reverse("report", args=[key]))
        self.assertNotContains(home, 'href="/metrics/"')
        self.assertContains(home, "Сегодня доступно <strong>2 из 3</strong>")
        self.submit()
        self.submit()
        self.assertEqual(available(self.alice, timezone.localdate()), 0)
        rejected = self.submit()[1]
        self.assertRedirects(rejected, reverse("home"))
        exhausted = self.client.get(rejected.url)
        self.assertContains(exhausted, "Дневной лимит исчерпан")
        self.assertContains(exhausted, "00:00 МСК")
        self.assertContains(exhausted, 'type="submit" disabled')
        self.assertEqual(Report.objects.count(), 3)
        self.assertEqual(self.client.get(reverse("report", args=[key])).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("report", args=[key])).status_code, 302)
        self.assertEqual(self.client.get(reverse("history")).status_code, 302)
        bob = get_user_model().objects.create_user("+79000000013", password="Local-Test-2!")
        self.client.force_login(bob)
        self.assertEqual(self.client.get(reverse("report", args=[key])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("history")), reverse("report", args=[key]))
        self.assertContains(self.client.get(reverse("home")), "Сегодня доступно <strong>3 из 3</strong>")
        self.assertEqual(available(bob, timezone.localdate()), 3)
        self.assertEqual(available(self.alice, timezone.localdate() + timedelta(days=1)), 3)

    def test_metrics_and_invalid_input(self):
        self.assertRedirects(self.submit(bank=[])[1], reverse("home"))
        self.assertRedirects(self.submit(parameter=["impossible"])[1], reverse("home"))
        self.assertRedirects(self.submit(bank=["vtb", "alfa"])[1], reverse("home"))
        self.assertEqual(Report.objects.count(), 0)
        key, _ = self.submit(training="1")
        self.assertFalse(Report.objects.get(pk=key).training)
        self.process_success()
        m = metrics_for(self.alice)
        self.assertEqual((m["count"], m["confirmed"], m["total"]), (1, 2, 2))
        self.assertContains(self.client.get(reverse("metrics")), "2 из 2")
        self.assertEqual(ReportEvent.objects.filter(kind="report_saved").count(), 1)

    def test_example_stays_out_of_reports_and_quota(self):
        old_report = Report.objects.create(
            pk=uuid4(), owner=self.alice, day=timezone.localdate(),
            bank_ids=["vtb"], parameters=["issue"], training=True, state=Report.State.SAVED,
        )
        ReportEvent.objects.create(report=old_report, kind="report_saved")
        Report.objects.create(
            pk=uuid4(), owner=self.alice, day=timezone.localdate(),
            bank_ids=["vtb"], parameters=["issue"], training=True,
        )
        home = self.client.get(reverse("home"))
        self.assertContains(home, "Пример отчёта")
        self.assertContains(home, "проверки от 6 декабря 2026 года")
        self.assertNotContains(home, "Не удалось подтвердить")
        self.assertNotContains(home, "Источник недоступен")
        self.assertNotContains(home, 'name="training"')
        self.assertNotContains(self.client.get(reverse("history")), reverse("report", args=[old_report.pk]))
        for route in ("report", "report_status"):
            self.assertEqual(self.client.get(reverse(route, args=[old_report.pk])).status_code, 404)
        self.assertEqual(metrics_for(self.alice)["count"], 0)
        self.assertEqual(available(self.alice, timezone.localdate()), 3)
        self.assertIsNone(claim())

    def test_retired_bank_and_parameters_are_visible_in_old_reports_only(self):
        home = self.client.get(reverse("home"))
        self.assertContains(home, 'value="cashback_categories"')
        self.assertContains(home, 'value="cashback_amount"')
        self.assertNotContains(home, 'value="offers"')
        self.assertNotContains(home, 'value="designs"')
        self.assertNotContains(home, 'value="alfa"')
        old_report = Report.objects.create(
            pk=uuid4(), owner=self.alice, day=timezone.localdate(),
            bank_ids=["alfa"], parameters=["offers", "designs"], state=Report.State.SAVED,
            result={"alfa": missing_result(BANKS["alfa"], ["offers", "designs"])},
        )
        response = self.client.get(reverse("report", args=[old_report.pk]))
        self.assertContains(response, "Альфа-Банк")
        self.assertContains(response, "Акции")
        self.assertContains(response, "Количество дизайнов")
        history = self.client.get(reverse("history"))
        self.assertContains(history, "Альфа-Банк")
        self.assertContains(history, "Акции, Количество дизайнов")

    def test_failed_live_source_releases_slot(self):
        key, _ = self.submit(bank=["vtb"])
        with patch("reports.services.collect", return_value={"vtb": missing_result(BANKS["vtb"], ["issue"])}):
            process(claim())
        self.assertEqual(Report.objects.get(pk=key).state, Report.State.FAILED)
        self.assertEqual(available(self.alice, timezone.localdate()), 3)
        self.assertContains(self.client.get(reverse("report", args=[key])), "Источник недоступен")

    def test_save_rollback_does_not_count_as_saved(self):
        self.submit()
        job = claim()
        with patch("reports.services.ReportEvent.objects.create", side_effect=IntegrityErrorForTest):
            with self.assertRaises(IntegrityErrorForTest):
                finish(job, {"vtb": {}}, checked_at=timezone.now())
        job.refresh_from_db()
        self.assertEqual(job.state, Report.State.RUNNING)
        self.assertEqual(ReportEvent.objects.filter(kind="report_saved").count(), 0)
        finish(job, {}, "Ошибка сохранения")
        self.assertEqual(available(self.alice, timezone.localdate()), 3)


class IntegrityErrorForTest(Exception):
    pass


class ConcurrencyTests(TransactionTestCase):
    def test_parallel_fourth_submission_is_rejected(self):
        owner = get_user_model().objects.create_user("+79000000015", password="Local-Test-3!")
        day = timezone.localdate()

        def reserve_slot(_index):
            close_old_connections()
            try:
                return reserve(owner, day, uuid4(), ["alfa"], ["service"]) is not None
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(reserve_slot, range(4)))
        self.assertEqual(sum(results), 3)
