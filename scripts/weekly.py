# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml==6.0.5"]
# ///
"""Review book suggestions, then rebuild and publish the book pages, asking before each change."""

import argparse
import difflib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import termios
import unicodedata
from pathlib import Path
from urllib.request import Request, urlopen

import yaml
from build_books import SITE, VAULT, load_library, slug

GENERATED = ["books.html", "to-read.html", "index.html", "worker/books.js"]
MOST = 20  # questions per run, so a flood of suggestions cannot take all evening
MOST_LOOKUPS = 100  # books looked up per run, for the same reason
# Letters and marks that Unicode says to show as nothing, which could hide text from the reader.
HIDDEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")
# This repository is public, so the rules for unwanted books stay in a file outside it.
RULES = Path.home() / ".config" / "book-suggestions.yml"
WRANGLER = ["npx", "--yes", "wrangler@4.177.0"]
CONFIG = ["--config", "wrangler.toml"]  # named, because wrangler would prefer a stray wrangler.json
# Homebrew's Node comes first, because wrangler does not run on the older one from CCP4.
ENV = {**os.environ, "PATH": f"/opt/homebrew/bin:{os.environ['PATH']}"}


def answer(question: str) -> str:
    """Read an answer, forgetting keys pressed before the question was on the screen."""
    if sys.stdin.isatty():
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    return input(question).strip().lower()


def ask(question: str) -> bool:
    """Treat everything except a clear yes as a no."""
    return answer(f"{question} [y/N] ") in ("y", "yes")


def git(*args: str) -> str:
    """Run git in the site folder and stop the script if it fails."""
    return subprocess.run(["git", *args], cwd=SITE, check=True, stdout=subprocess.PIPE, text=True).stdout


def database(sql: str) -> list[dict]:
    """Run one command on the live suggestion database."""
    command = [*WRANGLER, "d1", "execute", "drleucine-books", *CONFIG, "--remote", "--json", "--command", sql]
    reply = subprocess.run(command, cwd=SITE / "worker", env=ENV, check=True, stdout=subprocess.PIPE, text=True).stdout
    return json.loads(reply[reply.index("[") :])[0]["results"]


def clean(text: str) -> str:
    """Keep only letters, digits and plain punctuation, because vault plugins can run code found in a note."""
    kept, marks = "", 0
    for c in unicodedata.normalize("NFC", HIDDEN.sub("", str(text))):
        kind = unicodedata.category(c)[0]
        marks = marks + 1 if kind == "M" else 0
        # macOS refuses a file name with a long pile of accents on one letter.
        if marks <= 4:
            kept += c if kind in "LMN" or c in ".,:;!?&'’()-" else " "
    # A space after each colon, because Obsidian opens "https:evil.com" as a link and reads "key::" as a field.
    kept = re.sub(r":(?=\S)", ": ", re.sub(r"-{2,}", "-", kept))
    return re.sub(r"\s+", " ", kept).strip(" .-")[:120].strip()


def fetch(url: str, **headers: str) -> dict:
    """Read one JSON reply, cut at a megabyte so a broken service cannot fill the memory."""
    with urlopen(Request(url, headers={"User-Agent": "book-suggestions", **headers}), timeout=10) as reply:
        return json.loads(reply.read(1_000_000))


def look_up(isbn: str) -> tuple[int, list[str]]:
    """Ask Open Library how many people want to read a book and what it is about, to spot joke books and silly genres."""
    books = fetch(f"https://openlibrary.org/search.json?isbn={isbn}&fields=readinglog_count,subject&limit=1")["docs"]
    return (int(books[0].get("readinglog_count", 0)), books[0].get("subject", [])) if books else (0, [])


def google_key() -> str:
    """Read the Google Books key from the Keychain, so it is never in a file, this public repository or a printed command."""
    found = subprocess.run(["security", "find-generic-password", "-s", "google-books", "-w"], check=False, capture_output=True, text=True)
    if not (key := found.stdout.strip()):
        sys.exit("Save your Google Books key first: security add-generic-password -s google-books -a books -w")
    return key


def confirm(isbn: str, key: str) -> tuple[str, str]:
    """Take title and author from Google Books, because anyone can write a message into the ones on Open Library."""
    fields = "items/volumeInfo(title,authors,industryIdentifiers)"
    url = f"https://www.googleapis.com/books/v1/volumes?q=isbn:{isbn}&maxResults=5&fields={fields}"
    for item in fetch(url, **{"X-Goog-Api-Key": key}).get("items", []):
        book = item["volumeInfo"]
        # Google matched the ISBN itself, but its library scans list no ISBN at all.
        isbns = [number["identifier"] for number in book.get("industryIdentifiers", []) if number["type"] != "OTHER"]
        if isbn in isbns or not isbns:
            return book["title"], ", ".join(book.get("authors", []))
    return "", ""


