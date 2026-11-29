"""辞書の単語の長さと、1サーバーあたりの件数の上限のテスト。

読み辞書の行はメッセージ1件ごとに前処理へ渡すため、無制限に増えると
1メッセージあたりの処理とメモリが増え続ける。ここで上限を確かめる。
"""

import unittest
from unittest import mock

from repositories import dictionary_repository as dict_repo
from repositories.dictionary_repository import DictionaryRepository
from services import dictionary_transfer_service as dict_transfer
from tests.support import (
  DUMMY_GUILD_ID,
  DUMMY_OTHER_GUILD_ID,
  DUMMY_SOUND_ID,
  RecordingNotifier,
  TempDirTestCase,
)
from word_dict import DictManager


class RepositoryLimitTest(TempDirTestCase):
  """DictionaryRepository が、書き込む前に上限を確かめる。"""

  def setUp(self):
    super().setUp()
    self.notifier = RecordingNotifier()
    self.repo =DictionaryRepository(self.tmp_path('dict.db'), self.notifier)
    self.addCleanup(self.repo.close)

  def test_add_reading_rejects_too_long_word(self):
    word = 'あ' * (dict_repo.MAX_WORD_LENGTH + 1)
    with self.assertRaises(dict_repo.DictionaryLimitError):
      self.repo.add_reading(DUMMY_GUILD_ID, word, 'よむ', is_priority=False)
    self.assertEqual(self.repo.get_reading_entries(DUMMY_GUILD_ID), [])

  def test_add_sound_rejects_too_long_word(self):
    word = 'あ' * (dict_repo.MAX_WORD_LENGTH + 1)
    with self.assertRaises(dict_repo.DictionaryLimitError):
      self.repo.add_sound(
        DUMMY_GUILD_ID,
        word,
        DUMMY_SOUND_ID,
        is_priority=False,
      )
    self.assertEqual(self.repo.get_sound_entries(DUMMY_GUILD_ID), [])

  def test_add_reading_rejected_when_over_count_limit(self):
    with mock.patch.object(dict_repo, 'MAX_ENTRIES_PER_GUILD', 2):
      self.repo.add_reading(DUMMY_GUILD_ID, 'ねこ', 'にゃん', is_priority=False)
      self.repo.add_reading(DUMMY_GUILD_ID, 'いぬ', 'わん', is_priority=False)
      with self.assertRaises(dict_repo.DictionaryLimitError):
        self.repo.add_reading(DUMMY_GUILD_ID, 'とり', 'ぴよ', is_priority=False)
    self.assertEqual(
      sorted(word for word, _ in self.repo.get_reading_entries(DUMMY_GUILD_ID)),
      ['いぬ', 'ねこ'],
    )

  def test_overwrite_is_not_counted_as_a_new_word(self):
    with mock.patch.object(dict_repo, 'MAX_ENTRIES_PER_GUILD', 2):
      self.repo.add_reading(DUMMY_GUILD_ID, 'ねこ', 'にゃん', is_priority=False)
      self.repo.add_reading(DUMMY_GUILD_ID, 'いぬ', 'わん', is_priority=False)
      # 同じ単語の上書きは行を増やさない ので、上限を越えない
      self.repo.add_reading(DUMMY_GUILD_ID, 'ねこ', 'にゃー', is_priority=False)
    self.assertEqual(len(self.repo.get_reading_entries(DUMMY_GUILD_ID)), 2)
    self.assertIn(
      ('ねこ', 'にゃー'),
      self.repo.get_reading_entries(DUMMY_GUILD_ID),
    )

  def test_count_limit_is_per_guild(self):
    with mock.patch.object(dict_repo, 'MAX_ENTRIES_PER_GUILD', 2):
      self.repo.add_reading(DUMMY_GUILD_ID, 'ねこ', 'にゃん', is_priority=False)
      self.repo.add_reading(DUMMY_GUILD_ID, 'いぬ', 'わん', is_priority=False)
      self.repo.add_reading(
        DUMMY_OTHER_GUILD_ID,
        'とり',
        'ぴよ',
        is_priority=False,
      )
    self.assertEqual(len(self.repo.get_reading_entries(DUMMY_GUILD_ID)), 2)
    self.assertEqual(len(self.repo.get_reading_entries(DUMMY_OTHER_GUILD_ID)), 1)

  def test_import_rejected_when_over_count_limit(self):
    self.repo.add_reading(DUMMY_GUILD_ID, 'ねこ', 'にゃん', is_priority=False)
    self.repo.add_reading(DUMMY_GUILD_ID, 'いぬ', 'わん', is_priority=False)
    entries = [('とり', 'ぴよ', False), ('うさぎ', 'ぴょん', False)]
    with mock.patch.object(dict_repo, 'MAX_ENTRIES_PER_GUILD', 3):
      with self.assertRaises(dict_repo.DictionaryLimitError):
        self.repo.import_readings(DUMMY_GUILD_ID, entries)
    # 1つのトランザクションなので、途中で断ったときは何も増えていない
    self.assertEqual(len(self.repo.get_reading_entries(DUMMY_GUILD_ID)), 2)

  def test_import_rejects_too_long_word(self):
    word = 'あ' * (dict_repo.MAX_WORD_LENGTH + 1)
    with self.assertRaises(dict_repo.DictionaryLimitError):
      self.repo.import_readings(DUMMY_GUILD_ID, [(word, 'よむ', False)])
    self.assertEqual(self.repo.get_reading_entries(DUMMY_GUILD_ID), [])

  def test_import_within_limit_succeeds(self):
    entries = [('ねこ', 'にゃん', False), ('いぬ', 'わん', False)]
    with mock.patch.object(dict_repo, 'MAX_ENTRIES_PER_GUILD', 2):
      self.repo.import_readings(DUMMY_GUILD_ID, entries)
    self.assertEqual(len(self.repo.get_reading_entries(DUMMY_GUILD_ID)), 2)


