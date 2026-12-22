"""search-tickets filters by watcher and status across queues (#31)."""

from unittest.mock import MagicMock

import pytest

from rt_tools import cli
from rt_tools.cli import build_ticket_query
from rt_tools.session import RTResponseData, RTResponseError, RTSession

ME = "me@example.org"
KNOWN_QUEUES = ["General", "Managed File Transfer", "Submissions"]


@pytest.fixture
def rt(monkeypatch):
    """Stand in for RT, recording the query search-tickets sends."""
    session = MagicMock(spec=RTSession)
    session.user = "me"
    session.__enter__.return_value = session
    monkeypatch.setattr(cli, "open_session", MagicMock(return_value=session))
    lookup = MagicMock(return_value=ME)
    monkeypatch.setattr(cli, "fetch_user_email", lookup)
    queues = MagicMock(return_value=KNOWN_QUEUES)
    monkeypatch.setattr(cli, "fetch_queue_names", queues)
    search = MagicMock(
        return_value=RTResponseData(
            version="4.4.3",
            status_code=200,
            status_text="Ok",
            is_ok=True,
            payload=b"\nNo matching results.\n\n",
        )
    )
    monkeypatch.setattr(cli, "search_tickets", search)
    return lookup, queues, search


def run(monkeypatch, *argv: str) -> str:
    """Run search-tickets with the given arguments and return the query sent."""
    monkeypatch.setattr("sys.argv", ["search-tickets", *argv])
    cli.search_tickets_cli()
    return cli.search_tickets.call_args.args[1]


# Command line


def test_mine_open_spans_every_queue(monkeypatch, rt):
    lookup, queues, _ = rt

    query = run(monkeypatch, "--mine", "--open")

    assert query == f"( Requestor = '{ME}' ) AND ( Status = '__Active__' )"
    assert lookup.call_args.args[1] == "me"
    queues.assert_not_called()


def test_queue_still_narrows_a_watcher_search(monkeypatch, rt):
    query = run(monkeypatch, "--mine", "--queue", "sub")

    assert query == f"( Queue = 'Submissions' ) AND ( Requestor = '{ME}' )"


def test_without_a_watcher_the_default_queues_remain(monkeypatch, rt):
    query = run(monkeypatch, "--open")

    assert query.startswith(
        "( Queue = 'Managed File Transfer' OR Queue = 'Submissions' )"
    )


def test_mine_adds_to_explicit_requestors(monkeypatch, rt):
    query = run(monkeypatch, "--requestor", "pi@example.org", "--mine")

    assert query == f"( Requestor = 'pi@example.org' OR Requestor = '{ME}' )"


def test_requestor_alone_needs_no_lookup(monkeypatch, rt):
    lookup, _, _ = rt

    run(monkeypatch, "--requestor", "pi@example.org")

    lookup.assert_not_called()


def test_owner_and_cc_are_watcher_filters(monkeypatch, rt):
    _, queues, _ = rt

    query = run(monkeypatch, "--owner", "hale", "--cc", "x@example.org")

    assert query == "( Owner = 'hale' ) AND ( Cc = 'x@example.org' )"
    queues.assert_not_called()


def test_status_is_repeatable(monkeypatch, rt):
    query = run(monkeypatch, "--mine", "--status", "new", "--status", "stalled")

    assert query.endswith("( Status = 'new' OR Status = 'stalled' )")


def test_open_and_status_are_exclusive(monkeypatch, rt):
    with pytest.raises(SystemExit) as exc_info:
        run(monkeypatch, "--open", "--status", "new")
    assert exc_info.value.code == 2


def test_failed_mine_lookup_exits_cleanly(monkeypatch, rt):
    lookup, _, _ = rt
    lookup.side_effect = RTResponseError("RT has no user 'me'")

    with pytest.raises(SystemExit, match="--mine"):
        run(monkeypatch, "--mine")


# build_ticket_query


def test_no_queues_means_no_queue_clause():
    assert build_ticket_query(None, None, [], owners=["hale"]) == "( Owner = 'hale' )"


def test_clause_order_and_dates():
    query = build_ticket_query(
        None,
        None,
        ["General"],
        requestors=["a@example.org"],
        owners=["hale"],
        ccs=["c@example.org"],
        statuses=["open"],
    )
    assert query == (
        "( Queue = 'General' ) AND ( Requestor = 'a@example.org' ) "
        "AND ( Owner = 'hale' ) AND ( Cc = 'c@example.org' ) "
        "AND ( Status = 'open' )"
    )


def test_watcher_values_are_quoted():
    query = build_ticket_query(None, None, [], requestors=["o'brien@example.org"])
    assert query == "( Requestor = 'o''brien@example.org' )"
