// The app-level access gate as the screens use it (R33): rendered with React's own renderer, so what is tested is
// the markup the browser would get.
import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { AccessGate, forSession, identityOf } from "./AccessGate";
import type { RequesterView } from "./api";

const requester = (user: string, permissions = ["document_search"]): RequesterView => ({
  actor: { user_id: user, role: "user" }, permissions, collection_ids: ["c1"], development: false,
} as unknown as RequesterView);

test("screens are hidden until the requester is confirmed for the session", () => {
  const pending = renderToStaticMarkup(<AccessGate confirmed={false} identity="a"><p>보안 판별 결과</p></AccessGate>);
  assert.match(pending, /<div hidden="" data-access="pending"><p>보안 판별 결과<\/p><\/div>/);
  assert.match(pending, /요청 문맥을 확인하는 중입니다/);
  const shown = renderToStaticMarkup(<AccessGate confirmed identity="a"><p>보안 판별 결과</p></AccessGate>);
  assert.match(shown, /<div data-access="confirmed"><p>보안 판별 결과<\/p><\/div>/);
  assert.doesNotMatch(shown, /hidden/);
});

test("the requester identity stays across token renewals and changes with the user or the permissions", () => {
  assert.equal(identityOf(requester("u1")), identityOf(requester("u1")));
  assert.notEqual(identityOf(requester("u1")), identityOf(requester("u2")));
  assert.notEqual(identityOf(requester("u1")), identityOf(requester("u1", ["document_search", "document_approval"])));
  assert.equal(identityOf(requester("u1", ["b", "a"])), identityOf(requester("u1", ["a", "b"])));
});

test("app data read under one session is not shown under another", () => {
  const first = { token: "t1" }, second = { token: "t2" };
  const held = { session: first, value: ["계약서.docx"] };
  assert.deepEqual(forSession(held, first, []), ["계약서.docx"]);
  assert.deepEqual(forSession(held, second, []), []);  // the question scope's choices of the earlier session
  assert.deepEqual(forSession(undefined, first, []), []);
});
