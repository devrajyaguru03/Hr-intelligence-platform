# PDF upload and ingestion status (DEV-86)

These endpoints store and queue PDFs. They do not extract text or call a model.
A resource-limited worker will perform structural PDF validation, extraction,
chunking and publication in the next ingestion slice. A 202 response means the
upload is durable and queued, not that the PDF has been validated or indexed.

## Enable the endpoints

1. Follow [database provisioning](database-authorization.md) and apply all six
   [migrations](migrations.md) using the separate non-superuser, non-bypass
   `hr_migrator` identity. Runtime code must use `APP_DATABASE_URL` with `hr_app`.
   The new migration rejects administrator or RLS-bypass execution, so its routines
   cannot accidentally become superuser-owned. Forced RLS stays enabled; no
   runtime login gains direct table-write rights.
2. Configure [OIDC authentication](authentication.md). Identity and current
   membership are verified for every request. Upload/delete need
   `documents:write`; status needs `documents:read` and current document access.
3. Set `HR_DOCUMENTS_ENABLED=1` in the API process environment. This opens only
   the application pool unless other configured features need additional pools.
   `HR_UPLOAD_MAX_BYTES` defaults to 10485760 (10 MiB) and can be reduced to any
   integer between 5 and 10485760. Larger values fail startup.
4. `HR_EMBEDDING_DIMENSIONS` selects 768 (default) or 1536. The stored profile uses
   `gemini-embedding-001` and chunker revision `page-600-overlap-80-v1`, matching
   the planned page-preserving 600-token/80-overlap chunker. No model credentials
   or provider call are needed to submit uploads. Keep the future worker on this
   exact profile; changes create a different indexing generation.
5. Start the existing Uvicorn entry point. `/ready` requires schema revision 6;
   `/health` remains process liveness. Without document configuration the routes
   fail closed rather than use an administrative login.

## HTTP contract

| Request | Result |
| --- | --- |
| `POST /v1/documents` | Multipart form with one `file` part and optional UUID `document_id`; 202 with `document_id`, `version_id`, `job_id` |
| `GET /v1/jobs/{job_id}` | 200 with identifiers, state, total_pages, extracted_pages, indexed_chunks and terminal reason |
| `DELETE /v1/documents/{document_id}` | 204 with an empty body; requires current write access |

Upload a new document by omitting `document_id`. The server generates the document
ID, uses a neutral title and grants its verified principal write access. To upload
a revision or retry an existing document, include its returned `document_id`.
Identical bytes plus the same document, tenant and indexing profile return the
original version/job IDs, even under concurrent uploads. A duplicate older version
does not replace the latest requested version pointer. Uploading without an ID
creates a separate document, even if its bytes match another document; there is
no cross-document or cross-tenant content existence lookup.

No tenant, principal, capability, title or profile fields are accepted from the
client. Unknown/duplicate fields, malformed UUID form values and malformed
multipart bodies return 415. Filenames are ignored; client MIME labels cannot
prove that a file is a PDF. The bytes must start with `%PDF-`. This signature is
only an admission check: encrypted, damaged or image-only files can still be
queued, and must receive explicit terminal outcomes from the future worker.

The streaming parser bounds the PDF separately from the whole multipart body.
Multipart overhead is limited to 64 KiB; header size/count and field lengths are
also bounded. Limits apply to chunked requests without Content-Length. Oversized
bodies/files return 413 before storage; a file exactly at the limit is accepted.

Job states are `queued`, `running`, `complete`, `failed`, `superseded`. Internal
`retry` is exposed as `queued`, with no terminal failure reason. Only failed jobs
carry a reason: `encrypted`, `image_only`, `invalid_pdf`, `limit_exceeded` or
`unavailable`. Page coverage is explicit: extracted pages may be a subset of the
reported total. The indexed count includes staged chunks without exposing their
text or vectors. The previous active document version remains readable while a
new version is queued.

Missing, foreign-tenant, deleted or revoked objects all return the same 404.
Missing/expired identity returns 401; revoked membership returns 403. Errors
contain a safe message and server-generated correlation ID, also returned in
`X-Correlation-ID`. Soft deletion immediately hides status, revisions and retrieval
results, while retaining immutable source bytes for the later retention process.
A repeated deletion returns 404 because the document is no longer visible.

## Transactions and security

Migration 0005 grants `hr_app` execution of only three reviewed routines:
`submit_pdf`, `soft_delete_document` and `indexed_chunk_count`. Their owner is the
non-bypass deployment identity; scoped owner policies still enforce forced RLS.
Each routine fixes its search path and qualifies table names. PUBLIC and other
runtime roles cannot call them. Direct edits to ACLs, active pointers, versions,
jobs or staged text remain denied to `hr_app`.

Submission locks the current write ACL and target document, authorizes revisions,
resolves the profile, and writes bytes/version/job/latest pointer together. The
adapter appends its content-free upload audit in the same transaction. A version,
job or audit failure rolls back the entire new submission. Deletion also commits
together with its audit. Denied and failed operations are audited separately after
rollback. Audit unavailability fails closed. Status reads are audited too.

Only static SQL with bound values reaches PostgreSQL. No disk paths, model calls,
client-selected identity, raw exception messages or PDF contents enter audit or
application logs. Runtime database URLs continue to require certificate-verified
TLS outside the explicit loopback development exception.

## Verification

Run deterministic unit checks:

```sh
uv run --locked pytest -q tests/unit/test_document_uploads.py
```

On an explicitly approved isolated PostgreSQL server, configure the private test
settings described in [database authorization](database-authorization.md), including
`HR_RUN_MIGRATION_TESTS=1`, `HR_RUN_DB_TESTS=1` and the dedicated role connection
settings, then run:

```sh
uv run --locked pytest -q tests/integration/test_documents.py
uv run --locked pytest -q -m integration
uv run --locked pytest -q
```

Tests use synthetic bytes only and disposable per-test databases. They cover
streaming limits, malicious multipart fields, authentication, cross-tenant and
revoked access, concurrent deduplication, profile scoping, audit rollback, soft
delete visibility and safe errors. No eval needed because these operations do
not change LLM behavior.

Job leasing and fenced worker operations are now available in revision 0006; see
[job leasing and recovery](job-leasing.md). PDF extraction and the ingestion graph
remain the next slice.
