"""ギルド別の音声キュー・再生・キープアライブを管理する。"""

import asyncio
import os

import discord

from models.audio_item import AudioItem, SoundboardItem, TTSItem
from models.guild_session import GuildSession
from presentation.embeds import EmbedType, make_embed
from presentation.layouts import make_layout
from services.error_notification_service import ensure_error_notifier


# 書きかけの音声をFFmpegへ渡すときの入力の設定。形式はWAVと決まっているので、
# 中身を調べるためにためる量（probesize・analyzeduration）を最小にする。
# 付けないと、少しずつ届く音声を数秒分（4〜6秒分）ためるまで音が出ない
STREAMING_FFMPEG_BEFORE_OPTIONS = "-f wav -probesize 32 -analyzeduration 0"

# Opus の無音1フレーム（discord.py の OPUS_SILENCE と同じ）
OPUS_SILENCE = b'\xF8\xFF\xFE'


def _channel_permissions(guild, channel):
  bot = getattr(guild, "me", None)
  if bot is None or channel is None or not hasattr(channel, "permissions_for"):
    return None
  return channel.permissions_for(bot)


def can_speak(guild, voice_channel) -> bool:
  perms = _channel_permissions(guild, voice_channel)
  return perms is None or bool(getattr(perms, "speak", True))


def can_connect_and_speak(guild, voice_channel) -> bool:
  perms = _channel_permissions(guild, voice_channel)
  return perms is None or bool(
    getattr(perms, "connect", True) and getattr(perms, "speak", True)
  )


def can_use_soundboard(guild, voice_channel) -> bool:
  perms = _channel_permissions(guild, voice_channel)
  return perms is None or bool(
    getattr(perms, "speak", True) and getattr(perms, "use_soundboard", True)
  )


def can_send_messages(guild, text_channel) -> bool:
  if guild is None or text_channel is None:
    return False
  perms = _channel_permissions(guild, text_channel)
  return perms is None or bool(
    getattr(perms, "view_channel", True) and getattr(perms, "send_messages", True)
  )


def mute_reason(guild, voice_state=None) -> str | None:
  state = (
    voice_state
    if voice_state is not None
    else getattr(getattr(guild, "me", None), "voice", None)
  )
  if state is None:
    return None
  if getattr(state, "mute", False):
    return "mute"
  if getattr(state, "suppress", False):
    return "suppress"
  return None


def is_voice_muted(guild, voice_state=None) -> bool:
  return mute_reason(guild, voice_state) is not None


def tts_file_mute_embed(reason: str):
  if reason == "suppress":
    body = "ステージで発言ができないため、読み上げはスキップされました"
  else:
    body = "サーバーミュートされているため、読み上げはスキップされました"
  return make_embed("音声ファイル", body, embed_type=EmbedType.WARNING)


class FirstPacketSource(discord.AudioSource):
  """最初の音のデータをDiscordへ渡したときに知らせる音源。

  discord.pyは再生用のスレッドで`read()`を呼ぶので、知らせる処理は
  イベントループへ渡して動かす。ストリーミングでは、再生を始めてから
  最初の音が届くまで`read()`が待つので、実際に音を出し始めた時点が分かる。
  """

  def __init__(self, source, loop, on_first):
    self.original = source
    self._loop = loop
    self._on_first = on_first
    self._notified = False

  def read(self) -> bytes:
    data = self.original.read()
    if data and not self._notified:
      self._notified = True
      self._loop.call_soon_threadsafe(self._on_first)
    return data

  def is_opus(self) -> bool:
    return self.original.is_opus()

  def cleanup(self) -> None:
    self.original.cleanup()


