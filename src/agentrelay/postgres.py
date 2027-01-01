"""PostgreSQL connection and the few database dialect differences AgentRelay uses."""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from ipaddress import ip_address

from .domain import RelayError

_JSON_VALUE = re.compile(r"json_extract\(([\w.]+),\s*'\$\.([\w.]+)'\)")
_JSON_LIST = re.compile(r"json_(each|array_length)\(([\w.]+)\)")
_WRITE_LOCK_ID = 0x4167656E7452656C


class DatabaseError(sqlite3.DatabaseError):
    """A redacted database failure, with the same handling as SQLite errors."""


class Record:
    def __init__(self, names, values):
        self.names = names
        self.values = values

    def keys(self):
        return self.names

    def __iter__(self):
        return iter(self.values)

    def __getitem__(self, key):
        return self.values[self.names.index(key) if isinstance(key, str) else key]


def record_factory(cursor):
    names = tuple(field.name for field in (cursor.description or ()))
    return lambda values: Record(names, values)


def postgres_sql(sql: str) -> str:
    # All callers pass fixed SQL and bind external values separately.
    sql = _JSON_VALUE.sub(lambda m: f"({m[1]}::jsonb #>> '{{{m[2].replace('.', ',')}}}')", sql)
    sql = _JSON_LIST.sub(
        lambda m: f"jsonb_{'array_elements' if m[1] == 'each' else m[1]}({m[2]}::jsonb)",
        sql,
    )
    sql = sql.replace(
        "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY"
    )
    return sql.replace(" REAL", " DOUBLE PRECISION").replace("?", "%s")


class PostgresConnection:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, args=()):
        if sql == "BEGIN IMMEDIATE":
            self.raw.execute("BEGIN")
            return self.raw.execute("SELECT pg_advisory_xact_lock(%s)", (_WRITE_LOCK_ID,))
        return self.raw.execute(postgres_sql(sql), args)

    def executemany(self, sql, args):
        with self.raw.cursor() as cursor:
            cursor.executemany(postgres_sql(sql), args)

    def commit(self):
        self.raw.commit()


def is_loopback(host: str) -> bool:
    if host == "localhost" or host.startswith("/"):
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


class Postgres:
    def __init__(self, dsn: str):
        try:
            import psycopg
            from psycopg.conninfo import conninfo_to_dict
            from psycopg_pool import ConnectionPool
        except ImportError:
            raise RelayError("install AgentRelay with the postgres extra") from None
        try:
            config = conninfo_to_dict(dsn)
        except psycopg.Error:
            raise RelayError("invalid PostgreSQL connection configuration") from None
        hosts = config.get("host", "").split(",")
        addresses = config.get("hostaddr", "").split(",") if config.get("hostaddr") else []
        if (config.get("service") or not all(is_loopback(h) for h in hosts + addresses)) and (
            config.get("sslmode") != "verify-full"
        ):
            raise RelayError("remote PostgreSQL connections require sslmode=verify-full")
        self.error = psycopg.Error
        self.pool = ConnectionPool(
            dsn,
            kwargs={
                "autocommit": True,
                "connect_timeout": 3,
                "options": (
                    f"{config.get('options', '')} -c statement_timeout=5000 -c lock_timeout=3000"
                ),
                "row_factory": record_factory,
            },
            min_size=0,
            max_size=8,
            timeout=4,
            open=True,
        )

    @contextmanager
    def connect(self) -> Iterator[PostgresConnection]:
        try:
            with self.pool.connection() as conn:
                try:
                    yield PostgresConnection(conn)
                finally:
                    conn.rollback()
        except self.error as error:
            state = error.sqlstate or "connection"
            raise DatabaseError(f"PostgreSQL operation failed ({state})") from None

    def close(self) -> None:
        self.pool.close()
