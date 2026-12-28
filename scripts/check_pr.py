"""PR의 브랜치, 제목, 이슈 연결 문구가 CONTRIBUTING.md의 규칙에 맞는지 검사한다.

GitHub Actions 러너의 기본 python3로 바로 실행하므로 표준 라이브러리만 쓴다.
제목과 본문은 누구나 쓸 수 있는 값이라 출력하지 않고 줄 번호와 이슈 번호만 알린다.
종료 코드: 0 통과, 1 규칙 위반, 2 GitHub 조회 실패
"""

import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

Found = Literal["issue", "pull_request", "missing", "moved"]
Lookup = Callable[[int], Found]

MAX_LINKS = 20
BRANCH = re.compile(r"(?:feat|fix|chore|docs|ci|refactor|test)/BEF-([0-9]{1,9})-[a-z0-9][a-z0-9-]*")
TITLE = re.compile(r"BEF-([0-9]{1,9}) .+")
LINK = re.compile(r" {0,3}(?:[-*] )?(?:(Fixes|Refs) BEF-|(Closes|Refs) #)([1-9][0-9]{0,8})\s*")
ISSUE = re.compile(r"BEF-([0-9]{1,9})", re.IGNORECASE)

# GitHub와 Linear가 이슈를 닫는 말로 읽는 단어. 규칙에 없는 말로 닫히는 것도 막는다.
_CLOSING = (
    r"clos(?:e|es|ed|ing)|fix(?:es|ed|ing)?|resolv(?:e|es|ed|ing)"
    r"|complet(?:e|es|ed|ing)|implement(?:s|ed|ing)?|linear issue"
)
# 단어와 이슈 사이의 기호와 공백. 빈 줄은 넘지 않는다. *+ 는 되돌아가지 않아 긴 글에도 빠르다.
_GAP = r"(?:[^0-9A-Za-z가-힣#\n]|\n(?![ \t]*\n))*+"
_TARGET = (
    r"(?:BEF-(?:[0-9]|NEW)|GH-[0-9]|#[0-9]|[\w.-]{1,39}/[\w.-]{1,100}#[0-9]"
    r"|https?://(?:www\.)?(?:github\.com|linear\.app)/\S{1,150}?/(?:issues?|pull)/)"
)
CLOSING = re.compile(rf"(?<![A-Za-z0-9_])(?:{_CLOSING}){_GAP}{_TARGET}", re.IGNORECASE)
REFS_LINE = re.compile(rf"^[^\w\n]*+refs?{_GAP}{_TARGET}", re.IGNORECASE | re.MULTILINE)
# 코드 블록의 시작. 목록 안에서 시작할 수도 있다. 같은 줄에 백틱이 더 있으면 블록이 아니다.
_LIST = r" {0,3}(?:(?:[-*+]|[0-9]{1,9}[.)]) {1,4})*"
FENCE = re.compile(rf"{_LIST}(`{{3,}}(?=[^`]*$)|~{{3,}})")
# 줄 처음에 오면 닫는 표시가 나올 때까지 Markdown 문법이 적용되지 않는 HTML
RAW_HTML = re.compile(rf"{_LIST}<(?:!--|(?:pre|script|style|textarea)\b)", re.IGNORECASE)
RAW_HTML_END = re.compile(r"</(?:pre|script|style|textarea)>", re.IGNORECASE)
COMMENT_END = re.compile("-->")
CODE_TAG = re.compile(r"<(/?)(pre|code)\b", re.IGNORECASE)
TAG = re.compile(r"<[^<>]*>")


class LookupFailed(Exception):
    """이슈가 있는지 없는지 알 수 없다."""


@dataclass(frozen=True)
class Report:
    errors: list[str]
    lookup_error: str | None = None


@dataclass(frozen=True)
class PullRequest:
    base: str
    head: str
    head_repo: str
    repo: str
    title: str
    body: str


