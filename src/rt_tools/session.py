"""RTSession class for handling RT authentication and requests."""

import http.cookiejar as cookiejar
import logging
import os
from dataclasses import dataclass
from getpass import getuser
from pprint import pprint as pp
from re import IGNORECASE, match
from sys import exit, stdout
from typing import BinaryIO

from requests import RequestException, Response, Session

from .credentials import fetch_password, load_cookies, save_cookies
from .parser import (
    is_csrf_interstitial,
    parse_queue_names,
    parse_ticket_status,
    parse_user_email,
)
from .server import RTServer, resolve_server

logger = logging.getLogger(__name__)


@dataclass
class RTResponseData:
    """Parsed RT response data."""

    version: str
    status_code: int
    status_text: str
    is_ok: bool
    payload: bytes


class RTResponseError(ValueError):
    """Exception raised when RT API response format is invalid or unexpected."""

    def __init__(self, message: str, response: Response = None):
        super().__init__(message)
        self.response = response


def parse_rt_response(response: Response) -> RTResponseData:
    """Parse RT API response into structured components.

    Splits RT response content into version, status_code, status_text, is_ok,
    and payload. RT responses follow the format:
    RT/{version} {status_code} {status_text}\n\n{payload}{content_terminator}
    where
        content_terminator = (
            "\n\n\n" if response.url.rstrip("/").endswith("/content") else ""
        )

    Args:
        response: The requests.Response object to parse

    Returns:
        RTResponseData with parsed components

    Raises:
        RTResponseError: If response doesn't match expected RT format
    """
    # Handle completely empty responses for /content endpoints (zero-byte attachments)
    if not response.content:
        if response.url.rstrip("/").endswith("/content"):
            # Empty response for content endpoints indicates zero-byte attachment
            return RTResponseData(
                version="unknown",
                status_code=response.status_code,
                status_text=response.reason or "OK",
                is_ok=response.status_code == 200,
                payload=b"",
            )
        else:
            raise RTResponseError("Empty response content", response)

    # Parse RT header using regex
    pattern = rb"^RT/([\d.a-zA-Z]+)\s+(\d+)\s+([^\n]+)\n\n"
    header_match = match(pattern, response.content)
    if not header_match:
        prefix = response.content[:50]
        raise RTResponseError(
            f"Invalid RT response format. Expected 'RT/x.x.x status message\\n\\n' "
            f"but got: {prefix!r}",
            response,
        )

    version = header_match.group(1).decode("ascii")
    status_code = int(header_match.group(2).decode("ascii"))
    status_text = header_match.group(3).decode("ascii")
    # is_ok is True only for "200 Ok" responses
    is_ok = status_code == 200 and status_text == "Ok"
    # is_ok = False
    if is_ok:
        logger.debug(f"RT/{version} {status_code} {status_text}")
    else:
        logger.warning(f"RT/{version} {status_code} {status_text}")

    # Extract payload by removing header and trailing suffix (3 newlines)
    header_end = header_match.end()
    payload = response.content[header_end:]

    # Remove trailing suffix (3 newlines) if present or note error
    # Only applies to URLs ending with "/content" or "/content/"
    if response.url.rstrip("/").endswith("/content"):
        if payload.endswith(b"\n\n\n"):
            payload = payload[:-3]
        else:
            logger.error(
                "Abnormal end of content payload. "
                f"Should be '\\n\\n\\n'; got {payload[-3:]!r}"
            )

    return RTResponseData(
        version=version,
        status_code=status_code,
        status_text=status_text,
        is_ok=is_ok,
        payload=payload,
    )


