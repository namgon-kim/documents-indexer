// Response-order races of the screens (R05-5, R05-6, R32, R32-1), with responses arriving in reversed order.
// Run with `npm test` (node's test runner, types stripped).
import assert from "node:assert/strict";
import { test } from "node:test";
import { createCounter, createGeneration, createLatest, createTargetOrder } from "./ordering.ts";

// A response whose arrival the test decides.
function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

test("an older document status that arrives last is not applied, and does not end the tracking", async () => {
  const next = createCounter();
  const row = createLatest(0);
  const shown: string[] = [];
  const read = (response: Promise<string>) => {
    const request = next();
    return response.then(value => {
      const applied = row.accept(request);
      if (applied) shown.push(value);
      return { value, applied };
    });
  };
  const old = deferred<string>(), fresh = deferred<string>();
  const first = read(old.promise), second = read(fresh.promise);
  fresh.resolve("reprocessing");
  old.resolve("basic_published");
  const [late, latest] = await Promise.all([first, second]);
  assert.deepEqual(shown, ["reprocessing"]);  // never reverted to the older status
  assert.equal(late.applied, false);          // so the tracking loop must not stop on "basic_published"
  assert.equal(latest.applied, true);
});

test("for one run, a response of an earlier request never overwrites a later one's", async () => {
  const ticket = createTargetOrder();
  let answer: string | null = "visible answer";
  const write = (fresh: () => boolean, value: string | null) => { if (fresh()) answer = value; };
  const citationRead = ticket("run-1");  // started first, with the old access
  const cancel = ticket("run-1");        // started later, the access changed: answer withdrawn
  write(cancel, null);
  write(citationRead, "visible answer"); // arrives last
  assert.equal(answer, null);
  const another = ticket("run-2");       // other runs keep their own order
  assert.equal(another(), true);
});

test("a later request that arrives first does not block the next ones", () => {
  const ticket = createTargetOrder();
  const a = ticket("run-1"), b = ticket("run-1");
  assert.equal(a(), true);   // written first
  assert.equal(b(), true);   // started later: still written
  assert.equal(a(), false);  // a's late second write (e.g. after a second fetch) is dropped
  const c = ticket("run-1");
  assert.equal(c(), true);
});

test("responses of an earlier session or restore write nothing", () => {
  const generation = createGeneration();
  generation.next();
  const started = generation.begin();
  assert.equal(started(), true);
  generation.next();               // a new session or restore
  assert.equal(started(), false);
  assert.equal(generation.begin()(), true);
});
