"""Native Codex hours use the same store, lock, and completion records as Claude."""
import io
import json
import os
import pytest

from mnemos import life
from mnemos.store.sqlite_store import EngramStore

MODEL = "gpt-6.2-sol"
SCOPE = {"agent_id": "codex", "person_id": "tester", "project_scope": "disposable"}


def test_codex_preview_has_only_its_hours_tools(tmp_path, monkeypatch):
    db = tmp_path / "quiet.db"
    EngramStore(db).close()
    monkeypatch.setenv("MNEMOS_HOUR_MODEL", MODEL)
    monkeypatch.setattr(life.codex_hour, "executable", lambda: "codex")
    monkeypatch.setattr(life.codex_hour, "unavailable", lambda: "")
    out = io.StringIO()
    result = life.run_hour("dream", db_path=str(db), **SCOPE, runner="codex", dry_run=True, out=out)
    assert result.get("dry_run"), result
    assert "mnemos_reflect" in out.getvalue()
    assert "mnemos_note" not in out.getvalue().split("command")[-1]
    assert not life.hours_dir("codex").exists()

@pytest.mark.skipif(not os.environ.get("MNEMOS_TEST_CODEX_LOGIN_HOME"),
                    reason="requires an explicitly selected authenticated Codex login")
@pytest.mark.parametrize("kind", life.HOUR_KINDS)
def test_authenticated_hour(kind, tmp_path, monkeypatch):
    """Exercise the real CLI and independently read its outputs from a disposable SQLite store."""
    import sqlite3
    from mnemos.simple_runtime import MnemosRuntime
    from mnemos.setup.state import mnemos_command

    db = tmp_path / "disposable.db"
    import shutil
    monkeypatch.setenv("MNEMOS_CODEX_BIN", shutil.which("codex") or "")
    monkeypatch.setenv("CODEX_HOME", os.environ["MNEMOS_TEST_CODEX_LOGIN_HOME"])
    monkeypatch.setenv("MNEMOS_HOUR_MODEL", MODEL)
    monkeypatch.setenv("MNEMOS_LIFE_MNEMOS_BIN", mnemos_command())
    rt = MnemosRuntime(db_path=str(db), **SCOPE, use_dedicated_model=False)
    try:
        seed = rt.capture("Disposable ferry exercise. The printed timetable was out of date.",
                          impact="The ferry departure needed another check.")
        target = seed.split("Memory ID: ", 1)[1].split()[0]
    finally:
        rt.close()
    store = EngramStore(db)
    try:
        question = store.enqueue_reflection("lesson", target, "What did the timetable check teach?", **SCOPE)
    finally:
        store.close()
    instructions = {
        "mine": "Use mnemos_journal to keep one sentence on the ferry exercise.",
        "ours": "Use mnemos_note to leave a short note for the person about the ferry timetable.",
        "dream": f"Use mnemos_reflect to answer the pending lesson on {target}. Then journal a sentence.",
    }
    words = life.studio_dir(SCOPE["agent_id"]) / "words"
    words.mkdir(parents=True)
    (words / life.WORDS_FILE[kind]).write_text(instructions[kind], encoding="utf-8")
    import subprocess
    import sys
    args = [sys.executable, "-m", "mnemos.cli", "--db-path", str(db), "--agent-id", SCOPE["agent_id"],
            "--person-id", SCOPE["person_id"], "--project-scope", SCOPE["project_scope"], "life",
            "--hour", kind, "--max-minutes", "2", "--max-tokens", "120000"]
    done = subprocess.run(args, capture_output=True, encoding="utf-8", timeout=150)
    result = json.loads((life.hours_dir("codex") / "hours.jsonl").read_text(encoding="utf-8"))
    assert done.returncode == 0, (result, done.stderr)
    print(json.dumps(result))
    assert result["status"] == "done", result
    assert result["model"] == MODEL and result["session_id"] and sum(result["tokens"].values()) > 0
    table = "notes" if kind == "ours" else "journal_entries"
    with sqlite3.connect(db) as conn:
        assert conn.execute(f"SELECT model_id FROM {table} WHERE hour_id=?", (result["id"],)).fetchall() == [(MODEL,)]
    from mnemos.companion.export import Exporter
    export, _ = Exporter.for_scope(db_path=str(db), **SCOPE).export()
    shown = export["hours"][0]
    assert shown["id"] == result["id"] and shown["model"] == MODEL and shown["said"]
    if kind == "dream":
        assert question in result["answered"]
        with sqlite3.connect(db) as conn:
            assert conn.execute("SELECT hour_id, answer_model FROM reflection_queue WHERE id=?",
                                (question,)).fetchone() == (result["id"], MODEL)