class RTSession(Session):
    """Session class for interacting with RT (Request Tracker) systems."""

    def __init__(
        self,
        cookie_file: str | os.PathLike | None = None,
        password_file: str | os.PathLike | None = None,
        server: RTServer | None = None,
    ):
        """Open a session against an RT server.

        Args:
            cookie_file: Cookie jar path; defaults to the server's own file
            password_file: Value of --password-file, if given
            server: The RT server; resolved from $RT_URL, the config file,
                or the default when None
        """
        super().__init__()
        self.server: RTServer = server if server is not None else resolve_server()
        self.verify: str | bool = self.server.verify
        if cookie_file is None:
            cookie_file = self.server.cookie_file
        self.cookies: cookiejar.CookieJar = load_cookies(cookie_file)
        self.password_file = password_file
        self.user: str = getuser()

    def authenticate(self) -> None:
        """Authenticate with RT if not already authenticated."""
        if self.check_authorized():
            return
        password = fetch_password(
            self.user, self.password_file, self.server.password_file
        )
        self.fetch_and_save_auth_cookie(self.user, password)

    def check_authorized(self) -> bool:
        """Check if the session is already authorized."""
        response = self.get(self.server.rest_base)
        response.raise_for_status()
        m = match(r"rt/[.0-9]+\s+200\sok", response.text, IGNORECASE)
        if not m:
            logger.debug("not authorized")
            dump_response(response)
        return bool(m)

    def fetch_and_save_auth_cookie(self, user: str, password: str) -> None:
        """Fetch authentication cookie and save it."""
        form_data = {"user": user, "pass": password}
        self.rt_post(self.server.base_url, data=form_data)
        save_cookies(self.cookies)

    def rt_post(self, url: str, verbose=False, **kwargs) -> None:
        """Perform a POST request with RT-specific error handling."""
        try:
            response = self.post(url, **kwargs)
            response.raise_for_status()
        except RequestException as e:
            logger.error(f"Failed to POST to {url}: {e}")
            pp(vars(e))
            exit(1)
        else:
            if verbose:
                dump_response(response)

    def post_rest(self, *parts: str, content: str) -> RTResponseData:
        """POST a content block to a REST URL and return the parsed result.

        The write counterpart to fetch_rest(): it returns RTResponseData and
        raises rather than exiting, so callers decide what a failure means.
        Note that is_ok only reports the status line — RT reports the real
        outcome of a write in the body, so pass the payload through
        parser.parse_write_response().

        The same-origin Referer is required, not defensive. Measured against
        the live server: without it RT answers HTTP 200 with its "Possible
        cross-site request forgery" HTML page and the write does not happen.
        Encoding is irrelevant — multipart is rejected the same way — and
        X-Requested-With makes no difference. This is what the unfinished
        "You need to send header to post comments" line in the RT wiki meant.

        Args:
            *parts: Parts of the REST URL path, e.g. ("ticket", "new")
            content: The block from parser.build_content_block()

        Returns:
            RTResponseData with the parsed status line and body

        Raises:
            RTResponseError: If the response is RT's CSRF interstitial, or is
                otherwise not in RT's response format
        """
        url = self.server.rest_url(*parts)
        response = self.post(
            url, data={"content": content}, headers={"Referer": self.server.referer}
        )
        log_response(response)
        if is_csrf_interstitial(response.content):
            raise RTResponseError(
                f"RT rejected the POST to {url} as cross-site request forgery. "
                "The same-origin Referer header is missing or does not match "
                "RT's configured hostname.",
                response,
            )
        return parse_rt_response(response)

    def logout(self) -> None:
        """Logout from RT and clear cookies."""
        response = self.get(self.server.rest_url("logout"))
        dump_response(response)
        self.cookies.clear()
        save_cookies(self.cookies)

    def dump_ticket(self, id_string: str, *parts, file: BinaryIO = None) -> None:
        """GET a ticket URL and dump the response."""
        self.dump_rest("ticket", id_string, *parts, file=file)

    def dump_rest(self, *parts, file: BinaryIO = None) -> None:
        """GET a REST 1.0 URL and dump the response.

        Args:
            *parts: Parts of the REST URL.
            file: Optional binary file-like object to write payload to.
                If None, writes to stdout.buffer.
        """
        result = self.fetch_rest(*parts)
        if result.is_ok:
            dump_data(result.payload, file=file)
        else:
            logger.error("payload suppressed")

    def fetch_rest(self, *parts: str) -> RTResponseData:
        """GET a REST URL and return the parsed result."""
        url = self.server.rest_url(*parts)
        response = self.get(url)
        log_response(response)
        result = parse_rt_response(response)
        return result

    def fetch_rest_params(
        self, *parts: str, params: dict[str, str] | None = None
    ) -> RTResponseData:
        """GET a REST URL with query parameters and return the parsed result.

        RT treats a cookie-authenticated GET carrying arguments as a possible
        CSRF attempt and serves an HTML interstitial instead of the REST
        payload. Sending a same-origin Referer satisfies that check.

        Args:
            *parts: Parts of the REST URL path.
            params: Query parameters; requests handles the URL encoding.
        """
        url = self.server.rest_url(*parts)
        response = self.get(
            url, params=params, headers={"Referer": self.server.referer}
        )
        log_response(response)
        result = parse_rt_response(response)
        return result

    def dump_url(self, url: str) -> None:
        """GET a URL and dump the response."""
        dump_response(self.get(url))

    def print_cookies(self) -> None:
        """Print all cookies in the session."""
        if self.cookies:
            print("Cookies received:")
            for cookie in self.cookies:
                print(f"  {cookie.name}: {cookie.value}")
        else:
            print("No cookies received")

    def rest_url(self, *parts: str) -> str:
        """Generate a REST 1.0 URL on this session's server."""
        return self.server.rest_url(*parts)


