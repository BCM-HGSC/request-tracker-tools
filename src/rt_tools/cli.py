"""Command line interface for RT tools."""

import logging
import os
import sys
import tomllib
import webbrowser
from argparse import (
    ArgumentParser,
    ArgumentTypeError,
    Namespace,
    RawDescriptionHelpFormatter,
)
from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from sys import stdout

from . import __version__
from .console import NeedsExplicitYes, confirm, render_preview, resolve_body
from .credentials import (
    PASSWORD_FILE_CANDIDATES,
    PASSWORD_FILE_ENV_VAR,
    SECRET_FILE_MODE,
    SECRETS_DIR,
)
from .downloader import download_ticket
from .parser import TicketSummary, parse_content_block, parse_search_results
from .server import (
    CA_BUNDLE_ENV_VAR,
    CONFIG_FILE,
    RT_URL_ENV_VAR,
    RTServer,
    resolve_server,
)
from .session import (
    RTResponseError,
    RTSession,
    fetch_queue_names,
    fetch_user_email,
    search_tickets,
)
from .writer import (
    ACTION_COMMENT,
    ACTION_CORRESPOND,
    has_requestor,
    send,
    ticket_create_request,
    ticket_resolve_request,
    ticket_transaction_request,
)

QUEUE_ALIASES = {
    "mft": "Managed File Transfer",
    "sub": "Submissions",
}
SEARCH_FIELDS = "id,Subject,Status,Created,LastUpdated,Owner,Queue"
# RT's lifecycle-aware pseudo-status: new, open, stalled, and any other
# status the queue's lifecycle counts as active.
ACTIVE_STATUS = "__Active__"
TSV_COLUMNS = (
    "id",
    "subject",
    "status",
    "created",
    "last_updated",
    "owner",
    "queue",
)


def download_ticket_cli():
    """Entry point for downloading complete RT ticket data."""
    args = parse_download_ticket_arguments()
    config_logging(args)

    # --into names the ticket directory itself; otherwise resolve the parent
    create_ticket_dir = not args.into
    if args.into:
        target_dir = os.path.expanduser(args.into)
    else:
        target_dir = resolve_target_dir(args)

    with open_session(args) as session:
        for ticket_id in args.ticket_ids:
            try:
                download_ticket(
                    session,
                    ticket_id,
                    target_dir,
                    create_ticket_dir=create_ticket_dir,
                    transcript=args.transcript,
                    prune=args.prune,
                    lean=args.lean,
                    clean=args.clean,
                )
            except Exception as e:
                logging.error("Failed to download ticket %s: %s", ticket_id, e)


def parse_download_ticket_arguments() -> Namespace:
    """Parse command line arguments for download-ticket."""
    parser = ArgumentParser(
        description="Download complete RT ticket data to directory",
        formatter_class=RawDescriptionHelpFormatter,
        epilog="""
Output structure:
  rt{id}/
    ticket.md          chronological transcript (--transcript only)
    metadata.txt       ticket fields
    history.txt        full history listing
    attachments.txt    attachment index
    {history_id}/
      message.txt      full RT history entry (raw)
      content.txt      new content only, quoted replies stripped
                       (primary file for automated and human processing)
      n{att_id}.pdf    attachments (n-prefix for correct sort order)

With --prune, message.txt and content.txt are omitted and history
directories left empty are removed, so a {history_id}/ directory
survives only if that entry had an attachment. ticket.md is unchanged
and every path it cites still resolves.

With --lean (implies both), the unnamed text/html twins of the entry
bodies are not downloaded either, so most tickets reduce to ticket.md
plus the directories holding real attachments. ticket.md is
byte-identical across all three modes; only the files beside it differ.
It is the supported machine interface -- see docs/ticket-md-v1.md.

Downloads are otherwise additive: files from an earlier run survive even
when RT no longer has them, and re-downloading --lean over a full tree
keeps every file --lean would have skipped. -c/--clean removes those,
deleting only the filenames this tool itself writes and only after a
download that completed.
""",
    )
    add_common_arguments(parser)
    parser.add_argument("ticket_ids", nargs="+", help="One or more RT ticket IDs")
    destination = parser.add_mutually_exclusive_group()
    destination.add_argument(
        "--output-dir",
        metavar="DIR",
        help="Parent directory for rt{ticket_id}. "
        "Resolution order: 1. --output-dir "
        "2. $DOWNLOAD_TICKET_DIR "
        "3. config file "
        "4. current directory",
    )
    destination.add_argument(
        "--into",
        metavar="DIR",
        help="Write the ticket contents directly into DIR, with no "
        "rt{ticket_id} level. Only valid for a single ticket ID.",
    )
    parser.add_argument(
        "--transcript",
        action="store_true",
        help="Also write ticket.md, a chronological Markdown transcript, "
        "at the top of the ticket directory",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Omit message.txt and content.txt, whose information ticket.md "
        "already carries, and remove history directories left empty. "
        "Requires --transcript.",
    )
    parser.add_argument(
        "-l",
        "--lean",
        action="store_true",
        help="Write only what ticket.md does not already carry: implies "
        "--transcript and --prune, and skips the unnamed text/html twins "
        "of the entry bodies.",
    )
    parser.add_argument(
        "-c",
        "--clean",
        action="store_true",
        help="After a complete download, delete this tool's own files that "
        "this run did not write, so re-downloading over an existing tree "
        "matches a download into an empty directory. Files the downloader "
        "never writes are left alone.",
    )
    args = parser.parse_args()
    if args.into and len(args.ticket_ids) > 1:
        parser.error("--into takes a single ticket ID; N tickets cannot share DIR")
    if args.prune and not args.transcript and not args.lean:
        parser.error("--prune requires --transcript")
    return args


