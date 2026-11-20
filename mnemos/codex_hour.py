"""Run one native Quiet Hour with the verified Codex CLI tool surface."""
from __future__ import annotations

from datetime import datetime, timedelta
from functools import lru_cache
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import threading
import time
from uuid import UUID

from .file_security import atomic_write_text, secure_directory
from .process_guard import ProcessGuard

VERSION = "codex-cli 0.171.0"
DISABLED = (
    "shell_tool", "unified_exec", "hooks", "apps", "plugins", "browser_use",
    "browser_use_external", "computer_use", "multi_agent", "multi_agent_v2",
    "view_image", "image_generation", "in_app_browser", "goals", "sleep_tool",
    "code_mode", "code_mode_host", "tool_suggest", "skill_mcp_dependency_install",
)
TOOLS = {
    "mine": ("mnemos_recall", "mnemos_journal", "mnemos_reflect", "mnemos_capture"),
    "ours": ("mnemos_recall", "mnemos_journal", "mnemos_note", "mnemos_capture"),
    "dream": ("mnemos_recall", "mnemos_journal", "mnemos_reflect", "mnemos_capture"),
}
# Built into exec. The only MCP server has no resources or templates, and
# request_user_input is unavailable in a noninteractive exec session.
INERT = {"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource", "request_user_input"}
PROCESS_ENV = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
               "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL", "SYSTEMDRIVE"}


def executable(configured: str | None = None) -> str | None:
    """Find the standalone CLI. Windows command wrappers reinterpret TOML as shell text."""
    command = shutil.which(configured or os.environ.get("MNEMOS_CODEX_BIN") or "codex")
    if command and (os.name != "nt" or Path(command).suffix.lower() == ".exe"):
        return str(Path(command).resolve())
    return None


@lru_cache(maxsize=8)
def _version(binary: str, modified: int) -> str:
    # A CLI update invalidates the companion's cached availability result.
    result = subprocess.run([binary, "--version"], capture_output=True, text=True,
                            encoding="utf-8", timeout=5, check=True)
    return result.stdout.strip()


def unavailable(configured: str | None = None) -> str:
    """Explain a missing or unverified CLI before an hour is scheduled or launched."""
    binary = executable(configured) if configured else executable()
    if not binary:
        return "The standalone codex executable was not found."
    try:
        version = _version(binary, Path(binary).stat().st_mtime_ns)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Could not check the Codex CLI version: {exc}."
    return "" if version == VERSION else f"Codex Quiet Hours require {VERSION}; found {version}."


def environment(folder: Path) -> dict[str, str]:
    """Keep the native login location while excluding API keys, config and provider overrides."""
    env = {k: v for k, v in os.environ.items() if k.upper() in PROCESS_ENV}
    return dict(env, CODEX_HOME=str(Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()),
                CODEX_SQLITE_HOME=str(folder / "state"), HOME=str(folder), USERPROFILE=str(folder))


def embedding_cache() -> str:
    """Resolve only the model cache before the MCP process gets its own home."""
    for key in ("SENTENCE_TRANSFORMERS_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE"):
        if value := os.environ.get(key):
            return str(Path(value).expanduser().resolve())
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg_cache or Path.home() / ".cache").expanduser()
    hub_home = Path(os.environ.get("HF_HOME") or base / "huggingface").expanduser()
    cache = hub_home / "hub"
    if not (xdg_cache or os.environ.get("HF_HOME") or cache.is_dir()):
        # A host can give Mnemos its own HOME. Its account's model cache may
        # still be where `mnemos embeddings download` was run.
        from .setup.scheduler import account_home

        account_cache = account_home() / ".cache" / "huggingface" / "hub"
        if account_cache.is_dir():
            cache = account_cache
    return str(cache.resolve())


def phase(folder: Path, message: str) -> None:
    """Record timings and fixed phase names, never tool arguments or memory."""
    try:
        with (folder / "phases.log").open("a", encoding="utf-8") as log:
            log.write(f"{datetime.now().isoformat(timespec='milliseconds')} {message}\n")
    except OSError:
        pass


