"""The embedding model loads in the background: the server answers before it is ready."""

import json
import tempfile
import threading
import time

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from coderag import RAGCodebaseAgent, get_config  # noqa: E402
from coderag.index import ModelUnavailable, SharedEncoder, VectorIndex  # noqa: E402
from coderag.web.app import create_app  # noqa: E402
from coderag.web.limits import RateLimiter  # noqa: E402
from coderag.web.registry import Demo  # noqa: E402
from coderag.web.settings import Settings  # noqa: E402
from conftest import FakeLLM, HashEncoder  # noqa: E402


class GatedLoad:
    """A model load that blocks until the test opens the gate (or fails, when told to)."""

    def __init__(self, fail=False):
        self.gate = threading.Event()
        self.fail = fail
        self.names = []

    def __call__(self, name):
        self.names.append(name)
        self.gate.wait(10)
        if self.fail:
            raise OSError("no weights")
        return HashEncoder()


def wait_for(predicate, timeout=5):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        time.sleep(0.01)


def sse_events(response):
    events = []
    for block in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


# ── SharedEncoder.loading ────────────────────────────────────────────────────
def test_encoder_loads_in_background_and_encode_waits():
    load = GatedLoad()
    encoder = SharedEncoder.loading("m", load=load)
    assert encoder.status == "loading"
    result = {}
    worker = threading.Thread(target=lambda: result.update(out=encoder.encode(["a b"])))
    worker.start()
    time.sleep(0.05)
    assert "out" not in result                      # encode() waits for the model
    load.gate.set()
    worker.join(5)
    assert result["out"].shape == (1, 64) and encoder.status == "ready" and load.names == ["m"]


def test_encoder_failed_load():
    load = GatedLoad(fail=True)
    load.gate.set()
    encoder = SharedEncoder.loading("m", load=load)
    wait_for(lambda: encoder.status != "loading")
    assert encoder.status == "failed" and isinstance(encoder.error, OSError)
    with pytest.raises(ModelUnavailable, match="failed to load"):
        encoder.encode(["x"])


def test_encoder_wait_times_out():
    load = GatedLoad()
    encoder = SharedEncoder.loading("m", load=load, wait=0.05)
    with pytest.raises(ModelUnavailable, match="still loading"):
        encoder.encode(["x"])
    load.gate.set()


def test_loaded_encoder_is_ready():
    assert SharedEncoder(HashEncoder()).status == "ready"


# ── the web app while the model loads ────────────────────────────────────────
def make_app(sample_repo, embedder):
    """A demo whose real FAISS index searches with `embedder` (the lazily loaded model)."""
    config = get_config("v7")
    agent = RAGCodebaseAgent(sample_repo, config, index=VectorIndex(config.embed_model, model=HashEncoder()),
                             load_llm=False, verbose=False)
    agent.index.model = embedder
    demo = Demo(id="sample", name="Sample", url="https://github.com/o/r", sha="a" * 40,
                root="src", questions=["q?"], agents={"v7": agent})
    app = create_app(Settings(data_dir=tempfile.mkdtemp(prefix="coderag-test-")), demos={"sample": demo},
                     llm_factory=lambda choice: None if choice.provider == "none" else FakeLLM("ok [S1]"),
                     limiter=RateLimiter(), embedder=embedder)
    return TestClient(app)


def test_pages_and_graph_answer_while_the_model_loads(sample_repo):
    load = GatedLoad()
    c = make_app(sample_repo, SharedEncoder.loading("m", load=load))
    try:
        assert c.get("/api/health").json()["model"] == "loading"
        ready = c.get("/api/ready")                  # the Azure startup probe: must not wait for the model
        assert ready.status_code == 200 and ready.json()["model"] == "loading"
        assert c.get("/api/demos").status_code == 200
        graph = c.get("/api/repos/sample/graph")
        assert graph.status_code == 200 and graph.json()["nodes"]
    finally:
        load.gate.set()


def test_question_during_warm_up_waits_then_answers(sample_repo):
    load = GatedLoad()
    c = make_app(sample_repo, SharedEncoder.loading("m", load=load))
    threading.Timer(0.2, load.gate.set).start()
    r = c.post("/api/repos/sample/ask", json={"question": "what does transform do?"})
    kinds = [kind for kind, _ in sse_events(r)]
    assert r.status_code == 200
    assert kinds[0] == "status" and kinds[1] == "sources" and kinds[-1] == "done"
    assert c.get("/api/health").json()["model"] == "ready"


def test_retrieve_waits_for_the_model(sample_repo):
    load = GatedLoad()
    c = make_app(sample_repo, SharedEncoder.loading("m", load=load))
    threading.Timer(0.2, load.gate.set).start()
    r = c.post("/api/repos/sample/retrieve", json={"question": "transform"})
    assert r.status_code == 200 and r.json()["sources"]


def test_failed_model_is_reported(sample_repo):
    load = GatedLoad(fail=True)
    load.gate.set()
    encoder = SharedEncoder.loading("m", load=load)
    wait_for(lambda: encoder.status == "failed")
    c = make_app(sample_repo, encoder)
    ready = c.get("/api/ready")
    assert ready.status_code == 503 and ready.json()["checks"]["model"] == "failed to load"
    r = c.post("/api/repos/sample/retrieve", json={"question": "transform"})
    assert r.status_code == 503 and "failed to load" in r.json()["error"] and r.headers["Retry-After"]
    events = sse_events(c.post("/api/repos/sample/ask", json={"question": "transform"}))
    assert events == [("error", {"code": "model_unavailable", "message": "The search model failed to load."})]
    assert c.get("/api/repos/sample/graph").status_code == 200        # the graph still works


def test_create_app_returns_before_the_model_loads(monkeypatch, tmp_path):
    """The default embedder (no embedder passed) loads on a thread: create_app() doesn't wait for it."""
    load = GatedLoad()
    monkeypatch.setattr("coderag.index._load_model", load)
    try:
        start = time.monotonic()
        app = create_app(Settings(data_dir=str(tmp_path)), demos={}, limiter=RateLimiter(),
                         llm_factory=lambda choice: None)
        assert time.monotonic() - start < 5
        assert TestClient(app).get("/api/health").json()["model"] == "loading"
        wait_for(lambda: load.names)
        assert load.names == [get_config().embed_model]
    finally:
        load.gate.set()
