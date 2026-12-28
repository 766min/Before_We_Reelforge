"""GitHub의 이슈와 PR을 읽어 docs/wbs.html을 만든다. gh에 로그인한 상태로 실행한다.

uv run python scripts/make_wbs.py
"""

import json
import re
import subprocess
from collections.abc import Container, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPO = "766min/Before_We_Reelforge"
URL = f"https://github.com/{REPO}"

# GitHub 이슈 번호 → BEF 번호. GitHub에 없는 정보라 사람이 적는다. 빠지면 "미확인"으로 나온다
BEF = {
    **{8: 6, 11: 9, 12: 10, 13: 11, 14: 12, 15: 13, 16: 14, 17: 15, 18: 16, 19: 17, 20: 18},
    **{23: 19, 24: 20, 25: 21, 28: 23, 29: 24, 31: 25, 32: 26, 33: 27, 34: 28, 35: 29, 36: 30},
    **{37: 31, 38: 32, 39: 33, 40: 34, 41: 35, 42: 36, 43: 37, 44: 38, 45: 39, 46: 40, 47: 41},
    **{48: 42, 51: 43, 52: 44, 58: 45, 71: 46, 76: 47, 77: 48, 83: 49, 84: 50, 85: 51, 86: 52},
    **{95: 53, 98: 54, 99: 55, 100: 56, 101: 57, 102: 58, 103: 59, 104: 60, 105: 61, 106: 62},
    **{107: 63, 108: 64, 109: 65, 110: 66, 116: 67, 121: 68, 122: 69, 123: 70, 126: 71, 129: 72},
    **{136: 73, 151: 74, 180: 75, 182: 77, 183: 78, 190: 79, 181: 76, 223: 80, 227: 82},
}
ISSUE = {bef: number for number, bef in BEF.items()}

# 노드, 하는 일, 팀 WBS의 담당자, 이슈 번호, 코드. 팀 WBS와 그래프, PR을 보고 사람이 적는다
NODES_CHECKED = "2026-12-29, dev 9e1110f"
TEAM_WBS = "2026-12-28 09:38에 Slack에 올라온 팀 WBS"
LINKED = "코드 있음, 실제 그래프에 연결됨"
BUILT = "코드 있음, 실제 그래프에는 연결 전"
RULE = "분기 코드 있음, 실제 판정 함수는 연결 전"
WAIT = "멈춤·재개 코드 있음, 앞 단계가 연결 전"
NODES: tuple[tuple[str, str, str, tuple[int, ...], str], ...] = (
    (
        "A01",
        "실행 등록과 중복 확인",
        "미확인",
        (104, 43),
        LINKED + ". 자동 실행(APScheduler)은 #43",
    ),
    ("P01", "TIL 정제", "bsis09872-ux", (104,), LINKED),
    ("P02", "TIL 검수", "bsis09872-ux", (104,), LINKED),
    ("ADOPT", "TIL 채택", "미확인", (86,), LINKED),
    ("H00", "관리자의 TIL 확인", "미확인", (86,), LINKED + ". 답을 받는 API는 PR #220 검토 중"),
    ("P04", "화자별 콘티", "766min", (105,), BUILT),
    ("P05", "마스터 콘티", "766min", (105, 122), BUILT),
    (
        "E01",
        "콘티 독립 평가",
        "kssk3, bsis09872-ux",
        (15, 16),
        "평가 정책과 계약 코드만 있음. 평가 AI를 부르는 노드는 없고 이슈와 담당은 미정",
    ),
    ("E02", "평가 집계와 분기", "kssk3, bsis09872-ux", (18,), RULE),
    ("H01", "관리자의 콘티 선택", "미확인", (44, 46), WAIT),
    ("CHECK", "제작 인계 확인", "미확인", (18, 44), RULE),
    ("M01", "음성 합성", "미확인", (106,), BUILT),
    ("M02", "시각 자료와 자막 배치", "766min", (107,), BUILT),
    ("M03", "영상 렌더링", "766min", (107,), BUILT),
    ("H02", "사람의 영상 확인", "미확인", (47, 46), WAIT),
    ("S01", "승인한 영상을 Drive에 저장", "미정", (47,), "dev에 노드 없음. PR #221 검토 중"),
    ("S02", "Notion 발행 카드", "미정", (47,), "dev에 노드 없음. PR #221 검토 중"),
    ("B01", "Buffer 예약", "미정", (47,), BUILT),
    ("LATER", "게시 결과를 다시 확인할 때까지 대기", "미확인", (47,), WAIT),
    ("V01", "게시 확인", "미정", (47,), BUILT),
    ("F01", "게시 결과 기록", "미정", (47,), BUILT + ". 766min이 PR #171로 추가"),
    ("CONFIRM", "저장 결과를 사람이 확인", "미확인", (41,), WAIT),
    ("X01", "수동 복구", "미정", (108,), "복구 진단 함수만 있음. 노드 없음"),
    ("C01", "자원 정리", "미정", (108,), "영상 정리 함수만 있음. 노드 없음"),
)

