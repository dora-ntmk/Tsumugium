"""全ユーザー向けの /support と、運営者（OPERATOR_USER_ID）向けの /support-admin コマンド群を登録する。

/support はギルド・DMのどちらでも同じサポート文面とフッターを公開表示する。
/support-admin edit・del はBotとのDMにだけ出し、運営者以外が使ったときは断る。
"""

import time
from dataclasses import replace

import discord

from cogs.announcement_cog import (
  FORM_TIMEOUT_SECONDS,
  AnnouncementForm,
  AnnouncementModal,
  ConfirmView,
  RetryView,
)
from models.announcement import Announcement
from presentation.announcement_layout import make_support_layout
from presentation.embeds import EmbedType
from presentation.layouts import make_layout
from services.announcement_service import (
  AnnouncementDraft,
  AnnouncementError,
  check_image,
  check_image_size,
  validate,
)
from services.error_notification_service import ensure_error_notifier, operator_ids


def _can_attach_files(ctx) -> bool:
  permissions = getattr(ctx, "app_permissions", None)
  if permissions is not None and hasattr(permissions, "attach_files"):
    return bool(permissions.attach_files)
  guild = getattr(ctx, "guild", None)
  channel = getattr(ctx, "channel", None)
  if guild is not None and channel is not None and hasattr(channel, "permissions_for"):
    bot_member = getattr(guild, "me", None)
    if bot_member is not None:
      return bool(getattr(channel.permissions_for(bot_member), "attach_files", True))
  return True


class SupportConfirm:
  """Modal で入力したサポート文面を、保存する前に確かめてもらう。"""

  error_context = "support confirm"

  def __init__(self, cog: "SupportCog", form: AnnouncementForm, draft: AnnouncementDraft):
    self.cog = cog
    self.form = form
    self.draft = draft
    self.view: ConfirmView | None = None
    self.message = None
    self.finished = False

  @property
  def verb(self) -> str:
    return "設定" if self.form.announcement_id is None else "更新"

  def _announcement(self) -> Announcement:
    draft = self.draft
    return Announcement(
      id=1,
      title=draft.title,
      body=draft.body,
      image=draft.image,
      image_name=draft.image_name,
      link_url=draft.link_url,
      link_label=draft.link_label,
      created_at=int(self.cog._clock()),
    )

  def build(self):
    """ボタン付きのプレビューを作る。"""
    if self.form.announcement_id is None:
      target = "次のサポート文面を設定します"
    else:
      target = "サポート文面を次のように更新します"
    self.view = ConfirmView(self)
    layout = make_support_layout(
      self._announcement(),
      header=f"{target}。/support を実行すると次のように表示されます。"
      "よければ「送信する」を押してください",
      view=self.view,
    )
    self.view.add_buttons()
    return layout

  def _finish(self) -> bool:
    if self.finished:
      return False
    self.finished = True
    if self.view is not None:
      self.view.stop()
    return True

  async def _already_finished(self, interaction: discord.Interaction) -> None:
    layout = make_layout("サポート", "この確認はもう使えません", layout_type=EmbedType.WARNING)
    await interaction.response.send_message(view=layout.view, files=layout.files, ephemeral=True)

  async def _replace(self, interaction: discord.Interaction | None, layout) -> None:
    if interaction is not None:
      await interaction.response.edit_message(view=layout.view, attachments=layout.files)
    elif self.message is not None:
      await self.message.edit(view=layout.view, attachments=layout.files)

  async def send(self, interaction: discord.Interaction) -> None:
    if not self._finish():
      await self._already_finished(interaction)
      return
    now = int(self.cog._clock())
    try:
      checked = validate(self.draft, now)
    except AnnouncementError as error:
      layout = make_layout(
        f"サポート文面を{self.verb}できませんでした",
        str(error),
        layout_type=EmbedType.ERROR,
      )
      await self._replace(interaction, layout)
      await self.cog._send_error(
        interaction,
        "もう一度やり直してください",
        retry=self.cog.create_retry(self.form),
      )
      return
    saved = self.cog.support_repository.save(
      title=checked.title,
      body=checked.body,
      image=checked.image,
      image_name=checked.image_name,
      link_url=checked.link_url,
      link_label=checked.link_label,
      updated_at=now,
    )
    layout = make_support_layout(
      saved,
      header=f"サポート文面を{self.verb}しました。/support を実行すると次のように表示されます",
    )
    await self._replace(interaction, layout)

  async def change(self, interaction: discord.Interaction) -> None:
    if self.finished:
      await self._already_finished(interaction)
      return
    await interaction.response.send_modal(self.cog.create_modal(self.form, self))

  async def discard(self, interaction: discord.Interaction) -> None:
    if not self._finish():
      await self._already_finished(interaction)
      return
    layout = make_layout("サポート文面を破棄しました", "入力した内容は保存していません")
    await self._replace(interaction, layout)

  async def supersede(self) -> None:
    if not self._finish():
      return
    try:
      layout = make_layout("内容を変更しました", "変更したあとの内容を下に表示しています")
      await self._replace(None, layout)
    except discord.HTTPException as error:
      self.cog.error_notifier.report_exception(error, "support confirm supersede")

  async def expire(self) -> None:
    if not self._finish():
      return
    try:
      layout = make_layout(
        "確認の期限が切れました",
        f"{FORM_TIMEOUT_SECONDS // 60}分たったので保存していません。"
        "/support-admin edit からやり直してください",
        layout_type=EmbedType.WARNING,
      )
      await self._replace(None, layout)
    except discord.HTTPException as error:
      self.cog.error_notifier.report_exception(error, "support confirm timeout")


