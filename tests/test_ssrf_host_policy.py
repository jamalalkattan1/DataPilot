"""User-supplied database hosts cannot reach link-local / cloud-metadata addresses; an optional allow-list restricts hosts further."""
import pytest

from core import db_connector


@pytest.mark.parametrize("host", ["169.254.169.254", "169.254.0.1", "0.0.0.0", "100.100.100.200"])
def test_metadata_and_link_local_hosts_are_refused(host):
    with pytest.raises(db_connector.ConnectionError, match="blocked"):
        db_connector.connect("postgresql", host=host, port="5432", database="x", username="u", password="p")


def test_allow_list_restricts_hosts(monkeypatch):
    monkeypatch.setenv("DATAPILOT_DB_HOST_ALLOW", "10.0.0.0/8")
    with pytest.raises(db_connector.ConnectionError, match="not in the allowed"):
        db_connector.check_host_allowed("127.0.0.1")
    db_connector.check_host_allowed("10.1.2.3")


def test_deny_list_is_configurable(monkeypatch):
    monkeypatch.setenv("DATAPILOT_DB_HOST_DENY", "127.0.0.0/8")
    with pytest.raises(db_connector.ConnectionError):
        db_connector.check_host_allowed("localhost")
    monkeypatch.delenv("DATAPILOT_DB_HOST_DENY")
    db_connector.check_host_allowed("127.0.0.1")


def test_unresolvable_host_is_reported():
    with pytest.raises(db_connector.ConnectionError, match="resolve"):
        db_connector.check_host_allowed("no-such-host.invalid")
