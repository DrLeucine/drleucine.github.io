# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml==6.0.5"]
# ///
"""Build books.html and to-read.html from the vault, reading note frontmatter only so no note text is published."""

import argparse
import itertools
import json
import re
import sys
import unicodedata
from dataclasses import dataclass
from html import escape
from pathlib import Path

import yaml

SITE = Path(__file__).resolve().parent.parent
TEMPLATE = Path(__file__).with_name("books.template.html")
VAULT = Path.home() / "Documents" / "knowledgebase"

# Votes and suggestions stay off the page until both are set. Both are public values.
VOTES_API = "https://drleucine-books.drleucine.workers.dev"
TURNSTILE_SITE_KEY = "0x4AAAAAAHMPy1J5FTErk6L7"

# First match wins. A tag matches itself and anything nested under it, except
# that "=tag" matches only itself. Raw tags never reach the page.
SUBJECTS: dict[str, tuple[str, list[str]]] = {
    "fiction": ("Fiction", ["book/fiction", "book/scifi"]),
    "society": (
        "Power & society",
        ["history/politics", "law", "finance", "hacking", "social-media", "women"],
    ),
    "lives": ("Lives & history", ["book/biography", "book/memoir", "ww2", "=history"]),
    "craft": ("Making & writing", ["writing", "creativity", "cs/software", "obsidian"]),
    "science": ("Science & maths", ["physics", "maths", "bio", "cs", "science"]),
    "philosophy": ("Philosophy", ["philosophy", "religion"]),
    "mind": ("Minds", ["psychology", "consciousness"]),
    "other": ("Everything else", []),
}

# Subjects for notes whose tags do not say, keyed by file name.
SUBJECT_FIXES = {
    "Antifragile": "society",
    "Atomic Spy": "lives",
    "Exhalation": "fiction",
    "Range": "mind",
}

# Real titles for file names that had to drop punctuation.
TITLE_FIXES = {
    "2001 A Space Odyssey": "2001: A Space Odyssey",
    "Careless People A story of where I used to work": "Careless People",
    "Creativity Inc": "Creativity, Inc.",
    "Do Androids Dream Of Electric Sheep Vol 1": "Do Androids Dream of Electric Sheep?",
    "Double Helix": "The Double Helix",
    "Genes Peoples and Languages": "Genes, Peoples, and Languages",
    "Incompleteness The Proof and Paradox of Kurt Gödel (Great Discoveries)": "Incompleteness: The Proof and Paradox of Kurt Gödel",
    "Quantum Mechanics The Theoretical Minimum": "Quantum Mechanics: The Theoretical Minimum",
    "Surely You're Joking Mr Feynman": "Surely You're Joking, Mr. Feynman!",
    "What is Life": "What Is Life?",
}

# ISBNs for notes with no cover link, or one that shows a bare title page or a cropped cover.
COVER_FIXES = {
    "A Psalm for the Wild-Built": "9781250236210",
    "Cat's Cradle": "9780385333481",
    "Clean Code": "9780132350884",
    "Convenience Store Woman": "9780802128256",
    "Dark Matter": "9781101904220",
    "How To Win Friends And Influence People": "9780671723651",
    "Influence": "9780688128166",
    "Lord of the Flies": "9780399501487",
    "Napoleon's Buttons": "9781585423316",
    "On Writing Well": "9780060891541",
    "Slaughterhouse-Five": "9780385333849",
    "The Curious Incident of the Dog in the Night-Time": "9781400032716",
    "The Periodic Table": "9780805210415",
    "Uncle Petros and Goldbach's Conjecture": "9781582341286",
}

# ISBNs where Google has no real cover but Open Library does. Keep this short:
# Open Library allows each visitor 100 covers per five minutes.
OPEN_LIBRARY = {
    "9780137909100",  # Code
    "9780345371980",  # Last Chance to See
    "9780375704048",  # Uncle Tungsten
    "9780385333481",  # Cat's Cradle
    "9780385333849",  # Slaughterhouse-Five
    "9780385474542",  # Things Fall Apart
    "9780385494786",  # Into Thin Air
    "9780399501487",  # Lord of the Flies
    "9780449213940",  # All Quiet on the Western Front
    "9780805210415",  # The Periodic Table
    "9781400032716",  # The Curious Incident of the Dog in the Night-Time
    "9781585423316",  # Napoleon's Buttons
}

