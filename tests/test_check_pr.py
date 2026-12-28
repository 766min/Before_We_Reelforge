"""PR 규칙 검사. GitHub는 부르지 않고 가짜 응답과 내 컴퓨터의 시험 서버만 쓴다."""

import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from check_pr import Found, LookupFailed, PullRequest, check, github_lookup

ROOT = Path(__file__).resolve().parents[1]
REPO = "team/project"
PR = PullRequest(
    base="dev",
    head="feat/BEF-12-video-gate",
    head_repo=REPO,
    repo=REPO,
    title="BEF-12 영상 규격 게이트 추가",
    body="Fixes BEF-12\nCloses #34\n",
)


def fake(number: int) -> Found:
    return {34: "issue", 35: "issue", 70: "pull_request", 80: "moved"}.get(number, "missing")  # type: ignore[return-value]


def never(number: int) -> Found:
    raise AssertionError("조회하면 안 된다")


def body(text: str) -> list[str]:
    return check(replace(PR, body=text), fake).errors


@pytest.mark.parametrize(
    "text",
    [
        "Fixes BEF-12\nCloses #34",
        "Refs BEF-12\nRefs #34",
        "Refs BEF-12\r\nRefs #34\r\n",
        "- Refs BEF-12\n- Refs #34  ",
        "Fixes BEF-12\nCloses #34\n\nRefs BEF-13\nRefs #35",
        "Refs BEF-12\nRefs BEF-13\nRefs #34\nRefs #35",
        "<!-- Fixes BEF-번호, Closes #번호 로 바꾼다 -->\nRefs BEF-12\nRefs #34",
        "Refs BEF-12\nRefs #34\n`Fixes #번호`처럼 쓰면 닫힙니다.\n```\n로그 #35\n```\n",
        "Refs BEF-12\nRefs #34\n버그 fix\n\n#70 참고, fixed https://example.com/2024/1",
        "Refs BEF-12\nRefs #34\n앞선 작업은 #70과 BEF-9입니다.",
    ],
)
def test_accepts_valid_links(text: str) -> None:
    assert body(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "연결 문구가 없습니다"),
        ("BEF-12, #34", "연결 문구가 없습니다"),
        ("Refs BEF-\nRefs #\n", "연결 문구가 없습니다"),
        ("Refs BEF-13\nRefs #35", "BEF-12 이(가)"),
        ("Fixes BEF-12\nRefs #34", "짝"),
        ("Refs BEF-12\nCloses #34", "짝"),
        ("Fixes BEF-12", "짝"),
        ("Closes #34", "짝"),
        ("Refs BEF-12\nRefs BEF-13\nRefs #34", "짝"),
        ("Fixes BEF-12\nRefs BEF-12\nCloses #34\nRefs #35", "BEF-12를 두 번"),
        ("Fixes BEF-12\nRefs BEF-13\nCloses #34\nRefs #34", "#34를 두 번"),
        ("Refs BEF-12, BEF-13\nRefs #34, #35", "1번째 줄"),
        ("Fixes #34\nCloses BEF-12", "1번째 줄"),
        ("fixes BEF-12\ncloses #34", "1번째 줄"),
        ("Refs BEF-12\nRefs #34 화면 부분", "2번째 줄"),
        ("Refs BEF-12\nRefs other/repo#34", "2번째 줄"),
        ("Refs BEF-12\nRefs https://github.com/other/repo/issues/34", "2번째 줄"),
        ("Refs BEF-12\nRefs #34\n이 PR은 fixes #35 입니다", "3번째 줄"),
        ("Refs BEF-12\nRefs #34\n화면은 completed BEF-13", "3번째 줄"),
        ("Refs BEF-12\nRefs #34\nResolves: other/repo#5", "3번째 줄"),
        ("Refs BEF-12\nRefs #34\n**Fixes** #35", "3번째 줄"),
        ("Refs BEF-12\nRefs #34\nFixes [#35](https://example.com)", "3번째 줄"),
        ("    Refs BEF-12\n    Refs #34", "1번째 줄"),
        ("<!--\nRefs BEF-12\nRefs #34\n-->", "2번째 줄"),
        ("```\nRefs BEF-12\nRefs #34\n```", "2번째 줄"),
        ("Fixes BEF-12\nCloses #999", "#999는 이 저장소에 없는"),
        ("Fixes BEF-12\nCloses #70", "#70은 이슈가 아니라 PR"),
        ("Fixes BEF-12\nCloses #80", "#80은 다른 저장소로 옮겨진"),
        ("Fixes BEF-12\nCloses #0", "2번째 줄"),
    ],
)
def test_rejects_wrong_links(text: str, expected: str) -> None:
    errors = body(text)
    assert any(expected in error for error in errors), errors


