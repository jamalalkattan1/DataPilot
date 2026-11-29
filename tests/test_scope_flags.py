"""P-33 / ADR-017 (D2 approved, D3 rejected): MySQL/MariaDB are unavailable by default but preserved; Dashboard and Insights stay."""
import pytest

from config import Config
from core import db_connector


@pytest.mark.parametrize("db_type", ["mysql", "mariadb"])
def test_legacy_engines_are_out_of_scope_by_default(db_type, monkeypatch):
    monkeypatch.setattr(Config, "LEGACY_ENGINES_ENABLED", False)
    assert db_type not in db_connector.enabled_db_types()
    with pytest.raises(db_connector.ConnectionError) as exc:
        db_connector.build_connection_url(db_type, host="127.0.0.1", port="3306", database="d", username="u", password="p")
    assert "outside DATAPILOT's currently supported database scope" in str(exc.value)
    assert "preserved" in str(exc.value)


@pytest.mark.parametrize("db_type", ["mysql", "mariadb"])
def test_legacy_engines_are_preserved_and_re_enabled_by_flag(db_type, monkeypatch):
    monkeypatch.setattr(Config, "LEGACY_ENGINES_ENABLED", True)
    assert db_type in db_connector.enabled_db_types()
    url = db_connector.build_connection_url(db_type, host="127.0.0.1", port="3306", database="d", username="u", password="p")
    assert url.startswith("mysql+pymysql://")
    assert db_type in db_connector.SUPPORTED_DB_TYPES  # implementation still registered


def test_in_scope_engines_unaffected(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "LEGACY_ENGINES_ENABLED", False)
    assert {"sqlite", "postgresql"} <= db_connector.enabled_db_types()
    assert db_connector.build_connection_url("postgresql", host="h", port="5432", database="d", username="u", password="p")
    assert db_connector.build_connection_url("sqlite", sqlite_path=str(tmp_path / "x.db")).startswith("sqlite:///")


def test_dashboard_and_insights_routes_stay_available():
    import app as dp_app
    rules = {r.rule for r in dp_app.app.url_map.iter_rules()}
    assert "/api/dashboard" in rules and "/api/insights" in rules


def test_ui_hides_legacy_options_unless_enabled(monkeypatch):
    import app as dp_app
    with dp_app.app.test_request_context("/"):
        from flask import render_template
        monkeypatch.setattr(Config, "LEGACY_ENGINES_ENABLED", False)
        html_off = render_template("index.html", app_name="x", username="u", legacy_engines=False)
        html_on = render_template("index.html", app_name="x", username="u", legacy_engines=True)
    assert 'value="mysql"' not in html_off and 'value="postgresql"' in html_off
    assert 'value="mysql"' in html_on and 'value="mariadb"' in html_on
