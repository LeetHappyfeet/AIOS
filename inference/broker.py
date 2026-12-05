from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Mapping
from uuid import UUID

from aios_app.db import Database
from .providers import InferenceProvider, InferenceProviderStore
from .options import api_format, completion_options, reasoning_model
from .protocol import (
    StructuredInferenceResponse,
    StructuredResponseError,
    extract_json_object,
    extract_inference_payload,
    validate_structured_response,
)

logger = logging.getLogger(__name__)


class InferenceCompletionError(StructuredResponseError):
    """A reachable provider returned incomplete output, not a broken protocol."""

    def __init__(self, message: str, content: str, metadata: dict):
        super().__init__(message)
        self.content = content
        self.metadata = metadata


class CompletionText(str):
    """Keep compatibility with clients returning plain strings; retain diagnostics."""

    def __new__(cls, content: str, metadata: dict):
        result = super().__new__(cls, content)
        result.metadata = metadata
        return result


class InferenceUnavailable(RuntimeError):
    def __init__(self, message: str, *, invalid_response: bool = False):
        super().__init__(message)
        self.invalid_response = invalid_response


class InferenceProviderBusy(RuntimeError):
    pass


class InferenceProviderExecutionError(RuntimeError):
    """Remote endpoint/transport failure, unlike an AIOS database failure."""

    def __init__(self, message: str, *, status_code: int | None = None,
                 retry_after: float = 60.0):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = max(15.0,min(float(retry_after),300.0))


def provider_failure(exc: Exception, provider: InferenceProvider) -> InferenceProviderExecutionError:
    """Keep bounded provider diagnostics, excluding configured credentials."""
    message = str(exc)
    code = getattr(exc,"code",None)
    retry_after = 60.0
    if isinstance(exc,urllib.error.HTTPError):
        try:
            data = json.loads(exc.read(2048).decode("utf-8",errors="replace"))
            error = data.get("error",{}) if isinstance(data,dict) else {}
            if isinstance(error,dict):
                detail = {k:error[k] for k in ("type","code","message") if k in error}
                message += ": " + json.dumps(detail,ensure_ascii=True)
        except (ValueError,OSError):
            pass
        try:
            retry_after = float(exc.headers.get("Retry-After","60"))
        except (ValueError,TypeError,AttributeError):
            pass
    for secret in (provider.api_key_secret,os.getenv(provider.api_key_env or "")):
        if secret:
            message = message.replace(secret,"[redacted]")
    return InferenceProviderExecutionError(message[:1000],status_code=code,retry_after=retry_after)


class InferencePersistenceError(RuntimeError):
    """Host-owned SQL/admission failure; must not damage provider health."""


@dataclass(frozen=True)
class InferenceRequest:
    instance_id: UUID
    worker_class: str
    prompt: str
    task_id: UUID | None = None
    source_node_id: UUID | None = None
    context_state_version: int | None = None
    hud_profile_name: str | None = None
    allowed_actions: Mapping[str, Mapping[str, Any]] | None = None
    output_schema: Mapping[str, Any] | None = None
    temperature: float = 0.2
    max_tokens: int = 1200
    # Host-owned bounded choice protocol. When populated, the model returns one
    # opaque key (for example "A"), never JSON or action arguments.
    choice_keys: tuple[str, ...] | None = None
    max_provider_attempts: int | None = None


@dataclass(frozen=True)
class InferenceResult:
    request_id: UUID
    provider_id: UUID
    provider_key: str
    model: str
    response: StructuredInferenceResponse
    latency_ms: int
    completion_metadata: Mapping[str, Any] | None = None


