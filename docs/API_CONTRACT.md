# API Contract v1

**Status:** Draft v1.0\
**Base path:** `/api/v1`\
**Protocol:** HTTPS + JSON REST\
**Authentication:** Bearer access token; refresh token via Secure
HttpOnly cookie.

This document defines the initial API surface. Exact request/response
schemas must be added before each endpoint is implemented. Do not invent
missing fields silently.

## 1. Conventions

### 1.1 Headers

Authenticated requests: - `Authorization: Bearer <access_token>` -
`Content-Type: application/json` where applicable

Cookie-authenticated refresh/logout endpoints require CSRF/origin
protection. In static frontend deployment (Cloudflare Pages + Cloud Run),
serve the frontend and API under the same registrable domain so
`HttpOnly`, `Secure`, `SameSite` refresh cookies and `Origin`/CSRF
protections operate reliably. Dynamic document resolution and
authorization happen client-side through `/api/v1`.

### 1.2 Success response

A consistent response envelope is recommended:

``` json
{
  "success": true,
  "data": {}
}
```

### 1.3 Error response

``` json
{
  "success": false,
  "error": {
    "code": "INSUFFICIENT_CREDITS",
    "message": "Kredit workspace tidak mencukupi.",
    "details": {
      "required": 5,
      "available": 2
    }
  }
}
```

Do not expose stack traces, secrets, SQL details, provider credentials,
or sensitive source text.

### 1.4 Pagination

Initial page-based format: - `page` - `page_size`

Response should include items and pagination metadata. Enforce a maximum
page size.

### 1.5 Idempotency

Use an `Idempotency-Key` header for operations that create billable
jobs, payment orders, reservations, or other non-repeatable side
effects.

Backend must scope keys appropriately and return the original result for
safe retries.

## 2. Authentication

  -------------------------------------------------------------------------
  Method                  Endpoint                  Purpose
  ----------------------- ------------------------- -----------------------
  POST                    `/auth/register`          Register user and
                                                    create Personal
                                                    Workspace

  POST                    `/auth/login`             Authenticate and issue
                                                    tokens

  POST                    `/auth/logout`            Revoke refresh session

  POST                    `/auth/refresh`           Rotate refresh token

  GET                     `/auth/me`                Current user profile

  POST                    `/auth/verify-email`      Verify email token

  POST                    `/auth/forgot-password`   Request reset email

  POST                    `/auth/reset-password`    Set new password
  -------------------------------------------------------------------------

Requirements: - Argon2id password hashing (constant-time dummy verification
on missing accounts and transparent rehash upgrades on login). - Dual
per-IP and SHA-256 hashed per-account rate limiting on authentication
recovery and login paths. - Generic responses for account-recovery
requests to reduce enumeration. - Refresh token rotation, single-use
consumption, and family revocation under row-level locks. - Cookie-based auth endpoints (`/auth/refresh`, `/auth/logout`) enforce `Origin` allowlist
(with `Referer` scheme+netloc fallback when `Origin` is absent, configurable
via `require_origin_or_referer` in non-production) plus double-submit
`csrf_token` / `X-CSRF-Token` validation, and expire auth cookies
(`Max-Age=0`) on `401` refresh failures. `refresh_token` is `HttpOnly` and
scoped to `Path=/api/v1/auth`, while the readable `csrf_token` cookie uses
`Path=/` (with matching attributes and paths on deletion) so frontend routes
(`/`, `/login`, `/register`) can read it via `document.cookie`. Frontend
single-flight refresh coalescing and logout/refresh generation sequencing
coordinate concurrent calls within a single browser tab; cross-tab refresh
coordination (e.g., `BroadcastChannel` or `navigator.locks`) is explicitly
deferred as a known production-readiness limitation. - Register transaction creates user and exactly one Personal Workspace. - M2 uses a stub transactional email service; real email provider integration remains a separate task before production launch.

