"""The review models from the settings calls to the provider request (contract 1.10, 3.16): the endpoints the settings
screen uses, then a review the worker runs through the real gateway and adapters. Only the provider is a mock."""
import io
import json

import pytest
from indexer.config import Config
from PIL import Image, ImageDraw

from apps.api.main import create_app
from tests.support.api import Api, signed_in
from tests.support.contract_suite import implementations
from tests.support.ingestion import ADMIN, USER, pdf_bytes, registry_worlds
from tests.support.models import SECRET

memory, postgres = registry_worlds(lambda models: None)
world = implementations(memory=memory, postgres=postgres)


def _answer(body: dict) -> str:
    content = body["messages"][-1]["content"]
    text = content if isinstance(content, str) else next(part["text"] for part in content if part["type"] == "text")
    try:
        asked = json.loads(text)
    except ValueError:
        return "scanned text of the pictnre"  # the image reader's instruction: the words of the picture
    if "texts" in asked:
        return json.dumps({"suggestions": []})
    return json.dumps({"answers": [{"item_id": item["item_id"], "verdict": "undetermined"} for item in asked["items"]]})


@pytest.fixture
def api(world, tmp_path):
    def chat(request):
        return 200, {"choices": [{"message": {"content": _answer(json.loads(request.content))}}]}

    world.models.http.handlers["/chat/completions"] = chat
    world.models.http.handlers["/models"] = lambda request: (200, {"data": []})
    app = create_app(Config(tmp_path / "data", access_key="k" * 32, web_dir=tmp_path / "no-web"),
                     ingestion=world.ingestion, models=world.models.service)
    client, csrf = signed_in(app)
    yield Api(client, csrf)
    client.__exit__(None, None, None)


def _register(api, model_id, model_type, settings):
    model = {"provider_id": "hub", "model_type": model_type, "provider_model_name": model_id + "-name",
             "display_name": model_id, "settings": settings}
    saved = api.send("PUT", f"/v1/models/{model_id}", ADMIN, model=model)
    assert saved.status_code == 200, saved.text
    assert api.send("POST", f"/v1/models/{model_id}/validate", ADMIN).status_code == 200
    return saved.json()


def _sent(world):
    """The chat requests the provider received: (path, authorization, body)."""
    return [(str(request.url), request.headers.get("authorization"), json.loads(request.content))
            for request in world.models.http.requests if request.url.path.endswith("/chat/completions")]


def _png() -> bytes:
    image = Image.new("RGB", (400, 120), "white")
    ImageDraw.Draw(image).text((20, 50), "scanned text of the picture", fill="black")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def test_registered_settings_reach_the_provider_for_both_review_tasks(world, api):
    provider = {"provider_kind": "openai_compatible", "display_name": "hub", "base_url": "https://hub.example/v1",
                "data_location": "external", "enabled": True}
    assert api.send("PUT", "/v1/model-providers/hub", ADMIN, provider=provider, credential=SECRET).status_code == 200
    assert api.send("POST", "/v1/model-providers/hub/validate", ADMIN).status_code == 200
    text = _register(api, "writer", "llm", {"temperature": 0.2, "reasoning_effort": "low", "max_output_tokens": 900})
    image = _register(api, "seer", "vlm", {"temperature": 0.1})
    assert text["availability"]["state"] == image["availability"]["state"] == "ready"
    saved = api.send("PUT", "/v1/task-model-defaults", ADMIN, defaults=[
        {"task_type": "text_review", "model_id": "writer"}, {"task_type": "image_review", "model_id": "seer"},
        {"task_type": "ocr", "model_id": "seer"}])
    assert saved.status_code == 200, saved.text

    typed = world.upload(pdf_bytes("please recieve\nthis"), name="p.pdf").document_id
    scanned = world.upload(_png(), name="s.png").document_id
    world.run()
    before = len(_sent(world))
    for document_id, stages in ((typed, ["a", "b"]), (scanned, ["a"])):
        asked = api.send("POST", f"/v1/documents/{document_id}/refinement", USER, stages=stages)
        assert asked.status_code == 202, asked.text
        world.run()
        state = api.get(f"/v1/documents/{document_id}/refinement", USER).json()
        assert {stage["item_counts"]["failed"] for stage in state["stages"]} == {0}
    calls = _sent(world)[before:]
    for url, authorization, _ in calls:
        assert url == "https://hub.example/v1/chat/completions"
        assert authorization == f"Bearer {SECRET}"
    sent = {body["model"] for _, _, body in calls}
    assert sent == {"writer-name", "seer-name"}
    writer = next(body for _, _, body in calls if body["model"] == "writer-name")
    assert (writer["temperature"], writer["reasoning_effort"]) == (0.2, "low")
    assert next(body for _, _, body in calls if body["model"] == "seer-name")["temperature"] == 0.1
