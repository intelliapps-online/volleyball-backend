from sqlalchemy import create_engine, event
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import Session
from loguru import logger
import sys
from ..core.config import settings

logger.add(sink=sys.stderr, format="{time:MMMM D, YYYY > HH:mm:ss!UTC} | {level} | {message}", serialize=True)
db_uri = settings.get_db_uri()
mode = settings.MODE
engine = create_engine(db_uri)


@event.listens_for(engine, "connect")
def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
    # SQLite ignores FOREIGN KEY constraints unless enabled on every connection.
    if engine.dialect.name != "sqlite":
        return
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


logger.info(f"The `MODE` is {mode} ")
msg = f"The db = {settings.DEV_DB if mode != 'test' else settings.TEST_DB_URL} is selected."
logger.success(msg)


def get_db() -> Session:
    with Session(engine) as session:
        yield session


Base = declarative_base()
