"""
Finished answers kept in the database, so a question asked before costs no LLM quota
even after the server slept (the in-memory AnswerCache in limits.py is lost then).

Only answers about public repositories written with the server's models are kept, never
those about private ones or written with a visitor's own key. A row holds a hash of the
question, not its text, and nothing about who asked. The key includes a fingerprint of the
index, so a rebuilt repo or demo never gets answers whose source numbers belong to the old one.
"""

import hashlib
import json
import logging
from datetime import timedelta

log = logging.getLogger("coderag.web.answers")

REVISION = 1            # raise it when the prompt or the event format changes: older rows are ignored


def fingerprint(agent):
    """A digest of the indexed chunks (computed once per loaded index)."""
    known = getattr(agent, "_answers_fingerprint", None)
    if known is None:
        digest = hashlib.sha256()
        for chunk in agent.chunks:
            digest.update(chunk.encode("utf-8", "replace") + b"\0")
        known = agent._answers_fingerprint = digest.hexdigest()
    return known


class SavedAnswers:
    """A failing database never fails an answer: errors are logged and count as a miss."""

    def __init__(self, db, size=2000, days=30, clock=None):
        from ..db.models import utcnow
        self.db, self.size, self.days = db, size, days
        self.clock = clock or utcnow

    @staticmethod
    def key(cache_key, agent):
        parts = [REVISION, fingerprint(agent), cache_key]
        return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()

    def get(self, key):
        """The stored events, or None."""
        from ..db.models import Answer
        if self.size <= 0:
            return None
        now = self.clock()
        try:
            with self.db.session() as s:
                row = s.get(Answer, key)
                if row is None or row.created_at < now - timedelta(days=self.days):
                    return None
                if row.last_used_at < now - timedelta(days=1):
                    row.last_used_at = now
                return list(row.events)
        except Exception as e:                      # noqa: BLE001
            log.warning("saved answers: read failed (%s)", type(e).__name__)
            return None

    def put(self, key, repo_id, events):
        """Keep `events`; expired rows go, and past `size` the least recently used ones."""
        from ..db.models import Answer
        if self.size <= 0:
            return
        now = self.clock()
        events = [{k: v for k, v in e.items() if k != "context"} for e in events]     # the prompt's text isn't replayed
        try:
            with self.db.session() as s:
                s.merge(Answer(key=key, repo_id=repo_id, events=events, created_at=now, last_used_at=now))
                s.flush()
                s.query(Answer).filter(Answer.created_at < now - timedelta(days=self.days)).delete()
                extra = s.query(Answer).count() - self.size
                if extra > 0:
                    old = [k for (k,) in s.query(Answer.key).order_by(Answer.last_used_at, Answer.key).limit(extra)]
                    s.query(Answer).filter(Answer.key.in_(old)).delete(synchronize_session=False)
        except Exception as e:                      # noqa: BLE001
            log.warning("saved answers: write failed (%s)", type(e).__name__)

    def drop_repos(self, repo_ids):
        """Remove the answers about these repositories."""
        from ..db.models import Answer
        if repo_ids:
            with self.db.session() as s:
                s.query(Answer).filter(Answer.repo_id.in_(list(repo_ids))).delete(synchronize_session=False)
