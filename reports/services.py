import logging
import time
from datetime import timedelta

from django.db import OperationalError, close_old_connections, transaction
from django.utils import timezone

from card_sources import collect
from .models import Report, ReportEvent

DAILY_LIMIT = 3
TAKES_SLOT = [Report.State.QUEUED, Report.State.RUNNING, Report.State.SAVED]
logger = logging.getLogger(__name__)


def available(owner, day):
    used = Report.objects.filter(owner=owner, day=day, state__in=TAKES_SLOT, training=False).count()
    return max(0, DAILY_LIMIT - used)


@transaction.atomic
def reserve(owner, day, key, bank_ids, parameters):
    # SQLite's IMMEDIATE transaction serializes the quota check and insertion.
    existing = Report.objects.filter(pk=key).first()
    if existing is not None:
        return existing if existing.owner_id == owner.pk and not existing.training else None
    if available(owner, day) == 0:
        return None
    report = Report.objects.create(
        pk=key, owner=owner, day=day, bank_ids=bank_ids,
        parameters=parameters,
    )
    ReportEvent.objects.create(report=report, kind="report_requested")
    return report


@transaction.atomic
def claim():
    stale = timezone.now() - timedelta(minutes=5)
    Report.objects.filter(state=Report.State.RUNNING, updated_at__lt=stale, training=False).update(
        state=Report.State.FAILED, error="Проверка прервалась. Можно запустить новый отчёт.",
    )
    job = Report.objects.filter(state=Report.State.QUEUED, training=False).order_by("created_at").first()
    if job:
        job.state = Report.State.RUNNING
        job.save(update_fields=["state", "updated_at"])
    return job


@transaction.atomic
def finish(job, result, error="", checked_at=None):
    state = Report.State.FAILED if error else Report.State.SAVED
    changed = Report.objects.filter(pk=job.pk, state=Report.State.RUNNING).update(
        state=state, result=result, error=error, checked_at=checked_at,
        updated_at=timezone.now(),
    )
    if changed:
        ReportEvent.objects.create(
            report=job, kind="report_failed" if error else "report_saved",
        )


def process(job):
    checked_at = timezone.now()
    try:
        result = collect(job.bank_ids, job.parameters, timezone.localtime(checked_at))
        error = ""
        if all(all(cell["status"] == "unavailable" for cell in x["cells"].values())
               for x in result.values()):
            error = "Не удалось открыть выбранные источники. Попробуйте позже."
    except Exception:
        logger.exception("Ошибка сбора отчёта %s", job.pk)
        result, error = {}, "Не удалось запустить проверку источников. Попробуйте позже."
    for attempt in range(3):
        try:
            finish(job, result, error, checked_at)
            return
        except OperationalError:
            logger.warning("Повтор записи отчёта %s (%s)", job.pk, attempt + 1)
            time.sleep(attempt + 1)
    finish(job, result, "Не удалось сохранить отчёт. Можно повторить запуск.", checked_at)


def work_forever():
    while True:
        close_old_connections()
        try:
            job = claim()
            if job:
                process(job)
                continue
        except Exception:
            logger.exception("Ошибка обработчика отчётов")
        time.sleep(1)