def mentions(text: str, phrases: list) -> bool:
    """Find a phrase as whole words, so a rule for "art" leaves "Party" alone."""
    return any(f"-{slug(str(phrase))}-" in f"-{slug(text)}-" for phrase in phrases)


def add_note(library: Path, isbn: str, title: str, author: str) -> None:
    """Create a to-read note with properties only, and never replace a note that exists."""
    properties = {
        "Title": title,
        "Cover": f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg",
        "Author": author,
        "Date": None,
        "tags": ["book", "wanttoread"],
        "Grade": None,
        "Links": None,
        "Shelf": None,
    }
    path = library / f"{clean(title.replace(':', ''))}.md"
    try:
        with path.open("x", encoding="utf-8") as note:
            note.write(f"---\n{yaml.safe_dump(properties, allow_unicode=True, sort_keys=False, width=1000)}---\n")
    except FileExistsError:
        print(f"  A note called {path.name} exists. I did not change it.")
    else:
        print(f"  Added {path.name}. Choose its Shelf in Obsidian.")


def offer(library: Path, isbn: str, title: str, author: str, people: int) -> None:
    """Ask about one book, and add its note only after a yes."""
    by = "1 person" if people == 1 else f"{people} people"
    # One line each, so a title cannot pass for the rest of the question.
    if ask(f"\n  Title:  {title}\n  Author: {author or 'unknown'}\n  ISBN:   {isbn}, suggested by {by}\nAdd this book?"):
        add_note(library, isbn, title, author)


def review_suggestions(vault: Path) -> None:
    """Ask about the new suggestions, and remember every answer even when the script stops halfway."""
    rules = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    key = google_key()
    # Only the ISBN is used, because the stored title and author are text that a stranger could have written.
    rows = database(
        "SELECT isbn, COUNT(DISTINCT visitor) AS people FROM suggestions "
        "WHERE isbn != '' GROUP BY isbn HAVING MAX(decided) = 0 ORDER BY people DESC"
    )
    decided: list[str] = []
    try:
        sift(vault, rows, rules, key, decided)
    finally:
        if decided:
            isbns = ", ".join(f"'{isbn}'" for isbn in decided)
            database(f"UPDATE suggestions SET decided = 1 WHERE isbn IN ({isbns})")
        print(f"{len(decided)} suggestions reviewed.")


def sift(vault: Path, rows: list[dict], rules: dict, key: str, decided: list[str]) -> None:
    """Drop unwanted books, ask about the rest, and add each ISBN to the decided ones once it has an answer."""
    library = vault / "4. Books"
    known = {book.slug for books in load_library(vault) for book in books}
    silly, asked = [], 0
    for place, row in enumerate(rows):
        if asked + len(silly) == MOST or place == MOST_LOOKUPS:
            print(f"{len(rows) - place} more suggestions wait. Run this again to see them.")
            break
        isbn = str(row["isbn"])
        if not re.fullmatch(r"97[89][0-9]{10}", isbn):
            print(f"Skipped a suggestion that is not a normal book: {clean(isbn)}")
            continue
        try:
            count, subjects = look_up(isbn)
            title, author = map(clean, confirm(isbn, key))
            is_silly = any(mentions(subject, rules["genres"]) for subject in subjects)
        except Exception as problem:  # noqa: BLE001, any strange reply means the same: try again later
            print(f"A book service does not answer ({type(problem).__name__}). {len(rows) - place} more suggestions wait. Run this again later.")
            break
        if not slug(title):
            print(f"Dropped ISBN {isbn}: Google Books has no title for it that I can use.")
        elif count < rules["readers"]:
            print(f"Dropped {title}: it has too few readers ({count}). ISBN {isbn}.")
        elif slug(title) in known:
            print(f"{title} is already in your vault.")
        elif mentions(title, rules["blocked"]) or mentions(author, rules["blocked"]):
            print(f"Dropped {title}: it is on your block list. ISBN {isbn}.")
        elif is_silly:
            silly.append((isbn, title, author, row["people"]))
            continue
        else:
            asked += 1
            offer(library, isbn, title, author, row["people"])
        decided.append(isbn)
    if silly:
        names = "\n".join(f"  {title}" for _, title, _, _ in silly)
        drop = answer(f"\nThese look silly:\n{names}\nDrop them all? [Y/n] ") in ("", "y", "yes")
        for book in silly:
            if not drop:
                offer(library, *book)
            decided.append(book[0])


