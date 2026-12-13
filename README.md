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

- **4 herramientas nativas esenciales:** `read`, `write` (creación de carpetas), `edit` (reemplazo exacto con diff unificado) y `bash`.
- **Prompts internos 100% transparentes y editables:** `system.md`, `tool_guidelines.md` y `compaction.md` guardados en texto plano Markdown (`~/.micro_harness/prompts/`) con carga automática de `AGENTS.md` / `CLAUDE.md` y vista previa exacta del prompt que recibe el modelo.
- **Soporte MCP nativo:** servidores **MCP** por `stdio` y `http` JSON-RPC 2.0 editables en tarjeta o JSON directo (`mcp_servers.json`).
- **Servicio IA configurable (modelos cargados dinámicamente al conectar):**
  - **Locales:** **OmniLLm** (destacado con autodetección), **Ollama**, **llama.cpp**, **LM Studio**, **vLLM / SGLang**.
  - **Remotos / Cloud:** **GitHub Copilot / Models**, **Anthropic Claude** (API nativa `/v1/messages`), **Google Gemini**, **OpenAI**, **OpenRouter**, **OpenCode Go / Zen**, **DeepSeek**, **Groq**, **Mistral AI**, **xAI (Grok)**, **Together AI** y **Endpoint personalizado**.
- **Sesiones JSONL y compactación:** historial persistente, streaming de pensamiento (`reasoning_content` / Anthropic `thinking_delta`), tool-calling y botón de abortar/compactar.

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
```

---

## Generar instaladores nativos

- **Windows (`.exe` con PyInstaller + Inno Setup 6):**
  ```powershell
  .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean packaging\MicroHarness.spec
  & "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe" packaging\MicroHarness.iss
  ```
- **macOS (`.dmg`):** `bash packaging/macos/build_micro_harness_dmg.sh`
- **Linux (`.tar.gz`, `.deb`, `.AppImage`):** `bash packaging/linux/build_micro_harness_linux.sh`

---

## Más información y soporte empresarial (CBRIAN)

- **Web oficial:** [cbrian.es](https://cbrian.es)
- **Sección de Herramientas Open Source:** [cbrian.es/#herramientas](https://cbrian.es/#herramientas)
- **Artículo técnico en el blog:** [MicroHarness en blog.cbrian.es](https://blog.cbrian.es/microharness-harness-agentico-ligero-transparente-mcp.html)
- **Implantación privada y agentes MCP a medida:** [cbrian.es/#contacto](https://cbrian.es/#contacto)

---

## Licencia

**MicroHarness** se distribuye bajo la licencia **Apache License 2.0**. Consulta los archivos [LICENSE](LICENSE) y [NOTICE](NOTICE) para más detalles.
