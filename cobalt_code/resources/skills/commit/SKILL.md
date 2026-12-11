---
name: commit
description: Review the changes in the git repository, write a clear commit message (Conventional Commits) and make the commit. Use it when the user asks to commit, save the changes in git or write a commit message.
---

# Commit with a good message

Extra instructions from the user: $ARGUMENTS

1. Check the state with `git status --short` and the changes with `git diff --staged`.
   - If nothing is staged, review `git diff` and add only the files that belong
     with `git add <files>`. Never add `.env`, keys, tokens or generated files.
   - If this is not a git repository, tell the user and stop.
2. Write the message:
   - First line: `type(scope): summary` in the imperative mood and under 72 characters.
     Types: `feat`, `fix`, `docs`, `refactor`, `test`, `perf`, `style`, `chore`.
   - If the change is not obvious, a short body that explains **why** it was made.
   - Write it in the language the history already uses (`git log -5 --oneline`).
3. Commit with `git commit -m "<summary>"` (and `-m "<body>"` if there is a body).
4. Show the result with `git log -1 --stat` and summarize in one line what was committed.

Do not run `git push` unless the user explicitly asks for it.
