import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import {
  activeUses, compatible, endpoint, filterModels, idValid, modelEditEndpoint, moveFallback, parseSettings,
  providerForPurpose, providersForPurpose, purposeTypes, serviceEditEndpoint, usage,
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
    page="embedding" refresh={0} perform={async () => true} navigate={() => {}} openModel={() => {}} onError={() => {}}/>);
  assert.match(markup, /Embedding A/);
  assert.match(markup, /기본 모델/);
  assert.doesNotMatch(markup, /대체 모델 추가|질의 재작성/);
});


const llm: TypeSpec = { model_type: "llm", capabilities: ["text_generation", "structured_output"], settings: [] };
const parser: TypeSpec = { model_type: "document_parser", capabilities: ["layout_analysis"], settings: [
  { key: "mode", types: ["str"], required: false },
] };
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
const allFilters = { providerId: "", modelType: "", state: "" };

test("purpose selection filters registered services and resets an incompatible selection", () => {
  assert.deepEqual(purposeTypes(fixture), ["llm", "embedding", "document_parser", "reranker"]);
  assert.deepEqual(providersForPurpose(fixture, "embedding").map(item => item.provider_id), ["OpenAI-local", "OpenAI-other"]);
  assert.deepEqual(providersForPurpose(fixture, "document_parser").map(item => item.provider_id), ["Upstage-doc", "Paddle-doc"]);
  assert.deepEqual(providersForPurpose(fixture, "reranker").map(item => item.provider_id), ["Cohere-rank"]);
  assert.equal(providerForPurpose(fixture, "embedding", "OpenAI-local"), "OpenAI-local");
  assert.equal(providerForPurpose(fixture, "embedding", "Upstage-doc"), "");
  assert.equal(providerForPurpose(fixture, "reranker", "OpenAI-local"), "Cohere-rank");
  assert.equal(providerForPurpose(fixture, "ocr", "OpenAI-local"), "");
  assert.deepEqual(activeUses(fixture, modelB), ["Agent 추론 모델", "답변 생성 모델"]);
});

test("a successful registration refresh adds to the existing list without imposing a model filter", () => {
  const added = { ...modelA, model_id: "e2", display_name: "New Embedding C" };
  const refreshed = [...fixture.models, added];
  assert.deepEqual(filterModels(refreshed, allFilters).map(item => item.model_id), ["e1", "llm1", "e2"]);
  assert.deepEqual(filterModels(refreshed, { ...allFilters, providerId: "OpenAI-local" }).map(item => item.model_id), ["e1", "e2"]);
  assert.deepEqual(filterModels(refreshed, { ...allFilters, modelType: "llm" }).map(item => item.model_id), ["llm1"]);
});

test("shared editor and management pages render purpose-specific fields and preserve all rows", async () => {
  Object.assign(globalThis, { document: { baseURI: "https://test.example/" }, location: { pathname: "/" } });
  const { ModelEditor } = await import("./ModelEditor");
  const { ModelServices, ModelList } = await import("./ModelManagement");
  const props = { data: fixture, session: { csrf: "test" }, busy: false,
    perform: async () => true, navigate: () => {}, openModel: () => {} };
  const dialog = { ...props, saving: false, onClose: () => {}, onSaved: () => {} };
  const initial = renderToStaticMarkup(<ModelEditor {...dialog} request={{}}/>);
  assert.match(initial, /모델 용도/);
  assert.match(initial, /용도를 먼저 선택하세요/);
  assert.doesNotMatch(initial, /문서 인코더|API 모델 이름/);
  const embeddingDialog = renderToStaticMarkup(<ModelEditor {...dialog} request={{ modelType: "embedding", providerId: "OpenAI-local" }}/>);
  assert.match(embeddingDialog, /OpenAI-local/);
  assert.match(embeddingDialog, /OpenAI-other/);
  assert.doesNotMatch(embeddingDialog, /Upstage-doc|Paddle-doc|Cohere-rank/);
  assert.match(embeddingDialog, /문서 인코더/);
  assert.match(embeddingDialog, /벡터 차원 수/);
  const parserDialog = renderToStaticMarkup(<ModelEditor {...dialog} request={{ modelType: "document_parser", providerId: "Upstage-doc" }}/>);
  assert.match(parserDialog, /Upstage-doc/);
  assert.match(parserDialog, /Paddle-doc/);
  assert.doesNotMatch(parserDialog, /OpenAI-local|벡터 차원 수/);
  assert.match(parserDialog, /처리 모드/);
  const list = renderToStaticMarkup(<ModelList {...props} initialModel="e1"/>);
  assert.match(list, /Existing Embedding A/);
  assert.match(list, /Existing LLM B/);
  assert.match(list, /등록 모델 2개 · 표시 2개/);
  const services = renderToStaticMarkup(<ModelServices {...props} initialService="OpenAI-local"/>);
  assert.match(services, /Existing Embedding A/);
  assert.match(services, /Existing LLM B/);
  assert.match(services, /모델 추가/);
});
