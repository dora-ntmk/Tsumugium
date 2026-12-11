"""読み上げコマンドとメッセージイベントをサービスへ委譲する。"""

import asyncio

import discord

from presentation.embeds import EmbedType, make_embed
from services.error_notification_service import ensure_error_notifier
from services.voice_service import can_speak, mute_reason, tts_file_mute_embed


class PlaybackCog:
  def __init__(
      self,
      client,
      tree,
      message_service,
      voice_service,
      error_notifier=None,
  ):
    self.client = client
    self.tree = tree
    self.message_service = message_service
    self.voice_service = voice_service
    self.error_notifier = ensure_error_notifier(error_notifier)
    self._register()

  async def _run_clear(self, ctx, instant: bool, command_name: str) -> None:
    try:
      await ctx.response.defer()
      _, pending_files = self.voice_service.begin_clear(ctx.guild, instant)
      embed = make_embed("削除中", "キューを削除しています　しばらくお待ちください")
      await ctx.edit_original_response(embed=embed)
      await self.voice_service.finish_clear(ctx.guild.id, pending_files)
      embed = make_embed("キュークリア完了", "すべての読み上げをキャンセルしました", embed_type=EmbedType.SUCCESS)
      await ctx.edit_original_response(embed=embed)
    except discord.errors.InteractionResponded:
      return
    except discord.errors.HTTPException as e:
      self.error_notifier.report(f"HTTPException in {command_name}: {e}")
    except Exception as e:
      self.error_notifier.report(f"Exception in {command_name}: {e}")

  async def _run_skip(self, ctx, command_name: str) -> None:
    try:
      skipped = self.voice_service.skip_current(ctx.guild)
      if skipped:
        embed = make_embed("スキップ", "再生中の読み上げをスキップしました", embed_type=EmbedType.SUCCESS)
      else:
        embed = make_embed("スキップ", "再生中の読み上げはありません")
      await ctx.response.send_message(embed=embed, ephemeral=True)
    except discord.errors.InteractionResponded:
      return
    except discord.errors.HTTPException as e:
      self.error_notifier.report(f"HTTPException in {command_name}: {e}")
    except Exception as e:
      self.error_notifier.report(f"Exception in {command_name}: {e}")

  async def _run_tts_file(self, ctx, text: str, command_name: str) -> None:
    # /synthesis log の first は、コマンドがこのプログラムに届いたここから数える
    received_at = asyncio.get_running_loop().time()
    try:
      guild = ctx.guild
      voice_client = guild.voice_client if guild is not None else None
      if voice_client is None:
        embed = make_embed("音声ファイル", "VCに接続しているときだけ使えます", embed_type=EmbedType.ERROR)
        await ctx.response.send_message(embed=embed, ephemeral=True)
        return
      voice_channel = getattr(voice_client, "channel", None)
      if voice_channel is not None and not can_speak(guild, voice_channel):
        connection_service = getattr(self.message_service, "connection_service", None)
        if connection_service is not None:
          await connection_service.leave_without_speak_permission(guild, voice_channel)
        embed = make_embed("音声ファイル", "VCで発言する権限がないため退出しました", embed_type=EmbedType.ERROR)
        await ctx.response.send_message(embed=embed, ephemeral=True)
        return
      text = text.strip()
      if not text:
        embed = make_embed("音声ファイル", "読み上げる文章を入力してください", embed_type=EmbedType.ERROR)
        await ctx.response.send_message(embed=embed, ephemeral=True)
        return
      await ctx.response.defer()
      tts_file = await self.message_service.speech_service.speak_and_export(
        guild,
        text,
        ctx.id,
        author_id=ctx.user.id,
        created_at=ctx.created_at,
        received_at=received_at,
      )
      if tts_file is None:
        embed = make_embed("音声ファイル", "音声を作れませんでした", embed_type=EmbedType.ERROR)
        await ctx.edit_original_response(embed=embed)
        return
      reason = mute_reason(guild)
      if reason is not None:
        embed = tts_file_mute_embed(reason)
        await ctx.edit_original_response(embed=embed, attachments=[tts_file.to_discord_file()])
      else:
        await ctx.edit_original_response(attachments=[tts_file.to_discord_file()])
    except discord.errors.InteractionResponded:
      return
    except discord.errors.HTTPException as e:
      self.error_notifier.report(f"HTTPException in {command_name}: {e}")
    except Exception as e:
      self.error_notifier.report(f"Exception in {command_name}: {e}")

  def _register(self) -> None:
    @self.tree.command(
      name="tsumugi-tts",
      description="文章を読み上げ、その音声ファイルを送ります。",
    )
    @discord.app_commands.describe(text="読み上げる文章")
    async def tsumugi_tts(ctx, text: str):
      await self._run_tts_file(ctx, text, "tsumugi-tts")

    @self.tree.command(
      name="t",
      description="文章を読み上げ、その音声ファイルを送ります（/tsumugi-tts の短縮）。",
    )
    @discord.app_commands.describe(text="読み上げる文章")
    async def tts_short(ctx, text: str):
      await self._run_tts_file(ctx, text, "t")

    @self.tree.command(
      name="clear",
      description="読み上げキューをすべてクリアします。",
    )
    async def clear(ctx, instant: bool = True):
      await self._run_clear(ctx, instant, "clear")

    @self.tree.command(
      name="c",
      description="読み上げキューをすべてクリアします（/clear の短縮）。",
    )
    async def clear_short(ctx):
      await self._run_clear(ctx, True, "c")

    @self.tree.command(
      name="skip",
      description="再生中の読み上げをスキップします。",
    )
    async def skip(ctx):
      await self._run_skip(ctx, "skip")

    @self.tree.command(
      name="s",
      description="再生中の読み上げをスキップします（/skip の短縮）。",
    )
    async def skip_short(ctx):
      await self._run_skip(ctx, "s")

    @self.client.event
    async def on_message(message):
      # /synthesis log の first は、メッセージがこのプログラムに届いたここから数える
      received_at = asyncio.get_running_loop().time()
      await self.message_service.handle(message, received_at=received_at)

    @self.client.event
    async def on_raw_message_delete(payload):
      self._cancel_deleted_messages(payload.guild_id, [payload.message_id])

    @self.client.event
    async def on_raw_bulk_message_delete(payload):
      self._cancel_deleted_messages(payload.guild_id, payload.message_ids)

  def _cancel_deleted_messages(self, guild_id, message_ids) -> None:
    """削除されたメッセージの読み上げを停止・除外する。"""
    if guild_id is None:
      return
    guild = self.client.get_guild(guild_id)
    if guild is None:
      return
    try:
      for message_id in message_ids:
        self.voice_service.cancel_message(guild, message_id)
    except Exception as e:
      self.error_notifier.report_exception(e, "message delete cancel")
