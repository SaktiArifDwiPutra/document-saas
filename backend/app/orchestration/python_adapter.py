"""Python fallback orchestrator adapter executing grounded AI workflows via internal API."""

import asyncio
import time
from typing import Protocol
from uuid import UUID, uuid4

import httpx

from app.core.config import Settings
from app.core.internal_auth import compute_internal_hmac
from app.core.job_errors import build_deterministic_outcome_id
from app.orchestration.base import (
    OrchestratorHealth,
    WorkflowDispatchRequest,
    WorkflowDispatchResult,
)
from app.orchestration.lease_heartbeat import run_with_attempt_heartbeat
from app.schemas.ai import (
    SourceBundleResponse,
    WorkflowCallbackRequest,
    WorkflowFailureCode,
)
from app.services.gemini import GeminiProvider, GeminiProviderError

_SUPPORTED_WORKFLOW_KEYS = frozenset({"document_generation_v1", "meeting_minutes_v1"})


class DirectWorkflowBridge(Protocol):
    """In-process bridge avoiding loopback ASGITransport when invoked from background sweepers."""

    async def fetch_source_bundle(
        self,
        *,
        source_bundle_id: UUID,
        job_id: UUID,
    ) -> SourceBundleResponse:
        """Load validated source bundle for an active job directly from persistence."""
        ...

    async def deliver_workflow_callback(
        self,
        *,
        payload: WorkflowCallbackRequest,
        request_nonce: str,
    ) -> None:
        """Submit workflow callback directly through transactional backend domain logic."""
        ...

    async def renew_lease(
        self,
        *,
        job_id: UUID,
        attempt_number: int,
        external_execution_id: str,
    ) -> bool:
        """Renew running job lease directly; return False if lease was lost or expired."""
        ...