## 3. Workspaces

  ----------------------------------------------------------------------------------------------------------
  Method                  Endpoint                                                   Purpose
  ----------------------- ---------------------------------------------------------- -----------------------
  GET                     `/workspaces`                                              List accessible
                                                                                     workspaces

  POST                    `/workspaces`                                              Create organization
                                                                                     workspace

  GET                     `/workspaces/{workspace_id}`                               Workspace details

  PATCH                   `/workspaces/{workspace_id}`                               Update permitted
                                                                                     settings

  DELETE                  `/workspaces/{workspace_id}`                               Delete workspace under
                                                                                     owner policy

  POST                    `/workspaces/{workspace_id}/transfer-ownership`            Transfer ownership

  GET                     `/workspaces/{workspace_id}/members`                       List members

  POST                    `/workspaces/{workspace_id}/invitations`                   Create invitation

  GET                     `/workspaces/{workspace_id}/invitations`                   List invitations

  DELETE                  `/workspaces/{workspace_id}/invitations/{invitation_id}`   Cancel invitation

  PATCH                   `/workspaces/{workspace_id}/members/{user_id}`             Change member
                                                                                     role/status

  DELETE                  `/workspaces/{workspace_id}/members/{user_id}`             Remove member

  POST                    `/invitations/accept`                                      Accept invitation
  ----------------------------------------------------------------------------------------------------------

Rules: - Personal Workspace is created automatically, not through the
organization creation endpoint. - **Workspace switching:** Workspace switching is a client-side active workspace selection. The frontend retrieves accessible workspaces via `GET /api/v1/workspaces`, the user selects an active workspace, and subsequent requests pass the selected `workspace_id` (validated by FastAPI for membership and permissions on every workspace-scoped request). No dedicated server-side workspace-switching endpoint is required. - Only authorized organization roles can
manage members. - Admin cannot transfer ownership or modify the Owner. -
All endpoints enforce tenant isolation. - Removing a member does not
delete their documents. - Invitation acceptance validates token hash,
expiry, unused status, and email match.

## 4. Credits and Payments

  ---------------------------------------------------------------------------------------------------
  Method                  Endpoint                                            Purpose
  ----------------------- --------------------------------------------------- -----------------------
  GET                     `/workspaces/{workspace_id}/credits`                Wallet summary

  GET                     `/workspaces/{workspace_id}/credits/transactions`   Ledger history

  GET                     `/credit-packages`                                  Active package catalog

  GET                     `/payment-methods`                                  Available methods, if
                                                                              enabled

  POST                    `/payments/orders`                                  Create payment order

  GET                     `/payments/orders/{order_id}`                       Payment order status

  POST                    `/subscriptions`                                    Start subscription, if
                                                                              enabled

  GET                     `/workspaces/{workspace_id}/subscription`           Subscription details

  POST                    `/subscriptions/{subscription_id}/cancel`           Cancel subscription

  POST                    `/payments/webhooks/midtrans`                       Provider webhook
  ---------------------------------------------------------------------------------------------------

Rules: - Live payments disabled for initial beta. - Complimentary beta credit allocation must be configurable in backend settings (never hardcode a permanent complimentary credit amount; initial configured amount, credit tariffs, and monetary prices remain **TBD** until decided by the Product Owner). - Credit commitment occurs **only after a valid AI result has been persisted as a reviewable draft (`documents.status = review_required`)**. - DOCX rendering failures must not cause a second AI charge, and re-rendering an already approved document version must not incur another AI-generation charge. - Stale reservations are reconciled idempotently only after verifying with row locks that the associated job is genuinely no longer active. - Backend looks up
price and credits from database. - Verify provider webhook signature. -
Enforce replay protection and idempotent processing. - Never trust
frontend payment status or amount. - Do not expose provider secrets. -
Subscription endpoints may remain disabled until provider and
eligibility are resolved.

