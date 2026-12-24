"""로그인 토큰을 둘 본인 전용 폴더."""

import sys
from pathlib import Path

from common.exceptions import FatalError


def make_private_folder(folder: Path) -> None:
    """폴더를 만든다. 이미 있는데 다른 사용자도 열 수 있으면 Windows에서는 멈춘다.

    Windows는 파일별 0600이 통하지 않아, 파일이 물려받는 폴더의 접근 권한(ACL)을 본다.
    """
    # Python 3.13은 Windows에서도 0700을 본인 전용 ACL로 바꿔 준다
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform == "win32" and _others_allowed(folder):
        raise FatalError(
            f"{folder} 폴더를 다른 사용자도 열 수 있습니다. 새 폴더 경로로 바꿔 다시 실행하세요."
        )


if sys.platform == "win32":
    # pywin32는 mcp가 Windows에서 함께 설치한다
    import win32api
    import win32security

    # SYSTEM, Administrators, 소유자. 관리자는 어차피 막을 수 없다
    _TRUSTED = {"S-1-5-18", "S-1-5-32-544", "S-1-3-4", "S-1-3-0"}

    def _others_allowed(folder: Path) -> bool:
        acl = win32security.GetNamedSecurityInfo(
            str(folder), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION
        ).GetSecurityDescriptorDacl()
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
