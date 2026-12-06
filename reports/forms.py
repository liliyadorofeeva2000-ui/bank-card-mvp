import re

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password

from card_sources import BANKS, REPORT_PARAMETER_LABELS


def normalize_phone(value):
    number = re.sub(r"[\s()-]", "", value)
    if re.fullmatch(r"[78][0-9]{10}", number):
        number = "+7" + number[1:]
    if not re.fullmatch(r"\+[1-9][0-9]{9,14}", number):
        raise forms.ValidationError("Укажите телефон с кодом страны, например +7 900 000-00-00.")
    return number


class PhoneForm(forms.Form):
    phone = forms.CharField(label="Телефон", max_length=32, error_messages={"required": "Укажите телефон."},
                           widget=forms.TextInput(
        attrs={"type": "tel", "autocomplete": "username", "placeholder": "+7 900 000-00-00"},
    ))
    password = forms.CharField(label="Пароль", max_length=128, error_messages={"required": "Введите пароль."},
                              widget=forms.PasswordInput(
        attrs={"autocomplete": "current-password"},
    ))

    def clean_phone(self):
        return normalize_phone(self.cleaned_data["phone"])


class RegistrationForm(PhoneForm):
    name = forms.CharField(label="Имя", max_length=80, error_messages={"required": "Укажите имя."},
                          widget=forms.TextInput(
        attrs={"autocomplete": "given-name", "placeholder": "Ваше имя"},
    ))
    password = forms.CharField(
        label="Пароль", max_length=128, error_messages={"required": "Введите пароль."},
        help_text="Минимум 8 символов. Пароль не должен состоять только из цифр или быть распространённым.",
        widget=forms.PasswordInput(
            attrs={"autocomplete": "new-password", "placeholder": "От 8 символов"},
        ),
    )
    field_order = ["name", "phone", "password"]

    def clean_phone(self):
        phone = super().clean_phone()
        if get_user_model().objects.filter(username=phone).exists():
            raise forms.ValidationError("Этот номер уже зарегистрирован. Войдите в свою учётную запись.")
        return phone

    def clean_password(self):
        password = self.cleaned_data["password"]
        validate_password(password)
        return password


class HistoryFilter(forms.Form):
    period = forms.ChoiceField(label="Период", required=False, choices=[
        ("", "За всё время"), ("1", "Сегодня"), ("7", "Последние 7 дней"), ("30", "Последние 30 дней"),
    ])
    bank = forms.ChoiceField(label="Банк", required=False, choices=[
        ("", "Все банки"), *((bank_id, bank.name) for bank_id, bank in BANKS.items()),
    ])
    parameter = forms.ChoiceField(label="Параметр", required=False, choices=[
        ("", "Все параметры"), *REPORT_PARAMETER_LABELS.items(),
    ])
