"""運営者からのお知らせ欄（Components v2の部品）を作る。

make_layout で作った枠の下に、区切り線を引いて各お知らせを足す。
タイトル（## 見出し）と本文の右にリンクボタン（Section の accessory）、その下に画像を置く。
"""

import io

import discord

from models.announcement import Announcement
from presentation.embeds import EmbedType
from presentation.layouts import LayoutMessage, make_layout

SUPPORT_FOOTER = (
  "-# このbotは [Tsumugium](https://github.com/dora-ntmk/Tsumugium) を使用して構築されています。\n"
  "-# Tsumugium由来の問題と思われるものは、 [TsumugiumのIssue](https://github.com/dora-ntmk/Tsumugium/issues) にお寄せください"
)


def _image_filename(announcement: Announcement) -> str:
  extension = (announcement.image_name or "image.png").rsplit(".", 1)[-1]
  return f"announcement-{announcement.id}.{extension}"


def _announcement_text(announcement: Announcement) -> str:
  return f"## {announcement.title}\n{announcement.body}"


def _add_announcement(
    layout: LayoutMessage,
    announcement: Announcement,
    *,
    include_images: bool,
) -> None:
  """タイトルと本文の右にリンクボタン、その下に画像を置く。"""
  text = discord.ui.TextDisplay(_announcement_text(announcement))
  if announcement.link_url:
    layout.add_item(
      discord.ui.Section(
        text,
        accessory=discord.ui.Button(
          style=discord.ButtonStyle.link,
          label=announcement.link_text,
          url=announcement.link_url,
        ),
      )
    )
  else:
    layout.add_item(text)
  if include_images and announcement.image is not None:
    filename = _image_filename(announcement)
    layout.add_file(discord.File(io.BytesIO(announcement.image), filename=filename))
    layout.add_item(
      discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{filename}"))
    )


def add_announcements(
    layout: LayoutMessage,
    announcements,
    *,
    hidden_count: int = 0,
    include_images: bool = True,
) -> LayoutMessage:
  """枠の下にお知らせを足す。お知らせがなければ何も足さない。

  見出し（「お知らせ」など）は付けず、お知らせごとに区切り線（large）を引いてから並べる。
  include_images が False（ファイルを添付できないチャンネル）なら画像を省く。
  """
  announcements = list(announcements)
  if not announcements:
    return layout
  for announcement in announcements:
    layout.add_item(discord.ui.Separator(spacing=discord.SeparatorSpacing.large))
    _add_announcement(layout, announcement, include_images=include_images)
  if hidden_count > 0:
    layout.add_item(discord.ui.TextDisplay(f"-# ほか{hidden_count}件のお知らせがあります"))
  return layout


def make_support_layout(
    support: Announcement | None,
    *,
    header: str | None = None,
    include_images: bool = True,
    view: discord.ui.LayoutView | None = None,
) -> LayoutMessage:
  """サポート表示（/support と /support-admin edit の確認・完了）を作る。"""
  if support is None:
    return make_layout(
      "サポート",
      SUPPORT_FOOTER,
      layout_type=EmbedType.INFO,
      header=header,
      view=view,
    )
  layout = make_layout(
    "サポート",
    layout_type=EmbedType.INFO,
    header=header,
    view=view,
  )
  add_announcements(layout, [support], include_images=include_images)
  layout.add_item(discord.ui.Separator())
  layout.add_item(discord.ui.TextDisplay(SUPPORT_FOOTER))
  return layout
