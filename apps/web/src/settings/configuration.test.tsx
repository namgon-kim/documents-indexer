import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import {
  supportedPurposeNames, apiNameOf, categories, statusLabel, categoriesOf, categoryOf, compatible, endpoint, fieldsFor, filterModels, idValid, modelEditEndpoint,
  moveFallback, pageOcrProblem, parseSettings, serviceEditEndpoint, servicesFor, usage, withModel, withProvider, statusTone,
} from "./configuration";
import type { Configuration, TaskSpec, TypeSpec } from "./configuration";
import type { ModelProvider, RegisteredModel } from "../api";

const embedding: TypeSpec = {
  model_type: "embedding", capabilities: ["document_embedding", "query_embedding"],
  settings: [
    { key: "document_model", types: ["str"], required: true },
    { key: "query_model", types: ["str"], required: true },
    { key: "dimension_count", types: ["int"], required: true },
    { key: "batch_size", types: ["int"], required: false },
  ],
};
const task: TaskSpec = { task_type: "embedding", active: true, model_types: ["embedding"],
  capabilities: embedding.capabilities, fallback_supported: false };
const model: RegisteredModel = { model_id: "e1", provider_id: "local", model_version: 1, settings_hash: "hash", model_type: "embedding",
  provider_model_name: "encoder", display_name: "Embedding A", settings: {}, enabled: true,
  capabilities: embedding.capabilities, availability: { state: "ready", checked_at: null } };
const data: Configuration = { adapters: [], providers: [], models: [model], tasks: [task],
  defaults: [{ task_type: "embedding", model_id: "e1", fallback_model_ids: [], updated_at: "2026-12-02T00:00:00Z" }] };

test("adapter settings are typed and required settings cannot be omitted", () => {
  const fields = { document_model: "doc", query_model: "query", dimension_count: "768" };
  assert.deepEqual(parseSettings(embedding, fields), { ...fields, dimension_count: 768 });
  assert.deepEqual(parseSettings(embedding, { ...fields, batch_size: "24" }), {
    ...fields, dimension_count: 768, batch_size: 24,
  });
  assert.throws(() => parseSettings(embedding, { ...fields, dimension_count: "0" }));
  assert.throws(() => parseSettings(embedding, { ...fields, dimension_count: "1.5" }));
  assert.throws(() => parseSettings(embedding, { ...fields, document_model: "" }));
});

test("model requirements and reverse references preserve the stored identity", () => {
  assert.equal(compatible(model, task), true);
  assert.equal(compatible({ ...model, capabilities: ["document_embedding"] }, task), false);
  assert.deepEqual(usage(data, ["e1"]).map(item => [item.task, item.page, item.primary]), [
    ["embedding", "embedding", true],
  ]);
  assert.equal(idValid("example:model-1"), true);
  assert.equal(idValid("bad/id"), false);
  assert.equal(endpoint("/v1/models", "example:model-1", true), "/v1/models/example%3Amodel-1?create_only=true");
  assert.equal(modelEditEndpoint("e1", 2, false), "/v1/models/e1?expected_model_version=2&expected_enabled=false");
  assert.equal(serviceEditEndpoint("local", "2026-12-02T00:00:00Z"), "/v1/model-providers/local?expected_updated_at=2026-12-02T00%3A00%3A00Z");
});

test("fallback priority changes do not mutate the saved list", () => {
  const values = ["a", "b", "c"];
  assert.deepEqual(moveFallback(values, 1, -1), ["b", "a", "c"]);
  assert.deepEqual(moveFallback(values, 1, 1), ["a", "c", "b"]);
  assert.deepEqual(moveFallback(values, 0, -1), values);
  assert.deepEqual(values, ["a", "b", "c"]);
});

test("the embedding screen displays the default but not fallback controls or reserved tasks", async () => {
  // api.ts uses the browser base URL at module initialization; no network or DOM interaction occurs in SSR.
  Object.assign(globalThis, { document: { baseURI: "https://test.example/" }, location: { pathname: "/" } });
  const { FunctionSettings } = await import("./FunctionSettings");
  const markup = renderToStaticMarkup(<FunctionSettings data={{ ...data, tasks: [task,
    { ...task, task_type: "query_rewrite", active: false }] }} session={{ csrf: "test" }} busy={false}
    page="embedding" refresh={0} perform={async () => true} patch={() => {}} navigate={() => {}} openModel={() => {}} onError={() => {}}/>);
  assert.match(markup, /Embedding A/);
  assert.match(markup, /기본 모델/);
  assert.doesNotMatch(markup, /대체 모델 추가|질의 재작성/);
});