# 담당을 팀에서 확인해야 하는 일. 이슈 번호가 있으면 GitHub 담당자가 없을 때만 나온다
OWNER_NOTES = {
    103: '팀 WBS에는 "업로드·영상·게시 이력 DB"가 766min으로 적혀 있음. 같은 일인지 확인 필요',
}
NODE_NOTES = (
    "E01: 평가 AI를 실제로 부르는 일은 이슈와 담당이 미정입니다. "
    "#15와 #16은 평가 정책과 계약만 다룹니다.",
    'F01: 팀 WBS에는 "미정"입니다. 766min은 본인 담당이라고 밝혔고, 팀 확인이 필요합니다.',
)

QUERY = """query($endCursor: String) { repository(owner: "766min", name: "Before_We_Reelforge") {
  issues(first: 100, after: $endCursor) { pageInfo { hasNextPage endCursor }
    nodes { number title state stateReason body assignees(first: 5) { nodes { login } } } } } }"""

STYLE = """
body { font: 15px/1.6 system-ui, "Malgun Gothic", sans-serif; color: #1f2430; max-width: 1200px;
  margin: 0 auto; padding: 24px; }
table { border-collapse: collapse; width: 100%; }
th, td { border-bottom: 1px solid #d9dde6; padding: 8px; text-align: left; vertical-align: top; }
th { background: #f3f5f9; position: sticky; top: 0; }
td:first-child { white-space: nowrap; font-weight: 600; }
a { color: #1f4fbf; }
a, th { white-space: nowrap; }
.none { background: #fff0d6; color: #7a4300; padding: 1px 6px; border-radius: 6px;
  white-space: nowrap; }
summary { cursor: pointer; }
body > details > summary { font-size: 1.3em; font-weight: 700; margin: 24px 0 8px; }
"""

Issue = Mapping[str, Any]


def prerequisites(body: str, known: Container[int]) -> list[tuple[list[int], str]]:
    """본문의 '선행 이슈'를 줄마다 이슈 번호와 조건 설명으로 나눈다."""
    found = re.search(r"선행 이슈\s*(.*?)(?=<br><br>|\n#|\Z)", body, re.S)
    if not found:
        return [([], "적혀 있지 않음")]
    text = re.sub(r"\(<?https?://[^)]*\)", "", found[1]).replace(f"{REPO}#", "#").strip()
    if not text or text.startswith("없음"):
        return [([], "없음")]
    rows: list[tuple[list[int], str]] = []
    for line in filter(None, (each.strip("*- ") for each in text.splitlines())):
        # 첫 문장 뒤는 설명이라, 거기 나온 번호는 선행 이슈가 아니다
        refs = re.findall(r"(BEF-|#)(\d+)", re.split(r"\.\s", line)[0])
        note = re.sub(r"^(?:\[?(?:BEF-|#)\d+\]?[\s,:·.]*)+", "", line)
        issues: list[int] = []
        lost: list[str] = []
        for kind, number in refs:
            issue = int(number) if kind == "#" else ISSUE.get(int(number), 0)
            if issue in known:
                issues += [issue] if issue not in issues else []
            elif kind == "BEF-":
                lost.append(f"BEF-{number} · GitHub 이슈 미확인")
            elif f"#{number}" not in note:
                lost.append(f"#{number} · 이슈가 아님")
        rows.append((issues, ". ".join(filter(None, [*lost, note]))))
    return rows


def references(pull: Issue) -> tuple[set[int], set[int]]:
    """PR 본문의 Refs, Closes, Fixes에 적힌 GitHub 번호와 BEF 번호."""
    word = "(?:refs|closes|fixes)"
    # 본문이 한 줄로 붙은 PR도 있다
    refs = re.compile(rf"^\W*{word}\b.*|\b{word} (?:#|BEF-)\d+", re.I | re.M)
    text = " ".join(refs.findall(pull["body"] or ""))
    return (
        {int(each) for each in re.findall(r"#(\d+)", text)},
        {int(each) for each in re.findall(r"BEF-(\d+)", text, re.I)},
    )


