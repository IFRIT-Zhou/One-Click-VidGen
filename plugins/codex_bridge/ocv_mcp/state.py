"""Durable prepare/submit receipts. Unknown submissions are NEVER resubmitted."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

# Cache retention. Plans (receipts) are tiny and kept longer; large JSON results and
# downloaded assets are pruned by age and by total size so the cache cannot grow forever.
RESULT_MAX_AGE = 14 * 86400
RESULT_MAX_BYTES = 64 * 1024 * 1024
ASSET_MAX_AGE = 14 * 86400
ASSET_MAX_BYTES = 512 * 1024 * 1024
PLAN_MAX_AGE = 60 * 86400
PRUNE_INTERVAL = 6 * 3600


class State:
    def __init__(self, folder):
        self.folder = Path(folder).resolve()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.db = self.folder / 'receipts.sqlite3'
        with self.connect() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS plans (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, request_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, operation TEXT NOT NULL, arguments TEXT NOT NULL,
                guard TEXT NOT NULL, created REAL NOT NULL, status TEXT NOT NULL,
                result TEXT, UNIQUE(owner, request_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS results (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, payload TEXT NOT NULL)''')
            db.execute('''CREATE TABLE IF NOT EXISTS assets (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL,
                mime TEXT NOT NULL, size INTEGER NOT NULL)''')
            # Older databases have no timestamp on results; existing rows count as "now"
            # for the age rule (the size rule still trims the oldest ones by insertion order).
            columns = {row[1] for row in db.execute('PRAGMA table_info(results)')}
            if 'created' not in columns:
                db.execute('ALTER TABLE results ADD COLUMN created REAL')
                db.execute('UPDATE results SET created=? WHERE created IS NULL', (time.time(),))
            db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.last_prune = 0.0

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def prepare(self, owner, request_id, fingerprint, operation, arguments, guard):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM plans WHERE owner=? AND request_id=?', (owner, request_id)).fetchone()
            if row:
                if row['fingerprint'] != fingerprint:
                    raise ValueError('request_id 已用于另一组参数；不可覆盖或重复提交')
                return dict(row)
            ident = uuid.uuid4().hex
            db.execute('INSERT INTO plans VALUES (?,?,?,?,?,?,?,?,?,NULL)',
                       (ident, owner, request_id, fingerprint, operation,
                        json.dumps(arguments, ensure_ascii=False), json.dumps(guard), time.time(), 'prepared'))
            return dict(db.execute('SELECT * FROM plans WHERE id=?', (ident,)).fetchone())

    def get(self, owner, ident):
        with self.connect() as db:
            row = db.execute('SELECT * FROM plans WHERE owner=? AND id=?', (owner, ident)).fetchone()
        if not row:
            raise ValueError('找不到当前用户的执行计划')
        return dict(row)

    def recent_submission(self, owner, operation, fingerprint, *, max_age):
        """Only successful HTTP submissions in this connection's owner scope can be reused."""
        with self.connect() as db:
            row = db.execute("""SELECT result FROM plans
                WHERE owner=? AND operation=? AND fingerprint=? AND status='submitted' AND created>=?
                ORDER BY created DESC LIMIT 1""",
                (owner, operation, fingerprint, time.time() - max_age)).fetchone()
        return json.loads(row['result']) if row and row['result'] else None

    def claim(self, owner, ident):
        with self.connect() as db:
            return db.execute("UPDATE plans SET status='submitting' WHERE owner=? AND id=? AND status='prepared'",
                              (owner, ident)).rowcount == 1

    def finish(self, owner, ident, status, result):
        with self.connect() as db:
            db.execute('UPDATE plans SET status=?, result=? WHERE owner=? AND id=?',
                       (status, json.dumps(result, ensure_ascii=False), owner, ident))

    def discard(self, owner, ident):
        with self.connect() as db:
            return db.execute("UPDATE plans SET status='discarded' WHERE owner=? AND id=? AND status='prepared'",
                              (owner, ident)).rowcount == 1

    def put_result(self, owner, result):
        ident = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('INSERT INTO results (id, owner, payload, created) VALUES (?,?,?,?)',
                       (ident, owner, json.dumps(result, ensure_ascii=False), time.time()))
        self.maybe_prune()
        return ident

    def get_result(self, owner, ident):
        with self.connect() as db:
            row = db.execute('SELECT payload FROM results WHERE owner=? AND id=?', (owner, ident)).fetchone()
        if not row:
            raise ValueError('找不到当前用户的结果')
        return json.loads(row['payload'])

    def add_asset(self, owner, path, mime):
        ident = uuid.uuid4().hex
        with self.connect() as db:
            db.execute('INSERT INTO assets VALUES (?,?,?,?,?)', (ident, owner, str(path), mime, path.stat().st_size))
        self.maybe_prune()
        # path: on the computer running OCV. http_download: for clients connected over HTTP from elsewhere
        # (same Bearer token, relative to the MCP address without /mcp).
        return {'asset_id': ident, 'uri': f'ocv://assets/{ident}', 'path': str(path), 'http_download': f'/assets/{ident}',
                'mime_type': mime, 'size': path.stat().st_size}

    def asset(self, owner, ident):
        with self.connect() as db:
            row = db.execute('SELECT * FROM assets WHERE owner=? AND id=?', (owner, ident)).fetchone()
        if not row:
            raise ValueError('找不到当前用户的素材')
        return dict(row)

    # ---- retention ----
    def maybe_prune(self):
        """Prune at most every few hours; shared by several MCP processes via the meta table."""
        now = time.time()
        if now - self.last_prune < PRUNE_INTERVAL:
            return None
        self.last_prune = now
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute("SELECT value FROM meta WHERE key='last_prune'").fetchone()
                if row and now - float(row['value']) < PRUNE_INTERVAL:
                    return None
                db.execute("INSERT OR REPLACE INTO meta VALUES ('last_prune', ?)", (str(now),))
            return self.prune(now)
        except (OSError, sqlite3.Error):
            return None  # Cleanup must never break a tool call.

    def prune(self, now=None):
        now = time.time() if now is None else now
        removed = {'results': 0, 'assets': 0, 'plans': 0, 'files': 0, 'bytes_freed': 0}
        with self.connect() as db:
            removed['results'] += db.execute('DELETE FROM results WHERE created < ?', (now - RESULT_MAX_AGE,)).rowcount
            total = db.execute('SELECT COALESCE(SUM(LENGTH(payload)),0) FROM results').fetchone()[0]
            if total > RESULT_MAX_BYTES:
                for row in db.execute('SELECT rowid, LENGTH(payload) AS size FROM results ORDER BY rowid').fetchall():
                    if total <= RESULT_MAX_BYTES:
                        break
                    db.execute('DELETE FROM results WHERE rowid=?', (row['rowid'],))
                    total -= row['size'] or 0
                    removed['results'] += 1
            # Finished plans only; prepared/submitting receipts stay for duplicate-submit protection.
            removed['plans'] += db.execute(
                "DELETE FROM plans WHERE created < ? AND status NOT IN ('prepared', 'submitting')",
                (now - PLAN_MAX_AGE,)).rowcount
        root = self.folder / 'assets'
        files = []
        if root.is_dir():
            for path in root.rglob('*'):
                try:
                    if path.is_file():
                        stat = path.stat()
                        files.append((stat.st_mtime, stat.st_size, path))
                except OSError:
                    continue
        files.sort()
        total = sum(size for _, size, _ in files)
        for mtime, size, path in files:
            if mtime < now - ASSET_MAX_AGE or total > ASSET_MAX_BYTES or (path.suffix == '.part' and mtime < now - 3600):
                try:
                    path.unlink()
                    total -= size
                    removed['files'] += 1
                    removed['bytes_freed'] += size
                except OSError:
                    pass
        # Drop only rows whose file is really gone. Stored paths may be spelled differently
        # from the scanned ones (drive letters, mapped folders), so never compare path strings.
        with self.connect() as db:
            for row in db.execute('SELECT id, filename FROM assets').fetchall():
                if not Path(row['filename']).is_file():
                    db.execute('DELETE FROM assets WHERE id=?', (row['id'],))
                    removed['assets'] += 1
        if removed['results'] or removed['plans']:
            try:
                vacuum = sqlite3.connect(self.db, timeout=10, isolation_level=None)
                try:
                    vacuum.execute('VACUUM')
                finally:
                    vacuum.close()
            except sqlite3.Error:
                pass  # Another process is busy; the next prune will retry.
        return removed
