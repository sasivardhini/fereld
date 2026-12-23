# Integration of PR 70

Reviewed [the proposed integration](https://github.com/sasivardhini/fereld/pull/70) at 194d7a7 against main at fe641d4. The proposal diverged before the current storage, scheduler and deployment changes. This is a selective integration. The draft's historical results do not qualify the combined tree.

| Area | Decision |
| --- | --- |
| Secrets and keys | Decrypt listings before returning key names. Hash remaining plaintext API keys during schema initialization. Rotate offline with one active key. |
| HA | Tie renew, step-down and release to a process-held fencing token. Treat unknown migration versions as incompatible. |
| Worker recovery | Acknowledge fenced terminal reports after handling. Replay unacknowledged reports on reconnect while the worker process survives. Renew individual active attempts. Preserve current timeout, cancellation and stale-result handling. Streaming events cannot be replayed. |
| SDK workflows | Retry status assignments during a short outage. A lost submission response is ambiguous, so this change introduces no automatic resubmission of that request. |
| Storage, authorization and billing | Keep current atomic storage, immutable publication, scoped responses, live revocation, draining and wallet locking. No duplicate PostgreSQL adapter. |
| Distribution | Publish flat release checksums. Package the same React dashboard served by all three operator URLs. Rebuild dashboard-ui before building packages from a source checkout. |
| Scope | Branch-only test files, historical route counts, older dependency pins and compatibility paths are excluded. Revalidate individual access policies and disaster recovery on the deployment. |

## Final reconciliation on ac06427

The PR head at 194d7a7 conflicted in 20 files. The merge uses the current main implementation as its base and integrates the remaining recovery changes selectively. It keeps the current dashboard, SDK, TLS controls, storage publication and billing rules. Charges above the balance are rejected. Historical test reports and superseded implementations from the branch are excluded.

- Web, inference and scheduled invocations persist a fenced attempt before dispatch. Queue claims use the same attempt record. A stale socket cannot unregister its replacement.
- Reconnection reports the active attempts and unacknowledged terminal messages. Only unexpired attempts with matching fences survive reconciliation. Disconnect recovery may already have invalidated an attempt by the time a worker reconnects. An acknowledgement of a stale report stops retransmission and does not commit its result. Workloads with external effects still need idempotency.
- Restart recovery closes abandoned attempts and releases GPU allocations transactionally. A replicated cancellation updates the receiving control plane's local task and wakes its waiters. Per-function limits are scoped by organization.
- Workflow step updates serialize on the parent row. A resumed step reopens an interrupted workflow. An identical completion retry is safe. Conflicting terminal changes return HTTP 409.

CI measures statement coverage across the twelve critical-path modules listed in the workflow, separately for each supported Python job. The threshold is 95%. This gate does not qualify physical GPU operation, cross-host storage, database promotion or long-duration availability.

## Key rotation

Stop every writer, including workers and replicas. Back up the database and escrow its current key. Set FERELD_MASTER_KEY to the active key and FERELD_NEW_MASTER_KEY to a new random key of at least 32 characters using a secret manager. Run `python -m fereld_server.rotate_secrets` from the installed wheel. The transaction rewrites encrypted fields in secrets, tasks, endpoints, environments and managed services. A failed decryption aborts the transaction. After success replace the current key everywhere, unset the replacement variable and restart. Verify a protected secret read before reopening traffic. To roll back, restore the matching database and key together.

## Cloud provisioning boundary

The optional AWS adapter only requests scale-out for an existing, dedicated, unweighted group. Configure FERELD_CLOUD_PROVIDER=aws-asg, FERELD_AWS_GROUP, FERELD_AWS_REGION and FERELD_AWS_SCALE_OUT_POLICY. Use an operator-reviewed launch template with worker enrollment and a simple ChangeInCapacity policy of +1 with at least 60 seconds of cooldown. Bound the group's maximum by the Fereld limit. Restrict DescribeAutoScalingGroups, DescribePolicies and ExecutePolicy permissions to the intended use. [AWS policy execution](https://docs.aws.amazon.com/cli/latest/reference/autoscaling/execute-policy.html) can incur costs.

Scale-out starts disabled. A root operator must explicitly enable it through the autoscaler configuration endpoint on the controller. Observe queue depth, policy decisions, AWS activity and worker registration separately. A request does not prove a worker joined. Drain workers before operator-managed scale-in. No AWS provisioning, automatic scale-in, external audit, physical failover or GPU qualification is claimed here.
