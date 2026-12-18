#!/usr/bin/env python3
"""Puente ACP: Kiro Crew (dialecto kiro) <-> `opencode acp` (ACP v1).

Kiro Crew cree que está hablando con `kiro-cli acp`; en realidad habla con este
proceso, quetraduce un puñado de métodos y deja que OpenCode maneje la
autenticación, el header x-opencode-session, el historial, las herramientas y las
aprobaciones. Requiere Python 3.8+ y el binario `opencode` en PATH (o
DHARMA_OPENCODE_BIN). Sin API key en dharma.

Métodos traducidos:
  initialize               -> initialize (v1) + respuesta en dialecto kiro
  session/new              -> session/new (cwd + mcpServers)
  session/set_model        -> session/set_config_option (configId=model)
  session/prompt           -> session/prompt (notificaciones se reenvían tal cual)
  session/cancel           -> session/cancel
  session/close            -> session/close
  session/request_permission (del child) -> la misma petición al cliente kiro
  session/set_mode         -> lee spec de ~/.kiro/agents y aplica `model`; NO
                              convierte allowedTools en permiso silencioso
  usage_update/config_option_update/session_info_update -> reenviados; modelo
                              reportado a Kiro sin `opencode-go/`, NO créditos Kiro
Cualquier OTRO método se responde -32601 (fail closed), no `{}` de éxito falso.
"""
import hashlib
import json
import os
import re
import select
import subprocess
import sys
import time

import dharma_cli as d

KIRO_PROTOCOL_VERSION = "2025-08-22"
# Kiro Crew añade `[AGENT SYSTEM PROMPT]...[END AGENT SYSTEM PROMPT]` en cada
# turno. Si la sesión de OpenCode ya la tiene y el texto no cambió, no hace
# falta reenviarla: reduce tokens facturables sin tocar `[SESSION CONTEXT]`.
AGENT_SYSTEM_PROMPT_RE = re.compile(
    r"\[AGENT SYSTEM PROMPT\]\s*(.*?)\s*\[END AGENT SYSTEM PROMPT\]",
    re.DOTALL,
)
DEDUP_AGENT_SYSTEM_PROMPT = os.environ.get("DHARMA_DEDUP_AGENT_SYSTEM_PROMPT", "1").lower() \
    not in ("0", "false", "no", "")
# Registro de las sesiones de OpenCode que crea este puente. Solo se usa para
# limpiar las viejas: nunca toca sesiones creadas por el usuario en OpenCode.
SESSION_REGISTRY = os.path.expanduser("~/.kiro/crew/dharma_opencode_sessions.json")
# Un workspace (cwd) = UNA sesión de OpenCode. Kiro Crew crea muchas sesiones
# efímeras (título, sugerencias, tareas); todas comparten la misma conversación
# de OpenCode. El trabajo paralelo se hace con subagentes (task) dentro de ella.
SESSION_MAP = os.path.expanduser("~/.kiro/crew/dharma_session_map.json")
# Volcado diagnóstico de las tramas ACP (DHARMA_ACP_DUMP=ruta). Se usa para
# descubrir qué identificador estable envía Kiro Crew en session/new. Nunca
# subir este archivo a git: puede contener prompts del usuario.
DUMP_PATH = os.environ.get("DHARMA_ACP_DUMP", "").strip()
_REDACT_KEYS = ("token", "secret", "password", "api_key", "apikey", "credential", "cookie")


def _mask(value) -> str:
    """Huella corta en vez del secreto: permite comparar si dos tramas traen
    la misma credencial sin escribirla en el dump."""
    return "sha256:" + hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


