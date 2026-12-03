"""OpenAI-compatible LLM parameters from the registered model's settings (`reasoning_effort`, `temperature`,
`max_output_tokens`), the output cap a provider states when it refuses `max_tokens`, and the rejection error the
question runtime reports instead of a generic provider failure."""
import json

import httpx
import pytest
from indexer.agent.llm import rejected_error
from indexer.model_gateway.adapters import catalog
from indexer.model_gateway.adapters.catalog import SPECS, OpenAICompatibleLLM

REFUSED_TEMPERATURE = {"error": {"message": "litellm.UnsupportedParamsError: m doesn't support temperature=0 while "
                                            "reasoning is active.", "type": "invalid_request_error", "code": "400"}}
REFUSED_MAX_TOKENS = {"error": {"message": "max_tokens is too large: 199000. This model supports at most 128000 "
                                           "completion tokens, whereas you provided 199000.", "param": "max_tokens"}}


def llm(handler, settings=None, name="m"):
    sent: list[dict] = []

    def record(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        return handler(body)

    client = httpx.Client(transport=httpx.MockTransport(record))
    return OpenAICompatibleLLM(client, "http://llm.test/v1", None, name, settings), sent


def ok(_body):
    return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})


@pytest.fixture(autouse=True)
def fresh_caps():
    catalog._OUTPUT_CAPS.clear()
    yield
    catalog._OUTPUT_CAPS.clear()


def test_sampling_and_reasoning_parameters_are_sent_only_when_the_model_sets_them():
    plain, sent = llm(ok)
    plain.complete({"messages": [], "max_tokens": 500}, timeout=5)
    assert "temperature" not in sent[0] and "reasoning_effort" not in sent[0] and sent[0]["model"] == "m"
    tuned, sent = llm(ok, {"reasoning_effort": "low", "temperature": 1, "max_output_tokens": 300})
    tuned.complete({"messages": [], "max_tokens": 500}, timeout=5)
    assert (sent[0]["reasoning_effort"], sent[0]["temperature"], sent[0]["max_tokens"]) == ("low", 1, 300)


def test_a_stated_output_cap_is_applied_once_and_remembered():
    def provider(body):
        if body["max_tokens"] > 128000:
            return httpx.Response(400, json=REFUSED_MAX_TOKENS)
        return ok(body)

    model, sent = llm(provider)
    model.complete({"messages": [], "max_tokens": 199000}, timeout=5)
    assert [body["max_tokens"] for body in sent] == [199000, 128000]
    model.complete({"messages": [], "max_tokens": 199000}, timeout=5)  # the cap is sent at once now
    assert [body["max_tokens"] for body in sent] == [199000, 128000, 128000]


def test_other_refusals_are_raised_and_reported_with_the_providers_reason():
    model, sent = llm(lambda _body: httpx.Response(400, json=REFUSED_TEMPERATURE), {"temperature": 0})
    with pytest.raises(httpx.HTTPStatusError) as caught:
        model.complete({"messages": [], "max_tokens": 100}, timeout=5)
    assert len(sent) == 1  # never sent again with other parameters behind the operator's back
    error = rejected_error(caught.value)
    assert error.code == "MODEL_REQUEST_REJECTED" and error.details["status"] == 400
    assert "temperature=0" in error.details["provider_message"]


def test_the_llm_settings_are_declared_for_registration():
    declared = SPECS["openai_compatible"].settings[catalog.ModelType.LLM]
    assert {"reasoning_effort", "temperature", "max_output_tokens", "context_tokens"} <= set(declared)
    assert declared["temperature"].accepts(0) and declared["temperature"].accepts(0.2)
    assert not declared["temperature"].accepts(True) and not declared["max_output_tokens"].accepts(1.5)