_FAKE_EXEC = """
import json, os, sys, time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

scenario, model, thread = sys.argv[1], sys.argv[2], str(uuid4())
sys.stdin.buffer.read()
def emit(event, **fields):
    print(json.dumps(dict(type=event, **fields)), flush=True)
emit("thread.started", thread_id=thread)
emit("turn.started")
root = Path(os.environ["CODEX_HOME"]) / "sessions" / datetime.now().strftime("%Y/%m/%d")
root.mkdir(parents=True, exist_ok=True)
log = root / ("rollout-test-" + thread + ".jsonl")
with log.open("w", encoding="utf-8") as f:
    def save(kind, **data):
        f.write(json.dumps(dict(type=kind, payload=data)) + "\\n")
        f.flush()
    save("session_meta", id=thread, cwd=os.getcwd(), model_provider="openai")
    save("turn_context", model="different-model" if scenario == "mismatch" else model)
    tools = json.loads(sys.argv[3])
    if scenario == "extra":
        tools.append("mnemos_page")
    save("response_item", type="additional_tools", tools=[dict(type="namespace", name="mcp__mnemos",
         tools=[dict(name=t) for t in tools])])
    usage = dict(input_tokens=20, output_tokens=5, cached_input_tokens=6, cache_write_input_tokens=2)
    save("event_msg", type="token_count", info=dict(total_token_usage=usage))
if scenario in ("tokens", "sleep", "interrupt"):
    time.sleep(30)
elif scenario == "malformed":
    print("broken-json")
elif scenario == "failure":
    emit("turn.failed", error=dict(message="login expired"))
elif scenario == "incomplete":
    pass
else:
    emit("turn.completed", usage=usage)
    if scenario == "exit":
        sys.exit(3)
"""


@pytest.mark.parametrize(("scenario", "reason"), [
    ("ok", ""), ("mismatch", "selected different-model"), ("extra", "exact hour tool list"),
    ("tokens", "token ceiling"), ("sleep", "time limit"), ("interrupt", "cancelled"),
    ("failure", "login expired"), ("exit", "code 3"), ("incomplete", "without completion"),
    ("malformed", "Expecting value"),
])
def test_codex_subprocess_lifecycle(tmp_path, monkeypatch, scenario, reason):
    import sys
    from mnemos import codex_hour as backend

    db = tmp_path / "test.db"
    EngramStore(db).close()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "login"))
    monkeypatch.setenv("MNEMOS_HOUR_MODEL", MODEL)
    monkeypatch.setattr(backend, "unavailable", lambda: "")
    monkeypatch.setattr(backend, "executable", lambda: sys.executable)
    monkeypatch.setattr(backend, "_catalog", lambda *args: None)
    script = tmp_path / "fake.py"
    script.write_text(_FAKE_EXEC, encoding="utf8")
    monkeypatch.setattr(backend, "command", lambda *args: [
        sys.executable, str(script), scenario, MODEL, json.dumps(backend.TOOLS["mine"])])
    if scenario == "interrupt":
        def interrupt(self):
            raise KeyboardInterrupt
        monkeypatch.setattr(backend.Rollout, "poll", interrupt)
    result = life.run_hour("mine", runner=" Codex " if scenario == "ok" else None, db_path=str(db), **SCOPE,
                           max_seconds=1 if scenario == "sleep" else 8,
                           max_tokens=24 if scenario == "tokens" else 100)
    assert result["status"] == ("done" if scenario == "ok" else "failed"), result
    assert reason in result["reason"], result
    if scenario in ("ok", "tokens"):
        assert result["tokens"] == {"input": 12, "output": 5, "cache_creation": 2, "cache_read": 6}
    folder = life.hours_dir("codex")
    assert json.loads((folder / "hours.jsonl").read_text(encoding="utf8")) == result
    assert not (folder / result["id"] / "verified-model").exists()
    if scenario == "ok":
        assert result["model"] == MODEL and result["session_id"]
    if scenario in ("mismatch", "extra"):
        assert result["model"] == ""


def test_codex_model_signature_is_verified_by_the_runner(tmp_path, monkeypatch):
    from mnemos.authorship import resolve_author_model

    gate = tmp_path / "verified-model"
    gate.write_text(MODEL, encoding="utf8")
    monkeypatch.setenv("MNEMOS_HOUR_ID", "synthetic-hour")
    monkeypatch.setenv("MNEMOS_CODEX_HOUR_GATE", str(gate))
    assert resolve_author_model(signed_as="different-model") == MODEL
    monkeypatch.delenv("MNEMOS_CODEX_HOUR_GATE")
    assert resolve_author_model(signed_as="different-model") == "different-model"


