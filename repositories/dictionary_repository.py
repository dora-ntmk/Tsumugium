"""dict.dbへのすべてのSQLiteアクセスを担当する。"""

import sqlite3
from typing import Optional

from models.dictionary_snapshot import DictionarySnapshot, SoundEntry
from services.error_notification_service import ensure_error_notifier

# 単語の長さと1サーバーあたりの件数の上限。
# 読み辞書の行数はメッセージ1件ごとに前処理へ辞書として渡すため、
# 無制限だと1メッセージあたりの処理とメモリが増え続ける。
MAX_WORD_LENGTH = 200
MAX_ENTRIES_PER_GUILD = 5000


class DictionaryLimitError(ValueError):
  """単語の長さと辞書の件数の上限を越えたことを表す。

  文章はそのまま利用者へ見せてよい値を入れる。
  """


class DictionaryRepository:
  def __init__(self, db_path: str, error_notifier=None):
    self.error_notifier = ensure_error_notifier(error_notifier)
    self._conn = sqlite3.connect(
      db_path,
      check_same_thread=False,
      timeout=30,
    )
    self._conn.execute("PRAGMA journal_mode=WAL")
    self._conn.execute(
      """
      CREATE TABLE IF NOT EXISTS dict (
        guild_id    TEXT NOT NULL,
        word        TEXT NOT NULL,
        reading     TEXT,
        sound_id    TEXT,
        is_priority INTEGER NOT NULL DEFAULT 0,
        added_at    INTEGER NOT NULL DEFAULT (strftime('%s', 'now')),
        PRIMARY KEY (guild_id, word)
      )
      """
    )
    self._conn.execute(
      "CREATE INDEX IF NOT EXISTS idx_dict_guild ON dict (guild_id)"
    )
    columns = {
      row[1]
      for row in self._conn.execute("PRAGMA table_info(dict)").fetchall()
    }
    if "full_match" not in columns:
      self._conn.execute(
        "ALTER TABLE dict ADD COLUMN full_match INTEGER NOT NULL DEFAULT 1"
      )
    if "trigger_user_id" not in columns:
      self._conn.execute(
        "ALTER TABLE dict ADD COLUMN trigger_user_id TEXT DEFAULT NULL"
      )
    self._conn.commit()

  def remove_guild(self, guild_id: int) -> None:
    try:
      self._conn.execute(
        "DELETE FROM dict WHERE guild_id = ?",
        (str(guild_id),),
      )
      self._conn.commit()
    except sqlite3.Error as e:
      self.error_notifier.report(f'辞書削除失敗 guild_id={guild_id}: {e}')

  def _check_word(self, word: str) -> None:
    """単語の長さを確かめる。書く前に呼ぶので、DBは変わらない。"""
    if len(word) > MAX_WORD_LENGTH:
      raise DictionaryLimitError(
        f'単語が{MAX_WORD_LENGTH}文字を超えているため登録できません'
      )

  def _check_room(self, gid: str, new_words: int) -> None:
    """新しい語を new_words 件入れる余地があるかを確かめる。"""
    current = self._conn.execute(
      "SELECT COUNT(*) FROM dict WHERE guild_id = ?",
      (gid,),
    ).fetchone()[0]
    if current + new_words > MAX_ENTRIES_PER_GUILD:
      raise DictionaryLimitError(
        f'辞書は1サーバー{MAX_ENTRIES_PER_GUILD}語までです。'
        f'今{current}語入っているので、これ以上は追加できません'
      )

  def add_reading(
      self,
      guild_id: int,
      word: str,
      reading: str,
      *,
      is_priority: bool,
  ) -> bool:
    gid = str(guild_id)
    self._check_word(word)
    row = self._conn.execute(
      "SELECT reading FROM dict WHERE guild_id = ? AND word = ?",
      (gid, word),
    ).fetchone()
    overwrite = row is not None and row[0] is not None
    if row is None:
      self._check_room(gid, 1)
    self._conn.execute(
      """
      INSERT INTO dict (guild_id, word, reading, sound_id, is_priority, added_at)
      VALUES (?, ?, ?, NULL, ?, strftime('%s', 'now'))
      ON CONFLICT(guild_id, word) DO UPDATE SET
        reading     = excluded.reading,
        is_priority = excluded.is_priority,
        added_at    = excluded.added_at
      """,
      (gid, word, reading, int(is_priority)),
    )
    self._conn.commit()
    return overwrite

  def import_readings(
      self,
      guild_id: int,
      entries: list[tuple[str, str, bool]],
  ) -> set[str]:
    """(単語, 読み, 優先かどうか)をまとめて登録し、すでに読みがあった単語を返す。

    すでに読みがある単語は上書きしない。サウンドボードだけの単語には読みを足す。
    1つのトランザクションで書き、途中で失敗したら何も登録しない。
    単語の長さと件数の上限を越えるときは、何も登録せずに DictionaryLimitError を投げる。
    """
    gid = str(guild_id)
    existing: set[str] = set()
    with self._conn:
      rows = self._conn.execute(
        "SELECT word, reading FROM dict WHERE guild_id = ?",
        (gid,),
      ).fetchall()
      words = {word for word, _ in rows}
      existing.update(word for word, reading in rows if reading is not None)
      for word, _, _ in entries:
        self._check_word(word)
      new_rows = {
        word for word, _, _ in entries if word not in words
      }
      if len(words) + len(new_rows) > MAX_ENTRIES_PER_GUILD:
        raise DictionaryLimitError(
          f'辞書は1サーバー{MAX_ENTRIES_PER_GUILD}語までです。'
          f'今{len(words)}語入っているので、'
          f'{len(new_rows)}語を足すと越えてしまうため読み込みません'
        )
      added_here: set[str] = set()
      for word, reading, is_priority in entries:
        # 同じファイルに同じ単語が何度も出てくる場合、2番目以降の行は
        # 「すでに辞書にある」として扱い、1件目の読みを上書きしない。
        if word in existing or word in added_here:
          existing.add(word)
          continue
        self._conn.execute(
          """
          INSERT INTO dict (guild_id, word, reading, sound_id, is_priority, added_at)
          VALUES (?, ?, ?, NULL, ?, strftime('%s', 'now'))
          ON CONFLICT(guild_id, word) DO UPDATE SET
            reading     = excluded.reading,
            is_priority = excluded.is_priority,
            added_at    = excluded.added_at
          """,
          (gid, word, reading, int(is_priority)),
        )
        added_here.add(word)
    return existing

  def delete_reading(self, guild_id: int, word: str) -> Optional[str]:
    gid = str(guild_id)
    row = self._conn.execute(
      "SELECT reading, sound_id FROM dict WHERE guild_id = ? AND word = ?",
      (gid, word),
    ).fetchone()
    if row is None or row[0] is None:
      return None
    reading, sound_id = row
    if sound_id is not None:
      self._conn.execute(
        "UPDATE dict SET reading = NULL WHERE guild_id = ? AND word = ?",
        (gid, word),
      )
    else:
      self._conn.execute(
        "DELETE FROM dict WHERE guild_id = ? AND word = ?",
        (gid, word),
      )
    self._conn.commit()
    return reading

  def get_reading_entries(
      self,
      guild_id: int,
  ) -> list[tuple[str, str]]:
    rows = self._conn.execute(
      """
      SELECT word, reading
      FROM dict
      WHERE guild_id = ? AND reading IS NOT NULL
      ORDER BY added_at DESC
      """,
      (str(guild_id),),
    ).fetchall()
    return rows

  def add_sound(
      self,
      guild_id: int,
      word: str,
      sound_id: str,
      *,
      is_priority: bool,
      full_match: bool = True,
      trigger_user_id: Optional[str] = None,
  ) -> bool:
    gid = str(guild_id)
    self._check_word(word)
    row = self._conn.execute(
      "SELECT sound_id FROM dict WHERE guild_id = ? AND word = ?",
      (gid, word),
    ).fetchone()
    overwrite = row is not None and row[0] is not None
    if row is None:
      self._check_room(gid, 1)
    self._conn.execute(
      """
      INSERT INTO dict (
        guild_id, word, sound_id, reading, is_priority,
        full_match, trigger_user_id, added_at
      )
      VALUES (?, ?, ?, NULL, ?, ?, ?, strftime('%s', 'now'))
      ON CONFLICT(guild_id, word) DO UPDATE SET
        sound_id        = excluded.sound_id,
        is_priority     = excluded.is_priority,
        full_match      = excluded.full_match,
        trigger_user_id = excluded.trigger_user_id,
        added_at        = excluded.added_at
      """,
      (
        gid,
        word,
        sound_id,
        int(is_priority),
        int(full_match),
        trigger_user_id,
      ),
    )
    self._conn.commit()
    return overwrite

  def delete_sound(self, guild_id: int, word: str) -> Optional[str]:
    gid = str(guild_id)
    row = self._conn.execute(
      "SELECT sound_id, reading FROM dict WHERE guild_id = ? AND word = ?",
      (gid, word),
    ).fetchone()
    if row is None or row[0] is None:
      return None
    sound_id, reading = row
    if reading is not None:
      self._conn.execute(
        "UPDATE dict SET sound_id = NULL WHERE guild_id = ? AND word = ?",
        (gid, word),
      )
    else:
      self._conn.execute(
        "DELETE FROM dict WHERE guild_id = ? AND word = ?",
        (gid, word),
      )
    self._conn.commit()
    return sound_id

  def get_sound_entries(self, guild_id: int) -> list[tuple[
      str, str, int, Optional[str]
  ]]:
    rows = self._conn.execute(
      """
      SELECT word, sound_id, full_match, trigger_user_id
      FROM dict
      WHERE guild_id = ? AND sound_id IS NOT NULL
      ORDER BY added_at DESC
      """,
      (str(guild_id),),
    ).fetchall()
    return rows

  def invalidate_sound(self, guild_id: int | str, sound_id: str) -> None:
    gid = str(guild_id)
    sid = str(sound_id)
    self._conn.execute(
      "DELETE FROM dict WHERE guild_id = ? AND sound_id = ? AND reading IS NULL",
      (gid, sid),
    )
    self._conn.execute(
      "UPDATE dict SET sound_id = NULL WHERE guild_id = ? AND sound_id = ? AND reading IS NOT NULL",
      (gid, sid),
    )
    self._conn.commit()

  def delete_entry(self, guild_id: int, word: str) -> None:
    self._conn.execute(
      "DELETE FROM dict WHERE guild_id = ? AND word = ?",
      (str(guild_id), word),
    )
    self._conn.commit()

  def get_preprocessing_snapshot(self, guild_id: int) -> DictionarySnapshot:
    gid = str(guild_id)
    sound_rows = self._conn.execute(
      """
      SELECT word, sound_id, full_match, trigger_user_id
      FROM dict
      WHERE guild_id = ? AND sound_id IS NOT NULL
      """,
      (gid,),
    ).fetchall()
    reading_rows = self._conn.execute(
      """
      SELECT word, reading, is_priority
      FROM dict
      WHERE guild_id = ? AND reading IS NOT NULL
      ORDER BY added_at DESC
      """,
      (gid,),
    ).fetchall()
    common_rows = self._conn.execute(
      """
      SELECT word, reading
      FROM dict
      WHERE guild_id = '__common__' AND reading IS NOT NULL
      ORDER BY added_at DESC
      """
    ).fetchall()

    priority_readings = {}
    normal_readings = {}
    for word, reading, is_priority in reading_rows:
      target = priority_readings if is_priority else normal_readings
      target[word] = reading

    return DictionarySnapshot(
      sounds=tuple(
        SoundEntry(
          word=word,
          sound_id=sound_id,
          full_match=bool(full_match),
          trigger_user_id=trigger_user_id,
        )
        for word, sound_id, full_match, trigger_user_id in sound_rows
      ),
      priority_readings=priority_readings,
      normal_readings=normal_readings,
      common_readings=dict(common_rows),
    )

  def close(self) -> None:
    self._conn.close()
