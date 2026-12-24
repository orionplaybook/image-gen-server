"""Requests sent under another site's name are refused, and nobody else's (hosts.py)."""

import logging

import pytest
from fastapi.testclient import TestClient

from imageserver.app import create_app
from imageserver.config import load_config

PATHS = ["/health", "/version", "/v1/models", "/mcp", "/nowhere", "/v1/uploads/some-secret"]


@pytest.mark.parametrize("path", PATHS)
def test_another_sites_name_is_refused_on_every_path(client, path):
    r = client.get(path, headers={"Host": "evil.example.com:8120"})
    assert (r.status_code, r.json()["error"]["code"]) == (421, "misdirected_request")
    assert "[server] allowed_hosts" in r.json()["error"]["message"]
    r = client.get(path, headers={"Origin": "https://evil.example.com"})
    assert (r.status_code, r.json()["error"]["code"]) == (403, "forbidden_origin")
    assert "[server] allowed_hosts" in r.json()["error"]["message"]


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.1:8120", "localhost:1", "LocalHost", "[::1]:8120", "[::1]",
                                  "host.docker.internal:8120", "Host.Docker.Internal", "relay", "my-relay_2:80"])
def test_names_of_this_mac_and_names_without_a_dot_pass(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 200
    assert client.get("/health", headers={"Host": host, "Origin": f"http://{host}"}).status_code == 200


@pytest.mark.parametrize("host", ["", " ", "a b", "localhost:", "localhost:123456", "localhost.", "localhost@evil.example.com",
                                  "localhost/x", "127.0.0.1.example.com", "[::2]", "[fe80::1]:8120", "192.0.2.9", "::1",
                                  "localhost, evil.example.com", "http://localhost"])
def test_malformed_and_foreign_hosts_are_refused(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 421


@pytest.mark.parametrize("origin", ["null", "", "localhost", "file://", "http://", "ftp://localhost", "http://localhost/x",
                                    "http://u@localhost", "http://[bad", "http://evil.example.com"])
def test_malformed_and_foreign_origins_are_refused(client, origin):
    assert client.get("/health", headers={"Origin": origin}).status_code == 403


def asgi_status(app, headers):
    """For what a well-behaved client never sends."""
    import anyio
    got = []

    async def send(m):
        got.append(m)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    scope = {"type": "http", "method": "GET", "path": "/health", "raw_path": b"/health", "query_string": b"",
             "headers": headers, "http_version": "1.1", "scheme": "http", "client": None, "server": None, "root_path": ""}
    anyio.run(app, scope, receive, send)
    return got[0]["status"]


def test_an_apps_page_is_not_told_to_change_a_setting_that_cannot_help(client):
    r = client.get("/health", headers={"Origin": "app://notes.example.com"})
    assert r.status_code == 403 and "allowed_hosts" not in r.json()["error"]["message"]


def test_no_host_two_hosts_and_a_second_origin(cfg):
    app = create_app(cfg)
    assert asgi_status(app, [(b"host", b"localhost")]) == 200
    assert asgi_status(app, []) == 421
    assert asgi_status(app, [(b"host", b"localhost"), (b"host", b"evil.example.com")]) == 421
    assert asgi_status(app, [(b"host", b"localhost"), (b"origin", b"http://localhost"),
                             (b"origin", b"http://evil.example.com")]) == 403


def test_refused_before_the_token_is_looked_at(client):
    r = client.get("/v1/models", headers={"Host": "evil.example.com", "Authorization": "Bearer wrong"})
    assert r.status_code == 421
    assert client.get("/v1/models", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/v1/models").status_code == 200


def test_one_log_line_with_control_characters_escaped_and_without_the_path(client, caplog):
    with caplog.at_level(logging.WARNING):
        client.get(PATHS[-1], headers={"Host": b"evil\x1b[31m\x85.example.com"})
    lines = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
    assert len(lines) == 1 and "\\x1b" in lines[0] and "\x1b" not in lines[0] and "\x85" not in lines[0]
    assert PATHS[-1] not in lines[0]


def with_server(cfg, lines):
    path = cfg.source[0]
    path.write_text(path.read_text().replace("[server]", "[server]\n" + lines, 1))
    return load_config(path)


def test_allowed_hosts_adds_names(cfg, made):
    cfg = with_server(cfg, 'allowed_hosts = ["Tool.Example.com", "fe80::1"]')
    with TestClient(create_app(cfg)) as c:
        for host in ("tool.example.com:443", "[fe80::1]:8120", "localhost", "host.docker.internal"):
            assert c.get("/health", headers={"Host": host, "Origin": f"https://{host}"}).status_code == 200
        assert c.get("/health", headers={"Host": "example.com"}).status_code == 421


@pytest.mark.parametrize("value", ['"tool.example.com"', "[1]", '["https://tool.example.com"]', '["a.example.com:1"]', '[""]', '["*"]'])
def test_a_wrong_allowed_hosts_is_named(cfg, value):
    with pytest.raises(ValueError, match="allowed_hosts"):
        with_server(cfg, f"allowed_hosts = {value}")


def test_listening_elsewhere_the_check_is_off_and_the_log_says_so(cfg, made, caplog):
    cfg = with_server(cfg, 'host = "0.0.0.0"')
    with caplog.at_level(logging.WARNING), TestClient(create_app(cfg)) as c:
        assert c.get("/health", headers={"Host": "mac.example.com", "Origin": "http://x.example.com"}).status_code == 200
    assert any("allowed_hosts" in r.getMessage() for r in caplog.records)


def test_listening_elsewhere_with_allowed_hosts_the_check_is_on(cfg, made):
    cfg = with_server(cfg, 'host = "0.0.0.0"\nallowed_hosts = ["mac.example.com"]')
    with TestClient(create_app(cfg)) as c:
        assert c.get("/health", headers={"Host": "mac.example.com"}).status_code == 200
        assert c.get("/health", headers={"Host": "evil.example.com"}).status_code == 421


@pytest.mark.parametrize("own, host", [("fd00::1", "[fd00::1]:80"), ("MyMac.Local", "mymac.local")])
def test_its_own_address_is_always_allowed(cfg, made, own, host):
    cfg = with_server(cfg, f'host = "{own}"\nallowed_hosts = ["other.example.com"]')
    with TestClient(create_app(cfg)) as c:
        assert c.get("/health", headers={"Host": host}).status_code == 200


def test_another_loopback_address_is_its_own_name(cfg, made):
    cfg = with_server(cfg, 'host = "127.0.0.2"')
    with TestClient(create_app(cfg)) as c:
        assert c.get("/health", headers={"Host": "127.0.0.2:8120"}).status_code == 200
