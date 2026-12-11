"""サーバーごとの /user-reading と旧設定リセット通知DMのテスト。"""

import sqlite3
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

from cogs.lifecycle_cog import LifecycleCog
from cogs.user_cog import UserCog
from presentation.embeds import EmbedType, embed_color
from repositories.user_config_repository import UserConfigRepository
from services.connection_service import ConnectionService
from services.speech_service import SpeechService
from services.user_reading_service import UserReadingService, make_reset_notice_layout
from tests.support import (
  DUMMY_GUILD_ID,
  DUMMY_OTHER_GUILD_ID,
  DUMMY_OTHER_USER_ID,
  DUMMY_USER_ID,
  RecordingNotifier,
  TempDirTestCase,
)
from word_dict import DictManager


def _http_exception(cls, status: int, message: str = "error"):
  return cls(SimpleNamespace(status=status, reason=message), message)


def _extract_layout(kwargs):
  view = kwargs["view"]
  container = view.children[0]
  text = container.children[0].content
  return view, container, text


def _make_legacy_users_db(db_path: str, entries: list[tuple[int | str, str]]) -> None:
  conn = sqlite3.connect(db_path)
  try:
    conn.execute("CREATE TABLE user_settings (user_id TEXT PRIMARY KEY, reading TEXT)")
    for user_id, reading in entries:
      conn.execute(
        "INSERT INTO user_settings (user_id, reading) VALUES (?, ?)",
        (str(user_id), reading),
      )
    conn.commit()
  finally:
    conn.close()


class UserReadingServiceTest(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.repo = UserConfigRepository(self.tmp_path("db", "users.db"))
    self.addCleanup(self.repo.close)
    self.service = UserReadingService(self.repo)

  def test_get_reading_is_isolated_per_guild(self):
    user = SimpleNamespace(id=DUMMY_USER_ID, display_name="ひょうじ")
    self.repo.set_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID, "さばいち")
    self.assertEqual(self.service.get_reading(DUMMY_GUILD_ID, user), "さばいち")
    self.assertEqual(self.service.get_reading(DUMMY_OTHER_GUILD_ID, user), "ひょうじ")


