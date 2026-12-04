# ValueChange.\* — measured facts (2026-12-04)

Target: CCU 172.18.4.39, `CCU.getVersion` = 3.89.14.20261204, `dom.BuildLabel()` = R1.00.0388.0279.
Probe scripts and raw output were kept outside the repo (session scratchpad); every fact below is quoted from their output.
Upstream source: OpenCCU-Base `src/webui/www/api/methods/valuechange/*.tcl` (read at 29a8db15: common.tcl, subscribe.tcl, poll.tcl,
getvalues.tcl, unsubscribe.tcl), doc `src/webui/www/api/ValueChange.md`, merged via OpenCCU-Base PR #456 (29a8db15),
ReGaHss binaries 0279 via PR #461 (6f8a83e7). Not in any OpenCCU release yet (latest release 3.89.14.20261121).

## Availability

- `system.listMethods` lists `ValueChange.getValues/poll/subscribe/unsubscribe` (measured).
- methods.conf: `LEVEL USER`, ARGUMENTS `{_session_id_ client}` for poll (methods.conf:644-649).

## Shapes (measured)

- subscribe → `{"client": "206779201"}` (string of digits, random).
- getValues → `{"changes":[{"id":"7957","value":false},...],"lost":0}` — no `time` key. Default ids="sysvars".
- poll → `{"changes":[{"id":"7959","time":"2026-12-04 15:55:20","value":21.5}, ...],"lost":0}`.
- `time`: local time, second resolution, no TZ.
- Values: bool sysvar → true/false; alarm sysvar → true/false; float → 21.5 / 1.0; enum (value list) → index int 2;
  string → string, XML-unescaped correctly (`hä <x> & "q"` round-trips). Number sysvar ID 40 came back as `0` (int),
  ID 41 as `2`: numeric JSON may be int or float; mapping is by ReGa valtype (common.tcl:129-143: 2→bool, 4/16→number,
  else string).
- Errors are JSON-RPC error objects `{"name":"JSONRPCError","code":<int>,"message":<str>}`:
  - 404 `unknown client` (other session, after unsubscribe, after expiry)
  - 406 `invalid argument (ids: abc)`
  - 409 `no free client`
  - 400 `access denied ("USER" needed 0)` for an invalid session id

## Semantics (measured)

- Empty poll returns after maxWait (3.04 s for 3000).
- Writing the SAME value again produces a change entry (T5).
- Rapid changes of one var are all delivered in order, not coalesced (T6: 1.0, 2.0, 3.0).
- minWait=1500: poll returned 1.56 s after first change (T7).
- A waiting poll does not block other JSON-RPC calls: SysVar.getAll 0.05 s, ReGa.runScript 0.04 s,
  Interface.listDevices 0.06 s while two polls were waiting (A).
- Two clients in the same session both receive the same change (A).
- Two concurrent polls on the SAME client: the first returns early with an EMPTY result, the second gets the change (A2).
- Session binding: poll from another session → 404 (T9). `Session.renew` keeps the client usable (T10).
  Ownership is a file `/tmp/valuechange/<client>` with the session id (common.tcl:73-85, 92-109); a re-login
  (new session id) loses access to the client → 404.
- Sysvar created after subscribe (ids="sysvars") is reported as soon as its value is set (T11; creation script set State).
- Rename of a sysvar → no change entry (T12a). Delete of a sysvar → no change entry (T12b). => structure changes
  (create/delete/rename/metadata) are NOT signalled; a periodic structure scan is still needed.
- Buffer overflow: 700 writes → poll returned 499 changes + `lost: 201`; the OLDEST were dropped, newest kept (T14).
  Next poll empty, lost 0.
- maxWait=0 accepted; poll returns immediately (0.04 s).
- maxWait=90000 accepted silently, clamped to 60000 (poll returned after 60.06 s; common.tcl:46-57).
- minWait > maxWait accepted silently (clamped to maxWait, subscribe.tcl:31).
- Non-existent ids accepted (no error) (T18). ids as CSV string and as int array both accepted.
- Expiry: client with maxWait=2000 still alive when first polled after 5 s, gone (404) after 10 s (B). Doc: "after not
  polling for twice maxWait". So expiry is roughly 2×maxWait, not exact; a poll loop pausing longer must resubscribe.
- unsubscribe → `true` for a live client; `false` when ReGa had already expired it (owner file still there);
  404 when the owner file is gone (cleanup_unsub). Not an upstream bug.
