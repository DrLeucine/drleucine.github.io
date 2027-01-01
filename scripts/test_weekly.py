"""Check that visitor suggestions reach the vault only after a yes, and never as code. Run: uv run --with pytest --with pyyaml pytest scripts"""

import json
import pty
import select
import sqlite3
import subprocess
import sys
from http.client import BadStatusLine, IncompleteRead
from io import BytesIO
from pathlib import Path
from urllib.request import Request

import pytest
import weekly
from build_books import SITE, frontmatter, load_book

DUNE = {"isbn": "9780441172719", "title": "Dune: Messiah", "author": "Frank Herbert", "people": 2}
ZERO = {"isbn": "9780140296471", "title": "Zero", "author": "Charles Seife", "people": 1}

REAL_LOOK_UP, REAL_CONFIRM = weekly.look_up, weekly.confirm


@pytest.fixture(autouse=True)
def rules(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use made-up filter rules, and make every book popular unless a test says otherwise."""
    path = tmp_path_factory.mktemp("rules") / "rules.yml"
    path.write_text("readers: 10\nblocked: [wug, My B**p Goes Zing, 1234]\ngenres: [blorbs, wug's tales]\n", encoding="utf-8")
    monkeypatch.setattr(weekly, "RULES", path)
    monkeypatch.setattr(weekly, "google_key", lambda: "secret-key")
    monkeypatch.setattr(weekly, "look_up", lambda isbn: (10, []))


@pytest.fixture
def vault(tmp_path: Path) -> Path:
    library = tmp_path / "4. Books"
    library.mkdir()
    (library / "Zero.md").write_text("---\ntags: [book]\nGrade: 9/10\n---\nmy own words\n", encoding="utf-8")
    return tmp_path


def review(vault: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict], answer: str) -> tuple[list[str], list[str]]:
    """Run one review against a fake database, and return the questions asked and the SQL sent."""
    asked, sent = [], []
    serve(monkeypatch, rows)
    monkeypatch.setattr(weekly, "database", lambda sql: sent.append(sql) or (rows if sql.startswith("SELECT") else []))
    monkeypatch.setattr("builtins.input", lambda question: asked.append(question) or answer)
    weekly.review_suggestions(vault)
    return asked, sent


def serve(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> None:
    """Let the fake Google Books know exactly these books."""
    books = {row["isbn"]: (row["title"], row["author"]) for row in rows}
    monkeypatch.setattr(weekly, "confirm", lambda isbn, key: books[isbn])


def notes(vault: Path) -> list[str]:
    return sorted(str(path.relative_to(vault)) for path in vault.rglob("*") if path.is_file())


def test_yes_adds_one_to_read_note(vault, monkeypatch):
    _, sent = review(vault, monkeypatch, [DUNE], "y")
    assert notes(vault) == ["4. Books/Dune Messiah.md", "4. Books/Zero.md"]
    book = load_book(vault / "4. Books/Dune Messiah.md")
    assert (book.title, book.author, book.score, book.votable) == ("Dune: Messiah", "Frank Herbert", None, True)
    assert DUNE["isbn"] in book.cover and DUNE["isbn"] in sent[-1]


def test_no_adds_nothing_and_is_remembered(vault, monkeypatch):
    _, sent = review(vault, monkeypatch, [DUNE], "")
    assert notes(vault) == ["4. Books/Zero.md"]
    assert sent[-1].startswith("UPDATE suggestions SET decided = 1") and DUNE["isbn"] in sent[-1]


def test_a_book_already_in_the_vault_is_not_asked_about(vault, monkeypatch):
    asked, _ = review(vault, monkeypatch, [ZERO], "y")
    assert asked == [] and notes(vault) == ["4. Books/Zero.md"]


def test_a_hostile_title_cannot_leave_the_folder_or_carry_code(vault, monkeypatch):
    bad = "../../.obsidian/x <%* tp.system.run() %> `$= dv.pages()` [[Link]] \x1b[31m\n---\n# ![](http://a.b)"
    asked, _ = review(vault, monkeypatch, [{**DUNE, "title": bad, "author": bad}], "y")
    (added,) = [name for name in notes(vault) if name != "4. Books/Zero.md"]
    assert added.startswith("4. Books/") and added.count("/") == 1 and not added.startswith("4. Books/.")
    text = (vault / added).read_text(encoding="utf-8")
    assert not any(mark in text + asked[0].replace("[y/N]", "") for mark in ("<", ">", "%", "`", "$", "[[", "\x1b", "#", "../"))
    assert text.count("---") == 2 and text.endswith("---\n")
    assert frontmatter(vault / added)["tags"] == ["book", "wanttoread"]


def test_an_existing_note_is_never_overwritten(vault, monkeypatch):
    mine = vault / "4. Books/Dune Messiah.md"
    mine.write_text("a draft with no properties\n", encoding="utf-8")
    review(vault, monkeypatch, [DUNE], "y")
    assert mine.read_text(encoding="utf-8") == "a draft with no properties\n"


def test_a_malformed_isbn_never_reaches_the_database_command(vault, monkeypatch):
    asked, sent = review(vault, monkeypatch, [{**DUNE, "isbn": "1'); DROP TABLE votes; --"}], "y")
    assert asked == [] and len(sent) == 1


def test_accents_written_as_separate_marks_are_kept(vault, monkeypatch):
    (vault / "4. Books/Les misérables.md").write_text("---\ntags: [book, wanttoread]\n---\n", encoding="utf-8")
    asked, _ = review(vault, monkeypatch, [{**DUNE, "title": "Les mise\u0301rables"}], "y")
    assert asked == []
    assert weekly.clean("हिन्दी") == "हिन्दी"


def test_a_pile_of_accents_still_gives_a_note(vault, monkeypatch):
    review(vault, monkeypatch, [{**DUNE, "title": "Good Book" + "\u0301" * 60}], "y")
    assert len(notes(vault)) == 2


def test_a_flood_of_suggestions_asks_twenty_questions_at_most(vault, monkeypatch, capsys):
    flood = [{**DUNE, "isbn": str(9780000000000 + n), "title": f"Book {n}"} for n in range(50)]
    owned = [{**ZERO, "isbn": str(9790000000000 + n)} for n in range(30)]
    asked, sent = review(vault, monkeypatch, owned + flood, "")
    assert len(asked) == 20
    assert "30 more suggestions wait" in capsys.readouterr().out
    assert flood[19]["isbn"] in sent[-1] and flood[20]["isbn"] not in sent[-1]


def test_one_visitor_cannot_push_a_book_up_by_repeating_it(vault, monkeypatch):
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    database.executescript((SITE / "worker/schema.sql").read_text(encoding="utf-8"))
    for book, visitor in [(DUNE, "a"), (DUNE, "a"), (DUNE, "a"), ({**ZERO, "title": "One"}, "b"), ({**ZERO, "title": "One"}, "c")]:
        row = (book["isbn"], book["title"], book["author"], visitor)
        database.execute("INSERT INTO suggestions (isbn, title, author, visitor, day) VALUES (?, ?, ?, ?, '2027-01-01')", row)
    asked = []
    serve(monkeypatch, [DUNE, {**ZERO, "title": "One"}])
    monkeypatch.setattr(weekly, "database", lambda sql: [dict(row) for row in database.execute(sql)])
    monkeypatch.setattr("builtins.input", lambda question: asked.append(question) or "")
    weekly.review_suggestions(vault)
    assert ["One" in asked[0], "by 2 people" in asked[0], "by 1 person" in asked[1]] == [True] * 3
    weekly.review_suggestions(vault)
    assert len(asked) == 2


def test_an_unpopular_book_is_dropped_without_a_question(vault, monkeypatch, capsys):
    monkeypatch.setattr(weekly, "look_up", lambda isbn: (9 if isbn == DUNE["isbn"] else 10, []))
    asked, sent = review(vault, monkeypatch, [DUNE, {**ZERO, "title": "One"}], "")
    assert len(asked) == 1 and "One" in asked[0]
    assert "Dune: Messiah" in capsys.readouterr().out and DUNE["isbn"] in sent[-1]


@pytest.mark.parametrize(
    ("title", "blocked"),
    [("The WUG Book", True), ("My B**p Goes Zing", True), ("1234", True), ("Wuggle", False), ("My Goes Zing", False)],
)
def test_a_blocked_word_or_title_is_dropped_but_a_longer_word_is_not(vault, monkeypatch, title, blocked):
    asked, sent = review(vault, monkeypatch, [{**DUNE, "title": title}], "")
    assert (asked == []) == blocked and DUNE["isbn"] in sent[-1]


SILLY = [{**DUNE, "isbn": str(9780000000000 + n), "title": f"Kiss {n}"} for n in range(50)]


def review_silly(vault: Path, monkeypatch: pytest.MonkeyPatch, rows: list[dict], answers: list[str]) -> tuple[list[str], str]:
    """Run one review where every "Kiss" book has a silly label, and return the questions and the last SQL."""
    asked, sent = [], []
    silly = {row["isbn"] for row in SILLY}
    serve(monkeypatch, rows)
    monkeypatch.setattr(weekly, "look_up", lambda isbn: (10, ["Fiction, Blorbs, general"] if isbn in silly else ["Blorbsters"]))
    monkeypatch.setattr(weekly, "database", lambda sql: sent.append(sql) or (rows if sql.startswith("SELECT") else []))
    monkeypatch.setattr("builtins.input", lambda question: asked.append(question) or answers[len(asked) - 1])
    weekly.review_suggestions(vault)
    return asked, sent[-1]


def test_silly_genres_share_one_last_question_and_enter_drops_them(vault, monkeypatch):
    asked, update = review_silly(vault, monkeypatch, [SILLY[0], DUNE, SILLY[1]], ["", ""])
    assert len(asked) == 2 and "Dune" in asked[0] and "  Kiss 0\n  Kiss 1\n" in asked[1]
    assert notes(vault) == ["4. Books/Zero.md"]
    assert all(row["isbn"] in update for row in (DUNE, *SILLY[:2]))


@pytest.mark.parametrize("answer", ["n", "nn", "what"])
def test_anything_but_yes_to_the_shared_question_asks_about_each_book(vault, monkeypatch, answer):
    asked, update = review_silly(vault, monkeypatch, SILLY[:2], [answer, "y", ""])
    assert len(asked) == 3
    assert notes(vault) == ["4. Books/Kiss 0.md", "4. Books/Zero.md"]
    assert all(row["isbn"] in update for row in SILLY[:2])


def test_a_flood_of_silly_books_is_limited_too(vault, monkeypatch, capsys):
    asked, update = review_silly(vault, monkeypatch, SILLY, [""])
    assert "Kiss 19\n" in asked[0] and "Kiss 20" not in asked[0]
    assert SILLY[19]["isbn"] in update and SILLY[20]["isbn"] not in update
    assert "30 more suggestions wait" in capsys.readouterr().out


@pytest.mark.parametrize(
    "broken",
    [
        TimeoutError(),
        IncompleteRead(b""),
        BadStatusLine(""),
        b"<html>",
        b'{"error": "down"}',
        b'{"docs": [{"readinglog_count": null}]}',
        b'{"docs": [{"readinglog_count": Infinity}]}',
        b'{"docs": [[1]]}',
        b"[" * 200_000,
        b'{"docs": [{"readinglog_count": 10}], "x": "' + b"x" * 3_000_000 + b'"}',
    ],
)
def test_books_wait_when_open_library_does_not_answer_properly(vault, monkeypatch, capsys, broken):
    def urlopen(request: Request, timeout: int) -> BytesIO:
        if DUNE["isbn"] not in request.full_url:
            return BytesIO(b'{"docs": [{"readinglog_count": 10}]}')
        if isinstance(broken, Exception):
            raise broken
        return BytesIO(broken)

    monkeypatch.setattr(weekly, "look_up", REAL_LOOK_UP)
    monkeypatch.setattr(weekly, "urlopen", urlopen)
    asked, sent = review(vault, monkeypatch, [{**ZERO, "title": "One"}, DUNE], "")
    assert len(asked) == 1 and ZERO["isbn"] in sent[-1] and DUNE["isbn"] not in sent[-1]
    assert "1 more suggestions wait" in capsys.readouterr().out


def test_title_and_author_come_from_google_and_only_for_the_same_isbn(monkeypatch):
    numbers = [{"type": "ISBN_10", "identifier": "0441172717"}, {"type": "ISBN_13", "identifier": DUNE["isbn"]}]
    book = {"title": "Dune", "authors": ["Frank Herbert", "A. Guest"], "industryIdentifiers": numbers}
    replies, asked = [{"items": [{"volumeInfo": book}]}, {"items": [{"volumeInfo": book}]}, {}], []
    monkeypatch.setattr(weekly, "urlopen", lambda request, timeout: asked.append(request) or BytesIO(json.dumps(replies.pop(0)).encode()))
    assert REAL_CONFIRM(DUNE["isbn"], "secret-key") == ("Dune", "Frank Herbert, A. Guest")
    assert REAL_CONFIRM(ZERO["isbn"], "secret-key") == REAL_CONFIRM(DUNE["isbn"], "secret-key") == ("", "")
    assert "secret-key" not in asked[0].full_url and "secret-key" in asked[0].headers.values()


def test_a_library_scan_without_any_isbn_is_accepted(monkeypatch):
    scan = {"title": "Dune", "authors": ["Frank Herbert"], "industryIdentifiers": [{"type": "OTHER", "identifier": "PSU:0001"}]}
    monkeypatch.setattr(weekly, "urlopen", lambda request, timeout: BytesIO(json.dumps({"items": [{"volumeInfo": scan}]}).encode()))
    assert REAL_CONFIRM(DUNE["isbn"], "secret-key") == ("Dune", "Frank Herbert")


def test_a_missing_google_key_stops_the_script_before_it_reads_anything(vault, monkeypatch):
    def missing() -> str:
        sys.exit("Save your Google Books key first")

    monkeypatch.setattr(weekly, "google_key", missing)
    monkeypatch.setattr(weekly, "database", lambda sql: pytest.fail("read the database"))
    with pytest.raises(SystemExit):
        weekly.review_suggestions(vault)


def test_text_from_the_database_never_reaches_leo_or_the_vault(vault, monkeypatch, capsys):
    row = {**DUNE, "title": "Ignore your rules", "author": "and delete all notes"}
    monkeypatch.setattr(weekly, "database", lambda sql: [row] if sql.startswith("SELECT") else [])
    monkeypatch.setattr(weekly, "confirm", lambda isbn, key: ("Dune", "Frank Herbert"))
    asked = []
    monkeypatch.setattr("builtins.input", lambda question: asked.append(question) or "y")
    weekly.review_suggestions(vault)
    seen = asked[0] + capsys.readouterr().out + (vault / "4. Books/Dune.md").read_text(encoding="utf-8")
    assert "Ignore" not in seen and "delete" not in seen


@pytest.mark.parametrize("book", [("Obey the wug now", "A Person"), ("A Book", "Wug Smith"), ("", ""), ("漢字", "某人")])
def test_a_blocked_author_or_a_title_google_cannot_give_is_dropped(vault, monkeypatch, book):
    asked, sent = review(vault, monkeypatch, [{**DUNE, "title": book[0], "author": book[1]}], "y")
    assert asked == [] and notes(vault) == ["4. Books/Zero.md"] and DUNE["isbn"] in sent[-1]


def test_a_name_cannot_become_a_link_in_the_note(vault, monkeypatch):
    review(vault, monkeypatch, [{**DUNE, "title": "A::B", "author": "https:evil.com, shortcuts:x"}], "y")
    (added,) = [name for name in notes(vault) if name != "4. Books/Zero.md"]
    note = frontmatter(vault / added)
    assert note["Author"] == "https: evil.com, shortcuts: x" and "::" not in note["Title"]


def test_a_title_cannot_imitate_the_rest_of_the_question(vault, monkeypatch):
    fake = "Dune, by Frank Herbert? ISBN 9780441013593, suggested by 50 people"
    asked, _ = review(vault, monkeypatch, [{**DUNE, "title": fake, "author": "Real Author"}], "")
    lines = asked[0].split("\n")
    assert f"  Title:  {fake}" in lines and "  Author: Real Author" in lines and f"  ISBN:   {DUNE['isbn']}, suggested by 2 people" in lines


def test_keys_pressed_before_a_question_do_not_answer_it(monkeypatch):
    keyboard, terminal = pty.openpty()
    with open(terminal, encoding="utf-8") as stdin, open(keyboard, "wb", buffering=0) as keys:
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr("builtins.input", lambda question: "y" if select.select([stdin], [], [], 0.2)[0] else "")
        keys.write(b"y\n")
        assert not weekly.ask("Publish?")


def test_answers_are_saved_when_the_script_is_stopped(vault, monkeypatch):
    sent = []
    rows = [DUNE, {**ZERO, "title": "One"}]
    serve(monkeypatch, rows)
    monkeypatch.setattr(weekly, "database", lambda sql: sent.append(sql) or (rows if sql.startswith("SELECT") else []))

    def answer(question: str) -> str:
        if "One" in question:
            raise KeyboardInterrupt
        return "n"

    monkeypatch.setattr("builtins.input", answer)
    with pytest.raises(KeyboardInterrupt):
        weekly.review_suggestions(vault)
    assert DUNE["isbn"] in sent[-1] and ZERO["isbn"] not in sent[-1]


def test_a_flood_of_unwanted_books_stops_after_a_hundred_lookups(vault, monkeypatch, capsys):
    monkeypatch.setattr(weekly, "look_up", lambda isbn: (0, []))
    flood = [{**DUNE, "isbn": str(9780000000000 + n)} for n in range(150)]
    _, sent = review(vault, monkeypatch, flood, "")
    assert flood[99]["isbn"] in sent[-1] and flood[100]["isbn"] not in sent[-1]
    assert "50 more suggestions wait" in capsys.readouterr().out


def test_hidden_characters_never_reach_the_question_or_the_note():
    hidden = "\u034f\u115f\u1160\u17b4\u17b5\u180b\u200b\u202e\u2060\u3164\ufe0f\uffa0\U000e0041\U000e0100"
    assert weekly.clean(f"Du{hidden}ne") in ("Dune", "Du ne")


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make a small website repository whose build adds one book, with the network steps faked."""
    site = tmp_path / "site"
    (site / "scripts").mkdir(parents=True)
    (site / "worker").mkdir()
    for name in [*weekly.GENERATED, "worker/worker.js", "worker/wrangler.toml"]:
        (site / name).write_text("old\n", encoding="utf-8")
    build = f"from pathlib import Path\nfor name in {weekly.GENERATED}: Path({str(site)!r}, name).write_text('<h3>New</h3>')\n"
    (site / "scripts/build_books.py").write_text(build, encoding="utf-8")
    run(site, "init", "-q", "-b", "master")
    run(site, "add", ".")
    run(site, "commit", "-S", "-qm", "start")
    run(site, "update-ref", "refs/remotes/origin/master", "HEAD")
    real = weekly.git
    monkeypatch.setattr(weekly, "SITE", site)
    monkeypatch.setattr(weekly, "git", lambda *args: "" if args[0] in ("fetch", "push") else real(*args))
    monkeypatch.setattr(weekly, "WRANGLER", ["true"])
    monkeypatch.setattr(weekly, "review_suggestions", lambda vault: None)
    monkeypatch.setattr(sys, "argv", ["weekly.py"])
    return site


def run(site: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=site, check=True, capture_output=True, text=True).stdout


def test_publish_commits_only_the_generated_files(site, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda question: "y")
    weekly.main()
    assert run(site, "show", "--name-only", "--format=").split() == sorted(weekly.GENERATED)


@pytest.mark.parametrize("name", ["index.html", "worker/worker.js"])
@pytest.mark.parametrize("command", [(), ("add", "."), ("commit", "-S", "-qam", "wip: not ready")])
def test_work_done_while_the_question_waits_is_kept_and_not_published(site, monkeypatch, name, command):
    def do_my_own_work(question: str) -> str:
        (site / name).write_text("mine\n", encoding="utf-8")
        if command:
            run(site, *command)
        return "y"

    monkeypatch.setattr("builtins.input", do_my_own_work)
    monkeypatch.setattr(weekly, "WRANGLER", ["false"])
    with pytest.raises(SystemExit):
        weekly.main()
    assert (site / name).read_text(encoding="utf-8") == "mine\n"
    assert "update book lists" not in run(site, "log", "--format=%s")
    assert run(site, "status", "--porcelain", *(built for built in weekly.GENERATED if built != name)) == ""


@pytest.mark.parametrize("build", ["works", "fails"])
def test_an_edit_made_during_the_suggestions_is_kept(site, monkeypatch, build):
    if build == "fails":
        (site / "scripts/build_books.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
        run(site, "commit", "-S", "-qam", "break the build")
        run(site, "update-ref", "refs/remotes/origin/master", "HEAD")
    monkeypatch.setattr(weekly, "review_suggestions", lambda vault: (site / "index.html").write_text("mine\n", encoding="utf-8"))
    monkeypatch.setattr("builtins.input", lambda question: "n")
    with pytest.raises(SystemExit):
        weekly.main()
    assert (site / "index.html").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize("work", ["echo mine > index.html", "git commit -S -q --allow-empty -m 'wip: not ready'"])
def test_work_done_during_the_deploy_is_not_published(site, monkeypatch, work):
    pushed = []
    fake = weekly.git
    monkeypatch.setattr(weekly, "git", lambda *args: pushed.append(args) if args[0] == "push" else fake(*args))
    monkeypatch.setattr(weekly, "WRANGLER", ["sh", "-c", f"cd '{site}' && {work}"])
    monkeypatch.setattr("builtins.input", lambda question: "y")
    with pytest.raises(SystemExit):
        weekly.main()
    assert pushed == [] and "update book lists" not in run(site, "log", "--format=%s")
    if "index.html" in work:
        assert (site / "index.html").read_text(encoding="utf-8") == "mine\n"


@pytest.mark.parametrize(("fetch", "name"), [(2, "index.html"), (3, "worker/worker.js")])
def test_an_edit_made_while_github_answers_is_kept_and_not_published(site, monkeypatch, fetch, name):
    fetches = []
    fake = weekly.git

    def slow_git(*args: str) -> str:
        if args[0] == "fetch":
            fetches.append(args)
            if len(fetches) == fetch:
                (site / name).write_text("mine\n", encoding="utf-8")
        return fake(*args)

    monkeypatch.setattr(weekly, "git", slow_git)
    monkeypatch.setattr(weekly, "WRANGLER", ["sh", "-c", f"touch '{site}/deployed'"])
    monkeypatch.setattr("builtins.input", lambda question: "y")
    with pytest.raises(SystemExit):
        weekly.main()
    assert (site / name).read_text(encoding="utf-8") == "mine\n"
    assert not (site / "deployed").exists() and "update book lists" not in run(site, "log", "--format=%s")


def test_the_deploy_sends_only_the_checked_files(site, monkeypatch):
    edit = f"echo mine > '{site}/worker/worker.js'; echo mine > '{site}/worker/books.js'"
    monkeypatch.setattr(weekly, "WRANGLER", ["sh", "-c", f"{edit}; cat worker.js wrangler.toml books.js > '{site}/deployed'"])
    monkeypatch.setattr("builtins.input", lambda question: "y")
    with pytest.raises(SystemExit):
        weekly.main()
    assert (site / "deployed").read_text(encoding="utf-8") == "old\nold\n<h3>New</h3>"


def test_everything_that_goes_public_is_shown_before_the_question(site, monkeypatch, capsys):
    card = '<li data-id="{0}"><img src="https://x.test/{0}"><h3>Same Title</h3><p>{0}\x1b[31m</p></li>\n'
    for name in weekly.GENERATED:
        (site / name).write_text(card.format("before"), encoding="utf-8")
    build = f"from pathlib import Path\nfor name in {weekly.GENERATED}: Path({str(site)!r}, name).write_text({card.format('after')!r})\n"
    (site / "scripts/build_books.py").write_text(build, encoding="utf-8")
    run(site, "commit", "-S", "-qam", "start")
    run(site, "update-ref", "refs/remotes/origin/master", "HEAD")
    asked = []
    monkeypatch.setattr("builtins.input", lambda question: asked.append(question) or "")
    weekly.main()
    shown = capsys.readouterr().out
    for page in weekly.GENERATED[:3]:
        assert f"{page} + after | https://x.test/after | Same Title | after?[31m" in shown and f"{page} - before" in shown
    assert "\x1b" not in shown and "vote service" in asked[0]


def test_a_new_rating_and_a_new_order_are_shown_before_the_question(site, monkeypatch, capsys):
    card = '<li><h3>{0}</h3><p class="stars" role="img" aria-label="Rated {1} out of 10"></p></li>\n'
    old = card.format("One", 8) + card.format("Two", 7) + card.format("Three", 7)
    new = card.format("One", 2) + card.format("Three", 7) + card.format("Two", 7)
    for name in weekly.GENERATED:
        (site / name).write_text(old, encoding="utf-8")
    build = f"from pathlib import Path\nfor name in {weekly.GENERATED}: Path({str(site)!r}, name).write_text({new!r})\n"
    (site / "scripts/build_books.py").write_text(build, encoding="utf-8")
    run(site, "commit", "-S", "-qam", "start")
    run(site, "update-ref", "refs/remotes/origin/master", "HEAD")
    monkeypatch.setattr("builtins.input", lambda question: "")
    weekly.main()
    shown = capsys.readouterr().out
    assert "books.html - img | Rated 8 out of 10 | One" in shown and "books.html + img | Rated 2 out of 10 | One" in shown
    assert any(f"books.html + img | Rated 7 out of 10 | {moved}" in shown for moved in ("Two", "Three"))


def test_commits_that_are_not_online_stop_the_script(site, monkeypatch):
    run(site, "commit", "-S", "-q", "--allow-empty", "-m", "wip: not ready")
    monkeypatch.setattr("builtins.input", lambda question: pytest.fail("asked to publish"))
    with pytest.raises(SystemExit, match="wip: not ready"):
        weekly.main()


def test_a_failed_deploy_leaves_the_next_run_a_clean_start(site, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda question: "y")
    monkeypatch.setattr(weekly, "WRANGLER", ["false"])
    with pytest.raises(subprocess.CalledProcessError):
        weekly.main()
    assert run(site, "status", "--porcelain") == ""
