"""Catalog of local and cloud AI providers for MicroHarness."""
from __future__ import annotations

from typing import Any, Literal, Optional

import httpx
from pydantic import BaseModel, Field

from micro_harness.context_kernel import ROUTER_OF_ANOTHER_USER, router_of_another_user, uses_env_proxy


class AIProviderInfo(BaseModel):
    id: str
    name: str
    category: Literal["local", "remote"]
    featured: bool = False
    badge: str = ""
    description: str = ""
    api_format: Literal["openai", "anthropic"] = "openai"
    default_base_url: str = ""
    default_model: str = ""
    suggested_models: list[str] = Field(default_factory=list)
    requires_api_key: bool = True
    api_key_placeholder: str = ""
    docs_hint: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)


class ProviderUserConfig(BaseModel):
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    api_format: Optional[Literal["openai", "anthropic"]] = None
    # El endpoint es un motor local, no un proxy: sólo entonces una URL loopback cuenta como modelo local verificado
    # para una sesión confidencial (NDA). Un proxy local (LiteLLM, el router de OmniLLm) puede reenviar a la nube.
    local_engine: bool = False


PROVIDER_CATALOG: list[AIProviderInfo] = [
    # ── Locales (OmniLLm destacado) ──────────────────────────────────────────
    AIProviderInfo(
        id="omnillm",
        name="OmniLLm",
        category="local",
        featured=True,
        badge="Recomendado · Local Multi-Motor",
        description="Conecta con tu servidor OmniLLm (Basalt NVFP4, Strata, llama.cpp, vLLM u Ollama) con monitorización GPU/VRAM y máxima privacidad.",
        api_format="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        requires_api_key=False,
        api_key_placeholder="(opcional salvo que actives API key en OmniLLm)",
        docs_hint="Pulsa 'Detectar OmniLLm activo' o 'Conectar y cargar modelos' para ver los modelos disponibles.",
    ),
    AIProviderInfo(
        id="ollama",
        name="Ollama",
        category="local",
        description="Servidor local Ollama con API compatible con OpenAI en el puerto 11434.",
        api_format="openai",
        default_base_url="http://127.0.0.1:11434/v1",
        requires_api_key=False,
        api_key_placeholder="ollama (opcional)",
        docs_hint="Inicia `ollama serve` y pulsa 'Conectar y cargar modelos' para listar tus modelos locales.",
    ),
    AIProviderInfo(
        id="llamacpp",
        name="llama.cpp (llama-server)",
        category="local",
        description="Servidor C++/CUDA/Metal directo para modelos GGUF.",
        api_format="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        requires_api_key=False,
        api_key_placeholder="(opcional)",
        docs_hint="Ejemplo: `llama-server -m modelo.gguf --port 8080 --jinja`.",
    ),
    AIProviderInfo(
        id="lmstudio",
        name="LM Studio",
        category="local",
        description="Servidor local de LM Studio (puerto estándar 1234).",
        api_format="openai",
        default_base_url="http://127.0.0.1:1234/v1",
        requires_api_key=False,
        api_key_placeholder="lm-studio (opcional)",
        docs_hint="Activa 'Local Server' en LM Studio y pulsa 'Conectar y cargar modelos'.",
    ),
    AIProviderInfo(
        id="vllm",
        name="vLLM / SGLang",
        category="local",
        description="Servidor de alto rendimiento OpenAI-compatible en el puerto 8000.",
        api_format="openai",
        default_base_url="http://127.0.0.1:8000/v1",
        requires_api_key=False,
        api_key_placeholder="(opcional)",
        docs_hint="Inicia `vllm serve ...` y pulsa 'Conectar y cargar modelos'.",
    ),
    # ── Remotos / Cloud ──────────────────────────────────────────────────────
    AIProviderInfo(
        id="github_copilot",
        name="GitHub Copilot / GitHub Models",
        category="remote",
        badge="GitHub",
        description="Usa modelos disponibles en tu cuenta de GitHub Models / Copilot con un Personal Access Token con permiso `models:read`.",
        api_format="openai",
        default_base_url="https://models.github.ai/inference",
        requires_api_key=True,
        api_key_placeholder="github_pat_... o ghp_...",
        docs_hint="Introduce tu token GitHub (`models:read`) y pulsa 'Conectar y cargar modelos'.",
    ),
    AIProviderInfo(
        id="anthropic",
        name="Anthropic Claude",
        category="remote",
        badge="Claude API",
        description="API oficial de Anthropic (`/v1/messages`) con soporte nativo de thinking y tool calling.",
        api_format="anthropic",
        default_base_url="https://api.anthropic.com",
        requires_api_key=True,
        api_key_placeholder="sk-ant-...",
        docs_hint="Introduce tu API key de console.anthropic.com y pulsa 'Conectar y cargar modelos'.",
    ),
    AIProviderInfo(
        id="gemini",
        name="Google Gemini",
        category="remote",
        badge="Gemini",
        description="Endpoint OpenAI-compatible oficial de Google Gemini AI Studio.",
        api_format="openai",
        default_base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        requires_api_key=True,
        api_key_placeholder="AIza...",
        docs_hint="Introduce tu clave de Google AI Studio y pulsa 'Conectar y cargar modelos'.",
    ),
    AIProviderInfo(
        id="openai",
        name="OpenAI",
        category="remote",
        description="API oficial de OpenAI (GPT / o-series).",
        api_format="openai",
        default_base_url="https://api.openai.com/v1",
        requires_api_key=True,
        api_key_placeholder="sk-...",
        docs_hint="Introduce tu API key de platform.openai.com y pulsa 'Conectar y cargar modelos'.",
    ),
    AIProviderInfo(
        id="openrouter",
        name="OpenRouter",
        category="remote",
        badge="Multi-modelo",
        description="Acceso unificado a cientos de modelos desde OpenRouter.",
        api_format="openai",
        default_base_url="https://openrouter.ai/api/v1",
        requires_api_key=True,
        api_key_placeholder="sk-or-v1-...",
        docs_hint="Introduce tu clave de openrouter.ai/keys y pulsa 'Conectar y cargar modelos'.",
        extra_headers={"X-Title": "MicroHarness", "HTTP-Referer": "https://github.com/cobraneeo/OmniLLm"},
    ),
    AIProviderInfo(
        id="opencode_go",
        name="OpenCode Go / Zen",
        category="remote",
        description="Gateway OpenCode Zen / Go compatible con OpenAI para agentes de código.",
        api_format="openai",
        default_base_url="https://opencode.ai/zen/v1",
        requires_api_key=True,
        api_key_placeholder="sk-...",
        docs_hint="Introduce tu clave de OpenCode Zen / Go y pulsa 'Conectar y cargar modelos'.",
    ),
    AIProviderInfo(
        id="deepseek",
        name="DeepSeek",
        category="remote",
        description="API oficial de DeepSeek (`deepseek-chat`, `deepseek-reasoner`).",
        api_format="openai",
        default_base_url="https://api.deepseek.com/v1",
        requires_api_key=True,
        api_key_placeholder="sk-...",
        docs_hint="Clave de platform.deepseek.com.",
    ),
    AIProviderInfo(
        id="groq",
        name="Groq",
        category="remote",
        description="Inferencia ultrarrápida para modelos open-weight.",
        api_format="openai",
        default_base_url="https://api.groq.com/openai/v1",
        requires_api_key=True,
        api_key_placeholder="gsk_...",
        docs_hint="Clave en console.groq.com.",
    ),
    AIProviderInfo(
        id="mistral",
        name="Mistral AI",
        category="remote",
        description="Modelos Mistral, Codestral y Devstral desde La Plateforme.",
        api_format="openai",
        default_base_url="https://api.mistral.ai/v1",
        requires_api_key=True,
        api_key_placeholder="...",
        docs_hint="API key de console.mistral.ai.",
    ),
    AIProviderInfo(
        id="xai",
        name="xAI (Grok)",
        category="remote",
        description="API oficial de xAI para modelos Grok.",
        api_format="openai",
        default_base_url="https://api.x.ai/v1",
        requires_api_key=True,
        api_key_placeholder="xai-...",
        docs_hint="Clave en console.x.ai.",
    ),
    AIProviderInfo(
        id="together",
        name="Together AI",
        category="remote",
        description="Cloud serverless/dedicado para modelos open-source.",
        api_format="openai",
        default_base_url="https://api.together.xyz/v1",
        requires_api_key=True,
        api_key_placeholder="...",
        docs_hint="Clave de api.together.ai.",
    ),
    AIProviderInfo(
        id="custom",
        name="Endpoint Personalizado",
        category="remote",
        description="Cualquier otro servidor compatible con OpenAI o Anthropic Messages API.",
        api_format="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        requires_api_key=False,
        api_key_placeholder="(opcional)",
        docs_hint="Configura URL, API key opcional y pulsa 'Conectar y cargar modelos'.",
    ),
]


