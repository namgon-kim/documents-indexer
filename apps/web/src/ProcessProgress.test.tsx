// What the document list shows of a document's processing, from the status view alone (no server call).
import "./testBrowser";
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { ProcessProgress, describeProgress, elapsedLabel, readingLabel } from "./ProcessProgress";
import type { DocumentStatusView } from "./api";

const status = (change: Partial<DocumentStatusView>): DocumentStatusView => ({
  document_id: "d1", file_name: "계약서.pdf", phase: "uploaded", refinement_progress: null, searchable: false, paused: false,
  failure: null, approval_state: "not_evaluated", warnings: [], updated_at: "2026-12-04T00:00:00Z", reprocess: null, ...change,
});
const states = (change: Partial<DocumentStatusView>) => describeProgress(status(change)).steps.map(step => step.state);

test("a running phase is the active step and the steps before it are done; no percent is made up for it", () => {
  const view = describeProgress(status({ phase: "extracting", approval_state: "not_required" }));
  assert.equal(view.layout, "steps");
  assert.deepEqual(view.steps.map(step => step.state), ["done", "done", "done", "active", "upcoming"]);
  assert.equal(view.percent, null);
  assert.equal(view.stage, 4);
  assert.equal(view.running, true);
  assert.equal(view.label, "내용 추출 중");
  assert.match(view.activity, /글자·표·그림/);
  assert.equal(describeProgress(status({ phase: "inspecting" })).stage, 2);
  assert.equal(describeProgress(status({ phase: "assessing_security" })).stage, 3);
});

test("a received file waits for the worker, not shown as running", () => {
  const view = describeProgress(status({ phase: "uploaded" }));
  assert.deepEqual(view.steps.map(step => step.state), ["done", "waiting", "upcoming", "upcoming", "upcoming"]);
  assert.equal(view.stage, 2);
  assert.equal(view.running, false);
  assert.equal(view.label, "처리 대기 중");
});

test("a pending approval waits at the security step while extraction goes on, and holds the publishing", () => {
  const extracting = describeProgress(status({ phase: "extracting", approval_state: "pending" }));
  assert.deepEqual(extracting.steps.map(step => step.state), ["done", "done", "waiting", "active", "upcoming"]);
  assert.equal(extracting.tone, "warn");
  assert.equal(extracting.running, true);
  assert.equal(extracting.label, "보안 승인 대기");
  const published = describeProgress(status({ phase: "basic_published", approval_state: "pending" }));
  assert.deepEqual(published.steps.map(step => step.state), ["done", "done", "waiting", "done", "waiting"]);
  assert.equal(published.stage, 5);
  assert.equal(published.running, false);
});

test("a rejected approval stops at the security step", () => {
  const view = describeProgress(status({ phase: "basic_published", approval_state: "rejected" }));
  assert.deepEqual(view.steps.map(step => step.state), ["done", "done", "failed", "upcoming", "upcoming"]);
  assert.equal(view.tone, "danger");
  assert.equal(view.label, "보안 승인 거부");
});

test("a paused document shows where it stopped", () => {
  const view = describeProgress(status({ phase: "extracting", paused: true }));
  assert.deepEqual(view.steps.map(step => step.state), ["done", "done", "done", "paused", "upcoming"]);
  assert.equal(view.running, false);
  assert.equal(view.tone, "neutral");
  assert.equal(view.label, "일시 중단");
});

test("quality review waits at the publishing step", () => {
  const view = describeProgress(status({ phase: "held_for_review" }));
  assert.deepEqual(view.steps.map(step => step.state), ["done", "done", "done", "done", "waiting"]);
  assert.equal(view.stage, 5);
  assert.equal(view.tone, "warn");
});

test("a searchable document is one compact line; warnings keep it a partial result", () => {
  const done = describeProgress(status({ phase: "basic_published", searchable: true, approval_state: "not_required" }));
  assert.equal(done.layout, "compact");
  assert.equal(done.percent, null);
  assert.equal(done.tone, "done");
  assert.equal(done.label, "검색 가능");
  const warned = describeProgress(status({ phase: "basic_published", searchable: true, warnings: ["parser_unavailable_text_and_tables_only"] }));
  assert.equal(warned.tone, "warn");
  assert.equal(warned.label, "일부 처리 완료");
  // Published but not searchable is not called done.
  assert.notEqual(describeProgress(status({ phase: "basic_published", searchable: false })).tone, "done");
});

test("refining shows the refinement progress the server gives, the only measured percent", () => {
  const view = describeProgress(status({ phase: "refining", searchable: true, refinement_progress: .42 }));
  assert.equal(view.percent, 42);
  assert.equal(view.steps[4].state, "active");
  assert.equal(describeProgress(status({ phase: "refining", refinement_progress: null })).percent, null);
});