class DictManagerLimitTest(TempDirTestCase):
  """コマンドが分岐できるよう、読み方の長さのエラーと上限のエラーを分ける。"""

  def setUp(self):
    super().setUp()
    self.manager = DictManager(self.tmp_path('dict.db'), RecordingNotifier())
    self.addCleanup(self.manager.close)

  def test_add_reports_limit_error_for_too_long_word(self):
    word = 'あ' * (dict_repo.MAX_WORD_LENGTH + 1)
    with self.assertRaises(dict_repo.DictionaryLimitError):
      self.manager.add(DUMMY_GUILD_ID, word, 'よむ')

  def test_too_long_reading_is_not_a_limit_error(self):
    """読み方の50文字の上限は今までどおりの ValueError('too_long')。"""
    with self.assertRaises(ValueError) as caught:
      self.manager.add(DUMMY_GUILD_ID, 'ねこ', 'あ' * 51)
    self.assertNotIsInstance(caught.exception, dict_repo.DictionaryLimitError)

  def test_import_reports_limit_error(self):
    text = '# exported_test.dict\nねこ,にゃん\nいぬ,わん\n'
    with mock.patch.object(dict_repo, 'MAX_ENTRIES_PER_GUILD', 2):
      self.manager.import_data(DUMMY_GUILD_ID, text.encode('utf-8'))
      with self.assertRaises(dict_repo.DictionaryLimitError):
        self.manager.import_data(DUMMY_GUILD_ID, 'とり,ぴよ\n'.encode('utf-8'))


class TransferWordLengthTest(unittest.TestCase):
  """/dict import の行読みは、長い単語を失敗として戻す（ファイル全体は止まらない）。"""

  def test_too_long_word_is_a_line_failure(self):
    word = 'あ' * (dict_transfer.MAX_WORD_LENGTH + 1)
    parsed = dict_transfer.parse_import(f'{word},にゃん\nねこ,にゃん\n')
    self.assertEqual(len(parsed.entries), 1)
    self.assertEqual(parsed.entries[0].word, 'ねこ')
    self.assertEqual(len(parsed.failures), 1)
    self.assertEqual(parsed.failures[0].reason, dict_transfer.REASON_WORD_TOO_LONG)

  def test_word_at_the_limit_is_accepted(self):
    word = 'あ' * dict_transfer.MAX_WORD_LENGTH
    parsed = dict_transfer.parse_import(f'{word},にゃん\n')
    self.assertEqual(len(parsed.entries), 1)
    self.assertEqual(parsed.failures, [])


if __name__ == '__main__':
  unittest.main()