class VoiceService:
  CANCELLED_MESSAGE_LIMIT = 500

  def __init__(self, client, soundboard_client=None, error_notifier=None, server_config=None):
    self.client = client
    self.soundboard_client = soundboard_client
    self.error_notifier = ensure_error_notifier(error_notifier)
    self.server_config = server_config
    self.sessions: dict[int, GuildSession] = {}
    self._delayed_cleanup_paths: set[str] = set()

  def get_notify_channel(self, guild, voice_channel=None):
    session = self.get_session(guild.id)
    text_target = session.temporary_text_channel_id
    if text_target is None and self.server_config is not None:
      text_target = self.server_config.get(guild.id, "TextTarget")
    if text_target:
      return guild.get_channel(text_target)
    return voice_channel

  async def _notify_soundboard_permission_once(self, guild, voice_channel) -> None:
    session = self.get_session(guild.id)
    if session.soundboard_permission_notified:
      return
    session.soundboard_permission_notified = True
    notify_channel = self.get_notify_channel(guild, voice_channel)
    if not can_send_messages(guild, notify_channel):
      return
    layout = make_layout(
      "サウンドボードの権限不足",
      f"{voice_channel.mention} でサウンドボードを使用する権限がありません",
      layout_type=EmbedType.WARNING,
    )
    try:
      await notify_channel.send(
        view=layout.view,
        files=layout.files,
        allowed_mentions=discord.AllowedMentions.none(),
      )
    except (discord.Forbidden, discord.HTTPException):
      pass

  def get_session(self, guild_id: int) -> GuildSession:
    """ギルドの実行状態を取得し、存在しなければ初期化する。"""
    session = self.sessions.get(guild_id)
    if session is None:
      session = GuildSession()
      self.sessions[guild_id] = session
    return session

  async def enqueue(self, guild, item: AudioItem) -> None:
    """音声アイテムをキューへ追加し、必要なら再生ループを開始する。"""
    session = self.get_session(guild.id)
    audio = getattr(item, "audio", None)
    if audio is not None:
      # 再生の順番待ち（/synthesis log の wait）を、ここから数える
      audio.mark_enqueued(asyncio.get_running_loop().time())
    await session.queue.put(item)
    if session.player_task is None or session.player_task.done():
      session.player_task = self.error_notifier.create_task(
        self.play_loop(guild),
        f"play loop guild_id={guild.id}",
      )

  def begin_clear(self, guild, instant: bool) -> tuple[int, list[str]]:
    """キューをドレインし、削除対象のTTSファイルを返す。"""
    session = self.get_session(guild.id)
    queue = session.queue
    cleared = queue.qsize()
    pending_files = []
    while not queue.empty():
      try:
        item = queue.get_nowait()
        if isinstance(item, TTSItem):
          pending_files.append(item.path)
        queue.task_done()
      except asyncio.QueueEmpty:
        break
    session.skipping = True
    session.clear_generation += 1
    if instant and guild.voice_client and guild.voice_client.is_playing():
      if session.current_tts_path is not None:
        session.expected_stop_paths.add(session.current_tts_path)
      guild.voice_client.stop()
    session.clearing = True
    return cleared, pending_files

  async def finish_clear(self, guild_id: int, pending_files: list[str]) -> None:
    """待機中のTTSファイルを削除してクリア状態を解除する。"""
    session = self.get_session(guild_id)
    try:
      await asyncio.sleep(1)
      for path in pending_files:
        await self.safe_remove(path)
    finally:
      session.clearing = False

  def skip_current(self, guild) -> bool:
    """再生中の読み上げを停止し、停止した場合はTrueを返す。"""
    if guild.voice_client and guild.voice_client.is_playing():
      session = self.get_session(guild.id)
      if session.current_tts_path is not None:
        session.expected_stop_paths.add(session.current_tts_path)
      guild.voice_client.stop()
      return True
    return False

  async def clear(self, guild, instant: bool = True) -> int:
    """キューをクリアし、待機中のTTSファイル削除まで完了させる。"""
    cleared, pending_files = self.begin_clear(guild, instant)
    await self.finish_clear(guild.id, pending_files)
    return cleared

  def cancel_message(self, guild, message_id: int) -> bool:
    """削除されたメッセージの読み上げを止め、未再生分を再生対象から外す。

    再生中のメッセージを停止した場合はTrueを返す。
    """
    session = self.sessions.get(guild.id)
    if session is None:
      return False
    if session.current_message_id == message_id:
      return self.skip_current(guild)
    cancelled = session.cancelled_message_ids
    cancelled[message_id] = None
    cancelled.move_to_end(message_id)
    while len(cancelled) > self.CANCELLED_MESSAGE_LIMIT:
      cancelled.popitem(last=False)
    return False

  def consume_cancelled(self, guild_id: int, message_id: int | None) -> bool:
    """メッセージが削除済みなら記録を消してTrueを返す。"""
    if message_id is None:
      return False
    session = self.sessions.get(guild_id)
    if session is None:
      return False
    if message_id in session.cancelled_message_ids:
      del session.cancelled_message_ids[message_id]
      return True
    return False

  def connection_context(self, guild) -> dict[str, object]:
    session = self.get_session(guild.id)
    voice_client = guild.voice_client
    return {
      "guild_id": guild.id,
      "channel_id": getattr(getattr(voice_client, "channel", None), "id", None),
      "voice_client_present": voice_client is not None,
      "voice_connected": (
        voice_client.is_connected() if voice_client is not None else False
      ),
      "queue_size": session.queue.qsize(),
      "discord_py_version": discord.__version__,
    }

  async def discard_queue(self, guild_id: int) -> int:
    """切断時に待機アイテムを破棄し、生成済みWAVを削除する。"""
    session = self.get_session(guild_id)
    discarded = 0
    while True:
      try:
        item = session.queue.get_nowait()
      except asyncio.QueueEmpty:
        break
      try:
        discarded += 1
        if isinstance(item, TTSItem):
          await self.safe_remove(item.path)
      finally:
        session.queue.task_done()
    return discarded

  async def play_loop(self, guild):
    guild_id = guild.id
    session = self.get_session(guild_id)
    while True:
      item = None
      try:
        item = await asyncio.wait_for(session.queue.get(), timeout=300)
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected():
          if isinstance(item, TTSItem):
            await self.safe_remove(item.path)
          continue
        if isinstance(item, SoundboardItem):
          while voice_client.is_connected() and voice_client.is_playing():
            await asyncio.sleep(0.1)
          if voice_client.is_connected():
            await self._play_soundboard(guild, item.sound_id)
        elif isinstance(item, TTSItem):
          if self.consume_cancelled(guild_id, item.message_id):
            await self.safe_remove(item.path)
            continue
          await self.play(guild, item.path, item.message_id, audio=item.audio)
        else:
          raise TypeError(f"未対応の音声アイテムです: {type(item).__name__}")
      except asyncio.TimeoutError:
        break
      except asyncio.CancelledError:
        if isinstance(item, TTSItem):
          await self.safe_remove(item.path)
        raise
      except Exception as e:
        self.error_notifier.report_exception(
          e, "play loop", self.connection_context(guild)
        )
      finally:
        if item is not None:
          session.queue.task_done()

  async def _play_soundboard(self, guild, sound_id: str):
    voice_channel = None
    try:
      if self.soundboard_client is None:
        raise RuntimeError("DiscordSoundboardClientが設定されていません")
      voice_client = guild.voice_client
      if voice_client is None or not voice_client.is_connected():
        return
      voice_channel = getattr(voice_client, "channel", None)
      if (voice_channel is not None and not can_speak(guild, voice_channel)) or is_voice_muted(guild):
        return
      if voice_channel is not None and not can_use_soundboard(guild, voice_channel):
        await self._notify_soundboard_permission_once(guild, voice_channel)
        return
      await self.soundboard_client.play(voice_client.channel.id, sound_id)
      self.get_session(guild.id).soundboard_permission_notified = False
    except Exception as e:
      if getattr(e, "status", None) == 403:
        if voice_channel is not None:
          await self._notify_soundboard_permission_once(guild, voice_channel)
        return
      self.error_notifier.report_exception(
        e, "Discord Soundboard playback", self.connection_context(guild)
      )

  SPEAKING_RESET_DELAY = 1.0

  def reset_speaking_soon(self, guild) -> None:
    """接続し直したあと、「話している」表示が残らないようにする（少し待ってから行う）。"""
    self.error_notifier.create_task(
      self._reset_speaking(guild),
      f"reset speaking guild_id={guild.id}",
    )

  async def _reset_speaking(self, guild) -> None:
    # 話している途中で強制切断されると、接続し直したあとも Discord 側に
    # 「話している」表示が残ることがある。無音のデータを送ってから「話していない」を送り直す。
    await asyncio.sleep(self.SPEAKING_RESET_DELAY)
    voice_client = guild.voice_client
    if voice_client is None or not voice_client.is_connected() or voice_client.is_playing():
      return
    try:
      for _ in range(5):
        voice_client.send_audio_packet(OPUS_SILENCE, encode=False)
      await voice_client.ws.speak(discord.SpeakingState.none)
    except Exception as e:
      print(f"話していない状態の送信に失敗しました: {e}")

  async def _keepalive_loop(self, guild):
    silence = OPUS_SILENCE
    while True:
      await asyncio.sleep(270)
      voice_client = guild.voice_client
      if voice_client is None or not voice_client.is_connected():
        break
      if not voice_client.is_playing():
        try:
          voice_client.send_audio_packet(silence, encode=False)
        except Exception as e:
          self.error_notifier.report_exception(
            e, "voice keepalive", self.connection_context(guild)
          )

  def start_keepalive(self, guild):
    self.stop_keepalive(guild.id)
    session = self.get_session(guild.id)
    session.keepalive_task = self.error_notifier.create_task(
      self._keepalive_loop(guild),
      f"keepalive loop guild_id={guild.id}",
    )

  def stop_keepalive(self, guild_id):
    session = self.get_session(guild_id)
    task = session.keepalive_task
    session.keepalive_task = None
    if task and not task.done():
      task.cancel()

  async def safe_remove(
      self,
      path: str,
      retries: int = 5,
      delay: float = 0.3,
      *,
      schedule_delayed_retry: bool = True,
  ) -> bool:
    """WAVを削除し、使用中ならFFmpeg終了後の再試行を予約する。"""
    for _ in range(retries):
      try:
        if os.path.exists(path):
          os.remove(path)
        return True
      except PermissionError:
        await asyncio.sleep(delay)
    if schedule_delayed_retry:
      if path not in self._delayed_cleanup_paths:
        self._delayed_cleanup_paths.add(path)
        self.error_notifier.create_task(
          self._delayed_remove(path),
          f"delayed audio cleanup path={path}",
        )
      return False
    self.error_notifier.report(f"ファイル削除失敗（時間差再試行後）: {path}")
    return False

  async def _delayed_remove(self, path: str) -> None:
    """FFmpegのファイルハンドル解放を待ってから削除を再試行する。"""
    try:
      await asyncio.sleep(5)
      await self.safe_remove(
        path,
        retries=10,
        delay=1,
        schedule_delayed_retry=False,
      )
    finally:
      self._delayed_cleanup_paths.discard(path)

  def _open_source(self, path: str, audio):
    """再生する音声を開き、`(音源, 書きかけの読み手)`を返す。

    書き終えていない音声は、届いた分からFFmpegへパイプで渡す。
    書き終えた音声は今までどおりファイルから再生する。
    """
    if audio is not None and not audio.finished:
      reader = audio.open_reader()
      try:
        source = discord.FFmpegOpusAudio(
          reader, pipe=True, before_options=STREAMING_FFMPEG_BEFORE_OPTIONS
        )
      except BaseException:
        reader.close()
        raise
      return source, reader
    return None, None

  async def play(
      self, guild, path: str, message_id: int | None = None, *, audio=None
  ):
    playback_started = False
    voice = None
    reader = None
    try:
      session = self.get_session(guild.id)
      voice, reader = self._open_source(path, audio)
      if voice is None:
        voice = await discord.FFmpegOpusAudio.from_probe(path)
      if session.skipping:
        session.skipping = False
        self.error_notifier.create_task(
          self.safe_remove(path),
          f"skipped audio cleanup path={path}",
        )
        return
      voice_client = guild.voice_client
      if voice_client is None or not voice_client.is_connected():
        return
      while voice_client.is_connected() and voice_client.is_playing():
        await asyncio.sleep(0.1)
      if session.skipping:
        session.skipping = False
        self.error_notifier.create_task(
          self.safe_remove(path),
          f"skipped audio cleanup path={path}",
        )
        return
      if not voice_client.is_connected():
        return
      if self.consume_cancelled(guild.id, message_id):
        return
      voice_channel = getattr(voice_client, "channel", None)
      if (voice_channel is not None and not can_speak(guild, voice_channel)) or is_voice_muted(guild):
        return
      session.current_tts_path = path
      session.current_message_id = message_id
      source = voice
      if audio is not None:
        loop = asyncio.get_running_loop()
        # 前の読み上げが終わり、再生を始められたところまでが再生の順番待ち
        audio.mark_playback_started(loop.time())
        source = FirstPacketSource(
          voice, loop, lambda: audio.mark_played(loop.time())
        )
      voice_client.play(
        source,
        after=lambda error: asyncio.run_coroutine_threadsafe(
          self._finish_playback(guild, path, error, reader), self.client.loop
        ),
      )
      playback_started = True
    except Exception as e:
      voice_client = guild.voice_client
      disconnected = (
        voice_client is None or not voice_client.is_connected()
      )
      if not disconnected and "Not connected to voice" not in str(e):
        self.error_notifier.report_exception(
          e, "TTS playback start", self.connection_context(guild)
        )
    finally:
      if not playback_started:
        if reader is not None:
          reader.close()
        if voice is not None and reader is not None:
          # パイプで渡すFFmpegは、再生しないなら止めておく
          voice.cleanup()
        session = self.get_session(guild.id)
        if session.current_tts_path == path:
          session.current_tts_path = None
          session.current_message_id = None
        await self.safe_remove(path)

  async def _finish_playback(self, guild, path: str, error, reader=None) -> None:
    if reader is not None:
      # 書きかけの音声を待っている読み手を起こし、FFmpegへ渡すスレッドを終わらせる
      reader.close()
    session = self.get_session(guild.id)
    expected_stop = path in session.expected_stop_paths
    session.expected_stop_paths.discard(path)
    if session.current_tts_path == path:
      session.current_tts_path = None
      session.current_message_id = None
    await self.safe_remove(path)
    if error is not None and not expected_stop:
      voice_client = guild.voice_client
      disconnected = (
        voice_client is None or not voice_client.is_connected()
      )
      if not disconnected and "Not connected to voice" not in str(error):
        self.error_notifier.report_exception(
          error, "TTS audio player", self.connection_context(guild)
        )