def get_provider_catalog() -> list[AIProviderInfo]:
    return [p.model_copy(deep=True) for p in PROVIDER_CATALOG]


def get_provider_info(provider_id: str) -> Optional[AIProviderInfo]:
    for p in PROVIDER_CATALOG:
        if p.id == provider_id:
            return p.model_copy(deep=True)
    return None


def _extract_model_ids(payload: Any) -> list[str]:
    seen: set[str] = set()
    models: list[str] = []

    def add(raw_id: Any) -> None:
        val = str(raw_id or "").strip()
        if val and val not in seen:
            seen.add(val)
            models.append(val)

    if isinstance(payload, dict):
        if isinstance(payload.get("data"), list):
            for item in payload["data"]:
                if isinstance(item, dict):
                    add(item.get("id") or item.get("name"))
                elif isinstance(item, str):
                    add(item)
        elif isinstance(payload.get("models"), list):
            # Ollama /api/tags returns {"models": [{"name": ...}]}
            for item in payload["models"]:
                if isinstance(item, dict):
                    add(item.get("id") or item.get("name") or item.get("model"))
                elif isinstance(item, str):
                    add(item)
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                add(item.get("id") or item.get("name"))
            elif isinstance(item, str):
                add(item)

    return models[:200]


async def detect_omnillm_server() -> dict[str, Any]:
    """Probe local OmniLLm ports (7860..7865) and engines to discover active server and models."""
    async with httpx.AsyncClient(timeout=1.5, trust_env=False) as client:
        for port in range(7860, 7866):
            try:
                r = await client.get(f"http://127.0.0.1:{port}/api/engines/status")
                if r.status_code != 200:
                    continue
                st = r.json()
                api_url = str(st.get("api_url") or "").strip().rstrip("/")
                status = str(st.get("status") or "")
                engine = str(st.get("engine") or "")
                model_name = str(st.get("model_name") or "").strip()
                if status == "running" and api_url:
                    models: list[str] = []
                    try:
                        mr = await client.get(f"{api_url}/v1/models")
                        if mr.status_code == 200:
                            models = _extract_model_ids(mr.json())
                    except Exception:
                        pass
                    if model_name and model_name not in models:
                        models.insert(0, model_name)
                    return {
                        "found": True,
                        "omnillm_port": port,
                        "status": status,
                        "engine": engine,
                        "model": models[0] if models else (model_name or "default"),
                        "models": models,
                        "base_url": f"{api_url}/v1",
                    }
            except Exception:
                continue

        for eng_port in (8080, 8123):
            try:
                mr = await client.get(f"http://127.0.0.1:{eng_port}/v1/models")
                if mr.status_code == 200:
                    models = _extract_model_ids(mr.json())
                    return {
                        "found": True,
                        "omnillm_port": None,
                        "status": "running",
                        "engine": "local",
                        "model": models[0] if models else "default",
                        "models": models,
                        "base_url": f"http://127.0.0.1:{eng_port}/v1",
                    }
            except Exception:
                continue

    return {
        "found": False,
        "status": "stopped",
        "base_url": "http://127.0.0.1:8080/v1",
        "model": "",
        "models": [],
        "engine": "",
    }


