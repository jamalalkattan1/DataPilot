"""The introduction video is not shipped in the repository: the sign-in and registration pages offer it only when
static/media/datapilot-intro.mp4 exists, and always show the original artwork (not images of unknown provenance)."""
import os

import pytest

from app import app

VIDEO = os.path.join(app.static_folder, "media", "datapilot-intro.mp4")


@pytest.mark.parametrize("path", ["/login", "/register"])
def test_auth_pages_hide_the_video_when_it_is_absent(path, monkeypatch):
    monkeypatch.setattr(os.path, "isfile", lambda p, _real=os.path.isfile: False if p == VIDEO else _real(p))
    html = app.test_client().get(path).get_data(as_text=True)
    assert "auth-video-open" not in html and "datapilot-intro.mp4" not in html
    assert "auth-art.svg" in html or "register-art.svg" in html
    assert "optical-plates" not in html


def test_login_page_offers_the_video_when_present(monkeypatch):
    monkeypatch.setattr(os.path, "isfile", lambda p, _real=os.path.isfile: True if p == VIDEO else _real(p))
    html = app.test_client().get("/login").get_data(as_text=True)
    assert "auth-video-open" in html and "datapilot-intro.mp4" in html


def test_branding_assets_exist():
    for name in ("datapilot-mark.svg", "conversation-mark.svg", "auth-art.svg", "register-art.svg"):
        assert os.path.isfile(os.path.join(app.static_folder, "images", name)), name