const llm: TypeSpec = { model_type: "llm", capabilities: ["text_generation", "structured_output"],
  settings: [{ key: "context_tokens", types: ["int"], required: false }] };
const parser: TypeSpec = { model_type: "document_parser", capabilities: ["layout_analysis"], settings: [
  { key: "mode", types: ["str"], required: false },
] };
const ocrApi: TypeSpec = { model_type: "ocr", capabilities: ["text_recognition"], settings: [{ key: "sync_timeout", types: ["int"], required: false }] };
const reranker: TypeSpec = { model_type: "reranker", capabilities: ["reranking"], settings: [] };
const service = (id: string, kind: string): ModelProvider => ({ provider_id: id, provider_kind: kind, display_name: id,
  enabled: true, base_url: "https://test.example/v1", data_location: "external", credential_ref: null,
  connection_version: 1, updated_at: "2026-12-02T00:00:00Z" });
const modelA = { ...model, provider_id: "OpenAI-local", display_name: "Existing Embedding A" };
const modelB = { ...model, model_id: "llm1", provider_id: "OpenAI-other", model_type: "llm",
  capabilities: llm.capabilities, display_name: "Existing LLM B" };
const fixture: Configuration = { ...data,
  adapters: [
    { provider_kind: "openai_compatible", requires_credential: false, validation_kind: "connection", model_types: [llm, embedding] },
    { provider_kind: "upstage", requires_credential: true, validation_kind: "configuration", model_types: [parser] },
    { provider_kind: "paddle_vl", requires_credential: false, validation_kind: "configuration", model_types: [parser] },
    { provider_kind: "cohere", requires_credential: true, validation_kind: "configuration", model_types: [reranker] },
  ],
  providers: [service("OpenAI-local", "openai_compatible"), service("OpenAI-other", "openai_compatible"),
    service("Upstage-doc", "upstage"), service("Paddle-doc", "paddle_vl"), service("Cohere-rank", "cohere")],
  models: [modelA, modelB],
  tasks: [task, { task_type: "agent_reasoning", active: true, model_types: ["llm"], capabilities: llm.capabilities, fallback_supported: true },
    { task_type: "answer_generation", active: true, model_types: ["llm"], capabilities: ["text_generation"], fallback_supported: true },
    { task_type: "query_rewrite", active: false, model_types: ["llm"], capabilities: ["text_generation"], fallback_supported: true }],
};
const allFilters = { providerId: "", state: "" };
const category = (key: string) => categories(fixture).find(item => item.key === key)!;

test("categories follow the adapter declarations, one per document parser adapter", () => {
  assert.deepEqual(categories(fixture).map(item => item.key),
    ["llm", "embedding", "document_parser:upstage", "document_parser:paddle_vl", "reranker"]);
  assert.deepEqual(servicesFor(fixture, category("embedding")).map(item => item.provider_id), ["OpenAI-local", "OpenAI-other"]);
  assert.deepEqual(servicesFor(fixture, category("document_parser:upstage")).map(item => item.provider_id), ["Upstage-doc"]);
  assert.deepEqual(servicesFor(fixture, category("document_parser:paddle_vl")).map(item => item.provider_id), ["Paddle-doc"]);
  assert.deepEqual(servicesFor(fixture, category("reranker")).map(item => item.provider_id), ["Cohere-rank"]);
  assert.deepEqual(categoriesOf(fixture, fixture.providers[0]).map(item => item.key), ["llm", "embedding"]);
  assert.deepEqual(categoriesOf(fixture, fixture.providers[2]).map(item => item.key), ["document_parser:upstage"]);
  assert.equal(categoryOf(fixture, { model_type: "document_parser", provider_id: "Paddle-doc" }), "document_parser:paddle_vl");
  assert.deepEqual(fieldsFor(parser, "paddle_vl").map(item => item.key), []);
  assert.deepEqual(fieldsFor(parser, "upstage").map(item => item.key), ["mode"]);
  assert.deepEqual(supportedPurposeNames(fixture, modelB), ["Agent 추론 모델", "답변 생성 모델"]);
});