# Page code that says nothing about a book. Every other attribute is shown, such as a rating or a link.
SILENT = "(?:class|style|loading|referrerpolicy|onerror|aria-hidden)="


def contents(page: str) -> list[str]:
    """List what a built page tells visitors, one book a line, with its links and labels."""
    lines = []
    for part in re.split(r"\n|(?=<li)", (SITE / page).read_text(encoding="utf-8")):
        words = [*re.findall(rf'\s(?!{SILENT})[a-z-]+="([^"]+)"', part), *re.split(r"<[^>]*>", part)]
        line = " | ".join(dict.fromkeys(html.unescape(word).strip() for word in words if word.strip()))
        lines.append("".join(c if c.isprintable() else "?" for c in line))
    return lines


def rebuild(vault: Path) -> bool:
    """Rebuild the pages and show everything that changed for visitors."""
    before = {page: contents(page) for page in GENERATED[:3]}
    subprocess.run([sys.executable, SITE / "scripts" / "build_books.py", "--vault", vault], check=True)
    if not git("status", "--porcelain", *GENERATED):
        return False
    for page, old in before.items():
        for line in list(difflib.unified_diff(old, contents(page), n=0, lineterm=""))[2:]:
            if not line.startswith("@@"):
                print(f"  {page} {line[0]} {line[1:]}")
    print(git("diff", "--stat", *GENERATED))
    return True


def snapshot() -> dict[str, str]:
    """Read the built files, to notice edits made by hand while a question waits."""
    return {name: (SITE / name).read_text(encoding="utf-8") for name in GENERATED}


def check_built(built: dict[str, str]) -> None:
    """Stop when anything except this build would go online."""
    check_site(*GENERATED)
    if snapshot() != built:
        sys.exit("A page was edited after the build. Commit your edit, then run this again.")


def publish(built: dict[str, str]) -> None:
    """Update the vote service first, so it accepts a new book before the page shows its button."""
    check_built(built)
    # Wrangler reads its files late, so it gets a copy that no later edit can reach.
    with tempfile.TemporaryDirectory() as folder:
        for name in ("worker.js", "wrangler.toml"):
            (Path(folder) / name).write_text(git("show", f"origin/master:worker/{name}"), encoding="utf-8")
        (Path(folder) / "books.js").write_text(built["worker/books.js"], encoding="utf-8")
        subprocess.run([*WRANGLER, "deploy", *CONFIG], cwd=folder, env=ENV, check=True)
    check_built(built)
    git("commit", "-S", "-m", "chore: update book lists", "--", *GENERATED)
    git("push", "origin", "master")
    print("Published. The site updates in about a minute.")


def check_site(*ignored: str) -> None:
    """Stop when publishing would include work other than the book lists."""
    # The slow step comes first, so an edit made during it is still seen below.
    git("fetch", "-q", "origin", "master")
    other = [".", *(f":(exclude){name}" for name in ignored)]
    unfinished = git("status", "--porcelain", "--untracked-files=no", "--", *other)
    if git("branch", "--show-current").strip() != "master" or unfinished:
        sys.exit("The website folder has unfinished work. Commit it, or switch to master, then run this again.")
    if waiting := git("log", "--format=%h %s", "origin/master..HEAD"):
        sys.exit(f"These commits are not online yet. Push them, then run this again:\n{waiting}")
    if git("log", "--format=%h", "HEAD..origin/master"):
        sys.exit("GitHub has newer commits. Pull them, then run this again.")


def main() -> None:
    """Run the three steps, leaving the website files as they were unless the changes are published."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=VAULT)
    vault = parser.parse_args().vault
    check_site()
    review_suggestions(vault)
    # The questions can wait for hours, and the rebuild must not mix with an edit made meanwhile.
    check_site()
    built: dict[str, str] = {}
    try:
        changed = rebuild(vault)
        built = snapshot()
        if not changed:
            print("The website is up to date.")
        elif ask("Publish these changes to your website, and update the vote service?"):
            publish(built)
        else:
            print("Nothing published.")
    finally:
        # index.html is handwritten around its book list, so an edit made since the build stays.
        now = snapshot()
        if mine := [name for name in GENERATED if built and now[name] != built[name]]:
            print(f"Kept your edits in {', '.join(mine)}.")
        if rest := [name for name in GENERATED if name not in mine]:
            git("restore", "--staged", "--worktree", *rest)


if __name__ == "__main__":
    main()