def resolve_target_dir(args) -> str:
    """Resolve target directory using resolution order from args."""
    # 1. Command-line option
    if args.output_dir:
        return os.path.expanduser(args.output_dir)

    # 2. Environment variable
    env_dir = os.environ.get("DOWNLOAD_TICKET_DIR")
    if env_dir:
        return os.path.expanduser(env_dir)

    # 3. Config file (~/.config/download-ticket/config.toml)
    config_path = os.path.expanduser("~/.config/download-ticket/config.toml")
    if os.path.exists(config_path):
        with open(config_path, "rb") as f:
            config = tomllib.load(f)
        default_dir = config.get("default_dir")
        if default_dir:
            return os.path.expanduser(default_dir)

    # 4. Fallback = current working directory
    return os.getcwd()


def search_tickets_cli():
    """Entry point for searching RT tickets and writing TSV to stdout."""
    args = parse_search_arguments()
    config_logging(args)

    with open_session(args) as session:
        requestors = list(args.requestor or [])
        if args.mine:
            try:
                requestors.append(fetch_user_email(session, session.user))
            except RTResponseError as e:
                raise SystemExit(f"search-tickets: --mine: {e}") from e
        has_watcher = bool(requestors or args.owner or args.cc)
        queues = []
        if args.queue or not has_watcher:
            queues = validate_queues(
                resolve_queues(args.queue), fetch_queue_names(session)
            )
        query = build_ticket_query(
            args.start_date,
            args.end_date,
            queues,
            requestors=requestors,
            owners=args.owner or [],
            ccs=args.cc or [],
            statuses=[ACTIVE_STATUS] if args.open else args.status or [],
        )
        response = search_tickets(session, query, SEARCH_FIELDS)

    if not response.is_ok:
        logging.error("Search failed: RT returned %s", response.status_text)
        raise SystemExit(1)

    write_ticket_tsv(parse_search_results(response.payload))


