"""サーバーごとのユーザー単位設定のコマンド登録層。"""

import discord

from presentation.embeds import EmbedType
from presentation.error_handler import handle_internal_error, handle_os_error
from presentation.layouts import make_layout
from services.error_notification_service import ensure_error_notifier


class UserCog:
  def __init__(self, tree, user_config, error_notifier=None):
    self.tree = tree
    self.user_config = user_config
    self.error_notifier = ensure_error_notifier(error_notifier)
    self._register()

  @staticmethod
  async def _reject_outside_guild(ctx) -> None:
    layout = make_layout(
      "サーバー専用コマンドです。",
      "DMでは使用できません。",
      layout_type=EmbedType.ERROR,
    )
    await ctx.response.send_message(
      view=layout.view,
      files=layout.files,
      ephemeral=True,
    )

  def _register(self) -> None:
    @self.tree.command(
      name="user-reading",
      description="このサーバーでのあなたの名前の読み方を設定します",
    )
    @discord.app_commands.guild_only()
    @discord.app_commands.allowed_contexts(
      guilds=True,
      dms=False,
      private_channels=False,
    )
    @discord.app_commands.allowed_installs(guilds=True, users=False)
    @discord.app_commands.describe(
      reading="このサーバーでのあなたの名前の読み方（50文字以内）",
    )
    async def user_reading(ctx, reading: str):
      try:
        if ctx.guild is None:
          await self._reject_outside_guild(ctx)
          return
        await ctx.response.defer(ephemeral=True)
        try:
          self.user_config.set_user_reading(ctx.guild.id, ctx.user.id, reading)
        except ValueError as error:
          layout = make_layout("設定失敗", str(error), layout_type=EmbedType.ERROR)
          await ctx.edit_original_response(view=layout.view, attachments=layout.files)
          return
        layout = make_layout(
          "設定完了",
          f"このサーバーでのあなたの読み方を「{reading}」に設定しました",
          layout_type=EmbedType.SUCCESS,
        )
        await ctx.edit_original_response(view=layout.view, attachments=layout.files)
      except discord.errors.InteractionResponded:
        return
      except discord.errors.HTTPException as error:
        self.error_notifier.report_exception(error, "user-reading HTTP")
      except OSError as error:
        await handle_os_error(
          ctx,
          error,
          "user-reading",
          self.error_notifier,
        )
      except Exception as error:
        await handle_internal_error(
          ctx,
          error,
          "user-reading",
          self.error_notifier,
        )

    @self.tree.command(
      name="user-reading-reset",
      description="このサーバーでのあなたの名前の読み方の設定を削除します。",
    )
    @discord.app_commands.guild_only()
    @discord.app_commands.allowed_contexts(
      guilds=True,
      dms=False,
      private_channels=False,
    )
    @discord.app_commands.allowed_installs(guilds=True, users=False)
    async def user_reading_reset(ctx):
      try:
        if ctx.guild is None:
          await self._reject_outside_guild(ctx)
          return
        await ctx.response.defer(ephemeral=True)
        cleared = self.user_config.clear_user_reading(ctx.guild.id, ctx.user.id)
        if cleared:
          layout = make_layout(
            "リセット完了",
            "このサーバーでの読み方の設定を削除しました",
            layout_type=EmbedType.SUCCESS,
          )
        else:
          layout = make_layout(
            "リセット不要",
            "このサーバーでは読み方は設定されていません",
          )
        await ctx.edit_original_response(view=layout.view, attachments=layout.files)
      except discord.errors.InteractionResponded:
        return
      except discord.errors.HTTPException as error:
        self.error_notifier.report_exception(error, "user-reading-reset HTTP")
      except OSError as error:
        await handle_os_error(
          ctx,
          error,
          "user-reading-reset",
          self.error_notifier,
        )
      except Exception as error:
        await handle_internal_error(
          ctx,
          error,
          "user-reading-reset",
          self.error_notifier,
        )
