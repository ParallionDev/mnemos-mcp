"""Process-local model worker for a native hour's isolated MCP server."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from contextlib import redirect_stdout
from pathlib import Path

from ..codex_hour import PROCESS_ENV, phase


class HourLocalModel:
    """Load on a new interpreter's main thread and send only text/vector pairs.

    Scientific-library imports can stall inside the Windows MCP process.
    Neither loading nor inference can block the hour's stdio or hold a store
    connection in this worker.
    """

    LOAD_SECONDS = 45
    ENCODE_SECONDS = 10

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        self._ready = threading.Event()
        self._closed = threading.Event()
        self._started = time.monotonic()
        self._error = "the local embedding process exited before loading the model"
        self._process: subprocess.Popen | None = None
        self._requests: queue.Queue = queue.Queue()
        threading.Thread(target=self._serve, name="mnemos-hour-embeddings", daemon=True).start()

    def _serve(self) -> None:
        # The worker receives the isolated home and the cached weights path.
        # It needs no store, signing gate, login, or network credentials.
        allowed = PROCESS_ENV | {"HOME", "USERPROFILE", "HF_HUB_CACHE",
                                 "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"}
        env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        env.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1", HF_HUB_DISABLE_IMPLICIT_TOKEN="1")
        try:
            process = self._process = subprocess.Popen(
                [sys.executable, "-I", "-X", "utf8", "-m", __name__, str(self._folder)],
                cwd=self._folder, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if self._closed.is_set():
                return
            status = process.stdout.readline().strip()
            if status != "ready":
                self._error = status or self._error
                return
            self._error = ""
            self._ready.set()
            while (request := self._requests.get()) is not None:
                texts, reply = request
                process.stdin.write(json.dumps(texts) + "\n")
                process.stdin.flush()
                reply.put(json.loads(process.stdout.readline()))
        except (OSError, ValueError):
            phase(self._folder, "Local embedding worker communication ended")
        finally:
            self.close()
            if self._process is not None:
                self._process.wait()
                self._process.stdin.close()
                self._process.stdout.close()
            self._ready.set()

    def get(self) -> HourLocalModel:
        if not self._ready.wait(max(0, self.LOAD_SECONDS - (time.monotonic() - self._started))):
            phase(self._folder, "Embedding startup exceeded its deadline; using keywords")
            self.close()
            raise TimeoutError("the local embedding model did not become ready during hour startup")
        if self._error:
            raise RuntimeError(self._error)
        if not self.running:
            raise RuntimeError("the local embedding worker stopped")
        return self

    @property
    def running(self) -> bool:
        return not self._closed.is_set() and self._process is not None and self._process.poll() is None

    def encode(self, texts: list[str]) -> list[list[float] | None]:
        if not self.running:
            raise RuntimeError("the local embedding worker stopped")
        reply: queue.Queue = queue.Queue(maxsize=1)
        self._requests.put((texts, reply))
        try:
            return reply.get(timeout=self.ENCODE_SECONDS)
        except queue.Empty:
            self.close()
            raise TimeoutError("the local embedding worker did not answer") from None

    def close(self) -> None:
        if not self._closed.is_set():
            self._closed.set()
            self._requests.put(None)
        if self._process is not None and self._process.poll() is None:
            try:
                self._process.kill()
            except OSError:
                pass


def _worker(folder: Path) -> None:
    from .embedding_index import LOCAL_MODEL, _check_local_deps, _shared_local_model

    output = sys.stdout
    with redirect_stdout(sys.stderr):
        started = time.monotonic()
        phase(folder, "Embedding dependency import started")
        try:
            if not _check_local_deps():
                phase(folder, "Embedding dependencies unavailable")
                print("the local embedding dependencies are unavailable", file=output, flush=True)
                return
            phase(folder, "Embedding dependency import completed; cached model load started")
            model = _shared_local_model(LOCAL_MODEL)
            if model is None:
                phase(folder, "Cached embedding model unavailable")
                print("the local embedding model is unavailable", file=output, flush=True)
                return
        except Exception as exc:
            phase(folder, f"Cached embedding model load failed ({type(exc).__name__})")
            print(f"the cached model failed to load ({type(exc).__name__})", file=output, flush=True)
            return
        phase(folder, f"Embedding model ready after {time.monotonic() - started:.2f}s")
        print("ready", file=output, flush=True)
        for line in sys.stdin:
            vectors = model.encode(json.loads(line), normalize_embeddings=True, batch_size=32)
            print(json.dumps(vectors.tolist()), file=output, flush=True)


if __name__ == "__main__":
    _worker(Path(sys.argv[1]))
