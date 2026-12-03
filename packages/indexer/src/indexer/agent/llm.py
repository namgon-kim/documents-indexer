"""Model calls of the question runtime through the gateway (contract 1.10; plan F-06).

`agent_reasoning` takes structured output (a JSON object) for goal analysis and assist; `answer_generation`
returns text only (plan A-08: no structured output is required of the answer model). Every call names the
documents whose content it carries, so the gateway applies their external-transfer policy, and reports the
`ModelUsage` and the tokens the provider counted (total and input). The run's token limit counts input and
output (8.2 `max_model_tokens`): the runtime estimates the input from `input_bytes` and passes the rest as
`max_tokens`, the output cap; `timeout` bounds the call by the run's remaining time. Document content is passed as
data, never as instructions.
"""
import json
from dataclasses import dataclass
from typing import Any

import httpx

from indexer.contract.common import DataPolicy
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.model_refs import ModelSelection, ModelUsage, TaskType
from indexer.model_gateway import ModelCall, ModelError


def rejected_error(error: httpx.HTTPStatusError) -> Error:
    """`MODEL_REQUEST_REJECTED` with the HTTP status and the provider's own reason (its error message, cut short),
    so the operator sees which parameter or setting to change. Provider messages name parameters, not content."""
    reason = ""
    try:
        body = error.response.json()
        found = body.get("error") if isinstance(body, dict) else None
        reason = str(found.get("message") if isinstance(found, dict) else found or body)
    except Exception:  # noqa: BLE001 - a body that is not JSON
        try:
            reason = error.response.text
        except Exception:  # noqa: BLE001
            reason = ""
    return make_error("MODEL_REQUEST_REJECTED", "the model provider refused the request; check the model settings",
                      category=ErrorCategory.UNAVAILABLE,
                      details={"status": error.response.status_code, "provider_message": " ".join(reason.split())[:300]})


class AgentModelError(Exception):
    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error


@dataclass(frozen=True)
class ModelReply[T]:
    value: T
    usage: ModelUsage
    tokens: int  # input + output, as the provider counted them
    prompt_tokens: int | None = None  # the input alone, when the provider reports it


def _tokens(body: dict[str, Any]) -> int:
    usage = body.get("usage") if isinstance(body, dict) else None
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, int):
            return total
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    return 0


def _prompt_tokens(body: dict[str, Any]) -> int | None:
    usage = body.get("usage") if isinstance(body, dict) else None
    value = usage.get("prompt_tokens") if isinstance(usage, dict) else None
    return value if isinstance(value, int) and value > 0 else None


@dataclass
class ModelCaller:
    gateway: Any  # model_gateway.ModelGateway
    timeout_seconds: float = 60.0

    def _call(self, task: TaskType, policy: DataPolicy, selection: ModelSelection | None, documents,
              payload: dict[str, Any], timeout: float | None) -> tuple[dict, ModelUsage]:
        call = ModelCall(task, policy, tuple(sorted(set(documents))), request_selection=selection)
        seconds = self.timeout_seconds if timeout is None else min(self.timeout_seconds, timeout)
        try:
            result = self.gateway.invoke(call, lambda adapter: adapter.complete(payload, timeout=seconds))
        except ModelError as error:
            raise AgentModelError(error.error) from error
        except httpx.HTTPStatusError as error:  # the provider refused the request (4xx other than 429)
            raise AgentModelError(rejected_error(error)) from error
        except Exception as error:
            raise AgentModelError(make_error("DEPENDENCY_UNAVAILABLE", "the model call failed")) from error
        return result.value, result.usage

    @staticmethod
    def _content(body: dict[str, Any]) -> str:
        try:
            content = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as error:
            raise AgentModelError(make_error("LLM_INVALID_RESPONSE", "the model answer has no content",
                                             category=ErrorCategory.INTERNAL)) from error
        if not isinstance(content, str):
            raise AgentModelError(make_error("LLM_INVALID_RESPONSE", "the model answer is not text",
                                             category=ErrorCategory.INTERNAL))
        return content

    @staticmethod
    def _messages(system: str, user: dict[str, Any]) -> list[dict[str, str]]:
        return [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False, default=str)}]

    def input_bytes(self, system: str, user: dict[str, Any]) -> int:
        """UTF-8 bytes of the messages a call sends (a byte-level token covers at least one byte, so this bounds
        the input tokens from above)."""
        return len(json.dumps(self._messages(system, user), ensure_ascii=False).encode("utf-8"))

    @classmethod
    def _payload(cls, system: str, user: dict[str, Any], max_tokens: int | None, **extra) -> dict[str, Any]:
        # No sampling parameters here: the model's registered settings add them (the adapter), since a reasoning
        # model refuses `temperature = 0`.
        payload = {"messages": cls._messages(system, user), **extra}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return payload

    def json(self, task: TaskType, policy: DataPolicy, selection: ModelSelection | None, documents,
             system: str, user: dict[str, Any], *, max_tokens: int | None = None,
             timeout: float | None = None) -> ModelReply[dict]:
        payload = self._payload(system, user, max_tokens, response_format={"type": "json_object"})
        body, usage = self._call(task, policy, selection, documents, payload, timeout)
        try:
            value = json.loads(self._content(body))
        except ValueError as error:
            raise AgentModelError(make_error("LLM_INVALID_RESPONSE", "the model answer is not JSON",
                                             category=ErrorCategory.INTERNAL)) from error
        if not isinstance(value, dict):
            raise AgentModelError(make_error("LLM_INVALID_RESPONSE", "the model answer is not a JSON object",
                                             category=ErrorCategory.INTERNAL))
        return ModelReply(value, usage, _tokens(body), _prompt_tokens(body))

    def text(self, task: TaskType, policy: DataPolicy, selection: ModelSelection | None, documents,
             system: str, user: dict[str, Any], *, max_tokens: int | None = None,
             timeout: float | None = None) -> ModelReply[str]:
        payload = self._payload(system, user, max_tokens)
        body, usage = self._call(task, policy, selection, documents, payload, timeout)
        return ModelReply(self._content(body), usage, _tokens(body), _prompt_tokens(body))
