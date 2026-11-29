"""配布用zipを作るスクリプト（scripts/build_release.py）のテスト。"""

import hashlib
import importlib.util
import json
import os
import subprocess
import zipfile
from pathlib import Path
from unittest import mock

from tests.support import TempDirTestCase


ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
  "build_release", ROOT / "scripts" / "build_release.py"
)
build_release = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build_release)


class ParseVersionTest(TempDirTestCase):
  def test_stable_version(self):
    self.assertEqual(
      build_release.parse_version("v4.2.0.70"),
      {"version": "v4.2.0.70", "channel": "stable", "tag": "v4.2.0.70"},
    )

  def test_beta_version_becomes_tag_without_spaces(self):
    self.assertEqual(
      build_release.parse_version("v4.2.0.70 (beta 8)"),
      {"version": "v4.2.0.70 (beta 8)", "channel": "beta", "tag": "v4.2.0.70-beta.008"},
    )

  def test_invalid_versions_are_rejected(self):
    for version in ("v4.2.0", "v4.2.0.70 (beta 0)", "v4.2.0.70-beta.8"):
      with self.subTest(version=version):
        with self.assertRaises(ValueError):
          build_release.parse_version(version)

  def test_repository_version_can_be_resolved(self):
    version = build_release.read_version(ROOT / "config.py")
    build_release.parse_version(build_release.resolve_version(version, []))


class ResolveVersionTest(TempDirTestCase):
  TAGS = ["v4.3.0.71", "v4.4.0.72-beta.19", "v4.4.0.72-beta.020", "not-a-version"]

  def test_unreleased_stable_stays_stable(self):
    self.assertEqual(build_release.resolve_version("v4.4.0.72", self.TAGS), "v4.4.0.72")

  def test_released_stable_is_rejected(self):
    """メジャー・マイナー・パッチが同じ正式版を出していたら、勝手に次の版にせずエラーにする。"""
    for released in (["v4.4.0.72"], []):
      tags = self.TAGS + (["v4.4.0.72"] if not released else [])
      with self.subTest(draft=bool(released)):
        with self.assertRaises(build_release.ReleasedVersionError) as caught:
          build_release.resolve_version("v4.4.0.72", tags, released)
        self.assertIn("v4.4.1.73 (beta)", str(caught.exception))
        self.assertIn("v4.5.0.73 (beta)", str(caught.exception))

  def test_same_semver_is_rejected_even_if_count_differs(self):
    tags = self.TAGS + ["v4.4.0.72"]
    for source in ("v4.4.0.73", "v4.4.0.73 (beta)", "v4.4.0.72 (beta)", "v4.4.0.72 (beta 3)"):
      with self.subTest(source=source):
        with self.assertRaises(build_release.ReleasedVersionError):
          build_release.resolve_version(source, tags)

  def test_beta_of_released_stable_is_not_matched(self):
    """出したのがベータだけなら、同じ版の正式版・ベータを出せる。"""
    tags = self.TAGS + ["v4.4.0.72", "v4.4.1.73-beta.001", "v4.4.1.73-beta.002"]
    self.assertEqual(build_release.resolve_version("v4.4.1.73 (beta)", tags), "v4.4.1.73 (beta 3)")
    self.assertEqual(build_release.resolve_version("v4.4.1.73", tags), "v4.4.1.73")

  def test_explicit_beta_uses_its_own_numbering(self):
    tags = self.TAGS + ["v4.4.0.72", "v4.4.1.73-beta.004"]
    self.assertEqual(build_release.resolve_version("v4.5.0.73 (beta)", tags), "v4.5.0.73 (beta 1)")
    self.assertEqual(build_release.resolve_version("v4.4.0.72 (beta)", self.TAGS), "v4.4.0.72 (beta 21)")

  def test_numbered_beta_is_kept(self):
    self.assertEqual(
      build_release.resolve_version("v4.4.0.72 (beta 3)", self.TAGS), "v4.4.0.72 (beta 3)"
    )

  def test_invalid_source_is_rejected(self):
    with self.assertRaises(ValueError):
      build_release.resolve_version("v4.4.0", self.TAGS)

  def test_stamp_config(self):
    text = 'A = 1\nVERSION      = "v4.4.0.72"\nLAST_UPDATED = "最終更新日（自動挿入）"\n'
    self.assertEqual(
      build_release.stamp_config(text, "v4.4.1.73 (beta 1)", "2026/11/20"),
      'A = 1\nVERSION      = "v4.4.1.73 (beta 1)"\nLAST_UPDATED = "2026/11/20"\n',
    )
    with self.assertRaises(ValueError):
      build_release.stamp_config('VERSION = "v1.0.0.1"\n', "v1.0.0.1", "2026/11/20")


class CheckVersionTest(TempDirTestCase):
  def _main(self, source, tags):
    with mock.patch.object(build_release, "read_version", return_value=source),         mock.patch.object(build_release, "git_tags", return_value=tags),         mock.patch.object(build_release, "build") as build,         mock.patch.dict(os.environ, {"GITHUB_ACTIONS": "", "GITHUB_OUTPUT": ""}),         mock.patch("sys.stdout"), mock.patch("sys.stderr"):
      code = build_release.main(["--check-version"])
    build.assert_not_called()
    return code

  def test_unreleased_version_passes(self):
    self.assertEqual(self._main("v4.4.1.73 (beta)", ["v4.4.0.72"]), 0)

  def test_released_version_fails(self):
    self.assertEqual(self._main("v4.4.0.72", ["v4.4.0.72"]), 1)


