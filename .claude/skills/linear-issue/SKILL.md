---
name: linear-issue
description: Create or fix Linear issues for this repository (team key BEF) with type and area labels, plus project, milestone and assignee where they apply, then match the synced GitHub issue. Use when turning a plan into issues, or on requests such as "이슈 생성", "이슈 만들어줘", "Linear 이슈", "마일스톤 설정", "라벨 설정".
---

# Create BEF issues

Field rules live in `CONTRIBUTING.md` section "이슈". Read it first; this file only gives the procedure.

1. **Check the workspace.** List Linear teams. If no team has key `BEF`, stop: the connector is signed in to another workspace. Tell the user to reconnect it. Never create the issues in a different team.
2. **Load real values.** List the team's projects with their milestones, its labels and its members. Search existing issues to avoid duplicates. Use returned IDs; do not guess names.
3. **Draft before writing.** Show one table: title, type label, area label, project, milestone, assignee, blocked by. Leave project and milestone empty when no existing project fits. Mark any project, milestone or label that would have to be created as "new". Leave the assignee empty unless the user named the person. Get the user's approval once for the whole table.
4. **Create.** Create approved new projects, milestones and labels first, then each issue with its labels and any project, milestone and assignee in the same create call. Put acceptance criteria in the description and set blocking relations.
5. **Match GitHub.** Sync creates the GitHub issue; do not create a second one. Labels sync from Linear. Milestones do not, so when the issue has one, set the same-named one: `gh issue edit <n> --milestone "<name>"`. If no GitHub issue appears, report it instead of creating a duplicate.
6. **Verify.** Read back every Linear and GitHub issue. Report a table of BEF ID, GitHub number, labels, project, milestone and assignee, and name any empty field.
