"""Which RT server to talk to, and how to trust its certificate.

The base URL resolves in this order:

1. ``--rt-url``
2. ``$RT_URL``
3. ``rt_url`` in ``~/.config/rt-tools/config.toml``
4. ``https://rt.hgsc.bcm.edu``

The CA bundle used to verify it resolves in this order:

1. ``--ca-bundle``
2. ``$RT_CA_BUNDLE``
3. ``ca_bundle`` in the same config file
4. the certificate bundled with this package, for the default host only,
   else the system trust store

The bundled file holds the CA chain that issues rt.hgsc.bcm.edu's
certificate (SSL.com OV TLS Issuing RSA CA 1 and its root), not the server
certificate itself, so it survives renewals from the same CA. It is needed
because that server sends a stale InCommon chain that omits its issuer. It
is used for the default host only; any other host falls through to the
system trust store unless a bundle is named.
"""

import os
import re
import tomllib
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from urllib.parse import urlsplit

from .credentials import DEFAULT_COOKIE_FILE, SECRETS_DIR

DEFAULT_RT_URL = "https://rt.hgsc.bcm.edu"
RT_URL_ENV_VAR = "RT_URL"
CA_BUNDLE_ENV_VAR = "RT_CA_BUNDLE"
CONFIG_FILE = Path("~/.config/rt-tools/config.toml")
BUNDLED_CERT = "rt.hgsc.bcm.edu.pem"


@dataclass(frozen=True)
class RTServer:
    """An RT server: where it is and how to verify it.

    Args:
        base_url: Scheme and host, plus any path prefix, with no trailing slash
        verify: Passed to requests as ``verify``: a CA bundle path, or True
            for the system trust store
    """

    base_url: str
    verify: str | bool = True

    @property
    def rest_base(self) -> str:
        """The REST 1.0 root, e.g. https://rt.example.org/REST/1.0"""
        return f"{self.base_url}/REST/1.0"

    @property
    def referer(self) -> str:
        """The same-origin Referer RT's CSRF guard requires."""
        return f"{self.base_url}/"

    @property
    def is_default(self) -> bool:
        return self.base_url == DEFAULT_RT_URL

    @property
    def cookie_file(self) -> Path:
        """Where this server's session cookie lives.

        The default host keeps the original path so existing sessions survive.
        Other hosts get their own file, so no server is offered another's
        session cookie.
        """
        if self.is_default:
            return DEFAULT_COOKIE_FILE
        return SECRETS_DIR / f"cookies-{self.slug}.txt"

    @property
    def password_file(self) -> Path | None:
        """This server's own password file, or None for the default host.

        None means the shared password sources apply. Any other host gets a
        file of its own and never the shared sources, which hold the default
        host's password.
        """
        if self.is_default:
            return None
        return SECRETS_DIR / f"password-{self.slug}"

    @property
    def slug(self) -> str:
        """Host and path as a filename-safe string, e.g. rt-test.example.org"""
        split = urlsplit(self.base_url)
        return re.sub(r"[^A-Za-z0-9.-]+", "_", split.netloc + split.path).strip("_")

    def url(self, *parts: str) -> str:
        """A web UI URL under the base URL."""
        return "/".join([self.base_url, *parts])

    def rest_url(self, *parts: str) -> str:
        """A REST 1.0 URL built from path parts."""
        return "/".join([self.rest_base, *parts])

    def ticket_display_url(self, ticket_id: str) -> str:
        """The web UI page for a ticket."""
        return f"{self.base_url}/Ticket/Display.html?id={ticket_id}"


def resolve_server(rt_url: str | None = None, ca_bundle: str | None = None) -> RTServer:
    """Resolve the RT server from the arguments, environment, and config file.

    Args:
        rt_url: Value of --rt-url, if given
        ca_bundle: Value of --ca-bundle, if given

    Returns:
        The RTServer to use

    Raises:
        ValueError: If the URL is not http(s), the CA bundle does not exist,
            or the config file is not valid TOML
    """
    config = load_config()
    base_url = normalize_url(
        rt_url
        or os.environ.get(RT_URL_ENV_VAR)
        or config.get("rt_url")
        or DEFAULT_RT_URL
    )
    ca_bundle = (
        ca_bundle or os.environ.get(CA_BUNDLE_ENV_VAR) or config.get("ca_bundle")
    )
    if ca_bundle:
        path = Path(ca_bundle).expanduser()
        if not path.is_file():
            raise ValueError(f"CA bundle not found: {path}")
        return RTServer(base_url, str(path))
    if base_url == DEFAULT_RT_URL:
        return RTServer(base_url, str(files("rt_tools") / BUNDLED_CERT))
    return RTServer(base_url, True)


def load_config() -> dict:
    """Read ~/.config/rt-tools/config.toml, or return {} if it is absent."""
    path = CONFIG_FILE.expanduser()
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: {e}") from e


def normalize_url(url: str) -> str:
    """Check that a base URL is http(s) with a host, and drop trailing slashes."""
    split = urlsplit(url.strip())
    if split.scheme not in ("http", "https") or not split.netloc:
        raise ValueError(f"RT URL must be http(s)://host[/path], got {url!r}")
    if split.query or split.fragment:
        raise ValueError(f"RT URL must not carry a query or fragment: {url!r}")
    return f"{split.scheme}://{split.netloc.lower()}{split.path}".rstrip("/")
