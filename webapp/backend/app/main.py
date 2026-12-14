# ruff: noqa: S105, S602, B904, F821, RUF005, F841
# ^ intentional: S105(password defaults), S110(cleanup excepts),
#   S310(LLM/ISO URL fetch), S602(start fleet app),
#   B904(HTTPException re-raises), F821(C# string literal),
#   RUF005(list concat readability)

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import warnings
from collections import deque
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

import aiohttp
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from virtualization_mcp.chat import ChatService

with warnings.catch_warnings():
    warnings.simplefilter("ignore", FutureWarning)
    try:
        import google.generativeai as genai
    except ImportError:
        genai = None  # type: ignore[assignment]

# Configure logging
logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger("virtualization_backend")

# Add src directory to sys.path to import virtualization_mcp
current_dir = os.path.dirname(os.path.abspath(__file__))
# Map from: webapp/backend/app/main.py -> repo root and src
_repo_root = os.path.abspath(os.path.join(current_dir, "..", "..", ".."))
project_root = os.path.join(_repo_root, "src")
if os.path.exists(project_root) and project_root not in sys.path:
    sys.path.insert(0, project_root)
else:
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    project_root = _repo_root
# Assets folders for reuse (sandbox installers, VBox ISOs/OVA)
ASSETS_SANDBOX = os.path.join(_repo_root, "assets", "sandbox")
CONSUMER_SANDBOX_FILES = (
    "Setup-ConsumerSandbox.ps1",
    "Run-Consumer.cmd",
    "Show-ConsumerLog.ps1",
    os.path.join("lib", "Winget-Bootstrap.ps1"),
)
ASSETS_VBOX = os.path.join(_repo_root, "assets", "vbox")

# API key storage (user-set via Settings UI, overrides .env)
KEYS_FILE = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "virtualization-mcp", "keys.json")
os.makedirs(os.path.dirname(KEYS_FILE), exist_ok=True)

# MCP and service manager set at startup in lifespan
mcp = None
service_manager = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global mcp, service_manager
    logger.debug("Virtualization Backend Starting...")
    from virtualization_mcp.services.service_manager import service_manager as sm

    # Initialize service_manager first so /api/v1/vms and /api/v1/host/info work even if MCP fails
    try:
        sm.initialize_services()
        service_manager = sm
        logger.debug("Service manager initialized (VMs, host info available)")
    except Exception as e:
        logger.error("Service manager init failed: %s", e, exc_info=True)
        service_manager = None

    # Then try MCP server for tools
    try:
        from virtualization_mcp.all_tools_server import start_mcp_server

        mcp = start_mcp_server()
        if mcp:
            logger.debug("MCP Server: %s", mcp.name)
    except Exception as e:
        logger.error("MCP server init failed: %s", e, exc_info=True)
        mcp = None

    # Enter the mounted FastMCP HTTP app's lifespan so /mcp requests
    # have an initialized session manager (else every call 500s).
    mcp_stack = None
    if _mcp_http_app is not None:
        try:
            mcp_stack = _mcp_http_app.lifespan(app)
            await mcp_stack.__aenter__()
        except Exception as e:
            logger.error("MCP HTTP lifespan init failed: %s", e, exc_info=True)
            mcp_stack = None

    yield
    logger.info("Virtualization Backend Stopping...")
    if mcp_stack is not None:
        try:
            await mcp_stack.__aexit__(None, None, None)
        except Exception as e:
            logger.debug(f"MCP stack shutdown best-effort failed: {e}")


# Registry Path (optional — may not exist in PyInstaller or on other machines)
REGISTRY_PATH = os.environ.get("REGISTRY_PATH", "") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..",
    "..",
    "..",
    "..",
    "mcp-central-docs",
    "operations",
    "webapp-registry.json",
)
if not os.path.exists(REGISTRY_PATH):
    REGISTRY_PATH = ""

# Initialize Gemini (optional)
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")
chat_model = None
if genai and GOOGLE_API_KEY:
    genai.configure(api_key=GOOGLE_API_KEY)
    chat_model = genai.GenerativeModel("gemini-3.5-flash")
elif not genai:
    logger.debug("google-generativeai not installed. Chat will be disabled.")
elif not GOOGLE_API_KEY:
    logger.debug("GOOGLE_API_KEY not found; chat will be in limited mode.")

app = FastAPI(title="Virtualization MCP Backend", lifespan=lifespan)
chat_service = ChatService()

# CORS Configuration (frontend dev: 10700; backend: 10701; Tauri: tauri://localhost)
origins = os.getenv(
    "CORS_ORIGINS",
    "http://localhost:10700,http://127.0.0.1:10700,http://goliath:10700,http://localhost:10760,http://goliath:10760,tauri://localhost,http://tauri.localhost,https://tauri.localhost",
).split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Request log for the CUA backend-receipt proof (release gate): every HTTP
# request is counted with method/path/status/ms in a capped in-memory ring.
# Pure ASGI passthrough - never reads bodies. Lock is only ever held for a
# deque append (microseconds, no await inside), so it cannot stall the loop.
_REQUEST_LOG: deque = deque(maxlen=200)
_REQUEST_LOG_COUNT = 0
_REQUEST_LOG_LOCK = threading.Lock()


class _RequestLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        global _REQUEST_LOG_COUNT
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            ms = (time.perf_counter() - start) * 1000.0
            with _REQUEST_LOG_LOCK:
                _REQUEST_LOG_COUNT += 1
                _REQUEST_LOG.append(
                    {
                        "method": request.method,
                        "path": request.url.path,
                        "status": status,
                        "ms": round(ms, 1),
                    }
                )


app.add_middleware(_RequestLogMiddleware)

# MCP protocol (Streamable HTTP) at /mcp for MCP clients. Fail-soft:
# (mounted AFTER the /mcp/tools* bridge routes below: Starlette matches
# in registration order and a mount would otherwise swallow them.)


def _require_fleet_mcp():
    if "_fleet_mcp" not in globals() or globals()["_fleet_mcp"] is None:
        raise HTTPException(status_code=503, detail="MCP tool tree unavailable (mount skipped)")
    return globals()["_fleet_mcp"]


def _mcp_result_to_json(result):
    """CallToolResult -> JSON-safe payload (structured first, else text)."""
    try:
        sc = getattr(result, "structured_content", None)
        if sc is not None:
            return sc
        parts = []
        for block in getattr(result, "content", []) or []:
            text = getattr(block, "text", None)
            if text is not None:
                parts.append(text)
            else:
                data = getattr(block, "data", None)
                parts.append(data if data is not None else str(block))
        if not parts:
            return str(result)
        if len(parts) == 1:
            try:
                return json.loads(parts[0])
            except (ValueError, TypeError):
                return parts[0]
        return parts
    except Exception:
        return str(result)


class McpToolsCallRequest(BaseModel):
    name: str = ""
    arguments: dict[str, Any] = {}


class PortmanteauCallRequest(BaseModel):
    tool: str = ""
    action: str = ""
    params: dict[str, Any] = {}


@app.get("/mcp/tools")
async def mcp_tools_list():
    """Dashboard Tools Console: [{name, description, inputSchema}]."""
    fleet_mcp = _require_fleet_mcp()
    try:
        tools = await fleet_mcp.list_tools()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"list_tools failed: {e}") from e
    out = []
    for t in tools or []:
        out.append(
            {
                "name": getattr(t, "name", str(t)),
                "description": getattr(t, "description", "") or "",
                "inputSchema": getattr(t, "parameters", None) or getattr(t, "inputSchema", {}) or {},
            }
        )
    return {"tools": out}


@app.post("/mcp/tools/call")
async def mcp_tools_call(request: McpToolsCallRequest):
    """Dashboard Tools Console execute: {name, arguments} -> {result}."""
    fleet_mcp = _require_fleet_mcp()
    if not request.name:
        raise HTTPException(status_code=400, detail="tool name is required")
    try:
        result = await fleet_mcp.call_tool(request.name, request.arguments or {})
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"call_tool failed: {e}") from e
    return {"result": _mcp_result_to_json(result), "isError": bool(getattr(result, "is_error", False))}


@app.post("/api/mcp/tool")
async def api_mcp_tool(request: PortmanteauCallRequest):
    """Portmanteau bridge for dashboard helpers: {tool, action, params}."""
    fleet_mcp = _require_fleet_mcp()
    if not request.tool or not request.action:
        raise HTTPException(status_code=400, detail="tool and action are required")
    args = {"action": request.action}
    if isinstance(request.params, dict):
        args.update(request.params)
    try:
        result = await fleet_mcp.call_tool(request.tool, args)
    except Exception as e:
        return {"success": False, "action": request.action, "error": str(e)}
    payload = _mcp_result_to_json(result)
    # Portmanteau tools return {success, message, ...}: surface honestly.
    if isinstance(payload, dict) and "success" in payload:
        body = {"success": bool(payload.get("success")), "action": request.action, "data": payload}
        if payload.get("error"):
            body["error"] = payload.get("error")
        return body
    body: dict[str, Any] = {
        "success": not bool(getattr(result, "is_error", False)),
        "action": request.action,
        "data": payload,
    }
    if isinstance(payload, (list, dict)):
        try:
            body["count"] = len(payload)
        except TypeError:
            pass
    return body


# ---------------------------------------------------------------------------
# Skills surface (fleet chat standard SSOT 1.2 / S5): the canonical list +
# content endpoints already exist at /api/v1/skills[/{skill_id}] below.
# This thin /skill/{name} alias matches the standard contract exactly
# (raw SKILL.md, or the string "not found").
# ---------------------------------------------------------------------------
_SKILL_NAME = "virtualization-expert"


def _read_skill_content(name: str) -> str | None:
    """Raw SKILL.md via the existing _get_skills_dir() (fixed allowlist)."""
    if name != _SKILL_NAME:
        return None
    try:
        skills_dir = _get_skills_dir()
    except NameError:
        return None
    if not skills_dir:
        return None
    # _get_skills_dir() returns a pathlib.Path in this backend.
    path = skills_dir / name / "SKILL.md"
    try:
        if not path.is_file():
            return None
        return path.read_text(encoding="utf-8")
    except Exception:
        return None


@app.get("/skill/{skill_name}")
async def get_skill(skill_name: str):
    """Raw SKILL.md content (standard contract: 'not found' when missing)."""
    content = _read_skill_content(skill_name)
    if content is None:
        return "not found"
    return content


# ---------------------------------------------------------------------------
# Agentic chat: Ollama native tool loop against the live virtualization
# estate (fleet chat standard S9.4, ported from gtfs-mcp).
#
# The plain /api/v1/chat proxy sends the model zero context and no tools, so
# small models free-associate VM names and states. This endpoint injects the
# skill + a live VM-inventory prefetch into the system prompt and lets the
# model call a fixed allowlist of READ-ONLY estate tools, executed
# in-process through the fleet MCP object (no HTTP-to-self). Max 6 turns.
# Destructive actions (create/start/stop/delete/launch/terminate/...) are
# deliberately NOT exposed: the agent observes and advises; the user acts.
# ---------------------------------------------------------------------------
_AGENT_MODEL_FALLBACK = "gemma4:e4b"
_AGENT_NUM_CTX = 16384
_AGENT_MAX_TURNS = 6
_AGENT_OLLAMA_BASE = "http://localhost:11434"

_AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_vms",
            "description": "List all VMs (VirtualBox + Hyper-V) with name and state. Call first when unsure which VM the user means.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vm_info",
            "description": "Memory, CPUs, state, disks for one VM. Always resolve a prose VM name with this before advising on it.",
            "parameters": {
                "type": "object",
                "properties": {"vm_name": {"type": "string", "description": "Exact VM name from list_vms"}},
                "required": ["vm_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "host_info",
            "description": "Host CPU, RAM, disk, OS baseline.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vbox_status",
            "description": "Installed VirtualBox version.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_snapshots",
            "description": "Existing snapshots for one VM.",
            "parameters": {
                "type": "object",
                "properties": {"vm_name": {"type": "string", "description": "Exact VM name from list_vms"}},
                "required": ["vm_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_disks",
            "description": "Virtual disks with sizes and formats.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_networks",
            "description": "Host-only networks on the host.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sandbox_status",
            "description": "Whether Windows Sandbox is usable right now.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

# Agent tool -> (portmanteau tool, fixed action, allowed params).
_AGENT_TOOLMAP = {
    "list_vms": ("vm_management", "list", ()),
    "vm_info": ("vm_management", "info", ("vm_name",)),
    "host_info": ("system_management", "host_info", ()),
    "vbox_status": ("system_management", "vbox_version", ()),
    "list_snapshots": ("snapshot_management", "list", ("vm_name",)),
    "list_disks": ("storage_management", "list_disks", ()),
    "list_networks": ("network_management", "list_networks", ()),
    "sandbox_status": ("sandbox_management", "win_sandbox_status", ()),
}


def _agent_system(personality: str, custom_prompt: str = "") -> str:
    """System prompt: role + date + skill content (grounding data injected per-turn)."""
    skill = _read_skill_content(_SKILL_NAME) or ""
    # Strip YAML frontmatter for the model context.
    if skill.startswith("---"):
        end = skill.find("---", 3)
        if end != -1:
            skill = skill[end + 3 :].strip()
    base = (
        "You are the SOTA Virtualization Assistant for virtualization-mcp, "
        "a live VirtualBox/Hyper-V/Sandbox manager. "
        f"Today is {date.today().isoformat()}. "
        "MANDATORY PROCEDURE, no exceptions: (1) for any VM question call "
        "list_vms first unless live inventory is already in context; "
        "(2) resolve a prose VM name with vm_info before advising on it; "
        "(3) answer ONLY from tool results. Never state a VM name, state, "
        "snapshot, disk size, or version you did not receive from a tool - "
        "a guess is always wrong. If tools return nothing, say what you "
        "checked and stop. "
        "Call data tools only when the user's question needs them - never "
        "fetch estate data unprompted. Answer only what was asked. "
        "You are read-only: you observe and advise, you never change "
        "anything. For actions (start/stop/snapshot/...) tell the user "
        "exactly which dashboard control or tool call to use. "
        "Your visible reply is always plain sentences - never JSON, code "
        "blocks, or tool-call syntax."
    )
    if personality and personality not in ("professional", "Professional"):
        base += f" Style: {personality}."
    if (custom_prompt or "").strip():
        base += f" Extra user instructions: {(custom_prompt or '').strip()}"
    return f"{base}\n\n--- skill: {_SKILL_NAME} ---\n{skill}"


def _agent_trace_summary(name: str, result: dict) -> str:
    """One-line human summary of a tool result for the chat trace display."""
    if not isinstance(result, dict) or not result.get("success", False):
        err = result.get("error", "unknown error") if isinstance(result, dict) else "error"
        return f"failed: {err}"[:160]
    data = result.get("data", result)
    if name == "list_vms":
        vms = data.get("vms", data if isinstance(data, list) else []) if isinstance(data, dict) else []
        first = ""
        if isinstance(vms, list) and vms:
            first = str(vms[0].get("name", "")) if isinstance(vms[0], dict) else str(vms[0])
        return f"{len(vms) if isinstance(vms, list) else '?'} VM(s)" + (f" - first: {first}" if first else "")
    if name == "vm_info":
        info = data if isinstance(data, dict) else {}
        return str(info.get("state", info.get("status", "ok")))
    return "ok"


async def _exec_agent_tool(name: str, args: dict) -> dict:
    """Execute one allowlisted agent tool in-process via the fleet MCP object."""
    mapping = _AGENT_TOOLMAP.get(name)
    if mapping is None:
        return {"success": False, "message": f"unknown tool: {name}", "error": f"unknown tool: {name}"}
    tool, action, allowed = mapping
    params = {k: v for k, v in (args or {}).items() if k in allowed}
    call_args = {"action": action}
    call_args.update(params)
    try:
        fleet_mcp = _require_fleet_mcp()
        result = await fleet_mcp.call_tool(tool, call_args)
    except Exception as e:
        logger.exception("agent tool %s failed", name)
        return {"success": False, "message": f"{name} failed: {e!s}", "error": f"{name} failed: {e!s}"}
    payload = _mcp_result_to_json(result)
    if isinstance(payload, dict) and "success" in payload:
        return payload
    return {"success": not bool(getattr(result, "is_error", False)), "data": payload}


async def _ollama_agent_turn(
    session: Any, model: str, system: str, messages: list[dict], with_tools: bool = True
) -> dict:
    """One non-streaming Ollama chat call, optionally with tools attached."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "system": system,
        "options": {"num_ctx": _AGENT_NUM_CTX},
    }
    if with_tools:
        payload["tools"] = _AGENT_TOOLS
    async with session.post(
        f"{_AGENT_OLLAMA_BASE}/api/chat",
        json=payload,
        timeout=aiohttp.ClientTimeout(total=180),
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Ollama HTTP {resp.status}: {(await resp.text())[:200]}")
        data = await resp.json()
        message = data.get("message", {})
        return message if isinstance(message, dict) else {}


def _looks_like_tool_leak(text: str) -> bool:
    """Detect raw pseudo-tool syntax leaking into the visible reply."""
    t = text or ""
    return "[TOOL_CALLS]" in t or ("```" in t and "tool" in t.lower()) or ('"vms"' in t and t.strip().startswith("{"))


async def _ensure_plain_text(session: Any, model: str, system: str, messages: list[dict], content: str) -> str:
    """One no-tools restate turn when the model leaks tool syntax."""
    if not _looks_like_tool_leak(content):
        return content
    try:
        retry = [
            *messages,
            {
                "role": "user",
                "content": "Restate that as plain sentences for a virtualization admin. "
                "No JSON, no code blocks, no tool syntax, no bracket tags.",
            },
        ]
        msg = await _ollama_agent_turn(session, model, system, retry, with_tools=False)
        text = (msg.get("content") or "").strip()
        return text if text and not _looks_like_tool_leak(text) else content
    except Exception:
        return content


class AgentRequest(BaseModel):
    model: str = ""
    messages: list[dict] = []
    personality: str = "professional"
    custom_prompt: str = ""


async def _prefetch_vm_inventory() -> dict | None:
    """Deterministic grounding: live VM list up front, so answers stay
    grounded even when the model fumbles the tool chain."""
    try:
        result = await _exec_agent_tool("list_vms", {})
        if not isinstance(result, dict) or not result.get("success", False):
            return None
        return result
    except Exception:
        logger.exception("VM inventory prefetch failed")
        return None


async def _resolve_agent_model(session: Any, requested: str) -> str:
    """Resolve the agent model against what Ollama actually has.

    Fleet rule (chat standard S1.7): resident-first - a loaded model answers
    immediately, while a wrong name 404s and a cold model costs a ~30s load.
    Falls back to the requested name when Ollama is unreachable (clear 404
    downstream instead of a guess).
    """
    req = (requested or "").strip()
    try:
        async with session.get(f"{_AGENT_OLLAMA_BASE}/api/tags", timeout=aiohttp.ClientTimeout(total=5)) as resp:
            installed = []
            if resp.status == 200:
                data = await resp.json()
                installed = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
    except Exception:
        return req or _AGENT_MODEL_FALLBACK
    if req and req in installed:
        return req
    # Resident-first: prefer an already-loaded model.
    try:
        async with session.get(f"{_AGENT_OLLAMA_BASE}/api/ps", timeout=aiohttp.ClientTimeout(total=5)) as resp:
            if resp.status == 200:
                data = await resp.json()
                loaded = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
                if loaded:
                    return loaded[0]
    except Exception as e:
        logger.debug(f"Ollama model probe best-effort failed: {e}")
    if installed:
        return installed[0]
    return req or _AGENT_MODEL_FALLBACK


@app.post("/api/llm/chat-agent")
async def chat_agent(req: AgentRequest):
    """Agentic chat: model + read-only estate tools loop, final reply + trace."""
    settings = _load_llm_settings()
    requested_model = req.model or settings.get("model", "") or _AGENT_MODEL_FALLBACK
    system = _agent_system(req.personality, req.custom_prompt)
    messages = [
        {"role": m.get("role", "user"), "content": str(m.get("content", ""))}
        for m in req.messages[-20:]
        if m.get("role") in ("user", "assistant")
    ]
    trace: list[dict] = []
    data_calls = 0
    nudges = 0
    # Deterministic grounding first: live inventory in context even if the
    # model never manages a correct tool call.
    prefetched = await _prefetch_vm_inventory()
    if prefetched and prefetched.get("success", False):
        messages.append(
            {
                "role": "user",
                "content": "[Live estate data - summarize exactly this, invent nothing. "
                "Answer in plain sentences, no JSON, no tool syntax. "
                f"{json.dumps(prefetched, default=str)[:6000]}]",
            }
        )
        trace.append({"tool": "estate-prefetch", "ok": True, "summary": _agent_trace_summary("list_vms", prefetched)})
        data_calls += 1
    try:
        async with aiohttp.ClientSession() as session:
            model = await _resolve_agent_model(session, requested_model)
            for _ in range(_AGENT_MAX_TURNS):
                message = await _ollama_agent_turn(session, model, system, messages)
                calls = message.get("tool_calls") or []
                content = message.get("content") or ""
                messages.append({"role": "assistant", "content": content})
                if not calls:
                    # Model tried to answer from thin air: send it back to fetch data.
                    if data_calls == 0 and nudges < 2:
                        nudges += 1
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    "(System reminder, not the user: you have not called "
                                    "any data tool yet. Call list_vms and vm_info "
                                    "now - do not answer without tool results.)"
                                ),
                            }
                        )
                        continue
                    reply = await _ensure_plain_text(session, model, system, messages, content)
                    return {"success": True, "reply": reply, "trace": trace}
                for call in calls:
                    func = call.get("function", {}) if isinstance(call, dict) else {}
                    name = str(func.get("name", ""))
                    raw_args = func.get("arguments", {})
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except json.JSONDecodeError:
                            raw_args = {}
                    result = await _exec_agent_tool(name, raw_args if isinstance(raw_args, dict) else {})
                    ok = bool(result.get("success", False))
                    if ok and name in ("list_vms", "vm_info", "list_snapshots"):
                        data_calls += 1
                    trace.append({"tool": name, "ok": ok, "summary": _agent_trace_summary(name, result)})
                    messages.append({"role": "tool", "content": json.dumps(result, default=str)[:8000]})
            return {
                "success": True,
                "reply": "I ran out of steps before finishing - try a more specific question.",
                "trace": trace,
            }
    except Exception as e:
        logger.exception("chat-agent failed")
        return {"success": False, "message": str(e), "error": str(e), "trace": trace}


# Mount AFTER the /mcp/tools* bridge routes above (Starlette matches in
# registration order). Fail-soft: importing the tool tree requires
# VBoxManage on some hosts; the REST backend must stay up regardless.
_mcp_http_app = None
try:
    from virtualization_mcp.all_tools_server import mcp as _fleet_mcp

    # path="/": FastMCP defaults its endpoint to /mcp/ internally, so
    # mounting at /mcp with the default would serve /mcp/mcp/ instead.
    _mcp_http_app = _fleet_mcp.http_app(path="/")
    app.mount("/mcp", _mcp_http_app)
    logger.info("Mounted FastMCP HTTP app at /mcp")
except Exception as e:
    logger.warning(f"FastMCP /mcp mount skipped: {e}")


# Full dev setup: winget package IDs + optional download-and-run (max automatic)
# Keys are NORMALIZED (lowercase, no spaces/dashes/underscores) because the
# lookup in _get_dev_setup_script strips those characters. Keep them that way.
SANDBOX_DEV_SETUP_TOOLS = {
    "python": "Python.Python.3.12",
    "git": "Git.Git",
    "gh": "GitHub.cli",
    "githubcli": "GitHub.cli",
    "node": "OpenJS.NodeJS.LTS",
    "just": "Casey.Just",
    "ruff": "astral-sh.ruff",
    "biome": "BiomeJS.Biome",
    "vscode": "Microsoft.VisualStudioCode",
    "notepad++": "Notepad++.Notepad++",
    "notepadplusplus": "Notepad++.Notepad++",
    "uv": "astral-sh.uv",
    "windsurf": "Codeium.Windsurf",
    "cursor": "Anysphere.Cursor",
    "antigravity": "Google.Antigravity",
    "githubdesktop": "GitHub.GitHubDesktop",
    "firefox": "Mozilla.Firefox",
    "chrome": "Google.Chrome",
    "office365": "Microsoft.Office",
    "outlook": "Microsoft.Outlook",
    "tailscale": "Tailscale.Tailscale",
    "wireguard": "WireGuard.WireGuard",
    "7zip": "7zip.7zip",
    "pwsh": "Microsoft.PowerShell",
    "powershell7": "Microsoft.PowerShell",
    "terminal": "Microsoft.WindowsTerminal",
    "windowsterminal": "Microsoft.WindowsTerminal",
    "sysinternals": "Microsoft.Sysinternals.Suite",
    "vlc": "VideoLAN.VLC",
}
# Claude Desktop: use MSIX for silent/headless install
SANDBOX_DEV_SETUP_DOWNLOAD = {
    "claude_desktop": ("https://claude.ai/api/desktop/win32/x64/msix/latest/redirect", "Claude.msix"),
}
# OpenClaw (npm), OpenCode (npm), OpenFang (install.ps1), RoboFang (git + pip -e) - optional post-steps
ROBOFANG_REPO = "https://github.com/sandraschi/robofang"

# Default full-dev selection: curated core (NOT every catalog entry - Office
# alone is a ~2GB download). The frontend "Choose software" modal mirrors this.
# Includes gh/ruff/biome so full-dev matches dev-infra for naked-pc gates.
SANDBOX_DEV_SETUP_DEFAULT_TOOLS = [
    "python",
    "git",
    "gh",
    "node",
    "just",
    "ruff",
    "biome",
    "vscode",
    "notepad++",
    "uv",
    "opencode",
]


def _get_dev_setup_script(tools: list[str], use_host_ollama: bool = False) -> str:
    """Generate PowerShell script: winget + pip upgrade + optional Claude/OpenClaw/OpenCode/OpenFang/RoboFang + optional OLLAMA_HOST to host. As automatic as possible."""
    winget_ids = []
    has_python = False
    do_claude_desktop = False
    do_openclaw = False
    do_opencode = False
    do_rustdesk = False
    do_openfang = False
    do_robofang = False
    for t in tools:
        # Normalized: lowercase, strip spaces/dashes/underscores (keeps "+" for notepad++).
        t_lower = t.strip().lower().replace(" ", "").replace("-", "").replace("_", "")
        if t_lower in SANDBOX_DEV_SETUP_TOOLS:
            winget_ids.append(SANDBOX_DEV_SETUP_TOOLS[t_lower])
            if t_lower == "python":
                has_python = True
        elif t_lower in ("claudesktop", "claudedesktop"):
            do_claude_desktop = True
        elif t_lower == "openclaw":
            do_openclaw = True
        elif t_lower == "opencode":
            do_opencode = True
        elif t_lower == "rustdesk":
            do_rustdesk = True
        elif t_lower == "openfang":
            do_openfang = True
        elif t_lower == "robofang":
            do_robofang = True
    if (do_opencode or do_openclaw) and "OpenJS.NodeJS.LTS" not in winget_ids:
        winget_ids.append("OpenJS.NodeJS.LTS")  # opencode/openclaw install via npm

    # Install order matters in a single non-interactive session: git/node/python
    # first so npm/python exist for the post-steps below after the PATH repair.
    def _winget_order(wid: str) -> int:
        order = {
            "Git.Git": 0,
            "GitHub.cli": 1,
            "OpenJS.NodeJS.LTS": 2,
            "Python.Python.3.12": 3,
            "astral-sh.uv": 4,
            "Casey.Just": 5,
        }
        return order.get(wid, 99)

    winget_ids = sorted(set(winget_ids), key=lambda w: (_winget_order(w), w))
    if not winget_ids and not any((do_claude_desktop, do_openclaw, do_opencode, do_rustdesk, do_openfang, do_robofang)):
        winget_ids = [
            "Python.Python.3.12",
            "Git.Git",
            "OpenJS.NodeJS.LTS",
            "Casey.Just",
            "Microsoft.VisualStudioCode",
            "Notepad++.Notepad++",
            "astral-sh.uv",
            "Codeium.Windsurf",
            "Anysphere.Cursor",
            "Google.Antigravity",
        ]
        has_python = True

    # Winget IDs as a PowerShell array literal. The template installs them in a
    # warn-and-continue loop (one bad ID must not abort a 20-item list).
    winget_ids_ps = "@(" + ", ".join(f"'{wid}'" for wid in winget_ids) + ")"
    pip_block = ""
    if has_python or "Python.Python.3.12" in winget_ids:
        pip_block = """
# 5) Upgrade pip (mod cons) - resolves python absolutely (non-interactive shells have thin PATH)
$pythonExe = (Get-Command python -ErrorAction SilentlyContinue).Source
if ($pythonExe) {
    Write-Host "Upgrading pip..." -ForegroundColor Yellow
    & $pythonExe -m pip install --upgrade pip
    if ($LASTEXITCODE -ne 0) { Write-Host "pip upgrade failed - continuing." -ForegroundColor Yellow }
} else {
    Write-Host "python not on PATH after install - open a new PowerShell window." -ForegroundColor Yellow
}
"""
    claude_block = ""
    if do_claude_desktop:
        url, name = SANDBOX_DEV_SETUP_DOWNLOAD["claude_desktop"]
        claude_block = f"""
# 6) Claude Desktop (download and run installer; no winget)
    Write-Host "Downloading Claude Desktop (MSIX)..." -ForegroundColor Yellow
$claudeMsix = Join-Path $env:TEMP "{name}"
try {{
    Invoke-WebRequest -Uri "{url}" -OutFile $claudeMsix -UseBasicParsing
    Write-Host "Installing Claude Desktop (headless MSIX)..." -ForegroundColor Yellow
    Add-AppxPackage -Path $claudeMsix -ErrorAction Stop
    Write-Host "Claude Desktop installed." -ForegroundColor Green
}} catch {{ Write-Host "Claude Desktop: $($_.Exception.Message)" -ForegroundColor Yellow }}
"""
    openclaw_block = ""
    if do_openclaw:
        openclaw_block = """
# 7) OpenClaw (npm global - npm must already be on PATH from step 2/3)
$npmExe = (Get-Command npm -ErrorAction SilentlyContinue).Source
if ($npmExe) {
    Write-Host "Installing OpenClaw..." -ForegroundColor Yellow
    & $npmExe install -g openclaw@latest
    if ($LASTEXITCODE -ne 0) { Write-Host "OpenClaw install failed." -ForegroundColor Yellow }
} else {
    Write-Host "OpenClaw skipped: npm not on PATH (Node install may need a new window)." -ForegroundColor Yellow
}
"""
    openfang_block = ""
    if do_openfang:
        openfang_block = """
# 9) OpenFang (official install script)
Write-Host "Installing OpenFang..." -ForegroundColor Yellow
try {
    irm https://openfang.sh/install.ps1 | iex
} catch { Write-Host "OpenFang: $($_.Exception.Message)" -ForegroundColor Yellow }
"""
    opencode_block = ""
    if do_opencode:
        opencode_block = """
# 8) OpenCode (npm global, needs Node from step 2)
$npmExe2 = (Get-Command npm -ErrorAction SilentlyContinue).Source
if ($npmExe2) {
    Write-Host "Installing OpenCode..." -ForegroundColor Yellow
    & $npmExe2 install -g opencode-ai@latest
    if ($LASTEXITCODE -ne 0) { Write-Host "OpenCode install failed." -ForegroundColor Yellow }
} else {
    Write-Host "OpenCode skipped: npm not on PATH (Node install may need a new window)." -ForegroundColor Yellow
}
"""
    robofang_block = ""
    if do_robofang:
        robofang_block = f"""
# 10) RoboFang (git clone + pip install -e .)
$gitExe = (Get-Command git -ErrorAction SilentlyContinue).Source
$pythonExe2 = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $gitExe) {{ Write-Host "RoboFang skipped: git not on PATH." -ForegroundColor Yellow }}
elseif (-not $pythonExe2) {{ Write-Host "RoboFang skipped: python not on PATH." -ForegroundColor Yellow }}
else {{
    $codeRoot = Join-Path ([Environment]::GetFolderPath('Desktop')) "code"
    New-Item -ItemType Directory -Path $codeRoot -Force | Out-Null
    Set-Location $codeRoot
    if (-not (Test-Path "robofang")) {{
        Write-Host "Cloning RoboFang..." -ForegroundColor Yellow
        & $gitExe clone {ROBOFANG_REPO}
        if ($LASTEXITCODE -ne 0) {{ Write-Host "RoboFang clone failed - continuing." -ForegroundColor Yellow }}
    }}
    if (Test-Path "robofang") {{
        Set-Location (Join-Path $codeRoot "robofang")
        Write-Host "Installing RoboFang (pip install -e .)..." -ForegroundColor Yellow
        & $pythonExe2 -m pip install -e .
        if ($LASTEXITCODE -ne 0) {{ Write-Host "RoboFang pip install failed - continuing." -ForegroundColor Yellow }}
    }}
    Set-Location ([Environment]::GetFolderPath('Desktop'))
}}
"""
    rustdesk_block = ""
    if do_rustdesk:
        rustdesk_block = """
# 11) RustDesk (GitHub release exe, silent install with timeout)
Write-Host "Installing RustDesk..." -ForegroundColor Yellow
try {
    $rdRelease = Invoke-RestMethod -Uri 'https://api.github.com/repos/rustdesk/rustdesk/releases/latest' -UseBasicParsing
    $rdAsset = $null
    foreach ($a in $rdRelease.assets) { if ($a.name -like 'rustdesk-*-x86_64.exe') { $rdAsset = $a; break } }
    if ($rdAsset) {
        $rdExe = Join-Path $env:TEMP $rdAsset.name
        Invoke-WebRequest -Uri $rdAsset.browser_download_url -OutFile $rdExe -UseBasicParsing
        $rdJob = Start-Job -ScriptBlock { param($p) Start-Process -FilePath $p -ArgumentList '--silent-install' -Wait } -ArgumentList $rdExe
        if (Wait-Job $rdJob -Timeout 180) { Receive-Job $rdJob } else { Stop-Job $rdJob; Write-Host "RustDesk installer timed out - continuing." -ForegroundColor Yellow }
        Remove-Job $rdJob -Force -ErrorAction SilentlyContinue
    } else { Write-Host "RustDesk: no x86_64 exe in latest release." -ForegroundColor Yellow }
} catch { Write-Host "RustDesk: $($_.Exception.Message)" -ForegroundColor Yellow }
"""
    ollama_block = ""
    if use_host_ollama:
        ollama_block = r"""
# 12) Use host Ollama (default gateway = host from sandbox)
$gw = (Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue | Select-Object -First 1).NextHop
if ($gw) {
    $env:OLLAMA_HOST = "http://$gw:11434"
    [Environment]::SetEnvironmentVariable("OLLAMA_HOST", $env:OLLAMA_HOST, "User")
    Write-Host "OLLAMA_HOST set to $env:OLLAMA_HOST (host Ollama)" -ForegroundColor Cyan
}
"""
    script = """# Setup-DevSandbox.ps1 - Full dev stack in Windows Sandbox (virtualization-mcp)
# Generated by virtualization-mcp backend (_get_dev_setup_script). Do not hand-edit
# the copy in assets/sandbox - regenerate via GET /api/v1/sandbox/dev-setup-script.
# Uses the shared lib\\Winget-Bootstrap.ps1 when present (same path as dev-infra),
# with an inline fallback for standalone -script downloads.

$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

# Wait for mapped folder + network to stabilize
Write-Host "Waiting for environment to initialize..." -ForegroundColor Cyan
Start-Sleep 5

$logPath = "$env:USERPROFILE\\Desktop\\dev-setup-ps.log"
Start-Transcript -Path $logPath -Append

# 1) Winget via shared library (dev-infra/consumer/naked-test use the same file).
$lib = Join-Path $PSScriptRoot 'lib\\Winget-Bootstrap.ps1'
if (Test-Path -LiteralPath $lib) {
    . $lib
    Ensure-WsbWingetAvailable
} else {
    Write-Host "Shared Winget-Bootstrap.ps1 not found - using inline fallback." -ForegroundColor Yellow
    $haveWinget = $false
    try {
        $null = (Get-Command winget -ErrorAction Stop)
        $haveWinget = $true
    } catch {}

    if (-not $haveWinget) {
        Write-Host "winget not found. Installing App Installer from GitHub..." -ForegroundColor Yellow
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls13
        $work = Join-Path $env:TEMP ('winget-bootstrap-' + [Guid]::NewGuid().ToString('N'))
        $null = New-Item -ItemType Directory -Path $work -Force
        $release = Invoke-RestMethod -Uri 'https://api.github.com/repos/microsoft/winget-cli/releases/latest' -UseBasicParsing
        $depsAsset = $null
        foreach ($a in $release.assets) { if ($a.name -eq 'DesktopAppInstaller_Dependencies.zip') { $depsAsset = $a; break } }
        if ($depsAsset) {
            Write-Host "Downloading dependencies (93 MB)..." -ForegroundColor Yellow
            $depsPath = Join-Path $work $depsAsset.name
            Invoke-WebRequest -Uri $depsAsset.browser_download_url -OutFile $depsPath -UseBasicParsing
            $depsDir = Join-Path $work 'deps'
            Expand-Archive -Path $depsPath -DestinationPath $depsDir -Force
            Get-ChildItem -Path $depsDir -Include '*.appx','*.msix','*.msixbundle' -Recurse | Sort-Object Name | ForEach-Object {
                try { Add-AppxPackage -Path $_.FullName -ErrorAction Stop } catch { Write-Host "  Skip: $($_.Name)" -ForegroundColor Yellow }
            }
        }
        foreach ($a in $release.assets) {
            if ($a.name -like 'Microsoft.DesktopAppInstaller_*.msixbundle') {
                Write-Host "Downloading App Installer..." -ForegroundColor Yellow
                $bundlePath = Join-Path $work $a.name
                Invoke-WebRequest -Uri $a.browser_download_url -OutFile $bundlePath -UseBasicParsing
                Add-AppxPackage -Path $bundlePath
                break
            }
        }
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path", "Machine") + ";" + [System.Environment]::GetEnvironmentVariable("Path", "User")
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            Write-Host "winget still not found after install." -ForegroundColor Red
            exit 1
        }
        Write-Host "winget installed successfully." -ForegroundColor Green
    }
}

function Repair-WsbDevPath {
    # Winget drops shims outside Machine/User PATH in the same session (notably
    # WinGet Links for uv/just, Python Scripts, npm roaming). Re-read the
    # registry first, then append well-known dirs that exist on disk.
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
    $extraPaths = @(
        (Join-Path $env:LOCALAPPDATA 'Microsoft\\WinGet\\Links'),
        (Join-Path $env:LOCALAPPDATA 'Microsoft\\WindowsApps'),
        (Join-Path $env:APPDATA 'npm'),
        'C:\\Program Files\\nodejs',
        'C:\\Program Files\\Git\\cmd',
        'C:\\Program Files\\Git\\bin',
        'C:\\Program Files\\Python312',
        'C:\\Program Files\\Python312\\Scripts',
        "$env:LOCALAPPDATA\\Programs\\Python\\Python312",
        "$env:LOCALAPPDATA\\Programs\\Python\\Python312\\Scripts",
        "$env:LOCALAPPDATA\\Programs\\Just",
        'C:\\Program Files\\Just',
        "$env:USERPROFILE\\.cargo\\bin"
    )
    foreach ($ep in $extraPaths) {
        if ((Test-Path -LiteralPath $ep) -and ($env:Path -notlike "*$ep*")) {
            $env:Path = "$ep;$($env:Path)"
        }
    }
}

# 2) Dev stack via winget (warn-and-continue per package; summary at the end).
# Install order is git/node/python first so npm/python resolve for post-steps.
Write-Host "Installing dev tools via winget..." -ForegroundColor Yellow
$wingetIds = {winget_ids_ps}
$failedWinget = @()
foreach ($wid in $wingetIds) {
    if (Get-Command Invoke-WsbWingetExe -ErrorAction SilentlyContinue) {
        try {
            Invoke-WsbWingetExe @('install', '-e', '--id', $wid, '--source', 'winget', '--accept-source-agreements', '--accept-package-agreements', '--disable-interactivity')
        } catch {
            Write-Host "winget $wid failed - continuing. ($($_.Exception.Message))" -ForegroundColor Yellow
            $failedWinget += $wid
        }
    } else {
        $wingetArgs = @("install", "-e", "--id", $wid, "--source", "winget", "--accept-package-agreements", "--accept-source-agreements")
        & winget @wingetArgs
        if ($LASTEXITCODE -ne 0) { Write-Host "winget $wid failed - continuing." -ForegroundColor Yellow; $failedWinget += $wid }
    }
    Repair-WsbDevPath
}
if ($failedWinget.Count -gt 0) { Write-Host ("winget failures: " + ($failedWinget -join ", ")) -ForegroundColor Yellow }

# 3) Repair PATH so uv/npm/python/just resolve in THIS session (no reopen needed).
if (Get-Command Sync-WsbPathFromRegistry -ErrorAction SilentlyContinue) { Sync-WsbPathFromRegistry }
Repair-WsbDevPath
{pip_block}
{claude_block}
{openclaw_block}
{opencode_block}
{openfang_block}
{rustdesk_block}
{robofang_block}
{ollama_block}
if (Get-Command Sync-WsbPathFromRegistry -ErrorAction SilentlyContinue) { Sync-WsbPathFromRegistry }
Repair-WsbDevPath

# 4) Verify: these MUST resolve or the naked-pc start.bat chain fails downstream.
Write-Host "Verify versions..." -ForegroundColor Cyan
$missing = @()
foreach ($c in @('git', 'node', 'npm', 'python', 'uv', 'just')) {
    if (Get-Command $c -ErrorAction SilentlyContinue) {
        try { $verOut = & (Get-Command $c -ErrorAction Stop).Source @('--version') 2>&1 } catch { $verOut = '(failed to read version)' }
        $firstLine = $verOut
        if ($verOut -is [System.Array]) { $firstLine = $verOut[0] }
        Write-Host ("OK  {0} -> {1}" -f $c, $firstLine) -ForegroundColor Green
    } else {
        Write-Host ("MISSING on PATH: {0}" -f $c) -ForegroundColor Yellow
        $missing += $c
    }
}
if ($missing.Count -gt 0) { Write-Host ("Missing tools will break start.bat: " + ($missing -join ", ") + ". Open a NEW PowerShell window and re-check before filing.") -ForegroundColor Yellow }
Write-Host "Full dev setup complete." -ForegroundColor Green
Stop-Transcript
"""
    # Plain (non-f) template: splice the blocks explicitly. An f-string would
    # require doubling every PowerShell brace in the template.
    for _key, _val in (
        ("winget_ids_ps", winget_ids_ps),
        ("pip_block", pip_block),
        ("claude_block", claude_block),
        ("openclaw_block", openclaw_block),
        ("opencode_block", opencode_block),
        ("openfang_block", openfang_block),
        ("rustdesk_block", rustdesk_block),
        ("robofang_block", robofang_block),
        ("ollama_block", ollama_block),
    ):
        script = script.replace("{" + _key + "}", _val)
    return script


def _build_sandbox_xml_dev_setup(
    host_folder: str, memory_mb: int = 4096, vgpu: bool = True, networking: bool = True
) -> str:
    """WSB: map assets/sandbox to C:\\Assets, run Run-DevSetup.cmd at logon.

    Microsoft samples put MappedFolders before LogonCommand. Using a .cmd launcher
    (rather than calling powershell -File directly) adds a startup delay for the
    mapped folder to stabilize and captures all output to Desktop/dev-setup.log.
    """
    import xml.sax.saxutils as sax

    host_escaped = sax.escape(host_folder)
    cmd_escaped = sax.escape(r"C:\Assets\Run-DevSetup.cmd")
    return f"""<Configuration>
<MappedFolders>
<MappedFolder>
<HostFolder>{host_escaped}</HostFolder>
<SandboxFolder>C:\\Assets</SandboxFolder>
<ReadOnly>false</ReadOnly>
</MappedFolder>
</MappedFolders>
<VGpu>{"Enable" if vgpu else "Disable"}</VGpu>
<Networking>{"Enable" if networking else "Disable"}</Networking>
<MemoryInMB>{memory_mb}</MemoryInMB>
<LogonCommand>
<Command>{cmd_escaped}</Command>
</LogonCommand>
</Configuration>"""


def _build_sandbox_xml_dev_infra(
    host_folder: str, memory_mb: int = 8192, vgpu: bool = True, networking: bool = True
) -> str:
    import xml.sax.saxutils as sax

    host_escaped = sax.escape(host_folder)
    cmd_escaped = sax.escape(r"C:\Assets\Run-DevInfra.cmd")
    return f"""<Configuration>
<MappedFolders>
<MappedFolder>
<HostFolder>{host_escaped}</HostFolder>
<SandboxFolder>C:\\Assets</SandboxFolder>
<ReadOnly>false</ReadOnly>
</MappedFolder>
</MappedFolders>
<VGpu>{"Enable" if vgpu else "Disable"}</VGpu>
<Networking>{"Enable" if networking else "Disable"}</Networking>
<MemoryInMB>{memory_mb}</MemoryInMB>
<LogonCommand>
<Command>{cmd_escaped}</Command>
</LogonCommand>
</Configuration>"""


def _build_sandbox_xml_consumer(
    host_folder: str,
    memory_mb: int = 8192,
    vgpu: bool = True,
    networking: bool = True,
    install_claude_desktop: bool = False,
) -> str:
    """WSB: nearly-naked install test — winget bootstrap only, optional Claude MSIX fixture."""
    import xml.sax.saxutils as sax

    host_escaped = sax.escape(host_folder)
    if install_claude_desktop:
        cmd_raw = r'cmd.exe /c "set CONSUMER_INSTALL_CLAUDE=1&& C:\Assets\Run-Consumer.cmd"'
    else:
        cmd_raw = r"C:\Assets\Run-Consumer.cmd"
    cmd_escaped = sax.escape(cmd_raw)
    return f"""<Configuration>
<MappedFolders>
<MappedFolder>
<HostFolder>{host_escaped}</HostFolder>
<SandboxFolder>C:\\Assets</SandboxFolder>
<ReadOnly>false</ReadOnly>
</MappedFolder>
</MappedFolders>
<VGpu>{"Enable" if vgpu else "Disable"}</VGpu>
<Networking>{"Enable" if networking else "Disable"}</Networking>
<MemoryInMB>{memory_mb}</MemoryInMB>
<LogonCommand>
<Command>{cmd_escaped}</Command>
</LogonCommand>
</Configuration>"""


# Models
class SandboxLaunchRequest(BaseModel):
    name: str
    config_xml: str
    full_dev_setup: bool | None = None
    dev_infra_setup: bool | None = None  # maps assets/sandbox, runs Setup-DevInfraSandbox.ps1 (no offline msix zip)
    consumer_setup: bool | None = None  # nearly naked: winget bootstrap only; optional Claude fixture
    consumer_install_claude: bool | None = None
    assets_folder: str | None = None
    dev_tools: list[str] | None = None
    memory_in_mb: int | None = 4096
    vgpu: bool | None = True
    networking: bool | None = True
    airgap: bool | None = None  # if True: networking disabled (OpenClaw 100% safe, no egress)
    use_host_ollama: bool | None = None  # if True: set OLLAMA_HOST to host gateway so sandbox can use host Ollama


class VMCreateRequest(BaseModel):
    name: str
    template: str = "ubuntu-dev"
    memory_mb: int | None = None
    disk_gb: int | None = None
    cpus: int | None = None
    iso_path: str | None = None  # optional ISO from assets/vbox for first-boot install
    provider: str = "virtualbox"  # "virtualbox", "hyperv", or "vmware"
    network_mode: str | None = None  # nat, bridged, hostonly, intnet (default from template)
    unattended: bool | None = None  # if True, inject autoinstall/autounattend


class AttachIsoRequest(BaseModel):
    iso_path: str


class VMSnapshotRequest(BaseModel):
    snapshot_name: str
    description: str = ""


class ChatRequest(BaseModel):
    message: str
    history: list[dict[str, str]] = []
    model: str | None = None
    personality: str | None = None
    custom_prompt: str = ""
    session_id: str | None = None


class RefinePromptRequest(BaseModel):
    prompt: str
    model: str | None = None


class VrdeRequest(BaseModel):
    enabled: bool = True
    port: int | None = None


class ToolCallRequest(BaseModel):
    name: str
    arguments: dict[str, Any] = {}


# ── Template / Network / Unattended Models ─────────────────────────────────


class TemplateUpdateRequest(BaseModel):
    name: str  # new template name (rename key)
    config: dict[str, Any]  # full template config


class VmNetworkRequest(BaseModel):
    adapter: int = 1
    mode: str = "nat"  # nat, bridged, hostonly, intnet, natnetwork, none
    host_only_if: str | None = None
    bridged_if: str | None = None
    intnet_name: str | None = None
    port_forwarding: list[dict[str, Any]] | None = None


class VmPortForwardRequest(BaseModel):
    name: str = "rule1"
    protocol: str = "tcp"  # tcp or udp
    host_port: int
    guest_port: int


class UnattendedRequest(BaseModel):
    os_type: str = "ubuntu"  # ubuntu or windows
    hostname: str = "vm"
    username: str = "user"
    password: str = "password"
    timezone: str = "Europe/Vienna"
    dev_tools: list[str] | None = None  # dev tool keys (python, git, node, etc.)
    use_host_ollama: bool = False  # set OLLAMA_HOST to host gateway


# ── Template Storage ─────────────────────────────────────────────────────


TEMPLATES_FILE = os.path.join(os.path.dirname(KEYS_FILE), "templates.json")


def _load_templates() -> dict[str, Any]:
    """Load user-created VM templates from JSON."""
    try:
        if os.path.isfile(TEMPLATES_FILE):
            with open(TEMPLATES_FILE) as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"Ignoring unreadable templates file {TEMPLATES_FILE}: {e}")
    return {}


def _save_templates(data: dict[str, Any]) -> None:
    """Save user-created VM templates to JSON."""
    os.makedirs(os.path.dirname(TEMPLATES_FILE), exist_ok=True)
    with open(TEMPLATES_FILE, "w") as f:
        json.dump(data, f, indent=2)


# API Endpoints
@app.get("/health")
async def health_root():
    """Simple health for start.ps1 wait."""
    return {"status": "ok"}


@app.get("/api/v1/health")
async def health_check():
    return {
        "status": "healthy",
        "mcp_connected": mcp is not None,
        "service_manager": service_manager is not None,
    }


@app.get("/api/v1/diagnostics")
async def diagnostics():
    """Full diagnostics for CUA-NSIS smoke testing: tool list, system info, errors."""
    tools: list[str] = []
    errors: list[str] = []
    try:
        if mcp is not None:
            tools = sorted({t.name for t in await mcp.list_tools()})
    except Exception as e:
        errors.append(f"mcp.list_tools failed: {e}")
    system: dict = {}
    try:
        if service_manager is not None:
            system = await asyncio.to_thread(service_manager.vm_service.get_system_info) or {}
    except Exception as e:
        errors.append(f"system info failed: {e}")
    return {
        "status": "ok" if not errors else "degraded",
        "tools": tools,
        "tool_count": len(tools),
        "system": system,
        "errors": errors,
    }


@app.post("/api/shutdown")
async def shutdown():
    """Orderly exit for fleet launcher restarts (respond 200, then exit)."""
    import threading
    import time

    def _exit() -> None:
        time.sleep(0.5)
        os._exit(0)

    threading.Thread(target=_exit, daemon=True).start()
    return {"status": "shutting down"}


# ── Metrics history ring for the dashboard chart (frontend polls every 15s) ──
_METRICS_HISTORY: Any = None


def _metrics_ring():
    global _METRICS_HISTORY
    if _METRICS_HISTORY is None:
        from collections import deque

        _METRICS_HISTORY = deque(maxlen=20)
    return _METRICS_HISTORY


@app.get("/api/v1/metrics/history")
async def metrics_history():
    """Last ~5 min of host CPU/memory for the dashboard AreaChart.

    Never 500s: without psutil (or on error) returns an empty history and
    the chart simply renders flat, as documented in the help page.
    """
    try:
        import datetime as _dt

        import psutil

        ring = _metrics_ring()
        ring.append(
            {
                "time": _dt.datetime.now().strftime("%H:%M:%S"),
                "cpu": round(float(psutil.cpu_percent(interval=None)), 1),
                "memory": round(float(psutil.virtual_memory().percent), 1),
            }
        )
        return {"history": list(ring)}
    except Exception as e:
        logger.warning(f"metrics/history unavailable: {e}")
        return {"history": []}


@app.get("/api/v1/dashboard")
async def dashboard():
    """Aggregated dashboard data: host info, VMs, VBox status, sandbox."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="Service not available")
    try:
        host_info = await asyncio.to_thread(service_manager.vm_service.get_system_info)
        vbox_status = {"version": host_info.get("virtualbox", {}).get("version", "")} if host_info else {}
        # Get VMs
        vms = []
        try:
            vms_result = await asyncio.to_thread(service_manager.vm_service.list_vms, details=False)
            vms = (
                vms_result
                if isinstance(vms_result, list)
                else vms_result.get("vms", [])
                if isinstance(vms_result, dict)
                else []
            )
        except Exception as e:
            logger.debug(f"Dashboard VM list best-effort failed: {e}")
            vms = []
        running = sum(1 for v in vms if v.get("state") == "running")
        stopped = sum(1 for v in vms if v.get("state") == "poweroff")
        paused = sum(1 for v in vms if v.get("state") == "paused")
        return {
            "host": host_info or {},
            "vms": {"total": len(vms), "running": running, "stopped": stopped, "paused": paused, "list": vms[:10]},
            "virtualbox": vbox_status or {},
        }
    except Exception as e:
        logger.error("Dashboard aggregation error: %s", e)
        raise HTTPException(status_code=500, detail=str(e)) from e


# ── API Key Management ─────────────────────────────────────────────────────────


def _load_keys() -> dict[str, str]:
    """Load saved API keys from keys.json."""
    try:
        if os.path.isfile(KEYS_FILE):
            with open(KEYS_FILE) as f:
                return json.load(f)
    except Exception as e:
        logger.warning(f"Ignoring unreadable keys file {KEYS_FILE}: {e}")
    return {}


def _save_keys(keys: dict[str, str]) -> None:
    """Save API keys to keys.json."""
    os.makedirs(os.path.dirname(KEYS_FILE), exist_ok=True)
    with open(KEYS_FILE, "w") as f:
        json.dump(keys, f, indent=2)


def _mask_key(key: str) -> str:
    """Return masked key showing first 8 + last 4 chars."""
    if len(key) < 16:
        return key[:4] + "..." + key[-4:] if len(key) > 8 else "****"
    return key[:8] + "..." + key[-4:]


KEY_DEFINITIONS = [
    {"id": "DEEPSEEK_API_KEY", "label": "DeepSeek", "link": "https://platform.deepseek.com/api_keys"},
    {"id": "ANTHROPIC_API_KEY", "label": "Anthropic (Claude)", "link": "https://console.anthropic.com/settings/keys"},
    {"id": "GOOGLE_API_KEY", "label": "Google (Gemini)", "link": "https://aistudio.google.com/app/apikey"},
    {"id": "OPENAI_API_KEY", "label": "OpenAI", "link": "https://platform.openai.com/api-keys"},
]


class ApiKeysRequest(BaseModel):
    keys: dict[str, str]  # full key values to save


class ApiKeysResponse(BaseModel):
    keys: dict[str, str]  # masked key values for display


@app.get("/api/v1/settings/keys")
async def get_api_keys():
    """Return masked API keys for display."""
    saved = _load_keys()
    masked = {}
    for kd in KEY_DEFINITIONS:
        kid = kd["id"]
        val = saved.get(kid) or os.environ.get(kid, "")
        masked[kid] = _mask_key(val) if val else ""
    return {"keys": masked, "definitions": KEY_DEFINITIONS}


@app.post("/api/v1/settings/keys")
async def set_api_keys(request: ApiKeysRequest):
    """Save API keys. Also sets them in os.environ for the current process."""
    current = _load_keys()
    for kid, val in request.keys.items():
        if val:
            current[kid] = val
            os.environ[kid] = val  # live update for this process
        else:
            current.pop(kid, None)
            os.environ.pop(kid, None)
    _save_keys(current)
    # Return masked
    masked = {k: _mask_key(v) if v else "" for k, v in current.items()}
    return {"keys": masked, "definitions": KEY_DEFINITIONS, "saved": True}


# ── Proxmox Settings ─────────────────────────────────────────────────────────


PROXMOX_KEYS_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
    "virtualization-mcp",
    "proxmox_config.json",
)
os.makedirs(os.path.dirname(PROXMOX_KEYS_FILE), exist_ok=True)


def _load_proxmox_config() -> dict:
    try:
        with open(PROXMOX_KEYS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_proxmox_config(cfg: dict) -> None:
    with open(PROXMOX_KEYS_FILE, "w") as f:
        json.dump(cfg, f)


class ProxmoxConfigRequest(BaseModel):
    host: str = ""
    user: str = "root@pam"
    password: str = ""
    node: str | None = None


@app.get("/api/v1/settings/proxmox")
async def get_proxmox_config():
    """Return saved Proxmox config (password masked)."""
    cfg = _load_proxmox_config()
    return {
        "host": cfg.get("host", ""),
        "user": cfg.get("user", "root@pam"),
        "node": cfg.get("node", ""),
        "configured": bool(cfg.get("host")),
    }


@app.post("/api/v1/settings/proxmox")
async def set_proxmox_config(request: ProxmoxConfigRequest):
    """Save Proxmox config and set env vars for the current process."""
    cfg = {
        "host": request.host,
        "user": request.user,
        "password": request.password,
        "node": request.node or "",
    }
    _save_proxmox_config(cfg)
    # Set env vars for live use
    if request.host:
        os.environ["PROXMOX_HOST"] = request.host
        os.environ["PROXMOX_USER"] = request.user
        os.environ["PROXMOX_PASSWORD"] = request.password
        if request.node:
            os.environ["PROXMOX_NODE"] = request.node
    return {"success": True, "message": "Proxmox config saved"}


@app.post("/api/v1/settings/proxmox/test")
async def test_proxmox_connection(request: ProxmoxConfigRequest):
    """Test connectivity to a Proxmox host with given credentials."""
    if not request.host:
        return {"success": False, "message": "Host is required"}
    try:
        from virtualization_mcp.services.proxmox_manager import ProxmoxManager

        pm = ProxmoxManager(
            host=request.host,
            user=request.user,
            password=request.password,
            node=request.node or None,
        )
        pm.authenticate()
        nodes = pm._request("GET", "nodes")
        node_count = len(nodes) if isinstance(nodes, list) else 1
        vms = pm.list_vms()
        return {
            "success": True,
            "message": f"Connected to {request.host} ({node_count} node(s), {len(vms)} VMs)",
        }
    except Exception as e:
        return {"success": False, "message": str(e)}


# ── LLM Provider Discovery ────────────────────────────────────────────────────


async def _check_ollama(endpoint: str) -> dict:
    """Check if Ollama is reachable and return its version + models."""
    import json as _json

    try:
        import urllib.request as _req

        r = await asyncio.to_thread(_req.urlopen, f"{endpoint}/api/version", timeout=3)
        version_data = _json.loads(r.read())
        r2 = await asyncio.to_thread(_req.urlopen, f"{endpoint}/api/tags", timeout=5)
        tags_data = _json.loads(r2.read())
        models = [{"name": m["name"], "size": m.get("size", 0)} for m in tags_data.get("models", [])]
        return {"available": True, "version": version_data.get("version", ""), "models": models}
    except Exception as e:
        return {"available": False, "error": str(e), "models": []}


async def _check_lm_studio(endpoint: str) -> dict:
    """Check if LM Studio is reachable and return its loaded models."""
    import json as _json

    try:
        import urllib.request as _req

        r = await asyncio.to_thread(_req.urlopen, f"{endpoint}/v1/models", timeout=3)
        data = _json.loads(r.read())
        models = [{"name": m["id"], "size": m.get("owned_by", "")} for m in data.get("data", [])]
        return {"available": True, "version": "LM Studio", "models": models}
    except Exception as e:
        return {"available": False, "error": str(e), "models": []}


@app.get("/api/v1/settings/llm/providers")
async def llm_providers():
    """Check default Ollama and LM Studio endpoints, and check API keys for cloud providers."""
    ollama, lm = await asyncio.gather(
        _check_ollama("http://localhost:11434"),
        _check_lm_studio("http://localhost:1234"),
        return_exceptions=True,
    )
    if isinstance(ollama, Exception):
        ollama = {"available": False, "error": str(ollama), "models": []}
    if isinstance(lm, Exception):
        lm = {"available": False, "error": str(lm), "models": []}

    saved_keys = _load_keys()

    def has_key(name: str) -> bool:
        return bool(saved_keys.get(name) or os.environ.get(name))

    openai = {
        "available": has_key("OPENAI_API_KEY"),
        "version": "Cloud API",
        "models": [{"name": "gpt-4o-mini", "size": ""}, {"name": "gpt-4o", "size": ""}],
    }
    deepseek = {
        "available": has_key("DEEPSEEK_API_KEY"),
        "version": "DeepSeek API",
        "models": [{"name": "deepseek-flash", "size": ""}],
    }
    anthropic = {
        "available": has_key("ANTHROPIC_API_KEY"),
        "version": "Anthropic API",
        "models": [{"name": "claude-3-5-sonnet-latest", "size": ""}, {"name": "claude-3-5-haiku-latest", "size": ""}],
    }
    gemini = {
        "available": has_key("GOOGLE_API_KEY"),
        "version": "Gemini API",
        "models": [{"name": "gemini-3.5-flash", "size": ""}, {"name": "gemini-1.5-pro", "size": ""}],
    }

    return {
        "ollama": ollama,
        "lm_studio": lm,
        "openai": openai,
        "deepseek": deepseek,
        "anthropic": anthropic,
        "gemini": gemini,
    }


@app.get("/api/v1/settings/llm/models")
async def llm_models(endpoint: str = "", provider: str = ""):
    """List models from a specific LLM provider endpoint."""
    if not provider:
        if "api.openai.com" in endpoint or "openai" in endpoint:
            provider = "openai"
        elif "deepseek" in endpoint:
            provider = "deepseek"
        elif "anthropic" in endpoint:
            provider = "anthropic"
        elif "googleapis.com" in endpoint:
            provider = "gemini"
        else:
            provider = "ollama" if "11434" in endpoint else "lm_studio"

    if provider == "openai":
        return {
            "available": True,
            "version": "Cloud API",
            "models": [{"name": "gpt-4o-mini", "size": ""}, {"name": "gpt-4o", "size": ""}],
        }
    if provider == "deepseek":
        return {
            "available": True,
            "version": "DeepSeek API",
            "models": [{"name": "deepseek-flash", "size": ""}],
        }
    if provider == "anthropic":
        return {
            "available": True,
            "version": "Anthropic API",
            "models": [
                {"name": "claude-3-5-sonnet-latest", "size": ""},
                {"name": "claude-3-5-haiku-latest", "size": ""},
            ],
        }
    if provider == "gemini":
        return {
            "available": True,
            "version": "Gemini API",
            "models": [{"name": "gemini-3.5-flash", "size": ""}, {"name": "gemini-1.5-pro", "size": ""}],
        }
    if provider == "ollama":
        return await _check_ollama(endpoint or "http://localhost:11434")
    return await _check_lm_studio(endpoint or "http://localhost:1234")


# ── Local LLM Settings, Logs, and Help ─────────────────────────────────────────

LLM_SETTINGS_FILE = os.path.join(os.path.dirname(KEYS_FILE), "llm_settings.json")


class LlmSettingsRequest(BaseModel):
    provider: str = "ollama"
    endpoint: str = "http://localhost:11434"
    model: str = "gemma4:e4b"
    gpu_accel: bool = True


def _load_llm_settings() -> dict[str, Any]:
    """Load saved LLM settings from llm_settings.json."""
    try:
        if os.path.isfile(LLM_SETTINGS_FILE):
            with open(LLM_SETTINGS_FILE, encoding="utf-8") as f:
                data = json.load(f)
                provider = data.get("provider", "ollama")
                endpoint = data.get("endpoint", "")

                # Auto-correct mismatched default ports
                if provider == "lm_studio" and "11434" in endpoint:
                    data["endpoint"] = endpoint.replace("11434", "1234")
                elif provider == "ollama" and "1234" in endpoint:
                    data["endpoint"] = endpoint.replace("1234", "11434")
                elif provider == "openai" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
                    data["endpoint"] = "https://api.openai.com/v1"
                elif provider == "deepseek" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
                    data["endpoint"] = "https://api.deepseek.com/v1"
                elif provider == "anthropic" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
                    data["endpoint"] = "https://api.anthropic.com/v1"
                elif provider == "gemini" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
                    data["endpoint"] = "https://generativelanguage.googleapis.com"
                elif not endpoint:
                    if provider == "ollama":
                        data["endpoint"] = "http://localhost:11434"
                    elif provider == "lm_studio":
                        data["endpoint"] = "http://localhost:1234"

                return data
    except Exception as e:
        logger.debug(f"LLM settings load best-effort failed, using defaults: {e}")
    return {
        "provider": "ollama",
        "endpoint": "http://localhost:11434",
        "model": "gemma4:e4b",
        "gpu_accel": True,
    }


def _save_llm_settings(settings: dict[str, Any]) -> None:
    """Save LLM settings to llm_settings.json."""
    os.makedirs(os.path.dirname(LLM_SETTINGS_FILE), exist_ok=True)
    with open(LLM_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


@app.get("/api/v1/settings/llm")
async def get_llm_settings():
    """Get the saved LLM configuration."""
    return _load_llm_settings()


@app.post("/api/v1/settings/llm")
async def set_llm_settings(request: LlmSettingsRequest):
    """Save LLM configuration."""
    data = request.dict()
    provider = data.get("provider", "ollama")
    endpoint = data.get("endpoint", "")

    # Auto-correct mismatched default ports on save
    if provider == "lm_studio" and "11434" in endpoint:
        data["endpoint"] = endpoint.replace("11434", "1234")
    elif provider == "ollama" and "1234" in endpoint:
        data["endpoint"] = endpoint.replace("1234", "11434")
    elif provider == "openai" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
        data["endpoint"] = "https://api.openai.com/v1"
    elif provider == "deepseek" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
        data["endpoint"] = "https://api.deepseek.com/v1"
    elif provider == "anthropic" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
        data["endpoint"] = "https://api.anthropic.com/v1"
    elif provider == "gemini" and ("1234" in endpoint or "11434" in endpoint or not endpoint):
        data["endpoint"] = "https://generativelanguage.googleapis.com"

    _save_llm_settings(data)
    return {"success": True, "settings": data}


# ── /api/llm/* provider CRUD + proxy (contract: frontend src/api/llm.ts) ──

LLM_PROVIDERS_FILE = os.path.join(os.path.dirname(KEYS_FILE), "llm_providers.json")

_LLM_DEFAULT_PROVIDERS = [
    {
        "id": "ollama-local",
        "name": "Ollama (Local)",
        "type": "ollama",
        "baseUrl": "http://localhost:11434",
        "apiKey": "",
        "enabled": True,
        "defaultModel": "",
    },
    {
        "id": "lmstudio-local",
        "name": "LM Studio (Local)",
        "type": "lmstudio",
        "baseUrl": "http://localhost:1234",
        "apiKey": "",
        "enabled": False,
        "defaultModel": "",
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "type": "openai",
        "baseUrl": "https://api.openai.com/v1",
        "apiKey": "",
        "enabled": False,
        "defaultModel": "",
    },
    {
        "id": "anthropic",
        "name": "Anthropic",
        "type": "anthropic",
        "baseUrl": "https://api.anthropic.com",
        "apiKey": "",
        "enabled": False,
        "defaultModel": "",
    },
]


class LLMProviderConfig(BaseModel):
    id: str
    name: str = ""
    type: str = "ollama"
    baseUrl: str = "http://localhost:11434"
    apiKey: str = ""
    enabled: bool = True
    defaultModel: str = ""


class LLMChatRequest(BaseModel):
    provider: LLMProviderConfig
    model: str = ""
    messages: list = []


def _load_llm_providers() -> list:
    """Load saved providers, seeding defaults on first run."""
    try:
        if os.path.isfile(LLM_PROVIDERS_FILE):
            with open(LLM_PROVIDERS_FILE, encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    return data
    except Exception as e:
        logger.warning(f"Could not load LLM providers: {e}")
    return [dict(p) for p in _LLM_DEFAULT_PROVIDERS]


def _save_llm_providers(providers: list) -> None:
    os.makedirs(os.path.dirname(LLM_PROVIDERS_FILE), exist_ok=True)
    with open(LLM_PROVIDERS_FILE, "w", encoding="utf-8") as f:
        json.dump(providers, f, indent=2)


def _llm_http(
    method: str, url: str, headers: dict | None = None, payload: dict | None = None, timeout: int = 10
) -> tuple[int, Any]:
    """Blocking JSON HTTP helper (callers run it in a thread)."""
    import urllib.request as _req

    body = json.dumps(payload).encode() if payload is not None else None
    req = _req.Request(url, data=body, headers=headers or {}, method=method)
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    with _req.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "{}")


def _probe_llm_provider(p: dict) -> dict:
    """Test reachability for one provider config. Returns {success, message}."""
    ptype = (p.get("type") or "ollama").lower()
    base = (p.get("baseUrl") or "").rstrip("/")
    key = p.get("apiKey") or ""
    try:
        if ptype == "ollama":
            _llm_http("GET", f"{base}/api/version", timeout=8)
            return {"success": True, "message": f"Ollama reachable at {base}"}
        if ptype in ("lmstudio", "openai"):
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            _llm_http("GET", f"{base}/v1/models", headers=headers, timeout=8)
            return {"success": True, "message": f"{ptype} endpoint reachable at {base}"}
        if ptype == "anthropic":
            if not key:
                return {"success": False, "message": "Anthropic needs an API key"}
            _llm_http(
                "GET",
                "https://api.anthropic.com/v1/models",
                headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
                timeout=8,
            )
            return {"success": True, "message": "Anthropic API reachable"}
        return {"success": False, "message": f"Unknown provider type '{ptype}'"}
    except Exception as e:
        return {"success": False, "message": str(e)}


def _list_llm_models(p: dict) -> list:
    """List models for one provider config, normalized to LLMModel shape."""
    ptype = (p.get("type") or "ollama").lower()
    base = (p.get("baseUrl") or "").rstrip("/")
    key = p.get("apiKey") or ""
    if ptype == "ollama":
        _, data = _llm_http("GET", f"{base}/api/tags", timeout=10)
        return [
            {
                "id": m.get("name", ""),
                "name": m.get("name", ""),
                "provider": "ollama",
                "contextLength": (m.get("details") or {}).get("context_length"),
                "capabilities": ["chat", "completion"],
            }
            for m in data.get("models", [])
        ]
    if ptype in ("lmstudio", "openai"):
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        _, data = _llm_http("GET", f"{base}/v1/models", headers=headers, timeout=10)
        models = data.get("data", []) if isinstance(data, dict) else []
        if ptype == "openai":
            models = [m for m in models if "gpt" in m.get("id", "")]
        return [
            {"id": m.get("id", ""), "name": m.get("id", ""), "provider": ptype, "capabilities": ["chat", "completion"]}
            for m in models
        ]
    if ptype == "anthropic":
        if not key:
            raise HTTPException(status_code=400, detail="Anthropic needs an API key")
        _, data = _llm_http(
            "GET",
            "https://api.anthropic.com/v1/models",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01"},
            timeout=10,
        )
        return [
            {
                "id": m.get("id", ""),
                "name": m.get("display_name", m.get("id", "")),
                "provider": "anthropic",
                "capabilities": ["chat", "completion"],
            }
            for m in data.get("data", [])
        ]
    raise HTTPException(status_code=400, detail=f"Unknown provider type '{ptype}'")


@app.get("/api/llm/providers")
async def llm_provider_list():
    """List saved LLM providers (frontend api/llm.ts fetchProviders)."""
    return _load_llm_providers()


@app.post("/api/llm/providers")
async def llm_provider_save(provider: LLMProviderConfig):
    """Create or update one provider by id (frontend saveProvider)."""
    providers = _load_llm_providers()
    data = {
        "id": provider.id,
        "name": provider.name,
        "type": provider.type,
        "baseUrl": provider.baseUrl,
        "apiKey": provider.apiKey,
        "enabled": provider.enabled,
        "defaultModel": provider.defaultModel,
    }
    for i, p in enumerate(providers):
        if p.get("id") == data["id"]:
            providers[i] = data
            break
    else:
        providers.append(data)
    _save_llm_providers(providers)
    return {"success": True, "provider": data}


@app.delete("/api/llm/providers/{provider_id}")
async def llm_provider_delete(provider_id: str):
    """Delete one provider by id (frontend deleteProvider)."""
    providers = _load_llm_providers()
    kept = [p for p in providers if p.get("id") != provider_id]
    if len(kept) == len(providers):
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")
    _save_llm_providers(kept)
    return {"success": True, "id": provider_id}


@app.post("/api/llm/providers/test")
async def llm_provider_test(provider: LLMProviderConfig):
    """Probe one provider config (frontend testProvider)."""
    data = {
        "id": provider.id,
        "name": provider.name,
        "type": provider.type,
        "baseUrl": provider.baseUrl,
        "apiKey": provider.apiKey,
        "enabled": provider.enabled,
        "defaultModel": provider.defaultModel,
    }
    return await asyncio.to_thread(_probe_llm_provider, data)


@app.post("/api/llm/models")
async def llm_provider_models(provider: LLMProviderConfig):
    """List models for one provider config (frontend fetchModels)."""
    data = {
        "id": provider.id,
        "name": provider.name,
        "type": provider.type,
        "baseUrl": provider.baseUrl,
        "apiKey": provider.apiKey,
        "enabled": provider.enabled,
        "defaultModel": provider.defaultModel,
    }
    try:
        return await asyncio.to_thread(_list_llm_models, data)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@app.post("/api/llm/chat")
async def llm_chat(request: LLMChatRequest):
    """Chat completion via one provider config (frontend sendChatMessage)."""
    p = request.provider
    ptype = (p.type or "ollama").lower()
    base = (p.baseUrl or "").rstrip("/")
    key = p.apiKey or ""
    model = request.model or p.defaultModel or ""
    try:
        if ptype == "ollama":
            if not model:
                raise HTTPException(status_code=400, detail="No model specified")
            _, data = await asyncio.to_thread(
                _llm_http,
                "POST",
                f"{base}/api/chat",
                None,
                {"model": model, "messages": request.messages, "stream": False},
                180,
            )
            text = (data.get("message") or {}).get("content", "")
            return {"content": text}
        if ptype in ("lmstudio", "openai"):
            if not model:
                raise HTTPException(status_code=400, detail="No model specified")
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            _, data = await asyncio.to_thread(
                _llm_http,
                "POST",
                f"{base}/chat/completions",
                headers,
                {"model": model, "messages": request.messages},
                180,
            )
            choices = data.get("choices", [])
            text = choices[0].get("message", {}).get("content", "") if choices else ""
            return {"content": text}
        if ptype == "anthropic":
            if not key:
                raise HTTPException(status_code=400, detail="Anthropic needs an API key")
            if not model:
                raise HTTPException(status_code=400, detail="No model specified")
            _, data = await asyncio.to_thread(
                _llm_http,
                "POST",
                "https://api.anthropic.com/v1/messages",
                {"x-api-key": key, "anthropic-version": "2023-06-01"},
                {"model": model, "max_tokens": 1024, "messages": request.messages},
                180,
            )
            blocks = data.get("content", [])
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
            return {"content": text}
        raise HTTPException(status_code=400, detail=f"Unknown provider type '{ptype}'")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e)) from e


@app.get("/api/v1/logs")
async def get_logs(file: str = "", limit: int = 200, level: str = "all", search: str = ""):
    """Read application logs with search and level filters."""
    logs_dir = os.path.join(_repo_root, "logs")
    if not os.path.exists(logs_dir):
        return {"files": [], "current_file": "", "lines": [], "error": "Logs directory not found"}

    files = [f for f in os.listdir(logs_dir) if f.endswith(".log")]
    files.sort()

    if not files:
        return {"files": [], "current_file": "", "lines": []}

    if not file or file not in files:
        if "virtualization-mcp.log" in files:
            file = "virtualization-mcp.log"
        else:
            file = files[-1]

    file_path = os.path.join(logs_dir, file)
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=400, detail="Log file does not exist")

    matching_lines = []
    search_lower = search.lower().strip() if search else ""
    level_upper = level.upper().strip() if level and level != "all" else ""

    try:
        with open(file_path, encoding="utf-8", errors="ignore") as f:
            all_lines = f.readlines()

        for line in reversed(all_lines):
            line_strip = line.strip()
            if not line_strip:
                continue

            if level_upper and level_upper not in line_strip.upper():
                continue

            if search_lower and search_lower not in line_strip.lower():
                continue

            matching_lines.append(line_strip)
            if len(matching_lines) >= limit:
                break

        matching_lines.reverse()
    except Exception as e:
        logger.error("Error reading log file %s: %s", file, e)
        raise HTTPException(status_code=500, detail=str(e)) from e

    return {
        "files": files,
        "current_file": file,
        "lines": matching_lines,
    }


