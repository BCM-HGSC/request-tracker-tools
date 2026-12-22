"""create-ticket defaults Requestor to the sender when none is given (#30)."""

from unittest.mock import MagicMock

import pytest

from rt_tools import cli
from rt_tools.parser import parse_user_email
from rt_tools.session import (
    RTResponseData,
    RTResponseError,
    RTSession,
    fetch_user_email,
)
from rt_tools.writer import ticket_create_request

SENDER = "sender@example.org"

USER_PAYLOAD = b"""\
id: user/22
Name: jdoe
Password: ********
EmailAddress: sender@example.org
RealName: Jane Doe
Privileged: 1
Disabled: 0
"""


@pytest.fixture
def content_file(tmp_path):
    path = tmp_path / "ticket.txt"
    path.write_text("Queue: Submissions\nSubject: Hello\nText: Body\n")
    return path


@pytest.fixture
def rt(monkeypatch):
    """Stand in for RT: a session that is never opened for real."""
    session = MagicMock(spec=RTSession)
    session.user = "jdoe"
    session.__enter__.return_value = session
    opened = MagicMock(return_value=session)
    monkeypatch.setattr(cli, "open_session", opened)
    lookup = MagicMock(return_value=SENDER)
    monkeypatch.setattr(cli, "fetch_user_email", lookup)
    return opened, lookup


# create-ticket


def test_dry_run_shows_the_defaulted_requestor(monkeypatch, capsys, content_file, rt):
    opened, lookup = rt
    monkeypatch.setattr("sys.argv", ["create-ticket", "-n", str(content_file)])

    cli.create_ticket_cli()

    assert f"Requestor: {SENDER}" in capsys.readouterr().out
    assert lookup.call_args.args[1] == "jdoe"


def test_requestor_flag_wins_and_needs_no_lookup(monkeypatch, capsys, content_file, rt):
    opened, lookup = rt
    argv = ["create-ticket", "-n", "--requestor", "pi@example.org", str(content_file)]
    monkeypatch.setattr("sys.argv", argv)

    cli.create_ticket_cli()

    out = capsys.readouterr().out
    assert "Requestor: pi@example.org" in out
    assert SENDER not in out
    opened.assert_not_called()


def test_requestor_in_file_wins(monkeypatch, capsys, content_file, rt):
    opened, _ = rt
    content_file.write_text(content_file.read_text() + "Requestor: pi@example.org\n")
    monkeypatch.setattr("sys.argv", ["create-ticket", "-n", str(content_file)])

    cli.create_ticket_cli()

    assert "Requestor: pi@example.org" in capsys.readouterr().out
    opened.assert_not_called()


def test_failed_lookup_aborts_and_names_the_fix(monkeypatch, content_file, rt):
    _, lookup = rt
    lookup.side_effect = RTResponseError("RT has no email address for user 'jdoe'")
    monkeypatch.setattr("sys.argv", ["create-ticket", "-n", str(content_file)])

    with pytest.raises(SystemExit, match="--requestor"):
        cli.create_ticket_cli()


def test_missing_queue_fails_before_contacting_rt(monkeypatch, content_file, rt):
    opened, _ = rt
    content_file.write_text("Subject: Hello\n")
    monkeypatch.setattr("sys.argv", ["create-ticket", "-n", str(content_file)])

    with pytest.raises(SystemExit, match="Queue is required"):
        cli.create_ticket_cli()
    opened.assert_not_called()


def test_send_reuses_the_lookup_session(monkeypatch, content_file, rt):
    session = rt[0].return_value
    sent = MagicMock()
    sent.return_value.ok = True
    sent.return_value.message = "Ticket 1 created."
    monkeypatch.setattr(cli, "send", sent)
    monkeypatch.setattr("sys.argv", ["create-ticket", "-y", str(content_file)])

    cli.create_ticket_cli()

    assert rt[0].call_count == 1
    assert sent.call_args.args[0] is session
    assert f"Requestor: {SENDER}" in sent.call_args.args[1].content


# ticket_create_request


def test_default_requestor_fills_an_absent_field():
    request = ticket_create_request({"Queue": "Q"}, default_requestor=SENDER)

    assert f"Requestor: {SENDER}\n" in request.content


def test_default_requestor_fills_an_empty_field():
    request = ticket_create_request(
        {"Queue": "Q", "Requestor": ""}, default_requestor=SENDER
    )

    assert f"Requestor: {SENDER}\n" in request.content


def test_explicit_requestor_beats_the_default():
    fields = {"Queue": "Q", "Requestor": "pi@example.org"}

    request = ticket_create_request(fields, default_requestor=SENDER)

    assert SENDER not in request.content
    assert fields == {"Queue": "Q", "Requestor": "pi@example.org"}


@pytest.mark.parametrize("key", ["requestor", "REQUESTOR", "Requestors"])
def test_explicit_requestor_in_any_spelling_beats_the_default(key):
    request = ticket_create_request(
        {"Queue": "Q", key: "pi@example.org"}, default_requestor=SENDER
    )

    assert SENDER not in request.content


# fetch_user_email and parse_user_email


def test_fetch_user_email_reads_the_user_record():
    session = MagicMock(spec=RTSession)
    session.fetch_rest.return_value = _ok(USER_PAYLOAD)

    assert fetch_user_email(session, "jdoe") == SENDER
    assert session.fetch_rest.call_args.args == ("user", "jdoe")


def test_fetch_user_email_rejects_a_user_without_an_address():
    session = MagicMock(spec=RTSession)
    session.fetch_rest.return_value = _ok(b"id: user/22\nName: jdoe\nEmailAddress:\n")

    with pytest.raises(RTResponseError, match="no email address"):
        fetch_user_email(session, "jdoe")


def test_parse_user_email():
    assert parse_user_email(USER_PAYLOAD) == SENDER


def test_parse_user_email_without_a_user_record():
    assert parse_user_email(b"# No user named jdoe exists.\n") is None


def _ok(payload: bytes) -> RTResponseData:
    return RTResponseData(
        version="4.4.3", status_code=200, status_text="Ok", is_ok=True, payload=payload
    )
