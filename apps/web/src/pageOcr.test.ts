// How a page document is read, as the screens send and show it (issue #59, contract 2.4): only what was chosen, only
// what the format can take, and words for what is in force.
import assert from "node:assert/strict";
import { test } from "node:test";
import { COSTLY, formatOf, hasDpi, hasPageReading, imageOcrLabel, pageOcrLabel, pageOcrOf, unplacedLabel } from "./pageOcr";
import type { ReadChoice } from "./pageOcr";

const FORMATS = ["pdf", "png", "jpeg", "jpg", "docx", "hwp", "txt", undefined];
const CHOICES: ReadChoice[] = ["", "default", "whole", "force", "revert"];
const DPIS = ["", "300", " 300 ", "0", "-1", "3.5", "abc", "1e3"];

test("what is sent is only what was chosen and what the format can take, for every combination", () => {
  for (const format of FORMATS) for (const choice of CHOICES) for (const dpi of DPIS) {
    const sent = pageOcrOf(format, choice, dpi);
    const reads = hasPageReading(format) && choice !== "" && choice !== "revert";  // a reprocess's revert is sent as "auto", not as a value
    const dpiUsed = reads && COSTLY(choice) && dpi.trim() !== "" && hasDpi(format);
    if (dpiUsed && (!/^\d+$/.test(dpi.trim()) || Number(dpi.trim()) <= 0)) {
      assert.ok(sent.error, `${format}/${choice}/${dpi}`); assert.equal(sent.value, undefined); continue;
    }
    assert.equal(sent.error, undefined);
    if (!reads) { assert.equal(sent.value, undefined, `${format}/${choice}`); continue; }
    assert.equal(sent.value?.whole_document, choice !== "default");
    assert.equal(sent.value?.ocr, choice === "force" ? "force" : choice === "whole" ? "auto" : undefined);
    assert.equal(sent.value?.dpi, dpiUsed ? Number(dpi.trim()) : undefined);  // a DPI is for the whole-document parser, never for the default reading
  }
});

test("a format is told from the file name, and a DPI is a PDF's alone", () => {
  assert.equal(formatOf("Report.FINAL.PDF"), "pdf");
  assert.equal(formatOf("noextension"), "");
  assert.ok(hasDpi("pdf") && !hasDpi("png") && !hasDpi("jpeg"));
  assert.ok(hasPageReading("png") && hasPageReading("jpg") && !hasPageReading("docx") && !hasPageReading(undefined));
  assert.ok(COSTLY("whole") && COSTLY("force") && !COSTLY("default") && !COSTLY("") && !COSTLY("revert"));
});

test("how the pages were read is told with what decided each value", () => {
  const basis = { whole_document: "document", ocr: "document", dpi: "operator_default" };
  assert.equal(pageOcrLabel({ whole_document: true, ocr: "force", dpi: 300, basis, parser: null }),
    "읽는 방식: 문서 전체 파서 (문서 지정) · 모든 쪽 강제 OCR (문서 지정) · 300 DPI (운영자 기본값)");
  assert.equal(pageOcrLabel({ whole_document: true, ocr: "auto", dpi: null, basis, parser: null }),
    "읽는 방식: 문서 전체 파서 (문서 지정) · 스캔으로 판정한 쪽만 강제 OCR (문서 지정)");
  assert.match(pageOcrLabel({ whole_document: false, ocr: "auto", dpi: null,
    basis: { whole_document: "product_default", ocr: "product_default", dpi: "product_default" }, parser: null }),
    /문서 전체 파서 없이 원본에서 읽고 그림은 이미지 파서로 읽음 \(기본값\)/);
  assert.equal(pageOcrLabel(null), "");
});

test("images left unread are told with the reason, and nothing is said when none was left", () => {
  assert.equal(imageOcrLabel(null), "");
  assert.equal(imageOcrLabel({ model: null, deferred: 0, reason: null }), "");
  assert.match(imageOcrLabel({ model: null, deferred: 2, reason: "no_model" }), /그림 2개.*이미지 파서가 없습니다/);
  assert.match(imageOcrLabel({ model: null, deferred: 1, reason: "external_denied" }), /외부 전송을 금지/);
});

test("pages with a picture that cannot be taken out say what would read it, and nothing is said when there is none", () => {
  assert.equal(unplacedLabel(0), "");
  assert.equal(unplacedLabel(undefined), "");
  assert.match(unplacedLabel(2), /2곳.*문서 전체 파서/);
});
