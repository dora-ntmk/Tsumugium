"""サーバーごとのユーザー設定を使って読み上げ用の名前を解決し、移行通知を送信する。"""

import asyncio

import aiohttp
import discord

from presentation.embeds import EmbedType
from presentation.layouts import LayoutMessage, make_layout
from services.error_notification_service import ensure_error_notifier


def make_reset_notice_layout(old_reading: str) -> LayoutMessage:
  """旧サーバー横断設定のリセットを知らせるDMメッセージ（Components v2）を作る。"""
  safe_reading = discord.utils.escape_markdown(old_reading)
  description = (
    "`/user-reading` の設定が、全サーバー共通から **サーバーごとの設定** に変更されました。\n\n"
    "この変更にともない、これまで設定されていた読み方をリセットしました。\n"
    f"- 以前の読み方: {safe_reading}\n\n"
    "使用する場合は、対象のサーバー内で `/user-reading` を実行して再設定してください。"
  )
  return make_layout(
    "名前の読み方設定がサーバーごとに変更されました",
    description,
    layout_type=EmbedType.INFO,
  )


class UserReadingService:
  def __init__(self, user_config):
    self.user_config = user_config

  def get_reading(self, guild_id: int | str, user) -> str:
    """設定済みの読み方を返し、未設定ならDiscordの表示名を返す。"""
    reading = self.user_config.get_user_reading(guild_id, user.id)
    if reading is not None:
      return reading
    return user.display_name

  async def notify_reset_users(
      self,
      client,
      *,
      error_notifier=None,
      delay: float = 0.5,
  ) -> tuple[int, int, int]:
    """未送信のリセット通知をDMで送り、(成功, スキップ, 保留)件数を返す。"""
    notices = self.user_config.get_pending_reset_notices()
    if not notices:
      return 0, 0, 0
    notifier = ensure_error_notifier(error_notifier)
    sent = 0
    skipped = 0
    deferred = 0
    for index, (user_id_str, old_reading) in enumerate(notices):
      user_id = int(user_id_str)
      try:
        user = client.get_user(user_id)
        if user is None:
          user = await client.fetch_user(user_id)
        layout = make_reset_notice_layout(old_reading)
        await user.send(
          view=layout.view,
          files=layout.files,
          allowed_mentions=discord.AllowedMentions.none(),
        )
        self.user_config.delete_pending_reset_notice(user_id)
        sent += 1
      except (discord.Forbidden, discord.NotFound) as error:
        print(
          f"[user-reading] リセット通知DMを送れないため完了扱いにします ({user_id}): "
          f"{type(error).__name__}: {error}"
        )
        self.user_config.delete_pending_reset_notice(user_id)
        skipped += 1
      except discord.HTTPException as error:
        if 400 <= error.status < 500 and error.status != 429:
          print(
            f"[user-reading] リセット通知DMが恒久エラーのため完了扱いにします ({user_id}): "
            f"HTTP {error.status}: {error}"
          )
          self.user_config.delete_pending_reset_notice(user_id)
          skipped += 1
        else:
          print(
            f"[user-reading] リセット通知DMが一時エラーのため次回再試行します ({user_id}): "
            f"HTTP {error.status}: {error}"
          )
          deferred += 1
      except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
        print(
          f"[user-reading] リセット通知DMが通信エラーのため次回再試行します ({user_id}): "
          f"{type(error).__name__}: {error}"
        )
        deferred += 1
      except Exception as error:
        notifier.report_exception(error, f"user reading reset notice ({user_id})")
        deferred += 1
      if delay > 0 and index + 1 < len(notices):
        await asyncio.sleep(delay)
    return sent, skipped, deferred
