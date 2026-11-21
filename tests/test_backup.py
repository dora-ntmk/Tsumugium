"""SQLiteの定時バックアップ（backup.py）の設定の読み方とローテーションのテスト。

`BACKUP_KEEP` を 0 や負数にすると作成したばかりのバックアップまで消え、
`BACKUP_TIMES` に範囲外の時刻（25:00 など）があると実行時刻の計算が失敗して
バックアップのタスクそのものが止まる。どちらも、動かしたまま安全な側へ寄せる。
"""

import os
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path

import backup as backup_module
from tests.support import RecordingNotifier, TempDirTestCase


class ParseBackupTimesTest(unittest.TestCase):
  def test_normal_times(self):
    self.assertEqual(
      backup_module.parse_backup_times('03:00,15:00'),
      [(3, 0), (15, 0)],
    )

  def test_spaces_around_the_times_are_ignored(self):
    self.assertEqual(backup_module.parse_backup_times(' 03:00 , 15:00 '), [(3, 0), (15, 0)])

  def test_empty_string_disables_backup(self):
    self.assertEqual(backup_module.parse_backup_times(''), [])

  def test_invalid_format_is_skipped(self):
    notifier = RecordingNotifier()
    self.assertEqual(
      backup_module.parse_backup_times('3時, 04:00', notifier),
      [(4, 0)],
    )
    self.assertEqual(len(notifier.reports), 1)

  def test_out_of_range_time_is_skipped(self):
    notifier = RecordingNotifier()
    self.assertEqual(
      backup_module.parse_backup_times('25:00,12:60,0:0', notifier),
      [(0, 0)],
    )
    self.assertEqual(len(notifier.reports), 2)

  def test_next_run_time_survives_invalid_times(self):
    """範囲外の時刻を書いても、次の実行時刻の計算で止まらない。"""
    times = backup_module.parse_backup_times('25:00,06:30')
    self.assertIsInstance(backup_module.next_run_time(times), datetime)


class IsBackupDayTest(unittest.TestCase):
  def test_interval_of_one_or_less_runs_every_day(self):
    self.assertTrue(backup_module.is_backup_day(1))
    self.assertTrue(backup_module.is_backup_day(0))
    self.assertTrue(backup_module.is_backup_day(-3))


class RotateBackupsTest(TempDirTestCase):
  def backup_dir(self):
    path = os.path.join(self.tmp_dir, 'backups')
    os.makedirs(path, exist_ok=True)
    return path

  def make_backups(self, names):
    directory = self.backup_dir()
    for name in names:
      Path(os.path.join(directory, name)).write_text('backup', encoding='utf-8')
    return directory

  def listed(self, directory, db_name):
    return sorted(
      path.name
      for path in Path(directory).glob(f'backup_{db_name}_*.db')
    )

  def test_keeps_the_newest_files(self):
    directory = self.make_backups([
      'backup_dict_20260101_000000.db',
      'backup_dict_20260102_000000.db',
      'backup_dict_20260103_000000.db',
    ])
    backup_module.rotate_backups('dict', directory, 2)
    self.assertEqual(
      self.listed(directory, 'dict'),
      ['backup_dict_20260102_000000.db', 'backup_dict_20260103_000000.db'],
    )

  def test_zero_keep_still_leaves_the_newest_one(self):
    directory = self.make_backups([
      'backup_dict_20260101_000000.db',
      'backup_dict_20260102_000000.db',
    ])
    backup_module.rotate_backups('dict', directory, 0)
    self.assertEqual(
      self.listed(directory, 'dict'),
      ['backup_dict_20260102_000000.db'],
    )

  def test_negative_keep_still_leaves_the_newest_one(self):
    directory = self.make_backups(['backup_dict_20260101_000000.db'])
    backup_module.rotate_backups('dict', directory, -5)
    self.assertEqual(
      self.listed(directory, 'dict'),
      ['backup_dict_20260101_000000.db'],
    )

  def test_migration_backup_is_not_rotated(self):
    directory = self.make_backups([
      'backup_config_20260101_000000_v3-latest.db',
      'backup_config_20260102_000000.db',
    ])
    backup_module.rotate_backups('config', directory, 1)
    self.assertEqual(
      self.listed(directory, 'config'),
      [
        'backup_config_20260101_000000_v3-latest.db',
        'backup_config_20260102_000000.db',
      ],
    )

  def test_run_backup_with_zero_keep_leaves_one_backup(self):
    db_path = self.tmp_path('db', 'dict.db')
    conn = sqlite3.connect(db_path)
    conn.execute('CREATE TABLE dict (word TEXT)')
    conn.commit()
    conn.close()
    directory = self.backup_dir()
    backup_module.run_backup([db_path], directory, 0, RecordingNotifier())
    self.assertEqual(len(self.listed(directory, 'dict')), 1)


if __name__ == '__main__':
  unittest.main()
