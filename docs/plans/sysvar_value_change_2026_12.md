# PLAN: ValueChange.\* long polling for system variable values (slice 1)

> **Status 2026-12-04:** owner questions answered — see "Owner decisions" in FACTS.md
> (`docs/plans/sysvar_value_change_facts_2026_12.md`). Section 9 items measured since: see "Follow-up measurements" there.
> Amendments applied below: G4 `GetValues` order, G5 off-switch, section 9.

Reference for CCU behaviour: `docs/plans/sysvar_value_change_facts_2026_12.md` and the TCL copies next to it. Every reference statement that lands in a comment, docstring, doc or changelog comes from a Fable fact note (CLAUDE.md "Which model does which work").

## 0. Scope

**In:** system variable VALUES via `ValueChange.subscribe/poll/getValues/unsubscribe` with `ids` omitted (default `"sysvars"`, measured), opt-in.

**Out:** device datapoints, including CUxD/CCU-Jack. Reasons:

- aiohomematic has no ReGa-id → datapoint mapping (FACTS "Device datapoints").
- CUxD delivery is NOT MEASURED.
- HmIP/BidCos already push via XML-RPC.
- The limit is 16 clients per ReGaHss.

Needed later for device datapoints:

- an id → (interface, address, parameter) ReGa script plus a contract test like `tests/contract/test_fetch_all_device_data_script_contract.py`;
- a measurement with an actuated CUxD and CCU-Jack datapoint;
- a decision on how it interacts with `push_updates`/MQTT, and routing into the event coordinator;
- datapoint ReGa ids in godevccu (`internal/state/regaids.go` has only devices and channels).

**CUxD/CCU-Jack invariants.** This slice does not touch:

- the interface sets in `const.py`;
- `client/backends/capabilities.py`, `client/backends/factory.py`, `client/interface_client.py`;
- `central/coordinators/connection_recovery.py`;
- `ping_pong`, `rpc_callback`, `push_updates`, last-event tracking or the callback-alive logic.

The listener writes only sysvar data points. `const.py` is on the CUxD checklist, so the coordinator runs the three checklist commands (CLAUDE.md lines 93-102) before the PR.

**Fallback.** If the feature is off, or any of the four methods is missing from `system.listMethods`, no listener task exists or it ends at once. Today's behaviour is unchanged.

**Versioning.** `git tag` shows `2026.12.1`, while `changelog.md` top and `const.py:22` say `2026.11.11`. Not resolved here: the coordinator checks `git tag --list '2026.12.*' | sort -V | tail -3` at implementation time. godevccu: `internal/hmconst/hmconst.go:11` says `0.12.0`, the changelog and tag say 0.14.0; check tags there too.

## 1. Facts found in the code that shape the design (verified)

- `MAX_CONCURRENT_HTTP_SESSIONS = 3` (`const.py:309`) sizes both the semaphore (`json_rpc.py:503`) and the internal `TCPConnector(limit=3)` (`json_rpc.py:477`). A waiting poll must take neither.
- `_send_post` shields the request (`json_rpc.py:2531`). A cancelled poll would keep running until `maxWait`, so the poll needs an unshielded path.
- `_check_supported_methods` (`json_rpc.py:1818-1828`) warns for every `_JsonRpcMethod` member the backend lacks. New members would warn on every released CCU.
- `_get_params` stringifies all values (`json_rpc.py:2573`). The probes sent `maxWait`/`minWait` as JSON ints; strings are not measured. The new path sends ints.
- A timeout is an `OSError`, so in `_do_post` it trips the circuit breaker and sets a connection issue (`json_rpc.py:2073-2091`). The poll must not go through `_do_post`.
- `_supported_methods` is fetched once per client lifetime, and `()` on error is cached (`json_rpc.py:1820`, `2248-2267`). After a CCU firmware update the integration must be reloaded to pick up the methods. Existing limitation; document it.
- The sysvar dp `data_type` is fixed at creation (`json_rpc.py:2631-2634`); `write_value` converts through `parse_sys_var` (`model/hub/data_point.py:262-276`). A pushed JSON number goes through the same conversion as a scanned value.
- The scheduler starts only in the non-`start_direct` branch with `enable_xml_rpc_server` (`central_unit.py:663-666`). The listener starts in the same place.
- Stop order is `_stop_scheduler` → clients → `logout` (`central_unit.py:690-696`). Unsubscribe must precede logout.
- godevccu `Session.renew` mints a new id and deletes the old one, while the handler answers `true` (`internal/session/session.go:138-165`, `handlers.go:176-181`). The client keeps using a dead id. T10 measured the opposite.
- godevccu `TestEveryMethodHasAPrivilegeLevel` (`internal/jsonrpc/schema_test.go:190`) requires a non-empty `info` per method. go-hmrpc's catalogue (local checkout v0.2.4; godevccu requires v0.2.6, not inspected) has no `ValueChange` entry.
- aiohomematic pins godevccu in `.godevccu-version` = `v0.11.0`; `script/install_godevccu.sh` downloads the release asset plus sha256; CI step at `.github/workflows/test-run.yaml:38`. Locally, `GODEVCCU_BIN` overrides it (`tests/helpers/godevccu_process.py:14,26`).

## 2. Execution order

1. **G1-G7** godevccu (one PR) → merge → tag `v0.15.0` (check tags first) → the release workflow publishes assets.
2. **A0** aiohomematic preparatory PR: `.godevccu-version` `v0.11.0` → `v0.14.0`, full gate, fix fallout. This isolates the 0.12-0.14 wire changes (ISO-8859-1, go-hmrpc) from this feature.
3. **A1-A9** aiohomematic feature PR, containing the pin bump to `v0.15.0`. During development: `GODEVCCU_BIN=/Users/markus/Documents/GitHub/godevccu/bin/godevccu` after `make build`.

## 3. godevccu steps