class PythonWorkflowAdapter:
    """In-Python WorkflowOrchestrator adapter matching n8n's signed API contract."""

    def __init__(
        self,
        *,
        settings: Settings,
        gemini_provider: GeminiProvider,
        http_client: httpx.AsyncClient | None = None,
        direct_bridge: DirectWorkflowBridge | None = None,
    ) -> None:
        self._settings = settings
        self._gemini = gemini_provider
        self._client = http_client
        self._direct_bridge = direct_bridge

    def _signed_headers(
        self,
        *,
        method: str,
        canonical_path: str,
        raw_body: bytes,
        event_id: str,
        job_id: str | None = None,
    ) -> dict[str, str]:
        ts = int(time.time())
        sig = compute_internal_hmac(
            secret=self._settings.internal_hmac_secret,
            timestamp=ts,
            event_id=event_id,
            method=method,
            canonical_path=canonical_path,
            raw_body=raw_body,
        )
        headers = {
            "X-Internal-Timestamp": str(ts),
            "X-Internal-Event-Id": event_id,
            "X-Internal-Signature": sig,
        }
        if job_id is not None:
            headers["X-Internal-Job-Id"] = job_id
        if raw_body:
            headers["Content-Type"] = "application/json"
        return headers

    async def _send_callback(
        self,
        *,
        callback_endpoint: str,
        payload: WorkflowCallbackRequest,
    ) -> None:
        if self._direct_bridge is not None and self._client is None:
            await self._direct_bridge.deliver_workflow_callback(
                payload=payload,
                request_nonce=f"pywf-{uuid4()}",
            )
            return

        if self._client is None:
            raise RuntimeError("PythonWorkflowAdapter requires http_client or direct_bridge.")

        raw_body = payload.model_dump_json().encode("utf-8")
        max_attempts = 3
        for attempt_idx in range(1, max_attempts + 1):
            event_id = f"pywf-{uuid4()}"
            headers = self._signed_headers(
                method="POST",
                canonical_path=callback_endpoint,
                raw_body=raw_body,
                event_id=event_id,
            )
            try:
                res = await self._client.post(callback_endpoint, content=raw_body, headers=headers)
            except httpx.HTTPError:
                if attempt_idx >= max_attempts:
                    raise
                await asyncio.sleep(0.05 * (2 ** (attempt_idx - 1)))
                continue

            if res.status_code < 400:
                return
            if 400 <= res.status_code < 500 and res.status_code != 429:
                res.raise_for_status()
            if attempt_idx >= max_attempts:
                res.raise_for_status()
            await asyncio.sleep(0.05 * (2 ** (attempt_idx - 1)))

    async def dispatch(self, job_payload: WorkflowDispatchRequest) -> WorkflowDispatchResult:
        """Fetch signed source bundle, call GeminiProvider, and submit signed callback."""
        exec_id = job_payload.external_execution_id or f"pyexec-{uuid4()}"
        attempt_num = job_payload.attempt_number

        def _make_failure(
            *,
            error_code: WorkflowFailureCode,
            safe_error_message: str,
        ) -> WorkflowCallbackRequest:
            return WorkflowCallbackRequest(
                job_id=job_payload.job_id,
                workflow_key=job_payload.workflow_key,
                workflow_version=job_payload.workflow_version,
                document_type=job_payload.document_type,
                event_type="failed",
                outcome_id=build_deterministic_outcome_id(
                    source_service="workflow",
                    job_id=job_payload.job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    event_type="failed",
                ),
                attempt_number=attempt_num,
                external_execution_id=exec_id,
                error_code=error_code,
                safe_error_message=safe_error_message,
            )

        if (
            job_payload.workflow_key not in _SUPPORTED_WORKFLOW_KEYS
            or job_payload.document_type != "meeting_minutes"
        ):
            failure = _make_failure(
                error_code="UNSUPPORTED_DOCUMENT_TYPE",
                safe_error_message="Jenis dokumen atau workflow belum didukung.",
            )
            await self._send_callback(
                callback_endpoint=job_payload.callback_endpoint,
                payload=failure,
            )
            return WorkflowDispatchResult(
                accepted=True,
                provider="python_fallback",
                external_execution_id=exec_id,
                message="Unsupported workflow reported via signed failure callback.",
            )

        bundle: SourceBundleResponse | None = None
        if self._direct_bridge is not None and self._client is None:
            try:
                bundle = await self._direct_bridge.fetch_source_bundle(
                    source_bundle_id=job_payload.input_reference.source_bundle_id,
                    job_id=job_payload.job_id,
                )
            except Exception:
                bundle = None
        else:
            if self._client is None:
                raise RuntimeError("PythonWorkflowAdapter requires http_client or direct_bridge.")
            retrieval_path = job_payload.input_reference.retrieval_endpoint
            get_headers = self._signed_headers(
                method="GET",
                canonical_path=retrieval_path,
                raw_body=b"",
                event_id=f"pybundle-{uuid4()}",
                job_id=str(job_payload.job_id),
            )
            bundle_res = await self._client.get(retrieval_path, headers=get_headers)
            if bundle_res.status_code < 400:
                bundle = SourceBundleResponse.model_validate(bundle_res.json()["data"])

        if bundle is None:
            failure = _make_failure(
                error_code="INVALID_INPUT",
                safe_error_message="Bundel sumber dokumen tidak siap atau tidak valid.",
            )
            await self._send_callback(
                callback_endpoint=job_payload.callback_endpoint,
                payload=failure,
            )
            return WorkflowDispatchResult(
                accepted=True,
                provider="python_fallback",
                external_execution_id=exec_id,
                message="Source bundle retrieval failure reported via signed callback.",
            )

        async def _renew_attempt_lease() -> bool:
            if not job_payload.external_execution_id:
                return True
            if self._direct_bridge is not None and self._client is None:
                return await self._direct_bridge.renew_lease(
                    job_id=job_payload.job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                )
            if self._client is None:
                return True
            hb_path = job_payload.heartbeat_endpoint or (
                f"{self._settings.api_v1_prefix}/internal/jobs/{job_payload.job_id}/heartbeat"
            )
            hb_body = (
                f'{{"attempt_number":{attempt_num},"external_execution_id":"{exec_id}"}}'
            ).encode()
            hb_headers = self._signed_headers(
                method="POST",
                canonical_path=hb_path,
                raw_body=hb_body,
                event_id=f"pyhb-{uuid4()}",
            )
            res = await self._client.post(hb_path, content=hb_body, headers=hb_headers)
            return res.status_code not in (404, 409)

        try:
            if job_payload.external_execution_id and (
                self._direct_bridge is not None or self._client is not None
            ):
                hb_interval = min(
                    10.0,
                    max(0.05, float(self._settings.job_lease_ttl_seconds) / 3.0),
                )
                ai_output, lease_lost = await run_with_attempt_heartbeat(
                    interval_seconds=hb_interval,
                    renew_fn=_renew_attempt_lease,
                    work_fn=lambda: self._gemini.generate_meeting_minutes(bundle),
                )
                if lease_lost or ai_output is None:
                    return WorkflowDispatchResult(
                        accepted=True,
                        provider="python_fallback",
                        external_execution_id=exec_id,
                        message="Python fallback aborted after losing job lease.",
                    )
            else:
                ai_output = await self._gemini.generate_meeting_minutes(bundle)

            callback_payload = WorkflowCallbackRequest(
                job_id=job_payload.job_id,
                workflow_key=job_payload.workflow_key,
                workflow_version=job_payload.workflow_version,
                document_type=job_payload.document_type,
                event_type="completed",
                outcome_id=build_deterministic_outcome_id(
                    source_service="workflow",
                    job_id=job_payload.job_id,
                    attempt_number=attempt_num,
                    external_execution_id=exec_id,
                    event_type="completed",
                ),
                attempt_number=attempt_num,
                external_execution_id=exec_id,
                result=ai_output.draft,
                provider_metadata=ai_output.usage,
            )
        except GeminiProviderError as exc:
            callback_payload = _make_failure(
                error_code=exc.code,
                safe_error_message=exc.safe_message,
            )

        await self._send_callback(
            callback_endpoint=job_payload.callback_endpoint,
            payload=callback_payload,
        )
        return WorkflowDispatchResult(
            accepted=True,
            provider="python_fallback",
            external_execution_id=exec_id,
        )

    async def cancel(self, external_execution_id: str) -> bool:
        """Python fallback executes inline per dispatch; nothing persistent to cancel."""
        return bool(external_execution_id)

    async def health_check(self) -> OrchestratorHealth:
        """Python fallback orchestrator is available in-process."""
        return OrchestratorHealth(
            provider="python_fallback",
            status="ok",
            detail="In-process Python orchestrator ready.",
        )