class SupportCog:
  def __init__(
      self,
      tree,
      support_repository,
      operator_user_ids,
      error_notifier=None,
      *,
      clock=time.time,
  ):
    self.tree = tree
    self.support_repository = support_repository
    self.operator_user_ids = operator_ids(operator_user_ids)
    self.error_notifier = ensure_error_notifier(error_notifier)
    self._clock = clock
    self._register()

  def is_operator(self, user) -> bool:
    return user.id in self.operator_user_ids

  def create_modal(self, form: AnnouncementForm, source=None) -> AnnouncementModal:
    modal_title = "サポート文面を設定" if form.announcement_id is None else "サポート文面を編集"
    return AnnouncementModal(
      self,
      form,
      source,
      modal_title=modal_title,
      error_context="support modal",
    )

  def create_retry(self, form: AnnouncementForm, source=None) -> RetryView:
    return RetryView(self, form, source, button_label="やり直す")

  async def deny(self, interaction) -> None:
    layout = make_layout(
      "サポート",
      "Bot運営者専用コマンドです",
      layout_type=EmbedType.ERROR,
    )
    await interaction.response.send_message(view=layout.view, files=layout.files, ephemeral=True)

  async def _send_error(self, interaction, message: str, retry: RetryView | None = None) -> None:
    layout = make_layout("サポート", message, layout_type=EmbedType.ERROR, view=retry)
    if retry is not None:
      retry.add_button()
    if interaction.response.is_done():
      await interaction.followup.send(view=layout.view, files=layout.files)
    else:
      await interaction.response.send_message(view=layout.view, files=layout.files)

  async def report_error(self, interaction, error: Exception, context: str) -> None:
    self.error_notifier.report_exception(error, context)
    try:
      await self._send_error(interaction, f"内部エラーが発生しました: {type(error).__name__}")
    except Exception as inner:
      self.error_notifier.report_exception(inner, f"{context} error response")

  async def submit(self, interaction: discord.Interaction, modal: AnnouncementModal) -> None:
    if not self.is_operator(interaction.user):
      await self.deny(interaction)
      return
    await interaction.response.defer(thinking=True)
    form = modal.entered_form()
    uploads = list(modal.image_input.values or [])
    try:
      image, image_name = form.image, form.image_name
      if uploads:
        attachment = uploads[0]
        check_image_size(attachment.size)
        data = await attachment.read()
        image, image_name = data, f"image.{check_image(data)}"
      draft = validate(
        AnnouncementDraft(
          title=form.title,
          body=form.body,
          link_url=form.link_url,
          link_label=form.link_label,
          image=image,
          image_name=image_name,
        ),
        int(self._clock()),
      )
    except AnnouncementError as error:
      message = str(error)
      if uploads:
        message += "\n画像を差し替える場合は、もう一度選び直してください"
      await self._send_error(
        interaction,
        message,
        retry=self.create_retry(form, modal.source),
      )
      return
    except discord.HTTPException as error:
      self.error_notifier.report_exception(error, "support image download")
      await self._send_error(
        interaction,
        "画像を読み込めませんでした。しばらくしてから、もう一度試してください",
        retry=self.create_retry(form, modal.source),
      )
      return

    confirm = SupportConfirm(self, replace(form, image=image, image_name=image_name), draft)
    layout = confirm.build()
    confirm.message = await interaction.followup.send(view=layout.view, files=layout.files)
    if modal.source is not None:
      await modal.source.supersede()

  def _register(self) -> None:
    @self.tree.command(
      name="support",
      description="サポート情報を表示します",
    )
    @discord.app_commands.allowed_contexts(
      guilds=True,
      dms=True,
      private_channels=True,
    )
    @discord.app_commands.allowed_installs(guilds=True, users=True)
    async def support_cmd(ctx):
      try:
        await ctx.response.defer()
        support = self.support_repository.get()
        layout = make_support_layout(support, include_images=_can_attach_files(ctx))
        await ctx.edit_original_response(view=layout.view, attachments=layout.files)
      except discord.errors.InteractionResponded:
        return
      except discord.errors.HTTPException as error:
        self.error_notifier.report_exception(error, "support HTTP")
      except Exception as error:
        await self.report_error(ctx, error, "support")

    group = discord.app_commands.Group(
      name="support-admin",
      description="（運営者用）サポート文面を管理します",
      allowed_contexts=discord.app_commands.AppCommandContext(
        guild=False,
        dm_channel=True,
        private_channel=False,
      ),
      allowed_installs=discord.app_commands.AppInstallationType(guild=True, user=False),
    )

    @group.command(name="edit", description="（運営者用）サポート文面を設定・編集します")
    @discord.app_commands.describe(
      remove_image="Trueにすると画像を消します（新しい画像を選んだときはそちらを使います）",
    )
    async def edit(ctx, remove_image: bool = False):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        current = self.support_repository.get()
        if current is None:
          form = AnnouncementForm()
        else:
          form = AnnouncementForm(
            announcement_id=current.id,
            title=current.title,
            body=current.body,
            link_url=current.link_url or "",
            link_label=current.link_label or "",
            image=None if remove_image else current.image,
            image_name=None if remove_image else current.image_name,
          )
        await ctx.response.send_modal(self.create_modal(form))
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "support-admin edit")

    @group.command(name="del", description="（運営者用）サポート文面を削除します")
    async def delete(ctx):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        current = self.support_repository.get()
        if current is None or not self.support_repository.delete():
          await self._send_error(ctx, "サポート文面は設定されていません")
          return
        layout = make_layout(
          "サポート文面を削除しました",
          f"「{current.title}」",
          layout_type=EmbedType.SUCCESS,
        )
        await ctx.response.send_message(view=layout.view, files=layout.files)
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "support-admin del")

    self.tree.add_command(group)