All steps are IMPL (Opus) unless marked. Wire statements in comments and CHANGELOG come from a Fable fact note. New files carry the header `// SPDX-License-Identifier: MIT` / `// Copyright (C) 2026 SukramJ.`

### G1 — change hook with ids (`internal/state/manager.go`)

- Line 19: `type SysVarCallback func(sv SystemVariable)`, a value copy taken under the lock.
- `SetSystemVariable` (323-338): take `snapshot := *sv` after the write and call `safeCallSysVar(cb, snapshot)`. Adapt `safeCallSysVar` (819).
- The only other user is `internal/state/manager_test.go:77`; adapt it.
- `AddSystemVariable` and `DeleteSystemVariable` keep firing nothing (T12; creation without `State()` is not measured).
- New `func (m *Manager) SetSystemVariableValueList(name, valueList string) bool`, under lock, no callback.

### G2 — setEnum bug (`internal/jsonrpc/handlers.go:1095-1107`)

Replace `sv.ValueList = valueList` (a write to a copy) with `h.State.SetSystemVariableValueList(name, valueList)`; return `-1` when it returns false. Test: `SysVar.setEnum`, then `SysVar.get` shows the new list.

### G3 — Session.renew keeps the id (owner question 2; do not implement before the answer)

- `internal/session/session.go` `Renew`: on a live session call `s.Touch()` and return `id`.
- Replace `TestRenewIssuesNewID` (`session_test.go:35`) and adapt `extra_test.go:105`.
- CHANGELOG "Fixed".

### G4 — new package `internal/valuechange/hub.go`

```go
package valuechange

const (
    MaxClients     = 16                  // measured: 409 beyond 16, global
    BufferSize     = 499                 // measured: 700 writes -> 499 changes + lost 201
    DefaultMaxWait = 30 * time.Second
    MaxWaitLimit   = 60 * time.Second    // measured clamp
)

type Change struct {
    ID      int
    Time    time.Time // zero in GetValues
    VarType string
    Value   any
}
type Result struct {
    Changes []Change
    Lost    int
}

var ErrUnknownClient = errors.New("unknown client") // -> 404
var ErrNoFreeClient = errors.New("no free client")  // -> 409

type Hub struct {
    mu      sync.Mutex
    clients map[string]*client // live in "ReGa"
    owners  map[string]string  // client id -> session id; models the owner file
    source  func() []*state.SystemVariable
    stop    chan struct{}
    MinExpiry time.Duration // floor of the idle limit, default 2s; tests set 0
}
type client struct {
    all      bool             // "sysvars"
    ids      map[int]struct{}
    maxWait, minWait time.Duration
    buf      []Change
    lost     int
    lastUsed time.Time  // subscribe, or end of the last poll
    polling  bool
    pollGen  uint64     // a newer poll bumps it
    wake     chan struct{} // closed and replaced on change, takeover, removal
}
```

Methods and semantics (M = measured in FACTS; S = simulator choice, listed in section 9):

- `Subscribe(owner string, all bool, ids []int, maxWait, minWait time.Duration) (string, error)`
  - Sweep expired clients first; `len(clients) >= MaxClients` → `ErrNoFreeClient` (M).
  - The id is a random decimal string, non-zero, unique (M: string of digits).
  - Store the owner.
- `Poll(owner, id string) (Result, error)`
  - Owner check: missing or different owner → `ErrUnknownClient` (M: other session → 404).
  - Owner matches but the client expired → delete the owner entry → `ErrUnknownClient` (common.tcl 158-161).
  - Takeover: bump `pollGen` and close `wake`. The older poll returns `Result{}` (empty, lost 0) at once (M, A2).
  - Wait until one of:
    - the first change, plus `minWait` since that change (M, T7), capped at poll start + `maxWait` (S);
    - changes already buffered at poll start: `minWait` counts from poll start (S);
    - `maxWait` reached → empty result (M);
    - `stop` closed → empty result.
  - The wait takes NO `context.Context`. A request whose connection was closed still completes and drains the buffer (M, "aborted poll loses changes").
  - On return: drain `buf`, return and reset `lost`, set `lastUsed = now`.
- `GetValues(owner, id string, all bool, ids []int) (Result, error)`: current values of the subscribed objects, `Time` zero, `Lost` 0 (M); in the hub's own enumeration order — the CCU's order is not by id (measured N8), so aiohomematic must not rely on order; `lastUsed` untouched (S).
- `Unsubscribe(owner, id string) (bool, error)`: owner mismatch or missing → `ErrUnknownClient`; live → remove both entries, `true`; expired with owner entry present → remove the owner, `false` (M). A poll waiting on a removed client returns `ErrUnknownClient` (S).
- `OnSysVarChange(sv state.SystemVariable)`: append to every client where `all` or `sv.ID ∈ ids`. On overflow drop the OLDEST and `lost++` (M, T14). Then wake. The same value again is a change (M, T5); nothing is coalesced (M, T6).
- Expiry: a client that is not polling and has `now - lastUsed > max(2*maxWait, MinExpiry)` is removed from `clients`; its `owners` entry stays. Checked lazily in every method. The real rule is "roughly 2×maxWait" (M: alive at 2.5×, gone at 5×). The simulator is stricter on purpose; say so in the package comment.
- `Close()`: close `stop`, idempotent (`sync.Once`).

### G5 — handlers (`internal/jsonrpc/valuechange.go`, new; plus `handlers.go`, `errors.go`, `ccuerrors.go`, `methodmeta.go`, `server.go`)

`errors.go`:

```go
func ErrCCU(code int, message string) *Error { return &Error{Code: code, Message: message} }
```

`ccuerrors.go` `ccuCodeFor`: first statement `if code > 0 { return code }`. Both error models then send 404/406/409 unchanged. The default model emits `{"code":404,"message":"unknown client"}`; the CCU model adds `"name":"JSONRPCError"`.

`handlers.go`:

- `Handlers` gets `ValueChange *valuechange.Hub`.
- `NewHandlers` creates it with `source = stateMgr.SystemVariables` and calls `stateMgr.RegisterSysVarCallback(h.ValueChange.OnSysVarChange)`. Guard `stateMgr == nil`.
- `Methods()` gains the four entries; `system.listMethods` follows automatically (`handlers.go:200-216`).

Shapes (M):

- `ValueChange.subscribe` → `{"client": "<digits>"}`.
  - `ids` is a CSV string or an array of strings/numbers. Split on `, \t\r\n`. Each token must match `^([0-9]+|sysvars)$`, else 406 `invalid argument (ids: <tok>)`. A non-empty value with no tokens → 406 `invalid argument (ids)`. Missing or `""` → `sysvars`. An empty array → default (S).
  - `maxWait`/`minWait` are JSON numbers or digit strings; anything else → 406 `invalid argument (maxWait: <v>)`. `maxWait` defaults to 30000 and is clamped to 60000; `minWait` defaults to 0 and is clamped to `maxWait` (M).
  - `ErrNoFreeClient` → 409 `no free client`.
- `ValueChange.poll` → `{"changes":[{"id":"2001","time":"2026-12-04 15:55:20","value":21.5}],"lost":0}`. `id` is a string; `time` is local time in the layout `2006-01-02 15:04:05`.
- `ValueChange.getValues` → the same without `time`, `lost` 0; `ids` as in subscribe.
- `ValueChange.unsubscribe` → `true`/`false`.
- A `client` not matching `^[0-9]+$`, and `ErrUnknownClient`, → 404 `unknown client`.
- The owner is `stringParam(params, "_session_id_")`.
- Value by `VarType`, mirroring common.tcl 129-143:
  - `BOOL`/`ALARM` → JSON bool (`true` for `true`, `"true"`, `"1"`, `1`);
  - `FLOAT`/`ENUM` → JSON number when numeric or a numeric string, else string;
  - everything else → string.

`methodmeta.go`: a new map `nightlyMethods`, kept separate from `extensionMethods` because these are CCU methods, not godevccu's. Four entries, level `"USER"` (M). The `info` text is godevccu's own wording taken from the TCL header comments; the real INFO strings of methods.conf are not measured. `metaFor` consults it after `extensionMethods`. Add `TestNightlyMethodsAreNotInTheCatalogue`, like `methodmeta_test.go:14`.

Off switch (owner decision 5): an option on the godevccu server/config (follow the existing option style in `pkg/godevccu`) that leaves the four methods out of `Methods()`, so `system.listMethods` does not list them; default on. Wire test: with the option off, `system.listMethods` lacks them and a call answers like any unknown method.

`server.go` `Stop()`: call `s.handlers.ValueChange.Close()` before `srv.Shutdown`, otherwise a waiting poll holds shutdown for 5 s.

### G6 — Go tests

`internal/valuechange/hub_test.go` (unit; `MinExpiry = 0`, waits ≤ 200 ms) and `internal/jsonrpc/valuechange_test.go` (wire; helpers `newStartedServer`/`callWithSid` from `jsonrpc_test.go:38-84`, style of `stage1_test.go:36`). One case per line:

- subscribe shape; default ids;
- 406 for `ids:"abc"`, including the message; 406 for `maxWait:"x"`;
- `maxWait` clamp to 60000 (assert the stored value, do not wait); `minWait` > `maxWait` clamped;
- an empty poll returns after `maxWait`;
- a change wakes the poll; same-value write → entry; three rapid writes → three entries in order;
- `minWait` delays the answer;
- two clients both receive the change;
- second poll on the same client: the first returns empty, the second gets the change;
- another session → 404; after unsubscribe → 404;
- expiry → poll 404; expiry → unsubscribe `false`, then 404;
- the 17th subscribe → 409, in both error models;
- 700 writes → 499 changes + `lost:201` with the newest kept, the next poll empty;
- a variable created after subscribe is reported once set; delete → no entry; setEnum → no entry;
- getValues has no `time`;
- value typing for BOOL/FLOAT/ENUM/STRING, including a string holding `<`, `&`, `"`;
- a poll whose HTTP request was cancelled still consumes a change, and the next poll is empty with `lost:0`;
- `Stop()` returns in under 1 s with a waiting poll;
- `system.listMethods` contains the four names with level USER.

Acceptance: `go test -race ./internal/valuechange/ ./internal/jsonrpc/ ./internal/state/ ./internal/session/`. The full `make test` and `make lint` run once in the coordinating session.

### G7 — docs, changelog, version (COORDINATOR)

- `CHANGELOG.md` `[Unreleased]`: Added (ValueChange.\*), Fixed (setEnum, Session.renew), Changed (callback signature is internal, no entry needed).
- `DOCUMENTATION.md`: a ValueChange section with the M/S split.
- `internal/hmconst/hmconst.go:11` → the release version.
- Tag after the merge.

## 4. aiohomematic steps

### A1 — constants, data, exception (COORDINATOR: wire and public surface)

`aiohomematic/const.py`

- `OptionalSettings` (line 1302): add `SYSVAR_VALUE_CHANGE = "SYSVAR_VALUE_CHANGE"`.
- `ScheduleTimerConfig`, after `sys_scan_interval` (216):

  ```python
  sysvar_value_change_max_wait_ms: int = 30000
  """Time a ValueChange.poll waits for changes (default: 30000 ms, the CCU caps it at 60000)."""

  sysvar_value_change_min_wait_ms: int = 250
  """Time a ValueChange.poll collects further changes after the first one (default: 250 ms)."""
  ```

  Reasons:

  - 30000 is the CCU default. Expiry is roughly 2×maxWait, so 30 s leaves about 30 s of slack between polls.
  - 250 ms keeps latency sub-second and collects script bursts into one answer. Nothing is lost: T6 shows all changes arrive.
  - `sys_scan_interval` stays 30.