READ, READING, NEXT = "Highest rated first", "Reading now", "Next up"
# Covers that fit in one row at the top of the book pages and on the home page.
ROW = 5
START, END = "<!-- books:start, written by scripts/build_books.py -->", "<!-- books:end -->"


def slug(title: str) -> str:
    """Reduce a title to plain letters, digits and hyphens, so spelling details do not matter."""
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.replace("'", "").lower()).strip("-")


@dataclass
class Book:
    title: str
    author: str
    cover: str
    subject: str
    kind: str
    score: int | None
    finished: str
    gave_up: bool
    order: int
    group: str

    @property
    def slug(self) -> str:
        """Return a plain key for spotting the same book in two folders."""
        return slug(self.title)

    @property
    def votable(self) -> bool:
        """Allow votes only on books not started, because a vote cannot change the others."""
        return self.score is None and self.group != READING


def frontmatter(path: Path) -> dict:
    """Parse the YAML block only, so the note body never enters the build."""
    first, *lines = path.read_text(encoding="utf-8").split("\n")
    # An empty line means that the block was never closed, so what follows is the note itself.
    block = list(itertools.takewhile(lambda line: line.strip() not in ("", "---"), lines))
    closed = "".join(lines[len(block) :][:1]).rstrip() == "---"
    return (yaml.safe_load("\n".join(block)) or {}) if first == "---" and closed else {}


def isbn_cover(isbn: str) -> str:
    """Link a cover by ISBN from Google, or from Open Library when Google has no real one."""
    if isbn in OPEN_LIBRARY:
        return f"https://covers.openlibrary.org/b/isbn/{isbn}-L.jpg?default=false"
    return f"https://books.google.com/books/content?vid=ISBN{isbn}&printsec=frontcover&img=1&zoom=1&fife=w400"


def cover_url(link: str) -> str:
    """Ask for https, and from Google Books a sharp cover without the fake page curl."""
    link = link.replace("http://", "https://", 1)
    if link.startswith("https://books.google.com/"):
        link = link.replace("&edge=curl", "") + "&fife=w400"
    isbn = re.match(r"https://covers\.openlibrary\.org/b/isbn/(\d+)", link)
    return isbn_cover(isbn[1]) if isbn else link


def subject_for(name: str, tags: set[str]) -> str:
    """Reduce private tags to one broad public subject."""
    if name in SUBJECT_FIXES:
        return SUBJECT_FIXES[name]
    for key, (_, wanted) in SUBJECTS.items():
        for want in wanted:
            exact = want.lstrip("=")
            if exact in tags or (want == exact and any(t.startswith(f"{exact}/") for t in tags)):
                return key
    return "other"


def load_book(path: Path) -> Book | None:
    """Turn a note into a Book, or None when it is neither graded nor queued."""
    meta = frontmatter(path)
    tags = {str(tag).lstrip("#") for tag in meta.get("tags") or []}
    status = meta.get("Status")
    if "book" not in tags or status not in (None, "suggested"):
        return None

    score = None
    if meta.get("Grade"):
        grade = re.fullmatch(r"(\d+)/10", str(meta["Grade"]).strip())
        if not grade or int(grade[1]) > 10:
            sys.exit(f"{path.name}: Grade must look like 8/10, got {meta['Grade']!r}")
        score = int(grade[1])

    subject = meta.get("Shelf") or SUBJECTS[subject_for(path.stem, tags)][0]
    queue = meta.get("Queue")
    if score is not None:
        group = READ
    elif "reading" in tags:
        group = READING
    elif queue:
        group = NEXT
    elif "wanttoread" in tags or status == "suggested":
        group = subject
    else:
        return None

    return Book(
        title=str(meta.get("Title") or TITLE_FIXES.get(path.stem, path.stem)),
        author=str(meta.get("Author") or "Unknown"),
        cover=isbn_cover(COVER_FIXES[path.stem])
        if path.stem in COVER_FIXES
        else cover_url(str(meta.get("Cover") or meta.get("cover") or "")),
        subject=subject,
        kind=str(meta.get("Format") or "").replace("Non-fiction", ""),
        score=score,
        finished=str(meta.get("Date") or ""),
        gave_up="dnf" in tags,
        # Suggestions follow the front table's order, after books tagged by hand.
        order=queue or meta.get("Priority") or (99 if status else 0),
        group=group,
    )


