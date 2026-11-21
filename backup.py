"""
ファイル名：backup.py
作者：どら
説明：SQLite データベース自動バックアップモジュール。
      設定した時刻・間隔で DB ファイルを非同期にバックアップし、
      古いバックアップを自動削除してディスク使用量を管理する。
依存関係：なし
"""
import asyncio
import os
import sqlite3
from datetime import datetime, date, timedelta
from pathlib import Path

from config import BACKUP_DIR, BACKUP_TIMES, BACKUP_INTERVAL_DAYS, BACKUP_KEEP
from services.error_notification_service import ensure_error_notifier

# バックアップ判定の基準日（固定）
_EPOCH = date(2000, 1, 1)


def parse_backup_times(times_str: str, error_notifier=None) -> list[tuple[int, int]]:
  """
  "03:00,15:00" -> [(3, 0), (15, 0)]
  空文字列 -> [] (バックアップ無効)
  時が 0〜23、分が 0〜59 のものだけ残す。範囲外の時刻は、後で実行時刻の計算が
  失敗してバックアップのタスクそのものが止まるため、ここで読み捨てる。
  """
  result = []
  for part in times_str.split(","):
    part = part.strip()
    if not part:
      continue
    try:
      h, m = part.split(":")
      hour, minute = int(h), int(m)
    except ValueError:
      ensure_error_notifier(error_notifier).report(
        f"[backup] 無効な時刻フォーマットをスキップ: '{part}' (HH:MM 形式で指定してください)"
      )
      continue
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
      ensure_error_notifier(error_notifier).report(
        f"[backup] 範囲外の時刻をスキップ: '{part}' (時は0〜23、分は0〜59で指定してください)"
      )
      continue
    result.append((hour, minute))
  return result


def next_run_time(times: list[tuple[int, int]]) -> datetime:
  """現在時刻から最も近い次の実行時刻を返す。"""
  now = datetime.now()
  candidates = []
  for h, m in times:
    today_run = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if today_run > now:
      candidates.append(today_run)
    # 翌日の同時刻も候補に追加
    candidates.append(today_run + timedelta(days=1))
  return min(candidates)


def is_backup_day(interval_days: int) -> bool:
  """今日がバックアップ実行日かどうかを返す。"""
  if interval_days <= 1:
    return True
  elapsed = (date.today() - _EPOCH).days
  return elapsed % interval_days == 0


def backup_db(
    db_path: str,
    backup_dir: str,
    error_notifier=None,
    *,
    filename_suffix: str = "",
) -> str | None:
  """
  SQLite データベースをバックアップし、保存先パスを返す。
  失敗時は None を返す。
  """
  src = Path(db_path)
  if not src.exists():
    ensure_error_notifier(error_notifier).report(
      f"[backup] バックアップ対象が見つかりません: {db_path}"
    )
    return None

  dest_dir = Path(backup_dir)
  dest_dir.mkdir(parents=True, exist_ok=True)

  timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
  suffix = f"_{filename_suffix}" if filename_suffix else ""
  dest_path = dest_dir / f"backup_{src.stem}_{timestamp}{suffix}.db"

  try:
    src_conn = None
    dest_conn = None
    try:
      src_conn = sqlite3.connect(str(src), timeout=30)
      dest_conn = sqlite3.connect(str(dest_path), timeout=30)
      with dest_conn:
        src_conn.backup(dest_conn)
    finally:
      if dest_conn is not None:
        dest_conn.close()
      if src_conn is not None:
        src_conn.close()
    return str(dest_path)
  except Exception as e:
    ensure_error_notifier(error_notifier).report(
      f"[backup] バックアップ失敗 ({db_path}): {e}"
    )
    # 不完全なファイルを削除
    if dest_path.exists():
      dest_path.unlink()
    return None


def rotate_backups(
    db_name: str,
    backup_dir: str,
    keep: int,
    error_notifier=None,
) -> None:
  """古いバックアップファイルを削除して keep 件に維持する。

  keep が 1 未満のときは最新の1件だけ残す。
  0 や負数をそのまま渡すと作成したばかりのバックアップまで消えるため、下限を1に絞る。
  """
  keep = max(1, keep)
  dest_dir = Path(backup_dir)
  pattern = f"backup_{db_name}_*.db"
  files = sorted(
    path
    for path in dest_dir.glob(pattern)
    if not path.stem.endswith("_v3-latest")
  )  # 移行前バックアップを除き、ファイル名のタイムスタンプ順
  excess = files[:max(0, len(files) - keep)]
  for f in excess:
    try:
      f.unlink()
      print(f"[backup] 古いバックアップを削除: {f.name}")
    except Exception as e:
      ensure_error_notifier(error_notifier).report(
        f"[backup] 削除失敗 ({f.name}): {e}"
      )


def run_backup(
    db_paths: list[str],
    backup_dir: str,
    keep: int,
    error_notifier=None,
) -> None:
  """複数の DB をバックアップし、ローテーションを行う。"""
  print(f"[backup] バックアップ開始: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
  for db_path in db_paths:
    result = backup_db(db_path, backup_dir, error_notifier)
    if result:
      print(f"[backup] 完了: {result}")
      db_name = Path(db_path).stem
      rotate_backups(db_name, backup_dir, keep, error_notifier)
  print("[backup] バックアップ終了")


async def backup_scheduler(db_paths: list[str], error_notifier=None) -> None:
  """バックアップスケジューラー本体。on_ready から asyncio.create_task で起動する。"""
  notifier = ensure_error_notifier(error_notifier)
  times = parse_backup_times(BACKUP_TIMES, notifier)
  if not times:
    print("[backup] BACKUP_TIMES が未設定のためバックアップは無効です")
    return

  try:
    interval_days = int(BACKUP_INTERVAL_DAYS)
  except ValueError:
    notifier.report(f"[backup] BACKUP_INTERVAL_DAYS の値が不正です: '{BACKUP_INTERVAL_DAYS}' (整数で指定してください)")
    interval_days = 1

  try:
    keep = int(BACKUP_KEEP)
  except ValueError:
    notifier.report(f"[backup] BACKUP_KEEP の値が不正です: '{BACKUP_KEEP}' (整数で指定してください)")
    keep = 7
  if keep < 1:
    notifier.report(
      f"[backup] BACKUP_KEEP は1以上で指定してください: '{BACKUP_KEEP}' (最新の1件を残します)"
    )
    keep = 1

  print(f"[backup] スケジューラー起動 (実行時刻: {BACKUP_TIMES}, {interval_days}日おき, {keep}世代保持)")

  while True:
    next_time = next_run_time(times)
    wait_sec = (next_time - datetime.now()).total_seconds()
    print(f"[backup] 次回実行: {next_time.strftime('%Y-%m-%d %H:%M:%S')} ({wait_sec:.0f}秒後)")
    await asyncio.sleep(max(0, wait_sec))

    if is_backup_day(interval_days):
      run_backup(db_paths, BACKUP_DIR, keep, notifier)
    else:
      print(f"[backup] 本日はバックアップ対象日ではありません (BACKUP_INTERVAL_DAYS={interval_days})")


def start(db_paths: list[str], error_notifier=None) -> asyncio.Task:
  """バックアップスケジューラーを非同期タスクとして起動する。"""
  notifier = ensure_error_notifier(error_notifier)
  return notifier.create_task(
    backup_scheduler(db_paths, notifier),
    "backup scheduler",
  )
