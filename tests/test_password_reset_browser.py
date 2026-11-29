"""The whole forgot-password workflow in a real browser (Chromium via Playwright) against the app in a local server: the link on the
sign-in page, the request form, the emailed link (local outbox), the new-password form, sign-in with the new password, and the
'already used' and 'invalid' link states. Desktop and phone widths."""
import email
import glob
import os
import re
import threading
import uuid

import pytest

playwright = pytest.importorskip("playwright.sync_api")

import app as app_module  # noqa: E402
from config import Config  # noqa: E402
from core import password_reset  # noqa: E402
from core.auth import register_user  # noqa: E402


@pytest.fixture()
def live(tmp_path, monkeypatch):
    from werkzeug.serving import make_server
    monkeypatch.setattr(Config, "PASSWORD_RESET_DELIVERY", "outbox")
    monkeypatch.setattr(Config, "PASSWORD_RESET_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setattr(Config, "PUBLIC_BASE_URL", "")
    monkeypatch.setattr(Config, "PRODUCTION", False)
    password_reset.limiter.clear()
    srv = make_server("127.0.0.1", 0, app_module.app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", tmp_path / "outbox"
    srv.shutdown()


@pytest.fixture()
def browser():
    with playwright.sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


def _link(outbox):
    path = sorted(glob.glob(os.path.join(str(outbox), "*.eml")))[-1]
    body = email.message_from_bytes(open(path, "rb").read()).get_payload(decode=True).decode()
    return re.search(r"(http://\S+/reset-password\?token=[A-Za-z0-9_\-]+)", body).group(1)


@pytest.mark.parametrize("viewport", [{"width": 1366, "height": 900}, {"width": 390, "height": 844}], ids=["desktop", "phone"])
def test_forgot_password_end_to_end(live, browser, viewport):
    base, outbox = live
    name = f"b_{uuid.uuid4().hex[:8]}"
    register_user(name, f"{name}@example.com", "password123")
    page = browser.new_context(viewport=viewport).new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    page.goto(base + "/login")
    page.get_by_role("link", name="Forgot password?").click()
    page.wait_for_url(re.compile(r"/forgot-password$"))
    assert page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.fill("#identifier", name)
    page.get_by_role("button", name="Send reset link").click()
    page.locator("#forgot-status.ok").wait_for()
    assert "If an account matches" in page.inner_text("#forgot-status")

    link = _link(outbox)
    page.goto(link)
    page.locator("#reset-form:not([hidden])").wait_for()
    assert "token=" not in page.url                       # removed from the address bar and history
    page.fill("#password", "Fresh-Passw0rd")
    page.fill("#password2", "Different-1")
    page.get_by_role("button", name="Change password").click()
    page.locator("#reset-status.err", has_text="do not match").wait_for()
    page.fill("#password2", "Fresh-Passw0rd")
    page.get_by_role("button", name="Change password").click()
    page.locator("#reset-status.ok").wait_for()
    assert "password has been changed" in page.inner_text("#reset-intro")

    page.get_by_role("link", name="Sign in").first.click()
    page.wait_for_url(re.compile(r"/login$"))
    page.fill("#identifier", name)
    page.fill("#password", "Fresh-Passw0rd")
    page.click("#login-form button[type=submit]")
    page.wait_for_url(re.compile(r"/(#.*)?$"))

    other = browser.new_context(viewport=viewport).new_page()
    other.goto(link)                                       # the same link a second time
    other.locator("#reset-intro", has_text="already been used").wait_for()
    assert other.locator("#reset-form").is_hidden()
    other.goto(base + "/reset-password?token=forged")
    other.locator("#reset-intro", has_text="not valid").wait_for()
    assert not errors, errors