class OpenAICompatibleClient:
    async def health(self, provider: InferenceProvider) -> None:
        await asyncio.to_thread(self._models, provider)

    async def complete(self, provider: InferenceProvider, request: InferenceRequest) -> str:
        return await asyncio.to_thread(self._complete, provider, request)

    def _headers(self, provider: InferenceProvider) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if provider.api_key_env:
            token = os.getenv(provider.api_key_env) or provider.api_key_secret
            if token:
                headers["Authorization"] = f"Bearer {token}"
        elif provider.api_key_secret:
            headers["Authorization"] = f"Bearer {provider.api_key_secret}"
        return headers

    def _models(self, provider: InferenceProvider) -> None:
        req = urllib.request.Request(
            provider.base_url + "/models", headers=self._headers(provider), method="GET"
        )
        with urllib.request.urlopen(req, timeout=min(provider.timeout_seconds, 10.0)) as response:
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(f"health returned HTTP {response.status}")

    def _complete(self, provider: InferenceProvider, request: InferenceRequest) -> str:
        if request.choice_keys:
            instruction = (
                "Return exactly one allowed choice key and nothing else. "
                "Do not return JSON, markdown, explanation, or punctuation. "
                "Allowed keys: " + ", ".join(request.choice_keys)
            )
        elif request.output_schema and request.allowed_actions == {}:
            instruction = (
                "Return exactly one small JSON object and no markdown. "
                "Follow the output shape stated by the user prompt. "
                "Do not add actions, commentary, or invented context."
            )
        else:
            instruction = (
                "Return exactly one JSON object. Do not use markdown. "
                "Shape: {\"expression\": string, \"actions\": "
                "[{\"type\": string, \"arguments\": object}]}. "
                "Only propose action types explicitly listed in the prompt."
            )
        body = {
            "model": provider.model,
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": request.prompt},
            ],
        }
        fields, token_parameter, budget, limit = completion_options(provider, request.max_tokens)
        body.update(fields)
        # Reasoning-only OpenAI models reject temperature. DeepSeek ignores it
        # in thinking mode; omitting it also avoids misleading diagnostics.
        if not (reasoning_model(provider.model) or
                (api_format(provider) == "deepseek" and provider.capabilities.get("thinking") is not False)):
            body["temperature"] = request.temperature
        # JSON mode is useful for semantic extraction, but must not be used for
        # bounded control choices. Choice syntax is owned and parsed by AIOS.
        if not request.choice_keys and provider.capabilities.get("json_mode", True):
            body["response_format"] = {"type": "json_object"}
        attempts = []
        deadline = time.monotonic() + provider.timeout_seconds
        for attempt in range(2):
            body[token_parameter] = budget
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise InferenceCompletionError("completion deadline exhausted after truncation", "",
                                               {"attempts": attempts})
            req = urllib.request.Request(
                provider.base_url + "/chat/completions",
                data=json.dumps(body).encode("utf-8"),
                headers=self._headers(provider), method="POST",
            )
            with urllib.request.urlopen(req, timeout=remaining) as response:
                payload = json.loads(response.read().decode("utf-8"))
            choices = payload.get("choices") or []
            if not choices:
                raise RuntimeError("provider returned no choices")
            choice = choices[0]
            message = choice.get("message") or {}
            content = message.get("content")
            finish_reason = choice.get("finish_reason")
            reasoning = message.get("reasoning_content")
            usage = payload.get("usage") or {}
            # Persist counts and finish reasons, never the private reasoning text.
            detail = usage.get("completion_tokens_details") or {}
            diagnostic = {"finish_reason": finish_reason, "token_parameter": token_parameter,
                          "completion_budget": budget,
                          "prompt_tokens": usage.get("prompt_tokens"),
                          "completion_tokens": usage.get("completion_tokens"),
                          "reasoning_tokens": detail.get("reasoning_tokens"),
                          "has_reasoning": bool(reasoning),
                          "content_chars": len(content) if isinstance(content, str) else 0}
            attempts.append(diagnostic)
            metadata = {"attempts": attempts}
            if finish_reason == "length":
                if (attempt == 0 and provider.capabilities.get("retry_truncated", True)
                        and budget < limit and time.monotonic() < deadline):
                    logger.info("Inference completion truncated model=%s budget=%s retry_budget=%s",
                                provider.model, budget, min(budget * 2, limit))
                    budget = min(budget * 2, limit)
                    continue
                raise InferenceCompletionError(
                    f"provider completion truncated (finish_reason=length, budget={budget}, "
                    f"attempts={len(attempts)}); increase the worker completion budget/limit",
                    content if isinstance(content, str) else "", metadata)
            if finish_reason in {"content_filter", "insufficient_system_resource", "aborted"}:
                raise InferenceCompletionError(
                    f"provider did not finish its answer (finish_reason={finish_reason!r})",
                    content if isinstance(content, str) else "", metadata)
            if not isinstance(content, str) or not content.strip():
                raise InferenceCompletionError(
                    f"provider returned no final content (finish_reason={finish_reason!r})",
                    content if isinstance(content, str) else "", metadata)
            return CompletionText(content, metadata)


