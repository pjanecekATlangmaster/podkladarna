"""Série selhaných jobů → jeden e-mail provozovateli (app.failure_streak, Petr 2026-12-04)."""

from __future__ import annotations

import pytest


def _finish(db, name: str, status: str, *, sample: bool = False) -> str:
    opts = {"sample": True} if sample else {}
    job = db.create_job(name, "sprint_4000", opts)
    db.update_job(job["id"], status=status, phase="error" if status == "failed" else "done", error="chyba stahování")
    if status == "failed":
        db.append_log(job["id"], "CHYBA: Neúplné stažení (1 z 2 B)")
    return job["id"]


@pytest.mark.parametrize(
    "statuses, sent",
    [
        (["failed", "failed"], 0),  # pod prahem
        (["failed", "failed", "failed"], 1),  # práh 3 → jeden e-mail
        (["failed", "failed", "failed", "failed"], 1),  # dál ve stejné sérii už ne
        (["failed", "failed", "done", "failed"], 0),  # doběhnutý job sérii přeruší
        (["failed"] * 3 + ["done"] + ["failed"] * 3, 2),  # nová série = nový e-mail
    ],
)
def test_failure_streak_mails_once_per_series(data_dir, monkeypatch, statuses, sent):
    import app.db as db
    import app.mail as mail
    from app import failure_streak, settings

    monkeypatch.setattr(settings, "FAILURE_STREAK_ALERT", 3)
    monkeypatch.setattr(settings, "FEEDBACK_TO", "provoz@example.com")
    mails = []
    monkeypatch.setattr(mail, "send_mail", lambda to, subject, body, **k: mails.append((to, subject, body)))
    for i, status in enumerate(statuses):
        jid = _finish(db, f"job{i}", status)
        if status == "failed":
            failure_streak.check(jid)
            failure_streak.check(jid)  # worker po pádu procesu zkusí totéž – značka brání druhému e-mailu
    assert len(mails) == sent
    if mails:
        to, subject, body = mails[0]
        assert to == "provoz@example.com"
        assert "3 jobů po sobě selhalo" in subject
        assert "Neúplné stažení" in body


def test_failure_streak_ignores_samples_and_can_be_disabled(data_dir, monkeypatch):
    import app.db as db
    import app.mail as mail
    from app import failure_streak, settings

    monkeypatch.setattr(settings, "FEEDBACK_TO", "provoz@example.com")
    mails = []
    monkeypatch.setattr(mail, "send_mail", lambda *a, **k: mails.append(a))
    ids = [_finish(db, f"s{i}", "failed", sample=True) for i in range(3)]
    monkeypatch.setattr(settings, "FAILURE_STREAK_ALERT", 3)
    assert failure_streak.check(ids[-1]) is False  # ukázky se nepočítají
    ids = [_finish(db, f"j{i}", "failed") for i in range(3)]
    monkeypatch.setattr(settings, "FAILURE_STREAK_ALERT", 0)
    assert failure_streak.check(ids[-1]) is False
    assert mails == []
