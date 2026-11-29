"""/dict と /sounddict がサーバーの中でだけ使えることのテスト。

Discord側のコマンド一覧（`guild_only`）と、実行時の check の両方を確かめる。
check が無かったころは、サーバー外から呼ぶと `ctx.guild.id` で例外になり、
その traceback が運営者へのDMへ流れていた。
"""

import unittest
from types import SimpleNamespace

import discord

from sound_dict import SoundDict, SoundDictView
from tests.support import RecordingNotifier, TempDirTestCase
from word_dict import DictManager, WordDict


class RecordingTree:
  """add_command で登録されたコマンドを覚えておく偽物。"""

  def __init__(self):
    self.registered = []

  def add_command(self, command, *args, **kwargs):
    self.registered.append(command)
    return command


def find_group(tree, name):
  for command in tree.registered:
    if isinstance(command, discord.app_commands.Group) and command.name == name:
      return command
  raise AssertionError(f'{name} グループが登録されていません')


def commands_of(group):
  return {command.name: command for command in group.commands}


def rejects_private_message(command) -> bool:
  """サーバー外（guild が無い）で呼んだときに check が断るか。"""
  interaction = SimpleNamespace(guild=None)
  for check in command.checks:
    try:
      check(interaction)
    except discord.app_commands.NoPrivateMessage:
      return True
  return False


class DictCommandGuardTest(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.notifier = RecordingNotifier()
    self.dict_manager = DictManager(self.tmp_path('dict.db'), self.notifier)
    self.addCleanup(self.dict_manager.close)
    self.tree = RecordingTree()
    WordDict(
      None,
      self.tree,
      self.dict_manager,
      server_config=None,
      error_notifier=self.notifier,
    )
    self.sound_tree = RecordingTree()
    SoundDictView(
      None,
      self.sound_tree,
      SoundDict(self.dict_manager),
      self.dict_manager,
      None,
      None,
      error_notifier=self.notifier,
    )

  def test_both_groups_are_guild_only(self):
    """登録されないよう Discord へ知らせる（dm_permission=False）。"""
    self.assertTrue(find_group(self.tree, 'dict').guild_only)
    self.assertTrue(find_group(self.sound_tree, 'sounddict').guild_only)

  def test_dict_commands_refuse_use_outside_a_guild(self):
    commands = commands_of(find_group(self.tree, 'dict'))
    for name in ('add', 'del', 'view'):
      with self.subTest(command=name):
        self.assertTrue(rejects_private_message(commands[name]))

  def test_sounddict_commands_refuse_use_outside_a_guild(self):
    commands = commands_of(find_group(self.sound_tree, 'sounddict'))
    for name in ('add', 'del', 'view'):
      with self.subTest(command=name):
        self.assertTrue(rejects_private_message(commands[name]))

  def test_inside_a_guild_the_check_passes(self):
    commands = commands_of(find_group(self.tree, 'dict'))
    interaction = SimpleNamespace(guild=SimpleNamespace(id=1))
    for check in commands['add'].checks:
      self.assertTrue(check(interaction))

  def test_export_and_import_still_require_manage_guild(self):
    """export・import はサーバー管理者だけ。この制限は変えない。"""
    commands = commands_of(find_group(self.tree, 'dict'))
    interaction = SimpleNamespace(
      guild=SimpleNamespace(id=1),
      permissions=discord.Permissions.none(),
    )
    for name in ('export', 'import'):
      with self.subTest(command=name):
        with self.assertRaises(discord.app_commands.MissingPermissions):
          for check in commands[name].checks:
            check(interaction)


if __name__ == '__main__':
  unittest.main()