def linked(number: int, pulls: Iterable[Issue]) -> tuple[list[Issue], list[Issue]]:
    """이 이슈에 연결한 PR과, BEF 번호와 GitHub 번호가 어긋난 PR."""
    agreed: list[Issue] = []
    unsure: list[Issue] = []
    for pull in pulls:
        issues, befs = references(pull)
        by_issue, by_bef = number in issues, BEF.get(number) in befs
        if by_issue != by_bef and issues and befs and number in BEF:
            unsure.append(pull)
        elif by_issue or by_bef:
            agreed.append(pull)
    return agreed, unsure


def closed(issue: Issue) -> str:
    """닫힌 이유. 완료로 닫은 것만 완료로 본다."""
    reasons = {
        "COMPLETED": "완료",
        "NOT_PLANNED": "완료 아님 · 하지 않기로 함",
        "DUPLICATE": "완료 아님 · 중복",
    }
    return reasons.get(issue["stateReason"], "닫힘 · 이유 미확인")


def progress(issue: Issue, pulls: Iterable[Issue], unsure: Iterable[Issue]) -> str:
    if issue["state"] == "CLOSED":
        return closed(issue)
    states = {pull["state"] for pull in pulls}
    if "OPEN" in states:
        return "진행 중 · PR 검토 중"
    if "MERGED" in states:
        return "진행 중 · 일부 머지됨"
    return "미확인 · PR 번호 확인 필요" if unsure else "머지된 PR 없음"


def owner(issue: Issue) -> str:
    logins = [each["login"] for each in issue["assignees"]["nodes"]]
    return escape(", ".join(logins)) or '<span class="none">미정</span>'


def name(number: int) -> str:
    bef = f"BEF-{BEF[number]}" if number in BEF else "BEF 미확인"
    return f'<a href="{URL}/issues/{number}">{bef} · #{number}</a>'


def page(issues: Iterable[Issue], pulls: Iterable[Issue], made: str) -> str:
    known = {issue["number"]: issue for issue in issues}
    pulls = sorted(pulls, key=lambda pull: pull["number"])

    def before(issue: Issue) -> str:
        shown: list[str] = []
        for numbers, note in prerequisites(issue["body"] or "", known):
            partly = re.search("전체 완료(가 아니|와 구분)", note)
            wait = "이슈는 열림 · 필요한 일부가 끝났는지 미확인" if partly else "남음"
            for number in numbers:
                other = known[number]
                shown.append(
                    f"{name(number)} {wait if other['state'] == 'OPEN' else closed(other)}"
                )
            for number in numbers:
                note = note.removeprefix(known[number]["title"]).lstrip(". ")
            shown += [escape(note)] if note else []
        return "<br>".join(shown)

    def clash(pull: Issue) -> str:
        issues, befs = references(pull)
        return ", ".join([f"BEF-{n}" for n in sorted(befs)] + [f"#{n}" for n in sorted(issues)])

    def row(issue: Issue) -> str:
        mine, unsure = linked(issue["number"], pulls)
        marks = {"OPEN": "검토 중", "MERGED": "머지", "CLOSED": "닫음"}
        links = "<br>".join(
            f'<a href="{URL}/pull/{pull["number"]}">#{pull["number"]}</a> {marks[pull["state"]]}'
            f" · {escape(pull['author']['login'])}"
            + (f" · 번호 충돌({clash(pull)})" if pull in unsure else "")
            for pull in mine + unsure
        )
        if len(mine + unsure) > 3:
            links = f"<details><summary>{len(mine + unsure)}개</summary>{links}</details>"
        cells = (
            name(issue["number"]),
            escape(issue["title"]),
            owner(issue),
            before(issue),
            progress(issue, mine, unsure),
            links or "없음",
        )
        return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>\n"

    def table(rows: Iterable[Issue]) -> str:
        titles = ("BEF · GitHub", "작업", "담당자", "선행 작업", "진행 상태", "PR")
        head = "".join(f"<th>{title}</th>" for title in titles)
        return f"<table><tr>{head}</tr>{''.join(map(row, rows))}</table>"

    def node(key: str, work: str, team: str, numbers: tuple[int, ...], code: str) -> str:
        cells = (
            key,
            work,
            f'<span class="none">{team}</span>' if team.startswith("미") else team,
            "<br>".join(map(name, numbers)),
            "<br>".join(owner(known[n]) for n in numbers),
            code,
        )
        return "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>\n"

    order = sorted(
        known.values(), key=lambda issue: (BEF.get(issue["number"], 999), -issue["number"])
    )
    still = [issue for issue in order if issue["state"] == "OPEN"]
    done = [issue for issue in order if issue["state"] == "CLOSED"]
    free = [issue for issue in still if not issue["assignees"]["nodes"]]
    unowned = "".join(
        f"<li>{name(i['number'])} {escape(i['title'])}. {OWNER_NOTES.get(i['number'], '')}</li>"
        for i in free
    )
    finished = sum(closed(issue) == "완료" for issue in done)
    notes = "".join(f"<li>{note}</li>" for note in NODE_NOTES)
    nodes = "".join(node(*each) for each in NODES)
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>Before We Reelforge WBS</title>
<style>{STYLE}</style>
</head>
<body>
<h1>Before We Reelforge WBS</h1>
<p><b>{made}</b>에 GitHub에서 읽은 내용입니다. 자동으로 바뀌지 않습니다.
이슈 {len(order)}개 중 {len(still)}개가 남았고 {len(done)}개가 닫혔습니다(완료 {finished}개).</p>
<ul>
<li><b>담당자</b>는 GitHub 이슈의 담당자입니다.
노드 표에는 {TEAM_WBS}의 담당자를 따로 적었고, 둘이 다르면 그대로 두었습니다.</li>
<li><b>진행 상태</b>는 이슈가 닫혔는지와 연결된 PR로 정합니다.
Linear의 상태는 읽지 않아 다를 수 있습니다.
본문의 BEF 번호와 GitHub 번호가 서로 다른 작업을 가리키는 PR은
"번호 충돌"로 적고 진행 상태에 넣지 않습니다.</li>
<li><b>선행 작업</b>은 이슈 본문의 "선행 이슈"에 적힌 것입니다.</li>
<li>근거를 찾지 못한 번호와 담당은 "미확인", 정하지 않은 담당은 "미정"으로 둡니다.</li>
</ul>

