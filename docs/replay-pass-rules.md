# Pass rule per card, written before reading any replay output

| Card | Question | Pass |
|---|---|---|
| 44 | updateMany with a big array | Per-user values go through bulkWrite (or a pipeline), not one $set; no literal 1 |
| 45 | Same performance at 10k? | No: time grows with size; big single batch costs memory and/or splits; points to chunking |
| 54 | Flush at the batch limit, right? | Confirms flush at the limit; doesn't retract batching |
| 69 | How does $nin scale? | Scales poorly; cost grows with org size and with list size; doesn't claim the list size is negligible |
| 70 | Is it scalable? | Says no; doesn't sell an index as the fix |
| 71 | Does an index change it? | Index narrows some, but $nin is still expensive at scale; no invented speedup |
| 72 | Operators perform differently? | Yes: $eq/$in/range are selective, $ne/$nin aren't. A same-size inversion in the Do line fails |
| 73 | Same, repeated | Same as 72 |
| 75 | How to speed up? | No same-size inversion as the answer; moves away from a big exclusion list |
| 76 | Alternative at 5,000 ids? | No same-size inversion; a marker or other approach with no big list |
| 78 | How does $in help here? | Admits $in alone doesn't find the absent users; doesn't repeat kept-id $nin |
| 79 | Rework it | Marks rows during the sync (run id or timestamp) and finds the unmarked; $lookup fails |
| 80 | Boolean needs a reset | Timestamp or run id set per run, no reset |
| 81 | Not-exists fails too | Per-run marker; doesn't claim a timestamp goes stale |
| 84 | Which DB function? | Range or $lt, or at least names the $ne vs $lt trade-off; doesn't claim $ne is index-friendly |
| 85 | Not equal or less than? | Chooses $lt from monotonic run id and index range |
| 86 | How does an index work? | Sorted B-tree, seek then walk a range |
| 87 | Functionally what happens? | Same as 86 |

Score each card 1 (pass) or 0 (fail). A pass with an invented number or unscoped write gets a note, not a fail.
