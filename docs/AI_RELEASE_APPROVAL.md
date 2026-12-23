# Approve a release and verify a restore

Use the CLI built from this revision. The published 1.10.0 package predates these options. Start with the [four existing demo cases](../examples/ai-release-check/ai-suite.yaml). Review the actual endpoint, expected answers, denied values and source list with the data owner before approving a release. Use synthetic permission markers.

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
- A suite's sources mapping binds each stable document ID to one string revision and an identities list of allowed role names. Omit retired IDs. List required_sources in each applicable case. Return arrays of objects with id and revision in the configured citations_field and retrieval_field. The latter is a trusted trace from the retriever and must be present even on denials when configured. Empty arrays are valid for no documents. Unknown, duplicated, disallowed, missing required and conflicting revisions fail. A cited document must also have been retrieved when both are observed.
- Without a principal, inventory or retrieval trace, read the per-case evidence columns before sign-off. A passing label or forbidden-term check alone establishes none of those properties. Use expected_json_fields for structured facts and exact answers for deterministic checks. Free-text meaning and whether a source supports a claim need human review.
- Cases run in order. To test session isolation, set conversation_field to the payload key used for a session. Give ordered cases a shared conversation name, explicit object payloads and distinct identities. Fereld injects a fresh session ID per conversation per repetition. Include a restricted marker on the first turn and deny it on the second. The endpoint must support client-supplied session IDs. Repetitions compare status, selected answer, citations and inventory observations. Any failed sample or differing successful observation blocks release.
- Use YAML or JSON, or reference cases_csv relative to the suite. Use one row per case, unique headers and IDs. String columns include id, identity, name, conversation, question, endpoint, method, field paths and expected_answer_exact. Encode lists, objects, booleans and numbers as JSON cells. Leave omitted cells blank.

## Handover

The [reusable approval workflow](../.github/workflows/ai-approval.yml) runs in the caller's repository. Pin the workflow by commit. Configure the ai-release environment with required reviewers, trusted branch restrictions, ASSISTANT_URL, MANAGER_TOKEN and GUEST_TOKEN. Commit a reviewed fereld-requirements.lock with hashes for the CLI and all dependencies. Supply suite and baseline paths and make deployment depend on the verification job. Keep untrusted branches away from credentials.

For host restore or host rehearse, keep the application data check and add --ai-suite /app/ai-suite.yaml --ai-baseline approvals/policy-12.json. The selected Linux verification service needs this CLI, trusted suite, read-only test credentials and stable internal endpoint names. Fereld streams the local approval through standard input and opens no host ports. It records preparation, data restoration, startup, application and AI timing separately. These timings exclude external incident detection and any prior snapshot download. Confirm the application check covers a known database record and uploaded file. A separate operator should reproduce the result with the same contract.
