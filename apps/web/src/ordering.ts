// Ordering of asynchronous responses that write the same screen state. Responses can arrive in any order; the rules
// here decide which of them may still be written. Kept free of React so they can be tested on their own.

// Numbers requests in the order they start (shared by every writer of one kind of state).
export function createCounter(): () => number {
  let issued = 0;
  return () => ++issued;
}

// One target (a document row): a response is applied only when it was requested after the one on screen.
// `accept` says whether it was applied, so a caller never acts on a response that was dropped.
export function createLatest(applied = 0) {
  let current = applied;
  return {
    accept(request: number): boolean {
      if (request <= current) return false;
      current = request;
      return true;
    },
    get applied() { return current; },
  };
}

// Several targets (runs): per target, a response is written only while no request about the same target that
// started after it has written already. Checking marks the request as written, so later checks of older requests
// fail.
export function createTargetOrder() {
  const entries = new Map<string, { issued: number; written: number }>();
  return function ticket(target: string): () => boolean {
    const entry = entries.get(target) ?? { issued: 0, written: 0 };
    entries.set(target, entry);
    const mine = ++entry.issued;
    return () => {
      if (mine < entry.written) return false;
      entry.written = mine;
      return true;
    };
  };
}

// A generation (a session or a restore): requests started in an earlier one write nothing.
export function createGeneration() {
  let current = 0;
  return {
    next(): number { return ++current; },
    begin(): () => boolean {
      const started = current;
      return () => current === started;
    },
  };
}
