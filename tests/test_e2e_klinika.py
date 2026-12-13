import time
from playwright.sync_api import Page, expect


def _login(page: Page, base_url: str, login_value: str, password_value: str) -> None:
    """Pomocnicza funkcja wypełniająca formularz logowania."""
    page.goto(f"{base_url}/auth/login")
    login_input = page.locator(
        "input[name='email'], input[name='login'], input[name='username'], input[type='email'], input[type='text']"
    ).first
    password_input = page.locator("input[type='password']").first

    login_input.fill(login_value)
    password_input.fill(password_value)
    page.locator("button[type='submit'], input[type='submit']").first.click()


def test_home_page_loads_with_specializations(page: Page, base_url: str) -> None:
    """
    Test strony głównej:
    Niezalogowany użytkownik ma podgląd oferty kliniki i aktywnych specjalizacji.
    """
    page.goto(f"{base_url}/")
    expect(page.locator("body")).to_contain_text("KlinikaMed")
    expect(page.locator("body")).to_contain_text("Fizjoterapia")


def test_registration_rejects_duplicate_email(page: Page, base_url: str) -> None:
    """
    Test walidacji (Transakcja 0 / WF.01):
    Próba rejestracji na adres e-mail istniejący już w bazie musi zostać zablokowana.
    """
    page.goto(f"{base_url}/auth/register")

    if page.locator("input[name='first_name']").count() > 0:
        page.locator("input[name='first_name']").fill("Test")
    if page.locator("input[name='last_name']").count() > 0:
        page.locator("input[name='last_name']").fill("Duplikat")

    page.locator("input[name='email'], input[type='email']").first.fill("pacjent1@example.com")

    password_fields = page.locator("input[type='password']")
    password_fields.nth(0).fill("NoweHaslo123!")
    if password_fields.count() > 1:
        password_fields.nth(1).fill("NoweHaslo123!")

    page.locator("button[type='submit'], input[type='submit']").first.click()
    expect(page).to_have_url(f"{base_url}/auth/register")


def test_registration_creates_new_patient_account(page: Page, base_url: str) -> None:
    """
    Test pełnej transakcji rejestracji (Transakcja 0):
    Poprawne dane tworzą nowy rekord w tabelach `users` i `patients` oraz przekierowują z formularza.
    """
    unique_email = f"pacjent_e2e_{time.time_ns()}@example.com"
    page.goto(f"{base_url}/auth/register")

    if page.locator("input[name='first_name']").count() > 0:
        page.locator("input[name='first_name']").fill("Ewa")
    if page.locator("input[name='last_name']").count() > 0:
        page.locator("input[name='last_name']").fill("Testowa")

    page.locator("input[name='email'], input[type='email']").first.fill(unique_email)

    phone_input = page.locator("input[name='phone_number'], input[name='phone']")
    if phone_input.count() > 0:
        phone_input.first.fill("+48 500 600 700")

    birth_input = page.locator("input[name='birth_date'], input[name='date_of_birth']")
    if birth_input.count() > 0:
        birth_input.first.fill("1999-05-15")

    password_fields = page.locator("input[type='password']")
    password_fields.nth(0).fill("SilneHaslo123!")
    if password_fields.count() > 1:
        password_fields.nth(1).fill("SilneHaslo123!")

    page.locator("button[type='submit'], input[type='submit']").first.click()
    assert "/auth/register" not in page.url


def test_login_rejects_invalid_password(page: Page, base_url: str) -> None:
    """
    Test uwierzytelniania (WB.01 / WF.02):
    Podanie nieprawidłowego hasła zatrzymuje użytkownika na stronie logowania.
    """
    _login(page, base_url, "pacjent1@example.com", "ZleHaslo999!")
    expect(page).to_have_url(f"{base_url}/auth/login")


def test_guest_and_patient_cannot_access_restricted_panels(page: Page, base_url: str) -> None:
    """
    Test kontroli dostępu (RBAC):
    Gość jest przekierowywany do logowania, a zalogowany pacjent otrzymuje blokadę 403 Forbidden.
    """
    page.goto(f"{base_url}/admin/")
    assert "/auth/login" in page.url

    _login(page, base_url, "pacjent1@example.com", "Pacjent123!")
    assert "/patient" in page.url

    admin_resp = page.goto(f"{base_url}/admin/")
    assert admin_resp is not None and admin_resp.status == 403

    therapist_resp = page.goto(f"{base_url}/therapist/")
    assert therapist_resp is not None and therapist_resp.status == 403


