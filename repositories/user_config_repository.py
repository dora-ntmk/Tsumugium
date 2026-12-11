"""ユーザー単位・サーバーごとの読み方と個人辞書を管理するSQLite Repository。"""

import sqlite3

from backup import backup_db
from services.error_notification_service import ensure_error_notifier


class UserConfigRepository:
  def __init__(
      self,
      db_path: str = "db/users.db",
      *,
      backup_dir: str | None = None,
      error_notifier=None,
  ):
    self.db_path = db_path
    self.backup_dir = backup_dir
    self.error_notifier = ensure_error_notifier(error_notifier)
    self._conn = sqlite3.connect(
      db_path,
      check_same_thread=False,
      timeout=30,
    )
    self._conn.execute("PRAGMA journal_mode=WAL")
    self._conn.execute("PRAGMA foreign_keys=ON")
    self._conn.executescript(
      """
      CREATE TABLE IF NOT EXISTS user_settings (
        user_id TEXT PRIMARY KEY,
        reading TEXT DEFAULT NULL
      );

      CREATE TABLE IF NOT EXISTS user_guild_readings (
        guild_id TEXT NOT NULL,
        user_id  TEXT NOT NULL,
        reading  TEXT NOT NULL,
        PRIMARY KEY (guild_id, user_id),
        FOREIGN KEY (user_id) REFERENCES user_settings(user_id)
          ON DELETE CASCADE
      );

      CREATE INDEX IF NOT EXISTS idx_user_guild_readings_user
        ON user_guild_readings (user_id);

      CREATE TABLE IF NOT EXISTS user_reading_reset_notices (
        user_id     TEXT PRIMARY KEY,
        old_reading TEXT NOT NULL,
        created_at  INTEGER NOT NULL DEFAULT (strftime('%s', 'now'))
      );

      CREATE TABLE IF NOT EXISTS user_dictionary (
        user_id  TEXT NOT NULL,
        word     TEXT NOT NULL,
        reading  TEXT NOT NULL,
        added_at INTEGER NOT NULL DEFAULT (strftime('%s', 'now')),
        PRIMARY KEY (user_id, word),
        FOREIGN KEY (user_id) REFERENCES user_settings(user_id)
          ON DELETE CASCADE
      );

      CREATE INDEX IF NOT EXISTS idx_user_dictionary_user
        ON user_dictionary (user_id);
      """
    )
    self._conn.commit()
    try:
      self._migrate_global_readings()
    except Exception:
      self._conn.close()
      raise

  def _migrate_global_readings(self) -> int:
    columns = {
      row[1]
      for row in self._conn.execute("PRAGMA table_info(user_settings)").fetchall()
    }
    if "reading" not in columns:
      return 0
    count = self._conn.execute(
      "SELECT COUNT(*) FROM user_settings WHERE reading IS NOT NULL"
    ).fetchone()[0]
    if count == 0:
      return 0
    if self.backup_dir is not None:
      backup_path = backup_db(
        self.db_path,
        self.backup_dir,
        self.error_notifier,
        filename_suffix="pre-guild-reading",
      )
      if backup_path is None:
        raise RuntimeError(
          "users.dbの移行前バックアップに失敗したため、読み方設定のリセットを中止しました"
        )
      print(f"[migration] users.db移行前バックアップ完了: {backup_path}")
    with self._conn:
      self._conn.execute(
        """
        INSERT OR REPLACE INTO user_reading_reset_notices (user_id, old_reading)
        SELECT user_id, reading
        FROM user_settings
        WHERE reading IS NOT NULL
        """
      )
      self._conn.execute(
        "UPDATE user_settings SET reading = NULL WHERE reading IS NOT NULL"
      )
    print(f"[migration] 旧ユーザー読み上げ設定を{count}件リセットしました（DM通知待ち）")
    return count

  @staticmethod
  def _normalize_id(value: int | str, label: str) -> str:
    text = str(value)
    if not text.isdigit() or int(text) <= 0:
      raise ValueError(f"無効なDiscord{label}です: {value!r}")
    return str(int(text))

  @classmethod
  def _normalize_user_id(cls, user_id: int | str) -> str:
    return cls._normalize_id(user_id, "ユーザーID")

  @classmethod
  def _normalize_guild_id(cls, guild_id: int | str) -> str:
    return cls._normalize_id(guild_id, "サーバーID")

  @staticmethod
  def _validate_text(value: str, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
      raise ValueError(f"{field_name}は空にできません")
    if len(value) > 50:
      raise ValueError(f"{field_name}は50文字以内で指定してください")

  def _ensure_user(self, user_id: str) -> None:
    self._conn.execute(
      "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)",
      (user_id,),
    )

  def get_user_reading(self, guild_id: int | str, user_id: int | str) -> str | None:
    gid = self._normalize_guild_id(guild_id)
    uid = self._normalize_user_id(user_id)
    row = self._conn.execute(
      "SELECT reading FROM user_guild_readings WHERE guild_id = ? AND user_id = ?",
      (gid, uid),
    ).fetchone()
    return None if row is None else row[0]

  def set_user_reading(
      self,
      guild_id: int | str,
      user_id: int | str,
      reading: str,
  ) -> None:
    gid = self._normalize_guild_id(guild_id)
    uid = self._normalize_user_id(user_id)
    self._validate_text(reading, "reading")
    with self._conn:
      self._ensure_user(uid)
      self._conn.execute(
        """
        INSERT INTO user_guild_readings (guild_id, user_id, reading)
        VALUES (?, ?, ?)
        ON CONFLICT(guild_id, user_id) DO UPDATE SET reading = excluded.reading
        """,
        (gid, uid, reading),
      )

  def clear_user_reading(self, guild_id: int | str, user_id: int | str) -> bool:
    gid = self._normalize_guild_id(guild_id)
    uid = self._normalize_user_id(user_id)
    cursor = self._conn.execute(
      "DELETE FROM user_guild_readings WHERE guild_id = ? AND user_id = ?",
      (gid, uid),
    )
    self._conn.commit()
    return cursor.rowcount > 0

  def remove_guild(self, guild_id: int | str) -> int:
    gid = self._normalize_guild_id(guild_id)
    cursor = self._conn.execute(
      "DELETE FROM user_guild_readings WHERE guild_id = ?",
      (gid,),
    )
    self._conn.commit()
    return cursor.rowcount

  def get_pending_reset_notices(self) -> list[tuple[str, str]]:
    return self._conn.execute(
      """
      SELECT user_id, old_reading
      FROM user_reading_reset_notices
      ORDER BY created_at ASC, user_id ASC
      """
    ).fetchall()

  def delete_pending_reset_notice(self, user_id: int | str) -> bool:
    uid = self._normalize_user_id(user_id)
    cursor = self._conn.execute(
      "DELETE FROM user_reading_reset_notices WHERE user_id = ?",
      (uid,),
    )
    self._conn.commit()
    return cursor.rowcount > 0

  def add_personal_reading(
      self,
      user_id: int | str,
      word: str,
      reading: str,
  ) -> bool:
    uid = self._normalize_user_id(user_id)
    self._validate_text(word, "word")
    self._validate_text(reading, "reading")
    existing = self._conn.execute(
      "SELECT 1 FROM user_dictionary WHERE user_id = ? AND word = ?",
      (uid, word),
    ).fetchone()
    self._ensure_user(uid)
    self._conn.execute(
      """
      INSERT INTO user_dictionary (user_id, word, reading, added_at)
      VALUES (?, ?, ?, strftime('%s', 'now'))
      ON CONFLICT(user_id, word) DO UPDATE SET
        reading = excluded.reading,
        added_at = excluded.added_at
      """,
      (uid, word, reading),
    )
    self._conn.commit()
    return existing is not None

  def delete_personal_reading(
      self,
      user_id: int | str,
      word: str,
  ) -> str | None:
    uid = self._normalize_user_id(user_id)
    row = self._conn.execute(
      "SELECT reading FROM user_dictionary WHERE user_id = ? AND word = ?",
      (uid, word),
    ).fetchone()
    if row is None:
      return None
    self._conn.execute(
      "DELETE FROM user_dictionary WHERE user_id = ? AND word = ?",
      (uid, word),
    )
    self._conn.commit()
    return row[0]

  def get_personal_readings(self, user_id: int | str) -> dict[str, str]:
    uid = self._normalize_user_id(user_id)
    rows = self._conn.execute(
      """
      SELECT word, reading
      FROM user_dictionary
      WHERE user_id = ?
      ORDER BY added_at DESC, word ASC
      """,
      (uid,),
    ).fetchall()
    return dict(rows)

  def remove_user(self, user_id: int | str) -> bool:
    uid = self._normalize_user_id(user_id)
    cursor = self._conn.execute(
      "DELETE FROM user_settings WHERE user_id = ?",
      (uid,),
    )
    self._conn.commit()
    return cursor.rowcount > 0

  def close(self) -> None:
    self._conn.close()