test("a reprocess is told apart from the result still searched, without a measure", () => {
  const view = describeProgress(status({ phase: "basic_published", searchable: true,
    reprocess: { state: "running", job_id: "j1", updated_at: "2026-12-04T00:00:00Z" } }));
  assert.equal(view.layout, "compact");
  assert.equal(view.percent, null);
  assert.equal(view.running, true);
  assert.equal(view.label, "재처리 중");
  assert.match(view.activity, /지금 결과는 계속 검색됩니다/);
  // A finished reprocess leaves the ordinary view.
  const finished = describeProgress(status({ phase: "basic_published", searchable: true,
    reprocess: { state: "completed", job_id: "j1", updated_at: "2026-12-04T00:00:00Z" } }));
  assert.equal(finished.label, "검색 가능");
});

test("failure and deletion are compact lines without a percent", () => {
  const failed = describeProgress(status({ phase: "failed", failure: { reason: "encrypted", user_action: "reupload_decrypted" } }));
  assert.equal(failed.layout, "compact");
  assert.equal(failed.tone, "danger");
  assert.equal(failed.percent, null);
  assert.equal(failed.activity, "암호가 걸린 문서입니다.");
  assert.equal(describeProgress(status({ phase: "deleting" })).running, true);
  assert.equal(describeProgress(status({ phase: "deleted" })).label, "삭제됨");
});

test("unchanged steps are not affected by other fields", () => {
  assert.deepEqual(states({ phase: "inspecting", warnings: ["x"] }), ["done", "active", "upcoming", "upcoming", "upcoming"]);
});

test("the elapsed time is read from the status time with a local clock", () => {
  const since = "2026-12-04T00:00:00Z", at = Date.parse(since);
  assert.equal(elapsedLabel(since, at + 12_000), "12초");
  assert.equal(elapsedLabel(since, at + 184_000), "3분 4초");
  assert.equal(elapsedLabel(since, at + 3_720_000), "1시간 2분");
  assert.equal(elapsedLabel("not a time", at), "");
});

test("without a measure the bar tells the step, not a percent; with one it carries the percent", () => {
  const markup = renderToStaticMarkup(<ProcessProgress status={status({ phase: "extracting" })}/>);
  assert.match(markup, /role="progressbar"/);
  assert.doesNotMatch(markup, /aria-valuenow/);
  assert.match(markup, /aria-valuetext="내용 추출 중, 5단계 중 4단계"/);
  assert.match(markup, /aria-current="step"/);
  const refining = renderToStaticMarkup(<ProcessProgress status={status({ phase: "refining", searchable: true, refinement_progress: .42 })}/>);
  assert.match(refining, /aria-valuenow="42"/);
});

test("an extraction tells its parser calls as counts, and the wait of the call in flight", () => {
  const extraction = { units: 5, done: 2, failed: 1, waiting: 2, calling_since: "2026-12-04T00:01:00Z",
    last_progress_at: "2026-12-04T00:00:50Z", last_error: null };
  const view = describeProgress(status({ phase: "extracting", approval_state: "not_required", extraction }));
  assert.equal(view.steps[3].detail, "파서 2/5");
  assert.match(view.activity, /5건 중 2건/);
  assert.match(view.activity, /1건은 읽지 못해/);
  assert.match(view.activity, /응답을 기다리고/);
  assert.equal(view.percent, null);  // calls differ in size: no share is made up
  assert.equal(view.waitingSince, "2026-12-04T00:01:00Z");
  const retry = describeProgress(status({ phase: "extracting", approval_state: "not_required",
    extraction: { ...extraction, failed: 0, calling_since: null, last_error: "DEADLINE_EXCEEDED" } }));
  assert.match(retry.activity, /제한 시간을 넘어 남은 곳을 잠시 후 다시 읽어요/);
  assert.equal(retry.waitingSince, undefined);
  // A text PDF sends nothing: the generic sentence stays.
  const local = describeProgress(status({ phase: "extracting", approval_state: "not_required",
    extraction: { ...extraction, units: 0, done: 0, failed: 0, waiting: 0, calling_since: null } }));
  assert.match(local.activity, /글자·표·그림/);
});

test("a pause still finishing its step is told apart from a stopped one", () => {
  const stopping = describeProgress(status({ phase: "extracting", paused: true, pause_state: "stopping",
    extraction: { units: 3, done: 1, failed: 0, waiting: 2, calling_since: "2026-12-04T00:01:00Z",
      last_progress_at: null, last_error: null } }));
  assert.equal(stopping.label, "멈추는 중");
  assert.equal(stopping.steps[3].detail, "멈추는 중");
  assert.equal(stopping.waitingSince, undefined);
  const stopped = describeProgress(status({ phase: "extracting", paused: true, pause_state: "stopped" }));
  assert.equal(stopped.label, "일시 중단");
});

test("the pictures read, failed and left unread are told apart", () => {
  assert.equal(readingLabel({ units: 4, done: 4, failed: 0, waiting: 0 }), "그림 4개 중 4개의 글자를 읽었어요.");
  const text = readingLabel({ units: 5, done: 2, failed: 1, waiting: 2 });
  assert.match(text, /5개 중 2개의 글자를 읽었어요/);
  assert.match(text, /1개는 읽지 못했어요/);
  assert.match(text, /2개는 쓸 수 있는 파서가 없어 읽지 않았어요/);
});
