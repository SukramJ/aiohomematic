# Resilience audit profile

What a resilience audit of this library starts from. It is the input of the
owner's `resilience-audit` method, which several repositories share and which
is kept outside this one. The page describes structure, promises and decisions.
It never names an open finding.

aiohomematic has no process and no installation of its own. It runs inside Home
Assistant, as part of homematicip_local. "State" is what it keeps in the
directory the host gives it and what the host keeps on its behalf; "events" are
what the host and the CCU do to it. A restart is a new `CentralUnit` in the same
or in a new process.

## What a user would lose

1. **The identity of entities.** A changed `unique_id` is a new entity: history,
   automations, dashboards and names of the user are gone.
2. **Control and truth after an outage**: devices that stay unavailable, or show
   an old value as if it were live, until someone reloads the integration.
3. **The event loop of Home Assistant**, if a call, a stop or a clean-up blocks.
4. **Devices that are missing or incomplete** after a start with damaged or
   outdated descriptions.
5. **Time**: the caches can be fetched again, but the start takes longer.
6. **The history of incidents**, which only serves the diagnosis.

## State

Kept by the library, as files named `<slug of the central's name>_<key>.json` in
`cache/` below `storage_directory`. All four are written whole to a temporary
file that replaces the old one (`support/file_ops.py`).

| State                 | Written when                                    | Can it be recreated | Version mark        | Code                                             |
| --------------------- | ----------------------------------------------- | ------------------- | ------------------- | ------------------------------------------------ |
| Device descriptions   | after they were fetched, at the stop            | yes, from the CCU   | `_schema_version` 2 | `store/persistent/device.py`                     |
| Paramset descriptions | after they were fetched, at the stop            | yes, from the CCU   | `_schema_version` 4 | `store/persistent/paramset.py`                   |
| Incidents             | 2 s after the last incident                     | no                  | none                | `store/persistent/incident.py`                   |
| Callback id           | once, before the first registration             | a new one is made   | `_schema_version` 1 | `store/persistent/callback_id.py`                |
| Session recordings    | at the end of a recording, as ZIP in `session/` | no                  | none                | `store/persistent/session.py`                    |
| Values, names, rooms  | memory only                                     | yes, from the CCU   | -                   | `store/dynamic/`                                 |
| Commands on their way | memory only                                     | no                  | -                   | `client/command_throttle.py`, `command_retry.py` |

Kept by the host or by the CCU:

| State                       | Made from                                                                      | Code                                               |
| --------------------------- | ------------------------------------------------------------------------------ | -------------------------------------------------- |
| `unique_id` of an entity    | address and parameter; for the hub, virtual remotes and CUxD also `central_id` | `generate_unique_id` in `model/support.py`         |
| `unique_id` of a channel    | address; for virtual remotes also `central_id`                                 | `generate_channel_unique_id` in `model/support.py` |
| Interface id                | name of the central and interface                                              | `client/config.py`                                 |
| Registration at the CCU     | callback address, port and callback id                                         | `client/interface_client.py`                       |
| Session at the JSON-RPC API | login                                                                          | `client/json_rpc.py`                               |

## Supported upgrades

| From                                                                  | To      | Way back                                                                                                                   | Where it is promised                     |
| --------------------------------------------------------------------- | ------- | -------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------- |
| 2026.7.1 and newer (homematicip_local 2.8.0), versions may be skipped | current | supported: files of a newer schema are recognised, discarded and fetched again. Counts from the release that implements it | here, decided by the owner on 2027-01-01 |

Versions with a different format of the files: paramset schema 3 before
2026.6.8, 4 since then; device schema 2 since January 2026;
the callback id exists since 2026.12.17. An older schema without a migration
clears device and paramset descriptions together, and they are fetched again
(`load_all` in `central/coordinators/cache.py`).

`docs/migrations/` describes changes of the API and of `unique_id`s.

## Dependencies