def search_tickets(
    session: RTSession, query: str, fields: str, orderby: str = "+Created"
) -> RTResponseData:
    """Run a TicketSQL search and return the raw parsed response.

    Args:
        session: Authenticated RTSession to use for the request
        query: TicketSQL query string (see cli.build_ticket_query)
        fields: Comma-separated RT field names to include in the result
        orderby: RT sort field, prefixed with + (ascending) or - (descending)

    Returns:
        RTResponseData whose payload is a format=l search result
    """
    logger.debug(f"ticket search query: {query}")
    return session.fetch_rest_params(
        "search",
        "ticket",
        params={
            "query": query,
            "orderby": orderby,
            "format": "l",
            "fields": fields,
        },
    )


def fetch_queue_names(session: RTSession) -> list[str]:
    """Fetch the names of every queue visible to the authenticated user.

    Args:
        session: Authenticated RTSession to use for the request

    Returns:
        Queue names in the order RT returned them

    Raises:
        RTResponseError: if RT returns a non-OK response
    """
    response = session.fetch_rest_params("search", "queue", params={"query": "id > 0"})
    if not response.is_ok:
        raise RTResponseError(f"Queue listing failed: {response.status_text}")
    return parse_queue_names(response.payload)


def fetch_user_email(session: RTSession, user: str) -> str:
    """Fetch a user's email address from their RT user record.

    Args:
        session: Authenticated RTSession to use for the request
        user: RT login name

    Returns:
        The user's EmailAddress

    Raises:
        RTResponseError: if RT returns a non-OK response, has no such user,
            or the user has no address
    """
    response = session.fetch_rest("user", user)
    if not response.is_ok:
        raise RTResponseError(f"User lookup failed: {response.status_text}")
    address = parse_user_email(response.payload)
    if not address:
        raise RTResponseError(f"RT has no user {user!r} or no email address for them")
    return address


def get_ticket_statuses(ticket_ids: list[str], session: RTSession) -> dict[str, str]:
    """Fetch the status of one or more RT tickets.

    Args:
        ticket_ids: List of RT ticket IDs (as strings)
        session: Authenticated RTSession to use for requests

    Returns:
        Mapping of ticket ID to status string: "open", "resolved", or "unknown"
    """
    result = {}
    for ticket_id in ticket_ids:
        response_data = session.fetch_rest("ticket", ticket_id)
        if response_data.is_ok:
            result[ticket_id] = parse_ticket_status(response_data.payload)
        else:
            logger.warning(f"Non-OK response for ticket {ticket_id}")
            result[ticket_id] = "unknown"
    return result


def dump_response(response: Response) -> None:
    """Dump full response details including headers and content."""
    log_response(response)
    data = response.content
    dump_data(data)


def log_response(response):
    logger.info(f"Response URL: {response.url}")
    logger.info(f"Status: {response.status_code} {response.reason}")
    logger.debug("Response headers:")
    for k, v in response.headers.items():
        logger.debug(f"  {k}: {v}")


def dump_data(data: bytes, file: BinaryIO = None) -> None:
    """Write data to a binary file-like object.
    If file is None, writes to stdout.buffer.

    Args:
        data: Bytes to write.
        file: Binary file-like object, or None for stdout.buffer.
    """
    if file is None:
        file = stdout.buffer
    file.write(data)
    file.flush()