- Next to `MAX_CONCURRENT_HTTP_SESSIONS` (309):
  ```python
  VALUE_CHANGE_POLL_TIMEOUT_MARGIN: Final = 10.0  # s on top of maxWait for the HTTP timeout
  VALUE_CHANGE_RETRY_INITIAL: Final = 5.0
  VALUE_CHANGE_RETRY_MAX: Final = 300.0
  VALUE_CHANGE_NO_FREE_CLIENT_RETRY: Final = 300.0
  VALUE_CHANGE_READY_CHECK_INTERVAL: Final = 1.0
  VALUE_CHANGE_STRUCTURE_SCAN_MIN_INTERVAL: Final = 10.0
  VALUE_CHANGE_UNSUBSCRIBE_TIMEOUT: Final = 5.0
  ```
- After `SystemVariableData` (2137):

  ```python
  @dataclass(frozen=True, kw_only=True, slots=True)
  class SysvarValueChange:
      """A value of a system variable reported by ValueChange.poll or ValueChange.getValues."""

      vid: str
      value: bool | float | int | str


  @dataclass(frozen=True, kw_only=True, slots=True)
  class SysvarValueChanges:
      """Answer of ValueChange.poll or ValueChange.getValues."""

      changes: tuple[SysvarValueChange, ...]
      lost: int
  ```

  The `time` key is dropped on purpose. It is CCU-local, second resolution, without a time zone, and clock skew is not measured. `write_at` stays `datetime.now()`, as in the scan.

`aiohomematic/exceptions.py`, after `ClientException`:

```python
class ValueChangeException(ClientException):
    """JSON-RPC error of a ValueChange.* method; keeps the error code of the backend."""

    def __init__(self, *args: Any, code: int) -> None:
        """Initialize the ValueChangeException."""
        super().__init__(*args)
        self.name = "ValueChangeException"
        self.code = code
```

`map_jsonrpc_error` stays untouched, so every other method behaves as today.

### A2 — JSON-RPC client (COORDINATOR) `aiohomematic/client/json_rpc.py`

- `_JsonKey`: add `CHANGES = "changes"`, `CLIENT = "client"`, `LOST = "lost"`, `MAX_WAIT = "maxWait"`, `MIN_WAIT = "minWait"`, in alphabetical position.
- `_JsonRpcMethod`: add `VALUE_CHANGE_GET_VALUES = "ValueChange.getValues"`, `VALUE_CHANGE_POLL = "ValueChange.poll"`, `VALUE_CHANGE_SUBSCRIBE = "ValueChange.subscribe"`, `VALUE_CHANGE_UNSUBSCRIBE = "ValueChange.unsubscribe"`.
- After `_CIRCUIT_BREAKER_BYPASS_METHODS`: `_VALUE_CHANGE_METHODS: Final = frozenset({...the four...})`. They are NOT added to `_RETRY_ON_DISCONNECT_METHODS`.
- `_check_supported_methods` (1822): the generator becomes `for method in _JsonRpcMethod if method not in _VALUE_CHANGE_METHODS and method not in self._supported_methods`.
- `__init__`:
  - line 477: `TCPConnector(limit=MAX_CONCURRENT_HTTP_SESSIONS + 1)`. The extra slot is for the waiting poll; the semaphore still caps all other calls at 3. HA passes its own session (`async_get_clientsession`), which this does not affect.
  - add `self._value_change_poll_lock: Final = asyncio.Lock()`.
- New methods:

```python
async def is_value_change_supported(self) -> bool:
    """Return True if the backend lists all ValueChange.* methods."""
    if self._supported_methods is None:
        await self._check_supported_methods()
    return self._supported_methods is not None and all(
        method in self._supported_methods for method in _VALUE_CHANGE_METHODS
    )

async def subscribe_value_changes(self, *, max_wait_ms: int, min_wait_ms: int) -> str:
    """Register a client for the value changes of all system variables and return its id."""
    result = await self._post_value_change(
        method=_JsonRpcMethod.VALUE_CHANGE_SUBSCRIBE,
        params={str(_JsonKey.MAX_WAIT): max_wait_ms, str(_JsonKey.MIN_WAIT): min_wait_ms},
        timeout=TIMEOUT,
    )
    return str(result[_JsonKey.CLIENT])

async def poll_value_changes(self, *, client_id: str, max_wait_ms: int) -> SysvarValueChanges:
    """Wait for value changes of a client. Never runs twice at the same time."""
    async with self._value_change_poll_lock:
        result = await self._post_value_change(
            method=_JsonRpcMethod.VALUE_CHANGE_POLL,
            params={str(_JsonKey.CLIENT): client_id},
            timeout=max_wait_ms / 1000 + VALUE_CHANGE_POLL_TIMEOUT_MARGIN,
        )
    return _convert_value_changes(result=result)

async def get_subscribed_values(self, *, client_id: str) -> SysvarValueChanges:
    """Return the current values of all system variables of a client."""
    result = await self._post_value_change(
        method=_JsonRpcMethod.VALUE_CHANGE_GET_VALUES,
        params={str(_JsonKey.CLIENT): client_id},
        timeout=TIMEOUT,
    )
    return _convert_value_changes(result=result)

async def unsubscribe_value_changes(self, *, client_id: str) -> bool:
    """Unregister a client."""
    result = await self._post_value_change(
        method=_JsonRpcMethod.VALUE_CHANGE_UNSUBSCRIBE,
        params={str(_JsonKey.CLIENT): client_id},
        timeout=TIMEOUT,
    )
    return result is True

async def _post_value_change(
    self, *, method: _JsonRpcMethod, params: Mapping[str, Any], timeout: float
) -> Any:
    """
    Send a ValueChange.* request and return its result.

    Separate from _do_post on purpose: no request semaphore (a waiting poll must not
    take a slot), no shield (a cancelled poll closes its connection), no retry, an own
    timeout, typed params, no circuit breaker accounting, no incident, and the error
    code is kept.
    """
    if not await self.is_value_change_supported():
        raise UnsupportedException(i18n.tr(key="exception.client.json_post.method_unsupported", method=method))
    if not self._circuit_breaker.is_available:
        raise CircuitBreakerOpenException(i18n.tr(key="exception.client.json_rpc.circuit_open", url=self._url))
    await self._login_or_renew()
    if not (session_id := self._session_id):
        raise ClientException(i18n.tr(key="exception.client.json_post.login_failed"))
    payload = compat.dumps(
        obj={
            "method": method,
            "params": {str(_JsonKey.SESSION_ID): session_id, **params},
            "jsonrpc": "1.1",
            "id": 0,
        }
    )
    try:
        async with self._client_session.post(
            url=self._url,
            data=payload,
            headers={"Content-Type": "application/json", "Content-Length": str(len(payload))},
            timeout=ClientTimeout(total=timeout),
            ssl=self._tls_context,
        ) as response:
            if response.status != 200:
                raise ClientException(i18n.tr(key="exception.client.json_post.http_status", status=response.status))
            json_response = await self._get_json_reponse(response=response)
    except (ClientError, OSError) as err:  # a timeout is an OSError
        self._mark_session_unverified()
        raise NoConnectionException(err) from err
    if error := json_response[_JsonKey.ERROR]:
        code = int(error.get("code", 0))
        message = str(error.get(_JsonKey.MESSAGE, ""))
        if code not in (404, 406, 409):
            # anything else may be a dead session: renew before the next request
            self._mark_session_unverified()
        if message.startswith("access denied") or code in (401, -32001):
            raise AuthFailure(message)
        raise ValueChangeException(
            i18n.tr(key="exception.client.json_rpc.value_change.error", method=method, code=code, message=message),
            code=code,
        )
    return json_response[_JsonKey.RESULT]
```

