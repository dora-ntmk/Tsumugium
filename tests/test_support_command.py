"""/support と /support-admin（Repository・表示・コマンド）のテスト。"""

import asyncio
import contextlib
import sqlite3
import unittest
from types import SimpleNamespace
from unittest import mock

import discord
from discord import app_commands

from cogs.announcement_cog import (
  AnnouncementForm,
  AnnouncementModal,
  ConfirmView,
  RetryView,
)
from cogs.support_cog import SupportCog
from presentation.announcement_layout import SUPPORT_FOOTER, make_support_layout
from presentation.embeds import EmbedType, embed_color
from repositories.guild_config_repository import GuildConfigRepository
from repositories.support_repository import SupportRepository
from services.announcement_service import (
  MAX_BODY_LENGTH,
  MAX_IMAGE_BYTES,
  MAX_TITLE_LENGTH,
  AnnouncementError,
)
from tests.support import (
  DUMMY_GUILD_ID,
  DUMMY_OTHER_USER_ID,
  DUMMY_USER_ID,
  RecordingNotifier,
  TempDirTestCase,
)


NOW = 1_800_000_000
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class Clock:
  def __init__(self, now=NOW):
    self.now = now

  def __call__(self):
    return self.now


def walk(view):
  return list(view.walk_children())


def texts(view):
  return [item.content for item in walk(view) if isinstance(item, discord.ui.TextDisplay)]


class FakeResponse:
  def __init__(self):
    self.done = False
    self.modal = None
    self.sent = []
    self.edited = None

  def is_done(self):
    return self.done

  async def send_modal(self, modal):
    self.done = True
    self.modal = modal

  async def send_message(self, **kwargs):
    self.done = True
    self.sent.append(kwargs)

  async def defer(self, **kwargs):
    self.done = True

  async def edit_message(self, **kwargs):
    self.done = True
    self.edited = kwargs


class FakeMessage:
  def __init__(self, kwargs):
    self.sent = kwargs
    self.edits = []

  async def edit(self, **kwargs):
    self.edits.append(kwargs)


class FakeFollowup:
  def __init__(self):
    self.sent = []
    self.messages = []

  async def send(self, **kwargs):
    self.sent.append(kwargs)
    message = FakeMessage(kwargs)
    self.messages.append(message)
    return message


class FakeInteraction:
  def __init__(self, user_id=DUMMY_USER_ID, *, guild=None, channel=None, app_permissions=None):
    self.user = SimpleNamespace(id=user_id)
    self.guild = guild
    self.channel = channel
    self.app_permissions = app_permissions
    self.response = FakeResponse()
    self.followup = FakeFollowup()
    self.edited_original = []

  async def edit_original_response(self, **kwargs):
    self.edited_original.append(kwargs)


class FakeAttachment:
  def __init__(self, data, size=None):
    self.data = data
    self.size = len(data) if size is None else size
    self.read = mock.AsyncMock(return_value=data)


def fill(modal, *, title="サポート案内", body="お問い合わせはこちら", link_url="", link_label="", uploads=()):
  modal.title_input._value = title
  modal.body_input._value = body
  modal.link_url_input._value = link_url
  modal.link_label_input._value = link_label
  modal.image_input._values = list(uploads)