@pytest.mark.parametrize(
    "closing",
    [
        "Fixes https://linear.app/team/issue/BEF-13/title",
        "Fixes https://github.com/other/repo/issues/35",
        "Refs https://linear.app/team/issue/BEF-13/title",
        "Linear issue BEF-13",
        "Fixes BEF-NEW",
        "Fixes GH-35",
        "`fixes #35`",
        "\\`fixes #35\\`",
        "``` 설명 ``` fixes #35",
        "```\n<!--\n```\nfixes #35",
        "text <!-- a\n\nfixes #35\n-->",
        "Fixes <!-- x --> #35",
        "Fixes\u00a0#35",
        "Fixes&nbsp;#35",
        "fixes <b>#35</b>",
        "fixes <b>BEF&#45;13</b>",
        "fixes ~~#35~~",
        "Fixes\n#35",
        "implementing BEF-13",
    ],
)
def test_rejects_every_other_closing_form(closing: str) -> None:
    assert any("번째 줄" in e for e in body(f"Refs BEF-12\nRefs #34\n\n{closing}")), closing


LINKS = "Fixes BEF-12\nCloses #34"


@pytest.mark.parametrize(
    "text",
    [
        f"````\n```\n{LINKS}\n````",
        f"```\n~~~\n{LINKS}\n```",
        f"~~~\n```\n{LINKS}\n~~~",
        f"```\n``` python\n{LINKS}\n```",
        f"```\n    ```\n{LINKS}\n```",
        f"    ```\n\n```\n{LINKS}\n```",
        f"- ```\n  예시\n  ```\n\n```\n{LINKS}\n```",
        f"```\n{LINKS}",
        f"<!--\n```\n-->\n```\n{LINKS}\n```",
        f"`<!--`\n```\n-->\n{LINKS}\n```",
        f"설명 <!-- 숨김\n{LINKS}\n-->",
        f"- <!--\n{LINKS}\n-->",
        f"<pre>\n{LINKS}\n</pre>",
        f"<PRE class='a'>\n\n{LINKS}\n\n</PRE>",
        f"<pre><code>\n{LINKS}\n</code></pre>",
        f"<code>\n{LINKS}\n</code>",
        f"설명 <code>\n{LINKS}\n</code>",
        f"<pre>\n```\n</pre>\n```\n{LINKS}\n```",
        f"`<pre>`\n```\n</pre>\n{LINKS}\n```",
        f"<pre>\n{LINKS}",
    ],
)
def test_rejects_links_that_are_only_an_example(text: str) -> None:
    assert any("번째 줄" in error for error in body(text)), text


@pytest.mark.parametrize(
    "before",
    [
        "````\n```\n````",
        "```\n~~~\n```",
        "```\n<!--\n```",
        "<!--\n```\n-->",
        "<!-- 안내 -->",
        "```uv run pytest```",
        "- ```\n  예시\n  ```",
        "10. ```\n    예시\n    ```",
        "~~~ `설명`\n예시\n~~~~",
        "<pre>\n예시\n</pre>",
        "<pre><code>예시</code></pre>",
        "설명 <code>예시</code> 끝",
        "<pre>\n```\n</pre>",
        "```\n<pre>\n<code>\n```",
        "<details>\n<summary>기록</summary>\n\n내용\n\n</details>",
    ],
)
def test_accepts_links_after_a_finished_example(before: str) -> None:
    assert body(f"{before}\n\n{LINKS}") == []


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("BEF-12 게이트 fixes #35", "제목에"),
        ("BEF-12 게이트 Closes BEF-13", "제목에"),
        ("BEF-12 BEF-13 게이트", "BEF-13"),
    ],
)
def test_title_cannot_close_or_add_another_issue(title: str, expected: str) -> None:
    assert any(expected in error for error in check(replace(PR, title=title), fake).errors)


def test_title_may_name_another_linked_issue() -> None:
    text = "Refs BEF-12\nRefs #34\nRefs BEF-13\nRefs #35"
    assert check(replace(PR, title="BEF-12 BEF-13 게이트", body=text), fake).errors == []


def test_branch_description_cannot_add_another_issue() -> None:
    errors = check(replace(PR, head="feat/BEF-12-and-bef-13"), fake).errors
    assert any("BEF-13" in error for error in errors)