## 5. Documents

  ------------------------------------------------------------------------------------------------------------------------
  Method                  Endpoint                                                                   Purpose
  ----------------------- -------------------------------------------------------------------------- ---------------------
  GET                     `/workspaces/{workspace_id}/documents`                                     List workspace
                                                                                                     documents

  POST                    `/workspaces/{workspace_id}/documents`                                     Create document
                                                                                                     draft/container

  GET                     `/documents/{document_id}`                                                 Get document and
                                                                                                     current draft

  PATCH                   `/documents/{document_id}`                                                 Update editable
                                                                                                     metadata/content
                                                                                                     under policy

  DELETE                  `/documents/{document_id}`                                                 Delete/archive
                                                                                                     document

  POST                    `/workspaces/{workspace_id}/documents/{document_id}/sources/upload-intents` Request presigned
                                                                                                     upload intent for
                                                                                                     document source file

  POST                    `/workspaces/{workspace_id}/documents/{document_id}/sources`               Confirm uploaded
                                                                                                     source file or submit
                                                                                                     supported text/form
                                                                                                     input

  GET                     `/documents/{document_id}/sources`                                         View
                                                                                                     source/provenance
                                                                                                     records

  POST                    `/documents/{document_id}/process`                                         Start normalization
                                                                                                     and AI processing

  POST                    `/documents/{document_id}/approve`                                         Approve current draft
                                                                                                     version

  POST                    `/documents/{document_id}/generate`                                        Enqueue DOCX render

  GET                     `/documents/{document_id}/versions`                                        List document
                                                                                                     versions

  GET                     `/documents/{document_id}/download`                                        Obtain short-lived
                                                                                                     download URL
  ------------------------------------------------------------------------------------------------------------------------

*(Note: All endpoints above are mounted under the `/api/v1` base path, e.g., `POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources/upload-intents` and `POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources`.)*

Rules:
-   **Organization Document Permission Policy (Authoritative Backend Enforcement):**
    -   **Owner:** Full access to all organization documents.
    -   **Admin:** Full access to all organization documents.
    -   **Editor:** Full access to documents they own; read-only access (`GET`) to other members' documents.
    -   **Member:** Full access only to documents they own; no access to other members' documents.
    -   For documents owned by other members, **Editor** and **Member** must not edit, add/confirm sources, process, approve, generate, or delete them. Frontend visibility is never a security boundary.
-   **Document Source Endpoints (`upload-intents` & `sources`):**
    -   `POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources/upload-intents` authorizes workspace membership and document write permission, validates file count, declared size, and allowed MIME/extension (`DOCX`, `PDF`, `TXT`), and issues a short-lived presigned R2 upload URL with a random object key bound to `(workspace_id, document_id)`.
    -   `POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources` either confirms a completed presigned upload (verifying object ownership in `(workspace_id, document_id)` before scheduling/running content validation) or records structured form/raw text source input.
-   **Document Lifecycle vs. Job Lifecycle:**
    -   `documents.status` (`draft`, `processing`, `review_required`, `approved`, `rendering`, `completed`, `failed`, `archived`) is separate from asynchronous `jobs.status` (`queued`, `running`, `validating`, `completed`, `failed`, `cancelled`).
    -   `POST /documents/{document_id}/process` reserves credits transactionally, sets `documents.status = processing`, enqueues `queued` `normalize` / `ai_generation` job record(s), and returns `202 Accepted` without executing synchronous Worker, Gemini, or n8n I/O in the HTTP handler. Reserved AI credits are committed only when a valid AI draft is persisted (`documents.status = review_required`).
    -   The human review and approval pause (`review_required` -> `approved`) is represented on `documents.status`, never as a continuously running background job.