| Needs                        | If it is gone at start                                                                                                                          | If it goes while running                                                     | Code                                                       |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------- | ---------------------------------------------------------- |
| XML-RPC interface of the CCU | waits up to 60 s for the port; without any client central `FAILED`, if only some are missing `DEGRADED`; a retry every 60 s completes the start | staged recovery, 8 attempts with a pause of 5 to 60 s, then every 60 s       | `central/coordinators/client.py`, `connection_recovery.py` |
| JSON-RPC API of the CCU      | port is checked before the first client; a refused login is tried 5 times                                                                       | circuit breaker, paused scheduler jobs, a growing pause after refused logins | `client/json_rpc.py`, `central/scheduler.py`               |
| Callbacks from the CCU       | no events                                                                                                                                       | no event or answered ping for 180 s counts as a lost connection              | `client/interface_client.py`, `store/dynamic/ping_pong.py` |
| Port for the callback server | central `FAILED` and a retry every 60 s                                                                                                         | not stated                                                                   | `central/central_unit.py`, `central/rpc_server.py`         |
| MQTT for CUxD and CCU-Jack   | polling by default; events by MQTT come from the host                                                                                           | no ping; not stated                                                          | `docs/architecture/protocol_selection_guide.md`            |
| Storage directory            | a failed load is logged and the caches are rebuilt; without storage the callback id lives as long as the process                                | a failed save is logged                                                      | `store/persistent/base.py`, `callback_id.py`               |

## Promises

| Event                                 | What the documentation promises                                            | Where                                          |
| ------------------------------------- | -------------------------------------------------------------------------- | ---------------------------------------------- |
| CCU restarts                          | automatic reconnection                                                     | `README.md`, `docs/getting_started.md`         |
| Connection lost and back              | data points remain, entities keep their ids, states are updated            | `docs/developer/homeassistant_lifecycle.md`    |
| CCU and Home Assistant start together | no false request for new credentials, no manual intervention               | `docs/adr/0017-startup-auth-error-handling.md` |
| Crash while a file is written         | temporary file, then rename                                                | `docs/adr/0011-storage-abstraction.md`         |
| Schema of a cache changes             | both caches are cleared and rebuilt together                               | `docs/architecture/caching.md`                 |
| Command is not confirmed              | the value goes back after 30 s                                             | `docs/architecture/value_resolution.md`        |
| Opening command during an outage      | is not repeated                                                            | `changelog.md`, 2026.12.17                     |
| Stop                                  | clients stop, subscriptions and sessions end                               | `docs/developer/homeassistant_lifecycle.md`    |
| Stop while the CCU does not answer    | the whole stop takes at most 30 s                                          | here, decided by the owner on 2027-01-01       |
| Full disk, damaged file               | the last complete files stay, a damaged file is fetched again and replaced | `tests/test_store_resilience.py`               |
| New own address                       | determined again before each registration                                  | `tests/test_central_outages.py`                |
| Clock change                          | no effect on polling and recovery                                          | `tests/test_long_run.py`                       |
| New address of the CCU                | not stated                                                                 | -                                              |

## Growth

| What grows with time or use           | Limit                                                 | Code                                    |
| ------------------------------------- | ----------------------------------------------------- | --------------------------------------- |
| Incidents                             | 50 per type, 7 days                                   | `store/persistent/incident.py`          |
| Journal of the connection             | 100 entries, 30 minutes                               | `store/types.py`                        |
| Sent commands                         | 500 per interface, 60 s                               | `store/dynamic/command.py`              |
| Open and unknown pings                | 100 per interface, 300 s                              | `store/dynamic/ping_pong.py`            |
| Keys of metrics                       | 10000 per kind                                        | `metrics/observer.py`                   |
| History of the central's states       | 100                                                   | `central/state_machine.py`              |
| Tasks of callbacks                    | 10000; device callbacks 1000 per interface            | `central/rpc_server.py`                 |
| Running session recording             | 600 s                                                 | `store/persistent/session.py`           |
| Files of recordings with a time stamp | none; one per request of the user                     | `store/persistent/session.py`           |
| Commands that wait for the throttle   | none; drained at the set interval                     | `client/command_throttle.py`            |
| Devices whose creation is delayed     | the devices the CCU has                               | `central/coordinators/device.py`        |
| Background tasks of the library       | none; one per published event                         | `async_support.py`                      |
| Subscriptions of the event bus        | the devices that exist; a removed device ends its own | `central/events/bus.py`                 |
| Memoized visibility of parameters     | the parameters that exist (ADR 0005)                  | `store/visibility/parameter_decider.py` |

