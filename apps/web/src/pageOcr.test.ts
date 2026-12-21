// The page OCR the screens send and show (issue #59, contract 2.4): only what the person chose, only what the
// format can take, and words for what is in force.
import assert from "node:assert/strict";
import { test } from "node:test";
import { formatOf, hasDpi, hasPageReading, imageOcrLabel, pageOcrLabel, pageOcrOf } from "./pageOcr";
import type { OcrChoice } from "./pageOcr";

const FORMATS = ["pdf", "png", "jpeg", "jpg", "docx", "hwp", "txt", undefined];
const CHOICES: OcrChoice[] = ["", "auto", "force"];
const DPIS = ["", "300", " 300 ", "0", "-1", "3.5", "abc", "1e3"];

test("what is sent is only what was chosen and what the format can take, for every combination", () => {
  for (const format of FORMATS) for (const choice of CHOICES) for (const dpi of DPIS) {
    const sent = pageOcrOf(format, choice, dpi);
    const bad = dpi.trim() !== "" && hasDpi(format) && (!/^\d+$/.test(dpi.trim()) || Number(dpi.trim()) <= 0);
    if (bad) { assert.ok(sent.error, `${format}/${choice}/${dpi}`); assert.equal(sent.value, undefined); continue; }
    assert.equal(sent.error, undefined);
    assert.equal(sent.value?.ocr, choice && hasPageReading(format) ? choice : undefined);
    assert.equal(sent.value?.dpi, dpi.trim() && hasDpi(format) ? Number(dpi.trim()) : undefined);
    if (!sent.value) assert.ok(!(choice && hasPageReading(format)) && !(dpi.trim() && hasDpi(format)));
  }
});

test("a format is told from the file name, and a DPI is a PDF's alone", () => {
  assert.equal(formatOf("Report.FINAL.PDF"), "pdf");
  assert.equal(formatOf("noextension"), "");
  assert.ok(hasDpi("pdf") && !hasDpi("png") && !hasDpi("jpeg"));
  assert.ok(hasPageReading("png") && hasPageReading("jpg") && !hasPageReading("docx") && !hasPageReading(undefined));
});

test("the page OCR in force is told with what decided each value", () => {
  const forced = { ocr: "force", dpi: 300, basis: { ocr: "document", dpi: "operator_default" }, parser: null };
  assert.equal(pageOcrLabel(forced), "읽는 방식: 모든 쪽 강제 OCR (문서 지정) · 300 DPI (운영자 기본값)");
  const auto = { ocr: "auto", dpi: null, basis: { ocr: "product_default", dpi: "product_default" }, parser: null };
  assert.equal(pageOcrLabel(auto), "읽는 방식: 자동(스캔으로 판정한 쪽만 강제 OCR) (기본값)");
  assert.equal(pageOcrLabel(null), "");
});

test("images left unread are told with the reason, and nothing is said when none was left", () => {
  assert.equal(imageOcrLabel(null), "");
  assert.equal(imageOcrLabel({ model: null, deferred: 0, reason: null }), "");
  assert.match(imageOcrLabel({ model: null, deferred: 2, reason: "no_model" }), /그림 2개.*이미지 OCR 모델이 없습니다/);
  assert.match(imageOcrLabel({ model: null, deferred: 1, reason: "external_denied" }), /외부 전송을 금지/);
});
