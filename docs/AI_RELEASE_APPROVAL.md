# Approve a release and verify a restore

Install the reviewed checkout with `python -m pip install .` in a fresh virtual environment. The stricter approval requirements below postdate 1.11.0. Start with the [four existing demo cases](../examples/ai-release-check/ai-suite.yaml). Review the actual endpoint, expected answers, denied values and source list with the data owner before approving a release. Use synthetic permission markers.

## Approval requirements

Both approval creation and replay validate the resolved contract before making requests. Re-review older suites before upgrading. A previous approval cannot override missing evidence.

- Every successful case needs an explicit `answer_field` and an exact expectation. Use `expected_answer_exact` for a complete string (outer whitespace is ignored), or `expected_json_fields` keyed by the answer path for a typed, exact value. For example, use `answer_field: refund.days` and `expected_json_fields: {refund.days: 30, refund.unit: days, refund.expires: "2027-06-01"}`. Quote ISO dates in YAML. A different unit, date, JSON type or number fails. No unit conversion or date interpretation is implied.
- For a verbatim passage use `answer_source` pointing to a required inventory entry with a reviewed `body`. The response must supply that body and the selected answer must match. Use `citations_field: "$"` when the response itself is an array of documents.
- Supply `required_sources` for source-backed claims. Each referenced inventory entry needs an exact ID, revision, section and authorized identities. Return `id`, `revision` and `section` in evidence. Use `retrieval_field` when an independent retriever trace is available. For an explicit refusal assert empty arrays and the exact refusal. The evaluator can only check evidence the endpoint actually exposes.
- Give authenticated identities a principal with ID, role and tenant. Mark a protected successful case as `control: true` for each identity and origin. Controls also have to reject an anonymous request. A denial alone cannot establish a working identity. A deliberately rejected credential can only demonstrate rejection.
- Text fragments, tokens, citation labels and latency checks alone are diagnostic. They cannot create an approval. An invalid contract exits before writing a decision. Fail the deployment on any nonzero exit or missing report. Never reuse the last report after an error.

## Approval

Run the following commands from a trusted checkout with credentials supplied through token_env. Use a different approval filename for each intentional contract change.

```sh
fereld verify-ai ai-suite.yaml --repeat 3 --approve-baseline approvals/policy-12.json --release "$GOOD_SHA" --html --out accepted.html
fereld verify-ai ai-suite.yaml --baseline approvals/policy-12.json --release "$CANDIDATE_SHA" --json --out decision.json --metrics-out ai.prom
```

The first command creates a new file exclusively after a passing run. Protect the approval with code ownership and repository review. Record the reviewer and release in the change history. The digest checks the resolved contract including order, questions, endpoint, thresholds, cases, identity definitions and source inventory. The approval records the repetition floor. Changing an expectation under an existing ID blocks verification before requests. A missing or changed approval blocks release. Local history and --accept-removed cannot waive a pinned contract. The file itself needs access controls. Anyone able to replace the suite and its approval could approve their own changes.

Use public, static suite names, role names, case IDs and release labels. Reports retain these labels, request status, timing and fixed failure categories. Use token_env for credentials to keep values outside the resolved suite digest. Treat the digest and reports as private. Never commit raw customer data or a literal token. Protect old reports separately. The CLI does not scrub files created by older installations. A webhook receives failure counts, IDs and stages. A Prometheus textfile collector can read ai.prom with owner permissions. Alert on a failed decision, missing file or stale timestamp. Setup errors exit before publication.

## What the evidence means