class ResetNoticeNotificationTest(TempDirTestCase, unittest.IsolatedAsyncioTestCase):
  def _open_migrated_service(self, entries: list[tuple[int | str, str]]):
    db_path = self.tmp_path("db", "users.db")
    _make_legacy_users_db(db_path, entries)
    repo = UserConfigRepository(db_path)
    self.addCleanup(repo.close)
    return repo, UserReadingService(repo)

  async def test_notify_sends_components_v2_dm_and_clears_notice(self):
    repo, service = self._open_migrated_service([(DUMMY_USER_ID, "*たろう*")])
    send = mock.AsyncMock()
    user = SimpleNamespace(send=send)
    client = SimpleNamespace(
      get_user=mock.Mock(return_value=None),
      fetch_user=mock.AsyncMock(return_value=user),
    )

    result = await service.notify_reset_users(client, delay=0)

    self.assertEqual(result, (1, 0, 0))
    client.fetch_user.assert_awaited_once_with(DUMMY_USER_ID)
    kwargs = send.await_args.kwargs
    view, container, text = _extract_layout(kwargs)
    self.assertIsInstance(view, discord.ui.LayoutView)
    self.assertEqual(container.accent_colour, embed_color(EmbedType.INFO))
    self.assertIn("## 名前の読み方設定がサーバーごとに変更されました", text)
    self.assertIn("`/user-reading` が、全サーバー共通から **サーバーごとの設定** に変更されました。", text)
    self.assertIn(r"- 以前の読み方: \*たろう\*", text)
    self.assertIn("使用する場合は、対象のサーバー内で `/user-reading` を実行して再設定してください。", text)
    allowed = kwargs["allowed_mentions"]
    self.assertFalse(allowed.everyone)
    self.assertFalse(allowed.users)
    self.assertFalse(allowed.roles)
    self.assertEqual(repo.get_pending_reset_notices(), [])

  async def test_permanent_errors_complete_notice_and_continue(self):
    third_user_id = 222222222222222224
    fourth_user_id = 222222222222222225
    repo, service = self._open_migrated_service([
      (DUMMY_USER_ID, "いち"),
      (DUMMY_OTHER_USER_ID, "に"),
      (third_user_id, "さん"),
      (fourth_user_id, "よん"),
    ])
    users = {
      DUMMY_USER_ID: SimpleNamespace(
        send=mock.AsyncMock(side_effect=_http_exception(discord.Forbidden, 403)),
      ),
      third_user_id: SimpleNamespace(
        send=mock.AsyncMock(side_effect=_http_exception(discord.HTTPException, 400)),
      ),
      fourth_user_id: SimpleNamespace(send=mock.AsyncMock()),
    }

    async def fake_fetch(uid):
      if uid == DUMMY_OTHER_USER_ID:
        raise _http_exception(discord.NotFound, 404)
      return users[uid]

    client = SimpleNamespace(
      get_user=mock.Mock(side_effect=lambda uid: users.get(uid)),
      fetch_user=mock.AsyncMock(side_effect=fake_fetch),
    )

    result = await service.notify_reset_users(client, delay=0)

    self.assertEqual(result, (1, 3, 0))
    users[fourth_user_id].send.assert_awaited_once()
    self.assertEqual(repo.get_pending_reset_notices(), [])

  async def test_transient_errors_keep_notice_for_next_startup_retry(self):
    third_user_id = 222222222222222224
    repo, service = self._open_migrated_service([
      (DUMMY_USER_ID, "いち"),
      (DUMMY_OTHER_USER_ID, "に"),
      (third_user_id, "さん"),
    ])
    users = {
      DUMMY_USER_ID: SimpleNamespace(
        send=mock.AsyncMock(side_effect=_http_exception(discord.HTTPException, 429)),
      ),
      DUMMY_OTHER_USER_ID: SimpleNamespace(
        send=mock.AsyncMock(side_effect=_http_exception(discord.HTTPException, 503)),
      ),
      third_user_id: SimpleNamespace(
        send=mock.AsyncMock(side_effect=OSError("network down")),
      ),
    }
    client = SimpleNamespace(
      get_user=mock.Mock(side_effect=lambda uid: users[uid]),
      fetch_user=mock.AsyncMock(),
    )

    first = await service.notify_reset_users(client, delay=0)
    self.assertEqual(first, (0, 0, 3))
    self.assertEqual(len(repo.get_pending_reset_notices()), 3)

    for user in users.values():
      user.send = mock.AsyncMock()
    second = await service.notify_reset_users(client, delay=0)
    self.assertEqual(second, (3, 0, 0))
    self.assertEqual(repo.get_pending_reset_notices(), [])