def check(pr: PullRequest, lookup: Lookup) -> Report:
    if pr.head.startswith("exp/"):
        return Report(["exp/ 브랜치는 개인 실험 기록용이라 main, dev 로 머지할 수 없습니다."])
    if pr.base == "main":
        if pr.head_repo != pr.repo or pr.head != "dev":
            return Report(["main 으로는 이 저장소의 dev 브랜치에서 온 PR만 허용합니다."])
        return Report([])

    errors = []
    branch, title = BRANCH.fullmatch(pr.head), TITLE.fullmatch(pr.title)
    if not branch:
        errors.append(
            "브랜치명은 type/BEF-번호-설명 형식이어야 합니다. (예: feat/BEF-2-collab-rules)"
        )
    if not title:
        errors.append("PR 제목은 'BEF-번호 제목' 형식이어야 합니다. (예: BEF-2 협업 규칙 추가)")
    if branch and title and int(branch[1]) != int(title[1]):
        errors.append(
            f"브랜치는 BEF-{int(branch[1])}, 제목은 BEF-{int(title[1])} 입니다. 번호를 맞춰 주세요."
        )
    if _phrase_lines(pr.title):
        errors.append("제목에 Fixes 같은 닫는 말과 이슈 번호를 함께 적지 않습니다.")

    issues, numbers, link_errors = _read_links(pr.body)
    errors += link_errors
    if issues or numbers:
        # Linear는 브랜치와 제목에 있는 번호도 이슈에 연결한다.
        named = {int(n) for n in ISSUE.findall(f"{pr.head} {pr.title}")}
        errors += [
            f"브랜치나 제목에 BEF-{n} 이(가) 있는데 본문의 연결 문구에는 없습니다."
            for n in sorted(named - set(issues))
        ]
    if len(numbers) > MAX_LINKS:
        errors.append(f"연결한 GitHub 이슈가 {MAX_LINKS}개를 넘습니다. PR을 나눠 주세요.")
        return Report(errors)
    try:
        for number in sorted(set(numbers)):
            found = lookup(number)
            if found == "missing":
                errors.append(f"#{number}는 이 저장소에 없는 이슈입니다.")
            elif found == "pull_request":
                errors.append(f"#{number}은 이슈가 아니라 PR 번호입니다. 이슈 번호를 적어 주세요.")
            elif found == "moved":
                errors.append(f"#{number}은 다른 저장소로 옮겨진 이슈입니다.")
    except LookupFailed as error:
        return Report(errors, str(error))
    return Report(errors)


def _phrase_lines(text: str) -> set[int]:
    """닫는 말이나 Refs 뒤에 이슈가 나오는 줄 번호. 원문과 태그를 지운 글을 모두 본다."""
    untagged = TAG.sub(lambda m: " " + "\n" * m[0].count("\n"), text)
    found = set()
    for version in (html.unescape(text), html.unescape(untagged)):
        for pattern in (CLOSING, REFS_LINE):
            line, position = 1, 0
            for match in pattern.finditer(version):
                line += version.count("\n", position, match.start())
                position = match.start()
                found.add(line)
    return found


def _example_lines(lines: list[str]) -> set[int]:
    """코드 예시나 주석 안이라 연결 문구로 동작하지 않을 수 있는 줄 번호."""
    found = set()
    fence, indent = "", 0
    # raw 안의 코드 기호는 글자일 뿐이다. 줄 중간의 <!-- 나 <code> 는 진짜 태그가 아닐 수도
    # 있어서(hidden), 코드 블록은 그대로 따라가면서 연결 문구만 막는다.
    raw: re.Pattern[str] | None = None
    hidden: set[str] = set()
    for number, line in enumerate(lines, start=1):
        if fence or raw or hidden:
            found.add(number)
        if not fence and not raw and (html_start := RAW_HTML.match(line)):
            raw = COMMENT_END if html_start[0].endswith("!--") else RAW_HTML_END
        if raw:
            if raw.search(line):
                raw = None
        elif fence:
            text = line.strip()
            closes = len(text) >= len(fence) and not text.strip(fence[0])
            if closes and len(line) - len(line.lstrip()) <= indent:
                fence = ""
        elif start := FENCE.match(line):
            fence, indent = start[1], max(3, start.start(1))
        if not fence and line.rfind("<!--") > line.rfind("-->"):
            hidden.add("<!--")
        elif "-->" in line:
            hidden.discard("<!--")
        for slash, tag in CODE_TAG.findall(line):
            if slash:
                hidden.discard(tag.lower())
            elif not fence:
                hidden.add(tag.lower())
    return found


