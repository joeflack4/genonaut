"""Unit tests (no database) for the embedding Celery tasks and the missing-content query builder."""

from sqlalchemy.exc import OperationalError

from genonaut.api.services import embedding_store
from genonaut.worker import tasks


class FakeDb:
    def __init__(self):
        self.rolled_back = False
        self.sql = None

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass

    def execute(self, stmt, params=None):
        self.sql, self.params = str(stmt), params

        class R:
            def all(self_inner):
                return []
        return R()


def test_missing_content_sql_renders_and_binds_only_ids():
    db = FakeDb()
    embedding_store.missing_content(db, 5, only_ids=[7])
    assert "{only_clause}" not in db.sql and "c.id = ANY(:only)" in db.sql and db.params["only"] == [7]
    embedding_store.missing_content(db, 5)
    assert "ANY(:only)" not in db.sql and "only" not in db.params


def test_backfill_task_skips_quietly_when_table_missing(monkeypatch):
    db = FakeDb()
    monkeypatch.setattr(tasks, "get_database_session", lambda: iter([db]))

    def boom(*a, **k):
        raise OperationalError("select", {}, Exception("relation content_embeddings does not exist"))
    monkeypatch.setattr("genonaut.embeddings.backfill.backfill_embeddings", boom)
    assert tasks.backfill_content_embeddings() == {"skipped": "OperationalError"}
    assert db.rolled_back


def test_embed_item_skips_when_torch_missing(monkeypatch):
    db = FakeDb()
    monkeypatch.setattr(tasks, "get_database_session", lambda: iter([db]))
    monkeypatch.setattr("genonaut.embeddings.backfill.backfill_embeddings", lambda *a, **k: (_ for _ in ()).throw(ImportError("torch")))
    assert tasks.embed_content_item(1) == {"skipped": "ImportError"}


def test_backfill_task_loops_until_empty(monkeypatch):
    db = FakeDb()
    monkeypatch.setattr(tasks, "get_database_session", lambda: iter([db]))
    batches = iter([{"processed": 2, "images": 1, "prompts": 2, "image_files_missing": 0, "last_id": 9},
                    {"processed": 0, "images": 0, "prompts": 0, "image_files_missing": 0, "last_id": 9}])
    seen = []
    monkeypatch.setattr("genonaut.embeddings.backfill.backfill_embeddings",
                        lambda db, batch_size, after_id=0, **k: seen.append(after_id) or next(batches))
    out = tasks.backfill_content_embeddings()
    assert out["processed"] == 2 and out["prompts"] == 2 and seen == [0, 9]