Module level:

```python
def _convert_value_changes(*, result: Any) -> SysvarValueChanges:
    """Convert the answer of ValueChange.poll / getValues."""
    try:
        return SysvarValueChanges(
            changes=tuple(
                SysvarValueChange(vid=str(change[_JsonKey.ID]), value=change[_JsonKey.VALUE])
                for change in result[_JsonKey.CHANGES]
            ),
            lost=int(result[_JsonKey.LOST]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ClientException(exc) from exc
```

Imports to add: `SysvarValueChange`, `SysvarValueChanges`, `VALUE_CHANGE_POLL_TIMEOUT_MARGIN` from const; `AuthFailure` (verify it is imported), `CircuitBreakerOpenException`, `ValueChangeException`.

Session recorder: ValueChange calls are NOT recorded (non-deterministic long polls).

Logging: DEBUG only inside the client; the listener owns the user-visible logs.

### A3 — protocols (COORDINATOR: public surface)

`aiohomematic/interfaces/client.py`: new `@runtime_checkable class SysvarValueChangeClientProtocol(Protocol)` with the five public methods of A2. `AioJsonRpcAioHttpClient` satisfies it structurally. It is NOT added to `ClientProtocol`.

`aiohomematic/interfaces/central.py`, next to `HubDataFetcherProtocol` (601):

```python
@runtime_checkable
class SysvarValueChangeSinkProtocol(Protocol):
    """Applies pushed system variable values."""

    @property
    def sysvar_scan_generation(self) -> int:
        """Return the number of completed system variable scans."""

    def apply_sysvar_value_changes(self, *, changes: tuple[SysvarValueChange, ...]) -> frozenset[str]:
        """Write the values to their data points; return the ids without a data point."""
```

Add both members to `HubProtocol` (`interfaces/model.py:2027`) as well. Export both protocols in `aiohomematic/interfaces/__init__.py`. `script/lint_all_exports.py` will tell.

### A4 — hub (IMPL) `aiohomematic/model/hub/hub.py`, `aiohomematic/central/coordinators/hub.py`

`Hub`:

- `__slots__` gains `"_sysvar_scan_generation"` and `"_sysvar_value_change_applied_at"`.
- `__init__`: `self._sysvar_scan_generation: int = 0`; `self._sysvar_value_change_applied_at: Final[dict[str, float]] = {}`.
- Add `from time import monotonic`.

```python
@property
def sysvar_scan_generation(self) -> int:
    """Return the number of completed system variable scans."""
    return self._sysvar_scan_generation

def apply_sysvar_value_changes(self, *, changes: tuple[SysvarValueChange, ...]) -> frozenset[str]:
    """Write pushed values to their data points; return the ids without a data point."""
    unknown: set[str] = set()
    write_at = datetime.now()
    applied_at = monotonic()
    for change in changes:
        if (dp := self._hub_data_point_manager.get_sysvar_data_point(vid=change.vid)) is None:
            unknown.add(change.vid)
            continue
        try:
            dp.write_value(value=change.value, write_at=write_at)
        except (ValueError, TypeError) as exc:
            _LOGGER.debug("APPLY_SYSVAR_VALUE_CHANGES: %s not convertible: %s", change.vid, exc)
            continue
        self._sysvar_value_change_applied_at[change.vid] = applied_at
    return frozenset(unknown)
```

`_update_sysvar_data_points` (896):

- First statement: `scan_started_at = monotonic()`, before the `await`.
- In the loop:
  ```python
  if dp := self._hub_data_point_manager.get_sysvar_data_point(vid=sysvar.vid):
      # a value pushed after this scan was requested is newer than the scan's value
      if self._sysvar_value_change_applied_at.get(sysvar.vid, 0.0) <= scan_started_at:
          dp.write_value(value=sysvar.value, write_at=datetime.now())
  ```
- In the `missing_variable_ids` branch, pop those ids from `_sysvar_value_change_applied_at`.
- Last statement of the method, reached only on a completed scan: `self._sysvar_scan_generation += 1`.

Filtering stays where it is today: `IGNORE_SYSVARS_BY_ID`, the markers (`json_rpc.py:1112-1121`) and `_clean_variables` (`hub.py:913`). A filtered variable never gets a data point, so a pushed value for it lands in `unknown` and is dropped by the listener (A5). The conversion is the existing `write_value` → `_convert_value` → `parse_sys_var`, looked up by `vid`.

