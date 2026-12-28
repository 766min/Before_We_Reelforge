# Run recovery and video retention

[BEF-64 / #108](https://github.com/766min/Before_We_Reelforge/issues/108) adds an inspection entry point and a worker operation for one video. Read the [run records](database.md#실행-기록-보기), [graph recovery rules](architecture/graph-design.md), and [retention policy](schema.md#영상) together when investigating an incident.

## Inspect a stopped run

1. Call `inspect_recovery(run_id, build)` with the same graph factory used by `runs.start`, `runs.answer`, and `runs.proceed`. It takes the existing PostgreSQL run lock and reads the saved checkpoint and execution history. `RecoveryPlan` reports the saved stage, the latest event for that stage, and a reason code.
2. For `ANSWER`, open the saved human request. Use the authenticated `runs.answer` path, which checks the request ID again. For `RESUME`, verify the indicated step and use the existing `runs.proceed` path. Treat the inspection as a snapshot and repeat it if the run has changed.
3. For `VERIFY_POST` or an uncertain booking, check the authoritative Buffer operation. An optional `read_booking` callback must look up the writer's operation for the current run and approved revision. `inspect_recovery` calls `Publisher.result` only when the recorded operation is `DONE`, the reservation is idle, and its post ID and content hash match the saved Buffer ID and approval digest. A missing row, missing or different ID, conflicting digest, or busy operation requires manual confirmation. A known post ID permits a read. The graph's next action still depends on its saved state and the administrator's confirmation.
4. An interrupted B01 can have sent the booking before saving the checkpoint. Check Buffer and the corresponding operation before any retry. For a published video whose final record or notification failed, recover that record or notification. Retain any known publication result and leave actual publication time empty when the provider omits it.
5. `REVALIDATE_CLEANUP_BEFORE_RESUMING` covers C01 and its `CONFIRM` request. A `not_done` answer resumes directly at C01. Keep the run in manual handling even if the `CONFIRM` task saved that answer and stopped before the next checkpoint, leaving no visible next step or unanswered request. Before resuming, recheck publication, active reservations, and the exact target, ownership and storage evidence under the cleanup guards.
6. `RUN_HELD_FOR_REVIEW` covers terminal graph state held for missing input, TIL verification or a blocked gate. Resolve the indicated condition before continuing the run.
7. `RETENTION_EFFECT_UNVERIFIED` can be returned after the graph has finished, including after publication. `retention_event` points to the exact unresolved file intent. Reconcile the file operation and retain the saved publication outcome.
8. For a terminal H02 discard, `inspect_recovery` requires a trusted, read-only `review_recorded(state)` callback to confirm the saved H02 answers against the review ledger for the run and its video revisions. An exact match allows `COMPLETE`. Otherwise the plan requires manual handling.

   | Reason | What to check |
   | --- | --- |
   | `VIDEO_REVIEW_LOOKUP_REQUIRED` | Connect a trusted review-ledger comparison. |
   | `VIDEO_REVIEW_NOT_RECORDED` | Reconcile the missing review record with the saved discard answer before treating the run as complete. |
   | `VIDEO_REVIEW_UNVERIFIED` | Check the saved review evidence and the database connection. A comparison conflict or an interrupted lookup can both require manual confirmation. |
   | `VIDEO_REVIEW_LOOKUP_FAILED` | Restore access to the review evidence or check its format before inspecting again. |

   This inspection only reads evidence. On this implementation base, opening a terminal run through `runs.proceed` does not backfill its H02 review record.

## Process retention

Call `process_retention(expected, now=..., read=..., ...)` for one video. The expected target includes the run ID, video ID, revision, bytes hash, storage class, and exact file reference. The worker takes the same run lock as graph execution and rejects stale or unowned targets. `read_pending_approval` can supply evidence for an active H02 request from the persisted graph history, including the first observed wait for that request.

| Current evidence | Action |
| --- | --- |
| H02 approval has been pending for at least seven days | Send one approval reminder. |
| Discarded before approval and stored only on the private server | From seven days after the discard decision, remove the verified server file when publication is ruled out and no reservation is active. |
| Discarded after approval and still in Drive `pending` or `approved` | Move the exact file to `rejected` when publication is ruled out and no reservation is active. The existing Drive adapter keeps the file ID. |
| Discarded after approval and in Drive `rejected` for an eligible decision | From seven days after the decision, notify the deciding administrator. An administrator's persisted `TrashConfirmation` at or after the deadline permits moving the same verified file to Drive trash. |
| Publication confirmed for the exact video | Remove the verified private server copy. |
| Missing or conflicting evidence, unknown publication, active reservation, or unverified permission or ownership | Record the manual reason for the affected action. |

Seven days means seven elapsed 24-hour days. The deadline is inclusive. For reminders, supply a notice callback that resolves the intended recipients through the existing notification path. An attempt is recorded before sending, so inspect the record if its delivery is uncertain.

For a storage change, provide a guard that covers the file and its authoritative evidence for the entire operation. The guard must prevent competing application writes, outside edits, or path replacement, and the worker rereads the evidence inside it. A run lock alone cannot control Drive editors. For Drive, supply the existing `FileStore` (for example `DriveFiles`). For private server files, the deletion callback can bind `delete_local_video` to the verified private video root. This helper checks the canonical MP4 path, link count, and bytes hash under the caller's storage guard.

For trash, supply `read_confirmation(saver, run_id, answer_ref)` to read the persisted answer under the same run and storage guards. The result must match the requested confirmation, including the exact target and discard decision. Use opaque account IDs and answer references of up to 128 characters, composed of letters, digits, underscores, dots, colons or hyphens and starting with a letter or digit.

The action records its intent in `execution_events` before writing and appends the confirmed result or the uncertainty. The action key incorporates the video revision, hash, file reference, location and decision reference. File effects also append a `:TARGET:` key for the video revision, storage kind and file reference. This key stays stable across new decisions and Drive folder changes. For trash, the node also appends `:CONFIRMATION:` and JSON with the persisted `answer_ref`, `actor` and UTC `at`. The start and result use the same event node. A second confirmation keeps the action key and cannot repeat the effect or replace the first confirmation's evidence. The keys hash the file reference and the audit uses fixed failure codes.

An unresolved intent holds all file effects on its target. For older events without a target key, it holds file effects for the run. If an operation stopped after recording intent or produced an unknown result, inspect the actual storage state under the run and storage guards. An authorized operator can append a `SUCCEEDED` result to the original event node after confirming the effect, or a `FAILED` result after confirming it did not occur. Leave the intent unresolved while the actual result is unknown. Existing review records hold the decision, actor and time. The notice record tracks the send attempt separately.

## Remaining integration

- The worker requires a trusted source for prior video revisions, final review/discard decisions, and exact publication and reservation evidence. The video, review, and publication tables and adapter are available through [#177](https://github.com/766min/Before_We_Reelforge/pull/177). Callers must wire the authoritative evidence for their operation. A remake replaces the current checkpoint's video data, so use the durable ledger for previous revisions.
- The scheduler or operator must supply candidates, an authorized reminder route, a persisted exact-version trash confirmation, and a storage guard. Drive automation stays gated until the deployment can enforce exclusive ownership and restrict outside changes. The new entry points can be exercised with isolated adapters. Production graph and scheduler wiring, old-version records, and live-account checks remain tracked in #108 and the associated integration work.