class UserCogTest(TempDirTestCase, unittest.IsolatedAsyncioTestCase):
  def setUp(self):
    super().setUp()
    self.repo = UserConfigRepository(self.tmp_path("db", "users.db"))
    self.addCleanup(self.repo.close)
    self.client = discord.Client(intents=discord.Intents.none())
    self.tree = discord.app_commands.CommandTree(self.client)
    self.cog = UserCog(self.tree, self.repo, RecordingNotifier())

  def test_commands_are_guild_only_and_disallow_dms_and_user_installs(self):
    for name in ("user-reading", "user-reading-reset"):
      with self.subTest(command=name):
        cmd = self.tree.get_command(name)
        self.assertTrue(cmd.guild_only)
        payload = cmd.to_dict(self.tree)
        self.assertFalse(payload["dm_permission"])
        self.assertEqual(payload["contexts"], [0])
        self.assertEqual(payload["integration_types"], [0])

  def _make_ctx(self, guild_id: int | None):
    return SimpleNamespace(
      guild=None if guild_id is None else SimpleNamespace(id=guild_id),
      user=SimpleNamespace(id=DUMMY_USER_ID),
      response=SimpleNamespace(
        defer=mock.AsyncMock(),
        send_message=mock.AsyncMock(),
      ),
      edit_original_response=mock.AsyncMock(),
    )

  async def test_outside_guild_is_rejected_with_components_v2(self):
    for name, args in (("user-reading", ("たろう",)), ("user-reading-reset", ())):
      with self.subTest(command=name):
        ctx = self._make_ctx(None)
        await self.tree.get_command(name).callback(ctx, *args)
        ctx.response.defer.assert_not_awaited()
        kwargs = ctx.response.send_message.await_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        self.assertNotIn("embed", kwargs)
        view, container, text = _extract_layout(kwargs)
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertEqual(container.accent_colour, embed_color(EmbedType.ERROR))
        self.assertIn("## サーバー専用コマンドです。", text)
        self.assertIn("DMでは使用できません。", text)

  async def test_set_validation_error_and_reset_responses_in_guild(self):
    set_cmd = self.tree.get_command("user-reading")
    reset_cmd = self.tree.get_command("user-reading-reset")

    ctx = self._make_ctx(DUMMY_GUILD_ID)
    await set_cmd.callback(ctx, "たろう")
    ctx.response.defer.assert_awaited_once_with(ephemeral=True)
    self.assertEqual(self.repo.get_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID), "たろう")
    self.assertIsNone(self.repo.get_user_reading(DUMMY_OTHER_GUILD_ID, DUMMY_USER_ID))
    _, container, text = _extract_layout(ctx.edit_original_response.await_args.kwargs)
    self.assertEqual(container.accent_colour, embed_color(EmbedType.SUCCESS))
    self.assertIn("## 設定完了", text)
    self.assertIn("このサーバーでの読み方を「たろう」に設定しました", text)

    ctx_invalid = self._make_ctx(DUMMY_GUILD_ID)
    await set_cmd.callback(ctx_invalid, "   ")
    _, container, text = _extract_layout(ctx_invalid.edit_original_response.await_args.kwargs)
    self.assertEqual(container.accent_colour, embed_color(EmbedType.ERROR))
    self.assertIn("## 設定失敗", text)
    self.assertIn("読み方は空にできません", text)

    ctx_reset = self._make_ctx(DUMMY_GUILD_ID)
    await reset_cmd.callback(ctx_reset)
    self.assertIsNone(self.repo.get_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID))
    _, container, text = _extract_layout(ctx_reset.edit_original_response.await_args.kwargs)
    self.assertEqual(container.accent_colour, embed_color(EmbedType.SUCCESS))
    self.assertIn("## リセット完了", text)
    self.assertIn("このサーバーでの読み方の設定を削除しました", text)

    ctx_noop = self._make_ctx(DUMMY_GUILD_ID)
    await reset_cmd.callback(ctx_noop)
    _, container, text = _extract_layout(ctx_noop.edit_original_response.await_args.kwargs)
    self.assertEqual(container.accent_colour, embed_color(EmbedType.INFO))
    self.assertIn("## リセット不要", text)
    self.assertIn("このサーバーでは読み方が設定されていません", text)


class ServiceGuildWiringTest(TempDirTestCase, unittest.IsolatedAsyncioTestCase):
  def setUp(self):
    super().setUp()
    self.repo = UserConfigRepository(self.tmp_path("db", "users.db"))
    self.addCleanup(self.repo.close)
    self.repo.set_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID, "さばいち")
    self.user_reading_service = UserReadingService(self.repo)
    self.dict_manager = DictManager(self.tmp_path("db", "dict.db"), RecordingNotifier())
    self.addCleanup(self.dict_manager.close)

  def test_speech_service_resolves_mentions_per_guild(self):
    speech = SpeechService(
      vvtts=None,
      server_config=mock.MagicMock(),
      dict_manager=self.dict_manager,
      voice_service=mock.MagicMock(),
      user_reading_service=self.user_reading_service,
    )
    mention_user = SimpleNamespace(id=DUMMY_USER_ID, display_name="ひょうじ", bot=False)
    guild1 = SimpleNamespace(
      id=DUMMY_GUILD_ID,
      get_member=lambda uid: mention_user if uid == DUMMY_USER_ID else None,
      get_channel=lambda cid: None,
      get_role=lambda rid: None,
    )
    guild2 = SimpleNamespace(
      id=DUMMY_OTHER_GUILD_ID,
      get_member=lambda uid: mention_user if uid == DUMMY_USER_ID else None,
      get_channel=lambda cid: None,
      get_role=lambda rid: None,
    )
    text1, _, _, _ = speech._preprocess(
      f"<@{DUMMY_USER_ID}> こんにちは", guild1, [], [mention_user], DUMMY_OTHER_USER_ID,
    )
    text2, _, _, _ = speech._preprocess(
      f"<@{DUMMY_USER_ID}> こんにちは", guild2, [], [mention_user], DUMMY_OTHER_USER_ID,
    )
    self.assertIn("さばいちへのメンション", text1)
    self.assertIn("ひょうじへのメンション", text2)

  async def test_connection_service_resolves_access_notice_per_guild(self):
    server_config = mock.MagicMock()
    server_config.get.return_value = 8
    server_config.volume_to_vvtts.return_value = 1.0
    server_config.speed_to_vvtts.return_value = 1.0
    speech = mock.MagicMock()
    speech.generate = mock.AsyncMock(return_value=None)
    connection = ConnectionService(
      server_config=server_config,
      dict_manager=self.dict_manager,
      speech_service=speech,
      voice_service=mock.MagicMock(),
      error_notifier=RecordingNotifier(),
      user_reading_service=self.user_reading_service,
    )
    member = SimpleNamespace(id=DUMMY_USER_ID, display_name="ひょうじ")

    await connection.enqueue_notice(SimpleNamespace(id=DUMMY_GUILD_ID), member, joined=True)
    self.assertEqual(speech.generate.await_args.args[0], "さばいちさんが入室しました")

    await connection.enqueue_notice(SimpleNamespace(id=DUMMY_OTHER_GUILD_ID), member, joined=True)
    self.assertEqual(speech.generate.await_args.args[0], "ひょうじさんが入室しました")