@app.get("/api/v1/help")
async def get_help():
    """Return FAQ and troubleshooting documentation."""
    return {
        "faqs": [
            {
                "question": "How do I launch a Windows Sandbox?",
                "answer": "Navigate to the 'Windows Sandbox' page, select your configuration preset, and click 'Launch Sandbox'. The backend will generate a temporary .wsb configuration file and execute it.",
                "category": "Sandbox",
            },
            {
                "question": "Can I run VirtualBox VMs headlessly?",
                "answer": "Yes. Start/stop controls on the VirtualBox page manage VMs in headless or standard GUI mode depending on global VirtualBox settings.",
                "category": "VirtualBox",
            },
            {
                "question": "Why does creating Hyper-V VMs fail?",
                "answer": "This is usually caused by insufficient permissions to manage Hyper-V. Ensure the virtualization backend is running with Administrator privileges, or that your user account is in the 'Hyper-V Administrators' local group.",
                "category": "Hyper-V",
            },
            {
                "question": "How do I configure a local LLM?",
                "answer": "Install Ollama or LM Studio, download/pull a model (e.g. gemma4:e4b, llama3.2), and update the Endpoint and Model fields on the Settings page.",
                "category": "Local LLM",
            },
            {
                "question": "What is the purpose of the MCP Server?",
                "answer": "The Model Context Protocol (MCP) server allows Claude Desktop or other AI clients to inspect, query, and run tools on your virtualization fleet automatically.",
                "category": "MCP Infrastructure",
            },
        ],
        "troubleshooting": [
            {
                "issue": "VirtualBox VM fails to start",
                "fix": "Ensure that hardware virtualization (VT-x/AMD-V) is enabled in your host system's BIOS, and close Hyper-V if it causes compatibility conflicts.",
            },
            {
                "issue": "Ollama connection refused",
                "fix": "Ensure the Ollama service is running (`ollama serve`). If running inside a VM or container, ensure it listens on `0.0.0.0` instead of `127.0.0.1` and that firewall ports are open.",
            },
            {
                "issue": "Hyper-V VM creation fails (Permission Denied)",
                "fix": "Hyper-V commands require elevated permissions. Run the backend server as Administrator, or add your user account to the local 'Hyper-V Administrators' group by running 'Add-LocalGroupMember -Group \"Hyper-V Administrators\" -Member $env:USERNAME' in an elevated PowerShell prompt and then log out/in.",
            },
        ],
        "system_info": {
            "docs_link": "https://github.com/sandraschi/virtualization-mcp",
            "version": "1.0.0",
            "mcp_version": "FastMCP 3.1",
        },
    }


