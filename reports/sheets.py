"""Private pilot. Only the server selects the Apps Script destination."""
import json
import sys
import os
import re
from http.client import HTTPException
from urllib.request import Request, urlopen

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from card_sources import BANKS, REPORT_PARAMETER_LABELS
from .models import Report, ReportEvent



def destination(user):
    try:
        raw_targets = os.getenv("GOOGLE_SHEET_TARGETS", "").strip()
        if raw_targets.startswith("{"):
            targets = json.loads(raw_targets)
        else:
            targets = {}
            for entry in raw_targets.split(","):
                number, _, target = entry.strip().partition("=")
                phone = f"+{number}"
                if not re.fullmatch(r"\+[1-9][0-9]{9,14}", phone) or phone in targets:
                    return None
                targets[phone] = target
        if not isinstance(targets, dict) or not all(
            isinstance(t, str) and re.fullmatch("[a-z0-9_]{1,24}", t)
            for t in targets.values()
        ) or len(set(targets.values())) != len(targets):
            return None
        return targets.get(user.username)
    except ValueError:
        return None


def payload(job, target, secret):
    params = []
    for key in job.parameters:
        values, sources = [], []
        for bank in job.bank_ids:
            result = job.result.get(bank, {})
            cell = result.get("cells", {}).get(key) or {}
            values.append(cell.get("value") or None)
            source = cell.get("source")
            if not source and cell.get("catalog_bank"):
                source = (result.get("fallback") or {}).get("url")
            sources.append(source if source and source.startswith("https://") else None)
        params.append(dict(name=REPORT_PARAMETER_LABELS[key], values=values, sources=sources))
    return dict(secret=secret, target=target, report_id=str(job.pk),
                checked_at=timezone.localtime(job.checked_at).strftime("%d.%m.%Y %H:%M МСК"),
                banks=[BANKS[b].name for b in job.bank_ids], parameters=params)


def send(job, target):
    url = os.getenv("GOOGLE_SCRIPT_URL", "").strip()
    key = os.getenv("GOOGLE_SCRIPT_SECRET", "")
    if len(key) < 32 or not re.fullmatch("https://script[.]google[.]com/macros/s/[A-Za-z0-9_-]+/exec", url):
        raise ValueError("config")
    body = json.dumps(payload(job, target, key), ensure_ascii=False).encode()
    req = Request(url, data=body, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=25) as response:
        result = json.loads(response.read(16384))
    if not (isinstance(result, dict) and result.get("ok") is True
            and result.get("report_id") == str(job.pk)
            and result.get("status") in ("export_success", "export_duplicate")
            and isinstance(result.get("url"), str)
            and re.fullmatch(r"https://docs[.]google[.]com/spreadsheets/d/[\w-]+/edit#gid=[0-9]+", result["url"])):
        raise ValueError("response")
    return result["status"], result["url"]


def record(job, kind):
    # ReportEvent stores each kind once. Server logs retain individual attempts.
    print(f"sheets report={job.pk} event={kind}", file=sys.stderr, flush=True)
    ReportEvent.objects.get_or_create(report=job, kind=kind)


@never_cache
@login_required
@require_POST
def export(request, pk):
    job = get_object_or_404(Report, pk=pk, owner=request.user, training=False,
                            state=Report.State.SAVED)
    target = destination(request.user)
    if not target:
        return JsonResponse({"ok": False}, status=403)
    if not job.result or not job.checked_at:
        return JsonResponse({"ok": False}, status=409)
    record(job, "export_requested")
    try:
        kind, url = send(job, target)
    except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError) as exc:
        print(f"sheets report={job.pk} error={type(exc).__name__}", file=sys.stderr, flush=True)
        record(job, "export_failed")
        return JsonResponse({"ok": False}, status=502)
    record(job, kind)
    return JsonResponse({"ok": True, "status": kind, "url": url})
