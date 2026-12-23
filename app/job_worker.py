"""Spustí jeden job v subprocessu (volá worker.py s časovým limitem)."""

from __future__ import annotations

import logging
import os
import sys
import tempfile
from pathlib import Path
import traceback

# numpy načíst v hlavním vlákně dřív, než run_job_pipeline spustí vlákna na pozadí
# (OSM, DTM, podklady). Souběžný první import ve dvou vláknech nechá v sys.modules
# napůl inicializovaný numpy a každý další import v procesu padá
# („cannot load module more than once per process“, job a8b5f9a18917 na testu B).
try:
    import numpy  # noqa: F401
except ImportError:  # pragma: no cover - numpy je v image vždy (GDAL)
    pass

from app import db, disk_space, donations, failure_streak, i18n, source_gate, user_sources
from app import settings as app_settings
from app.mail import (
    MailError,
    build_private_failed_email,
    build_private_ready_email,
    send_mail,
    sender_name,
)
from app.pipeline import build_stats, dtm_summary
from app.pipeline.country_profile import country_elevation_used, job_country_code
from app.pipeline.issue_explain import failure_summary, source_outage_summary, user_summary
from app.pipeline.zip_texts_en import zip_lang
from app.pipeline.preview import resolve_preview_png
from app.pipeline.run_job import run_job_pipeline
from app.proj_env import ensure_proj_data
from app.settings import JOBS_DIR

logger = logging.getLogger("podkladarna.job_worker")

_MAIL_SENT_PREFIX = "E-mail s odkazem odeslán"
_FAIL_MAIL_SENT_PREFIX = "E-mail o chybě odeslán"


def _job_token(job_id: str) -> str | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT download_token FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
    if not row:
        return None
    val = row["download_token"]
    return str(val) if val else None


def _public_base_url(options: dict | None = None) -> str:
    """Základ odkazů: doména zadání jobu ze seznamu SITES, jinak PUBLIC_BASE_URL (čte se živě, env / settings)."""
    site_url = i18n.site_base_url((options or {}).get("site"))
    if site_url:
        return site_url
    return (
        os.environ.get("PUBLIC_BASE_URL") or getattr(app_settings, "PUBLIC_BASE_URL", "") or ""
    ).rstrip("/")


def _job_lang(options: dict | None) -> str:
    lang = str((options or {}).get("lang") or "").strip().lower()
    return lang if lang in i18n.available_langs() else i18n.SOURCE_LANG


def _mail_already_sent(job_id: str, prefix: str = _MAIL_SENT_PREFIX) -> bool:
    return any(prefix in (entry.get("line") or "") for entry in db.get_logs(job_id))


def _notify_private_job(job_id: str) -> None:
    """Po úspěchu pošle e-mail s privátním odkazem (best-effort); texty jako na doméně zadání (Omapic)."""
    # reveal_artifacts=True jen pro sestavení mailu (flags existence na disku).
    job = db.get_job(job_id, reveal_artifacts=True)
    with i18n.site_context(i18n.site_of_options(job.get("options"))):
        _send_private_ready_mail(job_id, job)