`HubCoordinator` (class line 59): add `SysvarValueChangeSinkProtocol` to the bases; the two members delegate to `self._hub`.

### A5 — listener (COORDINATOR writes the loop; the test scaffolding is IMPL)

New file `aiohomematic/central/sysvar_value_change.py`. Style reference: `central/scheduler.py` start/stop (259-285).

```python
class SysvarValueChangeListener:
    """Keeps system variable values current through ValueChange long polling."""

    def __init__(
        self,
        *,
        central_info: CentralInfoProtocol,
        config_provider: ConfigProviderProtocol,
        primary_client_provider: PrimaryClientProviderProtocol,
        value_change_client: SysvarValueChangeClientProtocol,
        sysvar_sink: SysvarValueChangeSinkProtocol,
        hub_data_fetcher: HubDataFetcherProtocol,
        hub_data_point_manager: HubDataPointManagerProtocol,
    ) -> None:
        ...
        self._active: bool = False
        self._task: asyncio.Task[None] | None = None
        self._client_id: str | None = None
        self._foreign_vids: Final[set[str]] = set(IGNORE_SYSVARS_BY_ID)
        self._last_triggered_scan: float = 0.0

    async def start(self) -> None:
        if self._active:
            return
        self._active = True
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if not self._active:
            return
        self._active = False
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self._discard_client()

    @property
    def _ready(self) -> bool:
        client = self._primary_client_provider.primary_client
        return (
            client is not None
            and client.available
            and self._central_info.state in (CentralState.RUNNING, CentralState.DEGRADED)
            and self._sysvar_sink.sysvar_scan_generation > 0
        )

    async def _run(self) -> None:
        timer = self._config_provider.config.schedule_timer_config
        retry_delay = VALUE_CHANGE_RETRY_INITIAL
        failure_logged = False
        resubscribed = False  # a 404 was answered by an immediate resubscribe, no poll since
        while self._active:
            if not self._ready:
                await asyncio.sleep(VALUE_CHANGE_READY_CHECK_INTERVAL)
                continue
            try:
                if not await self._value_change_client.is_value_change_supported():
                    _LOGGER.info(i18n.tr(key="log.central.sysvar_value_change.unsupported", name=self._central_info.name))
                    return
                self._client_id = await self._value_change_client.subscribe_value_changes(
                    max_wait_ms=timer.sysvar_value_change_max_wait_ms,
                    min_wait_ms=timer.sysvar_value_change_min_wait_ms,
                )
                await self._resync()  # values changed before the subscribe, or while no client existed
                if failure_logged:
                    _LOGGER.info(i18n.tr(key="log.central.sysvar_value_change.recovered", name=self._central_info.name))
                    failure_logged = False
                while self._active and self._ready:
                    result = await self._value_change_client.poll_value_changes(
                        client_id=self._client_id, max_wait_ms=timer.sysvar_value_change_max_wait_ms
                    )
                    retry_delay = VALUE_CHANGE_RETRY_INITIAL
                    resubscribed = False
                    await self._apply(changes=result.changes)
                    if result.lost > 0:  # buffer overflow: the oldest changes are gone
                        await self._resync()
                await self._discard_client()  # not ready any more
                continue
            except ValueChangeException as exc:
                if exc.code == 404 and not resubscribed:
                    # expired, session replaced or ReGa restarted: new client, then resync
                    self._client_id = None
                    resubscribed = True
                    continue
                if exc.code == 409:
                    delay = VALUE_CHANGE_NO_FREE_CLIENT_RETRY
                    key = "log.central.sysvar_value_change.no_free_client"
                else:
                    delay, retry_delay = retry_delay, min(retry_delay * 2, VALUE_CHANGE_RETRY_MAX)
                    key = "log.central.sysvar_value_change.failed"
                reason = extract_exc_args(exc=exc)
            except BaseHomematicException as exc:  # timeout, no connection, auth, circuit breaker open
                delay, retry_delay = retry_delay, min(retry_delay * 2, VALUE_CHANGE_RETRY_MAX)
                key = "log.central.sysvar_value_change.failed"
                reason = extract_exc_args(exc=exc)
            if not failure_logged:
                _LOGGER.warning(i18n.tr(key=key, name=self._central_info.name, reason=reason, seconds=int(delay)))
                failure_logged = True
            # A failed poll may still run on the backend and take changes; its client is
            # never polled again. The next round subscribes anew and reads all values.
            await self._discard_client()
            await asyncio.sleep(delay)

    async def _resync(self) -> None:
        if self._client_id is None:
            return
        result = await self._value_change_client.get_subscribed_values(client_id=self._client_id)
        await self._apply(changes=result.changes)

    async def _apply(self, *, changes: tuple[SysvarValueChange, ...]) -> None:
        if not changes:
            return
        unknown = self._sysvar_sink.apply_sysvar_value_changes(changes=changes) - self._foreign_vids
        if not unknown or monotonic() - self._last_triggered_scan < VALUE_CHANGE_STRUCTURE_SCAN_MIN_INTERVAL:
            return
        # an id without a data point: a new system variable or a filtered one
        self._last_triggered_scan = monotonic()
        generation = self._sysvar_sink.sysvar_scan_generation
        await self._hub_data_fetcher.fetch_sysvar_data(scheduled=False)
        if self._sysvar_sink.sysvar_scan_generation != generation:
            self._foreign_vids.update(
                vid for vid in unknown if self._hub_data_point_manager.get_sysvar_data_point(vid=vid) is None
            )

    async def _discard_client(self) -> None:
        if (client_id := self._client_id) is None:
            return
        self._client_id = None
        with contextlib.suppress(BaseHomematicException, TimeoutError):
            async with asyncio.timeout(VALUE_CHANGE_UNSUBSCRIBE_TIMEOUT):
                await self._value_change_client.unsubscribe_value_changes(client_id=client_id)
```

Hazard coverage:

| Hazard                                                | Handling                                                                                                               |
| ----------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| aborted / cancelled / timed-out poll (`lost` stays 0) | any exception → discard the client → backoff → subscribe → `getValues`                                                 |
| `lost > 0`                                            | apply the delivered changes (the newest are kept), then `getValues`                                                    |
| 404 (expiry, re-login, ReGa restart)                  | immediate resubscribe plus resync; a second 404 without a successful poll goes to backoff, so no hot loop              |
| 409                                                   | warn once, retry after 300 s; the 30 s scan keeps running                                                              |
| two concurrent polls on one client                    | one task, `_value_change_poll_lock`, and a client is never reused after a failed poll                                  |
| HTTP timeout vs `maxWait`                             | timeout = `maxWait` + 10 s                                                                                             |
| starving other calls                                  | no semaphore, connector +1, no shield                                                                                  |
| structure changes not signalled                       | the 30 s scan is unchanged                                                                                             |
| new id in a change                                    | triggered scan, at most one per 10 s; ids still without a data point after a completed scan are remembered as filtered |
| stop                                                  | cancel, then unsubscribe (5 s cap), before logout                                                                      |
| scan overwriting a newer pushed value                 | stamp guard in A4                                                                                                      |
| replay after resync                                   | the buffer may replay older values after `getValues`; it ends on the newest one (order is measured)                    |

Known leak: a subscribe cancelled in flight leaves a client that the CCU drops after roughly 2×maxWait.

### A6 — wiring (COORDINATOR: `central/config.py` is a protected path)

`aiohomematic/central/config.py` `model_post_init` (461): add `self._sysvar_value_change_enabled = OptionalSettings.SYSVAR_VALUE_CHANGE in self.optional_settings and self.enable_sysvar_scan`. Add the private attr and a read property `sysvar_value_change_enabled` like the neighbouring `_session_recorder_*` ones; also on `ConfigProviderProtocol`'s config type if the neighbours are declared there (`interfaces/central.py:130-205`).

`aiohomematic/central/central_unit.py`:

- After the scheduler construction (264):
  ```python
  self._sysvar_value_change_listener: Final = SysvarValueChangeListener(
      central_info=self,
      config_provider=self,
      primary_client_provider=self._client_coordinator,
      value_change_client=self._json_rpc_client,
      sysvar_sink=self._hub_coordinator,
      hub_data_fetcher=self._hub_coordinator,
      hub_data_point_manager=self._hub_coordinator,
  )
  ```
- `_start_scheduler` (968): after the scheduler task, `if self._config.sysvar_value_change_enabled:` start the listener via `self._looper.create_task(target=self._sysvar_value_change_listener.start(), name=f"start_sysvar_value_change_{self.name}")`.
- `_stop_scheduler` (980): `await self._sysvar_value_change_listener.stop()` before `await self._scheduler.stop()`. It is a no-op when the listener was never started.

### A7 — i18n (IMPL, `model: "sonnet"`; the German wording is checked against the fact note)

Order: `aiohomematic/strings.json` → `aiohomematic/translations/de.json` → `python script/check_i18n_catalogs.py --fix` (syncs `en.json`) → `python script/check_i18n.py`.

Keys (English text; write the German to match):

- `exception.client.json_rpc.value_change.error`: `{method} failed: {code} {message}`
- `log.central.sysvar_value_change.unsupported`: `SYSVAR_VALUE_CHANGE: The backend of {name} does not offer ValueChange. System variables are read by the periodic scan only.`
- `log.central.sysvar_value_change.no_free_client`: `SYSVAR_VALUE_CHANGE: All ValueChange clients of the backend of {name} are in use [{reason}]. Next attempt in {seconds}s. System variables are read by the periodic scan meanwhile.`
- `log.central.sysvar_value_change.failed`: `SYSVAR_VALUE_CHANGE: Waiting for value changes failed for {name} [{reason}]. Next attempt in {seconds}s. System variables are read by the periodic scan meanwhile.`
- `log.central.sysvar_value_change.recovered`: `SYSVAR_VALUE_CHANGE: Value changes of system variables are received again for {name}.`

### A8 — tests

**Unit, JSON-RPC** (IMPL): new class `TestJsonRpcValueChange` in `tests/test_client_json_rpc_client.py`, using the fixtures `mock_json_rpc_server` and `aiohttp_session` (pattern at lines 452-472). Cases:

- `is_value_change_supported` true and false;
- `_check_supported_methods` does not warn when only the four are missing;
- the subscribe payload carries int `maxWait`/`minWait` and no `ids`;
- the poll result is converted (bool, int, float, str); a malformed result → `ClientException`;
- 404/406/409 → `ValueChangeException.code`;
- `access denied` → `AuthFailure` and the session is unverified;
- timeout → `NoConnectionException`, with the circuit breaker untouched;
- the poll does not take `_http_session_semaphore`: hold all three slots, and the poll still completes;
- a second `poll_value_changes` waits for the lock;
- a cancelled poll releases the lock.