test("only an API that can be reached without data counts as verified; checks live on models", () => {
  const checked = { state: "ready" as const, checked_at: "2026-12-02T00:00:00Z" };
  assert.equal(statusLabel(fixture, { ...modelA, availability: checked }), "연결 확인됨");
  assert.equal(statusLabel(fixture, { ...modelA, provider_id: "Upstage-doc", model_type: "document_parser", availability: checked }), "설정 확인됨");
  assert.equal(statusLabel(fixture, modelA), "미검증");
});

test("a connection saved without a full read afterwards marks its models unconfirmed, not their old state (R03-1)", () => {
  const checked = { ...fixture, models: fixture.models.map(item => ({ ...item, availability: { state: "ready" as const, checked_at: "2026-12-02T00:00:00Z" } })) };
  const provider = checked.providers.find(item => item.provider_id === "OpenAI-local")!;
  const shown = withProvider(checked, { ...provider, enabled: false });
  assert.equal(shown.providers.find(item => item.provider_id === "OpenAI-local")!.enabled, false);
  const [affected, other] = [shown.models.find(item => item.provider_id === "OpenAI-local")!, shown.models.find(item => item.provider_id !== "OpenAI-local")!];
  assert.equal(statusLabel(shown, affected), "최신 상태 미확인");
  assert.equal(statusTone(shown, affected), "partial");
  assert.notEqual(statusLabel(shown, other), "최신 상태 미확인");
  // The state filter does not place them by their old state.
  assert.deepEqual(filterModels(shown.models, { providerId: "", state: "ready" }, shown).map(item => item.model_id), [other.model_id]);
  assert.deepEqual(filterModels(shown.models, { providerId: "", state: "unconfirmed" }, shown).map(item => item.model_id), [affected.model_id]);
  // A new connection is added; marking twice keeps one entry.
  const added = withProvider(withProvider(shown, { ...provider, provider_id: "new" }), { ...provider, provider_id: "new" });
  assert.deepEqual(added.unconfirmed, ["OpenAI-local", "new"]);
  assert.equal(added.providers.length, checked.providers.length + 1);
  // A full read is the server's configuration, which never carries the mark.
  assert.equal(statusLabel(checked, affected), "연결 확인됨");
});

test("a saved model is added to the shown list at once, and filters are only the ones set", () => {
  const added = { ...modelA, model_id: "e2", display_name: "New Embedding C" };
  const shown = withModel(fixture, added);
  assert.deepEqual(shown.models.map(item => item.model_id), ["e1", "llm1", "e2"]);
  assert.deepEqual(withModel(shown, { ...added, display_name: "Renamed" }).models.map(item => item.display_name),
    ["Existing Embedding A", "Existing LLM B", "Renamed"]);
  assert.deepEqual(filterModels(shown.models, allFilters).map(item => item.model_id), ["e1", "llm1", "e2"]);
  assert.deepEqual(filterModels(shown.models, { ...allFilters, providerId: "OpenAI-local" }).map(item => item.model_id), ["e1", "e2"]);
});

