# Booking and publication results

[BookingNode and PublicationResultNode](../src/reelforge/publication_nodes.py) supply B01 and V01 to [the existing graph](../src/reelforge/graph.py). The graph handles approval and routing. [PublishRecordNode](../src/reelforge/publish_record_node.py) handles the Notion update after V01 confirms publication.

## Before booking

S01 supplies the Drive file ID stored with the exact video revision. S02 supplies the Notion publication card ID. The caller supplies a verified Drive reader that downloads the referenced video and a sharing check that rechecks the current source, TIL and storyboard conditions. B01 compares the last persisted review with the approval and video revision in the checkpoint. The selected candidate and revision must match the video’s stored storyboard before B01 creates a booking claim. The approval covers the video SHA-256, caption, channel and scheduled time. B01 independently hashes the bytes it will pass to the publisher and checks sharing immediately before writing the booking intent.

The booking uses the existing PostgreSQL [video ledger](../src/adapters/videos.py) and [external operation journal](../src/adapters/resources.py). Its operation key is derived from the run ID, approval digest and video revision. The journal claim is acquired before checking whether the ledger permits a new booking. B01 checks the owner and commits the journal send marker in the same database transaction. Only a caller that obtains that marker records the ledger intent. The [publisher port](../src/ports/publisher.py) allows B01 to recheck the stored approval, current sharing and claim immediately after the asset upload and before Buffer creates the post. A refusal at that point leaves no new reservation. A known pre-create failure is recorded in the ledger and the same attempt is closed to replay. After a confirmed reply, B01 commits the Buffer post ID to the journal first and then updates the ledger.

## Recovery and timestamps

| Stored evidence | B01 or V01 behavior |
|---|---|
| The journal has a completed booking and the ledger lost the post ID | B01 restores that exact ID and continues to V01. |
| The journal has a sent marker without a confirmed result | B01 waits for an active owner. After its claim expires, the work requires human verification, even when the ledger intent is missing. |
| Buffer reports an uncertain result | B01 keeps the ledger intent and marks the journal unknown. The graph routes to its existing manual path. |
| The publisher reports a failure before creating the post | B01 records a failed attempt. A new booking after this recorded attempt needs reconciliation. |
| Buffer still reports scheduled or sending | V01 returns `PENDING`. The next check is due at the booked time, or one minute after a check that happens at or after that time. |
| Buffer confirms publication | V01 saves the confirmed status and any actual timestamp and continues to F01. A link stays empty when it is missing, fails the ledger’s HTTPS format, contains a NUL, or cannot be encoded as UTF-8. |

V01 accepts an ID only when the checkpoint, publication ledger and completed journal entry agree. When it confirms publication, it hands F01 the journal operation reference. F01 checks that reference against the same approval, video revision and Buffer ID before consulting the existing Notion card. It keeps the actual timestamp in the ledger when a later response omits it, ignores links that cannot be stored and can fill a missing link with a valid equivalent Instagram post reference. Conflicting post identities still require manual verification. The scheduled time belongs to the approved request and is never written as the actual timestamp.

## Production dependencies

The composition root still needs to provide S01 and S02 implementations, a public verified video reader for Drive and the current sharing check. The approval persistence in #196 and video generation and channel configuration in #202 remain with their respective owners. Operational wiring for these dependencies and verification with real accounts remain pending for #47.
