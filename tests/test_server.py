"""Tests for RT server resolution: base URL, CA bundle, cookie file."""

from unittest.mock import MagicMock

import pytest
from requests import Response

from rt_tools import cli, server
from rt_tools.credentials import DEFAULT_COOKIE_FILE
from rt_tools.server import (
    CA_BUNDLE_ENV_VAR,
    DEFAULT_RT_URL,
    RT_URL_ENV_VAR,
    RTServer,
    normalize_url,
    resolve_server,
)
from rt_tools.session import RTSession

OTHER_URL = "https://rt-test.example.org"


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """Point the config file at a path the test can write."""
    path = tmp_path / "config.toml"
    monkeypatch.setattr(server, "CONFIG_FILE", path)
    return path


@pytest.fixture
def ca_bundle(tmp_path):
    path = tmp_path / "ca.pem"
    path.write_text("-----BEGIN CERTIFICATE-----\n")
    return path


# Command-line integration


def test_open_ticket_follows_rt_url_flag(monkeypatch):
    opened = []
    monkeypatch.setattr(cli.webbrowser, "open", opened.append)
    monkeypatch.setattr("sys.argv", ["open-ticket", "--rt-url", OTHER_URL, "7"])

    cli.open_ticket()

    assert opened == [f"{OTHER_URL}/Ticket/Display.html?id=7"]


def test_bad_rt_url_exits_cleanly(monkeypatch):
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: None)
    monkeypatch.setattr("sys.argv", ["open-ticket", "--rt-url", "rt.example.org", "7"])

    with pytest.raises(SystemExit, match="must be http"):
        cli.open_ticket()


# Base URL resolution order


def test_default_is_the_hgsc_server():
    resolved = resolve_server()

    assert resolved.base_url == "https://rt.hgsc.bcm.edu"
    assert resolved.verify.endswith("rt.hgsc.bcm.edu.pem")


def test_argument_beats_environment_and_config(monkeypatch, config_file):
    monkeypatch.setenv(RT_URL_ENV_VAR, "https://env.example.org")
    config_file.write_text('rt_url = "https://config.example.org"\n')

    assert resolve_server(OTHER_URL).base_url == OTHER_URL


def test_environment_beats_config(monkeypatch, config_file):
    monkeypatch.setenv(RT_URL_ENV_VAR, "https://env.example.org")
    config_file.write_text('rt_url = "https://config.example.org"\n')

    assert resolve_server().base_url == "https://env.example.org"


def test_config_beats_default(config_file):
    config_file.write_text('rt_url = "https://config.example.org"\n')

    assert resolve_server().base_url == "https://config.example.org"


def test_malformed_config_is_an_error(config_file):
    config_file.write_text("rt_url = \n")

    with pytest.raises(ValueError, match="config.toml"):
        resolve_server()


# CA bundle


def test_other_host_uses_system_trust_store():
    assert resolve_server(OTHER_URL).verify is True


def test_ca_bundle_from_environment(monkeypatch, ca_bundle):
    monkeypatch.setenv(CA_BUNDLE_ENV_VAR, str(ca_bundle))

    assert resolve_server(OTHER_URL).verify == str(ca_bundle)


def test_ca_bundle_from_config(config_file, ca_bundle):
    config_file.write_text(f'ca_bundle = "{ca_bundle}"\n')

    assert resolve_server().verify == str(ca_bundle)


def test_ca_bundle_argument_beats_environment_and_config(
    monkeypatch, config_file, ca_bundle, tmp_path
):
    other = tmp_path / "other.pem"
    other.write_text("-----BEGIN CERTIFICATE-----\n")
    monkeypatch.setenv(CA_BUNDLE_ENV_VAR, str(other))
    config_file.write_text(f'ca_bundle = "{other}"\n')

    assert resolve_server(OTHER_URL, str(ca_bundle)).verify == str(ca_bundle)


def test_ca_bundle_argument_overrides_bundled_pem_on_default_host(ca_bundle):
    assert resolve_server(None, str(ca_bundle)).verify == str(ca_bundle)


def test_environment_ca_bundle_beats_config(monkeypatch, config_file, ca_bundle):
    config_file.write_text('ca_bundle = "/nonexistent/config.pem"\n')
    monkeypatch.setenv(CA_BUNDLE_ENV_VAR, str(ca_bundle))

    assert resolve_server().verify == str(ca_bundle)