test("one dialog per category, the same from the model list and from a service", async () => {
  Object.assign(globalThis, { document: { baseURI: "https://test.example/" }, location: { pathname: "/" } });
  const { ModelEditor } = await import("./ModelEditor");
  const { ModelServices, ModelList } = await import("./ModelManagement");
  const props = { data: fixture, session: { csrf: "test" }, busy: false,
    perform: async () => true, patch: () => {}, navigate: () => {}, openModel: () => {} };
  const dialog = { ...props, saving: false, onClose: () => {}, onSaved: () => {} };
  const render = (request: object) => renderToStaticMarkup(<ModelEditor {...dialog} request={request}/>);
  // No purpose choice: the category is fixed and only its services are offered.
  const embeddingFromList = render({ category: "embedding" });
  const embeddingFromService = render({ category: "embedding", providerId: "OpenAI-local" });
  for (const markup of [embeddingFromList, embeddingFromService]) {
    assert.match(markup, /임베딩 모델 추가/);
    assert.doesNotMatch(markup, /모델 용도|Upstage-doc|Paddle-doc|Cohere-rank/);
    assert.doesNotMatch(markup, /문서 인코더/);
    // One API model name for documents and queries; a different query model only under the advanced settings.
    assert.ok(markup.indexOf("API 모델 이름") < markup.indexOf("고급 설정"));
    assert.ok(markup.indexOf("질의용 모델 이름") > markup.indexOf("고급 설정"));
  }
  assert.equal(embeddingFromList.replace(/ selected=""/g, ""), embeddingFromService.replace(/ selected=""/g, ""));
  const upstage = render({ category: "document_parser:upstage" });
  assert.match(upstage, /Upstage Document Parse 추가/);
  assert.match(upstage, /처리 모드/);
  assert.doesNotMatch(upstage, /Paddle-doc|OpenAI-local/);
  const paddle = render({ category: "document_parser:paddle_vl" });
  assert.match(paddle, /PaddleOCR-VL 추가/);
  assert.doesNotMatch(paddle, /처리 모드|Upstage-doc/);
  // Only what identifies the model is asked up front; optional ones are advanced.
  const llmDialog = render({ category: "llm" });
  assert.ok(llmDialog.indexOf("컨텍스트 토큰 수") > llmDialog.indexOf("고급 설정"));
  assert.ok(llmDialog.indexOf("API 모델 이름") < llmDialog.indexOf("고급 설정"));
  assert.ok(llmDialog.indexOf("모델 ID") > llmDialog.indexOf("고급 설정"));
  assert.ok(embeddingFromList.indexOf("배치 크기") > embeddingFromList.indexOf("고급 설정"));
  assert.ok(embeddingFromList.indexOf("벡터 차원 수") < embeddingFromList.indexOf("고급 설정"));
  assert.ok(upstage.indexOf("처리 모드") > upstage.indexOf("고급 설정"));
  // An existing model whose query model equals its document model shows no separate query model.
  const stored = { ...modelA, provider_id: "OpenAI-local", settings: { document_model: "m", query_model: "m", dimension_count: 8 } };
  const editSame = renderToStaticMarkup(<ModelEditor {...dialog} data={{ ...fixture, models: [stored] }} request={{ model: stored }}/>);
  assert.doesNotMatch(editSame, /<details class="advanced" open/);
  const pair = { ...stored, settings: { ...stored.settings, query_model: "q" } };
  const editPair = renderToStaticMarkup(<ModelEditor {...dialog} data={{ ...fixture, models: [pair] }} request={{ model: pair }}/>);
  assert.match(editPair, /<details class="advanced" open/);
  assert.match(editPair, /value="q"/);
  const { suggestedId, modelBody } = await import("./ModelEditor");
  // R01: an embedding model whose stored name differs from its document encoder keeps that name (and so its
  // settings hash) when only the display name changes. R04: a stored setting the dialog does not show is kept.
  const solar = { ...modelA, provider_model_name: "solar-embedding",
    settings: { document_model: "solar-embedding-passage", query_model: "solar-embedding-query", dimension_count: 4096 } };
  const visible = embedding.settings.filter(field => field.key !== "batch_size");
  assert.deepEqual(modelBody({ spec: embedding, fields: visible, embedding: true, original: solar, apiName: "solar-embedding-passage",
    values: { document_model: "solar-embedding-passage", query_model: "solar-embedding-query", dimension_count: "4096" } }),
  { provider_model_name: "solar-embedding", settings: solar.settings });
  // The list shows the name a model is called with, not a stale stored name.
  assert.equal(apiNameOf(solar), "solar-embedding-passage");
  assert.equal(apiNameOf(modelB), modelB.provider_model_name);
  const paddleModel = { ...modelA, model_type: "document_parser", provider_model_name: "vl", settings: { mode: "standard", sync_timeout: 60 } };
  assert.deepEqual(modelBody({ spec: parser, fields: [], embedding: false, original: paddleModel, apiName: "vl", values: {} }),
    { provider_model_name: "vl", settings: { mode: "standard", sync_timeout: 60 } });
  // A new embedding model stores one name for both encoders.
  assert.deepEqual(modelBody({ spec: embedding, fields: embedding.settings, embedding: true, apiName: "e5",
    values: { document_model: "e5", dimension_count: "8" } }),
  { provider_model_name: "e5", settings: { document_model: "e5", query_model: "e5", dimension_count: 8 } });
  // R02: a saved model left out by the filters is shown on its own, with the filters kept.
  const hiddenList = renderToStaticMarkup(<ModelList {...props} initialService="OpenAI-other" saved="e1"/>);
  assert.match(hiddenList, /방금 저장한 <strong>Existing Embedding A<\/strong>/);
  assert.match(hiddenList, /<option value="OpenAI-other" selected="">/);
  assert.doesNotMatch(renderToStaticMarkup(<ModelList {...props} saved="e1"/>), /방금 저장한/);
  const { suggestedConnectionId } = await import("./ModelManagement");
  assert.equal(suggestedConnectionId("AI Hub OpenAI", "https://aihub.example.net/v1", []), "ai-hub-openai");
  assert.equal(suggestedConnectionId("사내 AI 허브", "https://aihub.example.net/v1", []), "aihub-example-net");
  assert.equal(suggestedConnectionId("사내 허브", "https://aihub.example.net/v1", ["aihub-example-net"]), "aihub-example-net-2");
  assert.equal(suggestedConnectionId("", "", []), "connection");
  assert.equal(suggestedId(" gpt-4o mini/2024 "), "gpt-4o-mini-2024");
  const none = renderToStaticMarkup(<ModelEditor {...dialog} data={{ ...fixture, providers: [] }} request={{ category: "reranker" }}/>);
  assert.match(none, /지원하는 API 연결이 없습니다/);
  const list = renderToStaticMarkup(<ModelList {...props} initialModel="e1"/>);
  for (const text of ["Existing Embedding A", "Existing LLM B", "언어 모델 \\(LLM\\) 추가", "임베딩 모델 추가",
    "Upstage Document Parse 추가", "PaddleOCR-VL 추가", "재순위 모델 추가"]) assert.match(list, new RegExp(text));
  assert.doesNotMatch(list, /모델 용도/);
  const services = renderToStaticMarkup(<ModelServices {...props} initialService="OpenAI-local"/>);
  assert.match(services, /Existing Embedding A/);
  assert.match(services, /언어 모델 \(LLM\)/);
  assert.doesNotMatch(services.slice(services.indexOf("OpenAI-local"), services.indexOf("OpenAI-other")), /재순위 모델|Upstage Document Parse/);
  // One list of connections with one add button; each row names its API type.
  assert.equal(services.split("+ 연결 추가").length - 1, 1);
  assert.doesNotMatch(services, /category-head|임베딩 API<|문서 분석 API</);
  for (const provider of fixture.providers) assert.ok(services.includes(provider.display_name));
  assert.match(services, /<small>Cohere · /);
  assert.match(services, /등록 모델 없음/);
  assert.doesNotMatch(services, /연결 확인|모델 서비스|서비스 식별자/);
  assert.match(services, /API 연결/);
  assert.match(services, /외부 처리/);
});