def _send_private_ready_mail(job_id: str, job: dict) -> None:
    if not db.job_is_private(job):
        return
    if (job.get("options") or {}).get("order_id"):
        # Objednávka placené domény: místo odkazu ke stažení náhled a odkaz na nákup.
        from app import paid_flow

        paid_flow.notify_order_job(job)
        return
    email = str((job.get("options") or {}).get("notify_email") or "").strip()
    if not email:
        if not ((job.get("options") or {}).get("api_client") or (job.get("options") or {}).get("sample")):
            db.append_log(job_id, "Privátní job bez e-mailu – odkaz neodeslán.")
        return
    token = _job_token(job_id)
    if not token:
        db.append_log(job_id, "CHYBA: privátní job bez download tokenu.")
        logger.error("Privátní job %s nemá download_token.", job_id)
        return
    base = _public_base_url(job.get("options"))
    if not base:
        msg = (
            "PUBLIC_BASE_URL není nastavené – nelze sestavit odkaz v e-mailu. "
            "Nastavte env / .env (viz DEV.md)."
        )
        db.append_log(job_id, f"CHYBA: {msg}")
        logger.error("%s (job %s)", msg, job_id)
        return
    if _mail_already_sent(job_id):
        return
    url = f"{base}/d/{token}"
    preview_url = None
    georef_url = None
    job_dir = JOBS_DIR / job_id
    preview_path = resolve_preview_png(job_dir / "output", job_dir / "work")
    if job.get("has_preview") or preview_path is not None:
        preview_url = f"{base}/api/jobs/{job_id}/preview.png?token={token}"
    if job.get("has_georef_previews"):
        georef_url = (
            f"{base}/api/jobs/{job_id}/download/georef-previews?token={token}"
        )
    hours = app_settings.PRIVATE_JOB_RETENTION_HOURS
    if hours <= 0:
        hours = 48
    preview_attached = preview_path is not None and preview_path.is_file()
    subject, body = build_private_ready_email(
        job_name=job.get("name") or job_id,
        download_url=url,
        retention_hours=hours,
        preview_url=preview_url,
        georef_url=georef_url,
        preview_attached=preview_attached,
        duration_s=job.get("duration_s"),
        area_km2=job.get("area_km2"),
        issues_summary=(
            job.get("error") if job.get("status") == db.STATUS_DONE_WITH_ERRORS else None
        ),
        notices=dtm_summary.notice_lines(job.get("dtm_summary")),
        donate_url=donations.donate_url_for_job(job.get("options"), _job_lang(job.get("options"))),
        lang=_job_lang(job.get("options")),
    )
    try:
        send_mail(
            email,
            subject,
            body,
            attachments=[preview_path] if preview_attached else None,
            from_name=sender_name(_job_lang(job.get("options"))),
        )
        db.append_log(job_id, f"{_MAIL_SENT_PREFIX} na {email}.")
    except MailError as exc:
        db.append_log(job_id, f"CHYBA odeslání e-mailu: {exc}")


# Kopie provozovateli: kolik posledních záznamů logu a znaků přiložit.
_OPERATOR_LOG_ENTRIES = 25
_OPERATOR_LOG_MAX_CHARS = 8000


def job_page_url(job_id: str, options: dict | None = None) -> str | None:
    """Odkaz na stránku jobu (detail + log), bez tokenu ke stažení. None bez PUBLIC_BASE_URL a SITES."""
    base = _public_base_url(options)
    return f"{base}/?job={job_id}" if base else None


def _operator_failure_details(job_id: str) -> str:
    """Technická část kopie provozovateli: ID jobu, řádky CHYBA a konec logu."""
    entries = [str(e.get("line") or "") for e in db.get_logs(job_id)]
    errors = [ln for ln in entries if ln.startswith("CHYBA")][-5:]
    tail = "\n".join(entries[-_OPERATOR_LOG_ENTRIES:])
    if len(tail) > _OPERATOR_LOG_MAX_CHARS:
        tail = "…\n" + tail[-_OPERATOR_LOG_MAX_CHARS:]
    parts = [f"Job: {job_id}"]
    if errors:
        parts.append("Chyba:\n" + "\n".join(errors))
    parts.append(f"Konec logu ({min(len(entries), _OPERATOR_LOG_ENTRIES)} záznamů):\n{tail}")
    return "\n\n".join(parts)


# Příloha kopie provozovateli: celý technický log, nejvýš tolik bajtů (konec logu).
_OPERATOR_LOG_ATTACH_MAX_BYTES = 512_000


def _operator_log_attachment(job_id: str, folder: Path) -> Path | None:
    """Celý technický log jobu jako textová příloha kopie provozovateli (None bez logu).

    Stejný obsah jako „Technický log“ na stránce jobu; delší log se ořízne zepředu.
    """
    entries = db.get_logs(job_id)
    if not entries:
        return None
    text = "\n".join(f"{e.get('at') or ''}  {e.get('line') or ''}" for e in entries) + "\n"
    data = text.encode("utf-8")
    if len(data) > _OPERATOR_LOG_ATTACH_MAX_BYTES:
        cut = data[-_OPERATOR_LOG_ATTACH_MAX_BYTES:].decode("utf-8", errors="ignore")
        data = ("… (začátek logu vynechán)\n" + cut).encode("utf-8")
    path = folder / f"podkladarna-log-{job_id}.txt"
    path.write_bytes(data)
    return path


