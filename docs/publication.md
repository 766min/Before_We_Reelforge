# Booking and publication results

[BookingNode and PublicationResultNode](../src/reelforge/publication_nodes.py) supply B01 and V01 to [the existing graph](../src/reelforge/graph.py). The graph handles approval and routing. [PublishRecordNode](../src/reelforge/publish_record_node.py) handles the Notion update after V01 confirms publication.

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
| Buffer still reports scheduled or sending | V01 returns `PENDING`. The next check is due at the booked time, or one minute after a check that happens at or after that time. |
| Buffer confirms publication | V01 saves the confirmed status and any actual timestamp and continues to F01. A link stays empty when it is missing, fails the ledger’s HTTPS format, contains a NUL, or cannot be encoded as UTF-8. |

V01 accepts an ID only when the checkpoint, publication ledger and completed journal entry agree. When it confirms publication, it hands F01 the journal operation reference. Pair `PublicationResultNode` with `PublishRecordNode(publisher, records, require_ledger=True)`. In this mode an absent, empty or mismatched reference requires manual verification before F01 queries Buffer or reads or writes the Notion card. The two-argument constructor also validates any checkpoint that contains the `verification_ref` key, including an empty value. Legacy and pilot calls can use the two-argument constructor with checkpoints that omit the key.

F01 verifies the same approval, video revision and Buffer ID and checks the existing Notion card. It ignores links that cannot be stored and saves a late, validated same-post link or actual timestamp to the ledger before writing the Notion card. If the first card lookup fails with a retryable error, F01 still saves those verified fields and returns the error without writing to Notion. A later retry uses the committed fields even when the refresh leaves them out. A mismatched card blocks enrichment and card writes. Conflicting post identities still require manual verification. The scheduled time belongs to the approved request and is never written as the actual timestamp.

## Production dependencies

The composition root still needs to provide S01 and S02 implementations, a public verified video reader for Drive and the current sharing check. The approval persistence in #196 and video generation and channel configuration in #202 remain with their respective owners. Operational wiring for these dependencies and verification with real accounts remain pending for #47.