const vlm: TypeSpec = { model_type: "vlm", capabilities: ["image_input", "layout_analysis", "text_recognition"],
  settings: [{ key: "layout_prompt", types: ["str"], required: false }, { key: "ocr_prompt", types: ["str"], required: false }] };

test("the context length is registered, edited and kept: the security assessment sizes its calls by it", async () => {
  const { ModelEditor, modelBody } = await import("./ModelEditor");
  const save = (values: Record<string, string>, original?: typeof modelB) =>
    modelBody({ spec: llm, fields: llm.settings, embedding: false, apiName: "m", original, values }).settings;
  assert.deepEqual(save({ context_tokens: "128000" }), { context_tokens: 128000 });
  const stored = { ...modelB, settings: { context_tokens: 128000 } };
  const markup = renderToStaticMarkup(<ModelEditor data={{ ...fixture, models: [stored] }} session={{ csrf: "test" }} busy={false}
    perform={async () => true} patch={() => {}} navigate={() => {}} openModel={() => {}} saving={false}
    onClose={() => {}} onSaved={() => {}} request={{ model: stored }}/>);
  assert.match(markup, /value="128000"/);
  assert.deepEqual(save({ context_tokens: "128000" }, stored), { context_tokens: 128000 });
  assert.deepEqual(save({ context_tokens: "64000" }, stored), { context_tokens: 64000 });
  assert.deepEqual(save({}, stored), {});  // cleared in the dialog
  assert.throws(() => save({ context_tokens: "0" }), /컨텍스트 토큰 수/);
});

