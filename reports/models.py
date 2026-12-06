from django.conf import settings
from django.db import models


class Report(models.Model):
    class State(models.TextChoices):
        QUEUED = "queued", "В очереди"
        RUNNING = "running", "Проверяем источники"
        SAVED = "saved", "Сохранён"
        FAILED = "failed", "Не сформирован"

    id = models.UUIDField(primary_key=True, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    day = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    checked_at = models.DateTimeField(null=True)
    bank_ids = models.JSONField()
    parameters = models.JSONField()
    training = models.BooleanField(default=False)  # Identifies legacy records with sample data.
    state = models.CharField(max_length=8, choices=State, default=State.QUEUED)
    result = models.JSONField(default=dict)
    error = models.CharField(max_length=240, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["owner", "day", "state"]),
            models.Index(fields=["state", "created_at"]),
        ]


class ReportEvent(models.Model):
    report = models.ForeignKey(Report, on_delete=models.CASCADE, related_name="events")
    kind = models.CharField(max_length=20)
    happened_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["report", "kind"], name="one_event_per_report_kind"),
        ]
