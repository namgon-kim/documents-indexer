// For tests that import `api.ts`: it reads the page's address when loaded. Import this first, before the modules
// under test, so they load under node with the app at the root.
const scope = globalThis as unknown as { document?: { baseURI: string }; location?: { pathname: string } };
scope.document ??= { baseURI: "http://localhost/" };
scope.location ??= { pathname: "/" };