test("the page reading notes follow the chosen model, and the API type says API once", async () => {
  Object.assign(globalThis, { document: { baseURI: "https://test.example/" }, location: { pathname: "/" } });
  const { FunctionSettings } = await import("./FunctionSettings");
  const { ModelList } = await import("./ModelManagement");
  const layout = { task_type: "layout_analysis", active: true, model_types: ["document_parser"],
    capabilities: ["layout_analysis"], fallback_supported: true };
  const reader = { ...modelA, model_id: "p1", provider_id: "Paddle-doc", model_type: "document_parser",
    capabilities: ["layout_analysis"] };
  const render = (location: "local" | "external", chosen: boolean) => renderToStaticMarkup(<FunctionSettings
    data={{ ...fixture, tasks: [layout], models: [reader],
      providers: fixture.providers.map(item => ({ ...item, data_location: location })),
      defaults: chosen ? [{ task_type: "layout_analysis", model_id: "p1", fallback_model_ids: [] } as never] : [] }}
    session={{ csrf: "test" }} busy={false} page="ingestion" refresh={0} perform={async () => true} patch={() => {}}
    navigate={() => {}} openModel={() => {}} onError={() => {}}/>);
  assert.doesNotMatch(render("external", false), /DPI 지정을|외부 모델이 있어/);
  assert.match(render("external", true), /DPI 지정을 받지 않습니다/);
  assert.match(render("external", true), /외부 모델이 있어/);
  assert.doesNotMatch(render("local", true), /외부 모델이 있어/);
  // A local default with an external fallback can still send the document out.
  const spare = { ...reader, model_id: "p2", provider_id: "Upstage-doc" };
  const mixed = renderToStaticMarkup(<FunctionSettings data={{ ...fixture, tasks: [layout], models: [reader, spare],
    providers: fixture.providers.map(item => ({ ...item, data_location: item.provider_id === "Upstage-doc" ? "external" as const : "local" as const })),
    defaults: [{ task_type: "layout_analysis", model_id: "p1", fallback_model_ids: ["p2"] } as never] }}
    session={{ csrf: "test" }} busy={false} page="ingestion" refresh={0} perform={async () => true} patch={() => {}}
    navigate={() => {}} openModel={() => {}} onError={() => {}}/>);
  assert.match(mixed, /외부 모델이 있어/);
  // A model that takes no DPI never accepts one: a stored value is shown with its own way to remove it.
  const kept = renderToStaticMarkup(<FunctionSettings data={{ ...fixture, tasks: [layout], models: [reader],
    defaults: [{ task_type: "layout_analysis", model_id: "p1", fallback_model_ids: [], page_ocr: { dpi: 300 } } as never] }}
    session={{ csrf: "test" }} busy={false} page="ingestion" refresh={0} perform={async () => true} patch={() => {}}
    navigate={() => {}} openModel={() => {}} onError={() => {}}/>);
  assert.match(kept, /<input type="number"[^>]* disabled=""[^>]* value="300"/);
  assert.match(kept, /DPI 값\(300\) 지우기/);
  const list = renderToStaticMarkup(<ModelList data={{ ...fixture, adapters: [{ provider_kind: "openai_compatible",
    requires_credential: false, validation_kind: "connection", model_types: [{ model_type: "vlm", capabilities: [], settings: [] }] }] }}
    session={{ csrf: "test" }} busy={false} perform={async () => true} patch={() => {}} navigate={() => {}} openModel={() => {}}/>);
  assert.match(list, /비전 언어 모델 \(VLM\)/);  // one API type: no second heading level
  assert.doesNotMatch(list, /category nested/);
  assert.doesNotMatch(list, /API API/);
});

