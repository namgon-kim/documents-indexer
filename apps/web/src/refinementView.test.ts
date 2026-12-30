import assert from "node:assert/strict";
import { test } from "node:test";
import { excerpt, stageLabel } from "./refinementView";

test("a suggestion is shown inside the words around it", () => {
  const text = "a".repeat(50) + "recieve" + " later";
  const around = excerpt({ suggestion_id: "s", range: { start: 50, end: 57 }, before: "recieve", after: "receive", text });
  assert.equal(around.before, "…" + "a".repeat(40));
  assert.equal(around.after, " later");
});

test("a stage says what was applied and what is left", () => {
  const counts = { open: 1, resolved: 2, undetermined: 0, failed: 1 };
  assert.equal(stageLabel({ stage: "a", state: "partial", item_counts: counts }), "일부 완료 · 반영 2개 · 남음 2개");
  assert.equal(stageLabel({ stage: "b", state: "not_applicable", item_counts: counts }), "대상 아님");
});
