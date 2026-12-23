# MicroHarness

**Tu harness agéntico ligero y completamente transparente** para Windows, macOS y Linux (aplicación de escritorio nativa, servidor HTTP y CLI).

> Si ya ejecutas modelos localmente con [OmniLLm](https://github.com/cobraneeo/OmniLLm), OmniLLm ya integra MicroHarness de serie sin descargas adicionales, y desde esta versión independiente también puedes conectarte a OmniLLm con un clic o usar cualquier otro proveedor local o en la nube.
>
> 🌐 **Desarrollado por [CBRIAN](https://cbrian.es)** — Consultoría de IA, automatización y despliegue de agentes privados para empresas:
> - 🛠️ Página oficial de herramientas: [cbrian.es/#herramientas](https://cbrian.es/#herramientas)
> - 📝 Guía técnica en el blog: [MicroHarness: Agentes de IA ligeros, 100% transparentes y compatibles con MCP](https://blog.cbrian.es/microharness-harness-agentico-ligero-transparente-mcp.html)
> - 🖥️ Orquestador local recomendado: [OmniLLm](https://github.com/cobraneeo/OmniLLm) ([guía en el blog](https://blog.cbrian.es/omnillm-orquestador-multimotor-llm-local-open-source.html))

---

## Características principales

- **9 herramientas nativas esenciales:** `read`, `list_dir`, `glob`, `grep`, `write` (creación de carpetas), `edit` (reemplazo exacto con diff unificado), `bash`, `skill` y `browser`.
- **Seguridad integrada por defecto:** almacenamiento seguro de credenciales en keyring del sistema (`micro_harness/secrets.py`), aislamiento de entorno en servidores MCP `stdio`, confinamiento de lectura/escritura al workspace (incluidos symlinks), confianza explícita de instrucciones del proyecto (*Workspace Trust*; en modo estricto cubre también las comprobaciones de `ck-standards.yml` y el trabajo que deja otro agente en `.context-kernel/bridge-state.json`), filtro `LocalOnlyMiddleware` / SPA y verificación `SHA256SUMS` + firma Ed25519 obligatoria en el auto-updater.
- **Sistema de permisos en 3 modos:** `Estricto` (pide confirmación por acción), `Laxo` (lecturas automáticas, confirmación en cambios, comandos, acciones web y MCPs) y `Todo permitido` (autónomo), con tarjetas interactivas en la UI y soporte en CLI (`/mode`). Las órdenes que el agente deja en segundo plano terminan al parar el servicio (en la consola y en `--headless` que acaba bien, siguen). En modo estricto, los `forbidden_pattern` del perfil del repositorio se evalúan en otro proceso con un tope de 5 s: si uno tarda más, la escritura se rechaza y se nombra la regla.
- **Material NDA:** un turno sólo usa modelos privados si su carpeta, la del chat, una carpeta extra (`allowed_paths`) o un proyecto elegido es NDA. Desde el primer turno así, el chat queda marcado para siempre (`nda_history` en la cabecera de su JSONL): otra carpeta u otros proyectos después no lo devuelven a la nube; para eso, un chat nuevo. Si no se puede leer el registro de proyectos, el turno se trata como NDA pero la marca espera a saberlo. En esos chats cada `bash` y cada URL se pregunta siempre (salvo en `Todo permitido`) y su texto no se manda al motor normal de Context Kernel, sólo a uno confidencial con «Sesión confidencial». Una carpeta extra añadida durante un turno cuenta desde el siguiente.
- **Navegador nativo integrado vía CDP (`browser`):** automatización ligera sobre Edge/Chrome/Chromium instalado (sin dependencias extra) con indexado *Set-of-Marks* (`[1]`, `[2]`...), capturas limpias/anotadas y panel lateral interactivo en vivo (URL, pestañas, clicks directos y ventana visible). Cada chat tiene sus páginas y sus cookies: el panel actúa sobre el chat abierto. Sin acceso a la red privada, tampoco una ventana emergente llega a este equipo, se escriba como se escriba (`localhost.`, `0.0.0.0`, `[::1]`…); sí podría llegar a otro equipo de la red.
- **Skills transparentes autocreables (`skill`):** habilidades reutilizables en Markdown (`SKILL.md`) globales (`~/.micro_harness/skills/`) y por proyecto (`.microharness/skills/`), editables desde la pestaña **Skills** e inyectadas en el catálogo del system prompt.
- **Prompts internos 100% transparentes y editables:** `system.md`, `tool_guidelines.md` y `compaction.md` guardados en texto plano Markdown (`~/.micro_harness/prompts/`) con carga automática de `AGENTS.md` / `CLAUDE.md` y vista previa exacta del prompt que recibe el modelo.
- **Soporte MCP nativo:** servidores **MCP** por `stdio` y `http` JSON-RPC 2.0 editables en tarjeta o JSON directo (`mcp_servers.json`).
  Un servidor `stdio` se arranca una vez y se reutiliza en las llamadas siguientes (se para tras 10 minutos sin uso; `MICROHARNESS_MCP_IDLE_S`, `0` = un proceso por llamada) y la sesión MCP por `http` se abre una vez. Con `MICROHARNESS_CK_ENGINE_URL` (y `MICROHARNESS_CK_ENGINE_TOKEN`), que pone la Plataforma, el servidor de Context Kernel es ese motor (sólo una URL de loopback) en lugar del de `mcp_servers.json`, salvo en una sesión confidencial, que sigue con su motor local. El router de OmniLLm cuenta como modelo local verificado en `127.0.0.1:7870` y en los puertos de `MICROHARNESS_OMNILLM_ROUTER_PORTS` o de los ajustes. Un router de OmniLLm en otro equipo de la compañía (declarado en los ajustes, en una dirección privada) sirve para una sesión confidencial sólo si confirma que su clave `omk_…` es de un cliente NDA.
- **Servicio IA configurable (modelos cargados dinámicamente al conectar):**
  - **Locales:** **OmniLLm** (destacado con autodetección), **Ollama**, **llama.cpp**, **LM Studio**, **vLLM / SGLang**.
  - **Remotos / Cloud:** **GitHub Copilot / Models**, **Anthropic Claude** (API nativa `/v1/messages`), **Google Gemini**, **OpenAI**, **OpenRouter**, **OpenCode Go / Zen**, **DeepSeek**, **Groq**, **Mistral AI**, **xAI (Grok)**, **Together AI** y **Endpoint personalizado**.
- **Chat multimodal y sesiones JSONL:** renderizado Markdown con bloques copiables, adjuntar/pegar imágenes con fallback automático a texto si el modelo no soporta visión, streaming de pensamiento (`reasoning_content` / Anthropic `thinking_delta`), renombrado inline, compactación y botón de abortar.

---

## Instalación y ejecución desde código fuente

### Windows

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
cd frontend && npm install && npm run build && cd ..
.\MicroHarness.bat
```

### macOS y Linux

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements-macos.txt   # o requirements-linux.txt en Linux
(cd frontend && npm install && npm run build)
chmod +x MicroHarness.sh
./MicroHarness.sh
```

### Modo terminal (CLI) o servidor web

```bash
# CLI interactivo
python -m micro_harness --workspace /tu/proyecto --base-url http://127.0.0.1:8080/v1

# Servidor FastAPI + UI web en puerto 8787
python -m micro_harness --serve --port 8787

# Sin interfaz: un turno, sus eventos como líneas JSON y una línea final `summary` (código de salida 1 si hubo error)
python -m micro_harness --headless --json --workspace /tu/proyecto --base-url http://127.0.0.1:8080/v1 \
  --model <id> [--api-key-env VAR] [--mcp-config servidores.json] [--strict [--no-context-engine]] "<petición>"
```

El modo sin interfaz (`micro_harness/headless.py`, `--headless --help` para todas las opciones) es el que usa la
evaluación de agente de Context Kernel: no abre navegador ni pide permisos (`allow_all`), confía en el workspace y no
guarda nada en los ajustes del usuario (la configuración y los servidores MCP viven sólo en ese proceso).

---

## Generar instaladores nativos

- **Windows (`.exe` con PyInstaller + Inno Setup 6):**
  ```powershell
  .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging\MicroHarness.spec
  & "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" packaging\MicroHarness.iss
  ```
- **macOS (`.dmg`):** `bash packaging/macos/build_micro_harness_dmg.sh`
- **Linux (`.tar.gz`, `.deb`, `.AppImage`):** `bash packaging/linux/build_micro_harness_linux.sh`
- **Paquete runtime embebible (para OmniLLm):** `PYTHONPATH=. python packaging/build_runtime_bundle.py` (genera `release/MicroHarness-runtime-<version>.tar.gz`, verificado junto a `SHA256SUMS` en cada release de GitHub).

---

## Arquitectura y relación con OmniLLm (fuente única)

A partir de `v1.0.3` / `v1.0.4`, **`cobraneeo/MicroHarness` es la única fuente de código (*single source of truth*)** para todo el harness agéntico. Se ha eliminado la copia duplicada que existía dentro de [OmniLLm](https://github.com/cobraneeo/OmniLLm) y ambos repositorios comparten exactamente el mismo código sin duplicación.

### Cambios unificados desde ambos repositorios

Todos los desarrollos realizados previamente en paralelo han quedado consolidados aquí:

- **Desde el harness integrado en OmniLLm (`v1.0.2` / incidencias `#2`–`#7`):**
  - Almacenamiento de API keys en el keyring del SO (`micro_harness/secrets.py`), enmascarado en API REST y ausencia de secretos en claro en disco.
  - Aislamiento por defecto de variables de entorno en servidores MCP `stdio` (`inherit_env: false`).
  - Confinamiento de rutas de herramientas (`read`/`list_dir`/`glob`/`grep`/`write`/`edit`) al workspace y `allowed_paths`, validando symlinks.
  - *Workspace Trust* (confirmación antes de cargar `AGENTS.md`/`CLAUDE.md` de un repositorio).
  - Filtro `LocalOnlyMiddleware` + confinamiento de rutas estáticas SPA y verificación `SHA256SUMS` / Ed25519 en `micro_harness/updater.py`.
- **Desde este repositorio (PR `#4` y `v1.0.3`–`v1.0.4`):**
  - Navegador nativo por CDP (`micro_harness/browser.py`, `BrowserPanel.tsx`), sistema de *Skills* (`micro_harness/skills.py`), permisos en 3 modos (`micro_harness/permissions.py`: `strict`, `balanced`, `allow_all`), herramientas `list_dir`/`glob`/`grep`, renderizado Markdown y adjuntos multimodales.
  - Modo embebido `?embedded=1` en el frontend (`App.tsx`, `vite.config.ts` con `base: './'`, sincronización de estado por `postMessage`) y generador del paquete runtime (`packaging/build_runtime_bundle.py`).

### ¿Dónde va cada parte ahora?

| Componente / Cambio | Repositorio destino | Ruta / Detalle |
| --- | --- | --- |
| Motor agéntico, herramientas, navegador CDP, skills, permisos, MCP, secretos, `LocalOnlyMiddleware`, `UpdateManager` | **`cobraneeo/MicroHarness`** | `micro_harness/*.py` |
| Interfaz de escritorio y UI embebida del agente (`AgentPage`, `BrowserPanel`, `MarkdownView`) | **`cobraneeo/MicroHarness`** | `frontend/` (soporta modo standalone y `?embedded=1`) |
| Instaladores standalone de MicroHarness (`.exe`, `.dmg`, `.deb`, `.AppImage`) y paquete runtime | **`cobraneeo/MicroHarness`** | `packaging/` y `packaging/build_runtime_bundle.py` |
| Orquestador multimotor (Basalt, Strata, llama.cpp, vLLM, Ollama), Hugging Face Hub, telemetría GPU/RAM y conectores | **`cobraneeo/OmniLLm`** | `backend/` y `frontend/` de OmniLLm |
| Consumo de MicroHarness dentro de OmniLLm (sin duplicar código) | **`cobraneeo/OmniLLm`** | Submódulo `external/MicroHarness` + `backend/harness_loader.py` |

> **Dónde abrir Issues y PRs:** cualquier cambio, corrección o mejora del agente, herramientas, navegador CDP, skills, permisos, MCP o UI del chat debe hacerse en **`cobraneeo/MicroHarness`**. En **`cobraneeo/OmniLLm`** únicamente van cambios de motores de inferencia, telemetría, descargas Hub o la integración con el submódulo (`backend/harness_loader.py`).

### Actualizaciones automáticas dentro de OmniLLm

Cada release de **MicroHarness** publica en GitHub el archivo multiplataforma `MicroHarness-runtime-<version>.tar.gz` junto con `SHA256SUMS`. OmniLLm consulta automáticamente las releases de `cobraneeo/MicroHarness`, verifica su hash SHA-256 y su firma Ed25519 (sin `SHA256SUMS.sig` válida no instala nada) e instala la actualización como *overlay* en tiempo de ejecución sin necesidad de recompilar OmniLLm.

---

## Más información y soporte empresarial (CBRIAN)

- **Web oficial:** [cbrian.es](https://cbrian.es)
- **Sección de Herramientas Open Source:** [cbrian.es/#herramientas](https://cbrian.es/#herramientas)
- **Artículo técnico en el blog:** [MicroHarness en blog.cbrian.es](https://blog.cbrian.es/microharness-harness-agentico-ligero-transparente-mcp.html)
- **Implantación privada y agentes MCP a medida:** [cbrian.es/#contacto](https://cbrian.es/#contacto)

---

## Licencia

**MicroHarness** se distribuye bajo la licencia **Apache License 2.0**. Consulta los archivos [LICENSE](LICENSE) y [NOTICE](NOTICE) para más detalles.
