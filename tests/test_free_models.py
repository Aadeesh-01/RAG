"""The server's free models: their order, what private repositories may use, and the saved answers. No network."""

from datetime import timedelta

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from conftest import FakeIndex, FakeLLM, HashEncoder  # noqa: E402
from coderag import RAGCodebaseAgent, get_config  # noqa: E402
from coderag.db.models import Answer  # noqa: E402
from coderag.web.app import LLMChoice, LLMFactory, create_app, remote_config  # noqa: E402
from coderag.web.registry import Demo  # noqa: E402
from coderag.web.settings import ConfigError, Settings  # noqa: E402

KEYS = {"GEMINI_API_KEY": "g", "GROQ_API_KEY": "q", "OPENROUTER_API_KEY": "o"}


@pytest.fixture
def keys(monkeypatch):
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


def names(chain):
    return [b.name.split("/")[0] for b in chain.backends] if chain else []


# ── the chain ────────────────────────────────────────────────────────────────
def test_the_default_order_and_missing_keys(keys):
    assert names(LLMFactory(Settings())(LLMChoice())) == ["gemini", "gemini", "groq", "groq", "openrouter"]
    keys.delenv("GEMINI_API_KEY")
    assert names(LLMFactory(Settings())(LLMChoice())) == ["groq", "groq", "openrouter"]


def test_the_chain_setting_and_the_older_one():
    s = Settings.from_env({"CODERAG_SERVER_LLM_CHAIN": "groq:a/b, openrouter:c/d:free"})
    assert s.llm_chain() == [("groq", "a/b"), ("openrouter", "c/d:free")]
    assert Settings.from_env({"CODERAG_SERVER_LLM_MODELS": "x,y"}).llm_chain() == [("groq", "x"), ("groq", "y")]
    for bad in ({"server_llm_chain": ("nobody:x",)}, {"server_llm_chain": ("groq",)}, {"private_llm_providers": ("nobody",)}):
        with pytest.raises(ConfigError):
            Settings(**bad).validate()


def test_reasoning_and_token_limits_per_model():
    lite, groq = remote_config("gemini", "gemini-3.5-flash-lite"), remote_config("groq", "openai/gpt-oss-120b")
    assert (lite.reasoning_effort, lite.max_new_tokens) == ("minimal", 4096)
    assert (groq.reasoning_effort, groq.max_new_tokens) == ("low", 1024)
    assert remote_config("gemini", "gemini-3.8-flash").reasoning_effort == "low"        # it refuses "minimal"


# ── private repositories ─────────────────────────────────────────────────────
def test_private_code_goes_only_to_allowed_providers(keys):
    factory = LLMFactory(Settings())
    assert names(factory.for_private(LLMChoice())) == ["groq", "groq"]
    assert names(factory.for_private(LLMChoice(provider="gemini"))) == ["groq", "groq"]       # no key: the server's
    assert factory.for_private(LLMChoice(provider="gemini", api_key="mine")).name.startswith("gemini/")
    keys.delenv("GROQ_API_KEY")
    assert LLMFactory(Settings()).for_private(LLMChoice()) is None
    assert LLMFactory(Settings(private_llm_providers=())).for_private(LLMChoice()) is None


# ── the server ───────────────────────────────────────────────────────────────
class Factory:
    server_available = True

    def __init__(self):
        self.llm, self.private_calls = FakeLLM("It is DataProcessor.transform [S1]"), 0

    def __call__(self, choice):
        return self.llm

    def for_private(self, choice):
        self.private_calls += 1
        return None


def make(repo, tmp_path, private=False, **settings):
    agent = RAGCodebaseAgent(repo, get_config("v7"), index=FakeIndex(), load_llm=False, verbose=False)
    demo = Demo(id="sample", name="Sample", private=private, agents={"v7": agent})
    factory = Factory()
    app = create_app(Settings(data_dir=str(tmp_path), **settings), demos={"sample": demo}, llm_factory=factory,
                     embedder=HashEncoder())
    return TestClient(app), app, factory


def ask(client, question="Who calls normalize_name?", **body):
    r = client.post("/api/repos/sample/ask", json={"question": question, **body})
    assert r.status_code == 200
    return r.text


def rows(app):
    with app.state.db.session() as s:
        return s.query(Answer).count()


def test_a_saved_answer_survives_a_restart(sample_repo, tmp_path):
    client, app, first = make(sample_repo, tmp_path)
    ask(client)
    assert len(first.llm.calls) == 1 and rows(app) == 1
    client, app, second = make(sample_repo, tmp_path)                 # a new process on the same database
    text = ask(client, "who calls  NORMALIZE_NAME?")
    assert second.llm.calls == [] and "DataProcessor.transform [S1]" in text and '"cached": true' in text
    with app.state.db.session() as s:
        [row] = s.query(Answer).all()
        assert "normalize_name?" not in str(row.events).lower() and "context" not in row.events[0]


def test_a_rebuilt_index_gets_a_new_answer(sample_repo, tmp_path):
    client, _, _ = make(sample_repo, tmp_path)
    ask(client)
    client, app, second = make(sample_repo, tmp_path)
    app.state.repos.demos["sample"].agents["v7"].chunks[0] += "\n# changed"
    ask(client)
    assert len(second.llm.calls) == 1


def test_own_keys_and_debug_answers_are_not_saved(sample_repo, tmp_path):
    client, app, _ = make(sample_repo, tmp_path)
    ask(client, llm={"provider": "groq", "api_key": "mine"})
    ask(client, debug=True)
    assert rows(app) == 0


def test_a_private_repo_never_reaches_the_public_chain_or_the_table(sample_repo, tmp_path):
    client, app, factory = make(sample_repo, tmp_path, private=True)
    app.state.repos.private = lambda repo_id: False                   # opened; the repo itself is marked private
    text = ask(client)
    assert factory.private_calls == 1 and factory.llm.calls == []
    assert "event: sources" in text and "private_no_llm" in text and rows(app) == 0


def test_old_and_surplus_answers_go(sample_repo, tmp_path):
    client, app, _ = make(sample_repo, tmp_path, saved_answers=2)
    saved = app.state.saved
    for n in range(4):
        saved.put(str(n), "sample", [{"type": "done"}])
    assert rows(app) == 2 and saved.get("3") == [{"type": "done"}] and saved.get("0") is None
    now = saved.clock()
    saved.clock = lambda: now + timedelta(days=31)
    assert saved.get("3") is None
    saved.drop_repos({"sample"})
    assert rows(app) == 0


def test_a_failing_database_does_not_fail_the_answer(sample_repo, tmp_path):
    client, app, _ = make(sample_repo, tmp_path)

    class Broken:
        def session(self):
            raise RuntimeError("down")

    app.state.saved.db = Broken()
    assert "event: done" in ask(client)