def _operator_log_files(job_id: str, folder: Path) -> list[Path]:
    """Přílohy technické části (celý log); chyba zápisu e-mail neshodí."""
    try:
        path = _operator_log_attachment(job_id, folder)
    except OSError:
        logger.exception("Příloha logu jobu %s se nepodařila", job_id)
        return []
    return [path] if path else []


def notify_private_failure(job_id: str) -> None:
    """Privátní job skončil chybou: e-mail zadavateli, kopie FEEDBACK_TO s koncem logu.

    Best-effort, nikdy nevyhazuje. Volá se z job_worker (výjimka v pipeline),
    worker.py (timeout, pád subprocesu) i po restartu serveru.
    Oba e-maily mají odkaz na stránku jobu s logem; provozovatel navíc dostane
    technickou chybu, konec logu a celý log v příloze (zadavatel je nevidí).
    Zadal-li job provozovatel sám, technická část je v jeho jediném e-mailu.
    """
    try:
        job = db.get_job(job_id)
        if not db.job_is_private(job) or job.get("status") != "failed":
            return
        order_id = (job.get("options") or {}).get("order_id")
        if order_id:
            from app import orders

            orders.mark_failed(str(order_id))  # neblokuje další objednávku na týž e-mail
        email = str((job.get("options") or {}).get("notify_email") or "").strip()
        if not email:
            return
        if _mail_already_sent(job_id, _FAIL_MAIL_SENT_PREFIX):
            return
        common = dict(
            job_name=job.get("name") or job_id,
            error=job.get("error"),
            duration_s=job.get("duration_s"),
            job_url=job_page_url(job_id, job.get("options")),
        )
        operator = (app_settings.FEEDBACK_TO or "").strip()
        # Zadal-li job sám provozovatel, dostane jeden e-mail rovnou s technickou částí.
        own_job = bool(operator) and operator.lower() == email.lower()
        with tempfile.TemporaryDirectory(prefix="podkladarna-mail-") as tmp:
            log_files = _operator_log_files(job_id, Path(tmp)) if operator else []
            details = _operator_failure_details(job_id) if own_job else None
            # Zadavateli v jeho jazyce; kopie provozovateli (i vlastní job provozovatele) česky.
            user_lang = i18n.SOURCE_LANG if own_job else _job_lang(job.get("options"))
            # Zadavateli jako na doméně zadání (česky z Omapicu = Omapic); kopie provozovateli beze změny.
            with i18n.site_context(None if own_job else i18n.site_of_options(job.get("options"))):
                subject, body = build_private_failed_email(**common, operator_details=details, lang=user_lang)
                from_name = sender_name(user_lang)
            try:
                send_mail(email, subject, body, attachments=log_files if own_job else None, from_name=from_name)
                db.append_log(job_id, f"{_FAIL_MAIL_SENT_PREFIX} na {email}.")
            except MailError as exc:
                db.append_log(job_id, f"CHYBA odeslání e-mailu o chybě: {exc}")
            if operator and not own_job:
                try:
                    subject_op, body_op = build_private_failed_email(
                        **common, operator_details=_operator_failure_details(job_id)
                    )
                    send_mail(
                        operator, f"[kopie] {subject_op}", body_op, attachments=log_files
                    )
                except MailError as exc:
                    db.append_log(job_id, f"CHYBA odeslání kopie e-mailu o chybě: {exc}")
    except Exception:
        logger.exception("E-mail o chybě privátního jobu %s selhal", job_id)


