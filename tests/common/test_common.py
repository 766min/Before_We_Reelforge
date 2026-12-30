import logging
import re
import time
from pathlib import Path

import pytest

from common.config import optional, positive_int, require
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.logger import MaskingFormatter, mask, setup_logging

# .env.example에서 로그에 나와도 되는 이름. 새 이름은 여기 적거나 로그에서 가려져야 한다
_NOT_SECRET = {
    *("APP_ORIGIN", "SMTP_HOST", "SMTP_PORT", "UPLOAD_HISTORY_ADMIN_ALL"),
    *("APP_ENV", "TIMEZONE", "SCAN_CRON", "REELFORGE_PROMPT_LABEL"),
    *("LLM_PROVIDER", "LLM_MODEL_LUNA", "LLM_MODEL_SOL", "LLM_MODEL_TERA"),
    *("DRIVE_MCP_URL", "DRIVE_CREDENTIALS_PATH", "DRIVE_TOKEN_PATH", "DRIVE_ROOT_FOLDER_ID"),
    *("DRIVE_TIL_RAW_FOLDER_ID", "DRIVE_TIL_DRAFTS_FOLDER_ID", "DRIVE_STORYBOARDS_FOLDER_ID"),
    *("REELFORGE_GRAPH_ENABLED", "REELFORGE_VIDEO_CLEANUP_ENABLED", "REELFORGE_DATA_DIR"),
    "APPROVED_DESTINATIONS",
    *("LLM_PROJECT_ID", "TTS_WORKSPACE"),
    *("GOOGLE_LOGIN_CLIENT_ID", "GOOGLE_LOGIN_REDIRECT_URI"),
    *("NOTION_MCP_URL", "NOTION_MCP_MODE", "NOTION_LOCAL_MCP_URL", "NOTION_TOKEN_DIR"),
    *("LANGFUSE_BASE_URL", "LANGFUSE_TRACING_ENABLED"),
    *("NOTION_DOCUMENTS_DATA_SOURCE_ID", "NOTION_PERSONAS_DATA_SOURCE_ID"),
    *("NOTION_STORYBOARDS_DATA_SOURCE_ID", "NOTION_PUBLICATIONS_DATA_SOURCE_ID"),
    *("BUFFER_MCP_URL", "BUFFER_ORGANIZATION_ID", "BUFFER_CHANNEL_ID"),
    *("TTS_MODEL_ID", "TTS_VOICE_ID_A", "TTS_VOICE_ID_B", "TTS_VOICE_ID_C", "TTS_VOICE_ID_MS"),
    *("REVIEWER_ID", "RECOVERY_OWNER", "SLACK_CHANNEL_ID"),
    *("LOG_LEVEL", "LOG_FILE", "LLM_TIMEOUT", "DB_CONNECT_TIMEOUT", "DB_POOL_SIZE"),
    *("MCP_HOST", "MCP_PORT", "MCP_SERVER_URL"),
    "DATABASE_URL",  # 주소 속 비밀번호만 가린다 (test_log_hides_patterns)
}


def _format(message: str) -> str:
    record = logging.LogRecord("t", logging.INFO, "", 0, message, None, None)
    return MaskingFormatter("%(message)s").format(record)


def test_require_returns_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "value")
    assert require("SOME_KEY") == "value"


def test_require_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOME_KEY", raising=False)
    with pytest.raises(FatalError, match="SOME_KEY"):
        require("SOME_KEY")


def test_require_empty_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "")
    with pytest.raises(FatalError, match="SOME_KEY"):
        require("SOME_KEY")


def test_optional_uses_default_for_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_NAME", "")
    assert optional("SOME_NAME", "5") == "5"


@pytest.mark.parametrize("value", ["five", "1.5", "0", "-1"])
def test_positive_int_rejects(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SOME_TIMEOUT", value)
    with pytest.raises(FatalError, match="SOME_TIMEOUT"):
        positive_int("SOME_TIMEOUT", 5)


def test_positive_int_reads_value_or_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_TIMEOUT", "7")
    assert positive_int("SOME_TIMEOUT", 5) == 7
    monkeypatch.setenv("SOME_TIMEOUT", "")
    assert positive_int("SOME_TIMEOUT", 5) == 5


def test_wrong_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "LOUD")
    with pytest.raises(FatalError, match="LOG_LEVEL"):
        setup_logging()


def test_exceptions_do_not_overlap() -> None:
    """다시 시도할 오류만 잡으려다 다른 오류까지 잡으면 안 된다."""
    kinds = (RetryableError, FatalError, ManualRequiredError)
    for kind in kinds:
        assert issubclass(kind, ReelforgeError)
        assert [other for other in kinds if issubclass(kind, other)] == [kind]


