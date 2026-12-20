# Verdict Atlas

## Loop map

```mermaid
flowchart LR
  P[Proof] --> C{Clean proof and controls?}
  C -->|no| R[Revise design]
  C -->|yes| O{Oracle agrees?}
  O -->|no| R
  R --> P
  O -->|yes| F[Freeze vectors]
  F --> I[Implement in any language]
  I --> V{Matching identity, real replay and mutants killed?}
  V -->|no| I
  V -->|yes| A[Accept verification evidence]
```

## Escalation matrix

| Missing bit | Evidence to inspect | Outcome |
| --- | --- | --- |
| 0 | Proof result | Withhold freeze |
| 1 | Proof escapes | Withhold freeze |
| 2 | Oracle comparison | Withhold freeze |
| 3 | Negative controls | Withhold freeze |
| 4 | Input identity | Reject stale verification |
| 5 | Real implementation execution | Reject mock evidence |
| 6 | Replay agreement | Return first divergence |
| 7 | Live mutation results | Inspect surviving mutant |

## Storyboards

| Mask | Freeze | Verify | Interpretation |
| --- | --- | --- | --- |
| 0 | No | No | No evidence |
| 251 | No | No | Oracle disagrees |
| 15 | Yes | No | Design ready for implementation |
| 127 | Yes | No | Mutation coverage incomplete |
| 255 | Yes | Yes | All conditions met |

The two total predicates operate on Boolean evidence. The unconfined input and output
adapter maps eight space-separated digits to the two verdicts. The caller must
validate the underlying evidence. This model makes no claim about worker isolation,
evidence authenticity or correctness outside the specified predicates.
