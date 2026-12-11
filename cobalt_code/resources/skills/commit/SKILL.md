---
name: commit
description: Revisa los cambios del repositorio git, escribe un mensaje de commit claro (Conventional Commits) y hace el commit. Usala cuando el usuario pida commitear, guardar los cambios en git o escribir un mensaje de commit.
---

# Commit con un buen mensaje

Indicaciones extra del usuario: $ARGUMENTS

1. Mirá el estado con `git status --short` y los cambios con `git diff --staged`.
   - Si no hay nada en staging, revisá `git diff` y agregá solo los archivos que correspondan
     con `git add <archivos>`. Nunca agregues `.env`, claves, tokens ni archivos generados.
   - Si no es un repositorio git, avisale al usuario y terminá.
2. Escribí el mensaje:
   - Primera línea: `tipo(alcance): resumen` en imperativo y en menos de 72 caracteres.
     Tipos: `feat`, `fix`, `docs`, `refactor`, `test`, `perf`, `style`, `chore`.
   - Si el cambio no es obvio, un cuerpo corto que explique **por qué** se hizo.
   - Escribilo en el idioma que ya usa el historial (`git log -5 --oneline`).
3. Hacé el commit con `git commit -m "<resumen>"` (y `-m "<cuerpo>"` si hay cuerpo).
4. Mostrá el resultado con `git log -1 --stat` y resumí en una línea qué quedó commiteado.

No hagas `git push` salvo que el usuario lo pida explícitamente.