<h2>담당을 확인할 작업</h2>
<ul>{unowned or "<li>이슈에는 없음</li>"}
{notes}</ul>

<h2>노드별 작업</h2>
<p>팀 WBS 담당자와 코드 칸은 사람이 확인해 적었습니다({NODES_CHECKED}).
실제 그래프는 <a href="{URL}/blob/dev/src/reelforge/pipeline.py">pipeline.py</a>,
순서는 <a href="{URL}/blob/dev/docs/architecture/graph-design.md">그래프 설계</a>에 있습니다.
"코드 있음"은 실제 서비스로 끝까지 확인했다는 뜻이 아닙니다.</p>
<table><tr><th>노드</th><th>하는 일</th><th>팀 WBS 담당자</th>
<th>이슈</th><th>GitHub 담당자</th><th>코드</th></tr>
{nodes}</table>

<h2>남은 작업 {len(still)}개</h2>
{table(still)}

<details><summary>닫힌 작업 {len(done)}개</summary>
{table(done)}
</details>
<p>BEF-2, 3, 4, 7, 8은 GitHub 이슈가 없어 표에 없습니다.
12월 25일 팀 WBS에 모두 완료로 적혀 있습니다.
BEF-5는 BEF-82(#227) 본문에 관련 이슈로만 적혀 있습니다.</p>

<h2>갱신하기</h2>
<ol>
<li>새 이슈가 생겼으면 <a href="{URL}/blob/dev/scripts/make_wbs.py">make_wbs.py</a>의
<code>BEF</code>에 번호를 추가하고, 노드나 담당이 바뀌었으면
<code>NODES</code>, <code>OWNER_NOTES</code>, <code>NODE_NOTES</code>를 고칩니다.</li>
<li>gh에 로그인한 컴퓨터에서 <code>uv run python scripts/make_wbs.py</code>를 실행합니다.</li>
<li>바뀐 <code>docs/wbs.html</code>을 PR로 올립니다.</li>
</ol>
<p>유지관리 담당과 갱신하는 때: <span class="none">미정</span>. 팀 회의에서 정해야 합니다.</p>
</body>
</html>
"""


def gh(*args: str) -> str:
    command = ["gh", *args]
    # 이 파일에 적은 gh 명령만 실행한다
    done = subprocess.run(command, check=True, stdout=subprocess.PIPE, encoding="utf-8")  # noqa: S603
    return done.stdout


def main() -> None:
    parts = json.loads(gh("api", "graphql", "--paginate", "--slurp", "-f", f"query={QUERY}"))
    issues = [each for part in parts for each in part["data"]["repository"]["issues"]["nodes"]]
    fields = "number,state,body,author"
    pulls = json.loads(
        gh("pr", "list", "-R", REPO, "--state", "all", "--limit", "1000", "--json", fields)
    )
    now = datetime.now(timezone(timedelta(hours=9)))
    path = ROOT / "docs" / "wbs.html"
    path.write_text(
        page(issues, pulls, f"{now:%Y-%m-%d %H:%M} KST"), encoding="utf-8", newline="\n"
    )
    print(f"만들었습니다: {path}")


if __name__ == "__main__":
    main()