def test_branch_and_title_must_name_the_same_issue() -> None:
    errors = check(replace(PR, head="feat/BEF-13-video-gate"), fake).errors
    assert any("브랜치는 BEF-13, 제목은 BEF-12" in error for error in errors)


@pytest.mark.parametrize(
    "head", ["BEF-12-video", "feat/BEF-12", "feat/BEF-12-Video", "feature/BEF-12-a"]
)
def test_keeps_branch_rule(head: str) -> None:
    assert any("브랜치명은" in error for error in check(replace(PR, head=head), fake).errors)


@pytest.mark.parametrize("title", ["영상 게이트", "BEF-12", "[BEF-12] 영상", "feat: BEF-12 영상"])
def test_keeps_title_rule(title: str) -> None:
    assert any("PR 제목은" in error for error in check(replace(PR, title=title), fake).errors)


@pytest.mark.parametrize("base", ["dev", "main"])
def test_exp_branch_is_rejected(base: str) -> None:
    errors = check(replace(PR, base=base, head="exp/BEF-12-try"), never).errors
    assert len(errors) == 1 and "exp/" in errors[0]


def test_promotion_from_dev_to_main_skips_issue_rules() -> None:
    assert check(replace(PR, base="main", head="dev", title="배포", body=""), never).errors == []


@pytest.mark.parametrize(("head", "head_repo"), [("feat/BEF-12-a", REPO), ("dev", "fork/project")])
def test_main_accepts_only_this_repos_dev(head: str, head_repo: str) -> None:
    errors = check(replace(PR, base="main", head=head, head_repo=head_repo), never).errors
    assert len(errors) == 1 and "main" in errors[0]


def test_user_text_is_never_echoed() -> None:
    evil = "::set-output name=x::y $(touch pwned) `id`"
    pr = replace(PR, title=evil, head=evil, body=f"Refs BEF-1, {evil}\nfixes #1 {evil}")
    printed = "\n".join(check(pr, fake).errors)
    assert printed and "::" not in printed and "pwned" not in printed


def test_too_many_links_are_rejected_without_lookup() -> None:
    lines = [f"Refs BEF-{n}\nRefs #{n}" for n in range(1, 40)]
    assert any("20개" in e for e in check(replace(PR, body="\n".join(lines)), never).errors)


# --- GitHub 조회와 실행 ---


