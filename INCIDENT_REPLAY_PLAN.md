# Incident Replay build plan

**Goal:** Let a developer discover a silent import failure on their own CSV, even without a hand-written expected result. Replay the failure under self-hosted Flagsmith settings and show which change restores the missing record. The developer approves a specific change before the agent applies it and verifies recovery.

The chosen direction is one solo Toggle Wars entry for Tracks 2 and 3. The design below incorporates the November 29 feasibility checks. Its outcomes are acceptance criteria. Implementation and verification status belong in [AGENTS.md](AGENTS.md).

## The demo we want to build

A FastAPI app imports a valid CSV containing three distinct invoice IDs and a quoted description with a line break. Two Flagsmith flags changed around the failure: `fast_parser` and `dedupe_checker`. The request appears to succeed, but one invoice disappears. For the main demo, a judge supplies their own distinct invoice IDs. Move the last invoice to the front and ask whether the same invoices survive. Keep the checked-in manifest as an independent regression check and as a reference for the original scripted demo.

For the interaction fixture, the intended replay evidence is:

| Fast parser | Duplicate checker | What the replay should show |
|---|---|---|
| Off | Off | All three invoices arrive intact. |
| On | Off | All three arrive intact. |
| Off | On | All three arrive intact. |
| On | On | Identify the exact missing invoice. |

Either single-flag reversal repairs this fixture. Show the two verified options and which capability each gives up. Let the developer choose. For a genuinely malformed file that also fails under the last known-good settings, report that the evidence does not support a rollback.

The regular parser returns a list, the fast parser streams rows, and the duplicate checker reads the first row to check for an invoice ID. A fresh iteration over a list includes that row. A one-pass iterator has already consumed it. Verify the four outcomes through the actual import path. Derive the missing ID from the stored rows. An incident label or a hardcoded flag pair must never supply the diagnosis.

## Discover a failure without an expected output file

