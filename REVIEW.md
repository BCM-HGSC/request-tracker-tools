# Review scope

Notes for reviewers, human or automated. They keep reviews on target
and stop settled findings from coming back.

## Scope

- AUDIENCE AND PURPOSE: an internal CLI and library used by the
  Submissions team against HGSC's RT, run from a Mac or the HPC. A
  non-default RT URL exists for a second or test RT instance, not for
  arbitrary third-party deployments.
- BAR: report what is wrong or broken on the common paths: the default
  host with no config; one alternate host via `--rt-url`, `$RT_URL`, or
  the config file; `create-ticket` with and without a Requestor,
  including `-n`. Also report anything that sends a credential or cookie
  to the wrong host or writes to RT when it should not. Docs that
  contradict the code are errors.
- OUT OF SCOPE: exotic URL forms (IPv6, userinfo, odd path prefixes,
  path case, IDNA). **Why:** only `https://host[/prefix]` is a real use.
- OUT OF SCOPE: cookie-file edge cases (slug collisions between hosts,
  concurrent sessions on one jar, migrating old jars). **Why:** one user,
  one or two hosts.
- OUT OF SCOPE: RT versions and configurations other than HGSC's
  (different `user/{login}` shapes, external auth, users without an
  EmailAddress beyond the error already raised). **Why:** there is one
  RT deployment to serve.
- OUT OF SCOPE: Windows and other non-Unix platforms. **Why:** the tools
  run on macOS and Linux only.
- OUT OF SCOPE: what counts as a usable CA bundle, from any source
  (directories of hashed certs, invalid or empty PEM, a chain that does
  not match the server). **Why:** a bad bundle fails at the TLS
  handshake with a clear enough error.
- OUT OF SCOPE: CA bundle path handling beyond the `~` expansion
  already done (relative paths, `$VAR`, symlinks). **Why:** not a real
  use.

## Settled

- Documenting that a credential (password or cookie) goes to a host other
  than the one it belongs to does not make it acceptable; report it as an
  error. Decided 2026-12-22 after a review of PR #32 passed over the
  password being sent to a non-default `--rt-url` host because the
  README described it.

## Branch: search-my-requests

Rules for this branch's subject only. Prune before the branch merges.

### Scope

- BAR: report what is wrong or broken on `search-tickets --mine --open`,
  `--owner LOGIN --open --queue sub`, `--requestor` and `--cc` alone and
  combined, and date/queue searches with no watcher filter, which must
  behave exactly as before. The TicketSQL `build_ticket_query()` emits
  must agree with the measured behaviour in `docs/rt-rest-1-subset.md`.
  Docs that contradict `--help` or the code are errors.
- OUT OF SCOPE: TicketSQL quoting beyond doubling single quotes
  (backslashes, injection). **Why:** the user queries their own RT with
  their own access; there is nothing to escalate to.
- OUT OF SCOPE: lifecycles where `__Active__` means something other than
  new, open, stalled. **Why:** one RT deployment.
- OUT OF SCOPE: validating watcher values. An unknown login or address
  matching nothing is RT's behaviour, not an error.
- OUT OF SCOPE: odd flag combinations (`--mine` with `--requestor`,
  duplicate values, statuses RT does not know) unless one yields a wrong
  result rather than a redundant or empty one.

### Settled
