CREATE TABLE IF NOT EXISTS votes (
  book TEXT NOT NULL,
  visitor TEXT NOT NULL,
  day TEXT NOT NULL,
  PRIMARY KEY (book, visitor)
);
CREATE INDEX IF NOT EXISTS votes_by_visitor ON votes (visitor, day);

CREATE TABLE IF NOT EXISTS suggestions (
  id INTEGER PRIMARY KEY,
  isbn TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL,
  author TEXT NOT NULL,
  visitor TEXT NOT NULL,
  day TEXT NOT NULL,
  decided INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS suggestions_by_visitor ON suggestions (visitor, day);