class InferenceBroker:
    def __init__(self, db: Database, client: OpenAICompatibleClient | None = None):
        self.db = db
        self.providers = InferenceProviderStore(db)
        self.client = client or OpenAICompatibleClient()

    async def health_check(self, provider_id: UUID) -> bool:
        provider = await self.providers.get(provider_id)
        if not provider:
            raise LookupError(f"Unknown inference provider {provider_id}")
        started = time.monotonic()
        try:
            await self.client.health(provider)
        except Exception as exc:
            await self.providers.record_health(provider_id, ok=False, error=str(exc)[:1000])
            return False
        await self.providers.record_health(
            provider_id, ok=True, latency_ms=int((time.monotonic() - started) * 1000)
        )
        return True

    async def infer(self, request: InferenceRequest) -> InferenceResult:
        providers = await self.providers.routable(request.worker_class)
        if not providers:
            raise InferenceUnavailable(
                f"No donated inference provider available for '{request.worker_class}'"
            )
        last_error: Exception | None = None
        invalid_response = False
        for provider in providers[:request.max_provider_attempts]:
            try:
                return await self._attempt(provider, request)
            except StructuredResponseError as exc:
                invalid_response = True
                last_error = exc
                continue
            except InferenceProviderBusy as exc:
                last_error = exc
                continue
            except InferenceProviderExecutionError as exc:
                last_error = exc
                if exc.status_code == 429:
                    await self.providers.record_rate_limit(provider.provider_id,
                        delay_seconds=exc.retry_after,error=str(exc))
                else:
                    await self.providers.record_health(
                        provider.provider_id, ok=False, error=str(exc)[:1000]
                    )
            except Exception:
                # SQL, schema and host-side programming faults are not evidence
                # of an unhealthy donated inference provider. Preserve traceback.
                raise
        raise InferenceUnavailable(
            f"All inference providers failed for '{request.worker_class}': {last_error}",
            invalid_response=invalid_response,
        ) from last_error

    async def _attempt(
        self, provider: InferenceProvider, request: InferenceRequest
    ) -> InferenceResult:
        prompt_hash = hashlib.sha256(request.prompt.encode("utf-8")).hexdigest()
        try:
            row = await self.db.execute_returning_row(
                """
            WITH provider_lock AS (
                SELECT pg_advisory_xact_lock(hashtext(($3::uuid)::text))
            )
            INSERT INTO aios.inference_request (
                instance_id, task_id, source_node_id, provider_id, worker_class, model,
                context_state_version, hud_profile_name, prompt_hash,
                allowed_actions, output_schema, status, attempts, started_at
            )
            SELECT $1,$2,$11::uuid,$3::uuid,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,'running',1,now()
            FROM provider_lock
            WHERE (
                SELECT count(*) FROM aios.inference_request r
                WHERE r.provider_id=$3::uuid AND r.status='running'
                  AND (r.lease_expires_at IS NULL OR r.lease_expires_at > now())
            ) < (
                SELECT max_concurrency FROM aios.inference_provider WHERE provider_id=$3::uuid
            )
              AND ($11::uuid IS NULL OR NOT EXISTS (
                  SELECT 1 FROM aios.inference_request previous
                  WHERE previous.instance_id=$1 AND previous.worker_class=$4
                    AND previous.source_node_id=$11::uuid AND previous.status='running'
                    AND (previous.lease_expires_at IS NULL OR previous.lease_expires_at > now())
              ))
            RETURNING request_id
            """,
                request.instance_id, request.task_id, provider.provider_id,
                request.worker_class, provider.model, request.context_state_version,
                request.hud_profile_name, prompt_hash,
                json.dumps(dict(request.allowed_actions or {})),
                json.dumps(dict(request.output_schema)) if request.output_schema else None,
                request.source_node_id,
            )
        except Exception as exc:
            raise InferencePersistenceError(
                "AIOS could not persist the inference request (check schema migration and source/task identity)"
            ) from exc
        if not row:
            raise InferenceProviderBusy(f"Provider '{provider.provider_key}' reached concurrency limit")
        request_id = row["request_id"]
        started = time.monotonic()
        lease_seconds = max(60, int(provider.timeout_seconds) + 60)
        await self.db.execute(
            """UPDATE aios.inference_request SET leased_at=now(),
                 lease_expires_at=now() + ($2 * interval '1 second'),
                 last_progress_at=now() WHERE request_id=$1""",
            request_id, lease_seconds,
        )
        stop_lease = asyncio.Event()
        async def renew_lease() -> None:
            while not stop_lease.is_set():
                try:
                    await asyncio.wait_for(stop_lease.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    await self.db.execute(
                        """UPDATE aios.inference_request SET last_progress_at=now(),
                             lease_expires_at=now() + ($2 * interval '1 second'), updated_at=now()
                           WHERE request_id=$1 AND status='running'""",
                        request_id, lease_seconds,
                    )
        lease_task = asyncio.create_task(renew_lease())
        try:
            try:
                text = await self.client.complete(provider, request)
            except InferenceCompletionError as exc:
                text = CompletionText(exc.content, exc.metadata)
                raise
            except Exception as exc:
                raise provider_failure(exc,provider) from exc
            if request.choice_keys:
                raw_choice = text.strip()
                # The control protocol remains host-owned. Accept either the
                # preferred bare opaque token or the legacy minimal
                # {"choice":"A"} envelope, but never actions/arguments/prose.
                choice = raw_choice
                if raw_choice.startswith("{") and raw_choice.endswith("}"):
                    try:
                        envelope = json.loads(raw_choice)
                    except json.JSONDecodeError:
                        envelope = None
                    if (
                        isinstance(envelope, dict)
                        and set(envelope) == {"choice"}
                        and isinstance(envelope.get("choice"), str)
                    ):
                        choice = envelope["choice"].strip()
                if choice not in request.choice_keys:
                    raise StructuredResponseError(
                        f"response is not one allowed choice key: {raw_choice!r}"
                    )
                payload = {"choice": choice}
                structured = StructuredInferenceResponse(
                    expression="", actions=(), raw=payload
                )
            else:
                if (request.output_schema or {}).get("x-aios-envelope") == "cognition-units-v1" and request.allowed_actions != {}:
                    raise StructuredResponseError("cognition envelope requires no-action request")
                payload, envelope_kind = extract_inference_payload(
                    text, output_schema=request.output_schema,
                )
                structured = validate_structured_response(
                    payload, allowed_actions=request.allowed_actions
                )
                if (request.output_schema or {}).get("x-aios-envelope") == "cognition-units-v1":
                    structured = StructuredInferenceResponse(
                        expression=structured.expression, actions=structured.actions,
                        raw={**structured.raw, "_aios_response_envelope": envelope_kind},
                    )
            latency_ms = int((time.monotonic() - started) * 1000)
            await self.db.execute(
                """
                UPDATE aios.inference_request SET
                    status='succeeded', response_text=$2, response_json=$3::jsonb,
                    latency_ms=$4, completed_at=now(), updated_at=now()
                WHERE request_id=$1
                """,
                request_id, text, json.dumps({**structured.raw,
                    **({"_aios_completion": text.metadata} if isinstance(text, CompletionText) else {})}), latency_ms,
            )
            await self.providers.record_health(provider.provider_id, ok=True)
            return InferenceResult(
                request_id, provider.provider_id, provider.provider_key,
                provider.model, structured, latency_ms, getattr(text, "metadata", None)
            )
        except StructuredResponseError as exc:
            if not isinstance(exc, InferenceCompletionError):
                await self.providers.record_protocol_failure(provider.provider_id, str(exc))
            await self.db.execute(
                """
                UPDATE aios.inference_request SET status='invalid',
                    response_text=$2, validation_error=$3, latency_ms=$4, response_json=$5::jsonb,
                    completed_at=now(), updated_at=now()
                WHERE request_id=$1
                """,
                request_id, text if 'text' in locals() else None, str(exc)[:2000],
                int((time.monotonic() - started) * 1000),
                json.dumps({"_aios_completion": text.metadata}) if isinstance(locals().get("text"), CompletionText) else None,
            )
            raise
        except Exception as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            await self.db.execute(
                """
                UPDATE aios.inference_request SET status='failed',
                    response_text=$2, error=$3, latency_ms=$4,
                    completed_at=now(), updated_at=now()
                WHERE request_id=$1
                """,
                request_id, text if 'text' in locals() else None,
                str(exc)[:2000], latency_ms,
            )
            raise
        finally:
            stop_lease.set()
            await asyncio.gather(lease_task, return_exceptions=True)
