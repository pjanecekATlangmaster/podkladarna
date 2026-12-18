"""Neúplná odpověď výškové služby se pozná a stáhne znovu (job 6a83dbe650c9, Francie 2026-12-18)."""

import io

import pytest
from PIL import Image

from app.pipeline import elevation_raster as er


def _tiff() -> bytes:
    buf = io.BytesIO()
    Image.new("F", (64, 64), 123.0).save(buf, format="TIFF")
    return buf.getvalue()


class _Resp:
    def __init__(self, body: bytes, length: int | None = None):
        self._body = io.BytesIO(body)
        self.headers = {"Content-Type": "image/geotiff"}
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def read(self, n):
        return self._body.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize("cut", ["short_body", "truncated_tiff"])
def test_incomplete_tile_is_downloaded_again(monkeypatch, tmp_path, cut):
    full = _tiff()
    bad = _Resp(full[: len(full) // 3], length=len(full)) if cut == "short_body" else _Resp(full[:200] + full[-300:])
    replies = [bad, _Resp(full, length=len(full))]
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: replies.pop(0))
    monkeypatch.setattr("time.sleep", lambda s: None)
    dest = er._download_retry("https://example.invalid/wms", tmp_path / "fr_dtm_3.tif")
    assert not replies and dest.read_bytes() == full
    assert not list(tmp_path.glob("*.part"))


def test_always_incomplete_is_outage(monkeypatch, tmp_path):
    full = _tiff()
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout: _Resp(full[:100], length=len(full)))
    monkeypatch.setattr("time.sleep", lambda s: None)
    with pytest.raises(RuntimeError, match="výšková služba má výpadek"):
        er._download_retry("https://example.invalid/wms", tmp_path / "t.tif", retries=1)
    assert not list(tmp_path.iterdir())


def test_complete_tiff_passes(tmp_path):
    p = tmp_path / "ok.tif"
    p.write_bytes(_tiff())
    assert er._tiff_truncated(p) is None
