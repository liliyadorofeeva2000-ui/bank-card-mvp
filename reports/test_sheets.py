import json
import os
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase, Client
from django.urls import reverse
from django.utils import timezone

from .models import Report


class SheetsTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(username="+70000000000")
        self.client.force_login(self.owner)
        self.job = Report.objects.create(
            id=uuid4(), owner=self.owner, day=timezone.localdate(), checked_at=timezone.now(),
            state="saved", bank_ids=["vtb"], parameters=["service"],
            result={"vtb": {"cells": {"service": {"value":"0 ₽","source":"https://example.org/"}}}})
        self.url = reverse("export_sheet", args=[self.job.pk])
        self.sheet = "https://docs.google.com/spreadsheets/d/demo/edit#gid=1"
        self.env = self.enterContext(patch.dict(os.environ, {
            "GOOGLE_SCRIPT_URL":"https://script.google.com/macros/s/test/exec",
            "GOOGLE_SCRIPT_SECRET":"x"*32,
            "GOOGLE_SHEET_TARGETS":json.dumps({self.owner.username:"demo"})}))
        self.http = self.enterContext(patch("reports.sheets.urlopen"))
        self.read = self.http.return_value.__enter__.return_value.read

    def reply(self, kind="export_success"):
        self.read.return_value = json.dumps(dict(ok=True, status=kind,
            report_id=str(self.job.pk), url=self.sheet)).encode()

    def test_export_and_repeat(self):
        self.assertContains(self.client.get(reverse("report", args=[self.job.pk])), "data-export")
        for kind in ("export_success","export_duplicate"):
            self.reply(kind)
            res = self.client.post(self.url, {"target":"other"})
            self.assertEqual(res.json(), {"ok":True,"status":kind,"url":self.sheet})
            self.assertTrue(self.job.events.filter(kind=kind).exists())
        data = json.loads(self.http.call_args.args[0].data)
        self.assertEqual(data["target"],"demo")
        self.assertNotIn(self.owner.username, str(data))
        self.assertEqual(data["parameters"][0]["sources"], ["https://example.org/"])
        self.assertEqual(data["parameters"][0]["values"], ["0 ₽"])
        self.assertEqual(Report.objects.count(),1)

    def test_failed_retry(self):
        self.http.side_effect = TimeoutError()
        self.assertEqual(self.client.post(self.url).status_code,502)
        self.http.side_effect = None
        self.read.return_value = b'<html>'
        self.assertEqual(self.client.post(self.url).status_code,502)
        self.sheet = "https://example.org/"
        self.reply()
        self.assertEqual(self.client.post(self.url).status_code,502)
        self.sheet = "https://docs.google.com/spreadsheets/d/demo/edit#gid=1"
        self.reply()
        self.assertTrue(self.client.post(self.url).json()["ok"])

    def test_permissions(self):
        self.assertEqual(self.client.get(self.url).status_code,405)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(client.post(self.url).status_code,403)
        self.client.force_login(get_user_model().objects.create_user(username="other"))
        self.assertEqual(self.client.post(self.url).status_code,404)
        self.client.logout()
        self.assertEqual(self.client.post(self.url).status_code,302)
        self.http.assert_not_called()

    def test_pilot_only(self):
        os.environ["GOOGLE_SHEET_TARGETS"] = "{}"
        self.assertEqual(self.client.post(self.url).status_code,403)
        self.assertNotContains(self.client.get(reverse("report", args=[self.job.pk])), "data-export")
        self.http.assert_not_called()

    def test_amvera_targets_without_quotes(self):
        os.environ["GOOGLE_SHEET_TARGETS"] = f"{self.owner.username[1:]}=demo,70000000001=p2"
        self.reply()
        self.assertContains(self.client.get(reverse("report", args=[self.job.pk])), "data-export")
        self.assertEqual(self.client.post(self.url).status_code, 200)
        self.assertEqual(json.loads(self.http.call_args.args[0].data)["target"], "demo")

    def test_amvera_targets_reject_invalid_or_duplicate_entries(self):
        number = self.owner.username[1:]
        for value in (f"{number}=demo,70000000001=demo", f"{number}=demo,{number}=p2",
                      f"{number}=demo,invalid=p2", f"{number}=demo,70000000001"):
            with self.subTest(value=value):
                os.environ["GOOGLE_SHEET_TARGETS"] = value
                self.assertEqual(self.client.post(self.url).status_code, 403)
        self.http.assert_not_called()

    def test_unfinished(self):
        Report.objects.update(state="running")
        self.assertEqual(self.client.post(self.url).status_code,404)
        self.http.assert_not_called()
