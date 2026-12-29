# Upload-to-publication pilot

[BEF-42 / GitHub #48](https://github.com/766min/Before_We_Reelforge/issues/48)
covers a real TIL run from Markdown upload to Instagram publication and notice,
plus the selection and failure cases below. The runnable offline pilot exercises
the supplied production graph at `9b987687ee59ca64ec3fc9847af1f3ab4b527cdf`
with a dedicated local PostgreSQL and simulated external responses. Real-account
verification is still pending.

## Run the offline pilot

Start with a disposable, empty PostgreSQL database on the local machine. Use
the version used by [CI](../.github/workflows/ci.yml) when reproducing CI
results. The test fixture applies the existing migrations, including the
LangGraph checkpoint tables, and removes its own rows and checkpoint threads.
The fixture falls back to `DATABASE_URL` only when `CI` is explicitly set to
`true` or `1`. For a local run set `PILOT_DATABASE_URL` to the dedicated
test database.

```bash
uv sync
export PYTHON_DOTENV_DISABLED=1
export PILOT_DATABASE_URL='postgresql://pilot@127.0.0.1:55442/reelforge_pilot'
uv run pytest tests/pilot -v
```

Use your disposable database's host, port, username, and database name. A Unix
socket DSN also works. The fixture skips the pilot when no test connection is
configured and rejects remote hosts. Passing with skipped cases does not
establish pilot evidence. All Markdown, IDs, captions, responses, and preview
bytes in the suite are synthetic.

## What the suite observes

| Case | Evidence to compare |
| --- | --- |
| One ordinary pass at 80 | `SINGLE_PASS` names the matching stored evaluation and moves directly to H02. |
| Multiple ordinary passes with a unique best | `TOP_SCORE` names the greatest passing score. |
| Zero ordinary passes with all candidates excluded | P05 writes the master. Its passing evaluation reaches H02. |
| Tied top score with a lower passing candidate | H01 offers only the tied pair. A team member's selection is refused. The accepted admin choice is recorded once. |
| All evaluations held | The run records `HELD` and sends an input-check notice. The master and video do not start. |
| Next-morning review | Reopening the run from PostgreSQL preserves the H02 request. A time that expired overnight needs a replacement. The approval event records the exact synthetic reviewer, distinct from the uploader and run ID, and ties the response time to the approved video identity and hash. |
| Scheduled, then published | A PUT to the issued Buffer URL carries the approved bytes. One create request names the corresponding asset ID, reviewed caption, and channel. The Notion card moves through `SCHEDULED` to `PUBLISHED` and `SYNCED`. The recorded `sentAt` can differ from the scheduled time. When it is missing, the actual publication time is empty. |
| Video discard | H02 records the exact reviewer and decision. There is no approved upload, publication card, or booking. Resubmitting the earlier request does not approve the discarded video. |
| Booking response lost | A create request has been sent, but lookup cannot establish the outcome. B01 records `UNKNOWN`, X01 flags it for a person, and reopening the run does not send another request or remove the approved bytes. |
| Publisher reports failure | V01 reads the existing post ID and X01 flags `FAILED`. The approved bytes remain available while cleanup is unverified. |
| Publication confirmed and Notion write fails | F01 fails with a retryable record error. The notice describes a record failure. Resuming F01 writes the card without creating another post. |

An `execution_events.NOTIFIED` row records an attempt. The test notifier
captures the corresponding message and verifies the intended alert and its
deduplication across resumes. Slack delivery must be observed separately in
the real pilot.

## Node wiring and replacement boundaries

The repository exposes [the graph factory](../src/reelforge/graph.py) and
[the run service](../src/reelforge/runs.py). At the base revision there is no
production entry point assembling this upload-to-publish graph. The
[harness](../tests/pilot/pilot_harness.py) supplies the following wiring.

| Stage | Production code exercised | Test-owned wiring or replaced boundary |
| --- | --- | --- |
| Upload and A01 | `adapters.uploads.add/saved/find`, real rows, file SHA and source ID | Test reads the synthetic `.md` from disk and puts bytes in fake Drive. A01 accepts its source ref. No upload UI/API, topic loader, or automatic scheduler triggers this run. |
| P01 / P02 / ADOPT | `RefineNode`, `ReviewNode`, `AdoptionNode`, document versions, resource records, TIL assessment, adoption and their SQL stores | Existing refinement/review fixtures supply the AI replies, transmission checks, and Drive file port. The test provides the adoption evidence reader and a successful first-original comparison record. The original-comparison service and live sharing providers are outside the scenario. |
| P04 / P05 / E01 / CHECK | `StoryboardNode`, independent assessment and scoring, stored storyboard versions and evaluation requests/results, graph aggregation and selection | Test injects prompt and storyboard model output, the adopted TIL reader and Drive JSON body store. E01 maps deterministic scores or a missing gate to the production evaluation API. The test also supplies the passing storyboard's `CLEAR` release verdict because the base provides a `BLOCK` writer with no corresponding `CLEAR` writer. CHECK reads the saved release and latest evaluation. |
| M01 / M02 / M03 / H02 | `VoiceNode`, local scene WAV and timing files, graph review and approval binding | The speech port returns synthetic WAV and timings. M02 returns a synthetic visual ref. M03 checks the timing/voice bytes, then supplies synthetic preview bytes, a QC flag and a caption. This provides no render, media quality, or voice service evidence. |
| S01 / S02 | Real preview SHA check in the harness and the production Notion record adapter | Node callbacks are test-owned. S01 stores approved preview bytes in an in-memory Drive replacement. S02 uses an in-memory Notion tool endpoint with search, create, and fetch-back responses. |
| B01 / V01 / F01 | `BufferPublisher.schedule/result`, `NotionRecords.set_status/set_publish_info`, graph publication and failure paths | Node callbacks are test-owned. The Buffer MCP tool calls and HTTP asset PUT are replaced. Notion MCP tool calls are replaced. F01 reads the existing Buffer post again for its actual time because the base graph state does not carry it. |
| X01 / C01 and notifications | Graph branch and run status, event records, notice selection and formatting | X01 flags the simulated outcome on the card. C01 fails the test if invoked without cleanup evidence. No production cleanup effects are used. The notifier collects messages in memory. |

The separate video/review/publication tables proposed in [#177](https://github.com/766min/Before_We_Reelforge/pull/177)
are absent from the pinned base. The pilot verifies accepted answers in
`execution_events`, along with checkpoint state and adapter observations.
The render and final Notion node changes in [#167](https://github.com/766min/Before_We_Reelforge/pull/167)
and [#171](https://github.com/766min/Before_We_Reelforge/pull/171) are outside
the pinned candidate. Recovery and retention work in
[BEF-64 / #108](https://github.com/766min/Before_We_Reelforge/issues/108)
covers diagnostic and cleanup behavior beyond the baseline pilot.

## Real-account pilot procedure

1. Record the integrated commit, its deployed environment, and the approved
   test workspace, Drive folders, Notion data sources, Instagram channel, and
   Slack destination. Confirm the production upload/API, scheduler, graph build,
   and publication callbacks are wired there. Use one synthetic or approved,
   shareable Markdown TIL and confirm the target account is approved for test
   posting. A missing connection blocks that step. Keep the run ID and last
   confirmed stage.
2. Upload the file through the product. Record its upload/source ID, hash and
   sharing status. Let the configured automatic run pick it up. Follow the
   same run ID through original evidence, stored normalized TIL, assessment,
   adoption, and candidate versions. Capture candidate/evaluation IDs, passing
   count and chosen basis for the zero-, one-, and multiple-pass cases. Record
   the master separately from the initial general candidates. For a tie, use
   the administrator's choice and record the exact tied set.
3. Leave a run waiting for H02 overnight. Confirm the same request and exact
   preview version remain available in the morning. Review the video, caption
   and channel, and supply a new future scheduled time if the original expired.
   Record reviewer role and response time, the run ID, video ID/version, byte
   hash and approval digest. Verify a separately discarded run records the
   reason and creates no reservation.
4. For the approved run, reconcile the Drive file hash, Notion card and Buffer
   post ID. Check the scheduled time before posting and the Instagram permalink
   and actual `sentAt` after posting. Leave the actual time empty when the service
   does not return one. Re-read the Notion review, storage, sync and publication
   statuses and verify the Slack delivery at the approved destination. Keep
   the execution event and observed message evidence under the same run ID.
5. Exercise booking uncertainty and publication or recording failure in an
   approved test environment. Compare the checkpoint, external post if found,
   Notion status, and alert. Preserve approved files while uncertain. Confirm
   the existing booking and Instagram before considering another send. When
   only recording has failed, recover the record by the existing post ID.
6. Log each scenario with commit, run ID, stage, expected and observed result,
   evidence location and unresolved owner. Redact credentials, personal data,
   raw TIL body, and private service details from shared evidence. Track
   discovered gaps using the [issue procedure](issue-workflow.md).
   Keep #48 open until the real upload-to-Instagram record and the required
   scenario evidence exist.

### Run record template

Copy one record per scenario run. Use the same run ID for all evidence in that
record. Leave unverified entries `Pending`. Share only redacted evidence as
described in step 6.

| Field | Value or redacted evidence reference |
| --- | --- |
| Run ID, deployed commit, environment, date and time zone | Pending |
| Scenario, expected result, observed result and last confirmed stage | Pending |
| Upload and input | Pending — upload/source IDs, hashes, sharing status, and automatic run start |
| [First TIL comparison (#99)](https://github.com/766min/Before_We_Reelforge/issues/99) | Pending — source revisions and hashes, first stored TIL version and hash, comparison status, and result reference if available |
| TIL adoption | Pending — evaluated TIL version and evaluation ID, decision, and administrator response evidence if requested |
| Storyboard selection | Pending — initial passing count (0, 1, or 2+), candidate versions, evaluation IDs and scores, selected candidate and basis, master result or tied set and administrator choice if applicable |
| [Prompt versions](prompts.md) | Pending — version or bundled revision by node |
| [Trace observation](tracing.md) | Pending — observed or not observed by node, with a redacted trace reference if observed |
| [Video review (#47)](https://github.com/766min/Before_We_Reelforge/issues/47) | Pending — H02 request and resume times, video ID/version and hash, reviewer role, decision and response time, approval digest or discard reason |
| Storage, booking and publication | Pending — Drive file hash, Notion card and statuses, Buffer post ID and scheduled time, Instagram permalink and actual `sentAt` if returned |
| Notice and failure or recovery evidence | Pending — execution event, observed Slack delivery, and checkpoint or external result for the scenario |
| Unresolved gap and follow-up owner | Pending |

P01 and P02 [trace hooks](../src/reelforge/til_pipeline.py) default to `None`.
A recorded prompt version alone leaves trace observation unverified. The
[adoption evidence reader](../src/reelforge/adoption_evidence.py) defaults to
`_no_comparison`. If the run reaches administrator confirmation with no #99
result, record the comparison as unavailable and log the administrator's
decision in the adoption row.