def parse_search_arguments() -> Namespace:
    """Parse command line arguments for search-tickets."""
    alias_help = ", ".join(f"{k}={v!r}" for k, v in QUEUE_ALIASES.items())
    parser = make_parser("Search RT tickets and print a TSV summary")
    parser.add_argument(
        "--start-date",
        metavar="YYYY-MM-DD",
        type=date.fromisoformat,
        help="Earliest ticket creation date, inclusive",
    )
    parser.add_argument(
        "--end-date",
        metavar="YYYY-MM-DD",
        type=date.fromisoformat,
        help="Latest ticket creation date, inclusive",
    )
    parser.add_argument(
        "--queue",
        metavar="QUEUE",
        action="append",
        help=f"Queue to search; repeatable. Aliases: {alias_help}. "
        "Any other value is used as a literal RT queue name, matched "
        "case-insensitively and checked against the queues RT knows. "
        "Default: every alias above, or every queue when --requestor, "
        "--mine, --owner, or --cc is given.",
    )
    watchers = parser.add_argument_group(
        "watcher filters",
        "Repeats of one option are OR'd; different options are AND'd.",
    )
    watchers.add_argument(
        "--requestor",
        metavar="ADDRESS",
        action="append",
        help="Tickets with this requestor email address; repeatable",
    )
    watchers.add_argument(
        "--mine",
        action="store_true",
        help="Tickets you requested: adds your own address, looked up from "
        "your RT user record, to the --requestor addresses",
    )
    watchers.add_argument(
        "--owner",
        metavar="LOGIN",
        action="append",
        help="Tickets owned by this RT login (not an address); repeatable",
    )
    watchers.add_argument(
        "--cc",
        metavar="ADDRESS",
        action="append",
        help="Tickets with this Cc email address; repeatable",
    )
    status = parser.add_mutually_exclusive_group()
    status.add_argument(
        "--open",
        action="store_true",
        help="Only active tickets, as RT's lifecycle defines them "
        "(new, open, stalled): not resolved, rejected, or deleted",
    )
    status.add_argument(
        "--status",
        metavar="STATUS",
        action="append",
        help="Only tickets with this status; repeatable. Default: all statuses",
    )
    return parser.parse_args()


def resolve_queues(queue_args: list[str] | None) -> list[str]:
    """Expand queue aliases, passing other values through as literal names."""
    if not queue_args:
        return list(QUEUE_ALIASES.values())
    return [QUEUE_ALIASES.get(q, q) for q in queue_args]


def validate_queues(queues: list[str], known_names: list[str]) -> list[str]:
    """Check queue names against RT and return them in RT's own spelling.

    Matching is case-insensitive, so "submissions" resolves to "Submissions".
    RT reports an unknown queue as zero search results rather than an error,
    so an unrecognized name is rejected here instead.

    Raises:
        SystemExit: with status 2 if any name is not a queue RT knows
    """
    by_lowered = {name.lower(): name for name in known_names}
    resolved = []
    unknown = []

    for queue in queues:
        canonical = by_lowered.get(queue.lower())
        if canonical is None:
            unknown.append(queue)
        else:
            resolved.append(canonical)

    if unknown:
        listed = ", ".join(repr(name) for name in unknown)
        logging.error("Unknown queue: %s", listed)
        logging.error("Known queues: %s", ", ".join(sorted(known_names)))
        raise SystemExit(2)

    return resolved


def build_ticket_query(
    start_date: date | None,
    end_date: date | None,
    queues: Sequence[str],
    *,
    requestors: Sequence[str] = (),
    owners: Sequence[str] = (),
    ccs: Sequence[str] = (),
    statuses: Sequence[str] = (),
) -> str:
    """Build the TicketSQL query for a ticket search.

    Each list becomes one parenthesized OR of its values, and the lists are
    AND'd together; an empty list adds no clause, so no queues means every
    queue. The caller must supply at least one filter.

    The end date is rendered as "Created < end_date + 1 day" so that tickets
    created during the named day are included despite Created being a timestamp.
    """
    clauses = [
        _any_of(field, values)
        for field, values in (
            ("Queue", queues),
            ("Requestor", requestors),
            ("Owner", owners),
            ("Cc", ccs),
            ("Status", statuses),
        )
        if values
    ]

    if start_date:
        clauses.append(f"Created >= '{start_date.isoformat()}'")
    if end_date:
        day_after = end_date + timedelta(days=1)
        clauses.append(f"Created < '{day_after.isoformat()}'")

    return " AND ".join(clauses)


def write_ticket_tsv(tickets: list[TicketSummary], file=None) -> None:
    """Write ticket summaries as TSV with a header row.

    Tabs and newlines inside a field are replaced with single spaces so that
    every ticket occupies exactly one line.
    """
    if file is None:
        file = stdout
    print("\t".join(TSV_COLUMNS), file=file)
    for ticket in tickets:
        values = (getattr(ticket, column) for column in TSV_COLUMNS)
        print("\t".join(_flatten(value) for value in values), file=file)
    file.flush()


