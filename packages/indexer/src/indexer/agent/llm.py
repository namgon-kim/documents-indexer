"""Model calls of the question runtime through the gateway (contract 1.10; plan F-06).

`agent_reasoning` takes structured output (a JSON object) for goal analysis and assist; `answer_generation`
returns text only (plan A-08: no structured output is required of the answer model). Every call names the
documents whose content it carries, so the gateway applies their external-transfer policy, and reports the
`ModelUsage` and the tokens the provider counted. `max_tokens` bounds the generation by the run's remaining model
tokens (8.2 `max_model_tokens`, enforced at this boundary by the runtime). Document content is passed as data,
never as instructions.
"""
import json
from dataclasses import dataclass
from typing import Any

from indexer.contract.common import DataPolicy
from indexer.contract.errors import Error, ErrorCategory, make_error
from indexer.contract.model_refs import ModelSelection, ModelUsage, TaskType
from indexer.model_gateway import ModelCall, ModelError


class AgentModelError(Exception):
    def __init__(self, error: Error):
        super().__init__(f"{error.code}: {error.message}")
        self.error = error


@dataclass(frozen=True)
class ModelReply[T]:
    value: T
    usage: ModelUsage
    tokens: int


def _tokens(body: dict[str, Any]) -> int:
    usage = body.get("usage") if isinstance(body, dict) else None
    if isinstance(usage, dict):
        total = usage.get("total_tokens")
        if isinstance(total, int):
            return total
        return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    return 0


@dataclass
class ModelCaller:
    gateway: Any  # model_gateway.ModelGateway
    timeout_seconds: float = 60.0

    def _call(self, task: TaskType, policy: DataPolicy, selection: ModelSelection | None, documents,
              payload: dict[str, Any]) -> tuple[dict, ModelUsage]:
        call = ModelCall(task, policy, tuple(sorted(set(documents))), request_selection=selection)
        try:
            result = self.gateway.invoke(call, lambda adapter: adapter.complete(payload, timeout=self.timeout_seconds))
        except ModelError as error:
            raise AgentModelError(error.error) from error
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
    def _payload(system: str, user: dict[str, Any], max_tokens: int | None, **extra) -> dict[str, Any]:
        payload = {"messages": [{"role": "system", "content": system},
                                {"role": "user", "content": json.dumps(user, ensure_ascii=False, default=str)}],
                   "temperature": 0, **extra}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        return payload

    def json(self, task: TaskType, policy: DataPolicy, selection: ModelSelection | None, documents,
             system: str, user: dict[str, Any], *, max_tokens: int | None = None) -> ModelReply[dict]:
        payload = self._payload(system, user, max_tokens, response_format={"type": "json_object"})
        body, usage = self._call(task, policy, selection, documents, payload)
        try:
            value = json.loads(self._content(body))
        except ValueError as error:
            raise AgentModelError(make_error("LLM_INVALID_RESPONSE", "the model answer is not JSON",
                                             category=ErrorCategory.INTERNAL)) from error
        if not isinstance(value, dict):
            raise AgentModelError(make_error("LLM_INVALID_RESPONSE", "the model answer is not a JSON object",
                                             category=ErrorCategory.INTERNAL))
        return ModelReply(value, usage, _tokens(body))

    def text(self, task: TaskType, policy: DataPolicy, selection: ModelSelection | None, documents,
             system: str, user: dict[str, Any], *, max_tokens: int | None = None) -> ModelReply[str]:
        payload = self._payload(system, user, max_tokens)
        body, usage = self._call(task, policy, selection, documents, payload)
        return ModelReply(self._content(body), usage, _tokens(body))
