// What the screen shows of an answer body: its structure, and nothing that runs or loads (issue #72).
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { AnswerBody } from "./AnswerBody";

const html = (text: string) => renderToStaticMarkup(<AnswerBody text={text}/>);

test("paragraphs, headings, lists, emphasis, tables and code are shown as such", () => {
  const shown = html("## 지원 대상[1]\n\n전체 **임직원**이다.[1]\n\n- 항목[1]\n  - 하위[2]\n\n1. 순서[1]\n\n"
    + "| 구분 | 금액 |\n|---|---:|\n| 예산 | 1,000원 [1] |\n\n```\nx[0]\n```\n[2]\n\n> 인용[1]");
  for (const tag of ["<h2>", "<strong>", "<ul>", "<ol>", "<table>", "<pre>", "<blockquote>"]) assert.ok(shown.includes(tag), tag);
  for (const marker of ["[1]", "[2]", "x[0]"]) assert.ok(shown.includes(marker), marker);
});

test("HTML, links and images in an answer are never run, followed or loaded", () => {
  const shown = html('<script>alert(1)</script> <img src=x onerror=alert(1)>\n\n[눌러](javascript:alert(1)) '
    + "![설명](https://a.example/p.png) http://a.example/q <http://a.example/r>");
  assert.doesNotMatch(shown, /<(script|img|a)\b/);
  assert.doesNotMatch(shown, /href=|src="/);
  assert.match(shown, /&lt;script&gt;/);
  for (const text of ["눌러", "설명", "http://a.example/q"]) assert.ok(shown.includes(text), text);
});

test("an answer stored as plain text keeps its lines, and ranges are not struck through", () => {
  const shown = html("첫 문장이다.[1]\n둘째 문장이다.[2]\n- 확인 질문");
  assert.match(shown, /첫 문장이다\.\[1\]<br\/>\s*둘째 문장이다\.\[2\]/);
  assert.match(shown, /<li>확인 질문<\/li>/);
  assert.doesNotMatch(html("10~20명, 30~40명"), /<del>/);
});