@app.get("/api/v1/status")
async def status():
    """Debug: backend init state for tools, VMs, apps."""
    registry_ok = os.path.isfile(REGISTRY_PATH) if REGISTRY_PATH else False
    return {
        "mcp": mcp is not None,
        "service_manager": service_manager is not None,
        "registry_file": REGISTRY_PATH,
        "registry_exists": registry_ok,
    }


@app.get("/api/v1/request-log")
async def request_log(limit: int = 50):
    """CUA backend-receipt proof: HTTP request count + latest entries.

    The release gate queries this after the nav click-through: zero new
    requests means the webview's fetches never reached the backend and
    every OCR pass was a false positive (browser-mcp incident, 2026-09-20).
    """
    with _REQUEST_LOG_LOCK:
        items = list(_REQUEST_LOG)[-max(1, min(limit, 200)) :]
        return {"count": _REQUEST_LOG_COUNT, "requests": list(reversed(items))}


@app.get("/api/v1/assets/paths")
async def get_assets_paths():
    """Return repo assets folder paths for sandbox and VBox reuse."""
    return {
        "repo_root": _repo_root,
        "assets_sandbox": ASSETS_SANDBOX,
        "assets_vbox": ASSETS_VBOX,
    }


@app.get("/api/v1/assets/vbox")
async def list_vbox_assets():
    """List ISO/OVA/OVF files in repo assets/vbox for reuse."""
    if not os.path.isdir(ASSETS_VBOX):
        return {"files": [], "assets_path": ASSETS_VBOX}
    files = []
    for name in os.listdir(ASSETS_VBOX):
        lower = name.lower()
        if lower.endswith((".iso", ".ova", ".ovf")):
            path = os.path.join(ASSETS_VBOX, name)
            if os.path.isfile(path):
                files.append({"name": name, "path": path})
    files.sort(key=lambda x: x["name"])
    return {"files": files, "assets_path": ASSETS_VBOX}


# ── ISO Download Pipeline ──────────────────────────────────────────────────────
# In-memory download task tracker
_download_tasks: dict[str, dict[str, Any]] = {}
_download_lock = threading.Lock()

# ISO categories loaded from external JSON (editable, extensible), fallback to empty list
ISO_CATEGORIES_FILE = os.path.join(_repo_root, "config", "iso_categories.json")
ISO_CATEGORIES: list[dict[str, Any]] = []


def _load_iso_categories() -> list[dict[str, Any]]:
    """Load ISO categories from config/iso_categories.json, with cache."""
    try:
        if os.path.isfile(ISO_CATEGORIES_FILE):
            with open(ISO_CATEGORIES_FILE, encoding="utf-8") as f:
                return json.load(f)
    except Exception as e:
        logger.warning("Failed to load %s: %s", ISO_CATEGORIES_FILE, e)
    return []


def _get_iso_categories() -> list[dict[str, Any]]:
    """Return ISO categories, reloaded on each call so edits take effect without restart."""
    # Reload from JSON on every call
    return _load_iso_categories()


def _download_iso_worker(task_id: str, url: str, dest: str) -> None:
    """Download ISO in a background thread with progress tracking."""
    with _download_lock:
        if task_id in _download_tasks:
            _download_tasks[task_id]["status"] = "connecting"
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "virtualization-mcp/1.0"})
        with _download_lock:
            if task_id in _download_tasks:
                _download_tasks[task_id]["status"] = "downloading"
        # Follow redirects (Ubuntu releases use redirects)
        opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
        with opener.open(req, timeout=300) as response:
            total = int(response.headers.get("Content-Length", 0))
            chunk_size = 65536
            downloaded = 0
            with open(dest, "wb") as f:
                while True:
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    with _download_lock:
                        if task_id in _download_tasks:
                            t = _download_tasks[task_id]
                            t["downloaded"] = downloaded
                            t["total"] = total
                            t["progress"] = round(downloaded / max(total, 1) * 100, 1)
                            t["human_size"] = _human_bytes(downloaded)
        with _download_lock:
            if task_id in _download_tasks:
                _download_tasks[task_id].update(status="completed", progress=100.0, file_path=dest)
    except Exception as e:
        logger.error("ISO download failed for %s: %s", url, e)
        with _download_lock:
            if task_id in _download_tasks:
                _download_tasks[task_id].update(status="failed", error=str(e))
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except Exception as e:
            logger.debug(f"Partial download cleanup best-effort failed for {dest}: {e}")


def _human_bytes(n: int) -> str:
    """Format bytes as human-readable string."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


class IsoDownloadRequest(BaseModel):
    url: str
    filename: str | None = None  # optional override, else derived from URL


def _derive_filename(url: str, fallback: str = "download.iso") -> str:
    """Extract a reasonable filename from a download URL.

    Handles fwlink-style redirect URLs that produce empty basenames.
    """
    # Try to get basename from the path portion of the URL
    from urllib.parse import urlparse

    parsed = urlparse(url)
    base = os.path.basename(parsed.path)
    if base and base.lower().endswith(".iso"):
        return base
    # Try the query-param-stripped URL
    base = os.path.basename(url.split("?")[0])
    if base and len(base) > 4:  # at least ".iso" length
        return base
    # Extract from Content-Disposition hint in the URL
    for segment in url.split("/"):
        if segment.lower().endswith(".iso"):
            return segment
    return fallback


@app.get("/api/v1/iso/candidates")
async def iso_candidates():
    """List downloadable ISO candidates from config/iso_categories.json (reloaded on each call).

    Edit config/iso_categories.json and refresh to see changes immediately.
    """
    cats = _get_iso_categories()
    return {"categories": cats, "assets_vbox": ASSETS_VBOX, "config_file": ISO_CATEGORIES_FILE}


@app.post("/api/v1/iso/download")
async def iso_download(request: IsoDownloadRequest):
    """Start downloading an ISO to assets/vbox in the background."""
    url = request.url.strip()
    if not url:
        raise HTTPException(status_code=400, detail="url is required")

    filename = request.filename or _derive_filename(url)
    if not filename.lower().endswith(".iso"):
        filename += ".iso"

    dest = os.path.join(ASSETS_VBOX, filename)
    task_id = f"dl_{int(time.time())}_{filename}"

    with _download_lock:
        _download_tasks[task_id] = {
            "task_id": task_id,
            "url": url,
            "filename": filename,
            "dest": dest,
            "status": "queued",
            "progress": 0.0,
            "downloaded": 0,
            "total": 0,
            "human_size": "0 B",
            "error": None,
            "file_path": None,
        }

    thread = threading.Thread(target=_download_iso_worker, args=(task_id, url, dest), daemon=True)
    thread.start()

    return {"task_id": task_id, "filename": filename, "dest": dest, "status": "starting"}


@app.get("/api/v1/iso/download/{task_id}")
async def iso_download_status(task_id: str):
    """Poll the status of an ISO download task."""
    with _download_lock:
        task = _download_tasks.get(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Download task not found")
    return task


@app.get("/api/v1/iso/downloads")
async def iso_downloads_list():
    """List all download tasks (active and completed)."""
    with _download_lock:
        tasks = list(_download_tasks.values())
    return {"tasks": tasks}


# ── Template CRUD ─────────────────────────────────────────────────────────


@app.get("/api/v1/templates")
async def get_templates():
    """List all VM templates (built-in + user-defined)."""
    user_templates = _load_templates()
    # Get built-in templates from VM operations
    builtin = []
    if service_manager and hasattr(service_manager.vm_service, "vbox_operations"):
        try:
            builtin_raw = await asyncio.to_thread(service_manager.vm_service.vbox_operations.list_templates)
            if builtin_raw:
                builtin = [
                    {
                        "name": t["name"],
                        "config": t["config"],
                        "builtin": True,
                        **{k: v for k, v in t.items() if k != "config"},
                    }
                    for t in builtin_raw
                ]
        except Exception as e:
            logger.warning("Could not load built-in templates: %s", e)
    user_list = [
        {
            "name": name,
            "config": cfg,
            "builtin": False,
            "description": cfg.get("description", ""),
            "os_type": cfg.get("os_type", ""),
            "memory_mb": cfg.get("memory_mb", 0),
            "disk_gb": cfg.get("disk_gb", 0),
        }
        for name, cfg in user_templates.items()
    ]
    return {"templates": builtin + user_list}


@app.post("/api/v1/templates")
async def create_template(request: TemplateUpdateRequest):
    """Create or overwrite a user-defined VM template."""
    data = _load_templates()
    data[request.name] = request.config
    _save_templates(data)
    return {"success": True, "name": request.name, "template": request.config}


@app.put("/api/v1/templates/{template_name}")
async def update_template(template_name: str, request: TemplateUpdateRequest):
    """Update an existing user-defined template."""
    data = _load_templates()
    if template_name not in data:
        raise HTTPException(status_code=404, detail=f"Template '{template_name}' not found")
    del data[template_name]
    data[request.name] = request.config
    _save_templates(data)
    return {"success": True, "name": request.name, "template": request.config}


@app.delete("/api/v1/templates/{template_name}")
async def delete_template(template_name: str):
    """Delete a user-defined template."""
    data = _load_templates()
    if template_name in data:
        del data[template_name]
        _save_templates(data)
    return {"success": True, "deleted": template_name}


# ── VM Network Configuration ──────────────────────────────────────────────


@app.get("/api/v1/vms/{name}/network")
async def get_vm_network(name: str):
    """Get network adapter configuration for a VM."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    ops = getattr(service_manager.vm_service, "vbox_operations", None)
    if not ops or not hasattr(ops, "get_network_config"):
        raise HTTPException(status_code=501, detail="Network config not available")
    try:
        result = await asyncio.to_thread(ops.get_network_config, name)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/network")
async def set_vm_network(name: str, request: VmNetworkRequest):
    """Configure a VM network adapter."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    ops = getattr(service_manager.vm_service, "vbox_operations", None)
    if not ops or not hasattr(ops, "configure_network"):
        raise HTTPException(status_code=501, detail="Network config not available")
    try:
        result = await asyncio.to_thread(
            ops.configure_network,
            name,
            adapter=request.adapter,
            mode=request.mode,
            host_only_if=request.host_only_if,
            bridged_if=request.bridged_if,
            intnet_name=request.intnet_name,
            port_forwarding=request.port_forwarding,
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/network/port-forwarding")
async def add_port_forwarding(name: str, request: VmPortForwardRequest):
    """Add a NAT port forwarding rule to a VM (NIC 1)."""
    import subprocess as _sub

    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    if "," in (request.name or ""):
        raise HTTPException(status_code=400, detail="Rule name must not contain commas")
    # natpf takes ONE rulespec arg: name,proto,[hostip],hostport,[guestip],guestport
    spec = f"{request.name},{request.protocol},,{request.host_port},,{request.guest_port}"
    try:
        r = await asyncio.to_thread(
            _sub.run,
            [vbox, "controlvm", name, "natpf1", spec],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode != 0:
            raise HTTPException(status_code=400, detail=r.stderr.strip())
        return {"success": True, "rule": request.name, "host_port": request.host_port, "guest_port": request.guest_port}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.delete("/api/v1/vms/{name}/network/port-forwarding/{rule_name}")
async def remove_port_forwarding(name: str, rule_name: str):
    """Remove a NAT port forwarding rule."""
    import subprocess as _sub

    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    try:
        r = await asyncio.to_thread(
            _sub.run,
            [vbox, "controlvm", name, "natpf1", "delete", rule_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode != 0:
            raise HTTPException(status_code=400, detail=r.stderr.strip())
        return {"success": True, "deleted": rule_name}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


# ── VM Unattended Install ─────────────────────────────────────────────────


def _generate_ubuntu_autoinstall(hostname: str, username: str, password: str, timezone: str) -> str:
    """Generate Ubuntu autoinstall.yaml content."""
    return f"""#cloud-config
autoinstall:
  version: 1
  identity:
    hostname: {hostname}
    username: {username}
    password: "$6$rounds=4096$placeholder$0"
  ssh:
    install-server: true
    allow-pw: true
    authorized-keys: []
  storage:
    layout:
      name: lvm
  packages:
    - curl
    - git
    - htop
    - net-tools
    - openssh-server
    - python3
    - python3-pip
    - vim
  late-commands:
    - echo 'ubuntu-server-setup' | sudo tee /etc/motd
  user-data:
    timezone: {timezone}
  network:
    version: 2
    ethernets:
      enp0s3:
        dhcp4: true
"""


def _generate_autounattend(
    hostname: str,
    username: str,
    password: str,
    timezone: str,
    dev_tools: list[str] | None = None,
    use_host_ollama: bool = False,
) -> str:
    """Generate Windows autounattend.xml content.

    If dev_tools is provided, injects a FirstLogonCommand that installs
    the selected dev tooling via winget + pip + npm.
    """
    dev_script = _generate_win_dev_setup_ps1(username, dev_tools, use_host_ollama)
    first_logon = ""
    if dev_script:
        escaped = dev_script.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
        first_logon = f"""
            <FirstLogonCommands>
                <SynchronousCommand wcm:action="add">
                    <CommandLine>powershell -ExecutionPolicy Bypass -Command "{escaped}"</CommandLine>
                    <Description>Dev Environment Setup</Description>
                    <Order>1</Order>
                    <RequiresUserInput>false</RequiresUserInput>
                </SynchronousCommand>
            </FirstLogonCommands>"""

    return f"""<?xml version="1.0" encoding="utf-8"?>
<unattend xmlns="urn:schemas-microsoft-com:unattend">
    <settings pass="windowsPE">
        <component name="Microsoft-Windows-International-Core-WinPE" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35">
            <SetupUILanguage>
                <UILanguage>en-US</UILanguage>
            </SetupUILanguage>
            <InputLocale>en-US</InputLocale>
            <SystemLocale>en-US</SystemLocale>
            <UILanguage>en-US</UILanguage>
            <UserLocale>en-US</UserLocale>
        </component>
        <component name="Microsoft-Windows-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35">
            <UserData>
                <ProductKey>
                    <Key>VK7JG-NPHTM-C97JM-9MPGT-3V66T</Key>
                </ProductKey>
                <AcceptEula>true</AcceptEula>
                <FullName>{username}</FullName>
                <Organization>Dev</Organization>
            </UserData>
        </component>
    </settings>
    <settings pass="oobeSystem">
        <component name="Microsoft-Windows-Shell-Setup" processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35">
            <UserAccounts>
                <LocalAccounts>
                    <LocalAccount wcm:action="add">
                        <Password>
                            <Value>{password}</Value>
                            <PlainText>true</PlainText>
                        </Password>
                        <DisplayName>{username}</DisplayName>
                        <Name>{username}</Name>
                        <Group>Administrators</Group>
                    </LocalAccount>
                </LocalAccounts>
            </UserAccounts>
            <AutoLogon>
                <Password>
                    <Value>{password}</Value>
                    <PlainText>true</PlainText>
                </Password>
                <Enabled>true</Enabled>
                <LogonCount>1</LogonCount>
                <Username>{username}</Username>
            </AutoLogon>
            <OEMInformation>
                <Manufacturer>Sandra's Virtualization MCP</Manufacturer>
                <Model>Automated VM</Model>
            </OEMInformation>
            <TimeZone>{timezone}</TimeZone>
            {first_logon}
        </component>
    </settings>
