/** Count votes for to-read books and store private suggestions, refusing bots and repeat votes. */
import BOOKS from "./books.js";

const VOTES_PER_DAY = 30;
const SUGGESTIONS_PER_DAY = 5;
const MAX_TEXT = 200;

/** Cut an IPv6 address to its /64, because one home can use every address inside it. */
function network(ip) {
  if (!ip.includes(":")) return ip;
  const [head, tail] = ip.split("::").map((part) => part.split(":").filter(Boolean));
  const groups = tail ? [...head, ...Array(8 - head.length - tail.length).fill("0"), ...tail] : head;
  return groups.slice(0, 4).map((group) => parseInt(group, 16)).join(":");
}

/** Turn an address into a keyed hash, so the database never holds an IP address. */
async function visitorId(ip, secret) {
  const encode = (text) => new TextEncoder().encode(text);
  const key = await crypto.subtle.importKey("raw", encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const hash = await crypto.subtle.sign("HMAC", key, encode(network(ip)));
  return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

/** Ask Cloudflare Turnstile if the token came from a real browser. */
async function isHuman(token, secret) {
  if (typeof token !== "string" || !token) return false;
  const reply = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", {
    method: "POST",
    body: new URLSearchParams({ secret, response: token }),
  });
  return (await reply.json()).success === true;
}

/** Replace control characters and cut long text, so a suggestion is safe to print in a terminal. */
function clean(text) {
  return String(text ?? "").replace(/[\p{Cc}\p{Cf}\s]+/gu, " ").trim().slice(0, MAX_TEXT);
}

/** Return the last digit that makes twelve digits a valid ISBN-13. */
function checkDigit(twelve) {
  const sum = [...twelve].reduce((total, digit, i) => total + digit * (i % 2 ? 3 : 1), 0);
  return String((10 - (sum % 10)) % 10);
}

/** Return the ISBN-13 for a valid ISBN-10 or ISBN-13, or null when the number has a mistake. */
function isbn13(text) {
  const code = String(text ?? "").replace(/[\s\p{Pd}]/gu, "").toUpperCase();
  if (/^97[89]\d{10}$/.test(code)) return checkDigit(code.slice(0, 12)) === code[12] ? code : null;
  if (!/^\d{9}[\dX]$/.test(code)) return null;
  const sum = [...code].reduce((total, digit, i) => total + (digit === "X" ? 10 : digit) * (10 - i), 0);
  const twelve = `978${code.slice(0, 9)}`;
  return sum % 11 === 0 ? twelve + checkDigit(twelve) : null;
}

/** Find the book on Open Library, so the stored title and author never come from the visitor. */
async function findBook(isbn) {
  const reply = await fetch(`https://openlibrary.org/search.json?isbn=${isbn}&fields=title,author_name&limit=1`, {
    headers: { "User-Agent": "book-suggestions" },
    signal: AbortSignal.timeout(10000),
  });
  if (!reply.ok) throw new Error(`Open Library replied ${reply.status}`);
  const [book] = (await reply.json()).docs;
  return book && { title: clean(book.title), author: clean(book.author_name?.join(", ")) };
}

async function countVotes(db) {
  const { results } = await db.prepare("SELECT book, COUNT(*) AS votes FROM votes GROUP BY book").all();
  return [200, Object.fromEntries(results.map((row) => [row.book, row.votes]))];
}

async function vote(db, book, visitor, day) {
  const added = await db
    .prepare(
      `INSERT INTO votes (book, visitor, day) SELECT ?1, ?2, ?3
       WHERE (SELECT COUNT(*) FROM votes WHERE visitor = ?2 AND day = ?3) < ?4
       ON CONFLICT DO NOTHING`,
    )
    .bind(book, visitor, day, VOTES_PER_DAY)
    .run();
  if (added.meta.changes) return [201, {}];
  const repeat = await db.prepare("SELECT 1 FROM votes WHERE book = ?1 AND visitor = ?2").bind(book, visitor).first();
  return repeat
    ? [409, { error: "You already voted for this book." }]
    : [429, { error: "That is enough votes for today. Come back tomorrow." }];
}

async function suggest(db, isbn, visitor, day) {
  const book = await findBook(isbn);
  if (!book) return [404, { error: "I cannot find a book with this ISBN. Check the number." }];
  const added = await db
    .prepare(
      `INSERT INTO suggestions (isbn, title, author, visitor, day) SELECT ?1, ?2, ?3, ?4, ?5
       WHERE (SELECT COUNT(*) FROM suggestions WHERE visitor = ?4 AND day = ?5) < ?6`,
    )
    .bind(isbn, book.title, book.author, visitor, day, SUGGESTIONS_PER_DAY)
    .run();
  return added.meta.changes ? [201, {}] : [429, { error: "That is enough suggestions for today. Come back tomorrow." }];
}

/** Return a status and a JSON body. Input is checked before Turnstile, so a typing error does not spend the token. */
async function handle(request, env) {
  const { pathname } = new URL(request.url);
  if (request.method === "GET" && pathname === "/votes") return countVotes(env.DB);
  if (request.method !== "POST" || !["/votes", "/suggestions"].includes(pathname)) return [404, { error: "Not found." }];

  const ip = request.headers.get("CF-Connecting-IP");
  if (!ip || request.headers.get("Origin") !== env.SITE_ORIGIN) return [403, { error: "Refused." }];
  const body = (await request.json().catch(() => null)) ?? {};
  const isbn = isbn13(body.isbn);
  if (pathname === "/votes" && !BOOKS.includes(body.book)) return [404, { error: "This book is not on the list." }];
  if (pathname === "/suggestions" && !isbn) return [400, { error: "This is not a valid ISBN. Check the number." }];
  if (!(await isHuman(body.token, env.TURNSTILE_SECRET))) return [403, { error: "The spam check failed. Try again." }];

  const visitor = await visitorId(ip, env.VOTER_SECRET);
  const day = new Date().toISOString().slice(0, 10);
  return pathname === "/votes" ? vote(env.DB, body.book, visitor, day) : suggest(env.DB, isbn, visitor, day);
}

export default {
  async fetch(request, env) {
    const headers = { "Access-Control-Allow-Origin": env.SITE_ORIGIN, "Access-Control-Allow-Headers": "Content-Type" };
    if (request.method === "OPTIONS") return new Response(null, { status: 204, headers });
    const [status, body] = await handle(request, env);
    return Response.json(body, { status, headers });
  },
};