class SupportRepositoryTest(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.repository = SupportRepository(self.tmp_path("db", "config.db"))
    self.addCleanup(self.repository.close)

  def test_shares_config_db_with_guild_config(self):
    db_path = self.tmp_path("db", "shared.db")
    guild_config = GuildConfigRepository(db_path, error_notifier=RecordingNotifier())
    self.addCleanup(guild_config.close)
    repo = SupportRepository(db_path)
    self.addCleanup(repo.close)
    repo.save(title="t", body="b", updated_at=NOW)
    with contextlib.closing(sqlite3.connect(db_path)) as conn:
      tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    self.assertTrue({"guild_config", "support_message"} <= tables)

  def test_get_save_overwrite_and_delete(self):
    self.assertIsNone(self.repository.get())

    first = self.repository.save(
      title="初回",
      body="本文1",
      image=PNG,
      image_name="image.png",
      link_url="https://example.com/1",
      link_label="リンク1",
      updated_at=NOW,
    )
    self.assertEqual(first.id, 1)
    self.assertEqual(first.title, "初回")
    self.assertEqual(first.image, PNG)
    self.assertEqual(first.created_at, NOW)

    updated = self.repository.save(
      title="更新",
      body="本文2",
      updated_at=NOW + 10,
    )
    self.assertEqual(updated.id, 1)
    self.assertEqual(updated.title, "更新")
    self.assertIsNone(updated.image)
    self.assertIsNone(updated.link_url)
    self.assertEqual(self.repository.get().title, "更新")

    self.assertTrue(self.repository.delete())
    self.assertIsNone(self.repository.get())
    self.assertFalse(self.repository.delete())


class SupportLayoutTest(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.repository = SupportRepository(self.tmp_path("db", "config.db"))
    self.addCleanup(self.repository.close)

  def test_unset_layout_shows_title_and_subtext_footer_only(self):
    layout = make_support_layout(None)
    container = layout.view.children[0]
    self.assertIsInstance(container, discord.ui.Container)
    self.assertEqual(container.accent_colour, embed_color(EmbedType.INFO))
    self.assertEqual(texts(layout.view), [f"## サポート\n{SUPPORT_FOOTER}"])
    self.assertFalse(any(isinstance(item, discord.ui.Separator) for item in walk(layout.view)))
    lines = SUPPORT_FOOTER.splitlines()
    self.assertEqual(len(lines), 2)
    self.assertTrue(all(line.startswith("-# ") for line in lines))
    self.assertIn("https://github.com/dora-ntmk/Tsumugium", SUPPORT_FOOTER)
    self.assertIn("https://github.com/dora-ntmk/Tsumugium/issues", SUPPORT_FOOTER)

  def test_configured_layout_shows_content_image_link_and_footer(self):
    support = self.repository.save(
      title="案内",
      body="本文です",
      image=PNG,
      image_name="image.png",
      link_url="https://example.com/help",
      updated_at=NOW,
    )
    layout = make_support_layout(support)
    children = layout.container.children
    self.assertEqual(
      [type(item).__name__ for item in children],
      ["TextDisplay", "Separator", "Section", "MediaGallery", "Separator", "TextDisplay"],
    )
    self.assertEqual(children[0].content, "## サポート")
    self.assertEqual(children[2].children[0].content, "## 案内\n本文です")
    self.assertEqual(children[2].accessory.url, "https://example.com/help")
    self.assertEqual(children[2].accessory.label, "詳しくはこちら")
    self.assertEqual(len(layout.files), 1)
    self.assertEqual(children[3].items[0].media.url, f"attachment://{layout.files[0].filename}")
    self.assertEqual(children[5].content, SUPPORT_FOOTER)

  def test_without_image_permission_omits_image(self):
    support = self.repository.save(
      title="案内",
      body="本文",
      image=PNG,
      image_name="image.png",
      updated_at=NOW,
    )
    layout = make_support_layout(support, include_images=False)
    self.assertEqual(layout.files, [])
    self.assertFalse(any(isinstance(item, discord.ui.MediaGallery) for item in walk(layout.view)))
    self.assertIn(SUPPORT_FOOTER, texts(layout.view))

  def test_maximum_content_fits_discord_limits(self):
    support = self.repository.save(
      title="あ" * MAX_TITLE_LENGTH,
      body="い" * MAX_BODY_LENGTH,
      image=PNG,
      image_name="image.png",
      link_url="https://example.com/" + "a" * 400,
      link_label="う" * 80,
      updated_at=NOW,
    )
    layout = make_support_layout(support, header="ヘッダー")
    self.assertLessEqual(layout.view.content_length(), 4000)
    self.assertLessEqual(layout.view.total_children_count, 40)


class SupportCommandTest(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.clock = Clock()
    self.repository = SupportRepository(self.tmp_path("db", "config.db"))
    self.addCleanup(self.repository.close)
    self.client = discord.Client(intents=discord.Intents.none())
    self.tree = app_commands.CommandTree(self.client)
    self.notifier = RecordingNotifier()
    self.cog = SupportCog(
      self.tree,
      self.repository,
      DUMMY_USER_ID,
      self.notifier,
      clock=self.clock,
    )
    self.support_cmd = self.tree.get_command("support")
    self.admin_group = self.tree.get_command("support-admin")

  def admin_command(self, name):
    return self.admin_group.get_command(name).callback

  def run_admin(self, name, interaction=None, **kwargs):
    interaction = interaction or FakeInteraction()
    asyncio.run(self.admin_command(name)(interaction, **kwargs))
    return interaction

  def submit(self, modal, **kwargs):
    fill(modal, **kwargs)
    interaction = FakeInteraction()
    asyncio.run(modal.on_submit(interaction))
    return interaction

  def press(self, view, button, user_id=DUMMY_USER_ID):
    interaction = FakeInteraction(user_id)

    async def run():
      if await view.interaction_check(interaction):
        await button.callback(interaction)

    asyncio.run(run())
    return interaction

  def test_command_contexts_and_subcommands(self):
    self.assertTrue(self.support_cmd.allowed_contexts.guild)
    self.assertTrue(self.support_cmd.allowed_contexts.dm_channel)
    self.assertTrue(self.support_cmd.allowed_contexts.private_channel)
    self.assertTrue(self.support_cmd.allowed_installs.guild)
    self.assertTrue(self.support_cmd.allowed_installs.user)

    self.assertFalse(self.admin_group.allowed_contexts.guild)
    self.assertTrue(self.admin_group.allowed_contexts.dm_channel)
    self.assertFalse(self.admin_group.allowed_contexts.private_channel)
    self.assertEqual(
      sorted(cmd.name for cmd in self.admin_group.commands),
      ["del", "edit"],
    )

  def test_support_shows_identical_public_content_in_guild_and_dm(self):
    # 未設定時
    dm_interaction = FakeInteraction(DUMMY_OTHER_USER_ID)
    asyncio.run(self.support_cmd.callback(dm_interaction))
    dm_view = dm_interaction.edited_original[0]["view"]
    self.assertEqual(texts(dm_view), [f"## サポート\n{SUPPORT_FOOTER}"])

    # 設定後（ギルドとDMで同じ）
    self.repository.save(
      title="公式サーバー",
      body="質問はこちら",
      image=PNG,
      image_name="image.png",
      link_url="https://example.com",
      updated_at=NOW,
    )
    guild_interaction = FakeInteraction(
      DUMMY_OTHER_USER_ID,
      guild=SimpleNamespace(id=DUMMY_GUILD_ID, me=object()),
      app_permissions=SimpleNamespace(attach_files=True),
    )
    dm_interaction2 = FakeInteraction(DUMMY_OTHER_USER_ID)
    asyncio.run(self.support_cmd.callback(guild_interaction))
    asyncio.run(self.support_cmd.callback(dm_interaction2))

    guild_res = guild_interaction.edited_original[0]
    dm_res = dm_interaction2.edited_original[0]
    self.assertEqual(texts(guild_res["view"]), texts(dm_res["view"]))
    self.assertEqual(len(guild_res["attachments"]), 1)
    self.assertEqual(len(dm_res["attachments"]), 1)

    # 添付権限がない場合は画像省略
    no_attach = FakeInteraction(
      DUMMY_OTHER_USER_ID,
      guild=SimpleNamespace(id=DUMMY_GUILD_ID, me=object()),
      app_permissions=SimpleNamespace(attach_files=False),
    )
    asyncio.run(self.support_cmd.callback(no_attach))
    self.assertEqual(no_attach.edited_original[0]["attachments"], [])
    self.assertIn("## 公式サーバー\n質問はこちら", texts(no_attach.edited_original[0]["view"]))

  def test_non_operator_is_denied_and_multiple_operators_allowed(self):
    for name in ("edit", "del"):
      with self.subTest(name):
        interaction = self.run_admin(name, FakeInteraction(DUMMY_OTHER_USER_ID))
        sent = interaction.response.sent[0]
        self.assertIsNone(interaction.response.modal)
        self.assertTrue(sent["ephemeral"])
        self.assertIn("Bot運営者専用コマンドです", "".join(texts(sent["view"])))

    client = discord.Client(intents=discord.Intents.none())
    tree = app_commands.CommandTree(client)
    SupportCog(tree, self.repository, (DUMMY_USER_ID, DUMMY_OTHER_USER_ID), self.notifier)
    callback = tree.get_command("support-admin").get_command("edit").callback
    interaction = FakeInteraction(DUMMY_OTHER_USER_ID)
    asyncio.run(callback(interaction))
    self.assertIsInstance(interaction.response.modal, AnnouncementModal)

  def test_edit_create_confirm_and_save(self):
    modal = self.run_admin("edit").response.modal
    self.assertIsInstance(modal, AnnouncementModal)
    self.assertEqual(modal.title, "サポート文面を設定")

    interaction = self.submit(
      modal,
      title="  案内 ",
      body="本文です",
      link_url="https://example.com",
      uploads=[FakeAttachment(PNG)],
    )
    # 確認画面の段階では未保存
    self.assertIsNone(self.repository.get())
    sent = interaction.followup.sent[0]
    view = sent["view"]
    self.assertIsInstance(view, ConfirmView)
    self.assertIn("次のサポート文面を設定します", view.children[0].content)
    self.assertIn(SUPPORT_FOOTER, texts(view))
    row = view.children[-1]
    self.assertEqual(
      [b.label for b in row.children],
      ["送信する", "内容を変更する", "破棄する"],
    )

    # 非運営者は確認ボタンを押せない
    denied = self.press(view, view.send_button, user_id=DUMMY_OTHER_USER_ID)
    self.assertTrue(denied.response.sent[0]["ephemeral"])
    self.assertIsNone(self.repository.get())

    # 送信で保存
    pressed = self.press(view, view.send_button)
    stored = self.repository.get()
    self.assertEqual(stored.title, "案内")
    self.assertEqual(stored.image, PNG)
    edited = pressed.response.edited
    self.assertIn("サポート文面を設定しました", edited["view"].children[0].content)
    self.assertEqual(len(edited["attachments"]), 1)
    self.assertFalse(any(isinstance(item, discord.ui.ActionRow) for item in edited["view"].children))

    # 二重送信防止
    again = self.press(view, view.send_button)
    self.assertTrue(again.response.sent[0]["ephemeral"])
    self.assertIn("この確認はもう使えません", "".join(texts(again.response.sent[0]["view"])))

  def test_edit_existing_keeps_or_removes_image(self):
    self.repository.save(
      title="旧タイトル",
      body="旧本文",
      image=PNG,
      image_name="image.png",
      link_url="https://example.com",
      link_label="みる",
      updated_at=NOW,
    )
    modal = self.run_admin("edit").response.modal
    self.assertEqual(modal.title, "サポート文面を編集")
    self.assertEqual(modal.title_input.default, "旧タイトル")
    self.assertEqual(modal.link_label_input.default, "みる")

    view = self.submit(modal, title="新タイトル", body="新本文", link_url="https://example.com").followup.sent[0]["view"]
    self.assertIn("サポート文面を次のように更新します", view.children[0].content)
    self.assertEqual(self.repository.get().title, "旧タイトル")
    pressed = self.press(view, view.send_button)
    self.assertIn("サポート文面を更新しました", pressed.response.edited["view"].children[0].content)
    stored = self.repository.get()
    self.assertEqual(stored.title, "新タイトル")
    self.assertEqual(stored.image, PNG)
    self.assertIsNone(stored.link_label)

    # remove_image=True で画像削除
    modal2 = self.run_admin("edit", remove_image=True).response.modal
    view2 = self.submit(modal2, title="画像なし", body="本文").followup.sent[0]["view"]
    self.press(view2, view2.send_button)
    self.assertIsNone(self.repository.get().image)

  def test_change_discard_and_timeout(self):
    first = self.submit(
      self.run_admin("edit").response.modal,
      link_label="みる",
      link_url="https://example.com",
      uploads=[FakeAttachment(PNG)],
    )
    view = first.followup.sent[0]["view"]

    # 内容を変更する
    modal2 = self.press(view, view.change_button).response.modal
    self.assertEqual(modal2.title_input.default, "サポート案内")
    self.assertEqual(modal2.link_label_input.default, "みる")
    second = self.submit(modal2, title="修正後", body="本文", link_url="https://example.com")
    old_edit = first.followup.messages[0].edits[0]
    self.assertIn("## 内容を変更しました", "".join(texts(old_edit["view"])))
    self.assertTrue(view.is_finished())

    new_view = second.followup.sent[0]["view"]
    self.press(new_view, new_view.send_button)
    stored = self.repository.get()
    self.assertEqual(stored.title, "修正後")
    self.assertEqual(stored.image, PNG)

    # 破棄する
    modal3 = self.run_admin("edit").response.modal
    view3 = self.submit(modal3, title="破棄する内容", body="本文").followup.sent[0]["view"]
    discarded = self.press(view3, view3.discard_button)
    discarded_text = "".join(texts(discarded.response.edited["view"]))
    self.assertIn("## 変更を破棄しました", discarded_text)
    self.assertIn("入力された内容は保存されていません", discarded_text)
    self.assertEqual(self.repository.get().title, "修正後")

    # タイムアウト
    interaction4 = self.submit(self.run_admin("edit").response.modal, title="期限切れ", body="本文")
    view4 = interaction4.followup.sent[0]["view"]
    asyncio.run(view4.on_timeout())
    timeout_edit = interaction4.followup.messages[0].edits[0]
    self.assertIn("/support-admin edit", "".join(texts(timeout_edit["view"])))
    self.assertEqual(self.repository.get().title, "修正後")

  def test_validation_and_image_errors_use_custom_messages_and_retry_label(self):
    # 入力エラー＋画像あり
    modal = self.run_admin("edit").response.modal
    interaction = self.submit(modal, link_label="みる", uploads=[FakeAttachment(PNG)])
    retry_view = interaction.followup.sent[0]["view"]
    self.assertIsInstance(retry_view, RetryView)
    retry_text = "".join(texts(retry_view))
    self.assertIn("画像を差し替える場合は、もう一度選び直してください", retry_text)
    self.assertEqual(retry_view.retry.label, "やり直す")

    retry_interaction = FakeInteraction()
    asyncio.run(retry_view.retry.callback(retry_interaction))
    self.assertEqual(retry_interaction.response.modal.title_input.default, "サポート案内")

    # 5MB超は read() を呼ばずに拒否
    big = FakeAttachment(PNG, size=MAX_IMAGE_BYTES + 1)
    big_res = self.submit(self.run_admin("edit").response.modal, uploads=[big])
    big.read.assert_not_awaited()
    self.assertIn("5MB", "".join(texts(big_res.followup.sent[0]["view"])))

    # 画像取得失敗
    broken = FakeAttachment(PNG)
    broken.read = mock.AsyncMock(side_effect=discord.HTTPException(mock.MagicMock(status=500), "err"))
    err_res = self.submit(self.run_admin("edit").response.modal, uploads=[broken])
    self.assertIn(
      "画像を読み込めませんでした。しばらくしてから、もう一度試してください",
      "".join(texts(err_res.followup.sent[0]["view"])),
    )

    # 送信時の再検証失敗
    view = self.submit(self.run_admin("edit").response.modal).followup.sent[0]["view"]
    with mock.patch("cogs.support_cog.validate", side_effect=AnnouncementError("不正な内容")):
      pressed = self.press(view, view.send_button)
    self.assertIn("サポート文面を設定できませんでした", "".join(texts(pressed.response.edited["view"])))
    retry2 = pressed.followup.sent[0]["view"]
    self.assertIsInstance(retry2, RetryView)
    self.assertIn("もう一度やり直してください", "".join(texts(retry2)))
    self.assertEqual(retry2.retry.label, "やり直す")

  def test_delete_command(self):
    # 未設定時
    missing = self.run_admin("del").response.sent[0]
    self.assertIn("サポート文面は設定されていません", "".join(texts(missing["view"])))

    # 設定後に削除
    self.repository.save(title="消す文面", body="本文", updated_at=NOW)
    deleted = self.run_admin("del").response.sent[0]
    self.assertIn("## サポート文面を削除しました", "".join(texts(deleted["view"])))
    self.assertIn("「消す文面」", "".join(texts(deleted["view"])))
    self.assertIsNone(self.repository.get())

    # 削除後の /support は未設定表示に戻る
    ctx = FakeInteraction()
    asyncio.run(self.support_cmd.callback(ctx))
    self.assertEqual(texts(ctx.edited_original[0]["view"]), [f"## サポート\n{SUPPORT_FOOTER}"])


if __name__ == "__main__":
  unittest.main()
