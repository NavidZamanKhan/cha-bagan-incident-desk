# Trusted API identity configuration

Set `CHA_BAGAN_AUTH_PRINCIPALS_FILE` to a private JSON file readable by each API replica. The failover compose stack mounts that same file read-only into both replicas. No identity or credential is seeded by the application; without this file, protected commands and `POST /api/v1/session` refuse access.

File shape:

```json
{
  "principals": [
    {"subject": "an-operator-id", "role": "sre_lead", "token_sha256": "64 lowercase hex characters"},
    {"subject": "a-service-owner", "role": "service_owner", "token_sha256": "64 lowercase hex characters", "owned_services": ["payments-api"]}
  ]
}
```

Generate each bearer token with a cryptographically secure random generator (at least 32 characters), store only its SHA-256 digest in this file, and give the token to its intended operator through a private channel. Permitted roles are `sre_on_call`, `sre_lead`, `mesh_owner`, `service_owner`, and read-only `manager`; subjects and digests must be unique. Keep the token and principal file outside Git. Restart both replicas after changing the file; active replicas read the mapping at startup.

Service-owner access requires an exact `owned_services` grant. Mesh-owner access requires an exact `owned_clusters` grant. Missing or unmatched grants fail closed. SRE roles have incident-wide access. Manager cannot read raw history or corrections.

Call `POST /api/v1/session` with `Authorization: Bearer <token>` to retrieve the server-validated `{subject, role}`. Send the same bearer header with protected mutations and raw history/correction reads. Actor fields and `X-Actor-*` headers are ignored. The browser client currently has no credential entry flow, so these protected reads require frontend-owned bearer integration. Real remediation remains disabled.

The running API describes the bearer scheme and `Actor` response in `/openapi.json`. Missing or invalid identity returns `403`. Existing `If-Match` and `Idempotency-Key` requirements still apply to protected mutations.
