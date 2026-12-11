# Cobalt · `cobalt`

```
 ██████╗ ██████╗ ██████╗  █████╗ ██╗     ████████╗
██╔════╝██╔═══██╗██╔══██╗██╔══██╗██║     ╚══██╔══╝
██║     ██║   ██║██████╔╝███████║██║        ██║
██║     ██║   ██║██╔══██╗██╔══██║██║        ██║
╚██████╗╚██████╔╝██████╔╝██║  ██║███████╗   ██║
 ╚═════╝ ╚═════╝ ╚═════╝ ╚═╝  ╚═╝╚══════╝   ╚═╝
```

Agente de programación autónomo para la terminal, estilo Claude Code, escrito en Python.
Lee tu proyecto, edita archivos mostrando un diff en colores, corre comandos y verifica lo que hace,
todo con tu confirmación `[s/n/auto]`.

Funciona con **Ollama** (modelos locales, API nativa en `http://localhost:11434`) y con cualquier API
**compatible con OpenAI**: OpenAI, Groq, Google Gemini, OpenRouter, DeepSeek o un endpoint propio.
Se extiende con **servidores MCP** (stdio, Streamable HTTP y SSE) y con **skills** (`SKILL.md`), y tiene
**memoria**: recuerda datos entre sesiones y podés retomar conversaciones.

## Instalar con un solo link

Es el mismo link en todos los sistemas. Necesita Python 3.9 o superior; en Windows, si no lo tenés, ofrece instalarlo con winget.

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | iex
```

```sh
# macOS / Linux / WSL
curl -fsSL https://raw.githubusercontent.com/juanipro1979/cobalt-code/main/install | sh
```

Abrí una terminal nueva y escribí `cobalt` en cualquier carpeta.

Con Node también podés usar `npx cobalt-code`, o `npm i -g cobalt-code` para tener el comando `cobalt`.
Ojo: `npx cobalt` corre otro paquete de npm que no es este.

El instalador:

- crea un entorno virtual aislado en `~/.cobalt/venv`;
- deja el comando `cobalt` en tu PATH;
- crea la configuración global: `~/.cobalt/.env`, `~/.cobalt/mcp.json` y `~/.cobalt/skills/` con dos skills de ejemplo.

### Instalar desde el código

```bash
git clone https://github.com/juanipro1979/cobalt-code
cd cobalt-code
```

| | Windows (PowerShell) | Linux / macOS / WSL |
| --- | --- | --- |
| Instalar | `powershell -ExecutionPolicy Bypass -File .\install.ps1` (o doble clic en `install.bat`) | `sh install.sh` |
| Instalación editable (para modificar Cobalt) | `.\install.ps1 -Dev` | `sh install.sh --dev` |
| Desinstalar | `.\install.ps1 -Uninstall` | `sh install.sh --uninstall` |

Alternativa manual: `pipx install .` o `pip install .`

## Configuración

Editá `~/.cobalt/.env` (global) o un `.env` en la carpeta del proyecto, que tiene prioridad.
Todas las opciones están explicadas en [`env.example`](cobalt_code/resources/env.example), que se copia a `~/.cobalt/.env` la primera vez.

```ini
COBALT_PROVIDER=                  # vacío = autodetectar · ollama | openai | groq | gemini | openrouter | deepseek | custom
COBALT_MODEL=                     # vacío = recomendado / autodetectado
OLLAMA_HOST=http://localhost:11434
GROQ_API_KEY=gsk_...
GEMINI_API_KEY=...
```

Si `COBALT_PROVIDER` está vacío, Cobalt usa Ollama si está corriendo y, si no, el primer proveedor que tenga API key.
Las keys gratis más rápidas de conseguir son las de [Google AI Studio](https://aistudio.google.com/apikey) y [Groq](https://console.groq.com/keys).

### Modelos recomendados para Ollama

El agente necesita modelos con **tool calling**:

```bash
ollama pull qwen2.5-coder:7b     # buen equilibrio (8 GB de RAM/VRAM)
ollama pull qwen2.5-coder:14b    # más preciso
ollama pull qwen3:8b             # alternativa
ollama pull llama3.1:8b
```

Si no definís modelo, Cobalt elige automáticamente uno instalado (prioriza los `qwen2.5-coder`).

## Uso

```bash
cobalt                                   # modo interactivo en la carpeta actual
cobalt "agregá tests a utils.py"         # arranca con un mensaje
cobalt -p "explicame este proyecto"      # responde y sale (no interactivo)
cobalt -c                                # retoma la última conversación de esta carpeta
cobalt --resume                          # elegir una conversación guardada
cobalt --provider groq -m llama-3.3-70b-versatile
cobalt -y                                # aprueba todo automáticamente (cuidado)
cobalt -C ruta/al/proyecto
```

### Comandos dentro de la sesión

| Comando | Qué hace |
| --- | --- |
| `/help` | Ayuda |
| `/model [nombre]` | Ver o cambiar el modelo (autocompleta con Tab) |
| `/models [filtro]` | Listar modelos disponibles del proveedor |
| `/provider [nombre] [modelo]` | Cambiar de proveedor sin perder la conversación |
| `/memory` | Ver la memoria; `/memory add <texto>`, `/memory global <texto>`, `/memory forget P1` |
| `/resume [n\|id]` | Listar o retomar conversaciones guardadas |
| `/skills [reload]` | Listar (o recargar) las skills instaladas |
| `/<skill> [argumentos]` | Invocar una skill, por ejemplo `/commit` o `/revisar src/api.py` |
| `/mcp [tools \| reload]` | Estado de los servidores MCP, sus herramientas, o reconectar |
| `/auto` | Activar/desactivar la aprobación automática |
| `/undo` | Deshacer el último cambio que hizo Cobalt en un archivo |
| `/clear` | Empezar una conversación nueva |
| `/config` | Ver configuración, endpoint y archivos cargados |
| `/exit` | Salir |
| `#texto` | Guardar `texto` en la memoria del proyecto |
| `!comando` | Correr un comando en tu terminal; la salida se le pasa al modelo |

