"""`auto` 解析后端：优先选能连通的那个（本地 → Surya → Unlimited-OCR）。"""
from backend.pdf_parser import options


def _stub(monkeypatch, *, local, surya=(False, ""), client=(False, ""),
          ocr=(False, ""), online=(False, "")):
    monkeypatch.setattr(options, "local_parse_status",
                        lambda: {"ready": local, "message": "本地依赖未就绪"})
    monkeypatch.setattr(options, "surya_check", lambda *a, **k: surya)
    monkeypatch.setattr(options, "surya_client_ready", lambda *a, **k: client)
    monkeypatch.setattr(options, "unlimited_ocr_check", lambda *a, **k: ocr)
    monkeypatch.setattr(options, "unlimited_ocr_online_available", lambda *a, **k: online)


def test_auto_prefers_local(monkeypatch):
    _stub(monkeypatch, local=True, surya=(True, ""), client=(True, ""))
    chosen, warnings = options.resolve_auto(options.load_options()[0])
    assert chosen == "pymupdf"
    assert warnings == []


def test_auto_falls_back_to_surya(monkeypatch):
    _stub(monkeypatch, local=False, surya=(True, ""), client=(True, ""))
    chosen, warnings = options.resolve_auto(options.load_options()[0])
    assert chosen == "surya"
    assert any("Surya" in w for w in warnings)


def test_auto_falls_back_to_unlimited_ocr(monkeypatch):
    _stub(monkeypatch, local=False, surya=(True, ""), client=(False, ""),
          ocr=(True, ""))
    chosen, warnings = options.resolve_auto(options.load_options()[0])
    assert chosen == "unlimited_ocr"
    assert any("Unlimited-OCR" in w for w in warnings)


def test_auto_respects_online_route(monkeypatch):
    _stub(monkeypatch, local=False, ocr=(False, ""), online=(True, ""))
    opts, _ = options.load_options()
    opts["unlimited_ocr_route"] = "online"
    chosen, _ = options.resolve_auto(opts)
    assert chosen == "unlimited_ocr"


def test_auto_falls_back_to_local_when_nothing_ready(monkeypatch):
    _stub(monkeypatch, local=False)
    chosen, warnings = options.resolve_auto(options.load_options()[0])
    assert chosen == "pymupdf"
    assert any("仍回落到本地" in w for w in warnings)


def test_status_auto_reports_effective(monkeypatch):
    _stub(monkeypatch, local=False, surya=(True, ""), client=(True, ""))
    st = options.status()
    assert st["backend"] == "auto"
    assert st["effective"] == "surya"
    assert st["auto_effective"] == "surya"
