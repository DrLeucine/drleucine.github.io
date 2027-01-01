"""Check what the book pages and the home page show. Run: uv run --with pytest --with pyyaml pytest scripts"""

from pathlib import Path

import build_books as bb
import pytest

HOME = f'<section id="writing">mine</section>\n{bb.START}\nold\n{bb.END}\n<section id="contact">mine too</section>\n'


def book(title: str, group: str, score: int | None = None) -> bb.Book:
    return bb.Book(title, "Someone", "https://x.test/c.jpg", "Fiction", "", score, "", False, 0, group)


READ = [book(f"Read {n}", bb.READ, 10 - n) for n in range(4)]
NEXT = [book("Queued", bb.NEXT)]


def reading(count: int) -> list[bb.Book]:
    return [book(f"Open {n}", bb.READING) for n in range(1, count + 1)]


def test_home_changes_only_between_its_markers():
    page = bb.render_home(HOME, READ, reading(1) + NEXT)
    assert page.startswith('<section id="writing">mine</section>\n') and page.endswith('<section id="contact">mine too</section>\n')
    assert "old" not in page and page.count(bb.START) == page.count(bb.END) == 1
    assert "Open 1" in page and "Read 2" in page and "Read 3" not in page
    assert bb.render_home(page, READ, reading(1) + NEXT) == page


def test_home_shows_what_is_next_when_nothing_is_open():
    page = bb.render_home(HOME, READ, NEXT)
    assert "Next up" in page and "Queued" in page and "Reading now" not in page


def test_home_leaves_out_an_empty_block():
    page = bb.render_home(HOME, READ, [])
    assert "Next up" not in page and "Reading now" not in page and 'class="lead' not in page
    assert "Highest rated" in page and "Read 0" in page


def test_five_open_books_fit_and_a_sixth_stays_in_the_list():
    unread = reading(6) + NEXT
    home, page = bb.render_home(HOME, READ, unread), bb.render("unread", READ, unread)
    top, listed = page.split('id="groups"')
    assert all(f"Open {n}" in home and f"Open {n}" in top and f"<h3>Open {n}</h3>" not in listed for n in range(1, 6))
    assert "Open 6" not in home and "Open 6" not in top and "<h3>Open 6</h3>" in listed
    assert "Want to read <span>2</span>" in page and "Books I want to read <span>2</span>" in home


@pytest.mark.parametrize("start", ["---\n---\n", "---\n\n---\n", "---\nauthor: x\n\n", "---\n"])
def test_note_text_is_never_read_as_properties(tmp_path: Path, start):
    note = tmp_path / "Note.md"
    note.write_text(f"{start}My thoughts\n\nTitle: PRIVATE\ntags: [book]\nGrade: 9/10\n\n---\nmore\n", encoding="utf-8")
    assert "PRIVATE" not in str(bb.frontmatter(note)) and bb.load_book(note) is None


def test_a_space_after_the_closing_line_does_not_lose_a_book(tmp_path: Path):
    note = tmp_path / "Note.md"
    note.write_text("---\ntags: [book]\nGrade: 9/10\n--- \nMy thoughts\n", encoding="utf-8")
    assert bb.load_book(note).score == 9


def test_only_the_want_to_read_page_can_sort_by_votes():
    button = 'data-by="votes"'
    read, unread = bb.render("read", [], []), bb.render("unread", [], [])
    assert button not in read and button in unread
    assert 'aria-label="Arrange books" hidden>' in unread, "stays hidden until the vote service answers"
