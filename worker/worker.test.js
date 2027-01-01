/** Check votes and suggestions against real SQLite, with Turnstile and Open Library faked. Run: deno test --allow-read worker/ */
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import BOOKS from "./books.js";
import worker from "./worker.js";

const SITE = "https://drleucine.github.io";
const DUNE = "9780441172719";
const UNLISTED = "9780306406157";

/** Wrap in-memory SQLite in the part of the D1 interface the Worker uses. */
function fakeD1() {
  const db = new DatabaseSync(":memory:");
  db.exec(Deno.readTextFileSync(new URL("./schema.sql", import.meta.url)));
  const statement = (sql, values = []) => ({
    bind: (...bound) => statement(sql, bound),
    run: () => Promise.resolve({ meta: { changes: Number(db.prepare(sql).run(...values).changes) } }),
    all: () => Promise.resolve({ results: db.prepare(sql).all(...values) }),
    first: () => Promise.resolve(db.prepare(sql).get(...values) ?? null),
  });
  return { prepare: (sql) => statement(sql), rows: (sql) => db.prepare(sql).all() };
}

/** Stand in for both outside services: only the token "human" passes, and only Dune is a known book. */
function fakeFetch(url, options) {
  if (String(url).includes("turnstile")) return Promise.resolve(Response.json({ success: options.body.get("response") === "human" }));
  const docs = String(url).includes(DUNE) ? [{ title: "Dune\u001b[31m", author_name: ["Frank Herbert", "A. Guest"] }] : [];
  return Promise.resolve(Response.json({ docs }));
}

/** Run one test with a fresh database and no network. */
function check(name, body) {
  Deno.test(name, async () => {
    const env = { DB: fakeD1(), SITE_ORIGIN: SITE, TURNSTILE_SECRET: "test", VOTER_SECRET: "test" };
    const realFetch = globalThis.fetch;
    globalThis.fetch = fakeFetch;
    const send = (path, data, { ip = "192.0.2.1", origin = SITE } = {}) =>
      worker.fetch(
        new Request(`https://votes.test${path}`, {
          method: data ? "POST" : "GET",
          headers: { Origin: origin, "CF-Connecting-IP": ip },
          body: data && JSON.stringify({ token: "human", ...data }),
        }),
        env,
      );
    try {
      await body(send, env);
    } finally {
      globalThis.fetch = realFetch;
    }
  });
}

check("a vote counts once per visitor", async (send) => {
  assert.equal((await send("/votes", { book: BOOKS[0] })).status, 201);
  assert.equal((await send("/votes", { book: BOOKS[0] })).status, 409);
  assert.equal((await send("/votes", { book: BOOKS[0] }, { ip: "192.0.2.2" })).status, 201);
  assert.deepEqual(await (await send("/votes")).json(), { [BOOKS[0]]: 2 });
});

check("one IPv6 network is one visitor", async (send) => {
  assert.equal((await send("/votes", { book: BOOKS[0] }, { ip: "2001:db8::1" })).status, 201);
  assert.equal((await send("/votes", { book: BOOKS[0] }, { ip: "2001:db8:0:0:ffff::2" })).status, 409);
  assert.equal((await send("/votes", { book: BOOKS[0] }, { ip: "2001:db8:0:1::1" })).status, 201);
});

check("bots, other sites and unknown books are refused", async (send, env) => {
  assert.equal((await send("/votes", { book: BOOKS[0], token: "bot" })).status, 403);
  assert.equal((await send("/votes", { book: BOOKS[0], token: undefined })).status, 403);
  assert.equal((await send("/suggestions", { isbn: DUNE, token: "bot" })).status, 403);
  assert.equal((await send("/votes", { book: BOOKS[0] }, { origin: "https://evil.example" })).status, 403);
  assert.equal((await send("/votes", { book: "not-a-listed-book" })).status, 404);
  assert.deepEqual(env.DB.rows("SELECT * FROM votes"), []);
  assert.deepEqual(env.DB.rows("SELECT * FROM suggestions"), []);
});

check("one visitor cannot vote for a whole shelf or flood suggestions", async (send) => {
  const votes = [];
  for (const book of BOOKS.slice(0, 31)) votes.push((await send("/votes", { book })).status);
  assert.deepEqual(votes, [...Array(30).fill(201), 429]);
  const suggestions = [];
  for (let i = 0; i < 6; i++) suggestions.push((await send("/suggestions", { isbn: DUNE })).status);
  assert.deepEqual(suggestions, [...Array(5).fill(201), 429]);
});

check("a suggestion is stored with the title from Open Library and is never public", async (send, env) => {
  assert.equal((await send("/suggestions", { isbn: "978-0-441-17271-9" })).status, 201);
  assert.equal((await send("/suggestions", { isbn: "0441172717" })).status, 201);
  const row = { isbn: DUNE, title: "Dune [31m", author: "Frank Herbert, A. Guest" };
  assert.deepEqual(env.DB.rows("SELECT isbn, title, author FROM suggestions").map((found) => ({ ...found })), [row, row]);
  assert.equal((await send("/suggestions")).status, 404);
  assert.doesNotMatch(await (await send("/votes")).text(), /Dune/);
});

check("an ISBN that is wrong or belongs to no known book is refused", async (send, env) => {
  for (const isbn of ["prova", "", undefined, "9780441172718", "0441172718", "1234567890128"]) {
    assert.equal((await send("/suggestions", { isbn })).status, 400, String(isbn));
  }
  assert.equal((await send("/suggestions", { isbn: UNLISTED })).status, 404);
  assert.deepEqual(env.DB.rows("SELECT * FROM suggestions"), []);
});

check("an ISBN-10 that ends in X is accepted", async (send) => {
  assert.equal((await send("/suggestions", { isbn: "080442957X" })).status, 404);
});

check("no raw IP address is stored", async (send, env) => {
  await send("/votes", { book: BOOKS[0] });
  await send("/suggestions", { isbn: DUNE });
  assert.doesNotMatch(JSON.stringify([env.DB.rows("SELECT * FROM votes"), env.DB.rows("SELECT * FROM suggestions")]), /192\.0\.2/);
});

Deno.test("the Worker accepts exactly the books that carry a vote id on the page", () => {
  const page = Deno.readTextFileSync(new URL("../to-read.html", import.meta.url));
  assert.deepEqual([...page.matchAll(/ data-id="([^"]+)"/g)].map((match) => match[1]), BOOKS);
});
