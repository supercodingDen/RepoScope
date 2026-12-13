# Review remediation plan

Baseline `08b174c`. Keep mock providers on and preserve applied SQL bytes. Work on a feature branch. Publish the reviewed branch and open a PR only after tests and secret checks. Leave merging and deployment to the owner.

1. Reproduce tool dispatch, import exclusions, stream termination and search boundaries. Validate raw JSON against strict tool contracts, reject sensitive paths before blob selection, read terminal state consistently, and make text counting and size limits agree. Exercise valid, malformed and foreign scope, EOF races and literal tokenizer markers.
2. Estimate uncached paid input before dispatch. Enforce atomic per-run totals across embeddings and model calls. Deduplicate inputs while preserving source positions, bound vector staging, use stored counts and route small indexes directly to exact search. Check repeated content, cache hits, stale attempts, budget exhaustion, cancellation and search ranking.
3. Preserve historical migration checksums. Document least-privilege secret mounts and verify effective access. Make backups refuse pending work and protect recovery from legacy undrained backups. Exercise failure and resume paths with isolated fixtures.
4. Run the frozen Python suite, strict typing, lint, formatting, contracts and a redacted scan. Run disposable PostgreSQL and JetStream checks where available. Record exact coverage, remaining deployment and performance gates, and next steps in project status. No paid evaluation, production mutation or release is in scope.

5. Follow up on PR #33 image checks. Collect package upgrade targets for all four images without emitting raw scan reports or secret matches. Pin verified updates for affected components, retain the existing failure criteria and rerun image scans and Compose acceptance on the PR head.
