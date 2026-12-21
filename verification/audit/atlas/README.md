# Audit verdict decision atlas

## Loop map

```mermaid
flowchart TD
  D{Design valid & identity matched?} -->|no| INV[4: AUDIT_INVALID_INPUT]
  D -->|yes| R{Baseline ran?}
  R -->|no| ERR[3: AUDIT_EXECUTION_ERROR]
  R -->|yes| M{Baseline matched?}
  M -->|no| REG[2: AUDIT_REGRESSION_MISMATCH]
  M -->|yes| K{All mutants killed?}
  K -->|no| SUR[1: AUDIT_MUTANT_SURVIVED]
  K -->|yes| W{Witnesses complete?}
  W -->|no| INV
  W -->|yes| CLN[0: AUDIT_CLEAN / can_certify_core = 1]
```

## Escalation matrix

| Bit | Flag | Failure verdict when absent |
| --- | --- | --- |
| 0 | design_valid | `4` (`AUDIT_INVALID_INPUT`) |
| 1 | identity_match | `4` (`AUDIT_INVALID_INPUT`) |
| 2 | baseline_ran | `3` (`AUDIT_EXECUTION_ERROR`) |
| 3 | baseline_matched | `2` (`AUDIT_REGRESSION_MISMATCH`, takes precedence over mutant survival) |
| 4 | all_mutants_killed | `1` (`AUDIT_MUTANT_SURVIVED`) |
| 5 | witnesses_complete | `4` (`AUDIT_INVALID_INPUT`) |

## Storyboards

| Mask | Verdict | Code | Can Certify Core | Scenario |
| --- | --- | --- | --- | --- |
| 63 | `AUDIT_CLEAN` | 0 | 1 | All six checks passed |
| 47 | `AUDIT_MUTANT_SURVIVED` | 1 | 0 | Baseline matched, at least one mutant survived |
| 55 | `AUDIT_REGRESSION_MISMATCH` | 2 | 0 | Baseline ran with mismatches (takes precedence over mutant status) |
| 59 | `AUDIT_EXECUTION_ERROR` | 3 | 0 | Baseline failed to execute cleanly |
| 62 | `AUDIT_INVALID_INPUT` | 4 | 0 | Design receipt invalid |
| 61 | `AUDIT_INVALID_INPUT` | 4 | 0 | Installed identity mismatch |
| 31 | `AUDIT_INVALID_INPUT` | 4 | 0 | Witnesses incomplete despite clean replay and kills |

All 64 combinations of the six Boolean inputs are checked, plus 12 out-of-domain
checks at `2` and `2^64 - 1`. Only `mask == 63` (`AUDIT_CLEAN`, code `0`) yields
`can_certify_core == 1`. Every other mask fails closed with `can_certify_core == 0`.
Each of the six flags has a separate negative control that must fail a proof obligation.