def test_codex_command_is_scoped_and_discards_ambient_keys(tmp_path, monkeypatch):
    from mnemos import codex_hour

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://invalid.example")
    monkeypatch.setenv("MNEMOS_DB_PATH", "wrong-store")
    assert not ({"OPENAI_API_KEY", "OPENAI_BASE_URL", "MNEMOS_DB_PATH"} & codex_hour.environment(tmp_path).keys())
    for kind in life.HOUR_KINDS:
        cmd = codex_hour.command(kind, "hour-123", tmp_path, tmp_path/"scoped.db", SCOPE, "codex", "mnemos", MODEL)
        config = {k: json.loads(v) for k, v in (c.split("=", 1) for c in cmd if "=" in c and not c.startswith("projects="))}
        assert set(config["mcp_servers.mnemos.enabled_tools"]) == set(codex_hour.TOOLS[kind])
        assert config["mcp_servers.mnemos.env.MNEMOS_HOUR_ID"] == "hour-123"
        assert config["mcp_servers.mnemos.env.MNEMOS_SHARED_MEMORY"] == "off"
        assert config["web_search"] == "disabled" and config["approval_policy"] == "never"
        for name in ("shell_tool", "hooks", "apps", "plugins", "browser_use", "computer_use", "multi_agent"):
            assert config["features." + name] is False
        assert cmd[-1] == "-" and "--ignore-user-config" in cmd and "--ignore-rules" in cmd
        assert "--db-path" in config["mcp_servers.mnemos.args"]


def test_recover_interrupted_hour_only_once(tmp_path):
    active = {"id": "interrupted", "runner": "codex", "kind": "mine", "status": "running"}
    marker = tmp_path / "running.json"
    marker.write_text(json.dumps(active), encoding="utf8")
    records = []
    life._recover_codex_hour(tmp_path, records)
    assert records[0]["status"] == "failed"
    assert records[0]["ended_at"] and not marker.exists()
    # A crash can also occur after the final append and before marker removal.
    marker.write_text(json.dumps(active), encoding="utf8")
    life._recover_codex_hour(tmp_path, records)
    assert len((tmp_path / "hours.jsonl").read_text().splitlines()) == 1


def test_reflection_provenance_migrates_a_previous_database(tmp_path):
    import sqlite3

    db = tmp_path / "older.db"
    EngramStore(db).close()
    with sqlite3.connect(db) as conn:
        conn.execute("ALTER TABLE reflection_queue DROP COLUMN hour_id")
        conn.execute("ALTER TABLE reflection_queue DROP COLUMN answer_model")
        conn.execute("UPDATE meta SET value='19' WHERE key='schema_version'")
        conn.execute("INSERT INTO reflection_queue(id, kind, target_id, prompt, created_at, answer) "
                     "VALUES('old','lesson','entry','What changed?', CURRENT_TIMESTAMP,'Old answer')")
    EngramStore(db).close()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT answer, hour_id, answer_model FROM reflection_queue WHERE id='old'").fetchone() == (
            "Old answer", "", "")
    assert len(list((tmp_path / "backups").glob("older.pre-v20-*.db"))) == 1

@pytest.mark.parametrize("kind", life.HOUR_KINDS)
def test_server_rejects_a_tool_outside_the_hours_allowlist(kind):
    import asyncio
    from mnemos.simple_mcp import _hour_server
    from mnemos.codex_hour import TOOLS
    from mcp.server.fastmcp.exceptions import ToolError

    server = _hour_server(kind)
    assert {t.name for t in asyncio.run(server.list_tools())} == set(TOOLS[kind])
    assert not asyncio.run(server.list_resources())
    assert not asyncio.run(server.list_resource_templates())
    with pytest.raises(ToolError, match="Unknown tool"):
        asyncio.run(server.call_tool("mnemos_page", {}))


def test_codex_first_session_names_the_native_runner(tmp_path):
    from mnemos.setup.harnesses import CODEX
    from mnemos.simple_runtime import MnemosRuntime

    rt = MnemosRuntime(agent_id="codex", db_path=str(tmp_path / "test.db"))
    try:
        _, instructions = rt._other_setup_part(CODEX)
        assert "life --hour mine --runner codex" in instructions and "OpenAI" in instructions
    finally:
        rt.close()

def test_codex_dream_uses_local_embeddings_with_a_remote_provider_configured(tmp_path, monkeypatch):
    from mnemos.store import embedding_index

    choices = []
    class Index:
        available = False
        def __init__(self, **kwargs):
            choices.append(kwargs["provider"])

    monkeypatch.setattr(embedding_index, "EmbeddingIndex", Index)
    monkeypatch.setenv("MNEMOS_EMBEDDING_PROVIDER", "gemini")
    assert life._rhymes(None, tmp_path / "fixture.db", SCOPE, "", local_only=True) == []
    assert choices == ["local"]


def test_unknown_cli_version_is_refused_before_reading_memory(tmp_path, monkeypatch):
    from mnemos import codex_hour
    from sys import executable

    monkeypatch.setattr(codex_hour, "executable", lambda: executable)
    monkeypatch.setattr(codex_hour, "_version", lambda *args: "codex-cli 0.999.0")
    result = life.run_hour("mine", db_path=str(tmp_path / "absent.db"), **SCOPE)
    assert result["status"] == "failed" and "0.999.0" in result["reason"]
    assert not life.hours_dir("codex").exists()
