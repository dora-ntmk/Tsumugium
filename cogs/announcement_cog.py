"""運営者（OPERATOR_USER_ID）が接続時のお知らせを管理する /announce コマンド群を登録する。

コマンドはBotとのDMにだけ出し、運営者以外が使ったときは断る。
タイトル・本文・画像・リンクは Modal で受け取り、期間はコマンドの引数で受け取る。
Modal を送信したら、接続メッセージと同じ形のプレビューに「送信する」「内容を変更する」「破棄する」の
ボタンを付けて返し、「送信する」を押したときに初めて保存する。
"""

from dataclasses import dataclass, replace

import discord

from presentation.embeds import EmbedType
from presentation.announcement_layout import add_announcements
from presentation.layouts import make_layout
from models.announcement import Announcement
from services.announcement_service import (
  MAX_BODY_LENGTH,
  MAX_IMAGE_BYTES,
  MAX_LINK_LABEL_LENGTH,
  MAX_LINK_URL_LENGTH,
  MAX_TITLE_LENGTH,
  TIME_FORMAT_HELP,
  AnnouncementDraft,
  AnnouncementError,
  check_image,
  check_image_size,
  is_clear_word,
  parse_time,
)
from services.error_notification_service import ensure_error_notifier, operator_ids


FORM_TIMEOUT_SECONDS = 15 * 60
PREVIEW_TITLE = "接続しました"
PREVIEW_DESCRIPTION = "（ボイスチャンネル）に接続しました。"
# 一覧の各お知らせに使う文字数の上限（v2のメッセージ全体で4000文字まで。見出しなどの分を残す）
LIST_TEXT_BUDGET = 3500
_IMAGE_HELP = f"PNG・JPEG・GIF・WebP、{MAX_IMAGE_BYTES // (1024 * 1024)}MBまで"


@dataclass(frozen=True)
class AnnouncementForm:
  """Modal に入れておく値と、Modal の外で決まった値（期間・今の画像）。"""
  announcement_id: int | None = None
  title: str = ""
  body: str = ""
  link_url: str = ""
  link_label: str = ""
  starts_at: int | None = None
  expires_at: int | None = None
  # 編集で残す今の画像（Modal のファイル欄には今の画像を入れておけないため）
  image: bytes | None = None
  image_name: str | None = None


class AnnouncementModal(discord.ui.Modal):
  def __init__(
      self,
      cog,
      form: AnnouncementForm,
      source: "AnnouncementConfirm | None" = None,
      *,
      modal_title: str | None = None,
      error_context: str = "announce modal",
  ):
    if modal_title is not None:
      title = modal_title
    elif form.announcement_id is None:
      title = "お知らせを追加"
    else:
      title = f"お知らせを編集（ID {form.announcement_id}）"
    if form.announcement_id is None and form.image is None:
      image_description = f"任意。{_IMAGE_HELP}"
    else:
      current = "あり" if form.image is not None else "なし"
      image_description = f"空欄なら今の画像のまま（今: {current}）。{_IMAGE_HELP}"
    super().__init__(title=title, timeout=FORM_TIMEOUT_SECONDS)
    self.cog = cog
    self.form = form
    # 「内容を変更する」から開いたときの、元の確認
    self.source = source
    self.error_context = error_context
    self.title_input = discord.ui.TextInput(
      style=discord.TextStyle.short,
      default=form.title or None,
      max_length=MAX_TITLE_LENGTH,
    )
    self.body_input = discord.ui.TextInput(
      style=discord.TextStyle.paragraph,
      default=form.body or None,
      max_length=MAX_BODY_LENGTH,
    )
    self.image_input = discord.ui.FileUpload(
      required=False,
      min_values=0,
      max_values=1,
    )
    self.link_url_input = discord.ui.TextInput(
      style=discord.TextStyle.short,
      default=form.link_url or None,
      placeholder="https://...",
      required=False,
      max_length=MAX_LINK_URL_LENGTH,
    )
    self.link_label_input = discord.ui.TextInput(
      style=discord.TextStyle.short,
      default=form.link_label or None,
      placeholder="空欄なら「詳しくはこちら」",
      required=False,
      max_length=MAX_LINK_LABEL_LENGTH,
    )
    self.add_item(discord.ui.Label(text="タイトル", component=self.title_input))
    self.add_item(discord.ui.Label(text="本文", component=self.body_input))
    self.add_item(
      discord.ui.Label(
        text="画像",
        description=image_description,
        component=self.image_input,
      )
    )
    self.add_item(discord.ui.Label(text="リンクURL", description="任意", component=self.link_url_input))
    self.add_item(
      discord.ui.Label(text="リンクの表示名", description="任意", component=self.link_label_input)
    )

  def entered_form(self) -> AnnouncementForm:
    """入力した文字を残したフォーム（入力し直すときに使う）。"""
    return replace(
      self.form,
      title=self.title_input.value or "",
      body=self.body_input.value or "",
      link_url=self.link_url_input.value or "",
      link_label=self.link_label_input.value or "",
    )

  async def on_submit(self, interaction: discord.Interaction) -> None:
    await self.cog.submit(interaction, self)

  async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
    await self.cog.report_error(interaction, error, self.error_context)


