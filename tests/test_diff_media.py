"""只读差异、语音转写及本地图片边界测试。"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agy_telegram.commands.diff import run_git_diff_summary
from agy_telegram.media import find_safe_local_images, transcribe_audio_with_agy


class DiffMediaTests(unittest.TestCase):
    """使用临时工作区隔离文件及 Git 操作。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()

    def git(self, *args: str) -> str:
        """执行测试仓库初始化与查询命令。"""
        return subprocess.run(
            ["git", *args], cwd=self.project, check=True,
            capture_output=True, text=True,
        ).stdout

    def init_repo(self) -> Path:
        """创建含初始提交的测试仓库。"""
        self.git("init")
        file = self.project / "example.txt"
        file.write_text("original\n")
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.test",
                 "commit", "-m", "initial")
        return file

    def test_non_repo_missing_and_clean(self) -> None:
        self.assertIn("不是 Git", run_git_diff_summary(str(self.project)))
        self.assertIn("无法", run_git_diff_summary(str(self.root / "missing")))
        self.init_repo()
        self.assertIn("无变更", run_git_diff_summary(str(self.project)))

    def test_staged_unstaged_untracked_and_read_only(self) -> None:
        file = self.init_repo()
        file.write_text("staged\n")
        self.git("add", ".")
        file.write_text("unstaged\n")
        (self.project / "new.txt").write_text("new")
        index = self.project / ".git/index"
        before = index.read_bytes()
        status = self.git("status", "--short")
        with patch.dict(os.environ, {"GIT_DIR": "/nonexistent"}):
            output = run_git_diff_summary(str(self.project))
        self.assertIn("+staged", output)
        self.assertIn("+unstaged", output)
        self.assertIn("?? new.txt", output)
        self.assertEqual(status, self.git("status", "--short"))
        self.assertEqual(before, index.read_bytes())
        self.assertEqual(file.read_text(), "unstaged\n")

    def test_truncation_and_fence_injection(self) -> None:
        file = self.init_repo()
        file.write_text("```\n" + "长" * 5000)
        output = run_git_diff_summary(str(self.project), 180)
        self.assertLessEqual(len(output), 180)
        self.assertTrue(output.startswith("```diff\n"))
        self.assertTrue(output.endswith("\n```"))
        self.assertIn("已截断", output)
        self.assertEqual(run_git_diff_summary(str(self.project), 10000).count("```"), 2)
        with self.assertRaises(ValueError):
            run_git_diff_summary(str(self.project), 10)

    def test_diff_failures(self) -> None:
        for error, expected in (
            (subprocess.TimeoutExpired("git", 15), "超时"),
            (FileNotFoundError(), "无法"),
            (subprocess.CalledProcessError(1, ["git", "--no-pager", "status"]), "失败"),
        ):
            with self.subTest(error=error), patch(
                "agy_telegram.commands.diff.subprocess.run", side_effect=error
            ):
                self.assertIn(expected, run_git_diff_summary(str(self.project)))

    def test_stt_arguments_environment_and_output(self) -> None:
        audio = self.project / 'audio " sample.ogg'
        audio.write_bytes(b"audio")
        env = {"TELEGRAM_BOT_TOKEN": "secret", "OTHER_SECRET": "secret",
               "OPENAI_API_KEY": "secret", "PASSWORD": "secret", "PATH": "/bin"}
        with patch.dict(os.environ, env, clear=True), patch(
            "agy_telegram.media.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, ' "你好" \n', ""),
        ) as run:
            self.assertEqual(transcribe_audio_with_agy(audio, "custom-agy", "custom-model", 3), "你好")
            args = run.call_args.args[0]
            self.assertEqual(args[0:2], ["custom-agy", "--print"])
            self.assertIn('audio \\" sample.ogg', args[2])
            self.assertEqual(args[3:], ["--model", "custom-model", "--effort", "low",
                                        "--disable-slash-commands", "--mode", "auto"])
            self.assertEqual(run.call_args.kwargs["env"], {"PATH": "/bin"})
            self.assertEqual(run.call_args.kwargs["timeout"], 3)
            self.assertEqual(os.environ["TELEGRAM_BOT_TOKEN"], "secret")

    def test_stt_empty_and_errors(self) -> None:
        audio = self.project / "audio.ogg"
        audio.touch()
        for output in ("", " [EMPTY] \n", '"[EMPTY]"'):
            with patch("agy_telegram.media.subprocess.run", return_value=
                       subprocess.CompletedProcess([], 0, output, "")):
                self.assertEqual(transcribe_audio_with_agy(audio), "")
        with patch("agy_telegram.media.subprocess.run", return_value=
                   subprocess.CompletedProcess([], 1, "secret", "secret")):
            with self.assertRaisesRegex(RuntimeError, "退出码 1") as raised:
                transcribe_audio_with_agy(audio)
            self.assertNotIn("secret", str(raised.exception))
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("agy", 1)):
            with patch("agy_telegram.media.subprocess.run", side_effect=error):
                with self.assertRaises(type(error)):
                    transcribe_audio_with_agy(audio)
        with self.assertRaises(FileNotFoundError):
            transcribe_audio_with_agy(self.project / "missing")
        with self.assertRaises(ValueError):
            transcribe_audio_with_agy(self.project)

    def test_image_formats_order_dedup_and_limit(self) -> None:
        files = [self.project / name for name in ("space image.PNG", "a.jpg", "b.webp", "c.gif", "d.jpeg")]
        for file in files:
            file.touch()
        text = f'![图]({files[0].as_uri()}) `a.jpg` ./b.webp "{files[3]}" d.jpeg a.jpg'
        self.assertEqual(find_safe_local_images(text, str(self.project)), files[:4])
        self.assertEqual(find_safe_local_images(text, str(self.project), 9), files)
        self.assertEqual(find_safe_local_images(text, str(self.project), 0), [])

    def test_image_roots_traversal_symlinks_and_missing(self) -> None:
        outside = self.root / "outside.png"
        outside.touch()
        brain = self.root / ".gemini/antigravity-cli/brain"
        brain.mkdir(parents=True)
        generated = brain / "generated.png"
        generated.touch()
        (self.project / "escape.png").symlink_to(outside)
        (self.project / "directory.png").mkdir()
        (self.project / "notes.txt").touch()
        (self.project / "broken.png").symlink_to(self.root / "missing.png")
        sibling = self.root / "project-other"
        sibling.mkdir()
        (sibling / "x.png").touch()
        text = (f'{outside} ../outside.png escape.png directory.png notes.txt missing.png '
                f'broken.png {sibling}/x.png file://remote{generated} '
                f'{self.project}/%2e%2e/outside.png '
                f'![x](file://{self.project}/%2e%2e/outside.png) '
                '~/'+'.gemini/antigravity-cli/brain/generated.png')
        with patch("agy_telegram.media.Path.home", return_value=self.root), patch.dict(
            os.environ, {"HOME": str(self.root)}
        ):
            self.assertEqual(find_safe_local_images(text, str(self.project)), [generated])


if __name__ == "__main__":
    unittest.main()
