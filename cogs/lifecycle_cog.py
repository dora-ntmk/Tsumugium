"""Bot・ギルド・Soundboardのライフサイクルイベントを登録する。"""

import io
import json

import discord

from backup import start as start_backup
from services.error_notification_service import ensure_error_notifier


class LifecycleCog:
  def __init__(
      self,
      client,
      tree,
      server_config,
      dict_manager,
      sound_boards,
      *,
      backup_databases,
      status_service,
      error_notifier=None,
      ready_state=None,
      update_watch=None,
      reconnect_service=None,
      user_config=None,
      user_reading_service=None,
  ):
    self.client = client
    self.tree = tree
    self.server_config = server_config
    self.dict_manager = dict_manager
    self.sound_boards = sound_boards
    self.backup_databases = backup_databases
    self.status_service = status_service
    self.error_notifier = ensure_error_notifier(error_notifier)
    self.ready_state = ready_state
    self.update_watch = update_watch
    self.reconnect_service = reconnect_service
    self.user_config = user_config
    self.user_reading_service = user_reading_service
    self._reconnect_started = False
    self._reset_notice_started = False
    self.backup_task = None
    self._register()

  async def _restore_voice(self) -> None:
    restored = await self.reconnect_service.restore()
    if restored:
      print(f"on_ready: {restored}個のVCにつなぎ直しました")
    self.reconnect_service.start()

  async def _send_user_reading_reset_notices(self) -> None:
    sent, skipped, deferred = await self.user_reading_service.notify_reset_users(
      self.client,
      error_notifier=self.error_notifier,
    )
    if sent or skipped or deferred:
      print(
        f"[user-reading] リセット通知DM完了: 成功={sent}件, 完了スキップ={skipped}件, 再試行保留={deferred}件"
      )

  def _register(self) -> None:
    @self.client.event
    async def on_ready():
      await self.tree.sync()
      current_guild_ids = {str(guild.id) for guild in self.client.guilds}
      database_guild_ids = self.server_config.get_all_guild_ids()

      for guild_id in current_guild_ids - database_guild_ids:
        self.server_config.init_guild(int(guild_id))
        print(f"on_ready: init_guild {guild_id}")

      for guild_id in database_guild_ids - current_guild_ids:
        self.server_config.remove_guild(int(guild_id))
        self.dict_manager.remove_guild(int(guild_id))
        self.sound_boards.remove_guild(int(guild_id))
        if self.user_config is not None:
          self.user_config.remove_guild(int(guild_id))
        print(f"on_ready: remove_guild {guild_id}")

      for guild_id in current_guild_ids:
        await self.sound_boards.refresh(guild_id)
        print(f"on_ready: refresh {guild_id}")

      self.backup_task = start_backup(
        self.backup_databases,
        self.error_notifier,
      )
      await self.status_service.update()
      print(discord.__version__)
      # 起動の準備がすべて終わってから、インストーラーへ知らせる
      if self.ready_state is not None:
        self.ready_state.mark_ready()
      # 更新中の表示と、更新の結果の知らせ（ステータスを書き換えるので、ふだんの表示を出したあとに始める）
      if self.update_watch is not None:
        self.update_watch.start()
      # 再起動・更新の前につないでいたVCにつなぎ直す（Gatewayの再接続で on_ready が再び呼ばれても1回だけ）
      if self.reconnect_service is not None and not self._reconnect_started:
        self._reconnect_started = True
        self.error_notifier.create_task(self._restore_voice(), "voice reconnect")
      # サーバー単位化でリセットされた旧設定のDM通知（1起動につき1回だけ）
      if self.user_reading_service is not None and not self._reset_notice_started:
        self._reset_notice_started = True
        if self.user_reading_service.user_config.get_pending_reset_notices():
          self.error_notifier.create_task(
            self._send_user_reading_reset_notices(),
            "user reading reset notices",
          )

    @self.client.event
    async def on_guild_join(guild):
      self.server_config.init_guild(guild.id)
      self.status_service.schedule_update()

    @self.client.event
    async def on_guild_remove(guild):
      try:
        combined = dict(self.dict_manager.get_entries(guild.id))
        if combined:
          data = json.dumps(
            combined,
            ensure_ascii=False,
            indent=2,
          ).encode("utf-8")
          file = discord.File(
            io.BytesIO(data),
            filename=f"{guild.id}_dict.json",
          )
          owner = guild.owner
          if owner is None and guild.owner_id:
            try:
              owner = await self.client.fetch_user(guild.owner_id)
            except (discord.NotFound, discord.HTTPException):
              pass
          if owner:
            try:
              dm = await owner.create_dm()
              await dm.send(
                content=f"サーバー「{guild.name}」の辞書データをお送りします。",
                files=[file],
              )
            except (discord.Forbidden, discord.HTTPException):
              pass
      except Exception as e:
        self.error_notifier.report(f"Exception in on_guild_remove (DM): {e}")
      finally:
        self.server_config.remove_guild(guild.id)
        self.dict_manager.remove_guild(guild.id)
        self.sound_boards.remove_guild(guild.id)
        if self.user_config is not None:
          self.user_config.remove_guild(guild.id)
        self.status_service.schedule_update()

    @self.client.event
    async def on_socket_raw_receive(message):
      data = json.loads(message)
      if data.get("op") != 0:
        return
      event_type = data.get("t")
      payload = data.get("d")
      if payload is None:
        return
      if event_type in (
          "GUILD_SOUNDBOARD_SOUND_CREATE",
          "GUILD_SOUNDBOARD_SOUND_UPDATE",
      ):
        self.sound_boards.add(
          payload["guild_id"],
          payload["sound_id"],
          payload["name"],
        )
      elif event_type == "GUILD_SOUNDBOARD_SOUND_DELETE":
        self.sound_boards.delete(
          payload["guild_id"],
          payload["sound_id"],
        )