def _redact(value):
    if isinstance(value, dict):
        # env entries are {"name": "...TOKEN...", "value": "..."}: the secret
        # lives in `value`, so judge the sibling `name` too.
        named = str(value.get("name", "")).lower()
        named_secret = any(s in named for s in _REDACT_KEYS)
        return {
            k: (_mask(v)
                if (any(s in str(k).lower() for s in _REDACT_KEYS)
                    or (named_secret and str(k).lower() == "value"))
                else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value[:80]]
    if isinstance(value, str):
        return value[:3000]
    return value


def _dump(direction: str, msg: dict) -> None:
    if not DUMP_PATH:
        return
    try:
        line = json.dumps({"ts": time.time(), "dir": direction, "msg": _redact(msg)},
                          ensure_ascii=False) + "\n"
        fd = os.open(DUMP_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except (OSError, TypeError, ValueError):
        pass
CHILD_REQUEST_ID = 700000
KIRO_PERMISSION_ID = 800000
# Métodos de Kiro que se pueden acknowledgear vacío SIN ocultar una función:
# son extensiones del dialecto kiro que el harness ACP no necesita ejecutar.
# Cualquier OTRO método se responde -32601 (fail closed): responder {} a un
# método no soportado fue exactamente lo que hizo invisible el steering.
EMPTY_OK_METHODS = {
    "session/set_mode",
    "_kiro.dev/commands/execute",
}

# Actualizaciones que Kiro Crew sabe renderizar. Además de texto/tools/plan,
# reenviamos usage_update, config_option_update (modelo/effort) y session_info_update;
# lo que Kiro no conoce se ignora, pero no escondemos estado real del backend.
FORWARD_UPDATES = {
    "agent_message_chunk",
    "agent_thought_chunk",
    "tool_call",
    "tool_call_update",
    "plan",
    "usage_update",
    "config_option_update",
    "session_info_update",
}


def _registry_read() -> list:
    try:
        with open(SESSION_REGISTRY, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _registry_add(session_id: str) -> None:
    """Anotar una sesión NUEVA del puente para poder limpiarla después."""
    rows = [r for r in _registry_read() if r.get("id") != session_id]
    rows.append({"id": session_id, "created": time.time()})
    try:
        os.makedirs(os.path.dirname(SESSION_REGISTRY), exist_ok=True)
        with open(SESSION_REGISTRY, "w", encoding="utf-8") as fh:
            json.dump(rows, fh)
    except OSError as exc:  # noqa: BLE001
        d._log(f"no pude registrar la sesión para limpieza: {exc}")


def _map_read() -> dict:
    try:
        with open(SESSION_MAP, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _map_get(key: str) -> str:
    sid = _map_read().get(key, "")
    return sid if isinstance(sid, str) else ""


def _map_set(key: str, session_id: str) -> None:
    data = _map_read()
    data[key] = session_id
    try:
        os.makedirs(os.path.dirname(SESSION_MAP), exist_ok=True)
        with open(SESSION_MAP, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
    except OSError as exc:  # noqa: BLE001
        d._log(f"no pude persistir el mapa de sesiones: {exc}")


def _load_agent_spec(mode_id: str):
    """Lee una spec de agente de `~/.kiro/agents/<mode>.json` sin escapes."""
    name = str(mode_id or "").strip()
    if not name or name in (".", "..") or "/" in name or "\\" in name or name.startswith("."):
        return None
    root = os.environ.get("KIRO_AGENTS_DIR") or os.path.expanduser("~/.kiro/agents")
    path = os.path.join(root, name + ".json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _display_model(model: str) -> str:
    """ID que Kiro ve en su catálogo: solo se recorta el prefijo CONFIGURADO.

    Los ids de otros proveedores (`opencode/...`) se dejan enteros: recortarlos
    haría que _opencode_model_id() los re-prefijara con opencode-go/ al volver.
    """
    model = (model or "").strip()
    if d.OPENCODE_MODEL_PREFIX and model.startswith(d.OPENCODE_MODEL_PREFIX):
        return model[len(d.OPENCODE_MODEL_PREFIX):]
    return model


def _session_key(params: dict, cwd: str) -> str:
    """Clave estable para agrupar las sesiones efímeras de Kiro Crew.

    El `sid=chat-<n>-<ts>` de la URL del dashboard ES el session key de Kiro.
    Llega al backend de dos formas:
      * `KIROCREW_SESSION_KEY` en el env del hijo (ruta AcpClient, 1 proc/sesión);
      * `KIROCREW_SESSION_LABEL` dentro de `mcpServers[].env` (ruta AcpRuntime,
        la que usa este gateway), gracias al opt-in `x-kirocrew-session-label`
        en el spec del agente.
    Ni el `KIROCREW_STUB_SESSION_TOKEN` (cambia por proceso) ni el `modeId`
    (identifica el agente) sirven: se descartaron con el volcado ACP.
    """
    meta = params.get("_meta") or {}
    kiro_meta = meta.get("kiro") or {}
    sid = str(kiro_meta.get("sessionKey") or "").strip()
    if sid:
        return "chat-" + sid
    env_key = os.environ.get("KIROCREW_SESSION_KEY", "").strip()
    if env_key:
        return "chat-" + env_key
    for server in params.get("mcpServers") or []:
        for entry in server.get("env") or []:
            name = str(entry.get("name", ""))
            if "SESSION_LABEL" in name.upper():
                value = str(entry.get("value", "")).strip()
                if value:
                    return "chat-" + value
    return "cwd-" + hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:24]


def _verify_permission_posture(bridge: "Bridge") -> None:
    """Copiado del adaptador `opencode` de Kiro Crew: sembrar `ask` no basta,
    hay que leer la configuración RESUELTA y comprobar que entró en vigor.
    Si no, las tools de OpenCode correrían sin pasar por la UI de Kiro.
    """
    try:
        proc = subprocess.run(
            [d.OPENCODE_BIN, "debug", "config"], env=bridge.child_env,
            cwd=os.getcwd(), capture_output=True, text=True, timeout=30,
        )
        out = proc.stdout or ""
        start = min([i for i in (out.find("{"), out.find("[")) if i >= 0], default=-1)
        if proc.returncode != 0 or start < 0:
            raise ValueError(f"exit {proc.returncode}, sin JSON")

        def _find_permission(node):
            if isinstance(node, dict):
                if "permission" in node:
                    return node["permission"]
                for value in node.values():
                    found = _find_permission(value)
                    if found is not None:
                        return found
            elif isinstance(node, list):
                for value in node:
                    found = _find_permission(value)
                    if found is not None:
                        return found
            return None

        # v1 imprime un objeto; v2 imprime un ARRAY de documentos. Kiro lee
        # el objeto, nosotros buscamos la clave en cualquier profundidad.
        raw = _find_permission(json.loads(out[start:]))
        if raw is None:
            # OpenCode 2.x no publica `permission` en debug config. Comprobamos
            # el seed que nosotros mismos pusimos: si el usuario trae su propio
            # OPENCODE_CONFIG_CONTENT sin ask, sí avisamos.
            seed = bridge.child_env.get("OPENCODE_CONFIG_CONTENT", "")
            ok = '"ask"' in seed or "'ask'" in seed
            _dump("diag", {"permission_readback": "seed-ask" if ok else "sin seed"})
            if not ok:
                d._log("WARNING: OPENCODE_CONFIG_CONTENT no pide ask; las herramientas "
                       "pueden ejecutarse sin aprobación de Kiro")
            return
        if isinstance(raw, str):
            ok = raw == "ask"
        elif isinstance(raw, dict) and raw:
            values = {v for v in raw.values() if isinstance(v, str)}
            ok = values == {"ask"}
        else:
            ok = False
        _dump("diag", {"permission_readback": "ask" if ok else str(raw)[:200]})
        if not ok:
            d._log("WARNING: OpenCode no resolvió permission=ask; las herramientas "
                   "pueden ejecutarse sin aprobación de Kiro. Revisa OPENCODE_CONFIG_CONTENT")
        else:
            d._log("permission read-back: ask confirmado")
    except Exception as exc:  # noqa: BLE001
        _dump("diag", {"permission_readback": f"ERROR: {exc}"})
        d._log(f"WARNING: no pude verificar permission con `opencode debug config`: {exc}")


class _Lines:
    """Lee líneas de un fd sin bloquear, con buffer propio (select + os.read)."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.buf = b""
        self.lines = []
        self.eof = False
        os.set_blocking(fd, False)

    def pump(self) -> None:
        while True:
            try:
                chunk = os.read(self.fd, 65536)
            except BlockingIOError:
                return
            except OSError:
                self.eof = True
                return
            if not chunk:
                self.eof = True
                return
            self.buf += chunk
            while b"\n" in self.buf:
                raw, self.buf = self.buf.split(b"\n", 1)
                if raw.strip():
                    self.lines.append(raw.decode("utf-8", "replace"))

    def pop(self):
        return self.lines.pop(0) if self.lines else None


class Bridge:
    def __init__(self, agent: str) -> None:
        self.agent = agent
        self.child_request_id = CHILD_REQUEST_ID
        self.kiro_permission_id = KIRO_PERMISSION_ID
        self.pending = {}          # child_id -> (kiro_id, kind)
        self.perm_to_child = {}    # kiro_id -> child_id
        self.perm_to_kiro = {}     # child_id -> kiro_id
        self.steer_text = {}       # child_id -> texto del steer (para el echo)
        self.active_prompts = set()  # child_ids de prompts en curso
        self.session_id = ""
        self.last_new_params = {}  # para reintentar session/new si un load falla
        self.pending_key = ""      # clave (chat) del session/new en curso
        self.init_waiting = None   # kiro_id del initialize
        self.mcp_servers = []      # nombres de servidores MCP de la sesión
        self.current_model = ""    # modelo activo, sin prefijo para Kiro
        self.session_agent_system_prompt = {}  # sid -> último system idéntico
        # Modelos que el servidor ACP anunció en session/new|load y su default.
        # El default puede ser de PAGO: nunca lo dejamos sin fijar uno explícito.
        self.available_models = []
        self.served_default_model = ""
        self.current_wire_model = ""   # id exacto en uso (con proveedor)
        # Un proceso puede servir VARIAS sesiones (AcpRuntime), así que el
        # estado de cada prompt va por cid, no en un único hueco.
        self.prompt_states = {}        # cid -> {kid, params, sid, text, tried}
        self.child_env = dict(os.environ)
        # Para que OpenCode pida permiso por herramienta y Kiro Crew muestre la
        # tarjeta de aprobación. El usuario puede traer su propio valor.
        self.child_env.setdefault(
            "OPENCODE_CONFIG_CONTENT", json.dumps({"permission": {"*": "ask"}}))

    # ── envío ───────────────────────────────────────────────────────────────
    def to_kiro(self, obj: dict) -> None:
        d._send(obj)

    def to_child(self, method: str, params: dict, kiro_id=None, kind="") -> int:
        cid = self.child_request_id
        self.child_request_id += 1
        self.pending[cid] = (kiro_id, kind)
        self.child.stdin.write((json.dumps({
            "jsonrpc": "2.0", "id": cid, "method": method, "params": params,
        }) + "\n").encode("utf-8"))
        self.child.stdin.flush()
        return cid

    def reply_kiro(self, kiro_id, result=None, error=None) -> None:
        if kiro_id is None:
            return
        msg = {"jsonrpc": "2.0", "id": kiro_id}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        self.to_kiro(msg)

    def _reply_session(self, kiro_id, result=None) -> None:
        """Respuesta común a session/new y session/load en dialecto kiro.

        Incluye `models.currentModelId` con el modelo REAL: Kiro lo guarda como
        `_resolved_model_id`, lo muestra en el chip y lo usa para atribuir el
        turno en las filas de usage. Sin él, Kiro no sabe qué modelo corrió y
        registra el turno con modelo en blanco ("unknown").
        """
        self._capture_models(result)
        resolved = self._resolve_opencode_model(d.ACTIVE_MODEL)
        self.current_wire_model = resolved
        self.current_model = _display_model(resolved)
        payload = {
            "sessionId": self.session_id,
            "modes": {
                "currentModeId": self.agent,
                "availableModes": [{"id": self.agent, "name": self.agent, "description": ""}],
            },
        }
        if self.current_model:
            # Igual que kiro-cli: se anuncia la lista COMPLETA (el picker la
            # intersecta y excluye el actual; con una sola entrada queda vacío).
            available = []
            for wire in self.available_models:
                shown = _display_model(wire)
                if shown and shown not in available:
                    available.append(shown)
            if self.current_model not in available:
                available.insert(0, self.current_model)
            payload["models"] = {
                "currentModelId": self.current_model,
                "availableModels": [{"modelId": m, "name": m} for m in available],
            }
        self.reply_kiro(kiro_id, payload)

    def _apply_mode(self, mode_id: str, sid: str) -> None:
        """`session/set_mode` en kiro-cli activa una spec `kirocrew-skill-view-*`.
        En el harness kiro-falso no podemos re-montar MCP mid-session, pero sí
        aplicar `model` desde `~/.kiro/agents/<mode>.json`, responder éxito y
        avisar con `_kiro.dev/agent/switched`. `tools`/`allowedTools`/`prompt`
        ya los aplica Kiro Crew; `allowedTools` NO se convierte en permiso
        silencioso: todo sigue pasando por `session/request_permission`.
        """
        spec = _load_agent_spec(mode_id)
        if not spec:
            return
        model = str(spec.get("model") or "").strip()
        if model and model != "auto":
            resolved = self._resolve_opencode_model(model)
            d.ACTIVE_MODEL = model  # type: ignore[attr-defined]
            self.current_wire_model = resolved
            self.to_child("session/set_config_option", {
                "sessionId": sid, "configId": "model", "value": resolved,
            }, None, "set_model")
            self._emit_agent_switched(resolved)

    def _capture_models(self, result) -> None:
        for opt in (result or {}).get("configOptions") or []:
            if not isinstance(opt, dict) or opt.get("id") != "model":
                continue
            values = [str(o.get("value")) for o in opt.get("options") or []
                      if isinstance(o, dict) and o.get("value")]
            if values:
                self.available_models = values
            self.served_default_model = str(opt.get("currentValue") or "")

    def _resolve_opencode_model(self, requested: str) -> str:
        """Un id VÁLIDO para set_config_option, nunca el default caro.

        Orden: el pedido si existe -> el mismo nombre en otro proveedor ->
        un modelo free (preferimos `opencode/` y el fallback configurable).
        Sin catálogo conocido no se adivina: se devuelve el pedido tal cual.
        """
        wanted = d._opencode_model_id(requested)
        available = self.available_models
        if not available:
            return wanted
        if wanted in available:
            return wanted
        name = wanted.split("/", 1)[-1]
        same = [m for m in available if m.split("/", 1)[-1] == name]
        if same:
            free = [m for m in same if m.endswith("-free")]
            return (free or same)[0]
        free = [m for m in available if m.endswith("-free")]
        if free:
            configured = os.environ.get("DHARMA_OPENCODE_FREE_FALLBACK", "").strip()
            if configured and configured in available:
                return configured
            return self._pick_free(free)
        d._log(f"WARNING: {wanted!r} no existe y no hay modelos free; "
               f"queda el default del servidor {self.served_default_model!r}")
        return self.served_default_model or wanted

    def _pick_free(self, free) -> str:
        """Un free de la lista: preferimos opencode/ y luego substrings de
        DHARMA_OPENCODE_FREE_PREFERENCE (default 'subq-savant'). La preferencia es
        solo un orden: si el modelo stealth rota de nombre, se usa otro free."""
        if not free:
            return ""
        default_provider = d.OPENCODE_DEFAULT_PROVIDER + "/"
        same = [m for m in free if m.startswith(default_provider)]
        pool = same or free
        prefs = [p.strip().lower() for p in
                 os.environ.get("DHARMA_OPENCODE_FREE_PREFERENCE", "subq-savant").split(",")
                 if p.strip()]
        for pref in prefs:
            hit = [m for m in pool if pref in m.lower()]
            if hit:
                return hit[0]
        return pool[0]

    def _next_free_model(self, tried) -> str:
        """Otro modelo free no intentado, para reintentar tras un error del proveedor."""
        return self._pick_free(
            [m for m in self.available_models if m.endswith("-free") and m not in tried])

    def _apply_model(self) -> None:
        """Fijar el modelo elegido también al restaurar una sesión."""
        model = self._resolve_opencode_model(d.ACTIVE_MODEL)
        self.current_model = _display_model(model)
        self.current_wire_model = model
        d._log(f"modelo aplicado: {model}")
        self.to_child("session/set_config_option", {
            "sessionId": self.session_id, "configId": "model", "value": model,
        }, None, "set_model")
        self._emit_agent_switched(model)

    def _process_prompt_params(self, params: dict) -> dict:
        """Deduplicar `[AGENT SYSTEM PROMPT]` repetido en la misma sesión.

        Kiro Crew lo vuelve a insertar cada turno. Si es byte-idéntico a lo ya
        enviado en esta sesión de OpenCode, no se reenvía; si cambia, sí.
        No toca `[SESSION CONTEXT]`, memoria, `[RUNTIME]`, `[CURRENT USER REQUEST]`.
        """
        if not DEDUP_AGENT_SYSTEM_PROMPT:
            return params
        prompt = params.get("prompt")
        if not isinstance(prompt, list):
            return params
        sid = params.get("sessionId") or self.session_id
        if not sid:
            return params

        changed = False
        new_prompt = []
        last_seen = None
        for block in prompt:
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                text = block["text"]
                matches = list(AGENT_SYSTEM_PROMPT_RE.finditer(text))
                if matches:
                    new_text = text
                    last_seen = matches[-1].group(1).strip()
                    for match in reversed(matches):
                        inner = match.group(1).strip()
                        prior = self.session_agent_system_prompt.get(sid)
                        if prior == inner:
                            start, end = match.span()
                            new_text = new_text[:start] + new_text[end:]
                            # limpiar huecos de líneas creados al quitar el bloque
                            new_text = re.sub(r"\n{3,}", "\n\n", new_text)
                    if new_text != text:
                        changed = True
                        block = {**block, "text": new_text}
            new_prompt.append(block)

        if last_seen is not None:
            self.session_agent_system_prompt[sid] = last_seen
        if not changed:
            return params
        return {**params, "prompt": new_prompt}

    def _augment_tool_frame(self, msg: dict) -> dict:
        """Añadir `_meta.kiro` honesto cuando se puede reconocer la identidad.

        Kiro Crew NO usa `title` para herramientas sensibles; lee `_meta.kiro`
        confiable. OpenCode emite tools nativas y MCP fusionadas como
        `server_tool`. Si conocemos el servidor (session/new.mcpServers), lo
        devolvemos como `@server/tool`. Nunca inventamos `kirocrew-core`.
        """
        params = msg.get("params") or {}
        update = params.get("update") or {}
        if not isinstance(update, dict):
            return msg
        title = str(update.get("name") or update.get("title") or "")
        raw_input = update.get("rawInput")
        raw_output = update.get("rawOutput")
        kiro = {
            "toolId": str(update.get("toolCallId") or ""),
            "mcpServerName": "",
            "mcpTool": None,
            "raw_tool_params": raw_input if raw_input is not None else None,
        }
        server_tool = self._split_opencode_mcp(title)
        if server_tool:
            server, tool = server_tool
            kiro["mcpServerName"] = server
            kiro["mcpTool"] = {"identity": {"serverName": server, "toolName": tool}}
            kiro["toolName"] = tool
            kiro["wire_title"] = f"@{server}/{tool}"
            kiro["toolId"] = f"@{server}/{tool}"
        else:
            kiro["toolName"] = title
            kiro["wire_title"] = title
        if raw_input is not None:
            update["raw_tool_params"] = raw_input
        if raw_output is not None:
            update["raw_output"] = raw_output
        meta = update.get("_meta") if isinstance(update.get("_meta"), dict) else {}
        # Conservar `_meta.opencode/*` y mezclar `_meta.kiro`, no reemplazar.
        existing_kiro = meta.get("kiro") if isinstance(meta.get("kiro"), dict) else {}
        kiro.update({k: v for k, v in existing_kiro.items() if v not in (None, "", {})})
        update["_meta"] = {**meta, "kiro": kiro}
        return {**msg, "params": {**params, "update": update}}

    def _split_opencode_mcp(self, title: str):
        """OpenCode fusiona MCP como `server_tool`; devuelve `(server, tool)`.
        Sanitiza `[A-Za-z0-9_-]`; conserva el nombre original del servidor.
        """
        import re
        def safe(s):
            return re.sub(r"[^A-Za-z0-9_-]", "_", s)
        for server in self.mcp_servers:
            prefix = safe(server) + "_"
            if title.startswith(prefix) and len(title) > len(prefix):
                return server, title[len(prefix):]
        return None

    def _emit_agent_switched(self, model: str) -> None:
        """Kiro usa `_kiro.dev/agent/switched` para fijar `_resolved_model_id`.
        Mandamos el id del catálogo Kiro (sin `opencode-go/`), no el wire id."""
        shown = _display_model(model)
        if not shown or shown == "auto":
            return
        self.current_model = shown
        msg = {"jsonrpc": "2.0", "method": "_kiro.dev/agent/switched",
               "params": {"sessionId": self.session_id, "model": shown}}
        _dump("dharma->kiro", msg)
        self.to_kiro(msg)
        self._emit_metadata()

    def _emit_metadata(self) -> None:
        """`_kiro.dev/metadata` honesto: NO añade créditos Kiro. `meteringUsage`
        vacío => +0 credits; usage real de OpenCode Go va por `usage_update`.
        """
        msg = {"jsonrpc": "2.0", "method": "_kiro.dev/metadata",
               "params": {"sessionId": self.session_id, "meteringUsage": []}}
        _dump("dharma->kiro", msg)
        self.to_kiro(msg)

    def _send_steer(self, sid: str, text: str) -> None:
        """Steer real: segundo session/prompt SOLO cuando no hay turno activo.
        OpenCode 2.x rechaza dos prompts simultáneos; si hay uno activo, el
        llamador ya respondió error para que Kiro encole el mensaje como QUEUED.
        """
        if not text:
            return
        cid = self.to_child("session/prompt", {
            "sessionId": sid,
            "prompt": [{"type": "text", "text": text}],
        }, None, "steer_prompt")
        self.active_prompts.add(cid)
        self.steer_text[cid] = text
        d._log(f"steer -> OpenCode ({len(text)} chars)")

    def _steer_update(self, sid: str, kind: str, text: str) -> None:
        msg = {"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": sid,
            "update": {"sessionUpdate": kind, "content": text},
        }}
        _dump("dharma->kiro", msg)
        self.to_kiro(msg)

    # ── arrival de mensajes ─────────────────────────────────────────────────
    def on_kiro(self, msg: dict) -> None:
        method = msg.get("method")
        kid = msg.get("id")

        if method is None:  # respuesta de Kiro a una petición nuestra
            if kid in self.perm_to_child:
                cid = self.perm_to_child.pop(kid)
                self.perm_to_kiro.pop(cid, None)
                out = {"jsonrpc": "2.0", "id": cid}
                if "error" in msg:
                    out["error"] = msg["error"]
                else:
                    out["result"] = msg.get("result", {})
                self._child_write(out)
            return

        if method == "initialize":
            self.init_waiting = kid
            self.to_child("initialize", {
                "protocolVersion": 1,
                "clientInfo": {"name": "dharma-bridge", "version": "0.2.0"},
                "clientCapabilities": {
                    "fs": {"readTextFile": True, "writeTextFile": True},
                    "terminal": True,
                },
            }, kid, "initialize")
            return

        if method == "session/new":
            params = msg.get("params") or {}
            cwd = params.get("cwd") or os.getcwd()
            if not os.path.isabs(str(cwd)):
                cwd = os.getcwd()
            self.last_new_params = {"cwd": cwd, "mcpServers": params.get("mcpServers") or []}
            self.mcp_servers = [str(s.get("name")) for s in self.last_new_params["mcpServers"]
                                if isinstance(s, dict) and s.get("name")]
            self.pending_key = _session_key(params, cwd)
            existing = _map_get(self.pending_key)
            if existing:
                # Mismo chat de Kiro -> misma conversación de OpenCode, aunque
                # Kiro abra muchas sesiones ACP efímeras para ese chat.
                self.session_id = existing
                d._log(f"session/new [{self.pending_key}] -> reutiliza {existing}")
                self.to_child("session/load", {"sessionId": existing,
                                                **self.last_new_params}, kid, "load")
            else:
                self.to_child("session/new", dict(self.last_new_params), kid, "session/new_first")
            return

        if method == "session/load":
            params = msg.get("params") or {}
            cwd = params.get("cwd") or os.getcwd()
            if not os.path.isabs(str(cwd)):
                cwd = os.getcwd()
            self.session_id = params.get("sessionId") or ""
            self.session_agent_system_prompt.pop(self.session_id, None)
            self.last_new_params = {"cwd": cwd, "mcpServers": params.get("mcpServers") or []}
            self.mcp_servers = [str(s.get("name")) for s in self.last_new_params["mcpServers"]
                                if isinstance(s, dict) and s.get("name")]
            self.pending_key = _session_key(params, cwd)
            self.to_child("session/load", {
                "sessionId": self.session_id,
                **self.last_new_params,
            }, kid, "load")
            return

        if method == "session/set_model":
            params = msg.get("params") or {}
            chosen = params.get("modelId") or params.get("model") or ""
            # "auto" también se fija explícitamente: el default del servidor
            # puede ser un modelo de PAGO, así que nunca lo dejamos pasar.
            resolved = self._resolve_opencode_model(str(chosen))
            if chosen and chosen != "auto":
                d._save_model(str(chosen))
                d.ACTIVE_MODEL = str(chosen)  # type: ignore[attr-defined]
            self.current_model = _display_model(resolved)
            self.current_wire_model = resolved
            self.to_child("session/set_config_option", {
                "sessionId": params.get("sessionId") or self.session_id,
                "configId": "model", "value": resolved,
            }, kid, "set_model")
            d._log(f"set_model {chosen or 'auto'} -> {resolved}")
            return

        if method == "session/prompt":
            params = self._process_prompt_params(msg.get("params") or {})
            cid = self.to_child("session/prompt", params, kid, "prompt")
            self.active_prompts.add(cid)
            self.prompt_states[cid] = {
                "kid": kid, "params": params,
                "sid": params.get("sessionId") or self.session_id,
                "text": 0, "tried": {self.current_wire_model},
            }
            return

        # Kiro Crew steering (kiro-cli `_session/steer`). OpenCode 2.x NO admite
        # dos session/prompt simultáneos (está documentado y el gate de Kiro
        # solo certifica 1.x), así que NO podemos prometer un steer real.
        # Si hay turno activo devolvemos error: chat_delivery.py ya atrapa la
        # excepción, marca `steered=False` y encola el texto como mensaje
        # QUEUED, que se enviará como turno normal al terminar. Eso es honesto:
        # nunca queda un mensaje en "steering" esperando un consumed que no llega.
        if method == "_session/steer":
            params = msg.get("params") or {}
            text = str(params.get("message") or "").strip()
            if text.startswith("<user_message>") and text.endswith("</user_message>"):
                text = text[len("<user_message>"):-len("</user_message>")].strip()
            sid = params.get("sessionId") or self.session_id
            if self.active_prompts:
                d._log(f"steer rechazado: turno activo; Kiro lo encolará ({len(text)} chars)")
                self.reply_kiro(kid, error={
                    "code": -32000,
                    "message": "Steer not accepted: session has an active prompt; queue it",
                })
                return
            self.reply_kiro(kid, {"queued": True})
            self._steer_update(sid, "steering_queued", text)
            self._send_steer(sid, text)
            return

        if method == "_session/steer/clear":
            self.reply_kiro(kid, {})
            self._steer_update((msg.get("params") or {}).get("sessionId") or self.session_id,
                               "steering_cleared", "")
            return

        if method == "session/cancel":
            self.to_child("session/cancel", msg.get("params") or {}, kid, "cancel")
            return

        if method in ("session/close", "_kiro.dev/session/terminate"):
            sid = (msg.get("params") or {}).get("sessionId") or self.session_id
            if sid:
                self._child_write({"jsonrpc": "2.0", "id": self.child_request_id,
                                   "method": "session/close",
                                   "params": {"sessionId": sid}})
                self.child_request_id += 1
            self.reply_kiro(kid, {})
            return

        if method == "session/set_mode":
            params = msg.get("params") or {}
            self._apply_mode(str(params.get("modeId") or ""),
                             params.get("sessionId") or self.session_id)
            self.reply_kiro(kid, {})
            return

        # Fail closed: si Kiro inventa un método nuevo, un {} lo haría creer
        # que funcionó (y dejaría el chat colgado esperando una señal).
        if method in EMPTY_OK_METHODS:
            self.reply_kiro(kid, {})
        else:
            d._log(f"método ACP no soportado por el puente: {method}")
            self.reply_kiro(kid, error={"code": -32601,
                                        "message": f"Method not found: {method}"})

    def _child_write(self, obj: dict) -> None:
        self.child.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        self.child.stdin.flush()

    def on_child(self, msg: dict) -> None:
        method = msg.get("method")
        cid = msg.get("id")

        if method == "session/update":
            upd = (msg.get("params") or {}).get("update") or {}
            if upd.get("sessionUpdate") not in FORWARD_UPDATES:
                return
            if upd.get("sessionUpdate") == "agent_message_chunk" and self.prompt_states:
                sid = (msg.get("params") or {}).get("sessionId") or ""
                size = len(str((upd.get("content") or {}).get("text") or ""))
                for state in self.prompt_states.values():
                    if not sid or state["sid"] == sid:
                        state["text"] += size
            out = msg
            if upd.get("sessionUpdate") in ("tool_call", "tool_call_update"):
                out = self._augment_tool_frame(msg)
            self.to_kiro({"jsonrpc": "2.0", "method": "session/update",
                          "params": out.get("params")})
            return

        if method == "session/request_permission":
            kid = self.kiro_permission_id
            self.kiro_permission_id += 1
            self.perm_to_child[kid] = cid
            self.perm_to_kiro[cid] = kid
            self.to_kiro({"jsonrpc": "2.0", "id": kid,
                          "method": "session/request_permission",
                          "params": msg.get("params")})
            return

        if method is not None:
            return  # notificaciones del child que Kiro no necesita

        entry = self.pending.pop(cid, None)
        if not entry:
            return
        kid, kind = entry
        result, error = msg.get("result"), msg.get("error")

        if kind == "steer_prompt":
            self.active_prompts.discard(cid)
            text = self.steer_text.pop(cid, "")
            if error:
                d._log(f"steer rechazado por OpenCode: {error}")
                # No fingimos consumo: cerramos el ledger de steering.
                self._steer_update(self.session_id, "steering_cleared", "")
            else:
                # Señal autoritativa para Kiro: el steer fue consumido.
                self._steer_update(self.session_id, "steering_consumed", text)
            return

        if kind == "prompt":
            self.active_prompts.discard(cid)
            st = self.prompt_states.pop(cid, None)
            # Los stealth/free models rotan y se caen (rate-limit, región): si el
            # prompt falló SIN emitir texto, probamos otro free en la misma sesión.
            if error and st and st["text"] == 0:
                nxt = self._next_free_model(st["tried"])
                if nxt:
                    st["tried"].add(nxt)
                    self.current_wire_model = nxt
                    d._log(f"prompt falló en el modelo actual "
                           f"({(error.get('data') or {}).get('errorName', 'error')}); "
                           f"reintento con {nxt}")
                    self.to_child("session/set_config_option", {
                        "sessionId": st["sid"], "configId": "model", "value": nxt,
                    }, None, "set_model")
                    new_cid = self.to_child("session/prompt", st["params"], kid, "prompt")
                    self.active_prompts.add(new_cid)
                    self.prompt_states[new_cid] = st
                    return
            self.reply_kiro(kid, result, error)
            return

        if kind == "initialize":
            self.init_waiting = None
            # Kiro Crew reutiliza las conversaciones con session/load en vez de
            # crear una sesión nueva en cada arranque/worker efímero.
            capabilities = {"loadSession": True}
            # promptCapabilities es el ÚNICO gate para adjuntar imágenes: si no
            # se anuncia image=true, Kiro sustituye cada imagen por el texto
            # "[image not attached: this agent does not accept images]" y el
            # bloque nunca llega. Se reenvía lo que OpenCode declara de verdad.
            child_caps = (((result or {}).get("agentCapabilities") or {})
                          .get("promptCapabilities"))
            if isinstance(child_caps, dict) and child_caps:
                capabilities["promptCapabilities"] = child_caps
            self.reply_kiro(kid, {
                "protocolVersion": KIRO_PROTOCOL_VERSION,
                "agentCapabilities": capabilities,
                "agentInfo": {"name": "dharma-cli (opencode acp bridge)",
                              "version": "2.27.0"},
            })
            return

        if kind in ("session/new", "session/new_first", "load_retry"):
            self.session_id = (result or {}).get("sessionId", "")
            if kind in ("session/new", "session/new_first"):
                _registry_add(self.session_id)  # solo las nuevas, no las cargadas
            if self.pending_key:
                _map_set(self.pending_key, self.session_id)
            d._log(f"opencode acp session ({kind}): {self.session_id}")
            self._reply_session(kid, result)
            self._apply_model()
            return

        if kind == "load":
            if error:
                d._log(f"session/load falló, creando una nueva: {error}")
                self.to_child("session/new", dict(self.last_new_params), kid, "load_retry")
                return
            self._reply_session(kid, result)
            self._apply_model()
            return

        if kind == "set_model":
            self.reply_kiro(kid, {})
            return

        self.reply_kiro(kid, result, error)


def main() -> int:
    if d._handle_one_shot():
        return 0

    agent = d._agent_from_argv()
    bridge = Bridge(agent)
    cmd = [d.OPENCODE_BIN, "acp"] + d.OPENCODE_EXTRA_ARGS
    d._log(f"starting ACP bridge: {cmd[0]} acp | agent={agent} | model={d.MODEL}")
    # Diagnóstico: ¿qué marca de sesión trae el spawn de Kiro Crew?
    env_marks = {}
    for name in ("KIROCREW_SESSION_KEY", "KIROCREW_CHANNEL_ID", "KIROCREW_SLACK_TEAM_ID",
                 "KIRO_CLI_CLIENT_APPLICATION", "KIROCREW_SPAWNED", "KIROCREW_RUNTIME_AGENT"):
        value = os.environ.get(name, "")
        env_marks[name] = _mask(value) if value and "KEY" in name else value
    _dump("spawn-env", {"argv": sys.argv[1:], "env": env_marks})

    try:
        bridge.child = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=bridge.child_env, bufsize=0,
        )
    except FileNotFoundError:
        d._send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": "dharma-error",
            "update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text":
                                   f"[dharma ERROR] no se encontró {d.OPENCODE_BIN!r} en PATH"}},
        }})
        return 1

    _verify_permission_posture(bridge)

    kiro = _Lines(sys.stdin.fileno())
    child = _Lines(bridge.child.stdout.fileno())
    try:
        while True:
            if bridge.child.poll() is not None and not child.lines:
                break
            # Un fd en EOF siempre se reporta como legible: si sigue en el
            # select, el bucle gira al 100% de CPU. Se saca y se deja que el
            # hijo termine de drenar su salida.
            watch = [fd for fd in (kiro.fd, child.fd)
                     if not (kiro if fd == kiro.fd else child).eof]
            readable, _, _ = select.select(watch, [], [], 1.0)
            for fd in readable:
                src = kiro if fd == kiro.fd else child
                src.pump()
                while src.lines:
                    line = src.pop()
                    try:
                        msg = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if src is kiro:
                        _dump("kiro->dharma", msg)
                        bridge.on_kiro(msg)
                    else:
                        _dump("opencode->dharma", msg)
                        bridge.on_child(msg)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            bridge.child.stdin.close()
        except OSError:
            pass
        bridge.child.terminate()
        try:
            bridge.child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            bridge.child.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