-   Approval (`POST /documents/{document_id}/approve`) requires `{ "version_id": UUID, "content_hash": "<64-char sha256>" }`, verifies exact match with `documents.current_version_id` and `document_versions.content_hash`, enforces `documents.status == "review_required"` (with idempotent `200 OK` if the exact current version is already `approved`), and validates `meeting_minutes` readiness preconditions: non-empty `meeting_title`, `meeting_date`, at least one entry in `attendees` and `agenda_items`, at least one non-empty content section among `discussion_summary`, `decisions`, or `action_items`, and zero unresolved `conflicts` (`chairperson`, `organizer`, and `decisions` remain optional when another content section is present).
-   Review edits (`PATCH /documents/{document_id}`) accept optional `expected_version_id`, `expected_content_hash` (`409 CONFLICT` on stale concurrency mismatch), and `resolved_conflict_fields` (requiring explicit resolution or field edit to clear conflicts without auto-resolving untouched candidates). The server ignores client-forged `origin`, `source_id`, `excerpt`, `field_statuses`, or `provenance`, attributing `"grounded"` provenance exclusively from server-verified AI versions and marking human edits/additions `"user_provided"`. No-op saves with identical canonical content hash do not create duplicate versions or invalidate existing approvals.
-   Editing a document in `approved` or `completed` status with substantive content changes creates a new sequential `document_version` (`pending`), marks the previously approved version `superseded` (preserving its `approved_by_user_id` and `approved_at`), clears `documents.approved_version_id` to `null`, and transitions `documents.status` back to `review_required`.
-   **M7-to-M8 Contract for Previously Rendered Documents:** M8 `POST /documents/{document_id}/generate` and `GET /documents/{document_id}/download` must never serve an artifact rendered from a superseded version or an unselected template version; `latest_artifact` and `GET /documents/{document_id}/download` require `documents.status == "completed"`, `documents.approved_version_id == documents.current_version_id`, `current_version.approval_status == "approved"`, `documents.selected_template_version_id IS NOT NULL`, and a latest `document_artifacts` row bound to a completed `docx_render` job whose `(document_version_id, template_version_id)` match `(documents.approved_version_id, documents.selected_template_version_id)`.
-   Switching only `selected_template_version_id` on a `completed` document transitions `documents.status` from `completed` to `approved`, preserves `documents.approved_version_id` and historical `document_artifacts` records untouched, and immediately invalidates current download eligibility until re-rendered with the newly selected template.
-   `GET /documents/{document_id}` returns `review_readiness` and `latest_artifact` alongside `current_version`, `sources_count`, and `jobs`. `GET /documents/{document_id}/sources` retains the 500-character `extracted_text_preview` cap for M7 MVP.
-   Generate (`POST /documents/{document_id}/generate`) accepts optional `{ "idempotency_key" }` / `Idempotency-Key` header, enforces explicit approval (`409 APPROVAL_REQUIRED` if unapproved), enqueues a `queued` `docx_render` job (`documents.status = rendering`) targeting exact `(approved_version_id, selected_template_version_id)` with attempt-scoped artifact output keys per attempt, returns `202 Accepted` immediately without synchronous rendering in the request handler, and incurs zero AI-generation credit reservation or debit (including retries and template-switch re-renders).
-   Download URL (`GET /documents/{document_id}/download`) is issued only after workspace/document `"view"` authorization (Owner/Admin all organization docs, Editor own + read-only others' docs, Member own docs only) and strict artifact eligibility verification, returning a short-lived HMAC-signed URL bound to object key, sanitized filename, and expiry.
-   Delete behavior and retention: both documents and templates are soft-archived; `document_artifacts` retains `ON DELETE RESTRICT` foreign keys to `workspaces`, `documents`, `document_versions`, `template_versions`, and `jobs`.

## 6. Templates

  -----------------------------------------------------------------------------------------
  Method                  Endpoint                                  Purpose
  ----------------------- ----------------------------------------- -----------------------
  GET                     `/workspaces/{workspace_id}/templates`    List available
                                                                    templates

  POST                    `/workspaces/{workspace_id}/templates`    Create template
                                                                    metadata

  GET                     `/templates/{template_id}`                Template details

  PATCH                   `/templates/{template_id}`                Update permitted
                                                                    metadata

  DELETE                  `/templates/{template_id}`                Archive/delete template

  POST                    `/templates/{template_id}/versions`       Add immutable version

  GET                     `/templates/{template_id}/versions`       List versions

  POST                    `/templates/upload-intents`               Create presigned upload
                                                                    intent

  POST                    `/templates/{template_id}/validate`       Validate uploaded
                                                                    template

  GET                     `/templates/{template_id}/placeholders`   List extracted
                                                                    placeholders

  PATCH                   `/templates/{template_id}/mapping`        Save
                                                                    placeholder-to-field
                                                                    mapping

  POST                    `/templates/{template_id}/preview`        Validate/render a
                                                                    limited template
                                                                    preview
  -----------------------------------------------------------------------------------------

Notes:
-   `/preview` validates DOCX XML, checks mapping against the allowlisted `meeting_minutes` targets, and resolves placeholders/repeating action-item rows against sample meeting minutes data without spending AI credits; generated PDF preview is deferred.
-   Personal Workspaces may only read and select built-in templates (`Notulen Rapat Resmi v1`); creating or uploading custom templates on a Personal Workspace returns `400 VALIDATION_ERROR` (per workspace action policy), and selecting an organization template for a personal document returns `403 FORBIDDEN`.
-   Organization template management (`POST`, `PATCH`, `DELETE`, `/upload-intents`, `/versions`, `/validate` with staged `storage_object_key`, `/mapping`) requires Organization **Owner**, **Admin**, or **Editor** role (`manage_templates`, per `MASTER_SPECIFICATION.md` §5.3); **Member** has read-only inspect/preview access (`403 FORBIDDEN` on writes). Cross-tenant template IDs return `404 NOT_FOUND`.
-   Built-in and published custom `template_versions` are strictly immutable (`PATCH /templates/{id}/mapping` returns `409 CONFLICT` on published versions).
-   Supported placeholder grammar is strictly `{{placeholder_name}}` (`^[a-z][a-z0-9_]{0,63}$`) inside `word/document.xml` and header/footer XML only; Jinja tags, expressions, macros/ActiveX, and conflicting or duplicate action-item repeating rows are rejected with `422 TEMPLATE_INVALID` / `UPLOAD_REJECTED`. User/AI content is rendered strictly as plain text.

## 7. Upload Protocol

Applies consistently to both document source uploads (`POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources/upload-intents` and `POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources`) and organization template uploads (`POST /api/v1/templates/upload-intents` and `POST /api/v1/templates/{template_id}/validate`):

1.  Frontend requests an upload intent from FastAPI.
2.  Backend checks authorization (workspace membership and document/template write permission), file count, declared size, and allowed
    content type.
3.  Backend creates a random object key bound to
    workspace/document/template context.
4.  Backend returns short-lived presigned upload URL and required
    headers.
5.  Frontend uploads directly to private R2.
6.  Frontend confirms upload with backend (`POST /api/v1/workspaces/{workspace_id}/documents/{document_id}/sources` for document sources, or template validation endpoint for templates).
7.  Backend/Worker verifies object existence, workspace/resource ownership, size, magic bytes, archive
    structure, entry count, expansion ratio (zip-bomb protection), safe XML parsing (disabling external entities/DTDs), and content safety. For templates, also validate or normalize Word XML run-split `{{placeholders}}`.
8.  Only validated objects become usable sources or template versions; malformed or unsafe files are rejected.

Initial limits: - 10 MB per file. - 5 files per document. - DOCX, PDF,
TXT. - No arbitrary ZIP or legacy DOC. - Limits are subject to revision
after testing.

Never accept a client-supplied object key as proof of ownership.

## 8. Jobs and Usage

  Method   Endpoint                                     Purpose
  -------- -------------------------------------------- ------------------------------------------
  GET      `/jobs/{job_id}`                             Get asynchronous job status (`normalize`, `ai_generation`, `docx_render`), retry schedule, leases, and attempt history
  GET      `/workspaces/{workspace_id}/usage`           Usage events
  GET      `/workspaces/{workspace_id}/usage/summary`   Usage summary

The backend exposes individual asynchronous job state (`jobs.status`), which is distinct from overall document lifecycle state (`documents.status`), and never exposes raw provider execution internals.

M9 reliability fields included on `JobResponse`:
- `max_attempts`, `next_retry_at`, `lease_expires_at`, `last_heartbeat_at`
- `attempts`: ordered list of `JobAttemptResponse` (`attempt_number`, `provider_execution_id`, `status`, `started_at`, `completed_at`, `error_code`, `safe_metadata`)

Retry and recovery rules:
- Transient failures (`AI_PROVIDER_TIMEOUT`, `AI_PROVIDER_RATE_LIMIT`, `AI_PROVIDER_ERROR`, `WORKER_UNAVAILABLE`, `WORKER_TIMEOUT`, `WORKER_FAILED`, `RENDER_FAILED`, `STORAGE_TRANSIENT_ERROR`, `JOB_LEASE_EXPIRED`, `TRANSIENT_INFRA_ERROR`) requeue the job with bounded exponential backoff when `attempt_count < max_attempts`, preserving `documents.status` (`processing` or `rendering`) and extending the single active `credit_reservations` hold owned by `ai_generation`.
- Permanent failures (`INVALID_INPUT`, `UNSUPPORTED_DOCUMENT_TYPE`, `OUTPUT_SCHEMA_INVALID`, `WORKFLOW_CONFIGURATION_ERROR`, `TEMPLATE_INVALID`, `APPROVAL_REQUIRED`, `UPLOAD_REJECTED`, `VALIDATION_ERROR`, `CALLBACK_INVALID`, `INVALID_JOB_STATE`) or retry exhaustion transition the job and document to `failed` and release the single `credit_reservations` hold cleanly once (`docx_render` never touches credits).
- Terminal failed documents may be explicitly retried by authorized editors/owners via `POST /api/v1/documents/{document_id}/process` (for AI processing) or `POST /api/v1/documents/{document_id}/generate` (when already approved, with zero extra AI credits).

## 9. Internal Service Endpoints

Internal service endpoints (mounted under `/api/v1`) are not public user APIs. They require short-lived HMAC-SHA256 service authentication and strict schemas.

Approved internal endpoints:
-   `GET /api/v1/internal/source-bundles/{source_bundle_id}` (relative: `/internal/source-bundles/{source_bundle_id}`): Used by n8n or fallback orchestrator to retrieve normalized source data bound to the job's workspace and document (`source_bundle_id`). No public unauthenticated source retrieval is allowed.
-   `POST /api/v1/internal/workflows/callback` (relative: `/internal/workflows/callback`): Used by the workflow orchestrator (n8n / fallback) to report AI workflow completion or failure.
-   `POST /api/v1/internal/workers/callback` (relative: `/internal/workers/callback`): Used by the Python Worker to report `normalize` and `docx_render` completion or failure, returning `200 OK` immediately after persisting job state without blocking on downstream paired `ai_generation` dispatch. The Worker never connects directly to PostgreSQL; durable dispatcher calls (`async_execution=True`) reserve Worker capacity atomically before returning `202 Accepted` and persist outcomes to a local SQLite WAL outbox before delivery.
-   `POST /api/v1/internal/jobs/{job_id}/heartbeat` (relative: `/internal/jobs/{job_id}/heartbeat`): Extends `lease_expires_at` when `(attempt_number, external_execution_id)` matches the currently running attempt; returns `409 INVALID_JOB_STATE` if the lease was lost or superseded so the worker aborts and discards output.
-   `POST /api/v1/internal/jobs/dispatch` (relative: `/internal/jobs/dispatch`): Signed external scheduler trigger delegating strictly to `PostgresDurableJobDispatcher` to claim due `queued` jobs whose `next_retry_at` has arrived (each in its own isolated `AsyncSession`).
-   `POST /api/v1/internal/jobs/reconcile` (relative: `/internal/jobs/reconcile`): Signed external scheduler trigger sweeping expired running job leases (`JOB_LEASE_EXPIRED`), stale credit reservations, and expired `internal_request_nonces` under canonical row locks (`Document -> DocumentVersion -> Job -> CreditWallet -> CreditReservation`).

Security and validation requirements:
-   **Canonical HMAC-SHA256 Signature:** `HMAC-SHA256(secret, "{timestamp}.{event_id}.{METHOD}.{canonical_path}.{raw_body}")` verified using constant-time comparison (`hmac.compare_digest`), binding uppercase HTTP `METHOD`, exact `canonical_path` (including `source_bundle_id` for `GET` source-bundle retrieval), `timestamp`, `event_id`, and exact `raw_body` (`""` for bodyless `GET` requests, never relying on an empty `raw_body` alone).
-   **Timestamp Freshness:** Reject requests outside a **5-minute (300-second)** tolerance window.
-   **Separated `request_nonce` vs `outcome_id` & Durable Nonce Persistence:** `X-Internal-Event-Id` acts as the unique per-transmission cryptographic `request_nonce`: callback endpoints enforce persistence via `workflow_callback_events.event_id`, non-callback Backend internal endpoints (`/source-bundles`, `/heartbeat`, `/jobs/dispatch`, `/jobs/reconcile`) persist nonces in PostgreSQL `internal_request_nonces`, and single-instance Worker internal endpoints (`/normalize`, `/render-docx`) persist nonces in SQLite (`worker_replay_nonces`; shared multi-replica Worker Redis replay storage is deferred until horizontal Worker scaling). Replayed nonces are rejected (`401`/`409`). Logical retry idempotency uses `outcome_id` (`out:{source}:{job_id}:a{attempt}:{exec_id}:{event_type}`) alongside canonical payload hashing and the partial unique index `uq_callback_events_processed_outcome`.
-   **Attempt-Scoped Artifact Fencing (`docx_render`):** Every render attempt binds an attempt-scoped 7-segment object key (`.../artifacts/{job_id}/a{attempt}_{exec8}_{filename}`) and upload TTL bounded by lease TTL; stale attempts cannot overwrite newer artifacts or persist `DocumentArtifact`.
-   **Strict Attempt-Scoped Callback Gate:** Active attempt callbacks return `200 processed`; duplicate `outcome_id` deliveries or late `failed` callbacks from superseded attempts return `200 ignored_duplicate` with zero domain/credit mutation; late `completed` callbacks from superseded attempts, post-terminal callbacks, or conflicting `outcome_id` hashes commit a clean `rejected` row in `workflow_callback_events` and return `409`.
-   **Context & State Validation:** Verify `job_id`, `attempt_number`, `external_execution_id`, `source_bundle_id` expiration, workspace/document binding, and permitted job state transitions.
-   **Payload Bounds & Logging:** Enforce strict payload size limits and never log secrets or unnecessary raw source text.

Never send end-user login tokens, database credentials, or wallet balances to n8n or Worker.

## 10. Initial Error Codes

-   `VALIDATION_ERROR`
-   `UNAUTHENTICATED`
-   `FORBIDDEN`
-   `NOT_FOUND`
-   `CONFLICT`
-   `RATE_LIMITED`
-   `INSUFFICIENT_CREDITS`
-   `INVALID_JOB_STATE`
-   `UPLOAD_REJECTED`
-   `TEMPLATE_INVALID`
-   `APPROVAL_REQUIRED`
-   `CALLBACK_INVALID`
-   `IDEMPOTENCY_CONFLICT`
-   `PROVIDER_UNAVAILABLE`
-   `INTERNAL_ERROR`

## 11. Rate Limits (Initial Targets)

-   Login: 5 requests/minute/IP and 5 requests/5 minutes/hashed-account.
-   Forgot password: 10 requests/hour/IP and 3 requests/hour/hashed-account.
-   Register: 5 requests/hour/IP.
-   AI processing: workspace quotas and concurrent job caps.
-   Upload: size/count limits and per-user throttling.
-   Initial active generation target: maximum 3 concurrent jobs/user.

These are starting values and must be tuned using observed traffic and
abuse testing.

> **Operational Scope Note (M2 Dev/Beta Limiter & Proxy Trust):** The
> bounded in-memory sliding-window rate limiter uses **independent per-scope
> capacity pools** (`register:ip`, `login:ip`, `login:acct`, `forgot:ip`,
> `forgot:acct`, defaulting to 10,000 keys per scope and configurable per scope),
> SHA-256 hashed account keys, **expired/empty bucket pruning before rejecting
> new keys**, and **safe saturation logging/metrics without raw identifiers**,
> and is intended for **single-instance local development and single-instance
> beta only**. Active buckets are **never evicted**; when a scope pool is
> saturated by active keys, the limiter **fails closed with HTTP 429
> (`RATE_LIMITED`)** for unseen keys in that scope until existing sliding
> windows expire.
>
> **Availability Implications of Fail-Closed Saturation:** If a single scope
> reaches its configured active-key capacity during a high-cardinality burst or
> volumetric flood, new unseen callers in that scope receive HTTP 429 until
> active buckets age out—preserving active brute-force and recovery counters at
> the cost of temporary unavailability for unseen keys in that saturated scope.
> Independent per-scope pools ensure cross-scope exhaustion cannot occur (for
> example, a registration or IP flood cannot evict or exhaust account-level
> `login:acct` or `forgot:acct` pools). Multi-instance production deployments
> MUST replace this in-memory limiter with a shared backing store (e.g., Redis)
> so counters and capacities remain consistent across workers/replicas.
> Additionally, client IP extraction (`request.client.host`) assumes direct
> connections in dev; production deployments behind a reverse proxy or CDN
> MUST configure trusted proxy CIDR allowlists and forwarded header parsing
> (`X-Forwarded-For` / `Forwarded`) before launch.

## 12. API Definition of Done

Before implementing an endpoint, document: - Request schema. - Response
schema. - Authentication requirements. - Permission requirements. -
Tenant scoping. - Idempotency behavior. - Error cases. - Side effects
and transaction boundary. - Tests.

OpenAPI must reflect the implemented contract.