**Unit, listener** (IMPL from the coordinator's guard spec): new `tests/test_central_sysvar_value_change.py` with a fake `SysvarValueChangeClientProtocol` and a fake sink; patch the `VALUE_CHANGE_*` delays in the module. One case per row of the hazard table, plus:

- no subscribe before the first scan;
- an unsupported backend ends the task with a single INFO;
- `stop()` unsubscribes;
- `stop()` during a waiting poll;
- a filtered id triggers one scan and then none.

**Unit, hub** (IMPL): in `tests/test_central_hub_coordinator.py`:

- apply by `vid`; unknown ids are returned;
- a non-convertible value is skipped;
- a scan requested before a push does not overwrite the pushed value;
- the generation increments only on a completed scan.

**Contract** (guard agent, spec by Fable; bite proof required): new `tests/contract/test_sysvar_value_change_contract.py`:

- the four wire method names;
- param names `client`, `maxWait`, `minWait`;
- `OptionalSettings.SYSVAR_VALUE_CHANGE.value == "SYSVAR_VALUE_CHANGE"`;
- `ValueChangeException` is a `ClientException` with `.code`;
- `_VALUE_CHANGE_METHODS` is excluded from the required-method check;
- `AioJsonRpcAioHttpClient` satisfies `SysvarValueChangeClientProtocol`, and `HubCoordinator` satisfies `SysvarValueChangeSinkProtocol`;
- `ClientProtocol` has none of the five methods;
- `BackendCapabilities` field set unchanged.

Also add an enum member assertion to `tests/contract/test_enum_constants_contract.py:616`. Update `tests/contract/test_exception_hierarchy_contract.py` and `test_protocol_interfaces_contract.py` if they enumerate members.

**godevccu integration** (IMPL): new `tests/test_central_godevccu_value_change.py`. Add a fixture `central_unit_openccu_value_change` in `tests/conftest.py`: a copy of `central_unit_openccu` (298-345) without `start_direct=True`, so the scheduler and listener start (verify the fixture then reaches RUNNING; if it does not, start the listener explicitly in the fixture and say so). Further settings: `optional_settings=(OptionalSettings.SYSVAR_VALUE_CHANGE,)`, `schedule_timer_config=ScheduleTimerConfig(sysvar_value_change_max_wait_ms=1000, sysvar_value_change_min_wait_ms=0, sys_scan_interval=3600)`. The huge scan interval makes a pushed update provable. Cases:

- after one manual `fetch_sysvar_data(scheduled=False)`, set `Presence` through `central.json_rpc_client` and see the dp value change within 2 s without a scan;
- unsubscribe the listener's client behind its back → the next change still arrives (404 → resubscribe + resync);
- `stop()` leaves no client: a later `unsubscribe` with the old id answers 404.

Acceptance commands per agent: `pytest -n <share> tests/<file>`. The full gate (`pytest tests/`, `prek run --all-files`, the grep and `ruff check --select F401,F841` of CLAUDE.md 631-637) runs once in the coordinating session.

### A9 — docs, changelog, version (COORDINATOR; Fable fact note → Opus writes → Fable reads once)

- `docs/user/advanced/optional_settings.md` and `.de.md`: a new table section for user-facing settings with `SYSVAR_VALUE_CHANGE`, covering:
  - what it does;
  - that it needs a CCU listing `ValueChange.*` (today the OpenCCU nightly only; no release);
  - the fallback;
  - the 16-client limit;
  - that the integration must be reloaded after a CCU update;
  - that the scan stays at 30 s.
- `docs/architecture/data_flow.md`: the sysvar path, push plus scan (check that the file covers hub refresh; if it does not, use `docs/architecture.md`).
- `docs/reference/api/public_api.md`: the new protocols, the `ScheduleTimerConfig` fields and the exception, if the file lists such items.
- `docs/adr/`: next free number, only if the owner wants one (question 8).
- `python script/check_docs_references.py`.
- No migration guide: nothing breaks.
- `changelog.md` plus `const.py:VERSION` in one commit, after the tag check. The bullet text is left to the coordinator. Flag it as a minor feature (opt-in), and mention the pin bump and `TCPConnector` +1.
- `.godevccu-version` → `v0.15.0`.

## 5. Stop conditions for every impl/guard brief

Stop on any of:

- a new dependency;
- a change to `ClientProtocol`, `BackendCapabilities` or the interface sets;
- a change to `_do_post`, `_send_post` or `map_jsonrpc_error`;
- a change to credential handling;
- a godevccu default wire answer other than those listed in G1-G5;
- a test that needs a CCU behaviour marked S or "not measured".

## 6. What stays as today

- `sys_scan_interval` and all scheduler jobs.
- `get_all_system_variables`.
- Capability sets.
- WARNING and incident handling for all existing methods.
- Session handling.
- `_do_post`.

## 7. Risks

- The pin jump v0.11.0 → v0.14.0 may break unrelated tests (A0 isolates this).
- The godevccu renew change (G3) is a default-behaviour change.
- 250 ms `minWait` under very chatty scripts: one request per 250 ms at worst. The CGI cost on the CCU is not measured.
- Experimental API: shapes may change before an OpenCCU release.

## 8. Follow-up slices (not in this plan)

- Raise the structure scan interval when the listener is healthy.
- Device datapoints (section 0).
- Programs.

## 9. Not measured — do not state as CCU behaviour anywhere

Measured since the first draft (FACTS.md "Follow-up measurements"): unsubscribe ends a waiting poll with 404 (N1);
getValues does not count as activity (N2); string maxWait/minWait accepted (N3); `ids: []` accepted (N4);
minWait counts from poll start and is capped by the maxWait deadline (N6, N7); getValues order not by id (N8);
maxWait=0 expires within 3 s (N9); an immediate re-poll after an abort receives later changes (N10); clocks equal (N11);
CUxD datapoint changes are delivered (N12, one datapoint).

Still not measured:

- which objects `ids: []` subscribes;
- a change entry for `SysVar.create*` with an initial value via the JSON API (needs `chnID`);
- the exact expiry rule (only bounds: alive at 2.5×maxWait, gone at 5×);
- the INFO texts in methods.conf;
- CCU CPU cost per poll;
- CCU-Jack delivery (no CCU-Jack on the test CCU).

godevccu's choices for these are marked S in G4/G5 and must be labelled as simulator choices in its docs.

### Critical Files for Implementation

- /Users/markus/Documents/GitHub/aiohomematic/aiohomematic/client/json_rpc.py
- /Users/markus/Documents/GitHub/aiohomematic/aiohomematic/central/sysvar_value_change.py (new)
- /Users/markus/Documents/GitHub/aiohomematic/aiohomematic/model/hub/hub.py
- /Users/markus/Documents/GitHub/godevccu/internal/valuechange/hub.go (new)
- /Users/markus/Documents/GitHub/godevccu/internal/jsonrpc/handlers.go
