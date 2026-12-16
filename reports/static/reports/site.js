const form = document.querySelector("[data-report-form]");
if (form) {
    form.addEventListener("submit", (event) => {
        const error = form.querySelector("[data-form-error]");
        if (!form.querySelector('input[name="bank"]:checked') ||
                !form.querySelector('input[name="parameter"]:checked')) {
            event.preventDefault();
            error.textContent = "Выберите хотя бы один банк и один параметр.";
            error.hidden = false;
            return;
        }
        error.hidden = true;
        form.querySelector('button[type="submit"]').disabled = true;
    });
}

for (const toggle of document.querySelectorAll("[data-password-toggle]")) {
    const input = document.getElementById(toggle.getAttribute("aria-controls"));
    toggle.hidden = false;
    toggle.addEventListener("click", () => {
        const showPassword = input.type === "password";
        input.type = showPassword ? "text" : "password";
        toggle.setAttribute("aria-pressed", String(showPassword));
        toggle.setAttribute("aria-label", showPassword ? "Скрыть пароль" : "Показать пароль");
    });
}

const progress = document.querySelector("[data-progress]");
if (progress) {
    async function poll() {
        try {
            const response = await fetch(progress.dataset.progress, {cache: "no-store"});
            if (response.redirected) {
                location.assign(response.url);
                return;
            }
            if (response.ok) {
                const data = await response.json();
                if (data.state === "saved" || data.state === "failed") {
                    location.reload();
                    return;
                }
                progress.querySelector("[data-progress-label]").textContent = data.label;
            }
        } catch {
            // A transient connection interruption will retry on the next poll.
        }
        window.setTimeout(poll, 1800);
    }
    window.setTimeout(poll, 900);
}

const exportForm = document.querySelector("[data-export]");
if (exportForm) {
    exportForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const button = exportForm.querySelector("button");
        const message = exportForm.querySelector("[role=status]");
        const link = exportForm.querySelector("a");
        if (button.disabled) return;
        button.disabled = true;
        button.textContent = "Выгружаем…";
        message.textContent = "";
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 45000);
        try {
            const response = await fetch(exportForm.action, {
                method: "POST", body: new FormData(exportForm), signal: controller.signal,
                mode: "same-origin"
            });
            if (!response.ok || response.redirected) throw new Error();
            const data = await response.json();
            if (!data.ok) throw new Error();
            link.href = data.url;
            link.hidden = false;
            button.style.display = "none";
            message.textContent = data.status === "export_duplicate"
                ? "Этот отчёт уже выгружен. " : "Отчёт выгружен. ";
            link.focus();
        } catch {
            button.disabled = false;
            button.textContent = "Повторить выгрузку";
            message.textContent = " Не удалось подтвердить выгрузку. Отчёт сохранён в «Сигнале».";
        } finally {
            clearTimeout(timer);
        }
    });
}
