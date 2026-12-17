# Copyright (c) 2026 Carlos Sarmiento
"""A wheel must retain every tracked runtime Python module."""

import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path


class WheelPackagingTests(unittest.TestCase):
    def test_tracked_runtime_modules_are_in_wheel(self) -> None:
        root = Path(__file__).resolve().parents[1]
        uv = shutil.which("uv")
        git = shutil.which("git")
        assert uv is not None
        assert git is not None
        tracked = subprocess.run(
            [git, "ls-files", "-z", "domovoy"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split("\0")
        with tempfile.TemporaryDirectory() as output:
            subprocess.run(
                [uv, "build", "--wheel", "--out-dir", output],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            wheels = list(Path(output).glob("*.whl"))
            assert len(wheels) == 1
            with zipfile.ZipFile(wheels[0]) as archive:
                for path in tracked:
                    if path.endswith((".py", ".pyi")):
                        with self.subTest(path=path):
                            assert archive.read(path) == (root / path).read_bytes()
