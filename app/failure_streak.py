"""Několik havarovaných jobů za sebou → jeden e-mail provozovateli (Petr 2026-12-04).

Jeden spadlý job se neřeší (privátní dostane e-mail zadavatel s kopií), ale série selhání znamená
problém instance nebo zdroje (výpadek OpenZU a pomalá záložní linka ostré A 2026-12-03). Po
``FAILURE_STREAK_ALERT`` selháních po sobě (dokončené joby podle konce běhu, bez ukázek) jde na
``FEEDBACK_TO`` jeden e-mail za sérii; série končí prvním jobem, který doběhne. Dvojímu odeslání
(job ve vlastním procesu i worker po pádu procesu) brání značka v ``DATA_ROOT/failure_streak/``
pojmenovaná podle prvního jobu série a založená výhradně (``O_EXCL``). Best-effort, nikdy nevyhazuje.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from app import db, settings

logger = logging.getLogger(__name__)

_CLAIM_DIR = "failure_streak"
_CLAIM_KEEP_DAYS = 60
# Prohlédne se nejvýš tolik posledních dokončených jobů (delší série = poslat stejně, počet „aspoň“).
_SCAN_LIMIT = 50
_ERROR_CHARS = 300


def current_streak() -> list[dict[str, Any]]:
    """Selhané joby od posledního doběhnutého, nejnovější první (bez ukázek ``options.sample``)."""
    marks = ",".join("?" * len(db.JOB_FINISHED_STATUSES))
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT id, name, status, error, updated_at FROM jobs WHERE status IN ({marks}) "
            "AND json_extract(options_json, '$.sample') IS NULL "
            "ORDER BY updated_at DESC LIMIT ?",
            (*db.JOB_FINISHED_STATUSES, _SCAN_LIMIT),
        ).fetchall()
    streak: list[dict[str, Any]] = []
    for row in rows:
        if row["status"] != "failed":
            break
        streak.append(dict(row))
    return streak


def _claim(name: str) -> bool:
    folder = settings.DATA_ROOT / _CLAIM_DIR
    try:
        folder.mkdir(parents=True, exist_ok=True)
        limit = time.time() - _CLAIM_KEEP_DAYS * 86400
        for f in folder.iterdir():
            if f.stat().st_mtime < limit:
                f.unlink(missing_ok=True)
        os.close(os.open(folder / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        return True
    except FileExistsError:
        return False
    except OSError:
        logger.warning("Značku upozornění na sérii selhání nejde založit", exc_info=True)
        return False


def _last_error_line(job_id: str) -> str:
    try:
        lines = [str(e.get("line") or "") for e in db.get_logs(job_id)]
    except Exception:  # noqa: BLE001
        return ""
    errors = [ln for ln in lines if ln.startswith("CHYBA")]
    return errors[-1].splitlines()[0][:_ERROR_CHARS] if errors else ""


def build_email(streak: list[dict[str, Any]]) -> tuple[str, str]:
    """Předmět a text e-mailu (česky, pro provozovatele); ``streak`` nejnovější první."""
    instance = f" {settings.INSTANCE_NAME}" if settings.INSTANCE_NAME else ""
    subject = f"Podkladárna{instance}: {len(streak)} jobů po sobě selhalo"
    base = (settings.PUBLIC_BASE_URL or "").rstrip("/")
    parts = [
        f"Na instanci{instance or ' Podkladárny'} selhalo {len(streak)} jobů po sobě "
        f"(práh {settings.FAILURE_STREAK_ALERT}). Další e-mail přijde až po jobu, který doběhne, a nové sérii selhání.",
        "Častá příčina: výpadek nebo zpomalení zdroje (ČÚZK OpenZU), síť serveru nebo plný disk.",
    ]
    for job in reversed(streak):
        jid = str(job["id"])
        lines = [f"- {job.get('updated_at') or ''}  {job.get('name') or jid} ({jid})"]
        if base:
            lines.append(f"  {base}/?job={jid}")
        err = _last_error_line(jid) or str(job.get("error") or "")[:_ERROR_CHARS]
        if err:
            lines.append(f"  {err}")
        parts.append("\n".join(lines))
    return subject, "\n\n".join(parts) + "\n"


def check(job_id: str) -> bool:
    """Po selhání jobu ``job_id``: série dosáhla prahu → jeden e-mail na ``FEEDBACK_TO``. True = odesláno."""
    try:
        threshold = int(settings.FAILURE_STREAK_ALERT)
        to = (settings.FEEDBACK_TO or "").strip()
        if threshold <= 0 or not to:
            return False
        streak = current_streak()
        if len(streak) < threshold or job_id not in {str(j["id"]) for j in streak}:
            return False
        first = "".join(ch for ch in str(streak[-1]["id"]) if ch.isalnum())
        if not first or not _claim(first):
            return False
        from app.mail import send_mail

        subject, body = build_email(streak)
        send_mail(to, subject, body)
        logger.warning("Série %d selhaných jobů – upozornění odesláno", len(streak))
        return True
    except Exception:  # noqa: BLE001 – upozornění nesmí změnit výsledek jobu
        logger.exception("Upozornění na sérii selhaných jobů selhalo")
        return False