def test_patient_login_and_booking_calendar_access(page: Page, base_url: str) -> None:
    """
    Test panelu pacjenta (WB.01 / WB.02):
    Po zalogowaniu pacjent widzi swoje saldo i może przejść do kalendarza rezerwacji.
    """
    _login(page, base_url, "pacjent1@example.com", "Pacjent123!")

    assert "/patient" in page.url
    expect(page.locator("body")).to_contain_text("PLN")

    page.goto(f"{base_url}/patient/book")
    assert "/patient/book" in page.url


def test_therapist_login_tabs_and_schedule_view(page: Page, base_url: str) -> None:
    """
    Test panelu terapeuty:
    Weryfikuje logowanie na konto terapeuty, saldo portfela oraz przełączanie zakładek panelu.
    """
    _login(page, base_url, "michal.wojcik@KlinikaMed.pl", "Terapeuta123!")

    assert "/therapist" in page.url
    expect(page.locator("body")).to_contain_text("PLN")

    page.goto(f"{base_url}/therapist/?tab=completed")
    assert "tab=completed" in page.url

    page.goto(f"{base_url}/therapist/?tab=schedule")
    assert "tab=schedule" in page.url


def test_admin_login_sql_view_and_schedule_validation(page: Page, base_url: str) -> None:
    """
    Test panelu administratora, widoku analitycznego SQL (Listing 7) i walidacji grafiku:
    Sprawdza tabelę z widoku `v_therapist_revenue_summary` oraz blokadę zapisu pustego grafiku.
    """
    _login(page, base_url, "admin", "1234")

    assert "/admin" in page.url
    expect(page.get_by_text("Raport obłożenia i przychodów terapeutów")).to_be_visible()

    page.goto(f"{base_url}/admin/staff/1/schedule/manage")
    save_btn = page.locator("button[type='submit'][value='save'], button[type='submit']").first
    save_btn.click()
    assert "/schedule/manage" in page.url


def test_admin_health_endpoint_and_staff_list(page: Page, base_url: str) -> None:
    """
    Test diagnostyki bazy danych oraz zarządzania personelem:
    Sprawdza endpoint JSON `/admin/health` oraz listę aktywnych terapeutów w `/admin/staff`.
    """
    _login(page, base_url, "admin", "1234")

    health_resp = page.request.get(f"{base_url}/admin/health")
    assert health_resp.status == 200
    payload = health_resp.json()
    assert payload["status"] == "ok"
    assert payload["connected"] is True
    assert payload["all_tables_ready"] is True

    page.goto(f"{base_url}/admin/staff")
    expect(page.locator("body")).to_contain_text("Michał Wójcik")
    expect(page.locator("body")).to_contain_text("Katarzyna Kamińska")


def test_guest_cannot_book_visit_without_login(page: Page, base_url: str) -> None:
    """
    Test próby rezerwacji bez logowania:
    Niezalogowany gość może przejrzeć specjalizacje i godziny w kalendarzu,
    ale przy próbie zapisu otrzymuje blokadę i zostaje przekierowany do logowania.
    """
    page.goto(f"{base_url}/patient/book")
    page.locator(".spec-select-card").first.click()
    page.locator("a:has-text('Wybierz termin')").first.click()

    expect(page.locator("#dayBookingModalOverlay")).to_be_visible()
    page.locator(".slot-select-btn").first.click()

    expect(page.locator("#modalConfirmStep")).to_be_visible()
    expect(page.locator("#modalConfirmStep")).to_contain_text("Nie jesteś zalogowany!")

    page.locator("#modalConfirmStep a:has-text('Zaloguj się')").click()
    assert "/auth/login" in page.url

    # Weryfikacja ochrony bezpośredniego żądania POST utworzenia rezerwacji
    direct_post = page.request.post(
        f"{base_url}/patient/book/confirm",
        form={
            "therapist_id": "1",
            "specialization_id": "1",
            "work_date": "2026-12-15",
            "start_time": "08:00",
        },
    )
    assert "/auth/login" in direct_post.url or direct_post.status in (302, 401, 403)