class RetryView(discord.ui.LayoutView):
  """入力に誤りがあったときに、入力した値を残したまま Modal を開き直すボタン。

  make_layout(view=...) で理由の枠を作ったあとに add_button() を呼び、枠の外（下）にボタンを置く。
  """

  def __init__(
      self,
      cog,
      form: AnnouncementForm,
      source: "AnnouncementConfirm | None" = None,
      *,
      button_label: str = "入力し直す",
  ):
    super().__init__(timeout=FORM_TIMEOUT_SECONDS)
    self.cog = cog
    self.form = form
    self.source = source
    self.retry = discord.ui.Button(label=button_label, style=discord.ButtonStyle.primary)
    self.retry.callback = self._retry

  def add_button(self) -> None:
    self.add_item(discord.ui.ActionRow(self.retry))

  async def _retry(self, interaction: discord.Interaction) -> None:
    if not self.cog.is_operator(interaction.user):
      await self.cog.deny(interaction)
      return
    await interaction.response.send_modal(self.cog.create_modal(self.form, self.source))


class ConfirmView(discord.ui.LayoutView):
  """プレビューの下に「送信する」「内容を変更する」「破棄する」を並べる LayoutView。"""

  def __init__(self, confirm: "AnnouncementConfirm"):
    super().__init__(timeout=FORM_TIMEOUT_SECONDS)
    self.confirm = confirm
    self.send_button = discord.ui.Button(label="送信する", style=discord.ButtonStyle.success)
    self.change_button = discord.ui.Button(label="内容を変更する", style=discord.ButtonStyle.primary)
    self.discard_button = discord.ui.Button(label="破棄する", style=discord.ButtonStyle.danger)
    self.send_button.callback = confirm.send
    self.change_button.callback = confirm.change
    self.discard_button.callback = confirm.discard

  def add_buttons(self) -> None:
    """プレビューの枠の外（下）にボタンを置く。make_layout のあとに呼ぶ。"""
    self.add_item(
      discord.ui.ActionRow(self.send_button, self.change_button, self.discard_button)
    )

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if self.confirm.cog.is_operator(interaction.user):
      return True
    await self.confirm.cog.deny(interaction)
    return False

  async def on_timeout(self) -> None:
    await self.confirm.expire()

  async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
    await self.confirm.cog.report_error(
      interaction, error, getattr(self.confirm, "error_context", "announce confirm")
    )


