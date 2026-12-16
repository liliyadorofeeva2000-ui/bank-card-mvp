from django.http import HttpResponse
from django.urls import path

from reports import sheets, views


def health(request):
    return HttpResponse("ok", content_type="text/plain")


urlpatterns = [
    path("health/", health),
    path("", views.home, name="home"),
    path("register/", views.register, name="register"),
    path("login/", views.sign_in, name="login"),
    path("logout/", views.sign_out, name="logout"),
    path("reports/", views.history, name="history"),
    path("reports/new/", views.start_report, name="start_report"),
    path("reports/<uuid:pk>/", views.report, name="report"),
    path("reports/<uuid:pk>/export/", sheets.export, name="export_sheet"),
    path("reports/<uuid:pk>/status/", views.report_status, name="report_status"),
    path("metrics/", views.metrics, name="metrics"),
]
