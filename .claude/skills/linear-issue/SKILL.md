---
name: linear-issue
description: Create or fix Linear issues for this repository (team key BEF) with type and area labels, plus project, milestone and assignee where they apply, then match the synced GitHub issue. Use when turning a plan into issues, or on requests such as "이슈 생성", "이슈 만들어줘", "Linear 이슈", "마일스톤 설정", "라벨 설정".
---

# Create BEF issues

Field rules live in `CONTRIBUTING.md` section "이슈". Read it first; this file only gives the procedure.

The only GitHub repository for these issues is `766min/Before_We_Reelforge`. Pass it explicitly in every `gh` command; never rely on the current directory.

1. **Check the workspace.** List Linear teams. If no team has key `BEF`, stop: the connector is signed in to another workspace. Tell the user to reconnect it. Never create the issues in a different team.
2. **Load real values.** List the team's projects with their milestones, its labels and its members. Search existing issues to avoid duplicates. Use returned IDs; do not guess names.
3. **Draft before writing.** Show one table: title, type label, area label, project, milestone, assignee, blocked by. Leave project and milestone empty when no existing project fits. Mark any project, milestone or label that would have to be created as "new". Compare milestone names with GitHub too (`gh api --paginate "repos/766min/Before_We_Reelforge/milestones?state=all"`), and mark one that exists only in Linear as "new on GitHub". Leave the assignee empty unless the user named the person. Get the user's approval once for the whole table.
4. **Create.** Create approved new projects, milestones and labels first, then each issue with its labels and any project, milestone and assignee in the same create call. Put acceptance criteria in the description and set blocking relations.
5. **Match GitHub.** Sync creates the GitHub issue and its labels; do not create a second issue. Milestones do not sync, so for each issue that has one:
   1. Read the Linear issue's synced GitHub link (`syncedWith`). Its URL must be `https://github.com/766min/Before_We_Reelforge/issues/<n>`, and `gh issue view <n> -R 766min/Before_We_Reelforge` must show the same title. If the link is missing, points elsewhere or the title differs, change nothing on GitHub for that issue and report it.
   2. Find the open GitHub milestone with exactly the same name. If there is none, create it only when the user approved it in step 3: `gh api repos/766min/Before_We_Reelforge/milestones -f title="<name>"`. If it was not approved, or only a closed one matches, leave the GitHub milestone empty and report it.
   3. Assign it: `gh issue edit <n> -R 766min/Before_We_Reelforge --milestone "<name>"`.
6. **Verify.** Read back every Linear issue and its synced GitHub issue. Report a table of BEF ID, GitHub number, labels, project, milestone and assignee, and name any empty field.