@pytest.mark.parametrize(
    "name",
    [
        "SOME_KEY",
        "SOME_SECRET",
        "SOME_TOKEN",
        "SOME_PASSWORD",
        "PGPASSWORD",
        "SMTP_USER",
        "SMTP_FROM",
        "INITIAL_ADMIN_EMAIL",
    ],
)
def test_log_hides_env_secrets(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "fake-value-1234")
    assert _format("a fake-value-1234 b fake-value-1234") == "a *** b ***"


def test_log_hides_slack_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://hooks.slack.com/services/TFAKE/BFAKE/fake"
    monkeypatch.setenv("SLACK_WEBHOOK_URL", url)
    assert _format(f"전송 실패: {url}") == "전송 실패: ***"


def test_log_hides_every_secret_in_env_example(monkeypatch: pytest.MonkeyPatch) -> None:
    example = Path(__file__).parents[2] / ".env.example"
    names = re.findall(r"^([A-Z0-9_]+)=", example.read_text(encoding="utf-8"), re.M)
    shown = set()
    for name in names:
        with monkeypatch.context() as patch:
            patch.setenv(name, "fake-value-1234")
            if "fake-value-1234" in _format("fake-value-1234"):
                shown.add(name)
    assert shown <= _NOT_SECRET


def test_log_keeps_normal_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_NAME", "normal-value")
    monkeypatch.setenv("SOME_KEY", "short")  # 짧은 값까지 가리면 평범한 글자가 지워진다
    assert _format("normal-value short") == "normal-value short"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Authorization: Bearer abc.def-1", "Authorization: Bearer ***"),
        ("authorization: bearer abc", "authorization: bearer ***"),
        ("key=sk-fake-12345678", "key=sk-***"),
        ("키는" + "sk-" + "fake" * 3 + "입니다", "키는sk-***입니다"),  # 한글 바로 뒤에 붙은 키
        ("sk-" + "fake" * 3, "sk-***"),  # 키 하나만 있는 경우
        ("task-" + "fake" * 3, "task-" + "fake" * 3),  # 영문 단어 속 sk-는 그대로
        ("/me?access_token=abc&fields=id", "/me?access_token=***&fields=id"),
        ("postgresql://user:pw@host/db", "postgresql://user:***@host/db"),
        ("https://example.com/a:b", "https://example.com/a:b"),
        ("fake.user@example.com으로 보냄", "***으로 보냄"),
        ("fake+tag@example.com", "***"),
        ("fake@localhost a@ @b.c", "fake@localhost a@ @b.c"),
        ("a@b.co+c@d.com+e@f.com", "*********"),  # 앞 주소에 붙어 시작하는 주소
        ("010 0000 0000+a@b.com", "******"),
        ("010 0000 0000@x.com", "***@x.com"),
        ("010-0000-0000.a@b.com", "***"),
        ("연락처 010-0000-0000", "연락처 ***"),
        ("연락처 01000000000", "연락처 ***"),
        ("연락처 +82 10-0000-0000", "연락처 ***"),
        ("연락처 +821000000000", "연락처 ***"),
        ('{"access_token": "fake", "scope": "a"}', '{"access_token": "***", "scope": "a"}'),
        ("{'client_secret': 'fake'}", "{'client_secret': '***'}"),
    ],
)
def test_log_hides_patterns(message: str, expected: str) -> None:
    assert _format(message) == expected


@pytest.mark.parametrize("unit", ["+", "a.", "a@", "010-0000-0000."])
def test_mask_handles_long_input_quickly(unit: str) -> None:
    """외부 입력이 로그에 남을 때 가리기가 서버를 붙잡지 않는다. 제곱 시간이면 수십 초 걸린다."""
    text = unit * (200_000 // len(unit))
    started = time.perf_counter()
    mask(text)
    assert time.perf_counter() - started < 3


def test_setup_logging_hides_secret_in_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(logging.root, "handlers", [])  # 끝나면 pytest의 설정으로 되돌아간다
    monkeypatch.setattr(logging.root, "level", logging.WARNING)
    monkeypatch.setenv("SOME_TOKEN", "fake-value-1234")
    monkeypatch.setenv("LOG_LEVEL", "")
    monkeypatch.setenv("LOG_FILE", str(tmp_path / "logs" / "app.log"))
    setup_logging()
    log = logging.getLogger("t")
    log.debug("안 보임")
    try:
        raise ValueError("fake-value-1234")
    except ValueError:
        log.exception("실패")
    output = capsys.readouterr().err
    assert "[ERROR] t:" in output
    assert "ValueError: ***" in output
    assert "fake-value-1234" not in output
    assert "안 보임" not in output
    saved = (tmp_path / "logs" / "app.log").read_text(encoding="utf-8")
    assert "ValueError: ***" in saved
    assert "fake-value-1234" not in saved
