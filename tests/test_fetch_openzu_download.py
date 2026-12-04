"""Stažení listu z OpenZU: useknutý / vadný ZIP se stáhne znovu (job 046c4604c4cf)."""

from __future__ import annotations

import io
import zipfile

import pytest

from app.pipeline import fetch_openzu as fo


def _zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("UJAN08.laz", b"L" * 5000)
    return buf.getvalue()


@pytest.mark.parametrize(
    "bad_payloads, ok",
    [
        ([b"<html>chyba</html>" * 100], True),  # stránka s chybou místo ZIP, druhý pokus OK
        ([_zip_bytes()[:3000], b"x" * 2000], True),  # useknutý ZIP, pak smetí, třetí pokus OK
        ([b"y" * 2000] * fo.DOWNLOAD_ATTEMPTS, False),  # všechny pokusy vadné → FetchError
    ],
)
def test_download_retries_bad_zip(tmp_path, monkeypatch, bad_payloads, ok):
    payloads = list(bad_payloads) + [_zip_bytes()]
    calls = []

    def fake_download(_url, dest, **_kw):
        dest.write_bytes(payloads[len(calls)])
        calls.append(dest)
        return None

    monkeypatch.setattr(fo, "_http_download", fake_download)
    monkeypatch.setattr(fo.time, "sleep", lambda _s: None)
    zpath, laz = tmp_path / "DMPOK.zip", tmp_path / "DMPOK.laz"
    if ok:
        fo._download_and_extract("u", zpath, laz, "DMPOK UJAN08", None)
        assert laz.stat().st_size == 5000
        assert len(calls) == len(bad_payloads) + 1
    else:
        with pytest.raises(fo.FetchError):
            fo._download_and_extract("u", zpath, laz, "DMPOK UJAN08", None)
        assert len(calls) == fo.DOWNLOAD_ATTEMPTS
        assert not laz.exists() and not zpath.exists()


def test_http_download_rejects_truncated_body(tmp_path, monkeypatch):
    class Resp(io.BytesIO):
        status = 200
        headers = {"Content-Length": "5000", "Last-Modified": "x"}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(fo.urllib.request, "urlopen", lambda *a, **k: Resp(b"z" * 3000))
    dest = tmp_path / "a.zip"
    with pytest.raises(fo.FetchError, match="Neúplné"):
        fo._http_download("https://example.invalid/a.zip", dest)
    assert not dest.exists()
    assert not (tmp_path / "a.zip.part").exists()


class _Resp(io.BytesIO):
    def __init__(self, body: bytes, headers: dict, status: int = 200):
        super().__init__(body)
        self.headers = headers
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_slow_download_aborts_without_retry(tmp_path, monkeypatch):
    """OpenZU 2026-12-03 (~25 kB/s): odhad zbytku nad strop = „slow“ hned, bez dalších pokusů."""
    clock = iter(range(0, 10_000, 30))  # každé volání monotonic posune čas o 30 s
    monkeypatch.setattr(fo.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(fo.time, "sleep", lambda _s: pytest.fail("pomalé stahování se nemá opakovat"))
    monkeypatch.setattr(fo, "_READ_CHUNK", 1000)
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        return _Resp(b"z" * 50_000, {"Content-Length": "300000000", "Last-Modified": "x"})

    monkeypatch.setattr(fo.urllib.request, "urlopen", fake_urlopen)
    zpath, laz = tmp_path / "DMPOK.zip", tmp_path / "DMPOK.laz"
    with pytest.raises(fo.FetchError, match="pomalu") as exc:
        fo._download_and_extract("https://example.invalid/a.zip", zpath, laz, "DMPOK X", None, max_projected_s=15 * 60)
    assert exc.value.transfer_kind == "slow"
    assert len(calls) == 1
    assert not list(tmp_path.iterdir())


def test_truncated_download_resumes_with_range(tmp_path, monkeypatch):
    """Utnuté stažení pokračuje od staženého místa (Range + If-Range), ZIP se pak rozbalí celý."""
    body = _zip_bytes()
    cut = len(body) // 3
    seen = []

    def fake_urlopen(req, timeout=None):
        rng = req.get_header("Range")
        seen.append((rng, req.get_header("If-range")))
        if rng is None:
            return _Resp(body[:cut], {"Content-Length": str(len(body)), "Last-Modified": "LM"})
        start = int(rng.split("=")[1].rstrip("-"))
        return _Resp(
            body[start:],
            {"Content-Length": str(len(body) - start), "Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}"},
            status=206,
        )

    monkeypatch.setattr(fo.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(fo.time, "sleep", lambda _s: None)
    zpath, laz = tmp_path / "DMP1G.zip", tmp_path / "DMP1G.laz"
    remote = fo._download_and_extract("https://example.invalid/b.zip", zpath, laz, "DMP1G X", None)
    assert laz.stat().st_size == 5000
    assert seen == [(None, None), (f"bytes={cut}-", "LM")]
    assert remote == {"last_modified": "LM", "size": len(body)}
    assert not (tmp_path / "DMP1G.zip.part").exists()


def test_failed_refresh_keeps_cached_sheet(tmp_path, monkeypatch):
    """Novější verzi listu nejde stáhnout → starý LAZ v cache zůstane a použije se (DMR 5G nemá zálohu)."""
    monkeypatch.setattr(fo, "lidar_sheet_dir", lambda _m: tmp_path)
    monkeypatch.setattr(fo, "_sheet_laz_current", lambda *a, **k: False)
    monkeypatch.setattr(fo, "laz_looks_truncated", lambda _p: False)
    laz = tmp_path / "DMR5G.laz"
    laz.write_bytes(b"old" * 1000)

    def failing(*_a, **_k):
        raise fo._transfer_error("incomplete", "Neúplné stažení")

    monkeypatch.setattr(fo, "_http_download", failing)
    monkeypatch.setattr(fo.time, "sleep", lambda _s: None)
    lines = []
    assert fo._cached_laz_locked("X", "DMR5G", "u", lines.append) == laz
    assert laz.read_bytes() == b"old" * 1000
    assert any("používám list z cache" in line for line in lines)


def test_dmpok_failure_sends_next_sheets_to_dmp1g(tmp_path, monkeypatch):
    """Po utnutém DMP OK další list téhož procesu DMP OK nezkouší a bere DMP 1G z cache."""
    monkeypatch.setattr(fo, "_dmpok_failed", {})
    monkeypatch.setattr(fo, "lidar_sheet_dir", lambda m: tmp_path / m)
    monkeypatch.setattr(fo, "_sheet_laz_current", lambda *a, **k: False)
    monkeypatch.setattr(fo, "is_fresh", lambda *a, **k: True)
    tried = []

    def fake_cached_laz(mapnom, kind, url, log, **kw):
        tried.append((mapnom, kind))
        raise fo._transfer_error("incomplete", "Neúplné stažení")

    monkeypatch.setattr(fo, "_cached_laz", fake_cached_laz)
    for m in ("A1", "A2", "A3"):
        (tmp_path / m).mkdir()
        assert fo._cached_dmp_laz_locked(m, None).name == "DMP1G.laz"
    assert tried == [("A1", "DMPOK")]
