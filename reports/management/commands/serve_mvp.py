import os
from pathlib import Path
from threading import Thread

from django.conf import settings
from django.core.management import BaseCommand, call_command
from django.core.wsgi import get_wsgi_application
from waitress import serve

from reports.services import work_forever


class Command(BaseCommand):
    help = "Запускает сайт и очередь отчётов в одном экземпляре."

    def add_arguments(self, parser):
        parser.add_argument("--host", default="127.0.0.1")
        parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))

    def handle(self, *args, **options):
        call_command("migrate", interactive=False)
        application = get_wsgi_application()
        assets = settings.BASE_DIR / "reports" / "static" / "reports"

        def static_or_site(environ, start_response):
            route = environ["PATH_INFO"]
            parts = {"/static/reports/site.css": ("site.css", "text/css; charset=utf-8"),
                     "/static/reports/site.js": ("site.js", "text/javascript; charset=utf-8")}
            if route in parts:
                name, kind = parts[route]
                data = Path(assets, name).read_bytes()
                start_response("200 OK", [("Content-Type", kind), ("Content-Length", str(len(data)))])
                return [data] if environ["REQUEST_METHOD"] != "HEAD" else []
            return application(environ, start_response)

        Thread(target=work_forever, daemon=True, name="reports").start()
        proxy = {"trusted_proxy": "*", "trusted_proxy_count": 1,
                 "trusted_proxy_headers": {"x-forwarded-proto"}} if settings.HTTPS else {}
        self.stdout.write(f"Сайт запущен на {options['host']}:{options['port']}")
        serve(static_or_site, host=options["host"], port=options["port"], threads=4, **proxy)
