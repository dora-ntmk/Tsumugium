"""Discordメッセージを読み上げ対象として扱うか判定する。"""

import asyncio
import re

import discord

from services.error_notification_service import ensure_error_notifier
from services.voice_service import can_speak, mute_reason, tts_file_mute_embed


# `!t おはよう`・`!tts おはよう`: 読み上げて、その音声ファイルを送る
TTS_FILE_PREFIX_RE = re.compile(r"!(?:tts|t)\s+(?P<text>\S.*)", re.DOTALL)


# Discordの「配信をリクエスト」で送られるメッセージの activity.type。
# 相手へのメンションだけの文になるので、単体メンションでの接続の切り替えと取り違えないようにする。
STREAM_REQUEST_ACTIVITY_TYPE = 6


def is_stream_request(message) -> bool:
  """「配信をリクエスト」で送られたメッセージならTrueを返す。"""
  activity = getattr(message, "activity", None)
  if not isinstance(activity, dict):
    return False
  return activity.get("type") == STREAM_REQUEST_ACTIVITY_TYPE


def parse_tts_file_command(content: str) -> str | None:
  """`!t`・`!tts`のあとの文章を返す。当てはまらなければNoneを返す。"""
  match = TTS_FILE_PREFIX_RE.fullmatch(content.strip())
  if match is None:
    return None
  return match.group("text").strip()


class MessageService:
  def __init__(
      self,
      client,
      server_config,
      speech_service,
      voice_service,
      connection_service=None,
      error_notifier=None,
  ):
    self.client = client
    self.server_config = server_config
    self.speech_service = speech_service
    self.voice_service = voice_service
    self.connection_service = connection_service
    self.error_notifier = ensure_error_notifier(error_notifier)

  def is_target_channel(self, message) -> bool:
    session = self.voice_service.get_session(message.guild.id)
    text_target = session.temporary_text_channel_id
    if text_target is None:
      text_target = self.server_config.get(message.guild.id, "TextTarget")
    voice_channel_id = message.guild.voice_client.channel.id
    if text_target is None:
      return message.channel.id == voice_channel_id
    return message.channel.id in (text_target, voice_channel_id)

  async def _check_speakable(self, guild, *, allow_muted: bool = False) -> bool:
    voice_client = getattr(guild, "voice_client", None)
    if voice_client is None:
      return False
    voice_channel = getattr(voice_client, "channel", None)
    if voice_channel is not None and not can_speak(guild, voice_channel):
      if self.connection_service is not None:
        await self.connection_service.leave_without_speak_permission(
          guild, voice_channel
        )
      return False
    reason = mute_reason(guild)
    if reason is not None:
      if allow_muted:
        return True
      if self.connection_service is not None:
        await self.connection_service.notify_muted_once(
          guild, voice_channel, reason
        )
      return False
    self.voice_service.get_session(guild.id).muted_notified = False
    return True

  async def handle(self, message, *, received_at: float | None = None) -> None:
    """メッセージを振り分ける。

    `received_at`は on_message に入った時刻（loop.time()）。読み上げまで渡し、
    /synthesis log の first をそこから数える。
    """
    if received_at is None:
      received_at = asyncio.get_running_loop().time()
    if message.author.bot:
      if message.guild is None or message.guild.voice_client is None:
        return
      if not self.is_target_channel(message):
        return
      if not await self._check_speakable(message.guild):
        return
      self.error_notifier.create_task(
        self.speech_service.add_message(
          message, sounddict_only=True, received_at=received_at
        ),
        "bot message speech",
      )
      return

    if message.guild is not None and not is_stream_request(message):
      bot_id = self.client.user.id
      if message.content.strip() in (f'<@{bot_id}>', f'<@!{bot_id}>'):
        if self.connection_service is not None:
          await self.connection_service.handle_mention_toggle(message)
        return

    if message.guild is None or message.guild.voice_client is None:
      return
    if not self.is_target_channel(message):
      return
    if message.content.startswith(("!s ", "!skip ")) or message.flags.silent:
      return
    content = message.content.strip()
    if content == "s":
      self.voice_service.skip_current(message.guild)
      return
    if content == "c":
      self.error_notifier.create_task(
        self.voice_service.clear(message.guild, instant=True),
        "message clear",
      )
      return
    tts_text = parse_tts_file_command(content)
    if tts_text is not None:
      if not await self._check_speakable(message.guild, allow_muted=True):
        return
      self.error_notifier.create_task(
        self.speak_and_send_file(message, tts_text, received_at=received_at),
        "message tts file",
      )
      return
    if not await self._check_speakable(message.guild):
      return
    self.error_notifier.create_task(
      self.speech_service.add_message(message, received_at=received_at),
      "message speech",
    )

  async def speak_and_send_file(
      self, message, text: str, *, received_at: float | None = None
  ) -> None:
    """`!t`の文章を読み上げ、その音声ファイルをメッセージへの返信で送る。"""
    tts_file = await self.speech_service.speak_and_export(
      message.guild,
      text,
      message.id,
      author_id=message.author.id,
      mentions=message.mentions,
      attachments=(),
      created_at=message.created_at,
      message_id=message.id,
      received_at=received_at,
    )
    if tts_file is None:
      return
    reason = mute_reason(message.guild)
    embed = tts_file_mute_embed(reason) if reason is not None else None
    reply_kwargs = {"file": tts_file.to_discord_file(), "mention_author": False}
    if embed is not None:
      reply_kwargs["embed"] = embed
    try:
      await message.reply(**reply_kwargs)
    except discord.HTTPException as error:
      if getattr(error, "status", None) == 413:
        await message.channel.send(
          "音声ファイルが大きすぎて送れませんでした。文章を短くしてください。"
        )
        return
      # 返信先が消えたときなどは、返信にせずに送る
      fallback_kwargs = {"file": tts_file.to_discord_file()}
      if embed is not None:
        fallback_kwargs["embed"] = embed
      await message.channel.send(**fallback_kwargs)