class Server:
    def __init__(self) -> None:
        self.replies: dict[str, list[tuple[int, object]]] = {}
        self.seen: list[tuple[str, str | None]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.seen.append((self.path, self.headers.get("Authorization")))
                queue = outer.replies.get(self.path, [(404, {})])
                status, data = queue.pop(0) if len(queue) > 1 else queue[0]
                self.send_response(status)
                if status == 301:
                    self.send_header("Location", "/moved")
                self.end_headers()
                self.wfile.write(data if isinstance(data, bytes) else json.dumps(data).encode())

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.http = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"

    def reply(self, number: int, *answers: tuple[int, object]) -> None:
        self.replies[f"/repos/{REPO}/issues/{number}"] = list(answers)


@pytest.fixture
def server() -> Iterator[Server]:
    fake_server = Server()
    thread = threading.Thread(target=fake_server.http.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    yield fake_server
    fake_server.http.shutdown()
    thread.join()
    fake_server.http.server_close()


def test_lookup_reads_each_kind(server: Server) -> None:
    server.reply(1, (200, {"number": 1}))
    server.reply(2, (200, {"number": 2, "pull_request": {"url": "x"}}))
    server.reply(4, (410, {}))
    server.reply(5, (301, {}))
    lookup = github_lookup(server.url, REPO, "fake-token", wait=lambda _: None)
    assert [lookup(n) for n in (1, 2, 3, 4, 5)] == [
        "issue",
        "pull_request",
        "missing",
        "missing",
        "moved",
    ]
    assert ("/moved", "Bearer fake-token") not in server.seen


@pytest.mark.parametrize("status", [401, 403, 429])
def test_permission_and_rate_limit_are_not_missing_issues(server: Server, status: int) -> None:
    server.reply(1, (status, {}))
    with pytest.raises(LookupFailed):
        github_lookup(server.url, REPO, "fake-token", wait=lambda _: None)(1)
    assert len(server.seen) == 1


def test_temporary_failure_is_retried(server: Server) -> None:
    server.reply(1, (502, {}), (200, {"number": 1}))
    assert github_lookup(server.url, REPO, "t", wait=lambda _: None)(1) == "issue"


@pytest.mark.parametrize("answer", [(500, {}), (200, b"<html>"), (200, []), (200, {"number": 9})])
def test_outage_and_broken_reply_fail(server: Server, answer: tuple[int, object]) -> None:
    server.reply(1, answer)
    with pytest.raises(LookupFailed):
        github_lookup(server.url, REPO, "t", wait=lambda _: None)(1)


@pytest.mark.parametrize(
    "reply", [b"", b"broken\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{"]
)
def test_broken_connection_is_a_lookup_failure(reply: bytes) -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def answer() -> None:
            for _ in range(3):
                connection, _address = listener.accept()
                with connection:
                    connection.recv(4096)
                    connection.sendall(reply)

        thread = threading.Thread(target=answer)
        thread.start()
        api = f"http://127.0.0.1:{listener.getsockname()[1]}"
        with pytest.raises(LookupFailed):
            github_lookup(api, REPO, "t", wait=lambda _: None)(1)
        thread.join()


def test_unreachable_server_is_a_lookup_failure() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    with pytest.raises(LookupFailed):
        github_lookup(f"http://127.0.0.1:{port}", REPO, "t", wait=lambda _: None)(1)


def run(tmp_path: Path, api: str, **changes: object) -> subprocess.CompletedProcess[str]:
    pull: dict[str, object] = {
        "title": PR.title,
        "body": PR.body,
        "base": {"ref": "dev"},
        "head": {"ref": PR.head, "repo": {"full_name": REPO}},
    }
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": pull | changes}), encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {}),
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_API_URL": api,
        "GITHUB_TOKEN": "fake-token",
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-X", "utf8", str(ROOT / "scripts/check_pr.py")],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )


def test_command_reports_each_outcome(server: Server, tmp_path: Path) -> None:
    server.reply(34, (200, {"number": 34}))
    server.reply(35, (403, {}))
    passed = run(tmp_path, server.url)
    broken_rule = run(tmp_path, server.url, body=None)
    outage = run(tmp_path, server.url, body="Fixes BEF-12\nCloses #35")
    assert (passed.returncode, broken_rule.returncode, outage.returncode) == (0, 1, 2)
    assert "규칙 위반" in broken_rule.stdout and "조회 실패" not in broken_rule.stdout
    assert "조회 실패" in outage.stdout and "규칙 위반" not in outage.stdout
    both = run(tmp_path, server.url, body="Fixes BEF-13\nCloses #35")
    assert both.returncode == 2 and "규칙 위반" in both.stdout and "조회 실패" in both.stdout
    assert "fake-token" not in passed.stdout + outage.stdout + outage.stderr


def test_command_does_not_execute_the_body(server: Server, tmp_path: Path) -> None:
    server.reply(34, (200, {"number": 34}))
    text = f"{PR.body}\n$(touch pwned); `touch pwned`\n{'한' * 65_000}"
    assert run(tmp_path, server.url, body=text).returncode == 0
    assert not (tmp_path / "pwned").exists()


@pytest.mark.parametrize(
    "piece",
    [
        "`",
        "<!--",
        "<",
        "&",
        "fix ",
        "fix-",
        "fix\n",
        "fix a/",
        "fix https://github.com/",
        "fix#",
        "- ",
    ],
)
@pytest.mark.parametrize("start", ["", "fix", "fix *", "refs "])
def test_longest_body_is_checked_quickly(start: str, piece: str) -> None:
    text = PR.body + start + piece * (65_000 // len(piece))
    began = time.perf_counter()
    body(text)
    body(PR.body + start + " " * 65_000 + "*" * 5_000)
    assert time.perf_counter() - began < 5


def test_deleted_fork_is_handled(server: Server, tmp_path: Path) -> None:
    server.reply(34, (200, {"number": 34}))
    assert run(tmp_path, server.url, head={"ref": PR.head, "repo": None}).returncode == 0


def test_only_dependabot_on_own_dev_branch(server: Server, tmp_path: Path) -> None:
    head = {"ref": "dependabot/uv/weekly", "repo": {"full_name": REPO}}
    bot = {"login": "dependabot[bot]", "type": "Bot"}
    data = {"head": head, "user": bot, "title": "Bump dependencies", "body": ""}
    assert run(tmp_path, server.url, **data).returncode == 0
    for change in (
        {"user": {"login": "human", "type": "User"}},
        {"user": bot | {"type": "User"}},
        {"base": {"ref": "main"}},
        {"head": head | {"repo": {"full_name": "other/fork"}}},
        {"head": head | {"ref": "fix/change"}},
    ):
        assert run(tmp_path, server.url, **(data | change)).returncode == 1
