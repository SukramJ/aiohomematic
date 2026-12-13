# Channel Fit Migration (2026.12.6)

## Overview

A device profile names channel numbers relative to a base channel. Up to 2026.12.5 these channels were bound
without looking at the device. From 2026.12.6 a channel joins a channel group and gets a custom data point only if
the device carries the channel and the profile accepts its channel type
([ADR-0026](../adr/0026-channel-groups-bind-confirmed-channels.md)).

No public signature changes. What changes is the model of the devices listed below.

## Breaking Changes

Measured on the godevccu fleet (401 devices) and the CCU session (123 devices) of `aiohomematic_test_support`.
Eight devices change, all in the godevccu fleet.

**HmIP-WGT, HmIP-WGT-A, HmIP-WGTC, HmIP-WGTC-A**

| Property                                 | Before        | After                |
| ---------------------------------------- | ------------- | -------------------- |
| Members of channel group 2 (backlight)   | 1, 2, 3, 4    | 2                    |
| Members of channel group 4 (switch)      | 3, 4, 5, 6    | 3, 4, 5, 6           |
| `group_no` of channel 1                  | 2             | `None`               |
| `group_no` of channels 3 and 4           | 2             | 4                    |
| `is_in_multi_group` of channels 1 and 2  | `True`        | `False`              |
| `Device.has_sub_devices`                 | `True`        | `False`              |
| Switch on channel 4: `group_no`          | 2             | 4                    |
| Switch on channel 4: `Field.GROUP_STATE` | not available | `STATE` of channel 3 |
| Switch on channel 4: `name`              | `ch4`         | empty (primary)      |

**HmIP-LSC**

| Property                               | Before                       | After        |
| -------------------------------------- | ---------------------------- | ------------ |
| Members of channel group 1             | 1, 2, 3, 4                   | 1            |
| Custom data point on channel 2         | light with usage `NO_CREATE` | none         |
| `ScheduleChannelSwitch` data points    | `…_LOCK_1_1` to `…_LOCK_1_4` | `…_LOCK_1_1` |
| `WeekProfileDataPoint` target channels | `1_1` to `1_4`               | `1_1`        |

**HM-LC-Dim1L-CV, HM-LC-Dim1L-Pl, HM-LC-Dim1T-CV, HM-LC-Dim1T-FM, HM-LC-Dim1T-Pl, HB-LC-Bl1-Velux**

Channels the device does not have are no longer members of a channel group
(`RebasedChannelGroupConfig.secondary_channels`, `CustomDataPoint.get_channel_group_addresses()`). No data point
is added or removed.

The `unique_id` of every remaining data point is unchanged.

## Migration Steps

1. A consumer that derives a device split from `Device.has_sub_devices`, `Channel.is_in_multi_group` and
   `Channel.group_master` gets no split for the HmIP-WGT family any more. Entities of channels 1 to 6 belong to the
   device itself. Remove or reassign what was keyed by channel group 2 of these devices.
2. Remove the entities of the three `ScheduleChannelSwitch` data points of an HmIP-LSC
   (`schedule_channel_switch_<address>_schedule_channel_lock_1_2`, `_1_3`, `_1_4`).
3. A profile defined outside of this library keeps binding every channel: `primary_channel_types`,
   `secondary_channel_types` and `state_channel_types` default to an empty tuple, which accepts any channel type.
   Declare them to get the check.

## Search-and-Replace Patterns

None. No name changes.

## Compatibility Notes

- A model that reports a channel type a profile does not accept loses that binding. The skipped channel is logged
  at debug level by `aiohomematic.model.custom.definition`:
  `CREATE_CUSTOM_DATA_POINTS: <model> <address>: profile <profile> does not bind channel <no> as <role> channel
(channel type <type>)`.
- The accepted channel types are those of openccu-loom (`internal/model/custom/profile_configs.go`), pinned by
  `tests/contract/test_channel_group_types_contract.py`.