def retry_missed_private_mails(*, limit: int = 50) -> list[str]:
    """Po restartu tipu znovu pošle mail u done privátních jobů bez úspěšného odeslání.

    Pokrývá race: job stihne `Status: done`, pak redeploy zabije proces před SMTP,
    nebo chybějící PUBLIC_BASE_URL/SMTP v původním procesu.
    Neposílá odkaz, když na disku už není ZIP (mrtvý token by Petr zmátl).
    """
    resent: list[str] = []
    for job in db.list_jobs(limit=limit, include_private=True):
        if job.get("status") not in db.JOB_DONE_STATUSES:
            continue
        if not db.job_is_private(job):
            continue
        if db.job_is_expired(job):
            continue
        if _mail_already_sent(job["id"]):
            continue
        lines = [e.get("line") or "" for e in db.get_logs(job["id"])]
        if not any("Status: done" in ln for ln in lines):
            continue
        # Privátní API schová has_output – zkontroluj disk přímo.
        job_dir = JOBS_DIR / job["id"]
        if not db._job_has_output(job_dir):
            logger.info(
                "Skip private mail retry for %s – chybí výstupní ZIP na disku.",
                job["id"],
            )
            continue
        logger.info("Retry private mail for job %s", job["id"])
        try:
            _notify_private_job(job["id"])
        except Exception:
            logger.exception("Retry private mail failed for %s", job["id"])
            continue
        if _mail_already_sent(job["id"]):
            resent.append(job["id"])
    return resent


def _record_usage(job_id: str, status: str) -> None:
    """Souhrnná statistika použití (patička webu); chyba job neshodí."""
    try:
        db.record_job_usage(job_id, status)
    except Exception:
        logger.exception("Statistika použití jobu %s selhala", job_id)


def _trim_order_work(job_id: str) -> None:
    """Hotový job objednávky: smaže mezivýsledky ve work/ (až po e-mailu s náhledem); chyba job neshodí."""
    try:
        from app import paid_flow

        freed = paid_flow.trim_order_work(job_id)
        if freed:
            db.append_log(job_id, f"Mezivýsledky objednávky smazány ({freed / 1e6:.0f} MB).")
    except Exception:
        logger.exception("Úklid mezivýsledků objednávky %s selhal", job_id)


def _source_outage(job_id: str, job_dir: Path, technical: str):
    """Zdroj výšek, na jehož výpadku job selhal (``app.source_gate.failed_job_outage``), jinak None."""
    try:
        options = db.get_job(job_id).get("options") or {}
        if options.get("user_sources") and not country_elevation_used(options):  # výšky ze souborů zadavatele, ne ze zdroje země
            return None
        log_text = ""
        try:
            with open(job_dir / "log.txt", "rb") as fh:
                fh.seek(0, 2)
                fh.seek(max(0, fh.tell() - 512_000))
                log_text = fh.read().decode("utf-8", "replace")
        except OSError:
            pass
        return source_gate.failed_job_outage(job_country_code(options), technical, log_text)
    except Exception:  # noqa: BLE001 – rozpoznání výpadku nesmí shodit zápis stavu
        logger.warning("Rozpoznání výpadku zdroje u jobu %s selhalo", job_id, exc_info=True)
        return None


def _failure_summary_for(job_id: str, technical: str, lang: str) -> str:
    """Souhrn chyby pro web a e-mail jako na doméně zadání (česky z Omapicu bez „Petrovi“)."""
    try:
        options = db.get_job(job_id).get("options")
    except Exception:  # noqa: BLE001 – souhrn chyby nesmí shodit zápis stavu
        options = None
    with i18n.site_context(i18n.site_of_options(options)):
        return failure_summary(technical, lang)


def run_job(job_id: str) -> int:
    """Běh jobu; vlastní data zadavatele (``app.user_sources``) se po něm vždy smažou."""
    try:
        return _run_job(job_id)
    finally:
        try:
            if user_sources.cleanup_job(JOBS_DIR / job_id):
                db.append_log(job_id, "Vlastní výšková data zadavatele smazána.")
        except Exception:  # noqa: BLE001 – úklid nesmí změnit výsledek jobu; pojistka v denním úklidu
            logger.exception("Smazání vlastních dat jobu %s selhalo", job_id)