def load_library(vault: Path) -> tuple[list[Book], list[Book]]:
    """Return read and unread books, each in the order the page shows them."""
    library = vault / "4. Books"
    if not library.is_dir():
        sys.exit(f"No book notes at {library}. Pass the vault with --vault.")
    paths = [*library.glob("*.md"), *(vault / "Archive/Book Recommendations/Shelf").glob("*.md")]
    books: dict[str, Book] = {}
    for path in sorted(paths, key=lambda p: (p.parent != library, p.name)):
        book = load_book(path)
        if book:
            books.setdefault(book.slug, book)
        elif path.parent == library:
            print(f"skipped {path.name}: no grade, queue number or reading tag")

    read = [b for b in books.values() if b.score is not None]
    read.sort(key=lambda b: b.finished, reverse=True)
    read.sort(key=lambda b: b.score, reverse=True)
    unread = [b for b in books.values() if b.score is None]
    unread.sort(key=lambda b: (b.group != READING, b.group != NEXT, b.group, b.order, b.title))
    return read, unread


def cover(book: Book) -> str:
    """Render a cover over its title, which shows when the picture does not load."""
    image = (
        f'<img src="{escape(book.cover)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">'
        if book.cover.startswith("https://")
        else ""
    )
    return f'<div class="cover"><span aria-hidden="true">{escape(book.title)}</span>{image}</div>'


def stars(book: Book) -> str:
    """Render a score as stars, or nothing for an unread book."""
    if book.score is None:
        return ""
    return f'<span class="stars" role="img" aria-label="{book.score / 2:g} out of 5 stars" style="--score:{book.score}"></span>'


def card(book: Book) -> str:
    """Render one book as a cover with its title, author and star rating."""
    note = '<span class="note">Did not finish</span>' if book.gave_up else ""
    data = {
        "subject": book.subject,
        "kind": book.kind,
        "group": book.group,
    }
    if book.votable:
        data["id"] = book.slug
    attrs = "".join(f' data-{key}="{escape(str(value))}"' for key, value in data.items())
    return (
        f'<li class="book"{attrs}>{cover(book)}'
        f'<h3>{escape(book.title)}</h3><p class="author">{escape(book.author)}</p>{stars(book)}{note}</li>'
    )


def open_now(unread: list[Book]) -> tuple[list[Book], list[Book]]:
    """Split off the open books that fit in the top row; any others stay in the list."""
    top = [b for b in unread if b.group == READING][:ROW]
    return top, [b for b in unread if b not in top]


def opening(books: list[Book]) -> str:
    """Render the open books as covers only, with their names on hover and for screen readers."""
    if not books:
        return ""
    names = [escape(f"{book.title}, {book.author}") for book in books]
    row = "".join(f'<li title="{name}"><span class="sr">{name}</span>{cover(book)}</li>' for name, book in zip(names, books))
    return f'<section class="reading" aria-labelledby="reading-title"><h2 id="reading-title">{READING}</h2><ul>{row}</ul></section>'


def small(book: Book) -> str:
    """Render one book for the home page."""
    return (
        f'<li>{cover(book)}<div><span class="book-title">{escape(book.title)}</span>'
        f'<span class="book-author">{escape(book.author)}</span>{stars(book)}</div></li>'
    )