</unattend>
"""


def _generate_win_dev_setup_ps1(
    username: str = "user",
    tools: list[str] | None = None,
    use_host_ollama: bool = False,
) -> str:
    """Generate a PowerShell script to install dev tools in a Windows VM.

    Runs winget installs silently, then pip/npm setup. Uses the same tool IDs
    as the Sandbox dev setup.
    """
    if not tools:
        return ""

    tool_map = {
        "python": "Python.Python.3.12",
        "git": "Git.Git",
        "node": "OpenJS.NodeJS.LTS",
        "just": "Casey.Just",
        "vscode": "Microsoft.VisualStudioCode",
        "notepad++": "Notepad++.Notepad++",
        "uv": "astral-sh.uv",
        "windsurf": "Codeium.Windsurf",
        "cursor": "Anysphere.Cursor",
        "antigravity": "Google.Antigravity",
        "github-desktop": "GitHub.GitHubDesktop",
        "firefox": "Mozilla.Firefox",
        "chrome": "Google.Chrome",
        "office365": "Microsoft.Office",
        "outlook": "Microsoft.Outlook",
        "tailscale": "Tailscale.Tailscale",
        "wireguard": "WireGuard.WireGuard",
        "7zip": "7zip.7zip",
        "pwsh": "Microsoft.PowerShell",
        "terminal": "Microsoft.WindowsTerminal",
        "sysinternals": "Microsoft.Sysinternals.Suite",
        "vlc": "VideoLAN.VLC",
    }

    winget_ids = [tool_map[t] for t in tools if t in tool_map]
    has_python = "python" in tools
    has_claude = any(t in ("claude_desktop", "claudesktop", "claudedesktop") for t in tools)

    lines = [
        "# Dev Environment Setup (generated by virtualization-mcp)",
        '$logFile = "$env:USERPROFILE\\Desktop\\dev-setup.log"',
        "Start-Transcript -Path $logFile -Append",
        "Write-Host '--- Dev Environment Setup ---' -ForegroundColor Cyan",
    ]

    for wid in winget_ids:
        lines.append(
            f'Write-Host "Installing {wid}..." -ForegroundColor Yellow; '
            f"& winget install -e --id {wid} --source winget --accept-package-agreements --accept-source-agreements 2>&1 | Out-Null"
        )

    if has_python:
        lines.append(
            'Write-Host "Upgrading pip..." -ForegroundColor Yellow; python -m pip install --upgrade pip 2>&1 | Out-Null'
        )

    if has_claude:
        lines.append(
            'Write-Host "Downloading Claude Desktop..." -ForegroundColor Yellow; '
            '$msix = "$env:TEMP\\Claude.msix"; '
            'Invoke-WebRequest -Uri "https://claude.ai/api/desktop/win32/x64/msix/latest/redirect" -OutFile $msix -UseBasicParsing; '
            "Add-AppxPackage -Path $msix -ErrorAction SilentlyContinue"
        )

    if use_host_ollama:
        lines.append(
            '$gw = (Get-NetRoute -DestinationPrefix "0.0.0.0/0" -ErrorAction SilentlyContinue | Select-Object -First 1).NextHop; '
            "if ($gw) { "
            '$env:OLLAMA_HOST = "http://$gw`:11434"; '
            '[Environment]::SetEnvironmentVariable("OLLAMA_HOST", $env:OLLAMA_HOST, "User") '
            "}"
        )

    lines.append("Write-Host 'Dev setup complete!' -ForegroundColor Green")
    lines.append("Stop-Transcript")
    return "; ".join(lines)


UNATTENDED_DIR = os.path.join(_repo_root, "assets", "unattended")


@app.post("/api/v1/vms/{name}/unattended")
async def setup_unattended_install(name: str, request: UnattendedRequest):
    """Generate unattended install answer file for a VM.

    For Ubuntu: generates autoinstall.yaml and creates a cloud-init ISO
    (secondary attach, boot order maintains dvd first).
    For Windows: generates autounattend.xml and injects into a response ISO.
    """
    os.makedirs(UNATTENDED_DIR, exist_ok=True)
    os_type = (request.os_type or "ubuntu").lower()

    try:
        if os_type == "ubuntu":
            content = _generate_ubuntu_autoinstall(
                request.hostname, request.username, request.password, request.timezone
            )
            dest = os.path.join(UNATTENDED_DIR, f"{name}-autoinstall.yaml")
            with open(dest, "w") as f:
                f.write(content)
            await asyncio.to_thread(_make_cloudinit_iso, name, dest)
            return {
                "success": True,
                "os_type": "ubuntu",
                "file": dest,
                "message": "Cloud-init ISO generated. Attach it as the secondary drive after the main ISO.",
            }
        elif os_type == "windows":
            content = _generate_autounattend(
                request.hostname,
                request.username,
                request.password,
                request.timezone,
                dev_tools=request.dev_tools,
                use_host_ollama=request.use_host_ollama,
            )
            dest = os.path.join(UNATTENDED_DIR, f"{name}-autounattend.xml")
            with open(dest, "w") as f:
                f.write(content)
            msg = "autounattend.xml generated."
            if request.dev_tools:
                msg += f" Dev tools ({len(request.dev_tools)} selected) will install on first login."
            return {
                "success": True,
                "os_type": "windows",
                "file": dest,
                "message": msg,
            }
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported OS type: {os_type}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


def _make_cloudinit_iso(vm_name: str, userdata_path: str) -> str:
    """Create a cloud-init ISO with meta-data and user-data for VBox attachment."""
    import subprocess as _sub

    iso_dir = os.path.join(UNATTENDED_DIR, f"{vm_name}-cidata")
    os.makedirs(iso_dir, exist_ok=True)
    meta_path = os.path.join(iso_dir, "meta-data")
    with open(meta_path, "w") as f:
        f.write(f"instance-id: {vm_name}-autoinstall\nlocal-hostname: {vm_name}\n")
    userdata_dest = os.path.join(iso_dir, "user-data")
    import shutil

    shutil.copy2(userdata_path, userdata_dest)
    iso_out = os.path.join(UNATTENDED_DIR, f"{vm_name}-cidata.iso")
    mkisofs = shutil.which("mkisofs") or shutil.which("genisoimage") or shutil.which("xorrisofs")
    if mkisofs:
        _sub.run(
            [mkisofs, "-output", iso_out, "-volid", "cidata", "-joliet", "-rock", iso_dir],
            capture_output=True,
            text=True,
            timeout=30,
        )
    else:
        # Fallback: write script for manual ISO creation
        logger.warning("No mkisofs found; user-data written to %s for manual ISO creation", userdata_dest)
        return userdata_dest
    return iso_out


@app.get("/api/v1/vms/{name}/unattended")
async def get_unattended_config(name: str):
    """Get the unattended install config for a VM (if generated)."""
    for fname in (f"{name}-autoinstall.yaml", f"{name}-autounattend.xml"):
        path = os.path.join(UNATTENDED_DIR, fname)
        if os.path.isfile(path):
            with open(path) as f:
                return {"exists": True, "file": fname, "content": f.read()}
    return {"exists": False, "message": "No unattended config found for this VM"}


# FastMCP 3.1 prompts and skills (for webapp page)
PROMPTS_META = [
    {
        "name": "virtualization_expert",
        "description": "Load instructions for acting as a virtualization expert using this MCP server's tools (VMs, snapshots, storage, networking).",
        "arguments": [
            {
                "name": "focus",
                "default": "general",
                "description": "Focus area: general, lifecycle, storage, or network",
            }
        ],
    },
]


def _get_skills_dir():
    try:
        from pathlib import Path

        import virtualization_mcp

        return Path(virtualization_mcp.__file__).resolve().parent / "skills"
    except Exception:
        return None


@app.get("/api/v1/prompts")
async def list_prompts():
    """List FastMCP 3.1 prompts (metadata for webapp)."""
    return {"prompts": PROMPTS_META}


@app.get("/api/v1/skills")
async def list_skills():
    """List FastMCP 3.1 skills (bundled skill dirs with SKILL.md)."""
    skills_dir = _get_skills_dir()
    if not skills_dir or not skills_dir.is_dir():
        return {"skills": []}
    out = []
    for path in skills_dir.iterdir():
        if path.is_dir():
            skill_md = path / "SKILL.md"
            if skill_md.is_file():
                name = path.name.replace("-", " ").title()
                desc = ""
                try:
                    raw = skill_md.read_text(encoding="utf-8")
                    if raw.startswith("---"):
                        end = raw.find("---", 3)
                        if end != -1:
                            for line in raw[4:end].strip().splitlines():
                                if line.startswith("description:"):
                                    desc = line.split(":", 1)[1].strip().strip('"')
                                    break
                except Exception as e:
                    logger.debug(f"Skill description parse best-effort failed: {e}")
                out.append({"id": path.name, "name": name, "description": desc or name})
    return {"skills": out}


@app.get("/api/v1/skills/{skill_id}")
async def get_skill_content(skill_id: str):
    """Return markdown content for a skill (FastMCP 3.1)."""
    skills_dir = _get_skills_dir()
    if not skills_dir or not skills_dir.is_dir():
        raise HTTPException(status_code=404, detail="Skills not available")
    safe_id = "".join(c for c in skill_id if c.isalnum() or c == "-")
    skill_path = skills_dir / safe_id / "SKILL.md"
    if not skill_path.is_file():
        raise HTTPException(status_code=404, detail="Skill not found")
    try:
        return {"id": safe_id, "content": skill_path.read_text(encoding="utf-8")}
    except Exception as e:
        logger.error("Error reading skill %s: %s", safe_id, e)
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/vms")
async def get_vms():
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")

    try:
        # Get VirtualBox VMs
        vbox_vms = await asyncio.to_thread(service_manager.vm_service.list_vms, details=True)
        vbox_list = vbox_vms.get("vms", [])
        for vm in vbox_list:
            vm["provider"] = "virtualbox"

        # Get Hyper-V VMs
        hyperv_list = []
        if hasattr(service_manager.vm_service, "hyperv_manager"):
            hyperv_list = await service_manager.vm_service.hyperv_manager.list_vms()

        # Get Proxmox VMs (if configured)
        proxmox_list = []
        try:
            pm = service_manager.proxmox_manager
            if pm:
                proxmox_list = await asyncio.to_thread(pm.list_vms)
        except Exception as e:
            logger.warning("Proxmox VM list failed: %s", e)

        # Get VMware VMs (if vmrun present)
        vmware_list = []
        try:
            vmw = getattr(service_manager.vm_service, "vmware_manager", None)
            if vmw is not None and vmw.vmrun_path is not None:
                vmware_list = await vmw.list_vms()
        except Exception as e:
            logger.warning("VMware VM list failed: %s", e)

        return {"status": "success", "vms": vbox_list + hyperv_list + proxmox_list + vmware_list}
    except Exception as e:
        logger.error(f"Error fetching VMs: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/vbox/status")
async def vbox_status():
    """Return whether VirtualBox is available (required for VMs, snapshots, networks)."""
    available = service_manager is not None
    return {
        "available": available,
        "message": None
        if available
        else "VirtualBox not detected. Install VirtualBox and ensure VBoxManage is in PATH, or open VirtualBox once.",
    }


@app.post("/api/v1/vbox/launch")
async def vbox_launch():
    """Try to launch the VirtualBox GUI. Helps ensure the VirtualBox service is running."""
    import platform
    import shutil

    vbox_exe = None
    if platform.system() == "Windows":
        for path in [
            os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "Oracle", "VirtualBox", "VirtualBox.exe"),
            os.path.join(
                os.environ.get("ProgramFiles(x86)", "C:\\Program Files (x86)"), "Oracle", "VirtualBox", "VirtualBox.exe"
            ),
        ]:
            if os.path.isfile(path):
                vbox_exe = path
                break
    elif shutil.which("VirtualBox"):
        vbox_exe = shutil.which("VirtualBox")
    elif os.path.isfile("/usr/bin/VirtualBox"):
        vbox_exe = "/usr/bin/VirtualBox"
    elif os.path.isdir("/Applications/VirtualBox.app"):
        vbox_exe = "open"
        args = ["/Applications/VirtualBox.app"]
    if not vbox_exe:
        return {"success": False, "message": "VirtualBox executable not found in standard locations."}
    try:
        if vbox_exe == "open":
            await asyncio.create_subprocess_exec(
                "open", *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
        else:
            kwargs = {"stdout": asyncio.subprocess.DEVNULL, "stderr": asyncio.subprocess.DEVNULL}
            if sys.platform == "win32":
                kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
            await asyncio.create_subprocess_exec(vbox_exe, **kwargs)
        return {"success": True, "message": "VirtualBox launch initiated."}
    except Exception as e:
        logger.error("vbox_launch error: %s", e)
        return {"success": False, "message": str(e)}


@app.get("/api/v1/host/info")
async def get_host_info():
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")

    try:
        info_result = await asyncio.to_thread(service_manager.vm_service.get_system_info)
        return info_result
    except Exception as e:
        logger.error(f"Error fetching system info: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/sandbox/dev-setup-script")
async def get_dev_setup_script(tools: str | None = None, use_host_ollama: bool | None = None):
    """Return PowerShell script for full dev setup in Sandbox. Query: tools (comma-separated), use_host_ollama (true/false)."""
    tool_list = (
        [t.strip() for t in (tools or "").split(",") if t.strip()] if tools else list(SANDBOX_DEV_SETUP_DEFAULT_TOOLS)
    )
    script = _get_dev_setup_script(tool_list, use_host_ollama=bool(use_host_ollama))
    return {"script": script, "tools": tool_list}


@app.get("/api/v1/sandbox/wsb-preview")
async def sandbox_wsb_preview(
    preset: str = "dev-infra",
    assets_folder: str | None = None,
    memory_in_mb: int = 8192,
    vgpu: bool = True,
    networking: bool = True,
):
    """Return WSB XML for download or UI preview. preset=dev-infra, consumer, or full-dev."""
    p = (preset or "dev-infra").lower().strip()
    mem = int(memory_in_mb) if memory_in_mb else 8192
    if p == "dev-infra":
        folder = (assets_folder or "").strip() or ASSETS_SANDBOX
        if not os.path.isdir(folder):
            raise HTTPException(status_code=400, detail=f"Assets folder does not exist: {folder}")
        for required in (
            "Setup-DevInfraSandbox.ps1",
            "Run-DevInfra.cmd",
            "Show-DevInfraLog.ps1",
            os.path.join("lib", "Winget-Bootstrap.ps1"),
        ):
            rp = os.path.join(folder, required)
            if not os.path.isfile(rp):
                raise HTTPException(
                    status_code=400,
                    detail=f"Missing {required} in {folder}. Use virtualization-mcp assets/sandbox.",
                )
        xml = _build_sandbox_xml_dev_infra(folder, memory_mb=mem, vgpu=vgpu, networking=networking)
        return {"xml": xml, "preset": p, "assets_folder": folder, "filename": "DevInfra.wsb"}
    if p == "consumer":
        folder = (assets_folder or "").strip() or ASSETS_SANDBOX
        if not os.path.isdir(folder):
            raise HTTPException(status_code=400, detail=f"Assets folder does not exist: {folder}")
        for required in CONSUMER_SANDBOX_FILES:
            rp = os.path.join(folder, required)
            if not os.path.isfile(rp):
                raise HTTPException(
                    status_code=400,
                    detail=f"Missing {required} in {folder}. Use virtualization-mcp assets/sandbox.",
                )
        xml = _build_sandbox_xml_consumer(folder, memory_mb=mem, vgpu=vgpu, networking=networking)
        return {"xml": xml, "preset": p, "assets_folder": folder, "filename": "Consumer.wsb"}
    if p == "full-dev":
        folder = (assets_folder or "").strip() or ASSETS_SANDBOX
        if not os.path.isdir(folder):
            raise HTTPException(status_code=400, detail=f"Assets folder does not exist: {folder}")
        for required in (
            "Setup-DevSandbox.ps1",
            "Run-DevSetup.cmd",
            os.path.join("lib", "Winget-Bootstrap.ps1"),
        ):
            rp = os.path.join(folder, required)
            if not os.path.isfile(rp):
                raise HTTPException(
                    status_code=400,
                    detail=f"Missing {required} in {folder}. Use virtualization-mcp assets/sandbox.",
                )
        xml = _build_sandbox_xml_dev_setup(folder, memory_mb=mem, vgpu=vgpu, networking=networking)
        return {"xml": xml, "preset": p, "assets_folder": folder, "filename": "FullDev.wsb"}
    raise HTTPException(status_code=400, detail="Unknown preset (use dev-infra, consumer, or full-dev).")


@app.get("/api/v1/sandbox/status")
async def sandbox_status():
    """Check if Windows Sandbox is currently running."""
    running = False
    import subprocess as _sub

    try:
        r = await asyncio.to_thread(
            _sub.run,
            ["tasklist", "/FI", "IMAGENAME eq WindowsSandbox.exe", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        running = "WindowsSandbox.exe" in r.stdout
    except Exception as e:
        logger.debug(f"Sandbox tasklist probe best-effort failed: {e}")
    return {"running": running}


@app.post("/api/v1/sandbox/launch")
async def launch_sandbox(request: SandboxLaunchRequest):
    """Launch Windows Sandbox. Use config_xml for manual XML, or full_dev_setup + assets_folder for auto dev stack."""
    try:
        if getattr(request, "full_dev_setup", None) and getattr(request, "assets_folder", None):
            assets_folder = request.assets_folder.strip()
            if not os.path.isdir(assets_folder):
                raise HTTPException(status_code=400, detail=f"Assets folder does not exist: {assets_folder}")
            airgap = getattr(request, "airgap", None) or False
            use_host_ollama = getattr(request, "use_host_ollama", None) or False
            if airgap:
                networking = False
            elif use_host_ollama:
                networking = True
            else:
                networking = request.networking if request.networking is not None else True
            script_path = os.path.join(assets_folder, "Setup-DevSandbox.ps1")
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(
                    _get_dev_setup_script(
                        request.dev_tools or list(SANDBOX_DEV_SETUP_DEFAULT_TOOLS),
                        use_host_ollama=use_host_ollama,
                    )
                )
            # Write .cmd launcher (robust mount wait + log capture, mirrors Run-DevInfra.cmd)
            cmd_path = os.path.join(assets_folder, "Run-DevSetup.cmd")
            with open(cmd_path, "w", encoding="utf-8") as f:
                f.write(
                    "@echo off\r\n"
                    "setlocal EnableExtensions\r\n"
                    'set "LOG=%USERPROFILE%\\Desktop\\dev-setup.log"\r\n'
                    "echo ========================================\r\n"
                    "echo     Virtualization-MCP Full Dev Setup\r\n"
                    "echo ========================================\r\n"
                    "echo.\r\n"
                    "echo Log: %LOG%\r\n"
                    "echo.\r\n"
                    'echo [%date% %time%] Run-DevSetup.cmd starting > "%LOG%"\r\n'
                    'set "RETRY_COUNT=0"\r\n'
                    ":wait_assets_loop\r\n"
                    'if exist "C:\\Assets\\Setup-DevSandbox.ps1" (\r\n'
                    '    echo [%date% %time%] C:\\Assets mapped and setup script found >> "%LOG%"\r\n'
                    "    goto assets_ready\r\n"
                    ")\r\n"
                    "set /a RETRY_COUNT+=1\r\n"
                    "if %RETRY_COUNT% gtr 15 (\r\n"
                    '    echo [%date% %time%] ERROR: C:\\Assets\\Setup-DevSandbox.ps1 NOT FOUND after 30s >> "%LOG%"\r\n'
                    "    echo ERROR: Setup script not found in mapped folder within 30s!\r\n"
                    "    goto assets_failed\r\n"
                    ")\r\n"
                    'echo [%date% %time%] Waiting for C:\\Assets folder mount (attempt %RETRY_COUNT%/15)... >> "%LOG%"\r\n'
                    "ping -n 3 127.0.0.1 >nul\r\n"
                    "goto wait_assets_loop\r\n"
                    ":assets_ready\r\n"
                    'echo [%date% %time%] Starting Setup-DevSandbox.ps1 >> "%LOG%"\r\n'
                    "echo Running setup script, this may take several minutes...\r\n"
                    'powershell.exe -NoLogo -NoProfile -WindowStyle Normal -ExecutionPolicy Bypass -File "C:\\Assets\\Setup-DevSandbox.ps1" >> "%LOG%" 2>&1\r\n'
                    'echo [%date% %time%] powershell exit %ERRORLEVEL% >> "%LOG%"\r\n'
                    ":assets_failed\r\n"
                    "echo.\r\n"
                    "echo ========================================\r\n"
                    "echo     Setup finished. Check the log above.\r\n"
                    "echo ========================================\r\n"
                    'echo @echo off > "%USERPROFILE%\\Desktop\\View Setup Log.cmd"\r\n'
                    'echo type "%LOG%" >> "%USERPROFILE%\\Desktop\\View Setup Log.cmd"\r\n'
                    'echo echo. >> "%USERPROFILE%\\Desktop\\View Setup Log.cmd"\r\n'
                    'echo pause >> "%USERPROFILE%\\Desktop\\View Setup Log.cmd"\r\n'
                    'start "" cmd.exe /c "title Dev Setup Log & powershell -NoExit -Command Get-Content -Wait \'%LOG%\'"\r\n'
                    'if exist "%windir%\\notepad.exe" (\r\n'
                    '    start "" notepad "%LOG%"\r\n'
                    ")\r\n"
                )
            config_xml = _build_sandbox_xml_dev_setup(
                assets_folder,
                memory_mb=request.memory_in_mb or 4096,
                vgpu=request.vgpu if request.vgpu is not None else True,
                networking=networking,
            )
        elif getattr(request, "dev_infra_setup", None):
            raw = getattr(request, "assets_folder", None) or ""
            host_folder = raw.strip() if isinstance(raw, str) else ""
            if not host_folder:
                host_folder = ASSETS_SANDBOX
            if not os.path.isdir(host_folder):
                raise HTTPException(status_code=400, detail=f"Assets folder does not exist: {host_folder}")
            for required in (
                "Setup-DevInfraSandbox.ps1",
                "Run-DevInfra.cmd",
                "Show-DevInfraLog.ps1",
                os.path.join("lib", "Winget-Bootstrap.ps1"),
            ):
                rp = os.path.join(host_folder, required)
                if not os.path.isfile(rp):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Missing {required} in {host_folder}",
                    )
            mem = request.memory_in_mb if request.memory_in_mb is not None else 8192
            net = request.networking if request.networking is not None else True
            vg = request.vgpu if request.vgpu is not None else True
            config_xml = _build_sandbox_xml_dev_infra(host_folder, memory_mb=mem, vgpu=vg, networking=net)
        elif getattr(request, "consumer_setup", None):
            raw = getattr(request, "assets_folder", None) or ""
            host_folder = raw.strip() if isinstance(raw, str) else ""
            if not host_folder:
                host_folder = ASSETS_SANDBOX
            if not os.path.isdir(host_folder):
                raise HTTPException(status_code=400, detail=f"Assets folder does not exist: {host_folder}")
            for required in CONSUMER_SANDBOX_FILES:
                rp = os.path.join(host_folder, required)
                if not os.path.isfile(rp):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Missing {required} in {host_folder}",
                    )
            mem = request.memory_in_mb if request.memory_in_mb is not None else 8192
            net = request.networking if request.networking is not None else True
            vg = request.vgpu if request.vgpu is not None else True
            install_claude = bool(getattr(request, "consumer_install_claude", None))
            config_xml = _build_sandbox_xml_consumer(
                host_folder,
                memory_mb=mem,
                vgpu=vg,
                networking=net,
                install_claude_desktop=install_claude,
            )
        else:
            config_xml = request.config_xml

        with tempfile.NamedTemporaryFile(
            suffix=".wsb", delete=False, mode="w", encoding="utf-8", newline="\r\n"
        ) as tmp:
            tmp.write(config_xml)
            tmp_path = tmp.name

        logger.debug("Launching sandbox with config: %s", tmp_path)
        wsb_exe = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "WindowsSandbox.exe")
        if os.path.isfile(wsb_exe):
            await asyncio.create_subprocess_exec(
                wsb_exe,
                tmp_path,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        else:
            await asyncio.create_subprocess_shell(
                f'start "" "{tmp_path}"',
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        return {
            "status": "success",
            "message": "Windows Sandbox launch initiated",
            "temp_file": tmp_path,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error launching sandbox: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/apps")
async def get_apps():
    """Get all webapps from the central registry."""
    if not os.path.exists(REGISTRY_PATH):
        logger.error(f"Registry not found at {REGISTRY_PATH}")
        return {"webapps": []}

    try:
        with open(REGISTRY_PATH, encoding="utf-8") as f:
            data = json.load(f)
            return data
    except Exception as e:
        logger.error(f"Error reading registry: {e}")
        return {"webapps": []}


@app.get("/api/v1/apps/check")
async def check_apps_health():
    """Check which registered apps are actually running by pinging their ports."""
    import socket as _socket

    if not os.path.exists(REGISTRY_PATH):
        return {"statuses": {}}
    with open(REGISTRY_PATH, encoding="utf-8") as f:
        registry = json.load(f)
    statuses = {}
    for app in registry.get("webapps", []):
        port = app.get("port")
        app_id = app.get("id", "")
        if not port:
            statuses[app_id] = "unknown"
            continue
        try:
            with await asyncio.to_thread(_socket.create_connection, ("127.0.0.1", port), timeout=1):
                statuses[app_id] = "running"
        except (ConnectionRefusedError, OSError):
            statuses[app_id] = "stopped"
        except Exception:
            statuses[app_id] = "unknown"
    return {"statuses": statuses}


@app.post("/api/v1/apps/{app_id}/start")
async def start_fleet_app(app_id: str):
    """Start a fleet app by running its start command."""
    import subprocess as _sub

    if not os.path.exists(REGISTRY_PATH):
        raise HTTPException(status_code=500, detail="Registry not found")
    with open(REGISTRY_PATH, encoding="utf-8") as f:
        registry = json.load(f)
    for app in registry.get("webapps", []):
        if app.get("id") == app_id:
            repo = app.get("repo_path", "")
            cmd = app.get("start_command", "")
            if not cmd:
                raise HTTPException(status_code=400, detail="No start command configured")
            try:
                # Run in background
                _sub.Popen(
                    cmd,
                    cwd=repo if os.path.isdir(repo) else None,
                    shell=True,
                    creationflags=_sub.CREATE_NEW_CONSOLE,
                )
                return {"status": "started", "app_id": app_id}
            except Exception as e:
                raise HTTPException(status_code=500, detail=str(e))
    raise HTTPException(status_code=404, detail=f"App '{app_id}' not found in registry")


# ── Fleet Installer ────────────────────────────────────────────────────────────


class FleetInstallRequest(BaseModel):
    repos: list[str]  # repo IDs from the registry
    install_dir: str = "C:\\Fleet"  # where to clone
    setup_venv: bool = True
    setup_npm: bool = True


@app.post("/api/v1/fleet/install-script")
async def fleet_install_script(request: FleetInstallRequest):
    """Generate a PowerShell script that clones and installs selected fleet repos."""
    if not os.path.exists(REGISTRY_PATH):
        raise HTTPException(status_code=500, detail="Registry not found")

    with open(REGISTRY_PATH, encoding="utf-8") as f:
        registry = json.load(f)

    webapps = registry.get("webapps", [])
    selected = [w for w in webapps if w.get("id") in request.repos]

    lines = [
        "# Fleet Install Script (generated by virtualization-mcp)",
        "# Run this in PowerShell as Admin inside your VM or sandbox.",
        "",
        f"$fleetDir = '{request.install_dir}'",
        "Write-Host '=== Fleet Install ===' -ForegroundColor Cyan",
        "Write-Host ('Installing ' + " + str(len(selected)) + " + ' repos to ' + $fleetDir)",
        "",
        "if (-not (Test-Path $fleetDir)) { New-Item -ItemType Directory -Path $fleetDir -Force | Out-Null }",
        "Set-Location $fleetDir",
        "",
    ]

    for app in selected:
        repo_path = app.get("repo_path", "")
        repo_id = app.get("id", "unknown")
        label = app.get("label", repo_id)
        start_cmd = app.get("start_command", "")

        # Extract GitHub URL from repo_path or use generic
        gh_url = f"https://github.com/sandraschi/{repo_id}.git"

        lines += [
            "",
            f"# === {label} ===",
            f"Write-Host 'Cloning {label}...' -ForegroundColor Yellow",
            f"if (-not (Test-Path '{repo_id}')) {{",
            f"    git clone {gh_url}",
            "} else {",
            "    Write-Host '  Already exists, pulling...' -ForegroundColor Gray",
            f"    Set-Location '{repo_id}'",
            "    git pull",
            "    Set-Location $fleetDir",
            "}",
            f"Set-Location '{repo_id}'",
        ]

        # Detect and setup
        lines += [
            "# Python venv setup",
            "if (Test-Path 'requirements.txt') {",
            "    Write-Host '  Installing Python deps...' -ForegroundColor Yellow",
            "    pip install -r requirements.txt 2>&1 | Out-Null",
            "}",
            "if (Test-Path 'pyproject.toml') {",
            "    Write-Host '  Installing Python package...' -ForegroundColor Yellow",
            "    pip install -e . 2>&1 | Out-Null",
            "}",
            "# npm setup",
            "if (Test-Path 'package.json') {",
            "    Write-Host '  Installing npm deps...' -ForegroundColor Yellow",
            "    npm install 2>&1 | Out-Null",
            "}",
            "Set-Location $fleetDir",
        ]

    lines += [
        "",
        "Write-Host '=== Fleet install complete ===' -ForegroundColor Green",
        "Write-Host ('Repos installed in: ' + $fleetDir) -ForegroundColor Cyan",
    ]

    script = "\n".join(lines)
    return {"script": script, "repos": selected, "install_dir": request.install_dir}


_COLD_INSTALL_MANIFEST = os.path.join(
    _repo_root, "..", "mcp-central-docs", "scripts", "fleet-cold-install-manifest.json"
)
_COLD_INSTALL_MANIFEST = os.path.normpath(_COLD_INSTALL_MANIFEST)
_STDIO_SMOKE_SCRIPT = os.path.normpath(
    os.path.join(_repo_root, "..", "mcp-central-docs", "scripts", "stdio_mcp_smoke.py")
)
_SANDBOX_RUNS_ROOT = os.path.normpath(os.path.join(_repo_root, "..", "_sandbox_runs"))


class FleetInstallMcpbRequest(BaseModel):
    repo: str
    releases_url: str = ""
    asset_name: str = ""
    run_dir: str = ""


class FleetStdioSmokeRequest(BaseModel):
    command: str
    args: list[str] = []
    timeout_sec: float = 12.0
    env: dict[str, str] = {}
    cwd: str = ""


class FleetInstallRunRequest(BaseModel):
    script: str
    run_dir: str = ""
    label: str = "install"


def _load_cold_install_entry(repo: str) -> dict[str, Any] | None:
    if not os.path.isfile(_COLD_INSTALL_MANIFEST):
        return None
    with open(_COLD_INSTALL_MANIFEST, encoding="utf-8-sig") as f:
        rows = json.load(f)
    for row in rows:
        if row.get("repo") == repo:
            return row
    return None


def _github_latest_mcpb_asset(owner: str, repo: str, asset_hint: str = "") -> dict[str, Any]:
    api = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    headers = {"User-Agent": "virtualization-mcp-fleet-install"}
    token = os.getenv("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(api, headers=headers)
    with urllib.request.urlopen(req, timeout=25) as resp:
        release = json.loads(resp.read().decode())
    asset = None
    for a in release.get("assets") or []:
        name = a.get("name") or ""
        if name.endswith(".mcpb") and (not asset_hint or name == asset_hint):
            asset = a
            break
    if not asset:
        for a in release.get("assets") or []:
            if (a.get("name") or "").endswith(".mcpb"):
                asset = a
                break
    if not asset:
        return {"ok": False, "error": "No .mcpb asset on latest release"}
    return {
        "ok": True,
        "asset_name": asset.get("name"),
        "download_url": asset.get("browser_download_url"),
        "release_tag": release.get("tag_name"),
    }


def _build_mcpb_install_script(download_url: str, asset_name: str, repo: str) -> str:
    return "\n".join(
        [
            "# Fleet mcpb install (generated by virtualization-mcp)",
            f"# Repo: {repo}",
            "$ErrorActionPreference = 'Stop'",
            "$pkgDir = Join-Path $env:USERPROFILE 'Downloads\\fleet-mcpb'",
            "if (-not (Test-Path $pkgDir)) { New-Item -ItemType Directory -Path $pkgDir -Force | Out-Null }",
            f"$asset = '{asset_name}'",
            "$out = Join-Path $pkgDir $asset",
            f"Write-Host 'Downloading {asset_name}...' -ForegroundColor Cyan",
            f"Invoke-WebRequest -Uri '{download_url}' -OutFile $out -UseBasicParsing",
            "if (-not (Get-Command npx -ErrorAction SilentlyContinue)) {",
            "  Write-Host 'npx missing - install Node.js LTS first' -ForegroundColor Red",
            "  exit 1",
            "}",
            "Write-Host 'Running mcpb install...' -ForegroundColor Yellow",
            "npx --yes @anthropic-ai/mcpb@latest install $out",
            "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }",
            "Write-Host 'mcpb install complete' -ForegroundColor Green",
        ]
    )


@app.post("/api/v1/fleet/install-mcpb")
async def fleet_install_mcpb(request: FleetInstallMcpbRequest):
    """Download latest .mcpb and generate sandbox/host install script."""
    entry = _load_cold_install_entry(request.repo)
    owner = (entry or {}).get("githubOwner") or "sandraschi"
    gh_repo = (entry or {}).get("githubRepo") or request.repo
    asset_hint = request.asset_name or (entry or {}).get("mcpbAssetName") or ""
    releases_url = request.releases_url or (entry or {}).get("mcpbReleasesUrl") or ""

    asset_info = await asyncio.to_thread(_github_latest_mcpb_asset, owner, gh_repo, asset_hint)
    if not asset_info.get("ok"):
        return {
            "success": False,
            "repo": request.repo,
            "error": asset_info.get("error", "mcpb asset lookup failed"),
            "releases_url": releases_url or f"https://github.com/{owner}/{gh_repo}/releases",
        }

    script = _build_mcpb_install_script(
        asset_info["download_url"],
        asset_info["asset_name"],
        request.repo,
    )
    run_dir = request.run_dir or os.path.join(
        _SANDBOX_RUNS_ROOT, __import__("datetime").datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    )
    os.makedirs(run_dir, exist_ok=True)
    script_path = os.path.join(run_dir, f"{request.repo}-mcpb-install.ps1")
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(script)

    return {
        "success": True,
        "repo": request.repo,
        "asset_name": asset_info["asset_name"],
        "release_tag": asset_info.get("release_tag"),
        "script": script,
        "script_path": script_path,
        "run_dir": run_dir,
        "hint": "Run script inside consumer sandbox (C:\\Assets mapped) or on host for smoke prep",
    }


@app.post("/api/v1/fleet/stdio-smoke")
async def fleet_stdio_smoke(request: FleetStdioSmokeRequest):
    """Run MCP stdio initialize smoke (host execution)."""
    import subprocess as _sub

    if not os.path.isfile(_STDIO_SMOKE_SCRIPT):
        raise HTTPException(status_code=500, detail=f"Smoke script missing: {_STDIO_SMOKE_SCRIPT}")

    cmd = [
        sys.executable,
        _STDIO_SMOKE_SCRIPT,
        "--timeout",
        str(request.timeout_sec),
    ]
    if request.cwd:
        cmd.extend(["--cwd", request.cwd])
    for key, value in (request.env or {}).items():
        cmd.extend(["--env", f"{key}={value}"])
    cmd.extend(["--", request.command, *request.args])
    try:
        proc = await asyncio.to_thread(
            _sub.run,
            cmd,
            capture_output=True,
            text=True,
            timeout=max(30, int(request.timeout_sec) + 10),
        )
        payload: dict[str, Any] = {}
        if proc.stdout.strip():
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError:
                payload = {"ok": False, "error": "Invalid JSON from smoke helper", "log": proc.stdout[-2000:]}
        ok = proc.returncode == 0 and bool(payload.get("ok"))
        return {
            "success": ok,
            "ok": ok,
            "command": request.command,
            "args": request.args,
            "returncode": proc.returncode,
            "result": payload,
            "stderr": (proc.stderr or "")[-1000:],
        }
    except Exception as e:
        return {"success": False, "ok": False, "error": str(e)}


@app.post("/api/v1/fleet/install-run")
async def fleet_install_run(request: FleetInstallRunRequest):
    """Persist install script to sandbox runs folder for mapped-folder execution."""
    run_dir = request.run_dir or os.path.join(
        _SANDBOX_RUNS_ROOT, __import__("datetime").datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    )
    os.makedirs(run_dir, exist_ok=True)
    safe_label = "".join(c if c.isalnum() or c in "-_" else "-" for c in request.label)
    script_path = os.path.join(run_dir, f"{safe_label}.ps1")
    # No personality handling needed for install-run; original logic retained.
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(request.script)
    log_path = os.path.join(run_dir, f"{safe_label}.log")
    return {
        "success": True,
        "script_path": script_path,
        "log_path": log_path,
        "run_dir": run_dir,
        "hint": "Copy script into consumer sandbox mapped folder and run via Run-Consumer extension or manual PS",
    }


class NakedTestRequest(BaseModel):
    repo: str  # owner/name or https URL
    branch: str = "main"
    observe_sec: int = 90
    health_url: str = ""
    memory_in_mb: int | None = 8192
    e2e_click: bool = False  # full-stack webapp CUA clickthrough after the start gate


NAKED_TEST_FILES = (
    "Run-NakedTest.cmd",
    "Invoke-NakedTest.ps1",
    "Invoke-E2EClick.py",
    "lib\\Winget-Bootstrap.ps1",
)


def _norm_origin_url(url: str) -> str:
    """Normalize a git origin URL to owner/name (or bare name) lowercase."""
    u = url.strip().lower().removesuffix(".git")
    u = re.sub(r"^(https?://github\.com/|git@github\.com:)", "", u)
    return u


def _resolve_local_repo(repos_root: str, repo: str) -> str:
    """Resolve a naked-test repo value to a local checkout dir (or "").

    Accepts bare names (winrar-mcp), owner/name (sandraschi/winrar-mcp) and
    https/ssh URLs. Matches by directory name first, then by .git/config
    origin URL, so quick-pick owner/name values test the local checkout
    instead of cloning from GitHub (auth doom for private fleet repos plus
    a wrong default branch).
    """
    cands: list[str] = []
    if repo.startswith("http"):
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+?)(?:\.git)?/?$", repo)
        if m:
            cands.append(m.group(1).split("/")[-1])
    elif "@" in repo and ":" in repo and "/" in repo:  # git@github.com:owner/name(.git)
        cands.append(repo.rsplit("/", 1)[-1].removesuffix(".git"))
    elif "/" in repo and " " not in repo:
        cands.append(repo.rsplit("/", 1)[-1])
    else:
        cands.append(repo)
    cands.append(repo)
    seen: set[str] = set()
    for cand in cands:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        direct = os.path.normpath(os.path.join(repos_root, cand))
        if os.path.isdir(os.path.join(direct, ".git")):
            return direct
    want = _norm_origin_url(repo)
    try:
        for item in sorted(os.listdir(repos_root)):
            cfg = os.path.join(repos_root, item, ".git", "config")
            if not os.path.isfile(cfg):
                continue
            try:
                with open(cfg, encoding="utf-8") as f:
                    gc = f.read()
            except Exception as e:
                logger.debug(f"Skipping unreadable git config {cfg}: {e}")
                continue
            for mu in re.finditer(r"url\s*=\s*([^\r\n]+)", gc):
                norm = _norm_origin_url(mu.group(1))
                if norm == want or ("/" not in want and norm.endswith("/" + want)):
                    return os.path.normpath(os.path.join(repos_root, item))
    except Exception as e:
        logger.debug(f"naked-test local repo scan failed: {e}")
    return ""


_JOB_ID_RE = None


def _valid_job_id(job_id: str) -> bool:
    global _JOB_ID_RE
    if _JOB_ID_RE is None:
        import re as _re

        _JOB_ID_RE = _re.compile(r"^[A-Za-z0-9_-]{1,64}$")
    return bool(_JOB_ID_RE.match(job_id or ""))


# Singleton lifecycle budgets for naked-test dispatch. WindowsSandbox.exe
# returns as soon as the new instance is *requested*; the old VM keeps
# shutting down asynchronously, and a relaunch into that window wedges
# with zero LogonCommand output (fleet 2026-09-20, 2026-10-25 shard 2/4:
# 22x harness wedge). So: serialize on a lock, hard-terminate with kill
# escalation, verify teardown BEFORE launching, verify boot via job-dir
# markers, and never launch into a still-present singleton.
NAKED_BOOT_VERIFY_SEC = 240
NAKED_TEARDOWN_WAIT_SEC = 90
NAKED_LAUNCH_GRACE_SEC = 20

# Settle delay after the previous sandbox is confirmed gone, before the next
# launch. Teardown-complete (no process) is not the same as hypervisor
# resources released: relaunching into the release window wedges the
# LogonCommand with zero markers. The 11-01/11-08/11-22 matrices show the
# signature: alternating harness-no-boot / start-health-timeout across
# repos (different repos each run = environmental, not per-repo).
NAKED_SETTLE_SEC = 60

# Background naked-test lifecycles (kept to avoid GC of asyncio Tasks).
_NAKED_TASKS: set = set()

# Singleton mutex: concurrent dispatches interleave terminate/launch and
# wedge every instance after the first. Matrix pollers must queue here.
_NAKED_SINGLETON_LOCK: asyncio.Lock | None = None


def _naked_singleton_lock() -> asyncio.Lock:
    global _NAKED_SINGLETON_LOCK
    if _NAKED_SINGLETON_LOCK is None:
        _NAKED_SINGLETON_LOCK = asyncio.Lock()
    return _NAKED_SINGLETON_LOCK


def _naked_launch_markers(job_dir: str) -> bool:
    for name in ("RESULT.json", "PROGRESS.json", "naked-test-launch.log", "start-bat.log"):
        try:
            if os.path.isfile(os.path.join(job_dir, name)):
                return True
        except OSError:
            pass
    return False


async def _naked_wait_gone(timeout_sec: float) -> bool:
    from virtualization_mcp.utils.windows_sandbox_helper import WindowsSandboxHelper

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            if not WindowsSandboxHelper.is_sandbox_running():
                return True
        except Exception as e:
            logger.debug(f"Sandbox running check best-effort failed: {e}")
        await asyncio.sleep(2)
    try:
        gone = not WindowsSandboxHelper.is_sandbox_running()
    except Exception:
        return False
    if not gone:
        try:
            leftovers = WindowsSandboxHelper.sandbox_process_snapshot()
            logger.warning(f"naked-test: teardown incomplete, still present: {leftovers}")
        except Exception as e:
            logger.debug(f"Sandbox snapshot best-effort failed: {e}")
    return gone


def _naked_write_result(job_dir: str, *, failed_step: str, note: str) -> None:
    try:
        with open(os.path.join(job_dir, "RESULT.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "finished_utc": __import__("datetime").datetime.now(__import__("datetime").UTC).isoformat(),
                    "repo": "",
                    "branch": "",
                    "pass": False,
                    "failed_step": failed_step,
                    "note": note,
                    "steps": [],
                    "log_tail": [],
                },
                f,
                indent=2,
            )
    except OSError:
        pass


async def _naked_launch_once(config_xml: str) -> None:
    wsb_exe = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32", "WindowsSandbox.exe")
    with tempfile.NamedTemporaryFile(suffix=".wsb", delete=False, mode="w", encoding="utf-8", newline="\r\n") as tmp:
        tmp.write(config_xml)
        tmp_path = tmp.name
    if os.path.isfile(wsb_exe):
        await asyncio.create_subprocess_exec(
            wsb_exe, tmp_path, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
    else:
        await asyncio.create_subprocess_shell(
            f'start "" "{tmp_path}"', stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )


async def _naked_hard_teardown(job_id: str) -> tuple[bool, list]:
    """Bringdown ladder in a worker thread + elevated-task fallback.

    Returns (gone, still_running). The elevated fallback fires only when a
    stage hit AccessDenied (medium-integrity backend vs SYSTEM-owned vmmem);
    it is a no-op None when the one-time-admin task is not installed.
    """
    from virtualization_mcp.utils.windows_sandbox_helper import WindowsSandboxHelper

    try:
        detail = await asyncio.to_thread(WindowsSandboxHelper.terminate_active_sandbox_detailed)
    except Exception as e:
        logger.debug(f"naked-test {job_id}: bringdown ladder best-effort failed: {e}")
        detail = {"gone": False, "access_denied": False}
    if detail.get("gone"):
        return True, []
    if detail.get("access_denied"):
        logger.warning(f"naked-test {job_id}: teardown hit AccessDenied, trying elevated task")
        try:
            elevated = await asyncio.to_thread(WindowsSandboxHelper.elevated_teardown)
        except Exception as e:
            logger.debug(f"naked-test {job_id}: elevated teardown best-effort failed: {e}")
            elevated = False
        if elevated:
            return True, []
        if elevated is None:
            logger.warning(
                f"naked-test {job_id}: elevated teardown task not installed "
                "(run scripts/Install-SandboxTeardownTask.ps1 elevated, once)"
            )
    try:
        leftovers = WindowsSandboxHelper.sandbox_process_snapshot()
    except Exception:
        leftovers = []
    return False, leftovers


async def _naked_dispatch_lifecycle(job_id: str, job_dir: str, config_xml: str) -> None:
    """Own the singleton under a lock: hard teardown -> verify gone -> launch.

    Never launches into a still-present instance. Two failure notes are
    now distinct: "previous sandbox would not die" (bringdown failed, host
    issue, no launch attempted) vs "no boot markers after 240s, teardown
    was clean" (launch happened but LogonCommand/assets failed).
    """
    from virtualization_mcp.utils.windows_sandbox_helper import WindowsSandboxHelper

    async with _naked_singleton_lock():
        gone, leftovers = await _naked_hard_teardown(job_id)
        if not gone:
            logger.warning(f"naked-test {job_id}: refusing launch, previous still present: {leftovers}")
            _naked_write_result(
                job_dir,
                failed_step="harness",
                note=(
                    "Previous sandbox would not die (still present: "
                    f"{leftovers}). No launch attempted to avoid wedge. "
                    "If AccessDenied persists, run scripts/Install-SandboxTeardownTask.ps1 "
                    "elevated once for the SYSTEM fallback kill task."
                ),
            )
            return
        # Settle: let the hypervisor release the old VM before the next
        # launch. Verified-gone is not released (see NAKED_SETTLE_SEC).
        logger.info(f"naked-test {job_id}: previous gone, settling {NAKED_SETTLE_SEC}s before launch...")
        await asyncio.sleep(NAKED_SETTLE_SEC)
        for attempt in (1, 2):
            try:
                await _naked_launch_once(config_xml)
            except Exception as e:
                logger.warning(f"naked-test {job_id}: launch attempt {attempt} failed: {e}")
                await asyncio.sleep(10)
                continue
            # Fast-fail: if the launcher exited without a VM behind it,
            # don't burn the full 240s boot window.
            await asyncio.sleep(NAKED_LAUNCH_GRACE_SEC)
            if _naked_launch_markers(job_dir):
                logger.info(f"naked-test {job_id}: boot verified on attempt {attempt}")
                return
            try:
                launch_alive = WindowsSandboxHelper.is_sandbox_running()
            except Exception:
                launch_alive = True
            if not launch_alive:
                logger.warning(f"naked-test {job_id}: launcher produced no VM on attempt {attempt}, retrying")
                try:
                    WindowsSandboxHelper.terminate_active_sandbox()
                except Exception as e:
                    logger.debug(f"Sandbox terminate best-effort failed: {e}")
                await _naked_wait_gone(NAKED_TEARDOWN_WAIT_SEC)
                continue
            deadline = time.monotonic() + (NAKED_BOOT_VERIFY_SEC - NAKED_LAUNCH_GRACE_SEC)
            booted = False
            while time.monotonic() < deadline:
                if _naked_launch_markers(job_dir):
                    logger.info(f"naked-test {job_id}: boot verified on attempt {attempt}")
                    return
                await asyncio.sleep(5)
            logger.warning(f"naked-test {job_id}: no boot markers after attempt {attempt}, tearing down")
            gone, leftovers = await _naked_hard_teardown(job_id)
            if not gone:
                logger.warning(f"naked-test {job_id}: post-attempt teardown failed: {leftovers}")
                _naked_write_result(
                    job_dir,
                    failed_step="harness",
                    note=(
                        f"Sandbox wedged after attempt {attempt} and would not die "
                        f"(still present: {leftovers}). If AccessDenied persists, run "
                        "scripts/Install-SandboxTeardownTask.ps1 elevated once."
                    ),
                )
                return
        _naked_write_result(
            job_dir,
            failed_step="harness",
            note=(
                f"No boot markers within {NAKED_BOOT_VERIFY_SEC}s on either attempt, "
                "teardown was clean both times. Suspect LogonCommand/assets mapping "
                "(C:\\Assets\\Run-NakedTest.cmd), not a lingering singleton."
            ),
        )


def _build_sandbox_xml_naked(
    assets_folder: str,
    job_folder: str,
    memory_mb: int = 8192,
    vgpu: bool = True,
    networking: bool = True,
) -> str:
    """WSB: naked-test - maps payloads to C:\\Assets and job dir to C:\\Job,
    runs Run-NakedTest.cmd at logon. Sandbox writes RESULT.json to C:\\Job."""
    import xml.sax.saxutils as sax

    assets_escaped = sax.escape(assets_folder)
    job_escaped = sax.escape(job_folder)
    return f"""<Configuration>
