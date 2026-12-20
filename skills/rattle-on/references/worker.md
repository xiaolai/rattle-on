# Registered Rattle On jobs

Use a trusted development worker with an existing connection. A worker runs operator-installed targets. It cannot see arbitrary working files. Keep credentials in the configured client. Never submit secrets, source paths, untrusted programs or shell commands.

## First run with MCP

For an authorized walkthrough, use the bundled target `admission` and adapter `go` if listed. For project work use the requested target only.

1. Read `rattle_capabilities()` and `rattle_targets()`. Confirm `data.operations` permits the planned work including status and result, and that `data[target]` lists the adapter. If unavailable, identify what the operator needs to register or grant. Continue with separately labeled local work where useful.
2. Submit `rattle_predesign(target="admission")` or retrieve an existing matching predesign. Complete the job checks below. Save the successful predesign job ID as D. Stop here for formal design only, returning the proof, vectors and decision guide.
3. Review the frozen cases and add any needed application tests. A change to the model, oracle or frozen cases requires fresh predesign. Have the operator install the intended implementation before evaluating it.
4. For diagnostics use `rattle_audit(target="admission", design=D, adapter="go")`. Inspect the first mismatch or mutation witnesses. A completed audit gives `AUDITED` only.
5. To verify use `rattle_verify(target="admission", design=D, adapter="go")`. Both calls take D. Keep their job IDs separate. For the bundled Go example expect 256 cases and the three mutations skip-oracle, skip-real and skip-replay. Case 11 should yield [11,0,0] because oracle agreement is absent.

## Complete every submitted job

Check the response envelope for `ok`. Submission returns `data.id`. Poll `rattle_status(id=...)` with backoff while queued or running. Bound waiting by the task deadline or the advertised timeout. On timeout retain the ID and report pending. On lost acknowledgment check `rattle_jobs()` if available before retrying. Avoid duplicate jobs.

Fetch `rattle_result(id=...)`. Require matching ID, operation, target and `data.state == "succeeded"`. Report cancellation or failure using the sanitized error. For success inspect `data.request` and `data.result`.

- Predesign requires `FROZEN`, matching target and design hash, proof result `PROVED`, zero proof escapes, oracle passed, matching nonempty negative controls and a positive case count equal to the vector count. Retain the proof's vector digest.
- For replay compare the design ID, design hash, adapter name and hash, vector digest and case count with the corresponding request, frozen result and intended installed inputs. Check that the killed mutation IDs match the full reviewed nonempty inventory exactly, including count. Only a successful verify job with verdict `VERIFIED` supports worker verification.
- Bind the evidence to the reviewed source. Rattle directory digests are distinct from Git commit IDs. Compare with an independently known installation manifest or the repository's `rattle_server.engine.tree` on the intended registered directories. If the mapping is unavailable, state that the worker checked its installed copy and the local revision is unconfirmed. On mismatch stop the affected claim, identify drift and rerun on the correct registration. Record job IDs, hashes, counts and limits. Local tests remain separate evidence.
