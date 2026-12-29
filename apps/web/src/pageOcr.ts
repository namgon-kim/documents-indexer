import type { PageOcr, ReadingSummary } from "./api";

/** Formats that have a page reading (contract 2.4): how pages are read means nothing for any other. */
const PAGE_FORMATS = ["pdf", "png", "jpeg", "jpg"];
export const hasPageReading = (format: string | undefined) => PAGE_FORMATS.includes((format ?? "").toLowerCase());
export const hasDpi = (format: string | undefined) => (format ?? "").toLowerCase() === "pdf";
/** The format a file name says it is (the server decides from the bytes; this only tells what to offer). */
export const formatOf = (name: string) => (name.includes(".") ? name.split(".").pop()! : "").toLowerCase();

/**
 * How the person wants a page document read: "" leaves it to the settings; "default" reads the text from the source and
 * only images with the image parser; "whole" has the whole-document parser read every page (costly: for complex
 * documents); "force" does that with forced OCR on every page; "revert" (a reprocess) takes the document's own choice back.
 */
export type ReadChoice = "" | "default" | "whole" | "force" | "revert";
export const COSTLY = (choice: ReadChoice) => choice === "whole" || choice === "force";
export const COST_WARNING = "정밀 분석은 모든 쪽을 문서 분석 모델(또는 VLM)로 읽어 비용이 많이 듭니다. 문서가 복잡하거나 여러 요소가 섞여 있을 때만 쓰세요. 계속할까요?";

/**
 * What a choice sends: only what the person chose, and only what the format can take (a DPI is a PDF's; the reading of
 * a page document is a page document's). Nothing chosen sends nothing, so the settings decide. The DPI means something
 * only with the whole-document parser, so it is sent only with it; one that is not a whole positive number is an error
 * to tell, never a guess.
 */
export function pageOcrOf(format: string | undefined, choice: ReadChoice, dpi: string): { value?: PageOcr; error?: string } {
  if (!hasPageReading(format) || choice === "" || choice === "revert") return {};
  const value: PageOcr = { whole_document: choice !== "default" };
  // the whole-document parser is asked for with the OCR mode named too: an earlier forced-OCR setting (the document's or
  // the operator's) is not what someone choosing "the whole-document parser" meant to pay for
  if (COSTLY(choice)) value.ocr = choice === "force" ? "force" : "auto";
  const text = dpi.trim();
  if (COSTLY(choice) && text && hasDpi(format)) {
    if (!/^\d+$/.test(text) || Number(text) <= 0) return { error: "DPI는 양의 정수로 입력해 주세요." };
    value.dpi = Number(text);
  }
  return { value };
}

const BASIS: Record<string, string> = { request: "이번 요청", document: "문서 지정", operator_default: "운영자 기본값", product_default: "기본값" };
/** How the pages were read, in words with what decided it. */
export function pageOcrLabel(reading: ReadingSummary["page_ocr"]): string {
  if (!reading) return "";
  const basis = (value: string) => BASIS[value] ?? value;
  if (!reading.whole_document) return `읽는 방식: 정밀 분석 없이 원본에서 읽고 그림은 이미지 분석으로 읽음 (${basis(reading.basis.whole_document)})`;
  const mode = reading.ocr === "force" ? "모든 쪽 강제 OCR" : "스캔으로 판정한 쪽만 강제 OCR";
  const dpi = reading.dpi ? ` · ${reading.dpi} DPI (${basis(reading.basis.dpi)})` : "";
  return `읽는 방식: 정밀 분석 (${basis(reading.basis.whole_document)}) · ${mode} (${basis(reading.basis.ocr)})${dpi}`;
}

/** Pages with a picture that cannot be taken out of the source: what reads it, so the person can ask for it. */
export function unplacedLabel(pages: number | undefined): string {
  return pages ? `그림을 원본에서 꺼낼 수 없는 쪽 ${pages}곳의 그림은 읽지 않았습니다. 정밀 분석을 지정해 재처리하면 읽을 수 있습니다.` : "";
}

/** Images left unread for want of an image parser, with why; empty when nothing was left. */
export function imageOcrLabel(reading: ReadingSummary["image_ocr"]): string {
  if (!reading || !reading.deferred) return "";
  const why = reading.reason === "external_denied" ? "문서가 외부 전송을 금지해 이미지 분석 모델을 쓸 수 없습니다."
    : "쓸 수 있는 이미지 분석 모델이 없습니다. 설정에서 이미지 분석 모델을 지정하면 읽지 못한 범위만 다시 읽을 수 있습니다.";
  return `그림 ${reading.deferred}개를 읽지 않았습니다. ${why}`;
}