<MappedFolders>
<MappedFolder>
<HostFolder>{assets_escaped}</HostFolder>
<SandboxFolder>C:\\Assets</SandboxFolder>
<ReadOnly>false</ReadOnly>
</MappedFolder>
<MappedFolder>
<HostFolder>{job_escaped}</HostFolder>
<SandboxFolder>C:\\Job</SandboxFolder>
<ReadOnly>false</ReadOnly>
</MappedFolder>
</MappedFolders>
<VGpu>{"Enable" if vgpu else "Disable"}</VGpu>
<Networking>{"Enable" if networking else "Disable"}</Networking>
<MemoryInMB>{memory_mb}</MemoryInMB>
<LogonCommand>
<Command>cmd.exe /c C:\\Assets\\Run-NakedTest.cmd</Command>
</LogonCommand>
</Configuration>"""


@app.post("/api/v1/fleet/naked-test")
async def fleet_naked_test(request: NakedTestRequest):
    """Start an automated naked-install test: repo name in, RESULT.json out.

    Body: {repo: owner/name or URL, branch, observe_sec, health_url}.
    health_url "none" opts out of the derived dashboard URL for repos whose
    root start.bat serves no HTTP (alive-process gate instead).
    Creates a job dir, writes spec.json, launches a consumer sandbox whose
    logon payload clones, smoke-gates (just --list) and observes start.bat.
    Poll GET /api/v1/fleet/naked-test/{job_id} for progress.
    """
    # Fail fast when this backend itself sits in Session 0 (service/SYSTEM):
    # WindowsSandbox.exe launched from there never produces a LogonCommand
    # boot, so every dispatched job would burn the full boot budget (240s x2
    # per repo, hours per shard) and report harness/no-boot-markers. Refuse
    # with 503 so the matrix records a clear beat instead of a 4.5h red run.
    if sys.platform == "win32":
        try:
            _sess_probe = await asyncio.to_thread(
                subprocess.run,
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "$p = Get-NetTCPConnection -LocalPort 10701 -State Listen"
                    " -ErrorAction SilentlyContinue | Select-Object -First 1;"
                    " if ($p) { (Get-Process -Id $p.OwningProcess"
                    " -ErrorAction SilentlyContinue).SessionId }",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if (_sess_probe.stdout or "").strip() == "0":
                raise HTTPException(
                    status_code=503,
                    detail="harness backend is in Session 0 (service/SYSTEM) - "
                    "sandbox jobs launched from there never boot. Stop the "
                    "Session 0 backend, then in your console run "
                    "D:\\Dev\\repos\\virtualization-mcp\\webapp\\start.ps1 "
                    "so port 10701 is owned from the interactive session.",
                )
        except HTTPException:
            raise
        except Exception as _e:
            logger.debug(f"naked-test session guard best-effort failed: {_e}")
    repo = (request.repo or "").strip()
    if not repo:
        raise HTTPException(status_code=400, detail="repo is required (owner/name or https URL)")

    repos_root = os.path.normpath(os.path.join(_repo_root, ".."))
    local_repo = _resolve_local_repo(repos_root, repo)
    if not local_repo and not repo.startswith("http"):
        raise HTTPException(
            status_code=400,
            detail=f"repo '{repo}' not found in workspace {repos_root} - paste a full https URL to test a remote repo",
        )
    if local_repo:
        # The sandbox tests committed HEAD (bare clone) - uncommitted WIP
        # would silently NOT travel. Refuse instead of testing the wrong code.
        try:
            git_full = r"C:\Program Files\Git\cmd\git.exe"
            git_exe = git_full if os.path.isfile(git_full) else "git"
            dirty = await asyncio.to_thread(
                subprocess.run,
                [git_exe, "-C", local_repo, "status", "--porcelain"],
                check=True,
                capture_output=True,
                text=True,
            )
            dirty_files = [line for line in (dirty.stdout or "").splitlines() if line.strip()]
            if dirty_files:
                shown = "\n".join(dirty_files[:20])
                more = f"\n... and {len(dirty_files) - 20} more" if len(dirty_files) > 20 else ""
                raise HTTPException(
                    status_code=409,
                    detail=f"local checkout {local_repo} has {len(dirty_files)} uncommitted change(s) - "
                    f"commit or stash first, the sandbox would test committed HEAD without them:\n{shown}{more}",
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.debug(f"naked-test dirty check best-effort failed for {local_repo}: {e}")
    repo_url = ""
    branch = (request.branch or "main").strip() or "main"
    health_url = request.health_url or ""
    # Opt-out for repos whose root start.bat serves no HTTP (MCP-server
    # entrypoints): "none" skips the derived dashboard URL so the harness
    # uses the alive-process gate (same as scripts/just/naked-test.ps1).
    if health_url.strip().lower() == "none":
        health_url = ""

    if os.path.isfile(os.path.join(local_repo, ".git", "config")):
        try:
            with open(os.path.join(local_repo, ".git", "config"), encoding="utf-8") as gf:
                gc = gf.read()
            # Prefer [remote "origin"] url: first-url-wins would grab a
            # submodule file:// url listed above the remote.
            m = re.search(r'\[remote\s+"origin"\][^\[]*?url\s*=\s*([^\r\n]+)', gc)
            if not m:
                m = re.search(r"url\s*=\s*([^\r\n]+)", gc)
            if m:
                repo_url = m.group(1).strip()
            if branch == "main":
                mb = re.search(r'\[branch\s+"([^"]+)"\]', gc)
                if mb:
                    branch = mb.group(1).strip()
        except Exception as e:
            logger.debug(f"naked-test git branch scan best-effort failed: {e}")

    if not repo_url:
        if repo.startswith("http"):
            repo_url = repo
        elif "/" in repo and " " not in repo:
            repo_url = f"https://github.com/{repo}.git"
        else:
            repo_url = f"https://github.com/sandraschi/{repo}.git"

    if not health_url and os.path.isfile(os.path.join(local_repo, "fleet-start.config.ps1")):
        try:
            with open(os.path.join(local_repo, "fleet-start.config.ps1"), encoding="utf-8") as fcf:
                fc = fcf.read()
            mb_port = re.search(r"BackendPort\s*=\s*(\d+)", fc)
            mb_path = re.search(r"HealthPath\s*=\s*['\"]([^'\"]+)['\"]", fc)
            if mb_port and mb_path:
                health_url = f"http://127.0.0.1:{mb_port.group(1)}{mb_path.group(1)}"
        except Exception as e:
            logger.debug(f"naked-test fleet-start health scan best-effort failed: {e}")

    frontend_url = ""
    if os.path.isfile(os.path.join(local_repo, "fleet-start.config.ps1")):
        try:
            with open(os.path.join(local_repo, "fleet-start.config.ps1"), encoding="utf-8") as fcf2:
                fc2 = fcf2.read()
            mb_front = re.search(r"FrontendPort\s*=\s*(\d+)", fc2)
            if mb_front:
                frontend_url = f"http://127.0.0.1:{mb_front.group(1)}/"
        except Exception as e:
            logger.debug(f"naked-test frontend port scan best-effort failed: {e}")

    observe = max(15, min(int(request.observe_sec or 90), 1200))

    host_folder = ASSETS_SANDBOX
    if not os.path.isdir(host_folder):
        raise HTTPException(status_code=500, detail=f"Sandbox assets missing: {host_folder}")
    for required in NAKED_TEST_FILES:
        rp = os.path.join(host_folder, required.replace("\\", os.sep))
        if not os.path.isfile(rp):
            raise HTTPException(status_code=500, detail=f"Missing {required} in {host_folder}")

    stamp = __import__("datetime").datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    safe_repo = "".join(c if c.isalnum() or c in "-_" else "-" for c in repo_url.split("/")[-1].replace(".git", ""))
    job_id = f"naked-{safe_repo}-{stamp}"
    job_dir = os.path.join(_SANDBOX_RUNS_ROOT, job_id)
    os.makedirs(job_dir, exist_ok=True)

    local_repo_in_sandbox = ""
    if local_repo and os.path.isdir(os.path.join(local_repo, ".git")):
        bare_git_path = os.path.join(job_dir, "repo.git")
        try:
            # Fleet standard (AGENTS.md): full git path, never bare "git".
            git_full = r"C:\Program Files\Git\cmd\git.exe"
            git_exe = git_full if os.path.isfile(git_full) else "git"
            await asyncio.to_thread(
                subprocess.run,
                [git_exe, "clone", "--bare", "--no-local", local_repo, bare_git_path],
                check=True,
                capture_output=True,
            )
            if os.path.isdir(bare_git_path):
                local_repo_in_sandbox = r"C:\Job\repo.git"
            else:
                raise RuntimeError(f"bare clone produced no repo at {bare_git_path}")
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f"local bare clone of {local_repo} failed: {e} - refusing URL fallback for a local repo",
            ) from e

    with open(os.path.join(job_dir, "spec.json"), "w", encoding="utf-8") as f:
        json.dump(
            {
                "repo_url": repo_url,
                "local_repo": local_repo_in_sandbox,
                "branch": branch,
                "observe_sec": observe,
                "health_url": health_url,
                "frontend_url": frontend_url,
                "e2e_click": bool(request.e2e_click),
            },
            f,
            indent=2,
        )

    mem = request.memory_in_mb if request.memory_in_mb is not None else 8192
    config_xml = _build_sandbox_xml_naked(host_folder, job_dir, memory_mb=mem)
    try:
        # Hand the singleton lifecycle (teardown wait, launch, boot
        # verification, one retry) to a background task so dispatch
        # stays fast for the matrix poller.
        task = asyncio.create_task(_naked_dispatch_lifecycle(job_id, job_dir, config_xml))
        _NAKED_TASKS.add(task)
        task.add_done_callback(_NAKED_TASKS.discard)
        return {
            "success": True,
            "job_id": job_id,
            "repo": repo_url,
            "branch": branch,
            "run_dir": job_dir,
            "local_source": bool(local_repo_in_sandbox),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error launching naked test: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/fleet/naked-test/{job_id}")
async def fleet_naked_test_status(job_id: str):
    """Poll a naked-test job. Running until C:\\Job\\RESULT.json appears."""
    if not _valid_job_id(job_id):
        raise HTTPException(status_code=400, detail="invalid job_id")
    job_dir = os.path.join(_SANDBOX_RUNS_ROOT, job_id)
    if not os.path.isdir(job_dir):
        raise HTTPException(status_code=404, detail=f"unknown job: {job_id}")
    result_path = os.path.join(job_dir, "RESULT.json")
    try:
        files = sorted(os.listdir(job_dir))
    except Exception:
        files = []
    if not os.path.isfile(result_path):
        return {"success": True, "job_id": job_id, "status": "running", "files": files, "run_dir": job_dir}
    try:
        with open(result_path, encoding="utf-8-sig") as f:
            result = json.load(f)
    except Exception as e:
        return {"success": False, "job_id": job_id, "status": "error", "error": f"RESULT.json unreadable: {e}"}
    result.setdefault("status", "finished")
    result["job_id"] = job_id
    return result


@app.get("/api/v1/fleet/naked-test")
async def list_fleet_naked_tests(limit: int = 20):
    """List recent naked test runs with summary statuses."""
    if not os.path.isdir(_SANDBOX_RUNS_ROOT):
        return {"success": True, "jobs": []}

    jobs = []
    try:
        entries = sorted(os.listdir(_SANDBOX_RUNS_ROOT), reverse=True)
    except Exception as e:
        logger.error(f"Error listing sandbox runs root: {e}")
        return {"success": False, "error": str(e), "jobs": []}

    for entry in entries:
        if not entry.startswith("naked-"):
            continue
        job_dir = os.path.join(_SANDBOX_RUNS_ROOT, entry)
        if not os.path.isdir(job_dir):
            continue

        spec = {}
        spec_file = os.path.join(job_dir, "spec.json")
        if os.path.isfile(spec_file):
            try:
                with open(spec_file, encoding="utf-8") as sf:
                    spec = json.load(sf)
            except Exception as e:
                logger.debug(f"naked-test list: unreadable spec {spec_file}: {e}")

        result = None
        result_file = os.path.join(job_dir, "RESULT.json")
        status = "running"
        if os.path.isfile(result_file):
            try:
                with open(result_file, encoding="utf-8-sig") as rf:
                    result = json.load(rf)
                status = "finished"
            except Exception:
                status = "error"

        jobs.append(
            {
                "job_id": entry,
                "status": status,
                "repo": spec.get("repo_url", ""),
                "branch": spec.get("branch", "main"),
                "observe_sec": spec.get("observe_sec", 90),
                "pass": result.get("pass") if result else None,
                "failed_step": result.get("failed_step", "") if result else "",
                "note": result.get("note", "") if result else "",
                "finished_utc": result.get("finished_utc") if result else None,
                "created_time": os.path.getctime(job_dir),
            }
        )
        if len(jobs) >= limit:
            break

    return {"success": True, "jobs": jobs}


@app.get("/api/v1/fleet/naked-test-repos")
async def list_fleet_candidate_repos():
    """List fleet repositories in the workspace suitable for naked install testing."""
    repos_root = os.path.normpath(os.path.join(_repo_root, ".."))
    fleet = []
    default_candidates = [
        {
            "name": "virtualization-mcp",
            "repo": "sandraschi/virtualization-mcp",
            "description": "VM & Sandbox fleet harness (this repo)",
        },
        {"name": "calibre-mcp", "repo": "sandraschi/calibre-mcp", "description": "E-book management FastMCP server"},
        {"name": "speech-mcp", "repo": "sandraschi/speech-mcp", "description": "Speech & voice synthesis service"},
        {
            "name": "on-ai-takeover",
            "repo": "sandraschi/on-ai-takeover",
            "description": "Fail-loud benchmark (no start.bat)",
        },
    ]
    if os.path.isdir(repos_root):
        try:
            for item in sorted(os.listdir(repos_root)):
                item_path = os.path.join(repos_root, item)
                if os.path.isdir(item_path) and not item.startswith(".") and not item.startswith("_"):
                    if os.path.isfile(os.path.join(item_path, "start.bat")) or os.path.isfile(
                        os.path.join(item_path, "justfile")
                    ):
                        actual_repo = f"sandraschi/{item}"
                        branch = "main"
                        git_cfg_path = os.path.join(item_path, ".git", "config")
                        if os.path.isfile(git_cfg_path):
                            try:
                                with open(git_cfg_path, encoding="utf-8") as gcf:
                                    gct = gcf.read()
                                m_url = re.search(
                                    r"url\s*=\s*(?:https?://github\.com/|git@github\.com:)([^/\s]+/[^/\s\.]+)", gct
                                )
                                if m_url:
                                    actual_repo = m_url.group(1).strip()
                                m_br = re.search(r'\[branch\s+"([^"]+)"\]', gct)
                                if m_br:
                                    branch = m_br.group(1).strip()
                            except Exception as e:
                                logger.debug(f"fleet naked-test repos branch scan best-effort failed: {e}")

                        fleet.append(
                            {
                                "name": item,
                                "repo": actual_repo,
                                "branch": branch,
                                "has_start_bat": os.path.isfile(os.path.join(item_path, "start.bat")),
                            }
                        )
        except Exception as e:
            logger.warning(f"Error scanning repos directory: {e}")

    if not fleet:
        fleet = default_candidates
    return {"success": True, "repos": fleet}


@app.post("/api/v1/chat")
async def chat_interaction(request: ChatRequest):
    """Handle AI chat using local LLM (Ollama/LM Studio) or Gemini fallback."""
    return await chat_service.ask(request)
    import json as _json
    import urllib.request as _req

    settings = _load_llm_settings()
    provider = settings.get("provider", "ollama")
    endpoint = settings.get("endpoint", "http://localhost:11434").rstrip("/")
    preferred_model = request.model or settings.get("model", "gemma4:e4b")

    # Load base system prompt or skill content
    system_prompt = "You are the SOTA Virtualization Assistant. You help manage VMs, Sandboxes, and the MCP Fleet."

    # Personality handling
    personality = getattr(request, "personality", None) or "professional"
    personality_instructions = {
        "professional": "",
        "pirate": "You speak like a pirate captain, using nautical terms and humor.",
        "sarcastic": "You respond with dry sarcasm and witty remarks.",
        "mentor": "You act as a supportive mentor, explaining patiently and encouraging the user.",
    }
    instr = personality_instructions.get(personality, "")
    if instr:
        system_prompt += f"\n\n{instr}"
    else:
        logger.warning("Unknown personality %s, defaulting to professional", personality)

    # Try to load the virtualization-expert skill to augment the prompt
    try:
        skills_dir = _get_skills_dir()
        if skills_dir:
            expert_skill_path = os.path.join(skills_dir, "virtualization-expert", "SKILL.md")
            if os.path.isfile(expert_skill_path):
                with open(expert_skill_path, encoding="utf-8") as f:
                    skill_content = f.read()
                # Strip YAML frontmatter if present
                if skill_content.startswith("---"):
                    end_fm = skill_content.find("---", 3)
                    if end_fm != -1:
                        skill_content = skill_content[end_fm + 3 :].strip()
                system_prompt += "\n\nUse the following skill guidelines when helping the user:\n" + skill_content
    except Exception as e:
        logger.warning("Could not load virtualization-expert skill for chat prompt: %s", e)

    # Build messages list for LLM payload
    messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": request.message}]
    reply = ""

    if provider == "ollama":
        try:
            # Probe available models to pick one that exists
            ollama_endpoint = endpoint
            # Auto-correct mismatched default port
            if "1234" in ollama_endpoint:
                ollama_endpoint = ollama_endpoint.replace("1234", "11434")

            try:
                _avail_req = await asyncio.to_thread(_req.urlopen, f"{ollama_endpoint}/api/tags", timeout=3)
                _avail_data = _json.loads(_avail_req.read())
                _models = [m["name"] for m in _avail_data.get("models", [])]
            except Exception:
                if ollama_endpoint != "http://localhost:11434":
                    try:
                        ollama_endpoint = "http://localhost:11434"
                        _avail_req = await asyncio.to_thread(_req.urlopen, f"{ollama_endpoint}/api/tags", timeout=3)
                        _avail_data = _json.loads(_avail_req.read())
                        _models = [m["name"] for m in _avail_data.get("models", [])]
                    except Exception:
                        _models = []
                else:
                    _models = []
        except Exception:
            _models = []

        _preferred = preferred_model
        if _preferred not in _models and _models:
            for _fallback in (
                "gemma4:e4b",
                "gemma4:e2b",
                "llama3.2:3b",
                "llama3.2:1b",
                "llama3.1:latest",
                "qwen2.5-coder:latest",
            ):
                if _fallback in _models:
                    _preferred = _fallback
                    break
            else:
                _preferred = _models[0]
        try:
            ollama_payload = _json.dumps(
                {
                    "model": _preferred,
                    "messages": messages,
                    "stream": False,
                }
            ).encode()
            oreq = _req.Request(
                f"{ollama_endpoint}/api/chat",
                data=ollama_payload,
                headers={"Content-Type": "application/json"},
            )
            with await asyncio.to_thread(_req.urlopen, oreq, timeout=120) as r:
                data = _json.loads(r.read())
                reply = data.get("message", {}).get("content", "")
                if reply:
                    return {"reply": reply, "provider": f"ollama ({_preferred})"}
        except Exception as e:
            logger.debug(f"Backend ollama chat attempt failed: {e}")

    if provider == "openai":
        try:
            saved_keys = _load_keys()
            api_key = saved_keys.get("OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", "")

            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

            openai_url = endpoint.rstrip("/")
            if not openai_url.endswith("/chat/completions"):
                if not openai_url.endswith("/v1"):
                    openai_url += "/v1"
                openai_url += "/chat/completions"

            openai_payload = _json.dumps(
                {
                    "model": preferred_model or "gpt-4o-mini",
                    "messages": messages,
                    "max_tokens": 1024,
                    "stream": False,
                }
            ).encode()

            oreq = _req.Request(
                openai_url,
                data=openai_payload,
                headers=headers,
            )
            with await asyncio.to_thread(_req.urlopen, oreq, timeout=60) as r:
                data = _json.loads(r.read())
                reply = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                if reply:
                    return {"reply": reply, "provider": f"openai compatible ({preferred_model})"}
        except Exception as e:
            logger.error("OpenAI compatible chat error: %s", e)

    if provider == "deepseek":
        try:
            saved_keys = _load_keys()
            api_key = saved_keys.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API_KEY", "")
            if not api_key:
                return {"reply": "DeepSeek API Key is missing. Please set it in Settings.", "provider": None}

            headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}

            url = endpoint.rstrip("/")
            if not url.endswith("/chat/completions"):
                if not url.endswith("/v1"):
                    url += "/v1"
                url += "/chat/completions"

            deepseek_payload = _json.dumps(
                {
                    "model": preferred_model or "deepseek-flash",
                    "messages": messages,
                    "max_tokens": 1024,
                    "stream": False,
                }
            ).encode()

            oreq = _req.Request(
                url,
                data=deepseek_payload,
                headers=headers,
            )
            with await asyncio.to_thread(_req.urlopen, oreq, timeout=60) as r:
                data = _json.loads(r.read())
                reply = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                if reply:
                    return {"reply": reply, "provider": f"deepseek ({preferred_model or 'deepseek-flash'})"}
        except Exception as e:
            logger.error("DeepSeek chat error: %s", e)
            return {"reply": f"DeepSeek API Error: {e}", "provider": None}

    if provider == "anthropic":
        try:
            saved_keys = _load_keys()
            api_key = saved_keys.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
            if not api_key:
                return {"reply": "Anthropic API Key is missing. Please set it in Settings.", "provider": None}

            headers = {"Content-Type": "application/json", "x-api-key": api_key, "anthropic-version": "2023-06-01"}

            anthropic_payload = _json.dumps(
                {
                    "model": preferred_model or "claude-3-5-sonnet-latest",
                    "messages": [{"role": "user", "content": prefix + request.message}],
                    "max_tokens": 1024,
                }
            ).encode()

            url = endpoint.rstrip("/")
            if "api.anthropic.com" in url and not url.endswith("/v1/messages"):
                if not url.endswith("/v1"):
                    url += "/v1"
                url += "/messages"
            elif not url.endswith("/messages") and "api.anthropic.com" not in url:
                pass
            else:
                url = "https://api.anthropic.com/v1/messages"

            oreq = _req.Request(
                url,
                data=anthropic_payload,
                headers=headers,
            )
            with await asyncio.to_thread(_req.urlopen, oreq, timeout=60) as r:
                data = _json.loads(r.read())
                reply = data.get("content", [{}])[0].get("text", "")
                if reply:
                    return {"reply": reply, "provider": f"anthropic ({preferred_model or 'claude-3-5-sonnet-latest'})"}
        except Exception as e:
            logger.error("Anthropic chat error: %s", e)
            return {"reply": f"Anthropic API Error: {e}", "provider": None}

    if provider == "gemini":
        try:
            saved_keys = _load_keys()
            api_key = saved_keys.get("GOOGLE_API_KEY") or os.environ.get("GOOGLE_API_KEY", "")
            if not api_key:
                return {"reply": "Google API Key is missing. Please set it in Settings.", "provider": None}

            model_name = preferred_model or "gemini-3.5-flash"
            if genai:
                try:
                    genai.configure(api_key=api_key)
                    gmodel = genai.GenerativeModel(model_name)
                    response = await asyncio.to_thread(gmodel.generate_content, prefix + request.message)
                    return {"reply": response.text, "provider": f"gemini ({model_name})"}
                except Exception as sdk_e:
                    logger.warning("Gemini SDK call failed, falling back to direct HTTP: %s", sdk_e)

            # Fallback to direct HTTP POST if SDK not available or failed
            headers = {"Content-Type": "application/json"}
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
            payload = _json.dumps({"contents": [{"parts": [{"text": prefix + request.message}]}]}).encode()

            oreq = _req.Request(url, data=payload, headers=headers)
            with await asyncio.to_thread(_req.urlopen, oreq, timeout=60) as r:
                data = _json.loads(r.read())
                reply = data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                if reply:
                    return {"reply": reply, "provider": f"gemini ({model_name})"}
        except Exception as e:
            logger.error("Gemini chat error: %s", e)
            return {"reply": f"Gemini API Error: {e}", "provider": None}

    if provider == "lm_studio" or not reply:
        try:
            lm_endpoint = endpoint if provider == "lm_studio" else "http://localhost:1234"
            # Auto-correct mismatched default port
            if provider == "lm_studio" and "11434" in lm_endpoint:
                lm_endpoint = lm_endpoint.replace("11434", "1234")

            lm_payload = _json.dumps(
                {
                    "model": preferred_model,
                    "messages": [{"role": "user", "content": prefix + request.message}],
                    "max_tokens": 1024,
                    "stream": False,
                }
            ).encode()
            lreq = _req.Request(
                f"{lm_endpoint}/v1/chat/completions",
                data=lm_payload,
                headers={"Content-Type": "application/json"},
            )
            try:
                with await asyncio.to_thread(_req.urlopen, lreq, timeout=60) as r:
                    data = _json.loads(r.read())
                    reply = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                    if reply:
                        return {"reply": reply, "provider": f"lm_studio ({preferred_model})"}
            except Exception as inner_e:
                # If custom failed and is not default, try fallback to default LM Studio port
                if lm_endpoint != "http://localhost:1234":
                    logger.warning("LM Studio custom endpoint failed, trying default: %s", inner_e)
                    lreq_fallback = _req.Request(
                        "http://localhost:1234/v1/chat/completions",
                        data=lm_payload,
                        headers={"Content-Type": "application/json"},
                    )
                    with await asyncio.to_thread(_req.urlopen, lreq_fallback, timeout=30) as r:
                        data = _json.loads(r.read())
                        reply = data.get("choices", [{}])[0].get("message", {}).get("content", "")
                        if reply:
                            return {"reply": reply, "provider": f"lm_studio default ({preferred_model})"}
                raise inner_e
        except Exception as e:
            logger.error("LM Studio chat error: %s", e)

    # Fallback: Gemini (if configured via legacy/fallback path)
    if chat_model:
        try:
            response = await asyncio.to_thread(chat_model.generate_content, prefix + request.message)
            return {"reply": response.text, "provider": "gemini"}
        except Exception as e:
            logger.error("Gemini chat error: %s", e)

    return {
        "reply": f"No LLM provider available at {endpoint}. Start Ollama (`ollama serve`), LM Studio, or set GOOGLE_API_KEY.",
        "provider": None,
    }


@app.post("/api/v1/chat/refine")
async def refine_prompt(request: RefinePromptRequest):
    """Refine a virtualization prompt using the active LLM."""
    if not request.prompt.strip():
        return {"refined": ""}

    refine_instruction = (
        "You are a prompt engineering assistant. Your task is to rewrite the user's input prompt to be "
        "clear, precise, and optimized for an AI virtualization assistant that controls VirtualBox and Hyper-V. "
        "Make it detailed, specifying parameter options (like RAM, CPUs) if implied or suggested by best practices, "
        "while keeping the core intent exactly the same. Do not output anything other than the raw refined prompt itself. "
        "Do not include intro/outro comments, explanations, formatting code blocks, or conversational text. Just return the refined prompt.\n\n"
        f"User Prompt: {request.prompt}\n\n"
        "Refined Prompt:"
    )

    chat_req = ChatRequest(message=refine_instruction, history=[], model=request.model)

    res = await chat_interaction(chat_req)
    refined = res.get("reply", "").strip()

    # Clean up markdown ticks if some LLMs append them
    if refined.startswith("```") and refined.endswith("```"):
        lines = refined.split("\n")
        if len(lines) > 2:
            refined = "\n".join(lines[1:-1]).strip()
        else:
            refined = refined.replace("```", "").strip()
    elif refined.startswith('"') and refined.endswith('"'):
        refined = refined[1:-1].strip()

    return {"refined": refined}


@app.post("/api/v1/vms")
async def create_vm(request: VMCreateRequest):
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        if request.provider == "hyperv":
            if not hasattr(service_manager.vm_service, "hyperv_manager"):
                raise HTTPException(status_code=503, detail="Hyper-V not available")
            result = await service_manager.vm_service.hyperv_manager.create_vm(
                name=request.name,
                memory_mb=request.memory_mb or 2048,
                disk_gb=request.disk_gb or 25,
            )
        elif request.provider == "vmware":
            vmw = getattr(service_manager.vm_service, "vmware_manager", None)
            if vmw is None or vmw.vmrun_path is None:
                raise HTTPException(status_code=503, detail="VMware vmrun not found. Install Workstation Pro (free).")
            result = await vmw.create_vm(
                request.name,
                memory_mb=request.memory_mb or 2048,
                cpus=request.cpus or 2,
                disk_gb=request.disk_gb or 40,
                iso_path=request.iso_path,
            )
        else:
            result = await asyncio.to_thread(
                service_manager.vm_service.create_vm,
                name=request.name,
                template=request.template,
                memory_mb=request.memory_mb,
                disk_gb=request.disk_gb,
                cpus=request.cpus,
            )
            # Apply network override if specified
            if request.network_mode and result.get("success", True):
                ops = getattr(service_manager.vm_service, "vbox_operations", None)
                if ops and hasattr(ops, "configure_network"):
                    await asyncio.to_thread(ops.configure_network, request.name, mode=request.network_mode)
                    result["network_mode"] = request.network_mode
            if request.iso_path:
                raw = request.iso_path.strip()
                logger.debug("ISO path raw: %r", raw)
                norm = os.path.normpath(os.path.abspath(raw))
                logger.debug("ISO path norm: %r", norm)
                logger.debug("ISO exists: isfile=%s exists=%s", os.path.isfile(norm), os.path.exists(norm))
                if os.path.isfile(norm):
                    await asyncio.to_thread(
                        service_manager.vm_service.attach_iso,
                        vm_name=request.name,
                        iso_path=norm,
                    )
                    result["iso_attached"] = norm
                else:
                    logger.warning("ISO path not found, skipping: %r", norm)
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating VM {request.name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/start")
async def start_vm(name: str, request: Request):
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")

    # Check if provider is specified in query or body
    provider = request.query_params.get("provider", "virtualbox")

    try:
        if provider == "hyperv":
            result = await service_manager.vm_service.hyperv_manager.start_vm(name)
        else:
            result = await asyncio.to_thread(service_manager.vm_service.start_vm, name)
        return result
    except Exception as e:
        logger.error(f"Error starting VM {name} ({provider}): {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/stop")
async def stop_vm(name: str, request: Request):
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")

    provider = request.query_params.get("provider", "virtualbox")

    try:
        if provider == "hyperv":
            result = await service_manager.vm_service.hyperv_manager.stop_vm(name)
        else:
            result = await asyncio.to_thread(service_manager.vm_service.stop_vm, name)
        return result
    except Exception as e:
        logger.error(f"Error stopping VM {name} ({provider}): {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/pause")
async def pause_vm(name: str, request: Request):
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")

    provider = request.query_params.get("provider", "virtualbox")

    try:
        if provider == "hyperv":
            result = await service_manager.vm_service.hyperv_manager.pause_vm(name)
        else:
            # Check current state first
            info = await asyncio.to_thread(service_manager.vm_service.vbox_manager.get_vm_info, name)
            state = info.get("VMState", "").lower()

            if state == "running":
                result = await asyncio.to_thread(service_manager.vm_service.vbox_manager.pause_vm, name)
                result = {
                    "status": "success",
                    "message": f"VM {name} paused",
                    "result": result,
                }
            else:
                result = {
                    "status": "error",
                    "message": f"VM {name} is in state {state}, cannot pause",
                }
        return result
    except Exception as e:
        logger.error(f"Error pausing VM {name} ({provider}): {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/resume")
async def resume_vm(name: str, request: Request):
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")

    provider = request.query_params.get("provider", "virtualbox")

    try:
        if provider == "hyperv":
            result = await service_manager.vm_service.hyperv_manager.resume_vm(name)
        else:
            result = await asyncio.to_thread(service_manager.vm_service.vbox_manager.resume_vm, name)
            result = {
                "status": "success",
                "message": f"VM {name} resumed",
                "result": result,
            }
        return result
    except Exception as e:
        logger.error(f"Error resuming VM {name} ({provider}): {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/snapshot")
async def create_snapshot(name: str, snapshot_request: VMSnapshotRequest, request: Request):
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    provider = request.query_params.get("provider", "virtualbox")
    try:
        if provider == "hyperv":
            return await service_manager.vm_service.hyperv_manager.create_checkpoint(
                name, snapshot_request.snapshot_name
            )
        result = await asyncio.to_thread(
            service_manager.vm_service.create_snapshot,
            name,
            snapshot_request.snapshot_name,
            snapshot_request.description,
        )
        return result
    except Exception as e:
        logger.error(f"Error creating snapshot for VM {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/vms/{name}/snapshots")
async def list_vm_snapshots(name: str, request: Request):
    """List all snapshots for a VM."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    provider = request.query_params.get("provider", "virtualbox")
    try:
        if provider == "hyperv":
            cps = await service_manager.vm_service.hyperv_manager.list_checkpoints(name)
            return {"status": "success", "snapshots": cps}
        result = await asyncio.to_thread(service_manager.vm_service.list_snapshots, name)
        return result
    except Exception as e:
        logger.error(f"Error listing snapshots for VM {name}: {e}")
        return {"status": "error", "snapshots": [], "error": str(e)}