class CommitDateTest(TempDirTestCase):
  def test_commit_date_is_in_japan_time(self):
    # CIのランナーはUTCで動く。UTCの23:58は、日本時間では翌日の08:58
    env = {
      **os.environ,
      "TZ": "UTC",
      "GIT_AUTHOR_DATE": "2026-11-19T23:58:00+00:00",
      "GIT_COMMITTER_DATE": "2026-11-19T23:58:00+00:00",
    }
    def git(*args):
      subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=self.tmp_dir, check=True, capture_output=True, env=env,
      )
    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "test")
    with mock.patch.dict(os.environ, {"TZ": "UTC"}):
      self.assertEqual(build_release.commit_date(Path(self.tmp_dir), "HEAD"), "2026/11/20")


class FileSelectionTest(TempDirTestCase):
  def test_development_files_are_excluded(self):
    for path in (
        "tests/test_swap.py",
        ".github/workflows/ci.yml",
        "docs/ARCHITECTURE.md",
        "scripts/build_release.py",
        ".claude/CLAUDE.md",
        "AGENTS.md",
        ".gitignore",
    ):
      with self.subTest(path=path):
        self.assertFalse(build_release.is_distributed(path))

  def test_runtime_files_are_included(self):
    for path in (
        "main.py",
        "services/voice_service.py",
        "db/emoji_ja.json",
        ".env.template",
        "requirements.txt",
        "README.md",
        "LICENSE",
    ):
      with self.subTest(path=path):
        self.assertTrue(build_release.is_distributed(path))


class BuildTest(TempDirTestCase):
  def setUp(self):
    super().setUp()
    self.root = Path(self.tmp_dir) / "repo"
    files = {
      "config.py": 'VERSION      = "v4.2.0.70 (beta 3)"\n',
      "main.py": "print('main')\n",
      "db/emoji_ja.json": "{}\n",
      ".env.template": "DISCORD_BOT_TOKEN=\n",
      "tests/test_x.py": "# test\n",
      "AGENTS.md": "# spec\n",
    }
    for path, text in files.items():
      target = self.root / path
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_text(text, encoding="utf-8")
    self.files = sorted(files)
    self.lock = Path(self.tmp_path("requirements.lock"))
    self.lock.write_text("discord.py==0.0.0 --hash=sha256:dummy\n", encoding="utf-8")
    self.out = Path(self.tmp_dir) / "dist"

  def build(self):
    return build_release.build(
      self.root, self.out, self.lock, files=self.files, commit="0" * 40
    )

  def test_zip_contents_and_build_info(self):
    zip_path, _, info = self.build()
    self.assertEqual(zip_path.name, "tsumugium-v4.2.0.70-beta.003.zip")
    prefix = "tsumugium-v4.2.0.70-beta.003/"
    with zipfile.ZipFile(zip_path) as archive:
      names = sorted(archive.namelist())
      build_info = json.loads(archive.read(prefix + "build-info.json"))
      lock = archive.read(prefix + "requirements.lock").decode("utf-8")
    self.assertEqual(names, sorted(prefix + name for name in (
      ".env.template",
      "build-info.json",
      "config.py",
      "db/emoji_ja.json",
      "main.py",
      "requirements.lock",
    )))
    self.assertEqual(build_info, {
      "version": "v4.2.0.70 (beta 3)",
      "channel": "beta",
      "tag": "v4.2.0.70-beta.003",
      "commit": "0" * 40,
    })
    self.assertEqual(info, build_info)
    self.assertIn("discord.py==0.0.0", lock)

  def test_sha256_file_matches_zip(self):
    zip_path, sha_path, _ = self.build()
    digest = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    self.assertEqual(sha_path.read_text(encoding="utf-8"), f"{digest}  {zip_path.name}\n")

  def test_same_input_gives_same_zip(self):
    first, _, _ = self.build()
    first_bytes = first.read_bytes()
    os.remove(first)
    second, _, _ = self.build()
    self.assertEqual(second.read_bytes(), first_bytes)

  def test_executable_bit_is_kept(self):
    script = self.root / "install.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    self.files = sorted(self.files + ["install.sh"])
    zip_path, _, _ = self.build()
    prefix = "tsumugium-v4.2.0.70-beta.003/"
    with zipfile.ZipFile(zip_path) as archive:
      modes = {
        info.filename: (info.external_attr >> 16) & 0o777
        for info in archive.infolist()
      }
    self.assertEqual(modes[prefix + "install.sh"], 0o755)
    self.assertEqual(modes[prefix + "main.py"], 0o644)

  def test_resolved_version_is_written_into_config(self):
    (self.root / "config.py").write_text(
      'VERSION      = "v4.4.0.72"\nLAST_UPDATED = "最終更新日（自動挿入）"\n', encoding="utf-8",
    )
    zip_path, _, info = build_release.build(
      self.root, self.out, self.lock, files=self.files, commit="0" * 40,
      version="v4.4.1.73 (beta 1)", last_updated="2026/11/20",
    )
    self.assertEqual(zip_path.name, "tsumugium-v4.4.1.73-beta.001.zip")
    self.assertEqual(info["version"], "v4.4.1.73 (beta 1)")
    with zipfile.ZipFile(zip_path) as archive:
      config = archive.read("tsumugium-v4.4.1.73-beta.001/config.py").decode("utf-8")
    self.assertEqual(config, 'VERSION      = "v4.4.1.73 (beta 1)"\nLAST_UPDATED = "2026/11/20"\n')
    # リポジトリのファイルは書き換えない
    self.assertIn("最終更新日（自動挿入）", (self.root / "config.py").read_text(encoding="utf-8"))

  def test_missing_lock_file_is_an_error(self):
    os.remove(self.lock)
    with self.assertRaises(FileNotFoundError):
      self.build()
