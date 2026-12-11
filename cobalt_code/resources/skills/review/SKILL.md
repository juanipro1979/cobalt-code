---
name: review
description: Review code for bugs, security problems and concrete improvements. Use it when the user asks to review, audit or find errors in code.
---

# Code review

What to review: $ARGUMENTS
(If empty: the uncommitted changes from `git diff`; if this is not a git repository, the main
files of the project.)

1. Read the relevant code in full before giving an opinion. Follow calls into other files with
   `grep_search` when you need the context.
2. Look for problems in this order of priority:
   1. **Bugs**: wrong logic, edge cases, null values, index errors, race conditions.
   2. **Security**: injection (SQL, commands), secrets in the code, input validation, permissions.
   3. **Error handling**: swallowed exceptions, resources left open, unclear messages.
   4. **Performance**: repeated work, queries inside loops, unsuitable data structures.
   5. **Readability**: confusing names, functions that are too long, dead code.
3. If the project has tests or a linter, run them with `run_command` and add whatever fails.
4. Report a prioritized list. For each point: `file:line`, the problem, why it matters and how to
   fix it (with a code snippet when it helps).

Do not modify files: only report. If the user then asks for fixes, make them with `edit_file`.
