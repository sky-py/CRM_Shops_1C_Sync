from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker, Session
import constants
from db.models import Base
from parse.parse_constants import Document1C

engine = create_engine(
    f'postgresql+psycopg2://{constants.POSTGRES_USER}:{constants.POSTGRES_PASSWORD}@{constants.POSTGRES_HOST}/{constants.SALON_DB}',
    echo=False,
)
Base.metadata.create_all(bind=engine)


def add_missing_document1c_values() -> None:
    """create_all doesn't change an existing PostgreSQL enum type, so new Document1C members are added here.
    ALTER TYPE ... ADD VALUE needs autocommit: a new value can't be used in the transaction that added it."""
    with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
        for member in Document1C:
            conn.execute(text(f"ALTER TYPE document1c ADD VALUE IF NOT EXISTS '{member.name}'"))


add_missing_document1c_values()
Session_Sync = sessionmaker(bind=engine)
