# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Review book suggestions, then rebuild and publish the book pages, asking before each change."""

import argparse
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from http.client import HTTPException
from pathlib import Path
from urllib.request import Request, urlopen

import yaml
from build_books import SITE, VAULT, load_library, slug

GENERATED = ["books.html", "to-read.html", "index.html", "worker/books.js"]
MOST = 20  # questions per run, so a flood of suggestions cannot take all evening
# Letters and marks that Unicode says to show as nothing, which could hide text from the reader.
HIDDEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")
# This repository is public, so the rules for unwanted books stay in a file outside it.
RULES = Path.home() / ".config" / "book-suggestions.yml"
WRANGLER = ["npx", "--yes", "wrangler@4.177.0"]
# Homebrew's Node comes first, because wrangler does not run on the older one from CCP4.
ENV = {**os.environ, "PATH": f"/opt/homebrew/bin:{os.environ['PATH']}"}


def ask(question: str) -> bool:
    """Treat everything except a clear yes as a no."""
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def git(*args: str) -> str:
    """Run git in the site folder and stop the script if it fails."""
    return subprocess.run(["git", *args], cwd=SITE, check=True, stdout=subprocess.PIPE, text=True).stdout


def database(sql: str) -> list[dict]:
    """Run one command on the live suggestion database."""
    command = [*WRANGLER, "d1", "execute", "drleucine-books", "--remote", "--json", "--command", sql]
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
    return re.sub(r"\s+", " ", re.sub(r"-{2,}", "-", kept)).strip(" .-")[:120].strip()


def look_up(isbn: str) -> tuple[int, list[str]]:
    """Ask Open Library how many people want to read a book and what it is about, to spot joke books and silly genres."""
    url = f"https://openlibrary.org/search.json?isbn={isbn}&fields=readinglog_count,subject&limit=1"
    with urlopen(Request(url, headers={"User-Agent": "book-suggestions"}), timeout=10) as reply:
        books = json.load(reply)["docs"]
    return (int(books[0].get("readinglog_count", 0)), books[0].get("subject", [])) if books else (0, [])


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
    if ask(f"Add {title}, by {author or 'an unknown author'}? ISBN {isbn}, suggested by {by}."):
        add_note(library, isbn, title, author)


def review_suggestions(vault: Path) -> None:
    """Drop unwanted books, ask about the rest, and remember every answer so it is asked only once."""
    rules = yaml.safe_load(RULES.read_text(encoding="utf-8"))
    blocked, genres = rules["blocked"], rules["genres"]
    rows = database(
        "SELECT isbn, title, author, COUNT(DISTINCT visitor) AS people FROM suggestions "
        "WHERE isbn != '' GROUP BY isbn HAVING MAX(decided) = 0 ORDER BY people DESC"
    )
    known = {book.slug for books in load_library(vault) for book in books}
    decided, silly, asked = [], [], 0
    for place, row in enumerate(rows):
        if asked + len(silly) == MOST:
            print(f"{len(rows) - place} more suggestions wait. Run this again to see them.")
            break
        isbn, title, author = str(row["isbn"]), clean(row["title"]), clean(row["author"])
        if not re.fullmatch(r"97[89][0-9]{10}", isbn) or not slug(title):
            print(f"Skipped a suggestion that is not a normal book: {clean(isbn)}")
            continue
        if slug(title) in known:
            print(f"{title} is already in your vault.")
        elif mentions(title, blocked):
            print(f"Dropped {title}: it is on your block list.")
        else:
            try:
                count, subjects = look_up(isbn)
                is_silly = any(mentions(subject, genres) for subject in subjects)
            except (OSError, HTTPException, ValueError, LookupError, TypeError):
                print(f"Open Library does not answer. {len(rows) - place} more suggestions wait. Run this again later.")
                break
            if count < rules["readers"]:
                print(f"Dropped {title}: it has too few readers ({count}). ISBN {isbn}.")
            elif is_silly:
                silly.append((isbn, title, author, row["people"]))
            else:
                asked += 1
                offer(vault / "4. Books", isbn, title, author, row["people"])
        decided.append(isbn)
    if silly:
        names = ", ".join(title for _, title, _, _ in silly)
        if input(f"These look silly: {names}. Drop them all? [Y/n] ").strip().lower() in ("n", "no"):
            for book in silly:
                offer(vault / "4. Books", *book)
    if decided:
        isbns = ", ".join(f"'{isbn}'" for isbn in decided)
        database(f"UPDATE suggestions SET decided = 1 WHERE isbn IN ({isbns})")
    print(f"{len(decided)} suggestions reviewed.")


def titles(page: str) -> set[str]:
    """List the books on a built page."""
    return {html.unescape(title) for title in re.findall(r"<h3>(.*?)</h3>", (SITE / page).read_text(encoding="utf-8"))}


def rebuild(vault: Path) -> bool:
    """Rebuild the pages and show what changed for visitors."""
    before = {page: titles(page) for page in GENERATED[:2]}
    subprocess.run([sys.executable, SITE / "scripts" / "build_books.py", "--vault", vault], check=True)
    if not git("status", "--porcelain", *GENERATED):
        return False
    for page, old in before.items():
        new = titles(page)
        for sign, changed in (("+", new - old), ("-", old - new)):
            for title in sorted(changed):
                print(f"  {page} {sign} {title}")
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
        subprocess.run([*WRANGLER, "deploy"], cwd=folder, env=ENV, check=True)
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
        elif ask("Publish these changes to your website?"):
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