def _any_of(field: str, values: Sequence[str]) -> str:
    """A parenthesized TicketSQL OR of field = value for each value."""
    return "( " + " OR ".join(f"{field} = '{_quote(v)}'" for v in values) + " )"


def _quote(value: str) -> str:
    """Escape single quotes for embedding in a TicketSQL string literal."""
    return value.replace("'", "''")


def _flatten(value: str) -> str:
    """Collapse tabs and line breaks to single spaces for TSV output."""
    return " ".join(value.split()) if value else ""


def create_ticket_cli():
    """Entry point for creating an RT ticket from a content block file."""
    args = parse_create_ticket_arguments()
    config_logging(args)
    try:
        fields = parse_content_block(Path(args.file).read_text())
        fields = apply_field_overrides(fields, args)
        request = ticket_create_request(fields)
    except (OSError, ValueError) as e:
        raise SystemExit(f"create-ticket: {e}") from e
    if has_requestor(fields):
        _run_write(request, args)
        return
    # No Requestor: default it to the sender, which takes a lookup in RT even
    # for --dry-run, so the preview shows what RT will record.
    with open_session(args) as session:
        try:
            address = fetch_user_email(session, session.user)
        except RTResponseError as e:
            raise SystemExit(
                f"create-ticket: no Requestor given and none to default to: {e}. "
                "Pass --requestor."
            ) from e
        logging.info("No Requestor given; defaulting to %s", address)
        request = ticket_create_request(fields, default_requestor=address)
        _run_write(request, args, session)


def parse_create_ticket_arguments() -> Namespace:
    """Parse command line arguments for create-ticket."""
    parser = make_parser("Create an RT ticket from a content block file")
    parser.add_argument(
        "file",
        help="File holding the RT content block: 'Field: value' per line, "
        "continuation lines indented by one space, '#' lines ignored. "
        "Queue is required; Text carries the body.",
    )
    parser.add_argument("--queue", help="Override the Queue field")
    parser.add_argument("--subject", help="Override the Subject field")
    parser.add_argument(
        "--requestor",
        action="append",
        metavar="ADDRESS",
        help="Override the Requestor field; repeatable. With no Requestor "
        "in FILE either, defaults to your own RT address, looked up in RT "
        "even for --dry-run.",
    )
    parser.add_argument(
        "--cc", action="append", metavar="ADDRESS", help="Override Cc; repeatable"
    )
    add_write_arguments(parser)
    return parser.parse_args()


def comment_ticket_cli():
    """Entry point for adding an internal comment to an RT ticket."""
    _run_transaction(ACTION_COMMENT, "comment-ticket")


def reply_ticket_cli():
    """Entry point for replying to an RT ticket, which mails the requestors."""
    _run_transaction(ACTION_CORRESPOND, "reply-ticket")


def _run_transaction(action: str, program: str) -> None:
    """Shared body of comment-ticket and reply-ticket.

    The two differ only in the Action field, but that field decides whether
    anyone is mailed, which is why they are separate commands rather than one
    command with a flag.
    """
    args = parse_transaction_arguments(action, program)
    config_logging(args)
    try:
        text = resolve_body(args.message, args.body)
        request = ticket_transaction_request(
            args.ticket_id,
            action,
            text,
            cc=args.cc,
            bcc=args.bcc,
            time_worked=args.time_worked,
        )
    except (OSError, ValueError) as e:
        raise SystemExit(f"{program}: {e}") from e
    _run_write(request, args)


def parse_transaction_arguments(action: str, program: str) -> Namespace:
    """Parse command line arguments for comment-ticket and reply-ticket."""
    if action == ACTION_CORRESPOND:
        description = "Reply to an RT ticket. RT mails this to the requestors."
    else:
        description = "Add an internal comment to an RT ticket. Mails nobody."
    parser = make_parser(description)
    parser.prog = program
    parser.add_argument("ticket_id", help="RT ticket ID")
    parser.add_argument("-m", "--message", help="Message body as an argument")
    parser.add_argument(
        "--body",
        metavar="FILE",
        help="Read the body from FILE, or from stdin when FILE is '-'. "
        "With neither -m nor --body, reads piped stdin, else opens $EDITOR.",
    )
    parser.add_argument(
        "--cc", action="append", metavar="ADDRESS", help="Cc this reply; repeatable"
    )
    parser.add_argument(
        "--bcc", action="append", metavar="ADDRESS", help="Bcc this reply; repeatable"
    )
    parser.add_argument(
        "--time-worked", metavar="MINUTES", help="Record time worked against the ticket"
    )
    add_write_arguments(parser)
    return parser.parse_args()


