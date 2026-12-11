"""ギルド単位で保持する一時的な実行状態。"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field

from models.audio_item import AudioItem


@dataclass(slots=True)
class GuildSession:
  queue: asyncio.Queue[AudioItem] = field(default_factory=asyncio.Queue)
  player_task: asyncio.Task | None = None
  keepalive_task: asyncio.Task | None = None
  temporary_text_channel_id: int | None = None
  pending_text_channel_id: int | None = None
  # 人が残っているVCからBotが抜けたときのVC。そのVCから人がいなくなるまでAutoJoinしない
  auto_join_suppressed_channel_id: int | None = None
  skipping: bool = False
  clearing: bool = False
  # クリアのたびに1つ上がる。音声を作っている途中にクリアされたメッセージを捨てるために使う
  clear_generation: int = 0
  current_tts_path: str | None = None
  expected_stop_paths: set[str] = field(default_factory=set)
  current_message_id: int | None = None
  # 削除されたメッセージID。挿入順を保持し、上限超過時は古いものから捨てる
  cancelled_message_ids: OrderedDict[int, None] = field(default_factory=OrderedDict)
  # サーバーミュート／ステージsuppressによる読み上げ停止を通知済みか（解除・退出・VC移動で戻す）
  muted_notified: bool = False
  # 現在のVC接続中にサウンドボード権限不足を通知済みか（退出・VC移動・再生成功・権限回復で戻す）
  soundboard_permission_notified: bool = False
