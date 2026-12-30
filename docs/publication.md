# Approved video storage and publication

[`build_publication_nodes`](../src/reelforge/publication_flow.py) assembles S01, S02,
B01, V01 and F01 for the existing graph. It uses the booking/result nodes from
[#205](https://github.com/766min/Before_We_Reelforge/pull/205), the durable human
review records from [#196](https://github.com/766min/Before_We_Reelforge/pull/196),
and the video handoff fields from
[#202](https://github.com/766min/Before_We_Reelforge/pull/202).

## Composition

```python
from adapters.approved_video import ApprovedVideos
from adapters.buffer import BufferPublisher
from adapters.notion import NotionRecords
from reelforge.publication_flow import build_publication_nodes

publication = build_publication_nodes(
    storage=ApprovedVideos(root_folder_id=approved_drive_root_id),
    records=NotionRecords(),
    publisher=BufferPublisher(),
    can_share=read_current_sharing_gate,
)
nodes = {**other_nodes, **publication.as_graph_nodes()}
# Pass nodes to the existing build_graph(..., checkpointer=saver).
# Execute it through reelforge.runs.start / answer / proceed.
```

`other_nodes`, the Drive root and the sharing reader belong to the application
composition. This factory does not start services, read credentials at construction,
replace the graph, or implement the M03 producer and recovery nodes.
The sharing reader is required: it must reread the current source, TIL and selected
storyboard sharing conditions and return exactly `True` only when all allow the
transfer. A cached flag or an unconditional production callback does not satisfy
this contract. It runs before storage and card creation, before Buffer transfer,
and again after the Buffer asset upload immediately before creating a post.
S02 also invokes it inside the Notion create callback; use a policy/DB reader
that does not reenter the same Notion connection lock.

The production storage implementation is
[`ApprovedVideos`](../src/adapters/approved_video.py). Tests can inject an
`ApprovedVideoStore` with the same durable-write and verified-read guarantees.
There is no default reader that trusts a local preview instead of Drive.

## Required input and ownership

The current state must contain the H02 approval, its digest, reviewer and timestamp,
video ID/version/hash, caption, channel and publish time. The latest DB video and
review must match that exact request and the selected storyboard candidate/version.
Use the existing [`runs` execution API](../src/reelforge/runs.py) so the accepted H02
answer is stored before S01. S01 does not invent a video or an approval record.

S01 reads the local preview once, checks its SHA-256 and supplies a temporary copy
of those same bytes to storage. A restarted S01 with a stored Drive ID verifies
that file instead of uploading it again. It records the verified ID through
`videos.stored` only after the Drive reader succeeds and approval/sharing are
checked again.

S02 finds the selected Storyboards row by candidate ID/version and checks its run.
After reading the approved video from Drive, it compares the row's `Content Hash`
and `Drive File ID` with the exact stored storyboard version in PostgreSQL.
`Drive File ID` identifies the canonical JSON. The row's `Drive URL` points to
the Markdown copy. The completed Notion registration must match the page ID
and data source. Missing, duplicate, unconfirmed or inconsistent Storyboards
records stop S02 before creating a Publications row.
After checking for an existing Publications row, the Notion adapter reads the
Storyboards row again in the same connection. S02 compares the new row with the
durable storyboard and the page selected for the new card. A mismatch stops the
create request and leaves the operation available for retry after correction.
The final sharing and approval checks still run before Notion creates the card.
It creates a Publications row through `save_once.create_row`, with video ID/version,
Drive ID/hash, the storyboard relation and an existing previous-version relation
when available. Its initial review is `APPROVED`, physical storage is `PENDING`,
sync is `SYNCED`, and publication is `READY_TO_SCHEDULE`. The approved schedule is
written with `set_publish_info`; actual publication time remains unset.

S02 writes the initial approved schedule only when no card ID is checkpointed, the
card has no schedule yet and the `notion:publication_first_schedule` journal does
not show an earlier send. The journal is marked sent before the write. A definite
service refusal releases the attempt for retry. If the process stops after that
mark, or the write result is unknown, an empty schedule is left untouched. A
schedule that was written and then cleared also requires manual confirmation, even
when the S02 checkpoint was lost. An operator who sets the approved time on the
card lets S02 continue. S02 rereads the card after the sharing check. At write
time the Notion adapter checks its own fresh lookup against the expected schedule:
empty for the first write, or the previous approved time for a time-only
reapproval. A mismatch leaves the card untouched and stops S02 for human
confirmation before B01 can book. For a first-write mismatch, the journal keeps
S02 from later filling in the time if the operator clears it again. A change
between the adapter's final lookup and the update request is still possible.

After a lost S02 checkpoint, an
existing scheduled time is read and compared instead of written again. An
equivalent instant (including another time zone or the existing minute precision)
is reused as stored. A different or unreadable existing time is preserved and
routes S02 to manual confirmation before any Buffer booking, except for a verified
time-only reapproval on the same saved card. That update requires consecutive
persisted approvals for the same video, bytes, caption and channel; the existing
card time must match the immediately previous approval. The current approval and
sharing conditions are rechecked, and no booking evidence or prior Buffer attempt
may exist. After a successful update, a retry verifies the new time without
writing it again. This permits a new approved time after expiry without hiding
an operator's unapproved change or replaying an unresolved booking.

Before a fresh booking and every F01 card lookup, the flow checks the row's page ID,
run, video/version, Drive ID/hash, storyboard and previous-version relations.
The caption, Buffer channel and `Review Decision=APPROVED` must also agree with
the persisted approval, including in the Buffer after-upload callback.
Before S02 writes an initial or reapproved scheduled time, it reads the current
Publications row after the storyboard and previous-video lookups. It stops for
manual verification if those lookups overlap with a video or relation change,
or if the current time conflicts with the approved time.
For a new booking, B01 rechecks sharing and the stored storyboard hash, JSON
file ID and Notion registration before sending to Buffer and again after the
asset upload, before creating the post. It uses the same lookup order as S02
so a change to the schedule or existing booking evidence can stop a new request.
A concurrent change between the final read and
the remote write can still occur. For the S02 schedule and the F01 result and
status writes, the Notion adapter compares the approved video fields and
relations against the row it already reads immediately before updating. If they
changed, it stops without sending the update. When this blocks the first S02
schedule write and the time and booking checks pass, the journal stays eligible
for retry after the card is corrected. A conflict with an existing time or booking
still requires manual confirmation before a later resume.
F01 accepts a later change to the storyboard's
content hash when its registered page, data source and JSON file ID still match.
F01 checks the video card and its previous-video relation before reading the
storyboard, then rereads the card and checks those fields again before handling
the storyboard result or writing anything. A storyboard mismatch stops the
Notion update. F01 can still preserve a newly confirmed permalink or publish
time for the verified post when the reread confirms video ownership. A video
card mismatch stops both writes. If the ownership recheck fails temporarily,
F01 returns the retry error and leaves the ledger and card as they were.
The completed Notion resource journal must name that same page and current data
source. Relation arrays and the JSON-string relation format returned by the real
Notion adapter are supported. Inconsistent or unresolved ownership stops the flow.

## Drive layout and restart rules

The root must already contain `05_media/pending`. The adapter never creates those
shared folders. An existing run folder or same-version file is adopted only after
its exact metadata and bytes are verified; a mismatch stops without uploading a
replacement. The run folder and `video-vNNN.mp4` use IDs reserved in
`external_resources` **before** any create request. Transport and metadata helpers
remain inside the adapters package; neither `FileStore` nor shared Drive code is
changed.

| Journal operation | Key target | Version | Content hash | Parent |
| --- | --- | --- | --- | --- |
| `drive:approved_video_folder` | Run ID | 1 | SHA-256 of UTF-8 run ID | Pending folder ID |
| `drive:approved_video` | Video ID | Video version | Approved MP4 SHA-256 | Run folder ID |
| `notion:publications` | Video ID | Video version | Existing `save_once` fixed-field digest | Publications data source ID |
| `notion:publication_first_schedule` | Video ID | Video version | SHA-256 of the card page ID | Publications data source ID |
| `notion:publication_scheduled` | Video ID | Video version | SHA-256 of `[page_id, post_id]` (UTF-8) | Publications data source ID |
| `notion:publication_cancelled` | Video ID | Video version | SHA-256 of `[page_id, post_id, "CANCELLED"]` (UTF-8) | Publications data source ID |

| Stored status | Behavior |
| --- | --- |
| `PENDING` | Reserve or reuse the ID, check authorization/lease, mark sent, then upload. A definite refusal releases the sent attempt through the existing journal API. |
| `SENT` | Read the reserved ID only. If metadata and bytes match, finish the journal. Do not resend an unresolved attempt. |
| `DONE` | Verify the same ID, metadata and bytes; do not create a replacement. |
| `UNKNOWN` | Stop for human reconciliation. Do not create a new file, folder or card. |

The underlying Drive upload helper may repeat the **same reserved ID** within its
bounded transport attempt. That cannot create another ID. Across invocations,
`SENT` is read-only; a missing or conflicting result becomes `UNKNOWN`. Transient
verification failures retain the journal for another read. A new object or process
must use the same root, run, video ID/version and database journal.

The reader checks the journal, run-folder identity/location, video name/version,
MIME type, trash flag and Drive checksum, then downloads and hashes the actual
bytes. It checks metadata again after download and rejects journal changes during
verification. It does not move or trash files; they remain in `pending` under this
composition.

## Booking and result boundaries

B01 remains the existing `BookingNode`. The injected live gate also rechecks the
card from the actual Buffer `before_create` callback. The original buffer claim,
publication intent and unknown-outcome rules remain authoritative: an uncertain
reservation is never sent again.

For a **new** booking, the live pre-upload and after-upload guards require a card
with `NOT_STARTED` or `READY_TO_SCHEDULE` and no Buffer post ID, Instagram URL or
actual publication date. An unchanged scheduled time does not clear remote booking
evidence. Both fresh-send guards also compare the card's Scheduled At against the
approved publish_at. The comparison uses the existing Notion date rules: prefer
`date:Scheduled At:start`, fall back to `Scheduled At`, require a timezone and no
end date, and compare to minute precision. Equivalent instants in different time
zones are accepted. A changed, missing or unreadable date requires reapproval and
sends no new booking request; a change during asset upload prevents create_post.
Other publish states, including failed/cancelled/unknown, require human
reconciliation before a new reservation. This check does not run in F01, where
matching published evidence is legitimate and must still be recorded.

B01 delegates directly to the existing node before doing card I/O. A completed
booking journal can therefore restore its exact post ID and ledger after a lost
checkpoint or ledger write, even while Notion or the current sharing reader is
unavailable. This DONE path does not upload, schedule, or read Drive/Notion first;
V01 then verifies that same post. Fresh sends still perform both live guards.

`PublicationNodes.verify` (`V01`) wraps `PublicationResultNode` so it keeps checking Buffer and syncs `Publish Status = SCHEDULED` when `V01` returns `PENDING`, or `Publish Status = CANCELLED` when `V01` returns `CANCELLED`. F01 uses `PublishRecordNode` with
`require_ledger=True`. Its extended card checks are injected at the RecordStore
lookup boundary, preserving this order:

1. Validate `verification_ref` against the confirmed DB publication, approval and
   Buffer resource. Missing or wrong references fail before Notion or Buffer I/O.
2. Refresh the same Buffer post, then validate the Publications card.
3. Preserve newly confirmed URL/time in the publication ledger even if a transient
   card lookup/write failure prevents Notion synchronization.
4. Write publication fields, check ownership again and mark the card `PUBLISHED`.

A retry after Notion failure repeats result synchronization, not booking. The
existing run recorder and injected notifier deliver manual-check or published-link
notices; this module does not add a second notification sender.

## Before booking

S01 supplies the Drive file ID stored with the exact video revision. S02 supplies the Notion publication card ID. The caller supplies a verified Drive reader that downloads the referenced video and a sharing check that rechecks the current source, TIL and storyboard conditions. B01 compares the last persisted review with the approval and video revision in the checkpoint. The selected candidate and revision must match the video’s stored storyboard before B01 creates a booking claim. The approval covers the video SHA-256, caption, channel and scheduled time. B01 independently hashes the bytes it will pass to the publisher and checks sharing immediately before writing the booking intent.

The booking uses the existing PostgreSQL [video ledger](../src/adapters/videos.py) and [external operation journal](../src/adapters/resources.py). Its operation key is derived from the run ID, approval digest and video revision. The journal claim is acquired before checking whether the ledger permits a new booking. B01 checks the owner and commits the journal send marker in the same database transaction. Only a caller that obtains that marker records the ledger intent. The [publisher port](../src/ports/publisher.py) allows B01 to recheck the stored approval, current sharing and claim immediately after the asset upload and before Buffer creates the post. A refusal at that point leaves no new reservation. A known pre-create failure is recorded in the ledger and the same attempt is closed to replay. After a confirmed reply, B01 commits the Buffer post ID to the journal first and then updates the ledger.

When Buffer also validates the channel and organization after upload, that check completes before the B01 callback. A callback error returns through the adapter's error handling without a create request or a post-recovery lookup. A create request with an uncertain response can still trigger the existing asset-matched lookup.

## Recovery and timestamps

| Stored evidence | B01 or V01 behavior |
|---|---|
| The journal has a completed booking and the ledger lost the post ID | B01 restores that exact ID and continues to V01. |
| The journal has a sent marker without a confirmed result | B01 waits for an active owner. After its claim expires, the work requires human verification, even when the ledger intent is missing. |
| Buffer reports an uncertain result | B01 keeps the ledger intent and marks the journal unknown. The graph routes to its existing manual path. |
| The publisher reports a failure before creating the post | B01 records a failed attempt. A new booking after this recorded attempt needs reconciliation. |
| Buffer still reports scheduled or sending | V01 returns `PENDING`. The next check is due at the time Buffer currently holds (`dueAt`, which an admin may have moved), falling back to the approved time, or one minute after a check that happens at or after that time. |
| Notion `Publish Status = SCHEDULED` sync | Inside `V01` (`verify`) when returning `PENDING`, V01 claims `notion:publication_scheduled` and writes `Buffer Post ID` (when blank) then `Publish Status = SCHEDULED`. V01 follows the same post-booking storyboard identity check as F01 (`Content Hash` edits are allowed when the registered page, data source, and `Drive File ID` still match). Through `GuardedPublicationWrites` / `PublicationWriteGuard`, each write re-validates the final row read inside the adapter (immutable video fields, relations, `Buffer Post ID` [exact match before status update], empty published evidence, `Scheduled At`, and allowed status transitions). `RetryableError` stores Notion backoff separately in `scheduled_sync_after = now + max(300s, retry_after)` while Buffer polling keeps `next_check_at = min(base_due, retry_at)` and skips Notion calls until `scheduled_sync_after` elapses. `external_resources` serializes Reelforge workers only; because Notion MCP lacks conditional `If-Match` updates, remote concurrent edits *after* the adapter's final read remain a protocol limitation. |
| Buffer confirms cancellation (`CANCELLED`) | `V01` saves `publications.status = CANCELLED` (preserving `buffer_post_id`, enabled by `0020_publication_cancelled.sql`), claims `notion:publication_cancelled`, and writes `Buffer Post ID` (when blank) then `Publish Status = CANCELLED` through the same shared `_sync_card_status` + `PublicationWriteGuard` checks (from `NOT_STARTED`, `READY_TO_SCHEDULE`, or `SCHEDULED`, without failing on operator-edited `Scheduled At`). `RetryableError` during `CANCELLED` sync is re-raised so `publication_schedule` retries `V01` until Notion reflects `CANCELLED`. On a subsequent `V01` pass when `publications.status = CANCELLED`, only `PUBLISHED` from Buffer promotes the ledger; `SCHEDULED` or `ManualRequiredError` preserves `CANCELLED` instead of overwriting it with `UNKNOWN`. `V01` then routes to `X01`, which persists `publications.status = CANCELLED` when first confirming cancellation from Buffer and preserves `publication = "CANCELLED"` and `cleanup_verified = False`, ending the run in `workflow_runs = MANUAL_REQUIRED` (`Alert.PUBLISH_CANCELLED`). When a run stops with `CANCELLED` and a Notion card exists, `inspect_saved_run` / `GET /admin/recovery/{run_id}` checks `notion:publication_cancelled` and returns `POST_CANCELLED_NOTION_UNSYNCED` (or `BOOKING_CANCELLED_NOTION_UNSYNCED` without a post lookup) when missing/`PENDING`/`SENT`, `POST_CANCELLED_NOTION_UNKNOWN` (or `BOOKING_CANCELLED_NOTION_UNKNOWN`) when `UNKNOWN`, `POST_CANCELLED` (or `BOOKING_CANCELLED_REQUIRES_REVIEW`) when `DONE` matches the card's page ID, data source (`notion:publications.parent_id`), and content hash, and `POST_CANCELLED_NOTION_UNVERIFIED` (or `BOOKING_CANCELLED_NOTION_UNVERIFIED`) when a `DONE` journal mismatches (or card evidence is missing/unconfirmed). In that case, `POST /admin/recovery/{run_id}/verify-publication` accepts `post.status == "CANCELLED"` only when `notion_id` exists and `notion:publication_cancelled` is not `DONE`, `UNKNOWN`, or in progress (and the ledger is not `PUBLISHED`); a mismatched `DONE` journal is rejected with HTTP `409` without auto-modifying the record. On an eligible retry it updates `as_node="B01"` with `publication = "CANCELLED"` (never `"PENDING"`) and re-enters `V01` -> `X01` -> `END` to synchronize Notion without re-booking or opening `C01`. In V1 there is no same-`run_id` rebook (`verify_publication` rejects `SCHEDULED` when either the ledger or checkpoint is `CANCELLED` with HTTP 409, and `save_publication` rejects `CANCELLED` -> `SCHEDULED`/`FAILED`/`UNKNOWN`); operators verify Buffer/Instagram and start a new run. |
| An admin moves the time from the app | Only after `notion:publication_scheduled` is `DONE`. Under the run lock, `booking_api.py` runs `PublicationCardNode.check`, marks the card `Sync Status = PROCESSING`, moves the Buffer post, reads it back, then writes `Scheduled At` and `Sync Status = SYNCED` in one update and resumes V01. Each card write compares the latest row with `write_guard` first; a different approved video or relation returns `409` before Buffer is touched. A failed card write returns `502` and leaves `FAILED`, `UNKNOWN` or `PROCESSING`, never `SYNCED` ([states](screens.md#예약-바꾸기)). The approved request and its digest stay unchanged. |
| An admin cancels from the app | [`booking_api.py`](../src/reelforge/booking_api.py) deletes the Buffer post under the run lock, records the intent in `booking_changes`, saves `CANCELLED`, and resumes V01. Buffer rejects lookups of a deleted post with `FatalError`; V01 keeps `CANCELLED` only when the ledger already says so, then syncs the Notion card as in the row above. It returns `204` only when the run is saved as `CANCELLED` too; otherwise `502`, and the next check or the same request finishes it without calling Buffer again. |
| Buffer confirms publication | V01 saves the confirmed status and any actual timestamp and continues to F01. A link stays empty when it is missing, fails the ledger’s HTTPS format, contains a NUL, or cannot be encoded as UTF-8. |

V01 accepts an ID only when the checkpoint, publication ledger and completed journal entry agree. When it confirms publication, it hands F01 the journal operation reference. Pair `PublicationResultNode` with `PublishRecordNode(publisher, records, require_ledger=True)`. In this mode an absent, empty or mismatched reference requires manual verification before F01 queries Buffer or reads or writes the Notion card. The two-argument constructor also validates any checkpoint that contains the `verification_ref` key, including an empty value. Legacy and pilot calls can use the two-argument constructor with checkpoints that omit the key.

F01 verifies the same approval, video revision and Buffer ID and checks the existing Notion card. It ignores links that cannot be stored and saves a late, validated same-post link or actual timestamp to the ledger before writing the Notion card. If the first card lookup fails with a retryable error, F01 still saves those verified fields and returns the error without writing to Notion. A later retry uses the committed fields even when the refresh leaves them out. A card for a different video blocks enrichment and card writes. Conflicting post identities still require manual verification. The scheduled time belongs to the approved request and is never written as the actual timestamp.

## Validation and remaining verification

[`test_approved_video.py`](../tests/adapters/test_approved_video.py) uses real
PostgreSQL journals and isolated fake Drive HTTP/MCP transports. It covers reserved
IDs, sent markers before effects, folder/video interruption, read-only recovery,
unknown outcomes and identity/location/byte mismatches.

[`test_publication_flow.py`](../tests/test_publication_flow.py) covers approval and
selection changes, card ownership, F01 reference validation before external I/O,
late-field preservation and the real Notion adapter inside the real Buffer async
callback. Its graph tests use PostgreSQL checkpointers, the existing runs API,
production S01/S02/B01/V01/F01, and fake external services. New graph/storage objects
resume the persisted run after Drive/DB and Notion failures without another upload,
card or booking.

No live Drive, Notion, Buffer or Instagram account was exercised for this change.
`BufferPublisher.result()` in [`buffer.py`](../src/adapters/buffer.py) does not map
undocumented cancellation/deletion strings to `"CANCELLED"` yet; live-account
verification of Buffer `get_post` cancellation payloads remains blocked on `#33`.
The application must supply its current sharing reader and other graph nodes.
Changes to sharing after a successful booking/publication, UI scheduling choices,
file movement, recovery operations and the M03 producer are outside this module.
Issue #47 remains open pending the project's real-account verification and remaining
integration; use `Refs BEF-41` and `Refs #47` when publishing its PR.

## Running the publication tests alone

`uv run --locked pytest -q tests/test_publication_flow.py` works without an extra
`PYTHONPATH`. The fake Drive transport is defined in that root test module and
reused by the owned adapter tests, so the flow file does not depend on collection
of a sibling test directory. Tests still require the isolated CI-style database
environment described above; no real external account is used.