Teclas: `Alt+Enter` nueva línea · `↑/↓` historial · `Tab` autocompletar · `Ctrl+C` cancelar · `Ctrl+D` salir.

### Confirmaciones

Antes de editar, crear un archivo o correr un comando, Cobalt muestra el diff (o el comando) y pregunta:

```
¿Aplicar este cambio? [s/n/auto] ›
```

- `s`: aplica esta acción.
- `n`: la rechaza; podés decirle qué hacer en su lugar.
- `auto`: aprueba esta y todas las siguientes de la sesión (`/auto` lo desactiva).

Las acciones sobre rutas fuera de la carpeta del proyecto siempre piden confirmación, incluso en modo auto.

## Memoria

- **Recuerdos**: el modelo guarda datos duraderos con `remember` (te pide confirmación) y los borra con
  `forget`. Vos podés escribir `#texto` para guardar algo del proyecto, o usar `/memory`,
  `/memory global <texto>` y `/memory forget P1`.
- Se guardan en `~/.cobalt/memory/` como Markdown que podés editar a mano: `global.md` para todos tus
  proyectos y un archivo por proyecto en `projects/`. Entran en el contexto del modelo al empezar.
- **Conversaciones**: cada conversación se guarda sola en `~/.cobalt/sessions/`. `cobalt -c` retoma la
  última de la carpeta; `cobalt --resume` o `/resume` muestran la lista. `COBALT_SESSIONS=0` desactiva el guardado.

## Herramientas del agente

| Herramienta | Descripción |
| --- | --- |
| `list_dir` | Árbol de carpetas ignorando `.git`, `node_modules`, `__pycache__` y entornos virtuales |
| `read_file` | Lee archivos por rango de líneas, con números de línea |
| `edit_file` | Busca y reemplaza un bloque exacto, muestra el diff en colores y pide confirmación |
| `write_file` | Crea archivos nuevos (o reemplaza uno entero con `overwrite`) |
| `run_command` | Ejecuta comandos en PowerShell (Windows) o bash (Linux/macOS), con salida en vivo y timeout |
| `grep_search` | Busca texto o regex en todo el proyecto, con filtro por glob |
| `use_skill` | Carga las instrucciones completas de una skill cuando la tarea coincide |
| `remember` / `forget` | Guarda o borra un recuerdo (pide confirmación) |
| `mcp__<servidor>__<tool>` | Cada herramienta de tus servidores MCP conectados |

## Servidores MCP

