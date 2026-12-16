from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import BooleanField
from django.db.models.expressions import RawSQL
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from card_sources import ACTIVE_BANKS, BANKS, PARAMETERS, REPORT_PARAMETER_LABELS
from .forms import HistoryFilter, PhoneForm, RegistrationForm
from .models import Report, ReportEvent
from .sheets import destination
from .services import DAILY_LIMIT, available, reserve


@never_cache
def register(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = RegistrationForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        data = form.cleaned_data
        try:
            user = get_user_model().objects.create_user(
                username=data["phone"], first_name=data["name"], password=data["password"],
            )
        except IntegrityError:
            form.add_error("phone", "Этот номер уже зарегистрирован.")
        else:
            login(request, user)
            return redirect("home")
    return render(request, "reports/auth.html", {"form": form, "register": True})


@never_cache
def sign_in(request):
    if request.user.is_authenticated:
        return redirect("home")
    form = PhoneForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        user = authenticate(request, username=form.cleaned_data["phone"],
                            password=form.cleaned_data["password"])
        if user is not None:
            login(request, user)
            return redirect("home")
        form.add_error(None, "Проверьте номер телефона и пароль.")
    return render(request, "reports/auth.html", {"form": form, "register": False})


@require_POST
def sign_out(request):
    logout(request)
    return redirect("login")


@never_cache
@login_required
def home(request):
    return render(request, "reports/home.html", {
        "banks": ACTIVE_BANKS, "parameters": PARAMETERS, "key": uuid4(),
        "default_banks": ("sber", "tbank"), "default_parameters": ("issue", "service"),
        "daily_limit": DAILY_LIMIT,
        "available": available(request.user, timezone.localdate()),
    })


def report_selection(job):
    return {
        "bank_names": [BANKS[bank_id].name for bank_id in job.bank_ids],
        "parameter_names": [REPORT_PARAMETER_LABELS[key] for key in job.parameters],
    }


def history_entry(job):
    parameters = set(job.parameters)
    if parameters and parameters <= {"cashback_categories", "cashback_amount"}:
        title = "Карты с кешбэком"
    elif "service" in parameters and parameters <= {"issue", "service"}:
        title = "Сравнение тарифов обслуживания"
    else:
        title = "Сравнение дебетовых карт"

    unavailable = sum(
        any(cell["status"] == "unavailable" for cell in bank["cells"].values())
        for bank in job.result.values()
    )
    fallback = any(bank.get("fallback") for bank in job.result.values())
    access_problem = any(bank.get("issue") for bank in job.result.values())
    incomplete = any(
        any(cell["status"] != "confirmed" for cell in bank["cells"].values())
        for bank in job.result.values()
    )
    status, tone = job.get_state_display(), "neutral"
    if job.state in {Report.State.SAVED, Report.State.FAILED} and unavailable:
        status, tone = f"Данные недоступны · {unavailable} из {len(job.bank_ids)}", "warning"
    elif job.state == Report.State.SAVED and fallback:
        status, tone = "Есть данные с Банки.ру", "warning"
    elif job.state == Report.State.SAVED and (incomplete or access_problem):
        status, tone = "Проверка с оговорками", "warning"
    elif job.state == Report.State.SAVED and job.result:
        status, tone = "Все данные подтверждены", "success"
    elif job.state == Report.State.FAILED:
        tone = "warning"
    return {"job": job, "title": title, "status": status, "tone": tone, **report_selection(job)}


@never_cache
@login_required
def history(request):
    reports = Report.objects.filter(owner=request.user, training=False).order_by("-created_at", "-pk")
    filters = HistoryFilter(request.GET)
    filters.is_valid()
    period = filters.cleaned_data.get("period")
    bank = filters.cleaned_data.get("bank")
    parameter = filters.cleaned_data.get("parameter")
    if period:
        reports = reports.filter(day__gte=timezone.localdate() - timedelta(days=int(period) - 1))
    if bank:
        reports = reports.filter(RawSQL(
            "EXISTS (SELECT 1 FROM json_each(bank_ids) WHERE value = %s)", (bank,), output_field=BooleanField(),
        ))
    if parameter:
        reports = reports.filter(RawSQL(
            "EXISTS (SELECT 1 FROM json_each(parameters) WHERE value = %s)",
            (parameter,), output_field=BooleanField(),
        ))
    page = Paginator(reports, 8).get_page(request.GET.get("page"))
    return render(request, "reports/history.html", {
        "entries": [history_entry(job) for job in page],
        "filters": filters, "page": page, "filtered": any((period, bank, parameter)),
    })


@login_required
@require_POST
def start_report(request):
    chosen_banks = request.POST.getlist("bank")
    chosen_parameters = request.POST.getlist("parameter")
    if not chosen_banks or not chosen_parameters:
        messages.error(request, "Выберите хотя бы один банк и один параметр.")
        return redirect("home")
    if not set(chosen_banks) <= ACTIVE_BANKS.keys() or not set(chosen_parameters) <= PARAMETERS.keys():
        messages.error(request, "Выберите банки и параметры из списка на странице.")
        return redirect("home")
    try:
        key = UUID(request.POST.get("key", ""))
    except ValueError:
        messages.error(request, "Обновите страницу перед запуском отчёта.")
        return redirect("home")
    day = timezone.localdate()
    job = reserve(
        request.user, day, key,
        [bank for bank in ACTIVE_BANKS if bank in chosen_banks],
        [param for param in PARAMETERS if param in chosen_parameters],
    )
    if job is None:
        if available(request.user, day):
            messages.error(request, "Обновите страницу перед запуском отчёта.")
        return redirect("home")
    return redirect("report", pk=job.pk)


@never_cache
@login_required
def report(request, pk):
    job = get_object_or_404(Report, pk=pk, owner=request.user, training=False)
    columns = [
        {"id": bank, "name": BANKS[bank].name, "product": BANKS[bank].product,
         "issue": job.result.get(bank, {}).get("issue", ""),
         "sources": job.result.get(bank, {}).get("sources", []),
         "fallback": job.result.get(bank, {}).get("fallback")}
        for bank in job.bank_ids
    ]
    rows = [
        (REPORT_PARAMETER_LABELS[key], [job.result.get(bank, {}).get("cells", {}).get(key)
                           for bank in job.bank_ids])
        for key in job.parameters
    ]
    return render(request, "reports/report.html", {
        "can_export": bool(destination(request.user)) and job.state == Report.State.SAVED,
        "job": job, "columns": columns, "rows": rows, **report_selection(job),
    })


@never_cache
@login_required
def report_status(request, pk):
    job = get_object_or_404(Report, pk=pk, owner=request.user, training=False)
    return JsonResponse({"state": job.state, "label": job.get_state_display()})


def metrics_for(owner):
    reports = Report.objects.filter(owner=owner, training=False)
    events = ReportEvent.objects.filter(report__in=reports, kind="report_saved")
    count = events.values("report_id").distinct().count()
    latest = reports.filter(state=Report.State.SAVED).order_by("-checked_at").first()
    confirmed = sum(
        cell["status"] == "confirmed"
        for bank in latest.result.values() for cell in bank["cells"].values()
    ) if latest else 0
    total = len(latest.bank_ids) * len(latest.parameters) if latest else 0
    return {
        "count": count, "confirmed": confirmed, "total": total,
        "percent": round(100 * confirmed / total) if total else None, "latest": latest,
        "sources": events.order_by("-happened_at")[:10],
    }


@never_cache
@login_required
def metrics(request):
    return render(request, "reports/metrics.html", metrics_for(request.user))