def command(kind: str, hour_id: str, folder: Path, store: Path, scope: dict[str, str],
            binary: str, mnemos: str, model: str) -> list[str]:
    """Build argv without shell interpolation. Scope and the hour are fixed at MCP startup."""
    from .store.embedding_index import LOCAL_THREADS

    workspace = folder / "workspace"
    config = {
        "approval_policy": "never", "web_search": "disabled", "forced_login_method": "chatgpt",
        "model_provider": "openai", "project_doc_max_bytes": 0, "project_root_markers": [],
        "features.skip_host_skill_discovery": True, "skills.include_instructions": False,
        "suppress_unstable_features_warning": True, "model_catalog_json": str(folder / "catalog.json"),
        "mcp_servers.mnemos.command": mnemos,
        "mcp_servers.mnemos.args": ["--db-path", str(store.resolve()), "--agent-id", scope["agent_id"],
                                    "--person-id", scope["person_id"], "--project-scope", scope["project_scope"],
                                    "serve", "--mode", "simple"],
        "mcp_servers.mnemos.enabled_tools": TOOLS[kind], "mcp_servers.mnemos.required": True,
        "developer_instructions": "This is a Mnemos quiet hour. Use only the supplied memory tools. "
                                 "The runtime supplies your exact model signature. Omit signed_as. "
                                 "File, web and shell actions are unavailable.",
    }
    server_env = {"HOME": str(folder), "USERPROFILE": str(folder), "MNEMOS_HOUR_ID": hour_id,
                  "MNEMOS_CODEX_HOUR_GATE": str(folder / "verified-model"), "MNEMOS_DISABLE_DOTENV": "1",
                  "MNEMOS_CODEX_HOUR_KIND": kind, "MNEMOS_LLM_PROVIDER": "off",
                  "MNEMOS_EMBEDDING_PROVIDER": "local", "MNEMOS_SHARED_MEMORY": "off",
                  "MNEMOS_MAINTENANCE": "inline", "PYTHONUTF8": "1",
                  "HF_HUB_CACHE": embedding_cache(), "HF_HUB_OFFLINE": "1",
                  "HF_HUB_DISABLE_TELEMETRY": "1", "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
                  "OMP_NUM_THREADS": str(LOCAL_THREADS), "MKL_NUM_THREADS": str(LOCAL_THREADS),
                  "OPENBLAS_NUM_THREADS": str(LOCAL_THREADS)}
    config.update({"mcp_servers.mnemos.env." + k: v for k, v in server_env.items()})
    config.update({"features." + name: False for name in DISABLED})
    cmd = [binary, "exec", "--strict-config", "--ignore-user-config", "--ignore-rules",
           "--sandbox", "read-only", "--skip-git-repo-check", "--json", "--model", model]
    cmd.extend(["-c", "projects={" + json.dumps(str(workspace)) + '={trust_level="untrusted"}}'])
    for k, v in config.items():
        cmd.extend(["-c", k + "=" + json.dumps(v, ensure_ascii=False)])
    return [*cmd, "-"]


def _catalog(binary, model, folder, env, deadline):
    def probe(*args):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Codex reached the hour's time limit during startup.")
        return subprocess.run([binary, *args], env=env, cwd=folder, encoding="utf-8",
                              capture_output=True, check=True, timeout=min(10, remaining))

    version = probe("--version").stdout.strip()
    if version != VERSION:
        raise ValueError(f"Codex Quiet Hours require {VERSION}; found {version}.")
    login = probe("login", "status")
    if "logged in using chatgpt" not in (login.stdout + login.stderr).lower():
        raise ValueError("Codex Quiet Hours require a ChatGPT login.")
    bundled = probe("debug", "models", "--bundled")
    entry = next((m for m in json.loads(bundled.stdout)["models"] if m["slug"] == model), None)
    if not entry:
        raise ValueError(f"The installed Codex catalog has no exact model {model}.")
    # The model catalog can enable patch, code mode and delegation independently
    # of feature flags. Retain the actual model's identity and context limits.
    entry.update(shell_type="disabled", apply_patch_tool_type=None, tool_mode="direct",
                 experimental_supported_tools=[], multi_agent_version=None, node_repl_disabled=True,
                 supports_search_tool=False)
    atomic_write_text(folder / "catalog.json", json.dumps({"models": [entry]}))