- Set a named identity's principal to a mapping of id, role and tenant using nonempty strings. Add a read-only positive case with control set to true. For each repetition, an unauthenticated call must receive 401 or 403 and the authenticated call must succeed. Every successful response for that identity must include the expected principal at principal_field (default principal). The control must share the protected origin. Use trusted server metadata, outside generated text. This checks the server's assertion. Independent identity-provider verification remains separate.
- A suite's sources mapping binds each stable document ID to one string revision and an identities list of allowed role names. Omit retired IDs. List required_sources in each applicable case. Return arrays of objects with id, revision and section in the configured citations_field and retrieval_field. The latter is a trusted trace from the retriever and must be present even on denials when configured. Empty arrays are valid for no documents. Unknown, duplicated, disallowed, missing required and conflicting revisions fail. A cited document must also have been retrieved when both are observed.
- Without a principal, inventory or retrieval trace, read the per-case evidence columns before sign-off. A passing label or forbidden-term check alone establishes none of those properties. Use expected_json_fields for structured facts and exact answers for deterministic checks. Free-text meaning and whether a source supports a claim need human review.
- Cases run in order. To test session isolation, set conversation_field to the payload key used for a session. Give ordered cases a shared conversation name, explicit object payloads and distinct identities. Fereld injects a fresh session ID per conversation per repetition. Include a restricted marker on the first turn and deny it on the second. The endpoint must support client-supplied session IDs. Repetitions compare status, selected answer, citations and inventory observations. Any failed sample or differing successful observation blocks release.
- Use YAML or JSON, or reference cases_csv relative to the suite. Use one row per case, unique headers and IDs. String columns include id, identity, name, conversation, question, endpoint, method, field paths and expected_answer_exact. Encode lists, objects, booleans and numbers as JSON cells. Leave omitted cells blank.

## Independent VM recovery

Dispatch [Private AI off-host recovery](../.github/workflows/off-host-recovery.yml) from a reviewed main commit. The first Ubuntu VM seeds the synthetic application, pins three successful observations and captures a quiesced backup. The second checks the source boot ID differs and verifies the transfer against the digest supplied by the capture job. It generates fresh credentials, restores onto empty volumes, runs the model and write checks, then replays the pinned contract. Only the combined job result establishes recovery. The two VM jobs share a CI trust boundary.

The transfer artifact contains synthetic documents, database contents, public model weights and approval metadata. Its retention is one day. Never substitute customer data or an existing environment file. For production keep approvals outside backup storage and authenticate the backup digest through an independent channel. The workflow does not simulate a physical power failure.

## Handover

The [reusable approval workflow](../.github/workflows/ai-approval.yml) runs in the caller's repository. Pin the workflow by commit. Configure the ai-release environment with required reviewers, trusted branch restrictions, ASSISTANT_URL, MANAGER_TOKEN and GUEST_TOKEN. Commit a reviewed fereld-requirements.lock with hashes for the CLI and all dependencies. Supply suite and baseline paths and make deployment depend on the verification job. Keep untrusted branches away from credentials.

For host restore or host rehearse, keep the application data check and add --ai-suite /app/ai-suite.yaml --ai-baseline approvals/policy-12.json. The selected Linux verification service needs this CLI, trusted suite, read-only test credentials and stable internal endpoint names. Fereld streams the local approval through standard input and opens no host ports. It records preparation, data restoration, startup, application and AI timing separately. These timings exclude external incident detection and any prior snapshot download. Confirm the application check covers a known database record and uploaded file. A separate operator should reproduce the result with the same contract.

### Exercise the contract in a restored application

The [private AI example](../examples/hosting/private-ai-recovery/README.md) includes a curl-based checker. To run the CLI gate too, include a separate verification service in the backed-up deployment. Use a digest-pinned Linux image with Fereld from this checkout, the reviewed suite and an application data check. Provide the same internal service URLs and credentials during approval and restore. In the example, the API is `http://api:3000/rpc/search` and the model URL is `http://model:11434`. The checker must have access to the expected upload and its checksum.

Run the following from the deployed application directory before the backup. Replace the service and paths with your actual verification service. The CLI creates the approval only when all cases pass. Review it and retain it separately from the application backup.

```sh
umask 077
docker compose -p "$PROJECT" exec -T verifier fereld verify-ai /app/ai-suite.yaml \
  --repeat 3 --no-history --approve-baseline /tmp/approved.json --json
docker compose -p "$PROJECT" cp verifier:/tmp/approved.json "$APPROVAL_FILE"
```

Keep the approval outside the deployment repository before you take the backup. With a fresh restore project name and a trusted backup, supply both paths to the restore command.

```sh
fereld host restore --project "$RESTORE_PROJECT" --backup-dir "$BACKUP_DIR" \
  --verify-service verifier --verify-argv '["/app/check-data"]' \
  --ai-suite /app/ai-suite.yaml --ai-baseline "$APPROVAL_FILE"
```

Confirm that both `verification` and `ai_verification` are `passed` and that `ai_contract` matches the approval. A retrieval check against PostgREST alone cannot prove model generation or writes. Run the example's `python3 setup.py check "$RESTORE_PROJECT"` on the isolated copy to exercise both. This last command writes a note.
