import type { PageOcr, ReadingSummary } from "./api";

/** Formats that have a page reading (contract 2.4): the page OCR means nothing for any other. */
const PAGE_FORMATS = ["pdf", "png", "jpeg", "jpg"];
export const hasPageReading = (format: string | undefined) => PAGE_FORMATS.includes((format ?? "").toLowerCase());
export const hasDpi = (format: string | undefined) => (format ?? "").toLowerCase() === "pdf";
/** The format a file name says it is (the server decides from the bytes; this only tells what to offer). */
export const formatOf = (name: string) => (name.includes(".") ? name.split(".").pop()! : "").toLowerCase();

export type OcrChoice = "" | "auto" | "force";
/** A reprocess may also take the document's own declaration back (the contract's `"auto"` as the whole change). */
export type ReprocessChoice = OcrChoice | "revert";
/**
 * What a choice sends: only what the person chose, and only what the format can take (a DPI is a PDF's; a page OCR
 * is a page document's). Nothing chosen sends nothing, so the operator's default decides. A DPI that is not a whole
 * positive number is an error to tell, never a guess.
 */
export function pageOcrOf(format: string | undefined, choice: OcrChoice, dpi: string): { value?: PageOcr; error?: string } {
  const value: PageOcr = {};
  if (choice && hasPageReading(format)) value.ocr = choice;
  const text = dpi.trim();
  if (text && hasDpi(format)) {
    if (!/^\d+$/.test(text) || Number(text) <= 0) return { error: "DPI는 양의 정수로 입력해 주세요." };
    value.dpi = Number(text);
  }
  return Object.keys(value).length ? { value } : {};
}

const BASIS: Record<string, string> = { request: "이번 요청", document: "문서 지정", operator_default: "운영자 기본값", product_default: "기본값" };
/** The page OCR in force, in words with what decided each value ("자동 · 기본값", "모든 쪽 강제 OCR · 300 DPI (문서 지정)"). */
export function pageOcrLabel(reading: ReadingSummary["page_ocr"]): string {
  if (!reading) return "";
  const mode = reading.ocr === "force" ? "모든 쪽 강제 OCR" : "자동(스캔으로 판정한 쪽만 강제 OCR)";
  const dpi = reading.dpi ? ` · ${reading.dpi} DPI (${BASIS[reading.basis.dpi] ?? reading.basis.dpi})` : "";
  return `읽는 방식: ${mode} (${BASIS[reading.basis.ocr] ?? reading.basis.ocr})${dpi}`;
}

/** Images left unread for want of an OCR model, with why; empty when nothing was left. */
export function imageOcrLabel(reading: ReadingSummary["image_ocr"]): string {
  if (!reading || !reading.deferred) return "";
  const why = reading.reason === "external_denied" ? "문서가 외부 전송을 금지해 이미지 OCR을 쓸 수 없습니다."
    : "쓸 수 있는 이미지 OCR 모델이 없습니다. 설정의 이미지 OCR 모델을 지정하면 읽지 못한 범위만 다시 읽을 수 있습니다.";
  return `그림 ${reading.deferred}개를 읽지 않았습니다. ${why}`;
}