def _tokens(usage):
    fields = ["input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens"]
    values = [usage.get(k, 0) for k in fields]
    if not all(type(n) is int and n >= 0 for n in values) or not all(k in usage for k in fields[:2]):
        raise ValueError("Invalid Codex token usage.")
    total_input, output, read, written = values
    if read + written > total_input:
        raise ValueError("Invalid Codex cached input usage.")
    return {"input": total_input - read - written, "output": output, "cache_read": read, "cache_creation": written}


class Rollout:
    """Tail only this thread's native log for model identity, tool inventory and interim usage."""

    def __init__(self, root: Path, thread: str, workspace: Path, model: str,
                 allowed: tuple[str, ...]) -> None:
        self.root, self.thread, self.workspace = root, str(UUID(thread)), workspace
        self.model, self.allowed = model, set(allowed)
        self.path = None
        self.offset = 0
        self.identity = self.surface = self.context = False
        self.tokens = None

    def poll(self) -> None:
        if self.path is None:
            for day in (datetime.now(), datetime.now() - timedelta(days=1), datetime.now() + timedelta(days=1)):
                matches = list((self.root / day.strftime("%Y/%m/%d")).glob(f"rollout-*-{self.thread}.jsonl"))
                if matches:
                    self.path = matches[0]
                    break
        if self.path is None:
            return
        with self.path.open("rb") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.consume(json.loads(line))
                self.offset = f.tell()

    def consume(self, event: dict) -> None:
        kind, p = event["type"], event["payload"]
        if kind == "session_meta":
            if (p.get("id") != self.thread or p.get("model_provider") != "openai"
                    or Path(p.get("cwd", "")).resolve() != self.workspace.resolve()):
                raise ValueError("Codex session provenance mismatch.")
            self.identity = True
        elif kind == "turn_context":
            if p.get("model") != self.model:
                raise ValueError(f"Codex selected {p.get('model')} instead of {self.model}.")
            self.context = True
        elif kind == "response_item" and p.get("type") == "additional_tools":
            exposed = set()
            for ns in p["tools"]:
                names = {t["name"] for t in ns.get("tools", [])}
                if ns.get("type") != "namespace":
                    raise ValueError("Unexpected Codex tool.")
                if ns["name"] == "mcp__mnemos":
                    exposed.update(names)
                elif ns["name"] != "functions" or not names <= INERT:
                    raise ValueError(f"Unexpected Codex tool namespace or capability: {ns['name']}.")
            if exposed != self.allowed:
                raise ValueError("Codex did not expose the exact hour tool list.")
            self.surface = True
        elif kind == "event_msg" and p.get("type") in ("model_reroute", "model_rerouted"):
            raise ValueError("Codex rerouted the hour to another model.")
        elif kind == "event_msg" and p.get("type") == "token_count" and p.get("info"):
            self.tokens = _tokens(p["info"]["total_token_usage"])

    @property
    def verified(self) -> bool:
        return self.identity and self.surface and self.context


def verified_model(gate: str) -> str:
    """In the isolated MCP process, withhold memory access until the runner verifies the thread."""
    for _ in range(100):
        try:
            model = Path(gate).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            time.sleep(0.05)
            continue
        if model:
            return model
        break
    raise ValueError("Codex has not verified this hour's model and tools.")