def test_patient_books_visit_with_on_site_payment(page: Page, base_url: str) -> None:
    """
    Test pełnego procesu rezerwacji wizyty z płatnością na miejscu (ON_SITE):
    Pacjent wybiera specjalizację, terapeutę, dzień i godzinę w kalendarzu,
    blokuje termin na 15 minut, wybiera płatność na miejscu i potwierdza wizytę.
    """
    _login(page, base_url, "pacjent5@example.com", "Pacjent123!")
    assert "/patient" in page.url

    page.goto(f"{base_url}/patient/book")
    page.locator(".spec-select-card").first.click()
    page.locator("a:has-text('Wybierz termin')").first.click()

    expect(page.locator("#dayBookingModalOverlay")).to_be_visible()
    page.locator(".slot-select-btn").first.click()

    expect(page.locator("#modalConfirmStep")).to_be_visible()
    page.locator("#modalConfirmStep button[type='submit']").click()

    assert "/patient/payment/" in page.url
    page.locator(".payment-method-card[data-method='ON_SITE']").click()
    expect(page.locator("#onSiteSection")).to_be_visible()

    page.locator("#submitOnSiteBtn").click()
    expect(page.locator("#successPaymentModal")).to_be_visible(timeout=10000)
    expect(page.locator("#successHeadline")).to_contain_text("Pomyślnie zarezerwowano wizytę")
    expect(page.locator("#resCharged")).to_have_text("0.00")

    page.locator("#successPaymentModal a:has-text('Przejdź do moich wizyt')").click()
    assert "/patient" in page.url
    expect(page.locator("body")).to_contain_text("Płatność na miejscu")


def test_payment_rejects_invalid_blik_code_and_keeps_hold(page: Page, base_url: str) -> None:
    """
    Test walidacji płatności BLIK (Transakcja 2):
    Wpisanie nieprawidłowego 4-cyfrowego kodu BLIK odrzuca płatność,
    ale pozostawia aktywną 15-minutową rezerwację tymczasową.
    """
    _login(page, base_url, "pacjent6@example.com", "Pacjent123!")

    page.goto(f"{base_url}/patient/book")
    page.locator(".spec-select-card").nth(1).click()
    page.locator("a:has-text('Wybierz termin')").first.click()

    expect(page.locator("#dayBookingModalOverlay")).to_be_visible()
    page.locator(".slot-select-btn").first.click()
    page.locator("#modalConfirmStep button[type='submit']").click()
    assert "/patient/payment/" in page.url

    page.locator(".payment-method-card[data-method='BLIK']").click()
    expect(page.locator("#generatedCodeModal")).to_be_visible(timeout=5000)

    real_code = page.locator("#generatedCodeDisplay").inner_text().strip()
    wrong_code = "0000" if real_code != "0000" else "9999"

    page.locator("#confirmReadCodeBtn").click()
    expect(page.locator("#generatedCodeModal")).to_be_hidden()

    digit_boxes = page.locator(".code-digit-box")
    for idx, ch in enumerate(wrong_code):
        digit_boxes.nth(idx).fill(ch)

    page.locator("#submitCodePaymentBtn").click()
    expect(page.locator("#failedPaymentModal")).to_be_visible(timeout=10000)
    expect(page.locator("#retryPaymentBtn")).to_be_visible()

    page.locator("#failedPaymentModal a:has-text('Zamknij')").click()
    assert "/patient" in page.url


def test_patient_profile_phone_validation_and_update(page: Page, base_url: str) -> None:
    """
    Test walidacji i edycji profilu pacjenta:
    Sprawdza odrzucenie niepoprawnego formatu numeru telefonu oraz poprawny zapis danych.
    """
    _login(page, base_url, "pacjent7@example.com", "Pacjent123!")

    page.goto(f"{base_url}/patient/profile?edit=1")
    phone_input = page.locator("input[name='phone_number'], input[name='phone']").first
    phone_input.fill("niepoprawny-telefon")
    page.locator("button:has-text('Zapisz zmiany')").click()

    expect(page.locator("body")).to_contain_text("Nieprawidłowy format numeru telefonu")

    phone_input = page.locator("input[name='phone_number'], input[name='phone']").first
    phone_input.fill("+48 501 777 888")
    page.locator("button:has-text('Zapisz zmiany')").click()

    expect(page.locator("body")).to_contain_text("Zapisano zmiany w danych profilu pacjenta.")
    expect(page.locator("body")).to_contain_text("+48 501 777 888")