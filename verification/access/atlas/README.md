# Access decision atlas

## Loop map

```mermaid
flowchart TD
  A{Authenticated?} -->|no| D[Deny]
  A -->|yes| S{Scope authorized?}
  S -->|no| D
  S -->|yes| T{Target permitted?}
  T -->|no| D
  T -->|yes| O{Owner required?}
  O -->|no| Y[Allow]
  O -->|yes| M{Owner matches?}
  M -->|yes| Y
  M -->|no| D
```

## Escalation matrix

| Bit | Flag | Denial condition |
| --- | --- | --- |
| 0 | authenticated | Absent |
| 1 | authorized_scope | Absent |
| 2 | requires_owner | Present without bit 3 |
| 3 | owner_matches | Absent when bit 2 is set |
| 4 | target_allowed | Absent |

## Storyboards

| Mask | Decision | Scenario |
| --- | --- | --- |
| 19 | Allow | No owner required |
| 27 | Allow | Owner matches but is optional |
| 23 | Deny | Wrong owner for an owned resource |
| 31 | Allow | All checks succeed |
| 15 | Deny | Target excluded despite ownership |

All 32 combinations are checked. The caller derives trusted flags from the
authenticated request and stored policy. The proof only covers their combination.

Each field is a u64. The five range postconditions deny any value above one,
including an invalid owner match on an operation that needs no owner.
The independent oracle supplements the 32 frozen cases with 20 invalid-input
checks at 2 and the maximum u64 value. Each of the five flags has a separate
negative control that must fail a proof obligation.