def resolve_ticket_cli():
    """Entry point for resolving an RT ticket, which mails the requestors."""
    args = parse_resolve_ticket_arguments()
    config_logging(args)
    _run_write(ticket_resolve_request(args.ticket_id), args)


def parse_resolve_ticket_arguments() -> Namespace:
    """Parse command line arguments for resolve-ticket."""
    parser = make_parser(
        "Set an RT ticket's status to resolved. RT mails the requestors."
    )
    parser.add_argument("ticket_id", help="RT ticket ID")
    add_write_arguments(parser)
    return parser.parse_args()


def add_write_arguments(parser: ArgumentParser) -> None:
    """Add the safety options shared by every command that writes to RT."""
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="Print the endpoint and exact content block; send nothing",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Skip the confirmation prompt. Required when not interactive.",
    )


def apply_field_overrides(fields: dict[str, str], args: Namespace) -> dict[str, str]:
    """Apply command-line overrides over the fields read from the file.

    Flags override rather than replace, so the file stays the record of what
    was sent and a flag is a one-off adjustment to it.
    """
    overrides = {
        "Queue": args.queue,
        "Subject": args.subject,
        "Requestor": ", ".join(args.requestor) if args.requestor else None,
        "Cc": ", ".join(args.cc) if args.cc else None,
    }
    return fields | {k: v for k, v in overrides.items() if v is not None}


def _run_write(request, args, session: RTSession | None = None) -> None:
    """Preview, confirm, and send a write, or explain why nothing was sent.

    Opens its own session unless handed one already authenticated.
    """
    if args.dry_run:
        print(render_preview(request))
        return
    try:
        if not confirm(request, args.yes):
            raise SystemExit("aborted; nothing sent")
    except NeedsExplicitYes as e:
        raise SystemExit(str(e)) from e
    if session is None:
        with open_session(args) as session:
            result = send(session, request)
    else:
        result = send(session, request)
    if not result.ok:
        raise SystemExit(f"RT rejected the write: {result.message}")
    print(result.message)


def dump_ticket():
    """Main entry point for dumping RT ticket information."""
    args = parse_dump_ticket_arguments()
    config_logging(args)
    with open_session(args) as session:
        if args.output:
            output_path = Path(args.output)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            with open(output_path, "wb") as f:
                session.dump_ticket(args.id_string, *args.parts, file=f)
        else:
            session.dump_ticket(args.id_string, *args.parts)


def parse_dump_ticket_arguments() -> Namespace:
    """Parse command line arguments."""
    parser = make_parser("Print information from an RT ticket")
    parser.add_argument("id_string", help="ID string to append to API URL")
    parser.add_argument("parts", nargs="*", help="additional path components")
    parser.add_argument(
        "-o", "--output", help="Write output to file (binary mode) instead of stdout"
    )
    return parser.parse_args()


def dump_rest():
    """Entry point for dumping content from RT REST API URLs."""
    args = parse_dump_rest_arguments()
    config_logging(args)
    with open_session(args) as session:
        session.dump_rest(*args.parts)


def parse_dump_rest_arguments() -> Namespace:
    """Parse command line arguments for dump-rest."""
    parser = make_parser("Print content from an RT REST API URL")
    parser.add_argument(
        "parts",
        nargs="*",
        help="URL path components relative to the RT server's /REST/1.0",
    )
    return parser.parse_args()


def dump_url():
    """Entry point for dumping content from arbitrary RT URLs."""
    args = parse_dump_url_arguments()
    config_logging(args)
    with open_session(args) as session:
        session.dump_url(session.server.url(*args.parts))


def parse_dump_url_arguments() -> Namespace:
    """Parse command line arguments for dump-url."""
    parser = make_parser("Print content from an RT URL")
    parser.add_argument(
        "parts", nargs="*", help="URL path components relative to the RT server"
    )
    return parser.parse_args()