def _read_links(body: str) -> tuple[list[int], list[int], list[str]]:
    """본문의 BEF 번호, GitHub 번호, 규칙에 어긋난 점을 돌려준다.

    코드 예시나 주석도 건너뛰지 않는다. 서비스마다 읽는 방식이 달라, 애매하면 거절한다.
    """
    body = body.replace("\r\n", "\n")
    linear: dict[str, list[int]] = {"Fixes": [], "Refs": []}
    github: dict[str, list[int]] = {"Closes": [], "Refs": []}
    links, wrong = set(), set()
    example = _example_lines(body.split("\n"))
    for line_number, line in enumerate(body.split("\n"), start=1):
        if link := LINK.fullmatch(line):
            links.add(line_number)
            if line_number in example:
                wrong.add(line_number)
            if link[1]:
                linear[link[1]].append(int(link[3]))
            else:
                github[link[2]].append(int(link[3]))

    wrong |= _phrase_lines(body) - links

    issues, numbers = linear["Fixes"] + linear["Refs"], github["Closes"] + github["Refs"]
    errors = []
    if wrong:
        lines = ", ".join(f"{n}번째 줄" for n in sorted(wrong)[:10])
        errors.append(
            f"본문 {lines}: 연결 문구는 한 줄에 하나씩 Fixes BEF-번호, Closes #번호, "
            "Refs BEF-번호, Refs #번호 중 하나로만 적습니다. 설명은 다른 줄에 적습니다. "
            "주석이나 코드 예시에도 닫는 말과 실제 번호를 함께 적지 않습니다."
        )
    if not issues and not numbers and not wrong:
        errors.append(
            "본문에 이슈 연결 문구가 없습니다. 일이 남았으면 Refs BEF-번호와 Refs #번호를, "
            "완료 기준을 모두 채웠으면 Fixes BEF-번호와 Closes #번호를 적어 주세요."
        )
    if len(linear["Fixes"]) != len(github["Closes"]) or len(linear["Refs"]) != len(github["Refs"]):
        errors.append(
            "Linear와 GitHub 문구의 짝이 맞지 않습니다. 이슈마다 Fixes BEF-번호와 Closes #번호, "
            "또는 Refs BEF-번호와 Refs #번호를 함께 적습니다."
        )
    for prefix, values in (("BEF-", issues), ("#", numbers)):
        for value, count in sorted(Counter(values).items()):
            if count > 1:
                errors.append(f"{prefix}{value}를 두 번 이상 연결했습니다. 한 번만 적어 주세요.")
    return issues, numbers, errors


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """옮겨진 이슈를 따라가지 않는다. 다른 주소로 토큰이 가지도 않는다."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def github_lookup(
    api: str, repo: str, token: str, wait: Callable[[float], None] = time.sleep
) -> Lookup:
    if not api.startswith(("https://", "http://127.0.0.1:")):
        raise LookupFailed("지원하지 않는 API 주소")
    opener = urllib.request.build_opener(_NoRedirect)

    def lookup(number: int) -> Found:
        request = urllib.request.Request(  # noqa: S310 - 위에서 허용한 API만 사용
            f"{api}/repos/{repo}/issues/{number}",
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"},
        )
        for delay in (1, 3, None):
            try:
                with opener.open(request, timeout=10) as response:
                    data = json.load(response)
                break
            except urllib.error.HTTPError as error:
                if error.code in (404, 410):
                    return "missing"
                if error.code in (301, 302, 307, 308):
                    return "moved"
                reason = f"GitHub 응답 {error.code}"
                if error.code < 500:
                    raise LookupFailed(reason) from None
            except ValueError:
                raise LookupFailed("GitHub 응답을 읽을 수 없음") from None
            except (OSError, http.client.HTTPException):
                reason = "GitHub에 연결할 수 없음"
            if delay is None:
                raise LookupFailed(reason)
            wait(delay)
        if not isinstance(data, dict) or data.get("number") != number:
            raise LookupFailed("GitHub 응답 형식이 다름")
        return "pull_request" if "pull_request" in data else "issue"

    return lookup


def main() -> int:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pull, repo = event["pull_request"], os.environ["GITHUB_REPOSITORY"]
    author = pull.get("user") or {}
    if (
        author.get("login") == "dependabot[bot]"
        and author.get("type") == "Bot"
        and pull["base"]["ref"] == "dev"
        and (pull["head"]["repo"] or {}).get("full_name") == repo
        and pull["head"]["ref"].startswith("dependabot/")
    ):
        print("Dependabot 버전 업데이트 PR입니다.")
        return 0
    pr = PullRequest(
        base=pull["base"]["ref"],
        head=pull["head"]["ref"],
        head_repo=(pull["head"]["repo"] or {}).get("full_name", ""),
        repo=repo,
        title=pull["title"],
        body=pull["body"] or "",
    )
    lookup = github_lookup(os.environ["GITHUB_API_URL"], repo, os.environ["GITHUB_TOKEN"])
    report = check(pr, lookup)
    for message in report.errors:
        print(f"::error title=PR 규칙 위반::{message}")
    if report.lookup_error:
        print(
            f"::error title=GitHub 조회 실패::이슈 번호를 확인하지 못했습니다. "
            f"({report.lookup_error}) 이 오류는 PR 내용 때문이 아닙니다. 잠시 뒤 다시 실행하고, "
            "401이나 403이 계속되면 워크플로의 권한을 확인해 주세요."
        )
        return 2
    if report.errors:
        return 1
    print("통과: 브랜치, 제목, 이슈 연결 문구가 규칙에 맞습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
