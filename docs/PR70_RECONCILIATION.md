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

## Key rotation

Stop every writer, including workers and replicas. Back up the database and escrow its current key. Set FERELD_MASTER_KEY to the active key and FERELD_NEW_MASTER_KEY to a new random key of at least 32 characters using a secret manager. Run `python -m fereld_server.rotate_secrets` from the installed wheel. The transaction rewrites encrypted fields in secrets, tasks, endpoints, environments and managed services. A failed decryption aborts the transaction. After success replace the current key everywhere, unset the replacement variable and restart. Verify a protected secret read before reopening traffic. To roll back, restore the matching database and key together.

## Cloud provisioning boundary

The optional AWS adapter only requests scale-out for an existing, dedicated, unweighted group. Configure FERELD_CLOUD_PROVIDER=aws-asg, FERELD_AWS_GROUP, FERELD_AWS_REGION and FERELD_AWS_SCALE_OUT_POLICY. Use an operator-reviewed launch template with worker enrollment and a simple ChangeInCapacity policy of +1 with at least 60 seconds of cooldown. Bound the group's maximum by the Fereld limit. Restrict DescribeAutoScalingGroups, DescribePolicies and ExecutePolicy permissions to the intended use. [AWS policy execution](https://docs.aws.amazon.com/cli/latest/reference/autoscaling/execute-policy.html) can incur costs.

Scale-out starts disabled. A root operator must explicitly enable it through the autoscaler configuration endpoint on the controller. Observe queue depth, policy decisions, AWS activity and worker registration separately. A request does not prove a worker joined. Drain workers before operator-managed scale-in. No AWS provisioning, automatic scale-in, external audit, physical failover or GPU qualification is claimed here.
