import stat
import subprocess
import sys
from pathlib import Path

import pytest

from common.exceptions import FatalError
from common.private_folder import make_private_folder

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL 전용")
posix = pytest.mark.skipif(sys.platform == "win32", reason="macOS와 Linux 권한 전용")


@posix
def test_new_folder_is_private(tmp_path: Path) -> None:
    folder = tmp_path / "secrets" / "drive"
    make_private_folder(folder)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


@posix
def test_shared_folder_is_refused_and_left_alone(tmp_path: Path) -> None:
    tmp_path.chmod(0o777)
    with pytest.raises(FatalError, match="다른 사용자"):
        make_private_folder(tmp_path)
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o777


@windows
def test_new_windows_folder_passes_every_time(tmp_path: Path) -> None:
    folder = tmp_path / "secrets" / "drive"
    make_private_folder(folder)
    make_private_folder(folder)


@windows
def test_shared_windows_folder_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "shared"
    folder.mkdir()
    # S-1-1-0은 Everyone이다. 이름은 Windows 언어마다 달라 번호로 적는다
    subprocess.run(["icacls", str(folder), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True)  # noqa: S603, S607
    with pytest.raises(FatalError, match="다른 사용자"):
        make_private_folder(folder)