class AnnouncementConfirm:
  """Modal で入力したお知らせを、保存する前に確かめてもらう。

  ボタンで決めるまで保存しない。送信・破棄・内容の変更・期限切れのどれかで終わり、
  終わったあとはボタンを外す。
  """

  def __init__(self, cog, form: AnnouncementForm, draft: AnnouncementDraft):
    self.cog = cog
    # 「内容を変更する」で Modal に入れておく値（選んだ画像も持つ）
    self.form = form
    # 確かめたあとの値（前後の空白を除いたもの）
    self.draft = draft
    self.view: ConfirmView | None = None
    self.message = None
    self.finished = False

  @property
  def verb(self) -> str:
    return "追加" if self.form.announcement_id is None else "更新"

  @property
  def command_name(self) -> str:
    return "/announce add" if self.form.announcement_id is None else "/announce edit"

  def _announcement(self) -> Announcement:
    draft = self.draft
    return Announcement(
      id=self.form.announcement_id or 0,
      title=draft.title,
      body=draft.body,
      image=draft.image,
      image_name=draft.image_name,
      link_url=draft.link_url,
      link_label=draft.link_label,
      starts_at=draft.starts_at,
      expires_at=draft.expires_at,
      created_at=self.cog.announcement_service.now(),
    )

  def build(self):
    """ボタン付きのプレビューを作る。"""
    announcement = self._announcement()
    status = self.cog.announcement_service.status_text(announcement)
    if announcement.id:
      target = f"ID {announcement.id} のお知らせを次のように{self.verb}します"
    else:
      target = f"次のお知らせを{self.verb}します"
    self.view = ConfirmView(self)
    layout = self.cog.preview(
      [announcement],
      header=f"{target}（{status}）。接続したときは次のように表示されます。"
      "よければ「送信する」を押してください",
      view=self.view,
    )
    self.view.add_buttons()
    return layout

  def _finish(self) -> bool:
    """まだ終わっていなければ終わらせて True を返す。"""
    if self.finished:
      return False
    self.finished = True
    if self.view is not None:
      self.view.stop()
    return True

  async def _already_finished(self, interaction: discord.Interaction) -> None:
    layout = make_layout("お知らせ", "この確認はもう使えません", layout_type=EmbedType.WARNING)
    await interaction.response.send_message(view=layout.view, files=layout.files, ephemeral=True)

  async def _replace(self, interaction: discord.Interaction | None, layout) -> None:
    """確認のメッセージを layout に置き換える（ボタンは外れる）。"""
    if interaction is not None:
      await interaction.response.edit_message(view=layout.view, attachments=layout.files)
    elif self.message is not None:
      await self.message.edit(view=layout.view, attachments=layout.files)

  async def send(self, interaction: discord.Interaction) -> None:
    if not self._finish():
      await self._already_finished(interaction)
      return
    service = self.cog.announcement_service
    try:
      if self.form.announcement_id is None:
        announcement_id = service.add(self.draft)
      else:
        announcement_id = self.form.announcement_id
        service.update(announcement_id, self.draft)
    except AnnouncementError as error:
      # 確認しているあいだに表示終了が過ぎた、編集中のお知らせが消された、など
      layout = make_layout(f"お知らせを{self.verb}できませんでした", str(error), layout_type=EmbedType.ERROR)
      await self._replace(interaction, layout)
      await self.cog._send_error(
        interaction, "入力し直してください", retry=RetryView(self.cog, self.form)
      )
      return
    announcement = service.repository.get(announcement_id)
    status = service.status_text(announcement)
    layout = self.cog.preview(
      [announcement],
      header=f"ID {announcement_id} のお知らせを{self.verb}しました（{status}）。"
      "接続したときは次のように表示されます",
    )
    await self._replace(interaction, layout)

  async def change(self, interaction: discord.Interaction) -> None:
    if self.finished:
      await self._already_finished(interaction)
      return
    # まだ終わらせない（Modal を閉じたときは、このまま送信・破棄できる）
    await interaction.response.send_modal(AnnouncementModal(self.cog, self.form, self))

  async def discard(self, interaction: discord.Interaction) -> None:
    if not self._finish():
      await self._already_finished(interaction)
      return
    layout = make_layout("お知らせを破棄しました", "入力した内容は保存していません")
    await self._replace(interaction, layout)

  async def supersede(self) -> None:
    """「内容を変更する」で新しい確認を出したので、この確認を終わらせる。"""
    if not self._finish():
      return
    try:
      layout = make_layout("内容を変更しました", "変更したあとの内容を下に表示しています")
      await self._replace(None, layout)
    except discord.HTTPException as error:
      self.cog.error_notifier.report_exception(error, "announce confirm supersede")

  async def expire(self) -> None:
    if not self._finish():
      return
    try:
      layout = make_layout(
        "確認の期限が切れました",
        f"{FORM_TIMEOUT_SECONDS // 60}分たったので保存していません。"
        f"{self.command_name} からやり直してください",
        layout_type=EmbedType.WARNING,
      )
      await self._replace(None, layout)
    except discord.HTTPException as error:
      self.cog.error_notifier.report_exception(error, "announce confirm timeout")


