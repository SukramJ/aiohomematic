# Sequence diagrams: Connect, device discovery, state change propagation

This document provides Mermaid sequence diagrams for key flows in aiohomematic.

## Contents

### Startup & discovery

- [1. Connect (startup, clients, XML-RPC callback registration)](#1-connect-startup-clients-xml-rpc-callback-registration)
- [1a. Client Creation with Retry Logic (ADR 0017)](#1a-client-creation-with-retry-logic-adr-0017)
- [2. Device discovery (metadata fetch, model creation)](#2-device-discovery-metadata-fetch-model-creation)

### Events & bus

- [3. State change propagation (event → EventBus → subscribers)](#3-state-change-propagation-event--eventbus--subscribers)
- [5. EventBus architecture (subscription and publishing)](#5-eventbus-architecture-subscription-and-publishing)

### State machines & health

- [4. Client state machine (lifecycle states and transitions)](#4-client-state-machine-lifecycle-states-and-transitions)
- [4a. Central state machine (system health orchestration)](#4a-central-state-machine-system-health-orchestration)
- [10. Connection health tracking](#10-connection-health-tracking)
- [12. State machine integration overview](#12-state-machine-integration-overview)

### Recovery, caching, backends

- [6. Backend Strategy architecture (specialized client operations)](#6-backend-strategy-architecture-specialized-client-operations)
- [7. Client reconnection flow (connection recovery)](#7-client-reconnection-flow-connection-recovery)
- [8. Cache invalidation strategy](#8-cache-invalidation-strategy)
- [11. Recovery coordinator (client reconnection orchestration)](#11-recovery-coordinator-client-reconnection-orchestration)

### Feature flows

- [9. Week profile update flow](#9-week-profile-update-flow)

---

## 1. Connect (startup, clients, XML-RPC callback registration)

```mermaid
sequenceDiagram
  actor App
  participant Cfg as CentralConfig
  participant C as CentralUnit
  participant CC as ClientCoordinator
  participant CaC as CacheCoordinator
  participant HC as HubCoordinator
  participant XRS as AsyncXmlRpcServer (local)
  participant CCU as Backend (CCU/Homegear)
  participant CX as InterfaceClient
  participant SM as ClientStateMachine
  participant H as Handlers

  App->>Cfg: create(name, host, creds, interfaces)
  Cfg->>Cfg: validate
  Cfg->>C: create_central()

  Note over C: CentralUnit.start()
  C->>C: detect callback IP
  C->>XRS: start()
  XRS-->>C: listening

  C->>CC: start_clients()
  CC->>CC: _create_clients()

  loop For each interface_config
    Note over CC: _create_client() with retry logic (ADR 0017)
    CC->>CC: Stage 1: TCP pre-flight check
    alt TCP not ready (timeout)
      CC->>CC: fail immediately (NETWORK)
    else TCP ready or AuthFailure (retry up to 5x)
      CC->>CX: create_client_instance()
      CX->>SM: new(CREATED)
      SM-->>CX: state machine ready
      CX->>CX: fetch system info
      alt AuthFailure during startup
        Note over CC: Stage 3: Exponential backoff<br/>(3s → 6s → 12s → 24s → 30s)
        CC->>CC: retry or fail after max attempts
      else Success
        CX->>SM: transition_to(INITIALIZING)
        CX->>H: _init_handlers()
        Note over H: DeviceOps, Firmware,<br/>LinkMgmt, Metadata,<br/>Programs, Sysvars, Backup
        H-->>CX: handlers ready
        CX->>SM: transition_to(INITIALIZED)
        CX-->>CC: client ready
      end
    end
  end

  CC->>CaC: load_all()
  CaC-->>CC: caches loaded

  CC->>CC: _init_clients()
  loop For each client
    CC->>CX: release_callback_url()
    CX->>CCU: init(callback_url)
  end
  loop For each client
    CC->>CX: init_proxy()
    CX->>SM: transition_to(CONNECTING)
    CX->>CCU: init(callback_url, callback_id)
    CCU-->>CX: ok
    CX->>SM: transition_to(CONNECTED)
    CX-->>CC: proxy initialized
  end

  CC->>HC: init_hub()
  HC-->>CC: hub ready

  CC-->>C: clients started
  C-->>App: connected
```

### Notes

- Central starts the local XML-RPC callback server before registering with the backend so the CCU can immediately deliver events.
- The backend gets a callback id, `<central name>-<interface>-<random suffix>`, and sends it back with every callback. The suffix belongs to the central and is kept in the storage (`CallbackIdStore`). The callback server translates the id; everything behind it works with the interface id `<central name>-<interface>`. A callback with the plain interface id is ignored.
- Before the first registration the callback URL is released once for every interface, because rfd and hs485d keep the id of the first registration of a URL.
- ClientCoordinator orchestrates client lifecycle: creation, cache loading, initialization, and hub setup.
- Each client uses a ClientStateMachine to enforce valid state transitions (CREATED → INITIALIZING → INITIALIZED → CONNECTING → CONNECTED).
- Handlers are initialized during client creation, providing specialized operations (device ops, firmware, metadata, etc.).
- **Startup Resilience (ADR 0017)**: Client creation includes defensive 3-stage validation to prevent false re-authentication requests during Docker startup race conditions:
  - Stage 1: TCP pre-flight check (wait up to 60s for port availability)
  - Stage 2: Client creation & RPC validation
  - Stage 3: Retry AuthFailure with exponential backoff (up to 5 attempts)
  - See detailed diagram below for complete retry flow

---

## 1a. Client Creation with Retry Logic (ADR 0017)

This diagram shows the detailed startup resilience mechanism implemented to handle Docker container startup race conditions.

```mermaid
sequenceDiagram
  participant CC as ClientCoordinator
  participant TCP as TCP Check
  participant CX as InterfaceClient
  participant CCU as Backend (CCU/OpenCCU)
  participant SM as ClientStateMachine

  Note over CC: _create_client(interface_config)
  CC->>CC: attempt = 1

  loop Retry up to 5 attempts
    alt First attempt only
      Note over CC,TCP: Stage 1: TCP Pre-Flight Check
      CC->>TCP: _wait_for_tcp_ready(host, port, 60s timeout)
      TCP->>CCU: Open TCP connection
      alt Connection refused / timeout
        CCU-->>TCP: Connection refused
        TCP->>TCP: Wait 5s and retry
      else TCP ready
        CCU-->>TCP: Connection established
        TCP-->>CC: TCP ready ✓
      end

      alt TCP timeout (60s exceeded)
        CC->>CC: Set failure_reason = NETWORK
        CC->>CC: Return False (no retry)
        Note over CC: Fail fast - port never available
      end
    end

    Note over CC,CX: Stage 2: Client Creation & RPC Validation
    CC->>CX: create_client_instance(interface_config)
    CX->>CCU: system.listMethods() / isPresent()

    alt AuthFailure (e.g., "Unauthorized")
      CCU-->>CX: ProtocolError: Unauthorized
      CX-->>CC: AuthFailure exception

      Note over CC: Stage 3: Retry with Exponential Backoff
      alt attempt < 5
        CC->>CC: delay = calculate_backoff(attempt)
        Note over CC: Delays: 3s → 6s → 12s → 24s → 30s
        CC->>CC: Log warning + sleep(delay)
        CC->>CC: attempt++, continue loop
      else Max attempts exhausted
        CC->>CC: Set failure_reason = AUTH
        CC->>CC: Return False
        Note over CC: True auth error → Re-authentication
      end

    else Success
      CCU-->>CX: OK + system info
      CX->>SM: new(CREATED)
      CX-->>CC: Client ready
      CC->>CC: Register with health tracker
      CC->>CC: Return True ✓
      Note over CC: Exit retry loop

    else Other error (NoConnection, Internal, etc.)
      CCU-->>CX: Other exception
      CX-->>CC: BaseHomematicException
      CC->>CC: Set failure_reason (NETWORK/INTERNAL/etc.)
      CC->>CC: Return False (no retry)
      Note over CC: Non-auth errors fail immediately
    end
  end
```

### Startup Resilience Details

**Problem Solved:**
When Home Assistant starts before OpenCCU in Docker, "Unauthorized" errors were incorrectly classified as authentication failures instead of timing issues, triggering unnecessary re-authentication flows.

**Solution (ADR 0017):**
Three-stage defensive validation with retry logic:

1. **Stage 1 - TCP Pre-Flight Check** (first attempt only):

   - Wait up to 60s for TCP port to become available
   - Check every 5s with exponential backoff
   - Fail fast if port never becomes available (NETWORK error)

2. **Stage 2 - Client Creation & RPC Validation**:

   - Create client instance
   - Attempt initial RPC handshake (system.listMethods / isPresent)
   - Classify exception type

3. **Stage 3 - Retry with Exponential Backoff**:
   - **AuthFailure**: Retry up to 5 times with backoff (3s → 6s → 12s → 24s → 30s)
   - **Other errors**: Fail immediately without retry
   - After max attempts: True auth error → triggers re-authentication

**Configuration (TimeoutConfig):**

- `startup_max_init_attempts: int = 5` - Max retry attempts
- `startup_init_retry_delay: float = 3` - Initial delay (seconds)
- `startup_max_init_retry_delay: float = 30` - Max delay after backoff
- `reconnect_tcp_check_timeout: float = 60` - TCP wait timeout (reused)
- `reconnect_tcp_check_interval: float = 5` - TCP check interval (reused)
- `reconnect_backoff_factor: float = 2` - Backoff multiplier (reused)

**Impact:**

- Eliminates false re-authentication requests during Docker startup
- Automatic recovery from timing issues (no manual intervention)
- True auth errors still trigger re-authentication after retries exhausted
- Worst-case startup delay: ~105s (60s TCP + 45s retries)

---

## 2. Device discovery (metadata fetch, model creation)

```mermaid
sequenceDiagram
  participant C as CentralUnit
  participant CC as ClientCoordinator
  participant DC as DeviceCoordinator
  participant CaC as CacheCoordinator
  participant DDC as DeviceDescriptionRegistry
  participant PDC as ParamsetDescriptionRegistry
  participant CX as InterfaceClient
  participant DR as DeviceRegistry
  participant D as Device
  participant DP as DataPoint

  Note over C: Startup or metadata refresh
  C->>CC: start_clients()
  CC->>CaC: load_all()
  CaC->>DDC: load()
  CaC->>PDC: load()

  alt cache valid
    DDC-->>CaC: device_descriptions
    PDC-->>CaC: paramset_descriptions
  else fetch from backend
    CaC->>CX: list_devices()
    CX-->>CaC: device_descriptions
    CaC->>CX: get_paramset_descriptions(addresses)
    CX-->>CaC: paramset_descriptions
    CaC->>DDC: save(...)
    CaC->>PDC: save(...)
  end
  CaC-->>CC: caches loaded

  Note over C: Device creation
  C->>DC: check_for_new_device_addresses()
  DC-->>C: new_device_addresses

  C->>DC: create_devices(new_device_addresses)

  loop For each device_address
    DC->>D: new Device(15 protocol interfaces)
    D-->>DC: device instance

    DC->>DC: create_data_points_and_events()
    Note over DC: Generic data points<br/>(sensor, switch, etc.)
    DC->>DC: create_custom_data_points()
    Note over DC: Custom data points<br/>(climate, cover, light, etc.)

    DC->>DR: register(device)
    DR-->>DC: registered

    DC->>D: finalize_init()
    D-->>DC: initialized
  end

  DC->>DC: publish_system_event(DEVICES_CREATED)
  DC-->>C: devices created
  C-->>App: discovery complete
```

### Notes

- CacheCoordinator manages persistent caches (device descriptions, paramset descriptions) with disk persistence.
- DeviceCoordinator handles device creation with full protocol-based DI (15 protocol interfaces per device).
- Model creation is pure: no network I/O, just transformations from cached descriptions.
- Generic and custom data points are created based on paramset descriptions and device profiles.

---

## 3. State change propagation (event → EventBus → subscribers)

```mermaid
sequenceDiagram
  participant CCU as Backend (CCU/Homegear)
  participant XRS as AsyncXmlRpcServer (local)
  participant RPC as AsyncRPCFunctions
  participant EC as EventCoordinator
  participant EB as EventBus
  participant DP as DataPoint
  participant App as Subscriber/Consumer

  CCU-->>XRS: event(interface_id, channel, parameter, value)
  XRS->>RPC: event(...)
  RPC->>RPC: looper.create_task()

  Note over EC: Async task scheduled
  RPC->>EC: data_point_event(interface_id, channel, parameter, value)

  EC->>EC: validate interface_id
  EC->>EC: set_last_event_seen_for_interface()

  alt PONG response
    EC->>EC: handle_received_pong()
    EC-->>RPC: done
  else Normal parameter event
    EC->>EC: create DataPointKey(dpk)

    EC->>EB: publish(DataPointValueReceivedEvent)

    Note over EB: Dual-key handler union
    EB->>EB: lookup handlers by event.key (dpk)
    EB->>EB: union with handlers subscribed with key=None

    par Concurrent handler invocation
      EB->>DP: event_handler(event)
      Note over DP: Filter by dpk match
      DP->>DP: event(value, received_at)
      DP->>DP: update internal state
      DP->>DP: notify_update()

      EB->>App: custom_handler(event)
      Note over App: External subscriber
    end

    EB-->>EC: handlers completed
    EC-->>RPC: done
  end

  Note over DP,App: Pending writes may be reconciled
```

### Notes

- AsyncRPCFunctions schedules async tasks via looper to avoid blocking the XML-RPC callback thread.
- EventCoordinator creates typed events (DataPointValueReceivedEvent) with DataPointKey for filtering.
- EventBus uses dual-key union: handlers subscribed for the specific key (dpk) AND wildcard subscribers (key=None) both receive the event, merged in priority order.
- Handlers run concurrently via asyncio.gather with error isolation (one failure doesn't affect others).
- Both async and sync handlers are supported transparently.

---

## 4. Client state machine (lifecycle states and transitions)

```mermaid
stateDiagram-v2
  [*] --> CREATED: new ClientStateMachine()

  CREATED --> INITIALIZING: init_client()

  INITIALIZING --> INITIALIZED: success
  INITIALIZING --> FAILED: error

  INITIALIZED --> CONNECTING: init_proxy()

  CONNECTING --> CONNECTED: success
  CONNECTING --> FAILED: error

  CONNECTED --> DISCONNECTED: connection lost
  CONNECTED --> RECONNECTING: auto reconnect
  CONNECTED --> STOPPING: stop()

  DISCONNECTED --> CONNECTING: manual reconnect
  DISCONNECTED --> RECONNECTING: auto reconnect
  DISCONNECTED --> STOPPING: stop()
  DISCONNECTED --> DISCONNECTED: idempotent deinitialize

  RECONNECTING --> CONNECTED: success
  RECONNECTING --> DISCONNECTED: abandoned
  RECONNECTING --> FAILED: permanent failure
  RECONNECTING --> CONNECTING: retry

  FAILED --> INITIALIZING: retry init
  FAILED --> CONNECTING: retry connect
  FAILED --> RECONNECTING: recovery retry
  FAILED --> STOPPING: stop()

  STOPPING --> STOPPED: cleanup complete

  STOPPED --> [*]
```

### State descriptions

| State        | Description                                               |
| ------------ | --------------------------------------------------------- |
| CREATED      | Initial state after client instantiation                  |
| INITIALIZING | Loading metadata, creating proxies, initializing handlers |
| INITIALIZED  | Ready to establish connection to backend                  |
| CONNECTING   | Registering callback with backend via XML-RPC init()      |
| CONNECTED    | Fully operational, receiving events                       |
| DISCONNECTED | Connection lost or intentionally closed                   |
| RECONNECTING | Automatic reconnection attempt in progress                |
| STOPPING     | Graceful shutdown in progress                             |
| STOPPED      | Terminal state, no further transitions                    |
| FAILED       | Error state, allows retry via re-initialization           |

### State change callback

State changes are published via the EventBus using `ClientStateChangedEvent`:

```python
from aiohomematic.client.state_machine import ClientStateMachine
from aiohomematic.const import ClientState
from aiohomematic.central.events import ClientStateChangedEvent

async def on_state_change(*, event: ClientStateChangedEvent) -> None:
    print(f"Client state changed: {event.old_state} -> {event.new_state}")

# Subscribe via EventBus
unsubscribe = central.event_bus.subscribe(
    event_type=ClientStateChangedEvent,
    event_key=None,
    handler=on_state_change,
)
```

### Notes

- ClientStateMachine enforces valid transitions and raises InvalidStateTransitionError for invalid ones.
- State changes are logged for debugging and can trigger optional callbacks.
- The DISCONNECTED state allows idempotent deinitialize calls (self-transition).
- FAILED state provides recovery paths back to INITIALIZING, CONNECTING, or RECONNECTING.
- STOPPING can be entered from every state except STOPPED: a central can be stopped at any time.
- Callback signature uses keyword-only arguments (`*, old_state, new_state`) for type safety.

---

## 4a. Central state machine (system health orchestration)

The CentralStateMachine manages the overall state of the system based on individual client states. It acts as an orchestrator above the per-client state machines.

```mermaid
stateDiagram-v2
  [*] --> STARTING: new CentralUnit()

  STARTING --> INITIALIZING: start() called
  STARTING --> STOPPED: stop() before start()

  INITIALIZING --> RUNNING: all clients OK
  INITIALIZING --> DEGRADED: some clients not OK
  INITIALIZING --> FAILED: critical init error
  INITIALIZING --> STOPPED: stop() during init

  RUNNING --> DEGRADED: client problem detected
  RUNNING --> RECOVERING: proactive recovery
  RUNNING --> STOPPED: graceful shutdown

  DEGRADED --> RUNNING: all clients recovered
  DEGRADED --> RECOVERING: start recovery
  DEGRADED --> FAILED: too long degraded
  DEGRADED --> STOPPED: shutdown

  RECOVERING --> RUNNING: recovery successful
  RECOVERING --> DEGRADED: partial recovery
  RECOVERING --> FAILED: max retries reached
  RECOVERING --> STOPPED: shutdown during recovery

  FAILED --> RECOVERING: manual/heartbeat retry
  FAILED --> STOPPED: shutdown

  STOPPED --> [*]
```

### Central state descriptions

| State        | Description                                          | Exit Conditions                               |
| ------------ | ---------------------------------------------------- | --------------------------------------------- |
| STARTING     | Central is being created, no clients initialized yet | `start()` called or `stop()` before start     |
| INITIALIZING | Clients are being created and initialized            | All OK → RUNNING, some fail → DEGRADED        |
| RUNNING      | All clients are CONNECTED and healthy                | Client problem → DEGRADED or RECOVERING       |
| DEGRADED     | At least one client is not CONNECTED                 | Recovery → RECOVERING, all OK → RUNNING       |
| RECOVERING   | Active recovery of failed clients in progress        | Success → RUNNING, partial → DEGRADED         |
| FAILED       | Max retries reached, manual intervention required    | Manual retry → RECOVERING, shutdown → STOPPED |
| STOPPED      | Terminal state, central is fully stopped             | None (terminal)                               |

### State transition rules

The CentralStateMachine enforces a strict set of valid transitions:

```python
VALID_CENTRAL_TRANSITIONS = {
    CentralState.STARTING: {INITIALIZING, STOPPED},
    CentralState.INITIALIZING: {RUNNING, DEGRADED, FAILED, STOPPED},
    CentralState.RUNNING: {DEGRADED, RECOVERING, STOPPED},
    CentralState.DEGRADED: {RUNNING, RECOVERING, FAILED, STOPPED},
    CentralState.RECOVERING: {RUNNING, DEGRADED, FAILED, STOPPED},
    CentralState.FAILED: {RECOVERING, STOPPED},
    CentralState.STOPPED: {},  # Terminal - no transitions allowed
}
```

### Event emission

State changes are published to external integrations via the `SystemStatusChangedEvent`:

```python
from aiohomematic.central.events import SystemStatusChangedEvent

# SystemStatusChangedEvent is emitted for integration consumers (e.g., Home Assistant)
# when the central system status changes
```

### Notes

- RUNNING requires ALL clients to be CONNECTED (user-chosen conservative approach).
- DEGRADED allows operations with reduced functionality.
- FAILED state includes heartbeat retry mechanism every 60 seconds.
- State history is maintained (last 100 transitions) for debugging.
- Thread Safety: NOT thread-safe, all calls should happen from the same event loop.

---

## 5. EventBus architecture (subscription and publishing)

```mermaid
sequenceDiagram
  participant Sub as Subscriber
  participant EB as EventBus
  participant H1 as Handler 1 (async)
  participant H2 as Handler 2 (sync)
  participant Pub as Publisher

  Note over Sub,EB: Subscription phase
  Sub->>EB: subscribe(DataPointValueReceivedEvent, dpk, handler1)
  EB->>EB: _subscriptions[event_type][event_key].append(handler)
  EB-->>Sub: unsubscribe_callback

  Sub->>EB: subscribe(DataPointValueReceivedEvent, None, handler2)
  Note over EB: None key = wildcard subscriber
  EB-->>Sub: unsubscribe_callback

  Note over Pub,EB: Publishing phase
  Pub->>EB: publish(DataPointValueReceivedEvent(dpk, value))

  EB->>EB: lookup handlers by event.key
  alt specific key found
    EB->>EB: use handlers for dpk
  else fallback to wildcard
    EB->>EB: use handlers for None key
  end

  EB->>EB: _event_count[event_type] += 1

  par asyncio.gather (error isolated)
    EB->>H1: _safe_call_handler(handler1, event)
    H1->>H1: await handler1(event)
    H1-->>EB: done

    EB->>H2: _safe_call_handler(handler2, event)
    H2->>H2: handler2(event)
    Note over H2: Sync handler, no await needed
    H2-->>EB: done
  end

  EB-->>Pub: all handlers completed

  Note over Sub,EB: Cleanup phase
  Sub->>Sub: unsubscribe_callback()
  Note over EB: Handler removed from list
```

### Event types

| Event                        | Key             | Description                         |
| ---------------------------- | --------------- | ----------------------------------- |
| DataPointValueReceivedEvent  | DataPointKey    | Backend data point value update     |
| RpcParameterReceivedEvent    | DataPointKey    | Raw parameter event from RPC        |
| DataPointStatusReceivedEvent | DataPointKey    | Data point availability status      |
| DeviceStateChangedEvent      | device_address  | Device state update                 |
| FirmwareStateChangedEvent    | device_address  | Firmware info update                |
| LinkPeerChangedEvent         | channel_address | Channel link changes                |
| DataPointStateChangedEvent   | unique_id       | External integration notification   |
| DeviceRemovedEvent           | unique_id       | Device/data point removal           |
| SystemStatusChangedEvent     | None            | System status changes (integration) |
| DeviceLifecycleEvent         | None            | Device lifecycle (created, removed) |
| DeviceTriggerEvent           | None            | Device triggers (KEYPRESS, etc.)    |

### Notes

- EventBus is async-first but supports both sync and async handlers transparently.
- Dual-key union: handlers for the specific event.key AND wildcard subscribers (key=None) are merged and both invoked, in priority order.
- Error isolation via return_exceptions=True in asyncio.gather.
- Memory management: clear_subscriptions_by_key() for cleanup when devices are removed.
- Event statistics tracked for debugging via get_event_stats().

---

## 6. Backend Strategy architecture (specialized client operations)

The client layer uses the **Backend Strategy Pattern** where `InterfaceClient` delegates operations to specialized backend implementations.

```mermaid
classDiagram
  class InterfaceClient {
    -_backend: BackendOperationsProtocol
    -_state_machine: ClientStateMachine
    -_circuit_breaker: CircuitBreaker
    -_command_retry_handler: CommandRetryHandler
    +init_client()
    +init_proxy()
    +get_value()
    +set_value()
    +get_paramset()
    +put_paramset()
  }

  class BackendOperationsProtocol {
    <<protocol>>
    +interface: Interface
    +interface_id: str
    +capabilities: BackendCapabilities
    +fetch_all_device_data()
    +get_value()
    +set_value()
    +get_paramset()
    +put_paramset()
    +fetch_device_descriptions()
    +fetch_paramset_descriptions()
    +get_firmware_update_state()
    +execute_program()
    +get_system_variables()
    +create_backup()
  }

  class BaseBackend {
    <<abstract>>
    #_interface: Interface
    #_interface_id: str
    #_capabilities: BackendCapabilities
    #_json_rpc: JsonRpcAioHttpClient
  }

  class CcuBackend {
    -_proxy: BaseRpcProxy
    -_proxy_read: BaseRpcProxy
    +All BackendOperationsProtocol methods
    Note: XML-RPC + JSON-RPC
  }

  class JsonCcuBackend {
    +Limited BackendOperationsProtocol methods
    Note: JSON-RPC only, for CUxD/CCU-Jack
  }

  class HomegearBackend {
    -_proxy: BaseRpcProxy
    -_proxy_read: BaseRpcProxy
    +Homegear-specific methods
    Note: XML-RPC only
  }

  class BackendCapabilities {
    +ping_pong: bool
    +push_updates: bool
    +rpc_callback: bool
    +programs: bool
    +backup: bool
    +firmware_updates: bool
  }

  InterfaceClient --> BackendOperationsProtocol : delegates to
  BackendOperationsProtocol <|.. BaseBackend : implements
  BaseBackend <|-- CcuBackend
  BaseBackend <|-- JsonCcuBackend
  BaseBackend <|-- HomegearBackend
  CcuBackend --> BackendCapabilities
  JsonCcuBackend --> BackendCapabilities
  HomegearBackend --> BackendCapabilities
```

### Backend Selection (Factory)

The backend is selected at client creation time based on interface type:

```python
# In aiohomematic/client/backends/factory.py
async def create_backend(...) -> BackendOperationsProtocol:
    if interface in INTERFACES_REQUIRING_JSON_RPC_CLIENT:
        return JsonCcuBackend(...)  # CUxD, CCU-Jack
    elif "Homegear" in version or "godevccu" in version:
        return HomegearBackend(...)
    else:
        return CcuBackend(...)  # Default for CCU3/CCU2
```

### Notes

- InterfaceClient is the **only** client class; it delegates all backend-specific operations to the backend.
- All backends implement `BackendOperationsProtocol` which defines ~50 methods for device, metadata, program, sysvar, and backup operations.
- `BackendCapabilities` determines which features are available (e.g., JsonCcuBackend has `ping_pong=False`, `programs=False`).
- Backends receive protocol interfaces (not direct CentralUnit references) for decoupled architecture.
- Each handler focuses on a specific domain: device ops, firmware, linking, metadata, programs, sysvars, backup.

---

## 7. Client reconnection flow (connection recovery)

```mermaid
sequenceDiagram
  participant Sched as BackgroundScheduler
  participant CC as ClientCoordinationProtocol
  participant CX as InterfaceClient
  participant SM as ClientStateMachine
  participant Proxy as BaseRpcProxy
  participant CCU as Backend (CCU/Homegear)
  participant CS as CentralConnectionState
  participant EB as EventBus

  Note over Sched: Periodic check_connection (120s default)
  Sched->>CC: all_clients_active?

  alt All clients inactive
    CC-->>Sched: false
    Sched->>CC: restart_clients()
    Note over CC: Full client restart
  else Check individual clients
    CC-->>Sched: true

    loop For each interface_id
      Sched->>CC: get_client(interface_id)
      CC-->>Sched: client

      Sched->>CX: available?
      Sched->>CX: is_connected()
      Sched->>CX: is_callback_alive()

      alt Connection unhealthy
        Note over Sched: available=false OR not connected OR callback dead

        Sched->>CX: reconnect()
        CX->>SM: transition_to(RECONNECTING)

        CX->>CX: deinit_proxy()
        CX->>Proxy: stop()
        Proxy->>CCU: de-register callback
        CCU-->>Proxy: ok
        Proxy-->>CX: stopped

        CX->>SM: transition_to(CONNECTING)

        CX->>CX: reinit_proxy()
        CX->>Proxy: init(callback_url)
        Proxy->>CCU: register callback
        CCU-->>Proxy: ok
        Proxy-->>CX: initialized

        CX->>SM: transition_to(CONNECTED)
        CX->>CS: remove_issue(interface_id)
        CS->>EB: publish(SystemStatusChangedEvent)

        CX-->>Sched: reconnected

        Sched->>CC: load_and_refresh_data_point_data(interface)
        Note over CC: Refresh device data after reconnect
      else Connection healthy
        Note over Sched: Skip reconnect
      end
    end
  end
```

### Connection health checks

| Check            | Method                          | Description                           |
| ---------------- | ------------------------------- | ------------------------------------- |
| Client available | `client.available`              | Client not in error state             |
| Proxy connected  | `client.is_connected()`         | Proxy init successful                 |
| Callback alive   | `client.is_callback_alive()`    | Events received within threshold      |
| Ping/Pong        | `check_connection_availability` | Backend responds to ping (if enabled) |

### State transitions during reconnect

```
CONNECTED → RECONNECTING → CONNECTING → CONNECTED
     │                          │
     └──────────────────────────┴───→ FAILED (on permanent error)
```

### Notes

- BackgroundScheduler runs `_check_connection` every 120 seconds (configurable via `RECONNECT_WAIT`).
- Reconnection is attempted for each unhealthy client independently.
- After successful reconnect, device data is refreshed via `load_and_refresh_data_point_data`.
- CentralConnectionState tracks issues and notifies external consumers (Home Assistant) via callbacks.

---

## 8. Cache invalidation strategy

```mermaid
sequenceDiagram
  participant App as Application
  participant C as CentralUnit
  participant CaC as CacheCoordinator
  participant DDC as DeviceDescriptionRegistry
  participant PDC as ParamsetDescriptionRegistry
  participant CDC as CentralDataCache
  participant DDtC as DeviceDetailsCache
  participant CX as InterfaceClient
  participant CCU as Backend

  Note over C: Startup - Cache Loading
  C->>CaC: load_all()

  par Load persistent caches
    CaC->>DDC: load()
    DDC->>DDC: check file exists & age
    alt Cache valid (< MAX_CACHE_AGE)
      DDC-->>CaC: loaded from disk
    else Cache stale or missing
      DDC->>CX: list_devices()
      CX->>CCU: listDevices()
      CCU-->>CX: device_descriptions
      CX-->>DDC: device_descriptions
      DDC->>DDC: save to disk
      DDC-->>CaC: loaded from backend
    end

    CaC->>PDC: load()
    PDC->>PDC: check file exists & age
    alt Cache valid
      PDC-->>CaC: loaded from disk
    else Cache stale or missing
      PDC->>CX: get_paramset_descriptions()
      CX->>CCU: getParamsetDescription()
      CCU-->>CX: paramset_descriptions
      CX-->>PDC: paramset_descriptions
      PDC->>PDC: save to disk
      PDC-->>CaC: loaded from backend
    end
  end

  CaC-->>C: caches loaded

  Note over C: Runtime - Dynamic Cache Updates

  rect rgb(240, 248, 255)
    Note over CDC: CentralDataCache (in-memory)
    CX->>CDC: add_data(interface, all_device_data)
    Note over CDC: Stores parameter values per interface
    CDC->>CDC: update _refreshed_at timestamp
  end

  rect rgb(255, 248, 240)
    Note over DDtC: DeviceDetailsCache (in-memory)
    CX->>DDtC: add_name(address, name)
    CX->>DDtC: add_interface(address, interface)
    Note over DDtC: Cached until explicit clear() or refresh
  end

  Note over C: Invalidation Triggers

  alt Device added/removed (NEW_DEVICES/DELETE_DEVICES event)
    C->>DDC: clear()
    C->>PDC: clear()
    C->>CX: fetch fresh descriptions
    CX->>CCU: listDevices()
    CCU-->>CX: updated descriptions
    CX-->>C: devices
    C->>DDC: save()
    C->>PDC: save()
  end

  alt Connection lost/reconnect
    C->>CDC: clear(interface)
    Note over CDC: Clear stale values for interface
    C->>CX: fetch_all_device_data()
    CX->>CCU: getAllValues()
    CCU-->>CX: values
    CX-->>CDC: add_data()
  end

  alt Periodic refresh (periodic_refresh_interval)
    C->>CDC: load(interface)
    Note over CDC: Refresh if age > MAX_CACHE_AGE/3
    CDC->>CX: fetch_all_device_data()
    CX->>CCU: getAllValues()
    CCU-->>CX: fresh values
    CX-->>CDC: update values
  end

  alt Manual clear_all
    App->>C: clear_all_caches()
    C->>DDC: clear()
    C->>PDC: clear()
    C->>CDC: clear()
    C->>DDtC: clear()
  end
```

### Cache types and invalidation rules

| Cache                       | Type       | Storage | Invalidation Trigger                         | TTL             |
| --------------------------- | ---------- | ------- | -------------------------------------------- | --------------- |
| DeviceDescriptionRegistry   | Persistent | Disk    | NEW_DEVICES, DELETE_DEVICES, manual clear    | MAX_CACHE_AGE   |
| ParamsetDescriptionRegistry | Persistent | Disk    | Device structure change, manual clear        | MAX_CACHE_AGE   |
| IncidentStore               | Persistent | Disk    | Save-on-incident, cleanup on load            | 7 days default  |
| CentralDataCache            | Dynamic    | Memory  | Reconnect, periodic refresh, interface clear | MAX_CACHE_AGE/3 |
| DeviceDetailsCache          | Dynamic    | Memory  | Explicit refresh, manual clear               | None (refresh)  |
| CommandCache                | Dynamic    | Memory  | TTL expiry per entry, clear on write confirm | Per-entry TTL   |
| PingPongTracker             | Dynamic    | Memory  | Pong received, TTL expiry                    | Per-entry TTL   |
| ParameterVisibilityRegistry | Computed   | Memory  | Never (static rules)                         | Unbounded       |

### Notes

- **Persistent caches** survive restarts and reduce cold-start time.
- **Dynamic caches** are cleared on connection issues to ensure data freshness.
- **MAX_CACHE_AGE** default is typically 24 hours for persistent caches.
- **ParameterVisibilityRegistry** is intentionally unbounded (see ADR 0005).
- **IncidentStore** uses save-on-incident, load-on-demand strategy for efficient diagnostics.
- Backend events (NEW_DEVICES, DELETE_DEVICES) trigger cache invalidation automatically.

---

## 9. Week profile update flow

```mermaid
sequenceDiagram
  participant App as Application/Consumer
  participant DP as BaseCustomDpClimate
  participant WP as WeekProfile
  participant D as Device
  participant CX as InterfaceClient
  participant Proxy as BaseRpcProxy
  participant CCU as Backend

  Note over App: Get current schedule

  App->>DP: get_schedule(force_load=false)
  DP->>WP: get_schedule(force_load=false)

  alt Schedule cached and not forced
    WP->>WP: return _schedule_cache
    WP-->>DP: cached schedule_data
  else Force load or no cache
    WP->>WP: reload_and_cache_schedule()
    WP->>WP: _validate_and_get_schedule_channel_address()

    WP->>CX: get_paramset(channel_address, MASTER)
    CX->>Proxy: getParamset(address, "MASTER")
    Proxy->>CCU: getParamset(...)
    CCU-->>Proxy: raw_paramset (all MASTER params)
    Proxy-->>CX: raw_paramset
    CX-->>WP: raw_paramset

    WP->>WP: _convert_schedule_entries(raw_paramset)
    Note over WP: Extract XX_WP_* entries only

    WP->>WP: convert_raw_to_dict_schedule()
    Note over WP: Convert to structured dict<br/>e.g., {1: {WEEKDAY: [...], LEVEL: 0.5}}

    WP->>WP: _filter_schedule_entries()
    WP->>WP: _schedule_cache = schedule_data
    WP-->>DP: schedule_data
  end

  DP-->>App: schedule_data

  Note over App: Modify and set new schedule

  App->>App: modify schedule_data
  App->>DP: set_schedule(schedule_data)
  DP->>WP: set_schedule(schedule_data)

  WP->>WP: _validate_and_get_schedule_channel_address()
  WP->>WP: convert_dict_to_raw_schedule(schedule_data)
  Note over WP: Convert back to raw format<br/>e.g., {"01_WP_WEEKDAY": 127, ...}

  WP->>CX: put_paramset(channel_address, MASTER, raw_schedule)
  CX->>Proxy: putParamset(address, "MASTER", values)
  Proxy->>CCU: putParamset(...)
  CCU-->>Proxy: ok
  Proxy-->>CX: ok
  CX-->>WP: ok

  WP->>WP: reload_and_cache_schedule(force=true)
  Note over WP: Verify write by reloading

  WP->>CX: get_paramset(channel_address, MASTER)
  CX->>CCU: getParamset(...)
  CCU-->>CX: updated raw_paramset
  CX-->>WP: raw_paramset
  WP->>WP: update _schedule_cache
  WP-->>DP: ok

  DP-->>App: schedule updated
```

### Schedule data structure

```python
# Raw CCU format (MASTER paramset)
raw_schedule = {
    "01_WP_WEEKDAY": 127,        # Bitmask: all days
    "01_WP_LEVEL": 0.5,          # Target level (0.0-1.0)
    "01_WP_FIXED_HOUR": 6,       # Start hour
    "01_WP_FIXED_MINUTE": 0,     # Start minute
    "01_WP_ASTRO_TYPE": 0,       # Astro type enum
    "01_WP_CONDITION": 0,        # Condition enum
    # ... more entries for groups 01-10
}

# Structured Python format
schedule_data = {
    1: {
        ScheduleField.WEEKDAY: [WeekdayStr.MONDAY, WeekdayStr.TUESDAY, ...],
        ScheduleField.LEVEL: 0.5,
        ScheduleField.FIXED_HOUR: 6,
        ScheduleField.FIXED_MINUTE: 0,
        ScheduleField.ASTRO_TYPE: AstroType.NONE,
        ScheduleField.CONDITION: ScheduleCondition.NONE,
    },
    2: { ... },
    # ... up to 10 schedule groups
}
```

### Week profile types

| Type               | Device Types             | Schedule Fields                   |
| ------------------ | ------------------------ | --------------------------------- |
| DefaultWeekProfile | Switches, lights, covers | WEEKDAY, LEVEL, TIME, ASTRO, etc. |
| ClimateWeekProfile | Thermostats              | WEEKDAY, TEMPERATURE, TIME, etc.  |

### Notes

- Week profiles are stored in the MASTER paramset of the schedule channel.
- Schedules are cached after loading to avoid repeated backend calls.
- Conversion between raw CCU format and structured Python dicts is bidirectional.
- Setting a schedule triggers a reload to verify the write was successful.
- Schedule entries are identified by pattern `XX_WP_FIELDNAME` where XX is group number (01-10).

---

## 10. Connection health tracking

The health tracking system provides a unified view of connection health across all clients. It replaces overlapping availability systems with a single source of truth.

```mermaid
classDiagram
    class HealthTracker {
        -central_name: str
        -state_machine: CentralStateMachine
        -central_health: CentralHealth
        +health: CentralHealth
        +get_client_health(interface_id): ConnectionHealth
        +register_client(interface_id, interface): ConnectionHealth
        +unregister_client(interface_id): void
        +update_client_health(interface_id, old_state, new_state): void
        +update_all_from_clients(clients): void
    }

    class CentralHealth {
        +central_state: CentralState
        +client_health: dict[str, ConnectionHealth]
        +primary_interface: Interface
        +all_clients_healthy: bool
        +any_client_healthy: bool
        +overall_health_score: float
        +failed_clients: list[str]
        +healthy_clients: list[str]
        +degraded_clients: list[str]
        +should_be_running(): bool
        +should_be_degraded(): bool
    }

    class ConnectionHealth {
        +interface_id: str
        +interface: Interface
        +client_state: ClientState
        +xml_rpc_circuit: CircuitState
        +json_rpc_circuit: CircuitState
        +last_successful_request: datetime
        +last_failed_request: datetime
        +last_event_received: datetime
        +consecutive_failures: int
        +reconnect_attempts: int
        +health_score: float
        +is_available: bool
        +is_connected: bool
        +is_degraded: bool
        +is_failed: bool
        +can_receive_events: bool
    }

    HealthTracker --> CentralHealth
    CentralHealth --> "*" ConnectionHealth
```

### Health score calculation

The health score (0.0 - 1.0) is calculated using weighted components:

| Component        | Weight | Calculation                                            |
| ---------------- | ------ | ------------------------------------------------------ |
| State Machine    | 40%    | CONNECTED = 100%, RECONNECTING = 50%, other = 0%       |
| Circuit Breakers | 30%    | CLOSED = 100%, HALF_OPEN = 33%, OPEN = 0%              |
| Recent Activity  | 30%    | Based on age of last request/event (<60s = 100%, etc.) |

### Health state determination

```python
# ConnectionHealth.is_available
is_available = (
    client_state == ClientState.CONNECTED
    and xml_rpc_circuit == CircuitState.CLOSED
    and (json_rpc_circuit is None or json_rpc_circuit == CircuitState.CLOSED)
)

# ConnectionHealth.is_degraded
is_degraded = (
    client_state in (CONNECTED, RECONNECTING)
    and (xml_rpc_circuit != CLOSED or json_rpc_circuit != CLOSED)
)

# CentralHealth.should_be_running
should_be_running = all_clients_healthy  # ALL clients must be CONNECTED
```

### Health update sequence

```mermaid
sequenceDiagram
    participant Client as InterfaceClient
    participant CSM as ClientStateMachine
    participant CB as CircuitBreaker
    participant HT as HealthTracker
    participant CH as ConnectionHealth
    participant CnH as CentralHealth
    participant EB as EventBus

    Note over Client: State change detected
    Client->>CSM: transition_to(new_state)
    CSM->>CSM: validate transition
    CSM->>CSM: update _state

    alt Callback registered
        CSM->>Client: on_state_change(old_state, new_state)
        Client->>EB: notify state change
    end

    Note over HT: Update health tracking
    Client->>HT: update_client_health(interface_id, old_state, new_state)
    HT->>CH: client_state = new_state

    alt new_state == RECONNECTING
        HT->>CH: record_reconnect_attempt()
    else new_state == CONNECTED
        HT->>CH: reset_reconnect_counter()
    end

    HT->>CH: update_from_client(client)
    CH->>CB: read circuit state
    CB-->>CH: xml_rpc_circuit, json_rpc_circuit

    HT->>CnH: update_central_state(state_machine.state)
```

### Notes

- HealthTracker coordinates health tracking for all clients.
- ConnectionHealth uses hasattr checks to read circuit breaker state (proper protocol will be added in Phase 1.4).
- Event staleness threshold is 5 minutes (EVENT_STALENESS_THRESHOLD = 300s).
- Health is updated on state machine transitions and can be polled via `update_all_from_clients`.

---

## 11. Recovery coordinator (client reconnection orchestration)

The ConnectionRecoveryCoordinator manages the recovery process for failed or degraded client connections with max retry tracking and multi-stage verification.

```mermaid
stateDiagram-v2
    [*] --> Idle: init

    Idle --> Recovering: recover_all_failed()
    Idle --> RecoveringClient: recover_client(id)

    Recovering --> RecoveringClient: for each failed client

    RecoveringClient --> StageBasic: attempt reconnect
    StageBasic --> StageDevices: basic OK
    StageBasic --> RecordFailure: basic failed

    StageDevices --> StageParamsets: devices OK
    StageParamsets --> StageValues: paramsets OK
    StageValues --> StageFull: values OK
    StageFull --> RecordSuccess: full verification

    RecordFailure --> CheckRetries: record attempt
    RecordSuccess --> UpdateState: reset state

    CheckRetries --> RecoveringClient: can_retry
    CheckRetries --> MaxRetries: max_retries reached

    MaxRetries --> Failed: transition to FAILED

    UpdateState --> NextClient: more clients
    NextClient --> RecoveringClient: continue
    NextClient --> DetermineState: all done

    DetermineState --> Running: all recovered
    DetermineState --> Degraded: partial recovery
    DetermineState --> Failed: all max retries

    Running --> Idle: done
    Degraded --> Idle: done
    Failed --> HeartbeatRetry: every 60s
    HeartbeatRetry --> Recovering: heartbeat_retry()
```

### Recovery result types

| Result      | Description                                 | Central State Transition |
| ----------- | ------------------------------------------- | ------------------------ |
| SUCCESS     | All clients recovered successfully          | → RUNNING                |
| PARTIAL     | Some clients recovered, others still failed | → DEGRADED               |
| FAILED      | Recovery failed but retries remain          | → DEGRADED               |
| MAX_RETRIES | Maximum retry attempts (8) reached          | → FAILED                 |
| CANCELLED   | Recovery cancelled (shutdown)               | (no change)              |

### Recovery stages (RecoveryStage)

```mermaid
flowchart LR
    IDLE --> DETECTING --> COOLDOWN --> TCP --> RPC --> WARM --> STAB --> RECON --> DATA --> RECOVERED

    IDLE[IDLE]
    DETECTING[DETECTING<br/>loss detected]
    COOLDOWN[COOLDOWN<br/>initial delay]
    TCP[TCP_CHECKING<br/>port available?]
    RPC[RPC_CHECKING<br/>listMethods]
    WARM[WARMING_UP<br/>stabilize]
    STAB[STABILITY_CHECK<br/>confirm RPC]
    RECON[RECONNECTING<br/>init call]
    DATA[DATA_LOADING<br/>device data]
    RECOVERED[RECOVERED<br/>all OK]
```

### Recovery timing

| Parameter                | Value | Description                             |
| ------------------------ | ----- | --------------------------------------- |
| MAX_RECOVERY_ATTEMPTS    | 8     | Max retries before FAILED state         |
| HEARTBEAT_RETRY_INTERVAL | 60s   | Interval between heartbeat retries      |
| BASE_RETRY_DELAY         | 5s    | Initial delay between retries           |
| MAX_RETRY_DELAY          | 60s   | Maximum delay (exponential backoff cap) |

### Exponential backoff formula

```python
delay = min(BASE_RETRY_DELAY * (2 ** (consecutive_failures - 1)), MAX_RETRY_DELAY)
# failures=1: 5s, failures=2: 10s, failures=3: 20s, failures=4: 40s, failures=5+: 60s
```

### Recovery sequence

```mermaid
sequenceDiagram
    participant Sched as Scheduler
    participant RC as ConnectionRecoveryCoordinator
    participant RS as RecoveryState
    participant HT as HealthTracker
    participant CSM as CentralStateMachine
    participant Client as InterfaceClient

    Note over Sched: Periodic health check
    Sched->>HT: health.failed_clients
    HT-->>Sched: ["ccu-main-HmIP-RF"]

    alt Failed clients exist
        Sched->>RC: recover_all_failed()
        RC->>CSM: transition_to(RECOVERING)

        loop For each failed client
            RC->>RS: get_recovery_state(interface_id)

            alt can_retry (attempts < 8)
                RC->>Client: reconnect_func()
                Client-->>RC: success/failure

                alt reconnect OK
                    RC->>Client: verify_func()
                    Client-->>RC: RecoveryStage

                    alt stage == RECOVERED
                        RC->>RS: record_attempt(SUCCESS, RECOVERED)
                        RC->>RS: reset()
                    else partial
                        RC->>RS: record_attempt(PARTIAL, stage)
                    end
                else reconnect failed
                    RC->>RS: record_attempt(FAILED, FAILED)
                end
            else max_retries
                Note over RC: Skip, already at max
            end

            RC->>RC: sleep(next_retry_delay)
        end

        RC->>RC: _determine_and_set_final_state()

        alt all_success
            RC->>CSM: transition_to(RUNNING)
        else partial
            RC->>CSM: transition_to(DEGRADED)
        else all_max_retries
            RC->>CSM: transition_to(FAILED)
            Note over RC: Heartbeat retry every 60s
        end
    end
```

### Notes

- ConnectionRecoveryCoordinator tracks per-interface recovery state (attempt count, history).
- History is limited to last 20 attempts per interface for memory management.
- In FAILED state, heartbeat retry resets attempt counter to allow one more try.
- Shutdown signal cancels any in-progress recovery.
- Thread Safety: NOT thread-safe, all calls should happen from the same event loop.

---

## 12. State machine integration overview

This diagram shows how the state machines, health tracking, and recovery coordinator work together.

```mermaid
flowchart TB
    subgraph Central["CentralUnit"]
        CSM[CentralStateMachine]
        HT[HealthTracker]
        RC[ConnectionRecoveryCoordinator]
        EB[EventBus]
    end

    subgraph Client1["InterfaceClient (HmIP-RF)"]
        SM1[ClientStateMachine]
        CB1[CircuitBreaker]
    end

    subgraph Client2["InterfaceClient (BidCos-RF)"]
        SM2[ClientStateMachine]
        CB2[CircuitBreaker]
    end

    SM1 -->|state change| EB
    SM2 -->|state change| EB
    CB1 -->|state| HT
    CB2 -->|state| HT

    HT -->|health status| CSM
    HT -->|failed_clients| RC
    RC -->|transition_to| CSM
    CSM -->|SystemStatusChangedEvent| EB

    EB -->|state updates| HT
    HT -->|update health| HT

    RC -->|reconnect| SM1
    RC -->|reconnect| SM2
```

### State propagation flow

1. **Client state change**: ClientStateMachine transitions (e.g., CONNECTED → DISCONNECTED)
2. **Event emission**: Client notifies state change via callback
3. **Health update**: HealthTracker updates ConnectionHealth for the interface
4. **Central state evaluation**: CentralHealth determines if state change is needed
5. **Central transition**: CentralStateMachine transitions (e.g., RUNNING → DEGRADED)
6. **Central event**: SystemStatusChangedEvent emitted for external consumers (e.g., Home Assistant)

### Key decision points

```python
# When to transition Central to DEGRADED
if central.is_running and not health.all_clients_healthy:
    central_sm.transition_to(CentralState.DEGRADED)

# When to start recovery
if central.is_degraded and health.failed_clients:
    recovery_coordinator.recover_all_failed()

# When to transition back to RUNNING
if central.is_degraded and health.all_clients_healthy:
    central_sm.transition_to(CentralState.RUNNING)

# When to enter FAILED state
if recovery_result == RecoveryResult.MAX_RETRIES:
    central_sm.transition_to(CentralState.FAILED)
```

### Notes

- All state machines follow the same pattern: validated transitions, event emission, callback support.
- CircuitBreakers are independent from state machines but contribute to health scoring.
- Recovery is automatic for failed clients, with exponential backoff.
- FAILED state is recoverable via heartbeat retry mechanism.

---

## See also

- [Architecture](../architecture.md) for high-level components and responsibilities
- [Data flow](data_flow.md) for textual data flow and additional sequence diagrams (reads/writes)
- [ADR 0005](../adr/0005-unbounded-parameter-visibility-cache.md) for cache strategy rationale