def test_ca_bundle_flag_reaches_the_server(monkeypatch, ca_bundle):
    monkeypatch.setattr(
        "sys.argv", ["dump-rest", "--rt-url", OTHER_URL, "--ca-bundle", str(ca_bundle)]
    )

    resolved = cli.server_from_args(cli.parse_dump_rest_arguments())

    assert resolved == RTServer(OTHER_URL, str(ca_bundle))


def test_missing_ca_bundle_argument_exits_cleanly(monkeypatch, tmp_path):
    absent = tmp_path / "absent.pem"
    monkeypatch.setattr("sys.argv", ["dump-rest", "--ca-bundle", str(absent)])

    with pytest.raises(SystemExit, match="CA bundle not found"):
        cli.server_from_args(cli.parse_dump_rest_arguments())


def test_missing_ca_bundle_is_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv(CA_BUNDLE_ENV_VAR, str(tmp_path / "absent.pem"))

    with pytest.raises(ValueError, match="CA bundle not found"):
        resolve_server()


# URL normalization


@pytest.mark.parametrize(
    "url",
    [
        "https://rt.hgsc.bcm.edu",
        "https://rt.hgsc.bcm.edu/",
        "https://RT.hgsc.bcm.edu//",
        " https://rt.hgsc.bcm.edu ",
    ],
)
def test_spellings_of_the_default_are_the_default(url):
    assert normalize_url(url) == DEFAULT_RT_URL


def test_path_prefix_is_kept():
    assert normalize_url("https://example.org/rt/") == "https://example.org/rt"


@pytest.mark.parametrize(
    "url", ["rt.example.org", "ftp://rt.example.org", "https://", "https://h/?q=1"]
)
def test_unusable_urls_are_rejected(url):
    with pytest.raises(ValueError):
        normalize_url(url)


# RTServer


def test_server_urls():
    rt = RTServer("https://example.org/rt")

    assert rt.rest_url("ticket", "7") == "https://example.org/rt/REST/1.0/ticket/7"
    assert (
        rt.url("Search", "Results.html") == "https://example.org/rt/Search/Results.html"
    )
    assert rt.referer == "https://example.org/rt/"


def test_default_host_keeps_the_original_cookie_file():
    assert RTServer(DEFAULT_RT_URL).cookie_file == DEFAULT_COOKIE_FILE


def test_other_hosts_get_their_own_cookie_file():
    one = RTServer("https://rt-test.example.org:8443").cookie_file
    two = RTServer("https://rt-test.example.org/rt").cookie_file

    assert one.name == "cookies-rt-test.example.org_8443.txt"
    assert two.name == "cookies-rt-test.example.org_rt.txt"
    assert one.parent == DEFAULT_COOKIE_FILE.parent


def test_only_other_hosts_get_their_own_password_file():
    assert RTServer(DEFAULT_RT_URL).password_file is None
    path = RTServer(OTHER_URL).password_file
    assert path.name == "password-rt-test.example.org"
    assert path.parent == DEFAULT_COOKIE_FILE.parent


# RTSession follows the server


def test_session_uses_the_servers_cookie_file_and_trust(tmp_path, monkeypatch):
    monkeypatch.setattr(RTServer, "cookie_file", tmp_path / "jar.txt")

    session = RTSession(server=RTServer(OTHER_URL))

    assert session.cookies.filename == str(tmp_path / "jar.txt")
    assert session.verify is True


def test_session_asks_for_the_servers_own_password(tmp_path, monkeypatch):
    monkeypatch.setattr(RTServer, "cookie_file", tmp_path / "jar.txt")
    fetched = MagicMock(return_value="pw")
    monkeypatch.setattr("rt_tools.session.fetch_password", fetched)
    session = RTSession(server=RTServer(OTHER_URL))
    monkeypatch.setattr(session, "check_authorized", lambda: False)
    monkeypatch.setattr(session, "fetch_and_save_auth_cookie", MagicMock())

    session.authenticate()

    assert fetched.call_args.args[2] == RTServer(OTHER_URL).password_file


def test_writes_go_to_the_configured_host():
    session = MagicMock()
    session.server = RTServer(OTHER_URL)
    response = Response()
    response._content = b"RT/4.4.3 200 Ok\n\n# Ticket 1 created.\n"
    response.status_code = 200
    response.url = f"{OTHER_URL}/REST/1.0/ticket/new"
    session.post.return_value = response

    RTSession.post_rest(session, "ticket", "new", content="id: ticket/new\n")

    (url,) = session.post.call_args.args
    assert url == f"{OTHER_URL}/REST/1.0/ticket/new"
    assert session.post.call_args.kwargs["headers"] == {"Referer": f"{OTHER_URL}/"}