def open_ticket():
    """Entry point for opening RT tickets in a browser.

    No session is created: RT's web UI handles its own authentication, and
    the browser already holds that cookie.
    """
    args = parse_open_ticket_arguments()
    server = server_from_args(args)
    for ticket_id in args.ticket_ids:
        webbrowser.open(server.ticket_display_url(ticket_id))


def parse_open_ticket_arguments() -> Namespace:
    """Parse command line arguments for open-ticket."""
    parser = ArgumentParser(description="Open RT tickets in a browser")
    parser.add_argument(
        "ticket_ids",
        nargs="+",
        type=ticket_id_arg,
        help="One or more RT ticket IDs, bare (38613) or prefixed (rt38613)",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    add_rt_url_argument(parser)
    return parser.parse_args()


def ticket_id_arg(value: str) -> str:
    """Normalize a ticket ID argument, accepting an optional ``rt`` prefix.

    The prefix matches the ``rt{id}`` directory names download-ticket writes,
    so a directory name can be pasted straight in.
    """
    digits = value[2:] if value[:2].lower() == "rt" else value
    if not (digits.isascii() and digits.isdecimal()):
        raise ArgumentTypeError(f"not a ticket ID: {value!r}")
    return digits


def make_parser(description: str) -> ArgumentParser:
    parser = ArgumentParser(description=description)
    add_common_arguments(parser)
    return parser


def add_common_arguments(parser: ArgumentParser) -> None:
    """Add the options shared by every RT tools command."""
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="Enable verbose output"
    )
    parser.add_argument(
        "-q", "--quiet", action="store_true", help="Suppress INFO and below messages"
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--password-file",
        metavar="FILE",
        help="File holding the RT password on its first line. "
        "Resolution order: 1. --password-file "
        f"2. ${PASSWORD_FILE_ENV_VAR} "
        f"3. {PASSWORD_FILE_CANDIDATES[0]} then {PASSWORD_FILE_CANDIDATES[1]} "
        "4. macOS keychain. "
        "For a non-default --rt-url, 2-4 are replaced by that host's own "
        f"{SECRETS_DIR}/password-HOST. "
        "Secret files must not be readable by group or other (mode "
        f"{SECRET_FILE_MODE:o} or 400).",
    )
    add_rt_url_argument(parser)
    add_ca_bundle_argument(parser)


def add_rt_url_argument(parser: ArgumentParser) -> None:
    """Add --rt-url, which selects the RT server."""
    parser.add_argument(
        "--rt-url",
        metavar="URL",
        help="RT server base URL. Resolution order: 1. --rt-url "
        f"2. ${RT_URL_ENV_VAR} 3. rt_url in {CONFIG_FILE} "
        "4. https://rt.hgsc.bcm.edu.",
    )


def add_ca_bundle_argument(parser: ArgumentParser) -> None:
    """Add --ca-bundle, which selects how the server's certificate is checked."""
    parser.add_argument(
        "--ca-bundle",
        metavar="PATH",
        help="CA bundle to verify the RT server's certificate. Resolution "
        f"order: 1. --ca-bundle 2. ${CA_BUNDLE_ENV_VAR} 3. ca_bundle in "
        f"{CONFIG_FILE} 4. the bundled certificate for the default host, "
        "else the system trust store.",
    )


def open_session(args: Namespace) -> RTSession:
    """Open an authenticated session on the server the arguments select."""
    session = RTSession(password_file=args.password_file, server=server_from_args(args))
    session.authenticate()
    if args.verbose:
        session.print_cookies()
    return session


def server_from_args(args: Namespace) -> RTServer:
    """Resolve the RT server, turning a bad setting into a clean exit.

    open-ticket has no --ca-bundle: the browser does its own verifying.
    """
    try:
        return resolve_server(args.rt_url, getattr(args, "ca_bundle", None))
    except ValueError as e:
        raise SystemExit(f"{Path(sys.argv[0]).name}: {e}") from e


def config_logging(args) -> None:
    """Configure logging based on command line arguments."""
    if args.quiet:
        log_level = logging.WARNING
    elif args.verbose:
        log_level = logging.DEBUG
    else:
        log_level = logging.INFO

    logging.basicConfig(
        level=log_level, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )


if __name__ == "__main__":
    download_ticket_cli()
