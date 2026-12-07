"""Apply backend/pg/migrations/*.sql in file-name order, each in its own transaction.

Applied files are recorded in schema_migrations and skipped afterwards. Run from
backend/:  python -m pg.migrate
"""
from pathlib import Path
import sys

MIGRATIONS = Path(__file__).with_name('migrations')
# Serialises concurrent runners (arbitrary constant, unique to this app).
ADVISORY_LOCK = 0x6F6A6173

BOOKKEEPING = '''CREATE TABLE IF NOT EXISTS schema_migrations (
    version    text        PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
)'''


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS.glob('*.sql'))


def apply(conninfo: str) -> list[str]:
    """Apply unapplied migrations; return the versions applied by this call."""
    import psycopg
    applied = []
    with psycopg.connect(conninfo, connect_timeout=10) as conn:
        for path in migration_files():
            version = path.stem
            with conn.transaction():
                conn.execute('SELECT pg_advisory_xact_lock(%s)', (ADVISORY_LOCK,))
                conn.execute(BOOKKEEPING)
                if conn.execute('SELECT 1 FROM schema_migrations WHERE version = %s', (version,)).fetchone():
                    continue
                # No parameters: the file may hold several statements.
                conn.execute(path.read_text(encoding='utf-8'))
                conn.execute('INSERT INTO schema_migrations (version) VALUES (%s)', (version,))
            applied.append(version)
    return applied


def main() -> int:
    from pg.db import database_url
    try:
        url = database_url()
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return 1
    applied = apply(url)
    print('Applied: ' + ', '.join(applied) if applied else 'Up to date: no migrations to apply')
    return 0


if __name__ == '__main__':
    sys.exit(main())
