---
name: revisar
description: Hace una revisión de código (code review) buscando bugs, problemas de seguridad y mejoras concretas. Usala cuando el usuario pida revisar, auditar o encontrar errores en código.
---

# Revisión de código

Qué revisar: $ARGUMENTS
(Si está vacío: los cambios sin commitear según `git diff`; si no es un repositorio git, los archivos
principales del proyecto.)

1. Leé completo el código relevante antes de opinar. Seguí las llamadas a otros archivos con
   `grep_search` cuando haga falta entender el contexto.
2. Buscá problemas en este orden de prioridad:
   1. **Bugs**: lógica incorrecta, casos borde, valores nulos, errores de índice, condiciones de carrera.
   2. **Seguridad**: inyección (SQL, comandos), secretos en el código, validación de entrada, permisos.
   3. **Manejo de errores**: excepciones tragadas, recursos sin cerrar, mensajes poco claros.
   4. **Rendimiento**: trabajo repetido, consultas dentro de bucles, estructuras de datos inadecuadas.
   5. **Legibilidad**: nombres confusos, funciones demasiado largas, código muerto.
3. Si el proyecto tiene tests o linter, corrélos con `run_command` y sumá lo que falle.
4. Reportá una lista priorizada. Para cada punto: `archivo:línea`, el problema, por qué importa y cómo
   arreglarlo (con un fragmento de código si ayuda).

No modifiques archivos: solo reportá. Si el usuario después pide arreglos, hacelos con `edit_file`.