async def test_provider_connection(
    provider_id: str,
    base_url: str,
    api_key: str,
    api_format: str = "openai",
    extra_headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Connect to an AI service endpoint and fetch available models dynamically."""
    url_base = base_url.strip().rstrip("/")
    if not url_base:
        return {"ok": False, "error": "URL base vacía", "models": []}
    if router_of_another_user(url_base):
        return {"ok": False, "error": ROUTER_OF_ANOTHER_USER, "models": []}

    headers: dict[str, str] = {"Accept": "application/json", **(extra_headers or {})}
    candidate_urls: list[str] = []

    if api_format == "anthropic":
        if api_key.strip():
            headers["x-api-key"] = api_key.strip()
        headers["anthropic-version"] = "2023-06-01"
        candidate_urls.append(f"{url_base}/models" if url_base.endswith("/v1") else f"{url_base}/v1/models")
    else:
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        if provider_id == "github_copilot" and "models.github.ai" in url_base:
            candidate_urls.append("https://models.github.ai/catalog/models")
        elif url_base.endswith("/v1") or url_base.endswith("/openai"):
            candidate_urls.append(f"{url_base}/models")
        else:
            candidate_urls.append(f"{url_base}/v1/models")

        if provider_id == "ollama":
            root_url = url_base[:-3] if url_base.endswith("/v1") else url_base
            candidate_urls.append(f"{root_url}/api/tags")

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=uses_env_proxy(base_url)) as client:
        last_status = None
        last_err = ""
        for target_url in candidate_urls:
            try:
                r = await client.get(target_url, headers=headers)
                if r.status_code == 200:
                    models = _extract_model_ids(r.json())
                    return {"ok": True, "status_code": r.status_code, "models": models}
                last_status = r.status_code
                last_err = f"HTTP {r.status_code}: {r.text[:300]}"
            except Exception as exc:
                last_err = str(exc)

        return {
            "ok": False,
            "status_code": last_status,
            "error": last_err or "No se pudo conectar con el servicio",
            "models": [],
        }
