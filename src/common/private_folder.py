"""로그인 토큰을 둘 본인 전용 폴더."""

import sys
from pathlib import Path

from common.exceptions import FatalError


def make_private_folder(folder: Path) -> None:
    """폴더를 만든다. 이미 있는 폴더가 안전하지 않으면 권한을 바꾸지 않고 멈춘다."""
    # Python 3.13은 Windows에서도 0700을 본인 전용 ACL로 바꿔 준다
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if others_allowed(folder):
        raise FatalError(
            f"{folder} 폴더를 다른 사용자도 쓸 수 있습니다. 새 폴더 경로로 바꿔 다시 실행하세요."
        )


if sys.platform == "win32":
    # pywin32는 mcp가 Windows에서 함께 설치한다
    import win32api
    import win32security

    # SYSTEM, Administrators, 소유자. 관리자는 어차피 막을 수 없다
    _TRUSTED = {"S-1-5-18", "S-1-5-32-544", "S-1-3-4", "S-1-3-0"}

    def others_allowed(path: Path) -> bool:
        """본인과 관리자 말고도 접근할 수 있는지 본다. 0600이 통하지 않아 ACL을 읽는다."""
        try:
            acl = win32security.GetNamedSecurityInfo(
                str(path), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION
            ).GetSecurityDescriptorDacl()
        except win32security.error as error:
            # POSIX의 stat과 같은 방식으로 실패를 알려 파일을 읽기 전에 멈춘다.
            raise OSError("파일 접근 권한을 확인할 수 없습니다.") from error
        if acl is None:  # ACL이 없으면 누구나 열 수 있다
            return True
        process = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32security.TOKEN_QUERY
        )
        me = win32security.GetTokenInformation(process, win32security.TokenUser)[0]
        trusted = _TRUSTED | {win32security.ConvertSidToStringSid(me)}
        entries = [acl.GetAce(index) for index in range(acl.GetAceCount())]
        return any(
            entry[0][0] != win32security.ACCESS_DENIED_ACE_TYPE
            and win32security.ConvertSidToStringSid(entry[-1]) not in trusted
            for entry in entries
        )

else:

    def others_allowed(path: Path) -> bool:
        """다른 사용자가 파일을 읽거나, 폴더 안의 파일을 바꿔치기할 수 있는지 본다."""
        return bool(path.stat().st_mode & (0o022 if path.is_dir() else 0o077))