def run(kind: str, hour_id: str, folder: Path, store: Path, scope: dict[str, str],
        binary: str, mnemos: str, model: str, prompt: str, max_seconds: float, max_tokens: int) -> dict:
    """Consume exec JSONL and the matching native rollout until completion or cancellation."""
    deadline = time.monotonic() + max_seconds
    workspace = secure_directory(folder / "workspace")
    env = environment(folder)
    env["MNEMOS_HOUR_ID"] = hour_id
    _catalog(binary, model, folder, env, deadline)
    cmd = command(kind, hour_id, folder, store, scope, binary, mnemos, model)
    gate = folder / "verified-model"
    record = dict(model="", session_id="", tokens=None, status="failed", reason="Codex ended without completion.")
    rollout = None
    completed = failure = None
    turn_started = False
    failed_tools = set()
    active_tools = {}
    messages = queue.Queue()
    with (
        (folder / "stderr.txt").open("wb") as err,
        (folder / "stream.jsonl").open("w", encoding="utf-8") as stream,
    ):
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                cwd=workspace, env=env, start_new_session=os.name != "nt",
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        guard = ProcessGuard(proc)

        def read():
            try:
                for line in proc.stdout:
                    messages.put(line)
            finally:
                messages.put(None)

        def send_prompt():
            # The native process is in the kill-on-close job before it receives
            # the prompt. A full stdin pipe cannot block deadline enforcement.
            try:
                with proc.stdin:
                    proc.stdin.write(prompt.encode("utf-8"))
            except OSError:
                pass

        writer = threading.Thread(target=send_prompt, daemon=True)
        writer.start()
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        eof = False
        def cancel(signum, frame):
            raise KeyboardInterrupt

        handle_term = threading.current_thread() is threading.main_thread() and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        if handle_term:
            signal.signal(signal.SIGTERM, cancel)
        try:
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Codex reached the hour's time limit.")
                if rollout:
                    rollout.poll()
                    if rollout.tokens:
                        record["tokens"] = rollout.tokens
                        if sum(rollout.tokens.values()) > max_tokens:
                            raise ValueError("Codex reached the hour's token ceiling.")
                    if rollout.verified and not record["model"]:
                        atomic_write_text(gate, model)
                        record["model"] = model
                        phase(folder, "Codex identity and tool surface verified")
                if eof and proc.poll() is not None:
                    break
                try:
                    raw = messages.get(timeout=0.05)
                except queue.Empty:
                    continue
                if raw is None:
                    eof = True
                    continue
                event = json.loads(raw)
                stream.write(raw.decode("utf-8"))
                stream.flush()
                typ = event["type"]
                if typ == "thread.started":
                    if rollout:
                        raise ValueError("Unexpected second Codex thread.")
                    record["session_id"] = event["thread_id"]
                    rollout = Rollout(Path(env["CODEX_HOME"]) / "sessions", event["thread_id"],
                                      workspace, model, TOOLS[kind])
                elif typ == "turn.started":
                    if not rollout or turn_started:
                        raise ValueError("Unexpected Codex turn start.")
                    turn_started = True
                elif typ in ("item.started", "item.completed"):
                    item = event["item"]
                    if item["type"] == "mcp_tool_call":
                        tool = item["tool"]
                        if item["server"] != "mnemos" or tool not in TOOLS[kind]:
                            raise ValueError("Unexpected tool in Codex execution.")
                        if typ == "item.started":
                            active_tools[item["id"]] = time.monotonic()
                            phase(folder, f"{tool} started")
                            continue
                        started = active_tools.pop(item.get("id"), None)
                        if item.get("error") or item.get("status") != "completed" or (item.get("result") or {}).get("isError"):
                            failed_tools.add(tool)
                            status = "failed"
                        else:
                            failed_tools.discard(tool)
                            status = "completed"
                        elapsed = f" after {time.monotonic() - started:.2f}s" if started is not None else ""
                        phase(folder, f"{tool} {status}{elapsed}")
                elif typ == "turn.completed":
                    if not turn_started or completed is not None:
                        raise ValueError("Unexpected Codex completion.")
                    completed = _tokens(event["usage"])
                elif typ in ("turn.failed", "error"):
                    failure = (event.get("error") or {}).get("message") or event.get("message") or typ
            if proc.returncode or failure:
                reason = failure or (folder / "stderr.txt").read_text(encoding="utf-8", errors="replace")[-400:]
                record["reason"] = f"Codex exited with code {proc.returncode}: {reason}"
            elif failed_tools:
                record["reason"] = "Codex tool call failed: " + ", ".join(sorted(failed_tools))
            elif completed is not None and rollout and rollout.verified:
                record["tokens"] = completed
                if sum(completed.values()) > max_tokens:
                    raise ValueError("Codex reached the hour's token ceiling.")
                record.update(status="done", reason="")
            elif completed is not None:
                record["reason"] = "Codex completed without verifiable model and tool evidence."
        except KeyboardInterrupt:
            record["reason"] = "Codex Quiet Hour cancelled."
        except (OSError, ValueError, KeyError, TypeError) as exc:
            record["reason"] = str(exc)
        finally:
            if os.name == "nt":
                guard.stop()
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait()
            guard.close()
            gate.unlink(missing_ok=True)
            writer.join()
            reader.join()
            proc.stdout.close()
            if handle_term:
                signal.signal(signal.SIGTERM, signal.SIG_DFL)
    return record
