# ADR-0026: Channel Groups Bind Only the Channels a Device Confirms

## Status

Accepted (2026-12-13)

## Context

A device profile (`ProfileConfig`) names channel numbers relative to a base channel: the primary channel, an
optional state channel and secondary channels. A registration (`DeviceProfileRegistry.register`) names the base
channels of a model. `create_custom_data_point` turned every combination into a channel group member and into a
custom data point without comparing it with the channels of the device.

A model that shares a profile or a model prefix with another family therefore inherited channels that are wrong
for it:

| Model                       | Layout                                                                                                   | Result with offsets alone                                                                |
| --------------------------- | -------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| HmIP-WGT, -A, HmIP-WGTC, -A | 1 `KEY_TRANSCEIVER`, 2 `BACKLIGHTING_RECEIVER`, 3 `SWITCH_TRANSMITTER`, 4 to 6 `SWITCH_VIRTUAL_RECEIVER` | Channels 1, 3 and 4 in the backlight group 2; the switch on channel 4 rebased on group 2 |
| HmIP-LSC                    | 1 `UNIVERSAL_LIGHT_RECEIVER`, 2 `UNIVERSAL_LIGHT_WEEK_PROFILE`                                           | A light data point on channel 2; schedule targets for channels 2, 3 and 4                |
| HmIPW-DRS4                  | 0 to 17, 17 is `SWITCH_WEEK_PROFILE`                                                                     | Groups 18 to 30 of the `HmIPW-DRS` prefix; channel 17 in group 18                        |

The first channel group assignment of a channel wins (`Device.add_channel_to_group`), so a wrong member also takes
the channel away from the group it belongs to.

openccu-loom solved this in its ADR 0087 by declaring the accepted channel types per role and binding a channel
only if the device has it with an accepted type.

## Decision

`ChannelGroupConfig` declares the channel types each role accepts: `primary_channel_types`,
`secondary_channel_types` and `state_channel_types`. `_resolve_channel_groups`
(`aiohomematic/model/custom/definition.py`) is the only place that decides the membership of a channel group:

- A candidate channel is bound if the device carries the channel and the role accepts its channel type.
- A group without a bound primary channel does not exist.
- An empty type tuple accepts any channel type. It exists for profiles defined outside of the catalogue. A
  registered profile must declare every role it uses (`tests/contract/test_channel_group_types_contract.py`).

Channel group membership, the channels that get a custom data point, and the state and secondary channels of the
`RebasedChannelGroupConfig` a custom data point carries all come from this check. The schedule target channels
are built from that config, so they follow.

The type lists are those of openccu-loom (`internal/model/custom/profile_configs.go`). The contract test pins
them, so both stacks bind the same channels.

### Rejected: binding by the parameters of a channel

A channel could be bound if its paramset description has the parameters of the profile's fields. A parameter does
not identify a role. `STATE` is on `SWITCH_TRANSMITTER` and on `SWITCH_VIRTUAL_RECEIVER`, `LEVEL` on
`DIMMER_TRANSMITTER` and on `DIMMER_VIRTUAL_RECEIVER`, and `ON_TIME` on switch and dimmer receivers: the switch
channel 4 of an HmIP-WGTC has `ON_TIME`, a field of the dimmer profile, which is how the dimmer got onto that
channel. Fields are also optional by design, absent fields are skipped at runtime, and parameters differ by
firmware. The check would depend on data that changes, and it would not give the result of openccu-loom.

### Rejected: one registration per model

Narrowing each affected model with its own registration repairs one model at a time, after someone noticed, and
leaves every model without a fixture unprotected.

## Consequences

- Eight of the 524 fixture devices change; see the
  [migration guide](../migrations/channel_fit_migration_2026_12.md).
- The HmIP-WGT family has one multi-channel group left, so `Device.has_sub_devices` is `False`.
- A model that reports a channel type a profile does not accept loses that binding. For a model with a fixture
  `TestProfilesFitEveryFixture` (`tests/test_model_custom_channel_fit.py`) reports it. For a model without one it
  shows as a missing data point and a debug log line.
- A new profile needs its channel types. `script/check_hmip_device_doc.py` lists the channel types the device
  documentation gives for each role.

## References

- `aiohomematic/model/custom/definition.py` — `_resolve_channel_groups`, `get_unconfirmed_channels`
- `aiohomematic/model/custom/profile.py` — `ChannelGroupConfig`
- `tests/contract/test_channel_group_types_contract.py`, `tests/test_model_custom_channel_fit.py`
- openccu-loom ADR 0087, "The catalogue declares the shape, the CCU confirms the channels"