@app.post("/api/v1/vms/{name}/restore")
async def restore_vm_snapshot(name: str, snapshot_request: VMSnapshotRequest, request: Request):
    """Restore a VM snapshot."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    provider = request.query_params.get("provider", "virtualbox")
    try:
        if provider == "hyperv":
            return await service_manager.vm_service.hyperv_manager.restore_checkpoint(
                name, snapshot_request.snapshot_name
            )
        result = await asyncio.to_thread(
            service_manager.vm_service.restore_snapshot, name, snapshot_request.snapshot_name
        )
        return result
    except Exception as e:
        logger.error(f"Error restoring snapshot for VM {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/delete-snapshot")
async def delete_vm_snapshot(name: str, snapshot_request: VMSnapshotRequest, request: Request):
    """Delete a VM snapshot."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    provider = request.query_params.get("provider", "virtualbox")
    try:
        if provider == "hyperv":
            return await service_manager.vm_service.hyperv_manager.remove_checkpoint(
                name, snapshot_request.snapshot_name
            )
        result = await asyncio.to_thread(
            service_manager.vm_service.delete_snapshot, name, snapshot_request.snapshot_name
        )
        return result
    except Exception as e:
        logger.error(f"Error deleting snapshot for VM {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.delete("/api/v1/vms/{name}")
async def delete_vm(name: str, request: Request):
    """Delete a VM (VirtualBox by default, Hyper-V with ?provider=hyperv)."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    provider = request.query_params.get("provider", "virtualbox")
    try:
        if provider == "hyperv":
            delete_vhd = request.query_params.get("delete_vhd", "true").lower() != "false"
            return await service_manager.vm_service.hyperv_manager.delete_vm(name, delete_vhd=delete_vhd)
        result = await asyncio.to_thread(service_manager.vm_service.delete_vm, name)
        return result
    except Exception as e:
        logger.error(f"Error deleting VM {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


# -- Hyper-V console (VMConnect), switches, ISO media, Enhanced Session Mode --


class HyperVSwitchRequest(BaseModel):
    switch_name: str
    switch_type: str = "Internal"


class HyperVNetworkConnectRequest(BaseModel):
    switch_name: str


class HyperVIsoAttachRequest(BaseModel):
    iso_path: str


class HyperVEnhancedSessionRequest(BaseModel):
    enabled: bool = True


@app.get("/api/v1/hyperv/switches")
async def hyperv_list_switches():
    """List Hyper-V virtual switches."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        switches = await service_manager.vm_service.hyperv_manager.list_switches()
        return {"status": "success", "switches": switches}
    except Exception as e:
        logger.error(f"Error listing Hyper-V switches: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/hyperv/switches")
async def hyperv_create_switch(request: HyperVSwitchRequest):
    """Create a Hyper-V virtual switch."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return await service_manager.vm_service.hyperv_manager.create_switch(request.switch_name, request.switch_type)
    except Exception as e:
        logger.error(f"Error creating Hyper-V switch: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/network-connect")
async def hyperv_network_connect(name: str, request: HyperVNetworkConnectRequest):
    """Connect a Hyper-V VM to a virtual switch."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return await service_manager.vm_service.hyperv_manager.connect_network(name, request.switch_name)
    except Exception as e:
        logger.error(f"Error connecting {name} to switch: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/iso-attach")
async def hyperv_iso_attach(name: str, request: HyperVIsoAttachRequest):
    """Attach an ISO to a Hyper-V VM DVD drive (VMConnect Media menu equivalent)."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    norm = os.path.normpath(os.path.abspath(request.iso_path.strip()))
    if not os.path.isfile(norm):
        raise HTTPException(status_code=400, detail=f"iso_path must be an existing file: {norm}")
    try:
        return await service_manager.vm_service.hyperv_manager.attach_iso(name, norm)
    except Exception as e:
        logger.error(f"Error attaching ISO to {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/iso-detach")
async def hyperv_iso_detach(name: str):
    """Detach ISO from a Hyper-V VM DVD drive."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return await service_manager.vm_service.hyperv_manager.detach_iso(name)
    except Exception as e:
        logger.error(f"Error detaching ISO from {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/vms/{name}/connect")
async def hyperv_connect_info(name: str, server: str = "localhost"):
    """Get the local VMConnect command for a Hyper-V VM."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return service_manager.vm_service.hyperv_manager.connect_command(name, server)
    except Exception as e:
        logger.error(f"Error getting connect info for {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/connect")
async def hyperv_connect_launch(name: str, server: str = "localhost"):
    """Best-effort launch VMConnect console for a Hyper-V VM on the backend host."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return await service_manager.vm_service.hyperv_manager.launch_console(name, server)
    except Exception as e:
        logger.error(f"Error launching console for {name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/hyperv/enhanced-session")
async def hyperv_enhanced_get():
    """Get host Enhanced Session Mode setting."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return await service_manager.vm_service.hyperv_manager.get_enhanced_session()
    except Exception as e:
        logger.error(f"Error getting enhanced session: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/hyperv/enhanced-session")
async def hyperv_enhanced_set(request: HyperVEnhancedSessionRequest):
    """Enable/disable host Enhanced Session Mode."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    try:
        return await service_manager.vm_service.hyperv_manager.set_enhanced_session(request.enabled)
    except Exception as e:
        logger.error(f"Error setting enhanced session: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


# -- VMware Workstation Pro (vmrun) --


def _require_vmware():
    vmw = getattr(service_manager.vm_service, "vmware_manager", None) if service_manager else None
    if vmw is None or vmw.vmrun_path is None:
        raise HTTPException(status_code=503, detail="VMware vmrun not found. Install Workstation Pro (free).")
    return vmw


@app.get("/api/v1/vmware/status")
async def vmware_status():
    """Probe for vmrun availability."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    vmw = getattr(service_manager.vm_service, "vmware_manager", None)
    if vmw is None:
        return {"available": False, "message": "VMware manager not initialised"}
    return {
        "available": vmw.is_available(),
        "vmrun_path": str(vmw.vmrun_path) if vmw.vmrun_path else None,
    }


@app.get("/api/v1/vmware/vms")
async def vmware_vms():
    """List VMware VMs (inventory + running state)."""
    try:
        return {"status": "success", "vms": await _require_vmware().list_vms()}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


class VmwareActionRequest(BaseModel):
    vmx_path: str = ""
    gui: bool = False
    hard: bool = False
    snapshot_name: str | None = None
    dest_vmx: str | None = None


class VmwareCreateRequest(BaseModel):
    name: str
    memory_mb: int = 2048
    cpus: int = 2
    disk_gb: int = 40
    guest_os: str | None = None
    firmware: str = "efi"
    iso_path: str | None = None


@app.post("/api/v1/vmware/action")
async def vmware_action(req: VmwareActionRequest, action: str = "start"):
    """Generic VMware action bridge (start/stop/reset/suspend/pause/unpause/snapshot_*/clone/guest_ip/delete)."""
    vmw = _require_vmware()
    try:
        if action == "delete":
            if not req.vmx_path:
                raise HTTPException(status_code=400, detail="vmx_path is required for delete")
            return await vmw.delete_vm(req.vmx_path)
        if action == "start":
            return await vmw.start_vm(req.vmx_path, gui=req.gui)
        if action == "stop":
            return await vmw.stop_vm(req.vmx_path, hard=req.hard)
        if action == "reset":
            return await vmw.reset_vm(req.vmx_path)
        if action == "suspend":
            return await vmw.suspend_vm(req.vmx_path)
        if action == "pause":
            return await vmw.pause_vm(req.vmx_path)
        if action == "unpause":
            return await vmw.unpause_vm(req.vmx_path)
        if action == "snapshot_list":
            return {"status": "success", "snapshots": await vmw.list_snapshots(req.vmx_path)}
        if action == "snapshot_create" and req.snapshot_name:
            return await vmw.create_snapshot(req.vmx_path, req.snapshot_name)
        if action == "snapshot_revert" and req.snapshot_name:
            return await vmw.revert_snapshot(req.vmx_path, req.snapshot_name)
        if action == "snapshot_delete" and req.snapshot_name:
            return await vmw.delete_snapshot(req.vmx_path, req.snapshot_name)
        if action == "clone" and req.dest_vmx:
            return await vmw.clone_vm(req.vmx_path, req.dest_vmx)
        if action == "guest_ip":
            return await vmw.get_guest_ip(req.vmx_path)
        raise HTTPException(status_code=400, detail=f"Unknown/underspecified action: {action}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vmware/create")
async def vmware_create(req: VmwareCreateRequest):
    """Create a VMware VM (writes .vmx + .vmdk under Documents/Virtual Machines).

    vmrun has no create verb, so the backend writes the files Workstation
    itself would write. Attach an installer ISO via iso_path for first boot.
    """
    vmw = _require_vmware()
    try:
        return await vmw.create_vm(
            req.name,
            memory_mb=req.memory_mb,
            cpus=req.cpus,
            disk_gb=req.disk_gb,
            guest_os=req.guest_os,
            firmware=req.firmware,
            iso_path=req.iso_path,
        )
    except FileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.post("/api/v1/vms/{name}/move-desktop")
async def move_vm_to_desktop(name: str, desktop: int = 2):
    """Move a running VM's window to a specific Windows virtual desktop."""
    import subprocess as _sub

    ps_script = f'''
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public class VBoxWindow {{
    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    public static extern IntPtr FindWindow(string lpClassName, string lpWindowName);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    public static extern bool SetForegroundWindow(IntPtr hWnd);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [ComImport, Guid("aa509086-5ca9-4c6c-95c2-4cb0f5c7b5e2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    public interface IVirtualDesktopManager {{
        void IsWindowOnCurrentVirtualDesktop(IntPtr topLevelWindow, out bool onCurrentDesktop);
        void GetWindowDesktopId(IntPtr topLevelWindow, out Guid desktopId);
        void MoveWindowToDesktop(IntPtr topLevelWindow, ref Guid desktopId);
    }}

    public static void MoveToDesktop(string vmName, int targetDesktop) {{
        IntPtr hwnd = FindWindow(null, vmName);
        if (hwnd == IntPtr.Zero) {{
            hwnd = FindWindow("Qt5QWindowIcon", vmName);
        }}
        if (hwnd == IntPtr.Zero) {{
            hwnd = FindWindow("VBoxWindow", vmName);
        }}
        if (hwnd == IntPtr.Zero)
            throw new Exception("Window not found for: " + vmName);

        ShowWindow(hwnd, 1);
        SetForegroundWindow(hwnd);
        System.Threading.Thread.Sleep(200);

        Type mgrType = Type.GetTypeFromCLSID(new Guid("aa509086-5ca9-4c6c-95c2-4cb0f5c7b5e2"));
        var mgr = (IVirtualDesktopManager)Activator.CreateInstance(mgrType);

        Guid desktopId;
        mgr.GetWindowDesktopId(hwnd, out desktopId);

        int currentDesktop = 1;
        try {{ currentDesktop = int.Parse(Environment.GetCommandLineArgs().Skip(1).First() ?? "1"); }} catch {{ }}

        int diff = targetDesktop - currentDesktop;
        string direction = diff > 0 ? "{{RIGHT}}" : "{{LEFT}}";
        int times = Math.Abs(diff);

        for (int i = 0; i < times; i++) {{
            System.Windows.Forms.SendKeys.SendWait("^%{direction}");
            System.Threading.Thread.Sleep(100);
        }}
    }}
}}
"@ -ReferencedAssemblies System.Windows.Forms
[VBoxWindow]::MoveToDesktop("{name}", {desktop})
'''
    try:
        r = await asyncio.to_thread(
            _sub.run, ["powershell", "-NoProfile", "-Command", ps_script], capture_output=True, text=True, timeout=30
        )
        if r.returncode == 0:
            return {"status": "success", "message": f"Moved {name} to desktop {desktop}"}
        else:
            return {"status": "error", "message": r.stderr.strip() or r.stdout.strip()}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.post("/api/v1/vms/{vm_name}/attach-iso")
async def attach_iso_to_vm(vm_name: str, request: AttachIsoRequest):
    """Attach an ISO to a VM (e.g. path from assets/vbox)."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    iso_path = (request.iso_path or "").strip()
    logger.debug("Attach ISO raw path: %r", iso_path)
    norm = os.path.normpath(os.path.abspath(iso_path))
    logger.debug("Attach ISO norm path: %r", norm)
    logger.debug("Attach ISO exists: isfile=%s exists=%s", os.path.isfile(norm), os.path.exists(norm))
    if not norm or not os.path.isfile(norm):
        raise HTTPException(status_code=400, detail=f"iso_path must be an existing file: {norm}")
    try:
        result = await asyncio.to_thread(
            service_manager.vm_service.attach_iso,
            vm_name=vm_name,
            iso_path=norm,
        )
        return result
    except Exception as e:
        logger.error(f"Error attaching ISO to {vm_name}: {e}")
        raise HTTPException(status_code=500, detail=str(e)) from e


@app.get("/api/v1/vms/{name}/screenshot")
async def get_vm_screenshot(name: str):
    """Capture a screenshot of a running VM's screen."""
    if not service_manager:
        raise HTTPException(status_code=503, detail="VM Service not available")
    import subprocess as _sub

    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        r = await asyncio.to_thread(
            _sub.run, [vbox, "controlvm", name, "screenshotpng", tmp_path], capture_output=True, text=True, timeout=15
        )
        if r.returncode != 0:
            raise Exception(r.stderr.strip())
        from fastapi.responses import FileResponse

        return FileResponse(tmp_path, media_type="image/png")
    except Exception as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise HTTPException(status_code=501, detail=str(e))


@app.post("/api/v1/vms/{name}/vrde")
async def set_vm_vrde(name: str, request: VrdeRequest):
    """Enable or disable VRDE (remote desktop) for a VM."""
    import subprocess as _sub

    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    enable = "on" if request.enabled else "off"
    port_arg = ["--vrdeport", str(request.port)] if request.port else []
    try:
        cmd = [vbox, "modifyvm", name, "--vrde", enable] + port_arg
        r = await asyncio.to_thread(_sub.run, cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise HTTPException(status_code=400, detail=r.stderr.strip())
        show_cmd = [vbox, "showvminfo", name, "--machinereadable"]
        r2 = await asyncio.to_thread(_sub.run, show_cmd, capture_output=True, text=True, timeout=30)
        port = "3389"
        for line in r2.stdout.splitlines():
            if line.startswith("vrdeport="):
                port = line.split("=", 1)[1].strip('"')
                break
        return {"status": "success", "vrde": request.enabled, "port": port}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/vms/{name}/vrde")
async def get_vm_vrde(name: str):
    """Get VRDE status and port for a VM."""
    import subprocess as _sub

    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    try:
        cmd = [vbox, "showvminfo", name, "--machinereadable"]
        r = await asyncio.to_thread(_sub.run, cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise HTTPException(status_code=404, detail=f"VM '{name}' not found")
        vrde = "false"
        port = "3389"
        for line in r.stdout.splitlines():
            if line.startswith("vrde="):
                vrde = line.split("=", 1)[1].strip('"').lower()
            elif line.startswith("vrdeport="):
                port = line.split("=", 1)[1].strip('"')
        return {"vrde": vrde in ("on", "true"), "port": int(port)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/vms/{name}/rdp")
async def download_vm_rdp(name: str):
    """Download an .rdp file for connecting to the VM via Remote Desktop."""
    import subprocess as _sub

    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    try:
        cmd = [vbox, "showvminfo", name, "--machinereadable"]
        r = await asyncio.to_thread(_sub.run, cmd, capture_output=True, text=True, timeout=30)
        port = "3389"
        for line in r.stdout.splitlines():
            if line.startswith("vrdeport="):
                port = line.split("=", 1)[1].strip('"')
                break
        rdp = f"full address:s:127.0.0.1:{port}\nprompt for credentials:i:1\nusername:s:user\nscreen mode id:i:2\nsession bpp:i:32\nconnection type:i:2\nnetworkautodetect:i:1\n"
        from fastapi.responses import PlainTextResponse

        return PlainTextResponse(
            content=rdp,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{name}.rdp"'},
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.websocket("/api/v1/vms/{name}/vnc")
async def vm_vnc_websocket(websocket: WebSocket, name: str):
    """WebSocket proxy: browser (noVNC) -> VM VRDP server."""
    import subprocess as _sub

    await websocket.accept()
    vbox = r"C:\Program Files\Oracle\VirtualBox\VBoxManage.exe"
    port = 3389
    try:
        r = await asyncio.to_thread(
            _sub.run, [vbox, "showvminfo", name, "--machinereadable"], capture_output=True, text=True, timeout=15
        )
        for line in r.stdout.splitlines():
            if line.startswith("vrdeport="):
                port = int(line.split("=", 1)[1].strip('"'))
                break
    except Exception as e:
        logger.debug(f"VRDE port scan best-effort failed: {e}")
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
    except ConnectionRefusedError:
        await websocket.send_text("ERROR: VRDE not running")
        await websocket.close()
        return
    except Exception as e:
        await websocket.send_text(f"ERROR: {e}")
        await websocket.close()
        return

    async def ws_to_tcp():
        try:
            while True:
                data = await websocket.receive_bytes()
                writer.write(data)
                await writer.drain()
        except Exception as e:
            logger.debug(f"VNC ws_to_tcp ended: {e}")
        finally:
            try:
                writer.close()
            except Exception as e:
                logger.debug(f"VNC writer close best-effort failed: {e}")

    async def tcp_to_ws():
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await websocket.send_bytes(data)
        except Exception as e:
            logger.debug(f"VNC tcp_to_ws ended: {e}")
        finally:
            try:
                writer.close()
            except Exception as e:
                logger.debug(f"VNC writer close best-effort failed: {e}")

    await asyncio.gather(ws_to_tcp(), tcp_to_ws())


if __name__ == "__main__":
    uvicorn.run("main:app", host=os.getenv("WEB_HOST", "127.0.0.1"), port=10701, reload=True)
