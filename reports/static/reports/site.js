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