**Track 3 demo question.** If a customer sends the same valid invoices in a different order, why would a different invoice disappear? The invoice adapter defines one business rule. Reordering distinct, valid invoices must preserve each saved record and its multiplicity. This is metamorphic testing. The project contribution is connecting a broken rule to the flag settings that reproduce it. [Original metamorphic testing paper](https://arxiv.org/abs/2002.12543)

| Local experiment with `interaction.csv` | Saved IDs in original order | Saved IDs after moving the last invoice first |
|---|---|---|
| Both flags off, or either flag alone | 1, 2, 3 | 3, 1, 2 |
| Both flags on | 2, 3 | 1, 2 |

Both failing runs saved two records. Their IDs reveal the fault. A second experiment using fresh IDs `N7` and `Q9` produced only `Q9` in one order and only `N7` in the other. These are observations from the importer. The following CLI behavior is planned.

1. **Start without an alert.** Use the existing upload with `capture=true`, a batch ID, a saved pre-change environment and no manifest. This gives the developer an incident ID even when an HTTP 200 would otherwise go unexamined. Offer the order check from the offline replay CLI. Discover the initial violation at the captured settings before looking at alternative settings. A missing baseline can still permit a local observation, but attribution to changed flags needs both snapshots.
2. **Change just the record order.** Opt in only for at least two valid rows with distinct IDs after the importer's whitespace normalization. Move the last complete CSV record to the front using a CSV reader/writer. Preserve the header, fields, quoted newlines and encoding marker. Compare the original bytes' outcome with a same-order re-encoding as a control. If re-encoding alone changes the result, report the ambiguity. Keep transformed trials isolated from the live batch.
3. **Show what differs.** Compare unordered collections of complete output records, counting repeated records. Print the IDs found only in each run. Repeat the offending pair to establish reproducibility. For two changed Boolean flags, run the same pair in each of four SDK-evaluated configurations. For more than two candidates, report the discovery and the demo's attribution limit. A matching pair supports order independence on this input. A consistently missing record could still pass this check.
4. **Judge the limits.** Accept unseen IDs and a quoted multiline field. A healthy capture gives no rollback proposal. Empty, single-row and repeated-ID inputs are ineligible for the order check. With conflicting duplicate amounts the importer legitimately keeps the first value under deduplication. Malformed rows remain on the existing error-diagnosis path. An unrelated parse error or a non-repeatable result alone cannot justify a flag change.

## Additional ideas and real-world evidence

- **One optional extension after the core demo works.** Compare each proposed one-flag rollback against the two valid, compatible demo batches at the same configuration and app version. In the local experiment, disabling the fast parser restored both the interaction CSV and the CSV with a byte-order mark. Disabling deduplication restored only the interaction CSV. Compute the counts from replay, display both options, and keep the human decision. Exclude the malformed control from the denominator. This measures recovery on those batches only.
- **Why the problem matters.** A SASPy user reported rows disappearing when transferring a dataset with one text column. A DuckDB report documented a CSV query that succeeded with rows missing on malformed input. These are examples of silent loss and input-sensitive behavior. Our demo deliberately uses a different, reproducible importer bug. [SASPy issue 640](https://github.com/sassoftware/saspy/issues/640) · [DuckDB issue 5663](https://github.com/duckdb/duckdb/issues/5663)
- **ML and live monitoring stay outside this submission.** Three CSV fixtures provide neither representative healthy traffic for tuning false alarms nor a labeled incident dataset for evaluating a classifier. The order experiment already discovers an unanticipated missing ID. Revisit anomaly detection if real batch history becomes available and it catches additional incidents on held-out data.

## What to build

1. **Target and capture.** Use the [existing local Flagsmith setup](compose.yaml) pinned to 2.295.2. Capture the original payload, app version, identity and traits, the original batch ID, effective flag values, records or error, and reconciliation from the actual request under an incident ID. A second execution belongs in replay. Save the last known-good and current environment documents. Their diff supplies candidates; the values served to the captured request establish which changes reached it. Use OSS snapshots and APIs so the workflow runs without Enterprise audit logs or change requests.
2. **Replay tool for Track 3.** Given an incident ID, replay the captured input against the same app version in a fresh, isolated destination for each flag combination. Keep other settings fixed. Use Flagsmith's evaluation of each isolated configuration and record the settings actually consumed by the app. For discovery, compare original and reordered inputs as described above. Keep manifest and last known-good comparisons available as distinct sources of evidence. Print the evidence table, including exact record differences. Ship one documented adapter that another developer can run without a model key.
3. **Remediation agent for Track 2.** Give the agent tools to retrieve the incident, run replays, present the evidence, and propose a specific flag change in the demo environment. Before offering a rollback, check the candidate's output against the manifest or the original source IDs and amounts. Two orders can agree and still lose the same invoice. On approval, recheck the tested configuration, apply the selected change with the Flagsmith Management API, then retry through the normal import endpoint. Read the original batch back from storage and reconcile it before reporting recovery. For distinct valid invoices, derive IDs and amounts directly from the source CSV through an independent reader when no manifest was supplied. Matching reordered outputs alone cannot verify recovery. A declined action leaves the environment intact. A changed environment requires a fresh diagnosis before applying the proposal.

The data-science idea is a two-factor controlled experiment. With two Boolean flags there are four settings. The order check compares two input orders per setting, for eight trial imports before controls and repeats. Findings apply to this captured request and app version. Use the last known-good configuration as the reference even when it has features enabled.

## First end-to-end run

1. **Create the evidence before the failure.** Run the known-good release once against the fixture, check its stored records, and save its snapshot. Then change the flags and send the CSV through the normal endpoint. Return an incident ID even when the endpoint reports success but reconciliation finds a missing invoice. Keep the captured CSV bytes intact, including quoted newlines.
2. **Run a small, explicit adapter.** Its inputs are the captured incident and a candidate flag configuration. Its output includes the values the app actually used, the import status, and the stored invoice records or parser error. Use the same import code for normal requests and replays. Check record identities, values, and multiplicity against the fixture manifest so both missing and duplicated invoices are visible.
3. **Handle insufficient evidence.** First reproduce the recorded symptom under the captured configuration and app version. A healthy result under the selected check ends the investigation without proposals. Require the live configuration to match the tested one at diagnosis and again at approval. If the request cannot be reproduced, a required snapshot is absent, or a repeat gives a different result, return an inconclusive diagnosis and offer no flag change. After an approved write, verify the app actually served the new value before claiming recovery. Retry from the same initial data state or use an idempotent import so the retry itself cannot duplicate invoices.

## Stage 3 implementation decisions

1. **Upload compatibility.** Keep the existing `POST /import` response and automatic capture when a baseline comparison detects silent loss. If the caller supplied a manifest, use it and save `manifest.json`. Otherwise use the saved baseline for request-time reconciliation when available. With neither source, the comparison is unavailable and `capture=true` still requests a bundle. Record the source of the comparison in new bundles. An old `manifest.json` with unknown provenance can still support historical replay. Treat its origin as unknown when presenting evidence.
2. **Live recovery target.** Use the batch ID recorded on the original request. For a legacy bundle without one, require `--batch-id` before starting a live action. Reject a supplied ID that conflicts with a recorded one. Offline investigation can proceed without a batch ID. Verify recovery by fetching that same batch after the retry.
3. **One diagnosis for CLI and agent.** Expose `--order-check` on the existing replay CLI and keep the default replay invocation compatible. The flag selects the paired experiment on the same bundle. Have the controller call the shared replay logic directly so a fresh agent session can reproduce the finding without a prior CLI run. For eligible manifest-less inputs, automatically use an independent CSV reader to check the original IDs and amounts when evaluating a repair and verifying the stored batch. Keep discovery based on the paired runs. A missing manifest alone does not make duplicate or malformed input eligible. Preserve the existing error diagnosis and refusal paths.
4. **Solo delivery.** Work in small patches with one observable check per change. First exercise the existing no-manifest README upload. Next use different batch and incident IDs through live recovery. Then try two fresh invoice IDs through the paired check. Protect the final 90 minutes for timing, recording, verifying public links and submission. If the new CLI path misses that cutoff, demonstrate the verified fixture workflow and describe only what shipped.

## Build order and decision points

| Stage | What earns the next step |
|---|---|
| **1. Prove replayability** | Start from an incident ID and supply no culprit hint. Demonstrate the single-parser fault, the two-flag interaction, the malformed-input control, and a silent output difference. The interaction fixture can also demonstrate silent loss. Confirm replay isolation by repeating the incident from clean state. If each case requires hand-preparing a new replay, revisit capture first. |
| **2. Prove approval** | Try Google ADK with the available free-tier Gemini key. Verify that `FunctionTool(require_confirmation=...)` can decline, approve, and resume. If the framework blocks progress, retain the same tool boundaries and human decision in a thin Python agent loop. ADK Web is optional. [ADK confirmation guide](https://adk.dev/tools-custom/confirmation/) |
| **3. Prove integration and reuse** | Show one approved Management API write on self-hosted Flagsmith, then confirm recovery through a fresh app request. Run the documented quickstart from a clean checkout and try a second fixture using the same adapter. The target for a prepared environment is a five-minute trial. |
| **3a. Fix evidence and recovery** | Save the actual HTTP outcome even when the snapshot disagrees. Verify a healthy capture yields zero proposals. With different incident and batch IDs, confirm approved retry restores all original records via `GET /batches/{original_batch_id}`. For older bundles use an explicit batch ID when the original is unknown. |
| **3b. Discover order-sensitive loss** | From a fresh CSV with unknown IDs and no manifest, produce the two output ID lists and the four-setting result. Show a healthy control, a repeated-ID skip, and a malformed-input refusal. Follow the README on a clean checkout without a model key. |
| **4. Demonstrate the submission** | Time a manual and an assisted investigation from the same starting evidence through verified recovery, including preparation. Report measured times and replay counts. Record a 2–3 minute demo opening with the swapped invoices, then showing the four settings, human approval in the live agent, the Flagsmith change, and the original batch readback. Show the malformed control briefly. Publish a public repo with setup instructions and submit its link and the new video. [Scorecard](https://www.wemakedevs.org/hackathons/flagsmith) · [Schedule](https://www.wemakedevs.org/hackathons/flagsmith/schedule) |

For a solo build, finish 3a, then 3b, then record and time the workflow. Add the optional two-batch comparison only if the working submission and recording are secure. Keep the existing ADK and offline paths. A prepared-environment replay time and an end-to-end operator timing answer different questions. Report the latter for Track 2, with the same start and finish for both runs.

**Submission check:** Select Tracks 2 and 3 for the same project. Verify that the public repo opens when signed out, the README explains how to run Incident Replay and where Flagsmith is used, and the video link plays the new incident demo. Submit by **November 29, 2026 at 8 PM IST**. [Rules](https://www.wemakedevs.org/hackathons/flagsmith/rules) · [Schedule](https://www.wemakedevs.org/hackathons/flagsmith/schedule)
