from collections.abc import Iterator
from os import environ

from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def normalize_database_url(url: str) -> str:
    """Accept standard postgres:// or postgresql:// URLs (e.g. Neon/Render) using psycopg v3."""
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


engine = create_engine(
    normalize_database_url(environ["DATABASE_URL"]),
    pool_pre_ping=True,
)


def get_db() -> Iterator[Session]:
    with Session(engine) as session:
        yield session
