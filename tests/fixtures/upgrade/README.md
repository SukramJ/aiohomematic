# Files of released versions

Each archive holds the cache files a released version wrote, and the unique ids it
created from them. They are written by that release, never by hand or by today's code.

| Archive        | Version  | Commit     | Made with                                                                                     |
| -------------- | -------- | ---------- | --------------------------------------------------------------------------------------------- |
| `2026.7.1.zip` | 2026.7.1 | `03be6ced` | `aiohomematic==2026.7.1` in its own environment, one start and stop against godevccu v0.17.0 |

Command of the simulator: `godevccu -mode openccu -auth=true -defaults -devices
HmIP-BWTH,HmIP-eTRV-2,HM-Sec-SC-2,HmIP-BSM,HM-LC-Bl1PBU-FM,HmIP-WRC2`. The central is named
`CCU Upgrade`, has the id `entry-0001` and one interface, BidCos-RF. The devices are
simulated, no data of an installation is included.

`unique_ids.json` lacks programs and system variables: they were keyed on their name until
2026.8.7 and on the id of the CCU since 2026.8.8.
