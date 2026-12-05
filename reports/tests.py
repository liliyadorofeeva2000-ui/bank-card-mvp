from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from card_sources import BANKS, Snapshot, document_links, extract, missing_result
from .models import Report, ReportEvent
from .services import available, claim, finish, process, reserve
from .views import metrics_for


class ExtractionTests(TestCase):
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


class UserFlowTests(TestCase):
    def setUp(self):
        self.alice = get_user_model().objects.create_user("+79000000011", password="Local-Test-1!")
        self.client.force_login(self.alice)
        self.form = {"bank": ["vtb", "sber"], "parameter": ["issue"], "training": "1"}

    def submit(self, key=None, **changes):
        key = key or uuid4()
        response = self.client.post(reverse("start_report"), {**self.form, "key": key, **changes})
        return key, response

    def test_register_log_out_and_in(self):
        self.client.post(reverse("logout"))
        user = {"name": "Учебный пользователь", "phone": "8 (900) 000-00-12",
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
        process(claim())
        self.assertContains(self.client.get(reverse("report", args=[key])), "Отчёт сохранён")
        self.submit()
        self.submit()
        self.assertEqual(available(self.alice, timezone.localdate()), 0)
        self.assertRedirects(self.submit()[1], reverse("home"))
        self.assertEqual(Report.objects.count(), 3)
        self.assertEqual(self.client.get(reverse("report", args=[key])).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("report", args=[key])).status_code, 302)
        bob = get_user_model().objects.create_user("+79000000013", password="Local-Test-2!")
        self.client.force_login(bob)
        self.assertEqual(self.client.get(reverse("report", args=[key])).status_code, 404)
        self.assertEqual(available(bob, timezone.localdate()), 3)
        self.assertEqual(available(self.alice, timezone.localdate() + timedelta(days=1)), 3)

    def test_metrics_and_invalid_input(self):
        self.assertRedirects(self.submit(bank=[])[1], reverse("home"))
        self.assertRedirects(self.submit(parameter=["impossible"])[1], reverse("home"))
        self.assertEqual(Report.objects.count(), 0)
        self.submit()
        process(claim())
        m = metrics_for(self.alice, training=True)
        self.assertEqual((m["count"], m["confirmed"], m["total"]), (1, 2, 2))
        self.assertEqual(metrics_for(self.alice, training=False)["count"], 0)
        self.assertContains(self.client.get(reverse("metrics") + "?mode=training"), "2 из 2")
        self.assertEqual(ReportEvent.objects.filter(kind="report_saved").count(), 1)

    def test_failed_live_source_releases_slot(self):
        key, _ = self.submit(bank=["vtb"], training="0")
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
                return reserve(owner, day, uuid4(), ["alfa"], ["service"], False) is not None
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(reserve_slot, range(4)))
        self.assertEqual(sum(results), 3)