test("a vision model is one category that serves the whole-document parser and the image parser alike", () => {
  const withVlm: Configuration = { ...fixture, adapters: fixture.adapters.map(item => item.provider_kind === "openai_compatible"
    ? { ...item, model_types: [...item.model_types, vlm] } : item) };
  assert.ok(categories(withVlm).some(item => item.key === "vlm:openai_compatible" && item.label === "OpenAI 호환 비전 모델 (VLM)"));
  assert.equal(categoryOf(withVlm, { model_type: "vlm", provider_id: "OpenAI-local" }), "vlm:openai_compatible");
  const model = { ...modelA, model_type: "vlm", capabilities: vlm.capabilities };
  const layout: TaskSpec = { task_type: "layout_analysis", active: true, model_types: ["document_parser", "vlm"], capabilities: ["layout_analysis"], fallback_supported: true };
  const ocr: TaskSpec = { task_type: "ocr", active: true, model_types: ["ocr", "vlm"], capabilities: ["text_recognition"], fallback_supported: true };
  assert.ok(compatible(model, layout) && compatible(model, ocr));
  assert.ok(!compatible({ ...modelA, model_type: "document_parser", capabilities: ["layout_analysis", "text_recognition"] }, ocr));
});

test("the OCR API is a category of its own, apart from the document parser of the same connection", () => {
  const withOcr: Configuration = { ...fixture, adapters: fixture.adapters.map(item => item.provider_kind === "upstage"
    ? { ...item, model_types: [{ ...parser, page_ocr: { forced_ocr: true, dpi_range: [50, 600] as [number, number] } }, ocrApi] } : item) };
  const keys = categories(withOcr).map(item => item.key);
  assert.deepEqual(keys, ["llm", "embedding", "document_parser:upstage", "document_parser:paddle_vl", "ocr:upstage", "reranker"]);
  const ocr = categories(withOcr).find(item => item.key === "ocr:upstage")!;
  assert.equal(ocr.label, "Upstage OCR API");
  assert.notEqual(ocr.label, categories(withOcr).find(item => item.key === "document_parser:upstage")!.label);
  assert.deepEqual(servicesFor(withOcr, ocr).map(item => item.provider_id), ["Upstage-doc"]);  // the same connection serves both
  assert.deepEqual(categoriesOf(withOcr, withOcr.providers[2]).map(item => item.key), ["document_parser:upstage", "ocr:upstage"]);
  assert.equal(categoryOf(withOcr, { model_type: "ocr", provider_id: "Upstage-doc" }), "ocr:upstage");
  assert.ok(!compatible({ ...modelA, model_type: "document_parser", capabilities: ["layout_analysis", "text_recognition"] },
    { task_type: "ocr", active: true, model_types: ["ocr", "vlm"], capabilities: ["text_recognition"], fallback_supported: true }));
});

test("a page OCR default is refused where the model's parser declares it cannot take it, and says why", () => {
  const upstage = { forced_ocr: true, dpi_range: [50, 600] as [number, number] };
  const paddle = { forced_ocr: false, dpi_range: null };
  for (const support of [upstage, paddle, undefined]) for (const ocr of [undefined, "auto", "force"] as const)
    for (const dpi of [undefined, 49, 50, 300, 600, 601, 0, 2.5]) {
      const problem = pageOcrProblem({ ocr, dpi }, support);
      const expected = (ocr === "force" && !support?.forced_ocr)
        || (dpi !== undefined && (!Number.isInteger(dpi) || dpi <= 0 || !support?.dpi_range
          || dpi < support.dpi_range[0] || dpi > support.dpi_range[1]));
      assert.equal(!!problem, expected, `${support?.forced_ocr}/${ocr}/${dpi}`);
    }
});

test("a missing-model warning says only that something was left unread", async () => {
  Object.assign(globalThis, { document: { baseURI: "https://test.example/" }, location: { pathname: "/" } });
  const { WARNING_LABELS } = await import("../api");
  assert.deepEqual(WARNING_LABELS, {
    layout_analysis_unavailable: "사용할 수 있는 문서 분석 모델이 없어 정밀 분석으로 읽지 못한 부분이 있습니다(재처리로 다시 시도할 수 있습니다).",
    ocr_unavailable: "사용할 수 있는 이미지 분석 모델이 없어 읽지 않은 부분이 있습니다(재처리로 다시 시도할 수 있습니다).",
  });
});