class LifecycleUserReadingTest(TempDirTestCase, unittest.IsolatedAsyncioTestCase):
  def setUp(self):
    super().setUp()
    db_path = self.tmp_path("db", "users.db")
    _make_legacy_users_db(db_path, [(DUMMY_USER_ID, "たろう")])
    self.repo = UserConfigRepository(db_path)
    self.addCleanup(self.repo.close)
    self.user_reading_service = UserReadingService(self.repo)
    self.events = {}

    def register_event(func):
      self.events[func.__name__] = func
      return func

    self.client = SimpleNamespace(
      event=register_event,
      guilds=[SimpleNamespace(id=DUMMY_GUILD_ID)],
    )
    self.server_config = mock.MagicMock()
    self.server_config.get_all_guild_ids.return_value = {
      str(DUMMY_GUILD_ID),
      str(DUMMY_OTHER_GUILD_ID),
    }
    self.notifier = RecordingNotifier()
    self.cog = LifecycleCog(
      self.client,
      tree=SimpleNamespace(sync=mock.AsyncMock()),
      server_config=self.server_config,
      dict_manager=mock.MagicMock(),
      sound_boards=SimpleNamespace(refresh=mock.AsyncMock(), remove_guild=mock.MagicMock()),
      backup_databases=[],
      status_service=SimpleNamespace(update=mock.AsyncMock(), schedule_update=mock.MagicMock()),
      error_notifier=self.notifier,
      user_config=self.repo,
      user_reading_service=self.user_reading_service,
    )

  async def test_on_ready_cleans_removed_guilds_and_starts_notice_task_once(self):
    self.repo.set_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID, "のこる")
    self.repo.set_user_reading(DUMMY_OTHER_GUILD_ID, DUMMY_USER_ID, "きえる")

    with mock.patch("cogs.lifecycle_cog.start_backup", return_value=None):
      await self.events["on_ready"]()
      await self.events["on_ready"]()

    self.assertEqual(self.repo.get_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID), "のこる")
    self.assertIsNone(self.repo.get_user_reading(DUMMY_OTHER_GUILD_ID, DUMMY_USER_ID))
    self.assertEqual(self.notifier.tasks.count("user reading reset notices"), 1)

  async def test_on_guild_remove_clears_guild_user_readings(self):
    self.repo.set_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID, "きえる")
    self.repo.set_user_reading(DUMMY_OTHER_GUILD_ID, DUMMY_USER_ID, "のこる")
    self.cog.dict_manager.get_entries.return_value = {}

    await self.events["on_guild_remove"](SimpleNamespace(id=DUMMY_GUILD_ID, name="dummy"))

    self.assertIsNone(self.repo.get_user_reading(DUMMY_GUILD_ID, DUMMY_USER_ID))
    self.assertEqual(self.repo.get_user_reading(DUMMY_OTHER_GUILD_ID, DUMMY_USER_ID), "のこる")

  def test_make_reset_notice_layout_exists(self):
    layout = make_reset_notice_layout("たろう")
    self.assertIsInstance(layout.view, discord.ui.LayoutView)


if __name__ == "__main__":
  unittest.main()