Cobalt es un cliente [MCP](https://modelcontextprotocol.io): conecta servidores externos y le da sus
herramientas al modelo. Usa el mismo formato `mcpServers` que Claude Desktop y Claude Code, así que podés
copiar configuraciones tal cual.

| Archivo | Alcance |
| --- | --- |
| `~/.cobalt/mcp.json` | Global (todos tus proyectos) |
| `.mcp.json` o `.cobalt/mcp.json` en el proyecto | Solo ese proyecto (Cobalt te pide confianza la primera vez y cada vez que el archivo cambia) |

```json
{
  "mcpServers": {
    "filesystem": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "."] },
    "fetch":      { "command": "uvx", "args": ["mcp-server-fetch"], "autoApprove": ["fetch"] },
    "github": {
      "type": "http",
      "url": "https://api.githubcopilot.com/mcp/",
      "headers": { "Authorization": "Bearer ${GITHUB_TOKEN}" }
    }
  }
}
```

| Campo | Para qué |
| --- | --- |
| `command`, `args`, `env`, `cwd` | Servidor local por stdio (Cobalt lo inicia y lo cierra) |
| `type: "http"` + `url` + `headers` | Servidor remoto Streamable HTTP |
| `type: "sse"` + `url` + `headers` | Servidor remoto con el transporte SSE clásico |
| `autoApprove` | `true` o lista de herramientas que no piden confirmación |
| `timeout` / `startupTimeout` | Segundos máximos por llamada / para conectar (120 / 60) |
| `disabled: true` | Lo deja configurado pero apagado |

`${VARIABLE}` se reemplaza por variables de entorno (incluidas las de tu `.env`). Los servidores se conectan
en segundo plano al arrancar; los registros de los servidores locales quedan en `~/.cobalt/logs/`.
Cada llamada a una herramienta MCP muestra sus argumentos y pide `[s/n/auto]`, salvo que esté en `autoApprove`.
`cobalt --no-mcp` arranca sin servidores. La autenticación OAuth no está soportada: usá headers con tokens.

## Skills

Una skill es una carpeta con un `SKILL.md`: instrucciones para un tipo de tarea, más archivos de apoyo
opcionales (scripts, plantillas, referencias). Mismo formato que las skills de Claude.

```markdown
---
name: commit
description: Escribe un buen mensaje de commit y commitea. Usala cuando el usuario pida commitear.
---

# Commit con un buen mensaje
1. Mirá `git diff --staged` ...
Indicaciones del usuario: $ARGUMENTS
```

- **Automáticas**: el modelo ve solo el nombre y la descripción de cada skill; cuando la tarea coincide,
  llama a `use_skill` y recién ahí carga las instrucciones completas (no gasta contexto de más).
- **Manuales**: escribí `/<nombre> [argumentos]`, por ejemplo `/revisar src/api.py`. `$ARGUMENTS` se
  reemplaza por lo que escribas.
- **Dónde se buscan**: `~/.cobalt/skills/` (global), las carpetas de `COBALT_SKILLS_PATH` y
  `.cobalt/skills/` del proyecto (gana la del proyecto si se llaman igual). También vale un `.md` suelto.
- Para reutilizar tus skills de Claude Code: `COBALT_SKILLS_PATH=~/.claude/skills` en el `.env`.

Vienen dos de ejemplo: `commit` y `revisar` (en [`cobalt_code/resources/skills/`](cobalt_code/resources/skills/)).

## Instrucciones por proyecto

Si la carpeta tiene un `COBALT.md` (o `AGENTS.md` / `CLAUDE.md`), Cobalt lo lee al empezar y sigue esas
instrucciones (convenciones, cómo correr los tests, etc.).

## Estructura

```
install            # instalador de un solo link (sh y PowerShell a la vez)
install.sh         # instalador para Linux / macOS / WSL
install.ps1        # instalador para Windows (install.bat lo abre con doble clic)
package.json       # paquete de npm (npx cobalt-code)
bin/cobalt.js      # lanzador de npm: prepara un entorno de Python y corre Cobalt
cobalt_code/
├── cli.py         # comando cobalt: argumentos, prompt interactivo, /comandos
├── agent.py       # bucle modelo ↔ herramientas y system prompt
├── llm.py         # Ollama nativo + clientes compatibles con OpenAI (streaming y tool calls)
├── tools.py       # list_dir, read_file, edit_file, write_file, run_command, grep_search
├── mcp.py         # cliente MCP: stdio, Streamable HTTP y SSE
├── skills.py      # carga de skills (SKILL.md) y use_skill
├── memory.py      # memoria y conversaciones guardadas
├── firstrun.py    # crea ~/.cobalt la primera vez
├── ui.py          # tema azul, banner, markdown, diffs, spinner y confirmaciones
├── config.py      # .env, proveedores y ajustes
└── resources/     # env.example, mcp.example.json y skills de ejemplo (se copian a ~/.cobalt)
```
