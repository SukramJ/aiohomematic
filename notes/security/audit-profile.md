# Security audit profile

What a security audit of this library starts from. It is the input of the
owner's `security-audit` method, which several repositories share and which is
kept outside this one. The page describes structure, assumptions and decisions.
It never names an open finding.
Report a vulnerability privately through
[GitHub's private vulnerability reporting](https://github.com/SukramJ/aiohomematic/security/advisories/new).

aiohomematic connects Home Assistant to a Homematic CCU: it calls the CCU over
XML-RPC and JSON-RPC, and the CCU calls back over XML-RPC. It runs inside the
Home Assistant process, as part of homematicip_local.

## What is worth protecting

1. **Control of devices**: locks, doors, sirens, alarm, heating.
2. **The credentials of the CCU**, usually those of an administrator.
3. **The Home Assistant process**: its event loop, memory and file system.
4. **The truth of what is shown**: states and events decide automations.
5. **The release on PyPI**, which Home Assistant installs.

## Attackers

| Attacker                                   | Has                                                                    | In scope                                       |
| ------------------------------------------ | ---------------------------------------------------------------------- | ---------------------------------------------- |
| Peer on the network                        | can connect to the callback server; the protocol has no authentication | yes, the reference attacker                    |
| Web page in a user's browser               | can send requests to the callback server                               | yes                                            |
| Compromised or imitated CCU                | answers every call and calls back at will                              | yes, for the process and for other credentials |
| Someone on the path of a connection        | reads and changes plain HTTP, and TLS where it is not verified         | credentials that leave their connection        |
| Text from outside                          | names, addresses and values that enter scripts, paths, logs            | yes                                            |
| Reader of a log, a diagnostic or an export | the file a user publishes in an issue                                  | yes                                            |
| The program that uses the library          | configuration and calls                                                | no, but a trap in the interface is a result    |

## Entry points

| Entry point                              | Default      | Protection                                        | Code                                    |
| ---------------------------------------- | ------------ | ------------------------------------------------- | --------------------------------------- |
| XML-RPC callback server, `/` and `/RPC2` | on, one port | id of the registration with a random part, limits | `central/rpc_server.py`                 |
| `GET /health` on the same port           | on           | contains the state of the server only             | `central/rpc_server.py`                 |
| Answers of the XML-RPC interfaces        | on           | timeout, limit of size and total time             | `client/rpc_proxy.py`                   |
| Answers of the JSON-RPC API              | on           | timeout, limit of size, one redirect to HTTPS     | `client/json_rpc.py`                    |
| Values and names put into ReGa scripts   | on           | escaped, control characters refused               | `client/json_rpc.py`, `rega_scripts/`   |
| Backup and firmware download             | on call      | a session of the CCU, limit of size               | `client/json_rpc.py`                    |
| Caches on disk                           | on           | key made from a slug, atomic private write        | `store/storage.py`, `store/persistent/` |
| Session recorder                         | off          | started by the consumer, ends after 600 s         | `store/persistent/session.py`           |
| Detection of a backend                   | on call      | timeouts                                          | `backend_detection.py`                  |

## Outbound connections

| To                         | Trust                                                 | Code                  |
| -------------------------- | ----------------------------------------------------- | --------------------- |
| XML-RPC interfaces         | plain HTTP or TLS as configured; Basic authentication | `client/rpc_proxy.py` |
| JSON-RPC API and web pages | the same; session id after a login                    | `client/json_rpc.py`  |

TLS is off by default, and so is the check of the certificate (`DEFAULT_TLS`,
`DEFAULT_VERIFY_TLS` in `const.py`). The start logs a warning for both. The
detection of a backend tries TLS first.

## Expected from libraries

| Module                        | Expectation                                                                       |
| ----------------------------- | --------------------------------------------------------------------------------- |
| `xmlrpc.client` and `pyexpat` | no external entity is read, entity expansion is limited, a broken document raises |
| `aiohttp` server              | limits headers and the body, ends a connection that sends nothing                 |
| `aiohttp` client              | checks certificates with the given context                                        |
| openccu-data                  | texts and tables only                                                             |

## Checks that already run

| Check                                                  | Covers                             | Does not cover           |
| ------------------------------------------------------ | ---------------------------------- | ------------------------ |
| CodeQL for Python and for the workflows                | data flow in package and workflows | the XML-RPC protocol     |
| zizmor                                                 | known risky patterns in workflows  | the settings on GitHub   |
| bandit, ruff, pylint, mypy through prek                | known risky calls, types           | behaviour towards a peer |
| `script/lint_rega_scripts.py`                          | the form of the ReGa scripts       | the values put into them |
| `tests/`, contract tests, runs against a simulated CCU | behaviour, limits and refusals     | a real CCU               |

## Accepted by decision

| Decision                                                                                    | Where it is recorded                           |
| ------------------------------------------------------------------------------------------- | ---------------------------------------------- |
| The callback protocol has no authentication. The id of the registration stands in for it    | `store/persistent/callback_id.py`              |
| The callback server may listen on every interface, because the CCU calls back               | comment at `IP_ANY_V4` in `const.py`           |
| Callbacks are not limited to the address of the CCU, because containers translate addresses | `central/rpc_server.py`                        |
| TLS stays off by default, because the CCU comes with a self-signed certificate              | warning at the start                           |
| The addresses in the recorded test session are random and stay as they are                  | `docs/contributor/testing/session_playback.md` |

## Slices

The topic letters are those of the method's catalogue: A authentication, D trust
in the network position, E parsers, F injection, G files, H outbound requests, I
secrets, J concurrency, K supply chain.

| #   | Slice                              | Files                                                                                                                                  | Topics     | Last audit           |
| --- | ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- | ---------- | -------------------- |
| 1   | Callback server and what it drives | `central/rpc_server.py`, `central/coordinators/` (event, device, cache, client), `schemas/`, `store/dynamic/`, `central/events/bus.py` | A, D, E, J | 2026-12-31, ce9d51e2 |
| 2   | Calls to the CCU                   | `client/json_rpc.py`, `rpc_proxy.py`, `_rpc_errors.py`, `client/backends/`, `rega_scripts/`, `backend_detection.py`, `compat.py`       | A, E, F, H | 2026-12-31, ce9d51e2 |
| 3   | Files, exports, logs, secrets      | `store/`, `support/`, `central/config*.py`, `decorators.py`, `context.py`, `i18n.py`, incidents, session recorder                      | F, G, I    | 2026-12-31, ce9d51e2 |
| 4   | Commands and life cycle            | `client/` (interface client, retry, throttle, coalescer, breaker), connection recovery, `model/` data points, locks, sirens, hub       | B, J       | 2026-12-31, ce9d51e2 |
| 5   | Delivery                           | `.github/`, `script/`, `pyproject.toml`, `aiohomematic_test_support/`                                                                  | F, I, K    | 2026-12-31, ce9d51e2 |