class AnnouncementCog:
  def __init__(
      self,
      tree,
      announcement_service,
      operator_user_ids,
      error_notifier=None,
  ):
    self.tree = tree
    self.announcement_service = announcement_service
    self.operator_user_ids = operator_ids(operator_user_ids)
    self.error_notifier = ensure_error_notifier(error_notifier)
    self._register()

  def is_operator(self, user) -> bool:
    return user.id in self.operator_user_ids

  def create_modal(self, form: AnnouncementForm, source=None) -> AnnouncementModal:
    return AnnouncementModal(self, form, source)

  async def deny(self, interaction) -> None:
    layout = make_layout(
      "お知らせ",
      "このコマンドはBotの運営者だけが使えます",
      layout_type=EmbedType.ERROR,
    )
    await interaction.response.send_message(view=layout.view, files=layout.files, ephemeral=True)

  async def _send_error(self, interaction, message: str, retry: RetryView | None = None) -> None:
    """誤りを知らせる。retry を渡すと、枠の外（下）に「入力し直す」ボタンを付ける。"""
    layout = make_layout("お知らせ", message, layout_type=EmbedType.ERROR, view=retry)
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

  def preview(self, announcements, *, header: str, hidden_count: int = 0, view=None):
    layout = make_layout(
      PREVIEW_TITLE,
      PREVIEW_DESCRIPTION,
      layout_type=EmbedType.SUCCESS,
      header=header,
      view=view,
    )
    return add_announcements(
      layout,
      announcements,
      hidden_count=hidden_count,
    )

  def resolve_period(
      self,
      starts: str | None,
      expires: str | None,
      *,
      current_starts: int | None = None,
      current_expires: int | None = None,
  ) -> tuple[int | None, int | None]:
    """引数の starts・expires を時刻にする。省いた引数は今の値のまま、none で外す。

    expires の `3d` などは、starts を指定したときは starts から数える。
    """
    now = self.announcement_service.now()
    starts_at = current_starts
    if starts is not None:
      starts_at = None if is_clear_word(starts) else parse_time(starts, now)
    expires_at = current_expires
    if expires is not None:
      base = starts_at if starts is not None else None
      expires_at = None if is_clear_word(expires) else parse_time(expires, now, base=base)
    return starts_at, expires_at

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
      draft = self.announcement_service.check(
        AnnouncementDraft(
          title=form.title,
          body=form.body,
          link_url=form.link_url,
          link_label=form.link_label,
          starts_at=form.starts_at,
          expires_at=form.expires_at,
          image=image,
          image_name=image_name,
        )
      )
    except AnnouncementError as error:
      message = str(error)
      if uploads:
        message += "\n画像は入力し直すときに選び直してください"
      await self._send_error(interaction, message, retry=RetryView(self, form, modal.source))
      return
    except discord.HTTPException as error:
      self.error_notifier.report_exception(error, "announce image download")
      await self._send_error(
        interaction,
        "画像を読み込めませんでした。時間をおいて入力し直してください",
        retry=RetryView(self, form, modal.source),
      )
      return

    # 選んだ画像は「内容を変更する」で開き直したときも残す
    confirm = AnnouncementConfirm(self, replace(form, image=image, image_name=image_name), draft)
    layout = confirm.build()
    confirm.message = await interaction.followup.send(view=layout.view, files=layout.files)
    if modal.source is not None:
      await modal.source.supersede()

  async def id_autocomplete(self, interaction, current: str):
    current = (current or "").strip()
    choices = []
    for announcement in self.announcement_service.list_all():
      name = (
        f"{announcement.id}: {announcement.title}"
        f"（{self.announcement_service.status_text(announcement)}）"
      )
      if current and current not in name:
        continue
      if len(name) > 100:
        name = name[:99] + "…"
      choices.append(discord.app_commands.Choice(name=name, value=announcement.id))
      if len(choices) >= 25:
        break
    return choices

  def build_list_layout(self):
    """一覧のメッセージを作る。

    v2のメッセージは文字の合計が4000文字まで、部品が40個までなので、
    全件を1つの TextDisplay にまとめ、入りきらない分は件数だけ書く。
    """
    announcements = self.announcement_service.list_all()
    if not announcements:
      return make_layout("お知らせの一覧", "お知らせはありません")
    layout = make_layout(
      "お知らせの一覧",
      f"{len(announcements)}件（接続メッセージには表示中のものを上から3件まで載せます）",
    )
    entries = []
    used = 0
    for announcement in announcements:
      extras = []
      if announcement.image is not None:
        extras.append("画像あり")
      if announcement.link_url:
        extras.append("リンクあり")
      value = self.announcement_service.status_text(announcement)
      if extras:
        value += "・" + "・".join(extras)
      body = announcement.body.replace("\n", " ")
      if len(body) > 60:
        body = body[:59] + "…"
      entry = f"### ID {announcement.id}｜{announcement.title}\n{value}\n{body}"
      if used + len(entry) > LIST_TEXT_BUDGET:
        break
      entries.append(entry)
      used += len(entry) + 1
    rest = len(announcements) - len(entries)
    if rest:
      entries.append(f"ほか {rest} 件は表示しきれませんでした")
    layout.add_item(discord.ui.Separator())
    layout.add_item(discord.ui.TextDisplay("\n".join(entries)))
    return layout

  def _register(self) -> None:
    group = discord.app_commands.Group(
      name="announce",
      description="（運営者用）接続時のお知らせを管理します",
      allowed_contexts=discord.app_commands.AppCommandContext(
        guild=False,
        dm_channel=True,
        private_channel=False,
      ),
      allowed_installs=discord.app_commands.AppInstallationType(guild=True, user=False),
    )

    @group.command(name="add", description="（運営者用）お知らせを追加します")
    @discord.app_commands.describe(
      expires=f"表示終了。省くと恒久（{TIME_FORMAT_HELP}）",
      starts=f"表示開始。省くとすぐ（{TIME_FORMAT_HELP}）",
    )
    async def add(ctx, expires: str | None = None, starts: str | None = None):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        try:
          starts_at, expires_at = self.resolve_period(starts, expires)
        except AnnouncementError as error:
          await self._send_error(ctx, str(error))
          return
        form = AnnouncementForm(starts_at=starts_at, expires_at=expires_at)
        await ctx.response.send_modal(AnnouncementModal(self, form))
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "announce add")

    @group.command(name="edit", description="（運営者用）お知らせを編集します")
    @discord.app_commands.describe(
      id="編集するお知らせ",
      expires=f"表示終了。省くと今のまま、noneで恒久（{TIME_FORMAT_HELP}）",
      starts=f"表示開始。省くと今のまま、noneですぐ（{TIME_FORMAT_HELP}）",
      remove_image="Trueにすると画像を消します（新しい画像を選んだときはそちらを使います）",
    )
    @discord.app_commands.autocomplete(id=self.id_autocomplete)
    async def edit(
        ctx,
        id: int,
        expires: str | None = None,
        starts: str | None = None,
        remove_image: bool = False,
    ):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        announcement = self.announcement_service.get(id)
        if announcement is None:
          await self._send_error(ctx, f"ID {id} のお知らせが見つかりません")
          return
        try:
          starts_at, expires_at = self.resolve_period(
            starts,
            expires,
            current_starts=announcement.starts_at,
            current_expires=announcement.expires_at,
          )
        except AnnouncementError as error:
          await self._send_error(ctx, str(error))
          return
        form = AnnouncementForm(
          announcement_id=announcement.id,
          title=announcement.title,
          body=announcement.body,
          link_url=announcement.link_url or "",
          link_label=announcement.link_label or "",
          starts_at=starts_at,
          expires_at=expires_at,
          image=None if remove_image else announcement.image,
          image_name=None if remove_image else announcement.image_name,
        )
        await ctx.response.send_modal(AnnouncementModal(self, form))
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "announce edit")

    @group.command(name="list", description="（運営者用）お知らせの一覧を表示します")
    async def list_(ctx):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        layout = self.build_list_layout()
        await ctx.response.send_message(view=layout.view, files=layout.files)
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "announce list")

    @group.command(name="del", description="（運営者用）お知らせを削除します")
    @discord.app_commands.describe(id="削除するお知らせ")
    @discord.app_commands.autocomplete(id=self.id_autocomplete)
    async def delete(ctx, id: int):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        announcement = self.announcement_service.get(id)
        if announcement is None or not self.announcement_service.delete(id):
          await self._send_error(ctx, f"ID {id} のお知らせが見つかりません")
          return
        layout = make_layout(
          "お知らせを削除しました",
          f"ID {id}「{announcement.title}」",
          layout_type=EmbedType.SUCCESS,
        )
        await ctx.response.send_message(view=layout.view, files=layout.files)
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "announce del")

    @group.command(
      name="preview",
      description="（運営者用）接続メッセージでのお知らせの見え方を表示します",
    )
    @discord.app_commands.describe(id="1件だけ見るときに指定（省くと今の接続メッセージと同じもの）")
    @discord.app_commands.autocomplete(id=self.id_autocomplete)
    async def preview(ctx, id: int | None = None):
      try:
        if not self.is_operator(ctx.user):
          await self.deny(ctx)
          return
        if id is None:
          announcements, hidden_count = self.announcement_service.display()
          header = (
            "今の接続メッセージ" if announcements
            else "今表示するお知らせはありません。接続メッセージは次のようになります"
          )
        else:
          announcement = self.announcement_service.get(id)
          if announcement is None:
            await self._send_error(ctx, f"ID {id} のお知らせが見つかりません")
            return
          announcements, hidden_count = [announcement], 0
          header = (
            f"ID {id} のお知らせ"
            f"（{self.announcement_service.status_text(announcement)}）"
          )
        await ctx.response.defer(thinking=True)
        layout = self.preview(announcements, header=header, hidden_count=hidden_count)
        await ctx.followup.send(view=layout.view, files=layout.files)
      except discord.errors.InteractionResponded:
        return
      except Exception as error:
        await self.report_error(ctx, error, "announce preview")

    self.tree.add_command(group)