- Client limit: 16 per ReGaHss, global across all sessions/integrations → 409 `no free client` (F).
- ABORTED POLL LOSES CHANGES: a poll whose HTTP connection is closed while it waits still completes server-side;
  a change made during or after the abort (before the server-side maxWait ends) is consumed by the dead poll.
  The next poll returns empty with `lost: 0` (I, both variants). => after any failed/timed-out/cancelled poll the
  client must re-read values (getValues) — `lost` does not cover this case.

## Device datapoints

- Subscribing all 1635 device datapoint IDs (880 of them CUxD) as an int/str array works; getValues with those ids
  returns 1635 entries; getValues without ids on that client returns 0 (default "sysvars" not subscribed there).
- `ids: "sysvars,<id>"` (mixed) accepted.
- Passive 120 s listen: 21 changes from HmIP-RF (UNREACH, CARRIER_SENSE_LEVEL, DUTY_CYCLE_LEVEL), BidCos-RF (STATE,
  WORKING) and alarm datapoints `AL-<addr>:0.UNREACH`. Datapoint names come from ReGa `Name()` = `Iface.ADDR:ch.PARAM`.
- CUxD: NOT MEASURED. No CUxD datapoint changed during the listen window and nothing was actuated on purpose. Whether
  CUxD/CCU-Jack datapoint changes reach ValueChange is unverified.
- aiohomematic does not know ReGa IDs of device datapoints today (fetch_all_device_data.fn keys by name); using device
  datapoints would need an id→name mapping script.

## Owner decision (2026-12-04)

- The feature is opt-in only, as an experimental feature via the existing enum `OptionalSettings`
  (aiohomematic/const.py:1302; read in aiohomematic/central/config.py:126, 467-471). The HA integration builds the
  "Experimental features" multi-select from `[str(v) for v in OptionalSettings]` (homematicip_local config_flow.py:959,
  1053; label strings.json:54), so a new enum member appears there without an integration change.

## Follow-up measurements (probe4.py / probe4b.py, 2026-12-04 16:3x)

- N1 unsubscribe while a poll waits: unsubscribe → `true`; the waiting poll returns at once with 404 `unknown client`.
- N2 getValues does NOT keep a client alive: maxWait=2000, getValues every 2 s, no poll → expired like the control
  client (both 404 by 12 s; getValues itself got 404 too).
- N3 `maxWait`/`minWait` as JSON strings ("3000"/"0") accepted; empty poll returned after 3.04 s.
- N4 `ids: []` accepted (client returned). Which objects it subscribes is not measured.
- N5 sysvar created via ReGa script WITHOUT State() → no change entry. `SysVar.createBool` needs `chnID`
  (402 `missing argument (chnID)`); creation via JSON API with an initial value is NOT MEASURED.
- N6 minWait=1500 with a change already buffered at poll start → poll returned after 1.56 s (minWait counts from poll start).
- N7 maxWait=1000, minWait=1000, change at 0.8 s → poll returned after 1.05 s: the maxWait deadline caps minWait.
- N8 getValues order is NOT ascending by id (40, 950, 41, 2989, 1183, ...; the probe var created last came last).
  Consumers must not rely on order.
- N9 maxWait=0: client expired (404) when first polled after 3 s.
- N10 aborted poll (closed after 0.5 s) followed immediately by a new poll: the new poll received a change made at 1.0 s.
  The loss of measurement I only happens when no new poll arrives before the change.
- N11 CCU clock (`system.Date`) and probe host clock equal to the second.
- N12 CUxD: `CUxD.CUX4000001:1.STATE` (ReGa id 7165) subscribed by id; `Interface.setValue` (interface CUxD,
  type "bool", value "True") → change `{"id":"7165","value":true}` delivered 0.04 s later. Restored to false afterwards
  (verified `.Value()` = false). CUxD device datapoint changes DO reach ValueChange (one datapoint, one change).
- Side note: a sysvar created by script got the name `zz_vc_probe4_f 1` (suffix added by ReGa); deletion by the
  unsuffixed name silently did nothing. Cleanup verified: 39 sysvars as before, no zz_vc_probe\* left.

## Owner decisions (2026-12-04, wizard)

1. Enum member `OptionalSettings.SYSVAR_VALUE_CHANGE`.
2. godevccu `Session.renew` keeps the session id (like the CCU, T10); replace TestRenewIssuesNewID.
3. `sys_scan_interval` stays 30 s in slice 1.
4. `ScheduleTimerConfig.sysvar_value_change_max_wait_ms = 30000`, `sysvar_value_change_min_wait_ms = 250`.
5. godevccu offers ValueChange by default, with an option to switch it off (fallback test).
6. Ship in aiohomematic as opt-in now, before an OpenCCU release has the API.
7. No ADR.
8. PLAN.md and FACTS.md go to docs/plans/.