def render_home(page: str, read: list[Book], unread: list[Book]) -> str:
    """Fill the Books section between its markers, leaving the rest of the handwritten page alone."""
    before, rest = page.split(START)
    _, after = rest.split(END)
    top, waiting = open_now(unread)
    lead = top or [b for b in unread if b.group == NEXT][:ROW]
    size = "" if 0 < len(lead) < 3 else " many"
    left = f"""
          <div>
            <h3>{READING if top else NEXT}</h3>
            <ul class="lead{" five" if len(lead) == ROW else ""}">{"".join(map(small, lead))}</ul>
          </div>"""
    return f"""{before}{START}
        <div class="shelf{size}">{left if lead else ""}
          <div>
            <h3>Highest rated</h3>
            <ul class="rated">{"".join(map(small, read[:3]))}</ul>
          </div>
        </div>
        <div class="book-links">
          <a class="btn secondary" href="books.html">Books I've read <span>{len(read)}</span></a>
          <a class="btn secondary" href="to-read.html">Books I want to read <span>{len(waiting)}</span></a>
        </div>
        {END}{after}"""


def group(label: str, books: list[Book]) -> str:
    """Render one labelled grid, matching the markup the page script builds."""
    cards = "\n".join(map(card, books))
    return (
        f'<section class="group"><h2>{escape(label)} <span class="n">{len(books)}</span></h2>\n'
        f'<ul class="grid">\n{cards}\n</ul></section>'
    )


def render(page: str, read: list[Book], unread: list[Book]) -> str:
    """Fill the shared template for one page."""
    on_read = page == "read"
    top, waiting = open_now(unread)
    shown = read if on_read else waiting
    groups = [group(name, [b for b in shown if b.group == name]) for name in dict.fromkeys(b.group for b in shown)]
    ways = [("group", "Score"), ("subject", "Subject")] if on_read else [("group", "Shelf"), ("votes", "Most votes")]
    buttons = "".join(
        f'<button type="button" data-by="{key}" aria-pressed="{str(key == "group").lower()}">{label}</button>'
        for key, label in ways
    )
    hidden = "" if on_read else " hidden"  # the page shows it once it has the votes
    arrange = f'<div class="arrange" role="group" aria-label="Arrange books"{hidden}><span>Arrange by</span>{buttons}</div>'
    values = {
        "FILE": "books.html" if on_read else "to-read.html",
        "TITLE": "Books I've read" if on_read else "Books I want to read",
        "READ_COUNT": str(len(read)),
        "UNREAD_COUNT": str(len(waiting)),
        "READ_CURRENT": ' aria-current="page"' if on_read else "",
        "UNREAD_CURRENT": "" if on_read else ' aria-current="page"',
        "SEARCH": "Search books I've read" if on_read else "Search books I want to read",
        "READING": opening(top),
        "PLATE": "ANTIBODY_1IGY" if on_read else "TCR_1AO7",
        "ARRANGE": arrange,
        "GROUPS": "\n".join(groups),
        "VOTES_API": "" if on_read else escape(VOTES_API),
        "SITE_KEY": "" if on_read else escape(TURNSTILE_SITE_KEY),
    }
    return re.sub(r"\{\{(\w+)\}\}", lambda m: values[m[1]], TEMPLATE.read_text(encoding="utf-8"))


def main() -> None:
    """Write both pages, the Books section of index.html, and the list of books the vote Worker accepts."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=VAULT)
    read, unread = load_library(parser.parse_args().vault)
    for page, name in (("read", "books.html"), ("unread", "to-read.html")):
        (SITE / name).write_text(render(page, read, unread), encoding="utf-8")
    home = SITE / "index.html"
    home.write_text(render_home(home.read_text(encoding="utf-8"), read, unread), encoding="utf-8")
    ids = json.dumps([book.slug for book in unread if book.votable], indent=2)
    (SITE / "worker" / "books.js").write_text(f"// Built by scripts/build_books.py.\nexport default {ids};\n", encoding="utf-8")
    print(f"books.html: {len(read)} read. to-read.html: {len(unread)} unread.")
    for book in [*read, *unread]:
        if book.subject == SUBJECTS["other"][0]:
            print(f"no subject for {book.title!r}: add a tag, or an entry in SUBJECT_FIXES")


if __name__ == "__main__":
    main()
