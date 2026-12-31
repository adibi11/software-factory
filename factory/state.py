import sqlite3
from contextlib import contextmanager


class Store:
    def __init__(self, path):
        self.path = path
        with self.connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS tasks(
                repo TEXT, number INTEGER, state TEXT, detail TEXT DEFAULT '',
                updated TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(repo, number))""")

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            with db:
                yield db
        finally:
            db.close()

    def discover(self, repo, number):
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO tasks(repo,number,state) VALUES(?,?,'queued')", (repo, number))

    def rows(self, state):
        with self.connection() as db:
            return db.execute("SELECT repo,number FROM tasks WHERE state=? ORDER BY rowid", (state,)).fetchall()

    def transition(self, key, old, new, detail=""):
        with self.connection() as db:
            return bool(db.execute("""UPDATE tasks SET state=?,detail=?,updated=CURRENT_TIMESTAMP
                WHERE repo=? AND number=? AND state=?""", (new, detail, *key, old)).rowcount)