def _run_job(job_id: str) -> int:
    job_dir = JOBS_DIR / job_id
    ensure_proj_data()

    def log(msg: str) -> None:
        db.append_log(job_id, msg)

    job_lang = "cs"
    disk_space.ensure_reserve()
    try:
        job = db.get_job(job_id)
        job_lang = zip_lang(job.get("options"))
        db.update_job(job_id, status="running", phase="prepare", error=None)
        log("")
        log(f"Start jobu {job_id} · preset {job['preset_id']}")

        issues = run_job_pipeline(
            job_dir,
            job["preset_id"],
            job["options"],
            log,
            job_name=job["name"],
        )
        build_stats.write(job_dir, status="done_with_errors" if issues else "done")
        if issues:
            summary = user_summary(issues, job_lang)
            log(f"Shrnutí pro uživatele: {summary}")
            db.update_job(
                job_id,
                status=db.STATUS_DONE_WITH_ERRORS,
                phase="done",
                error=summary,
            )
            log(f"Status: {db.STATUS_DONE_WITH_ERRORS}")
        else:
            db.update_job(job_id, status="done", phase="done")
            log("Status: done")
        _record_usage(job_id, db.STATUS_DONE_WITH_ERRORS if issues else "done")
        # Teprve po zápisu done – při pádu/redeploy během SMTP pomůže
        # retry_missed_private_mails() na startupu.
        if db.job_is_private(job):
            _notify_private_job(job_id)
        if (job.get("options") or {}).get("order_id"):
            _trim_order_work(job_id)
        return 0
    except Exception as exc:
        tb = traceback.format_exc()
        disk_full = disk_space.is_disk_full(exc)
        technical = disk_space.DISK_FULL_MESSAGE if disk_full else str(exc)
        outage = None if disk_full else _source_outage(job_id, job_dir, technical)
        # Stav jako první: na plném disku selže kdejaký zápis (log.txt, build_stats) a job by
        # na webu zůstal „běží“ (ostrá A 2026-11-15). Při plném disku pomůže smazání rezervy.
        try:
            disk_space.write_with_reserve(
                db.update_job,
                job_id,
                status="failed",
                phase="error",
                error=(
                    source_outage_summary(source_gate.label_in(outage, job_lang), job_lang)
                    if outage is not None
                    else _failure_summary_for(job_id, technical, job_lang)
                ),
            )
        except Exception:
            logger.exception("Zápis stavu failed jobu %s selhal", job_id)
        if outage is not None:
            try:
                db.mark_source_outage(job_id, outage.key)
                source_gate._record_impact("job_failed", outage, job_country_code(db.get_job(job_id).get("options")), None)
                log(f"Job selhal na výpadku zdroje {outage.label}; do limitů se nepočítá.")
            except Exception:
                logger.exception("Značka výpadku zdroje u jobu %s nejde zapsat", job_id)
        build_stats.write(job_dir, status="failed")
        try:
            log(f"CHYBA: {exc}")
            if disk_full:
                log(f"CHYBA: {disk_space.DISK_FULL_MESSAGE} – uvolněte místo v /data (cache, staré joby).")
            log(tb)
        except Exception:
            logger.exception("Zápis chyby do logu jobu %s selhal", job_id)
        _record_usage(job_id, "failed")
        notify_private_failure(job_id)
        failure_streak.check(job_id)
        return 1


def _exit_now(code: int) -> None:
    """Ukončí proces hned, bez čekání na vlákna na pozadí.

    Selhaný job nechá běžet stahování na pozadí (podklady ČÚZK, vektory, DTM). Běžný konec
    Pythonu na tato vlákna čeká (ThreadPoolExecutor se připojuje při ukončení interpretu)
    a při výpadku zdroje proces visel, i když byl job v DB už „selhal“; worker držel slot
    a fronta stála až do limitu jobu (ostrá A 2026-12-03, výpadek OpenZU).
    """
    try:
        logging.shutdown()
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(code)


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: python -m app.job_worker <job_id>", file=sys.stderr)
        return 2
    code = run_job(sys.argv[1])
    if code != 0:
        _exit_now(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
