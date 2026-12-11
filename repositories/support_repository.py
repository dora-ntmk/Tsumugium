"""config.db の support_message 表（/support で表示する運営者の文面）を扱うSQLite Repository。

サーバー設定と同じ config.db に置き、既存の定時バックアップで守る。
"""

import sqlite3

from models.announcement import Announcement


_COLUMNS = (
  "id, title, body, image, image_name, link_url, link_label, updated_at"
)


class SupportRepository:
  def __init__(self, db_path: str = "db/config.db"):
    self._conn = sqlite3.connect(
      db_path,
      check_same_thread=False,
      timeout=30,
    )
    self._conn.execute("PRAGMA journal_mode=WAL")
    self._conn.execute(
      """
      CREATE TABLE IF NOT EXISTS support_message (
        id          INTEGER PRIMARY KEY CHECK (id = 1),
        title       TEXT    NOT NULL,
        body        TEXT    NOT NULL,
        image       BLOB    DEFAULT NULL,
        image_name  TEXT    DEFAULT NULL,
        link_url    TEXT    DEFAULT NULL,
        link_label  TEXT    DEFAULT NULL,
        updated_at  INTEGER NOT NULL DEFAULT (strftime('%s', 'now'))
      )
      """
    )
    self._conn.commit()

  @staticmethod
  def _from_row(row) -> Announcement:
    return Announcement(
      id=row[0],
      title=row[1],
      body=row[2],
      image=None if row[3] is None else bytes(row[3]),
      image_name=row[4],
      link_url=row[5],
      link_label=row[6],
      created_at=row[7],
    )

  def get(self) -> Announcement | None:
    row = self._conn.execute(
      f"SELECT {_COLUMNS} FROM support_message WHERE id = 1"
    ).fetchone()
    return None if row is None else self._from_row(row)

  def save(
      self,
      *,
      title: str,
      body: str,
      image: bytes | None = None,
      image_name: str | None = None,
      link_url: str | None = None,
      link_label: str | None = None,
      updated_at: int | None = None,
  ) -> Announcement:
    self._conn.execute(
      """
      INSERT INTO support_message (
        id, title, body, image, image_name, link_url, link_label, updated_at
      )
      VALUES (1, ?, ?, ?, ?, ?, ?, COALESCE(?, strftime('%s', 'now')))
      ON CONFLICT(id) DO UPDATE SET
        title = excluded.title,
        body = excluded.body,
        image = excluded.image,
        image_name = excluded.image_name,
        link_url = excluded.link_url,
        link_label = excluded.link_label,
        updated_at = excluded.updated_at
      """,
      (title, body, image, image_name, link_url, link_label, updated_at),
    )
    self._conn.commit()
    saved = self.get()
    assert saved is not None
    return saved

  def delete(self) -> bool:
    cursor = self._conn.execute("DELETE FROM support_message WHERE id = 1")
    self._conn.commit()
    return cursor.rowcount > 0

  def close(self) -> None:
    self._conn.close()