## Checks that already run

| Check                                                                                                                        | Covers                                                                          | Does not cover                                          |
| ---------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------- | ------------------------------------------------------- |
| `tests/test_store_persistent.py`, `test_store_files.py`, `test_central_cache_coordinator.py`, `test_store_resilience.py`     | round trip, outdated version, unusable content, failed write keeps the old file | a power cut                                             |
| `tests/test_store_callback_id.py`                                                                                            | the id survives a restart, storage that fails                                   | a registration left behind by an older version          |
| `tests/test_naming_and_unique_id.py`, `tests/contract/test_unique_id_routing_key_contract.py`, `tests/test_upgrade.py`       | form of the ids                                                                 | programs and system variables                           |
| `tests/test_connection_recovery.py`, `test_integration_reconnection.py`, `contract/test_connection_recovery_contract.py`     | stages, retries, heartbeat, mostly with mocks                                   | a CCU that restarts and lists fewer devices for a while |
| `tests/test_client_xml_rpc_boundaries.py`, `test_client_json_rpc_boundaries.py`, `contract/test_callback_server_contract.py` | time limits, sizes, a hanging call at the stop                                  | -                                                       |
| `tests/test_central_godevccu*.py`, `test_central_outages.py`, `test_long_run.py`                                             | start, stop, outages and removal against a simulated CCU                        | runs of days                                            |
| no fixture for lingering tasks, threads or timers in `tests/conftest.py`                                                     | -                                                                               | leaks                                                   |

## Accepted by decision

| Limit                                                                                                                          | Where it is recorded                                          |
| ------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------- |
| The cache of visible parameters has no limit and ends with the process                                                         | `docs/adr/0005-unbounded-parameter-visibility-cache.md`       |
| A start may be delayed by about 105 s while the CCU is not ready                                                               | `docs/adr/0017-startup-auth-error-handling.md`                |
| CUxD `unique_id`s changed once in 2026.8.7; the consumer migrates its registry                                                 | `docs/migrations/cuxd_unique_id_scoping_migration_2026_08.md` |
| The ids of programs and system variables changed in 2026.8.8 from the name to the id of the CCU; there is no way back for them | `changelog.md`, 2026.8.8                                      |
| Programs stay until the next start if the CCU returns an empty list                                                            | `tests/test_model_hub_programs.py`                            |
| Commands that open a door are sent once                                                                                        | `changelog.md`, 2026.12.17                                    |

## Slices

The topic letters are those of the method's catalogue: A upgrade, B backup, C
interrupted writes, D start and stop, E lost dependencies, F long runs, G locks
and callbacks, H load, I notice and repair, M Python and asyncio.

| #   | Slice                                                               | Files                                                                                                                                                              | Topics        | Last audit             |
| --- | ------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------- | ---------------------- |
| 1   | Upgrade and way back: files and ids of an older version             | `store/storage.py`, `store/persistent/`, `store/patches/`, `central/coordinators/cache.py`, `model/support.py`                                                     | A, B, I       | 2027-01-01, `ed62bc4f` |
| 2   | Start and stop, also repeated, failing halfway or with a silent CCU | `central/central_unit.py`, `central/registry.py`, `central/rpc_server.py`, `central/scheduler.py`, `central/coordinators/client.py`, `async_support.py`, `client/` | D, G, M       | 2027-01-01, `ed62bc4f` |
| 3   | The CCU disappears and returns                                      | `central/coordinators/connection_recovery.py`, `client.py`, `event.py`, `client/` (interface client, retry, breaker, JSON-RPC), `store/dynamic/`                   | E, G, H, I, M | 2027-01-01, `ed62bc4f` |
| 4   | Hard end, full disk, damaged file                                   | `support/file_ops.py`, `store/storage.py`, `store/persistent/`, `central/coordinators/cache.py`, `device.py`                                                       | B, C, I       | 2027-01-01, `ed62bc4f` |
| 5   | Months of running and large installations                           | `central/events/bus.py`, `store/dynamic/`, `metrics/`, `central/coordinators/` (device, event, hub), `model/`                                                      | F, G, H, M    | 2027-01-01, `ed62bc4f` |
