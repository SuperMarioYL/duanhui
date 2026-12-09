"""v0.8.0 regression tests — verified renders, provider JSON, config case, titles.

All run keyless / offline (httpx is mocked) so CI stays green.

* **fix-empty-or-nonimage-render-counted** — a 200 with an empty/non-image body
  (or any pluggable backend that returns a RenderedImage without writing the
  file) used to be counted and reported as a rendered illustration.
* **fix-nonjson-provider-response-traceback** — a 200 with a non-JSON body
  raised ``json.JSONDecodeError`` (a ValueError, not a RuntimeError) and escaped
  the CLI's clean-error guards as a raw traceback.
* **fix-backend-name-case-env-key** — a mixed-case backend name in config lost
  its environment API key and silently degraded to the keyless mock.
* **fix-annotated-md-duplicate-title** — ``annotated.md`` printed the article
  title twice when the article opens with a Markdown H1.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import duanhui.cli as cli_mod
from duanhui.backends.image import (
    ImageBackend,
    KlingBackend,
    MockImageBackend,
    RenderedImage,
    TongyiWanxiangBackend,
    _HttpImageBackend,
)
from duanhui.backends.llm import DeepSeekBackend, MockLLMBackend
from duanhui.cli import _derive_title, app
from duanhui.config import Config
from duanhui.cover import build_cover_styled_spot, plan_cover, render_cover
from duanhui.export import ExportBundle, export_bundle
from duanhui.placement import plan_article
from duanhui.segment import Segment, segment_article
from duanhui.style import StyledSpot, build_styled_spots, load_style_pack

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE = REPO_ROOT / "examples" / "sample_article.md"
runner = CliRunner()


def _spot() -> StyledSpot:
    return StyledSpot(
        order=0,
        after_segment_idx=0,
        depicts="一个塞满便签的背包",
        prompt="白底怪诞手绘 一个塞满便签的背包",
        seed=73219,
        pack_id="guaidan",
    )


def _segs() -> list[Segment]:
    return segment_article("这是一段引言，介绍主题。")


# --------------------------------------------------------------------------- #
# fix-empty-or-nonimage-render-counted
# --------------------------------------------------------------------------- #


class _PayloadAdapter(_HttpImageBackend):
    """A real-adapter shell whose provider reply is a fixed byte string."""

    name = "payload-adapter"

    def __init__(self, payload: bytes) -> None:
        self._api_key = "sk-test"
        self._timeout = 1.0
        self._payload = payload

    def _request_image(self, spot: StyledSpot) -> bytes:  # type: ignore[override]
        return self._payload


class _NoopBackend(ImageBackend):
    """A pluggable backend that returns a RenderedImage without writing a file."""

    name = "noop"
    requires_key = False

    def render(self, spot: StyledSpot, out_path: Path) -> RenderedImage:
        return RenderedImage(path=out_path, spot=spot)


def test_empty_image_payload_is_not_written_or_counted(tmp_path) -> None:
    # v0.7.0 repro: render wrote the 0-byte body and returned a RenderedImage,
    # so a run that produced no image reported 已渲染 N 张插图.
    target = tmp_path / "illustration_01.png"
    with pytest.raises(RuntimeError, match="payload-adapter"):
        _PayloadAdapter(b"").render(_spot(), target)
    assert not target.exists()


def test_non_image_payload_is_rejected(tmp_path) -> None:
    target = tmp_path / "illustration_01.png"
    with pytest.raises(RuntimeError, match="payload-adapter"):
        _PayloadAdapter(b"<html>502 bad gateway</html>").render(_spot(), target)
    assert not target.exists()


def test_render_batch_rejects_backend_that_wrote_nothing(tmp_path) -> None:
    with pytest.raises(RuntimeError, match="no image"):
        _NoopBackend().render_batch([_spot()], tmp_path / "images")


def test_cover_render_rejects_missing_artifact(tmp_path) -> None:
    segs = segment_article("# 标题\n\n开头段落，介绍主题。\n")
    style = load_style_pack()
    styled = build_cover_styled_spot(plan_cover(segs, article_title="标题"), style)
    with pytest.raises(RuntimeError, match="no image"):
        render_cover(styled, _NoopBackend(), tmp_path / "out")


def test_cli_run_fails_cleanly_when_no_image_is_produced(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("DUANHUI_MOCK", "1")
    monkeypatch.setattr(cli_mod, "make_image_backend", lambda *a, **k: _NoopBackend())
    result = runner.invoke(
        app, ["run", str(SAMPLE), "-n", "1", "-o", str(tmp_path / "out")]
    )
    assert result.exit_code == 1, result.stdout
    assert "渲染失败" in result.stdout
    assert "已渲染" not in result.stdout
    assert "导出完成" not in result.stdout


# --------------------------------------------------------------------------- #
# fix-nonjson-provider-response-traceback
# --------------------------------------------------------------------------- #


class _HtmlClient:
    """A stand-in for ``httpx.Client`` whose 200 response body is HTML."""

    def __enter__(self) -> "_HtmlClient":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<html>502 bad gateway</html>",
            request=httpx.Request("POST", url),
        )

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<html>502 bad gateway</html>",
            request=httpx.Request("GET", url),
        )


class _HtmlPollClient(_HtmlClient):
    """Submit POST succeeds with a task_id; the poll GET returns HTML."""

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(
                {"output": {"task_id": "T1", "task_status": "PENDING"}}
            ).encode("utf-8"),
            request=httpx.Request("POST", url),
        )


class _SuccessClient:
    """POST returns a canned JSON body; GET returns image bytes."""

    def __init__(self, payload: Any, image_bytes: bytes = b"\x89PNG\r\n\x1a\nFAKE"):
        self._payload = payload
        self._image = image_bytes

    def __enter__(self) -> "_SuccessClient":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200,
            content=json.dumps(self._payload).encode("utf-8"),
            request=httpx.Request("POST", url),
        )

    def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return httpx.Response(
            200, content=self._image, request=httpx.Request("GET", url)
        )


def test_llm_non_json_200_raises_runtime_error(monkeypatch) -> None:
    # v0.7.0 repro: JSONDecodeError escaped as a traceback, not RuntimeError.
    monkeypatch.setattr(httpx, "Client", lambda **kw: _HtmlClient())
    with pytest.raises(RuntimeError, match="deepseek.*not valid JSON"):
        DeepSeekBackend(api_key="sk-test").plan(_segs(), max_spots=2)


def test_image_non_json_200_raises_runtime_error(monkeypatch) -> None:
    monkeypatch.setattr(httpx, "Client", lambda **kw: _HtmlClient())
    with pytest.raises(RuntimeError, match="kling.*not valid JSON"):
        KlingBackend(api_key="sk-test")._request_image(_spot())


def test_tongyi_poll_non_json_raises_runtime_error(monkeypatch) -> None:
    monkeypatch.setattr(httpx, "Client", lambda **kw: _HtmlPollClient())
    with pytest.raises(RuntimeError, match="tongyi-wanxiang.*not valid JSON"):
        TongyiWanxiangBackend(api_key="sk-test")._request_image(_spot())


def test_successful_json_response_still_parses(monkeypatch) -> None:
    fake = _SuccessClient({"data": [{"url": "https://cdn.example.com/img.png"}]})
    monkeypatch.setattr(httpx, "Client", lambda **kw: fake)
    assert (
        KlingBackend(api_key="sk-test")._request_image(_spot())
        == b"\x89PNG\r\n\x1a\nFAKE"
    )


# --------------------------------------------------------------------------- #
# fix-backend-name-case-env-key
# --------------------------------------------------------------------------- #


def test_mixed_case_llm_backend_still_finds_env_key(tmp_path, monkeypatch) -> None:
    # v0.7.0 repro: ENV_LLM_KEYS.get("DeepSeek") missed and the run became mock.
    monkeypatch.delenv("DUANHUI_MOCK", raising=False)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("llm_backend: DeepSeek\n", encoding="utf-8")
    cfg = Config.load(path=cfg_path)
    assert cfg.llm_api_key == "sk-test"
    assert cfg.effective_llm_backend() == "deepseek"


def test_mixed_case_image_backend_still_finds_env_key(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DUANHUI_MOCK", raising=False)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-image-test")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("image_backend: Tongyi-Wanxiang\n", encoding="utf-8")
    cfg = Config.load(path=cfg_path)
    assert cfg.image_api_key == "sk-image-test"
    assert cfg.effective_image_backend() == "tongyi-wanxiang"


def test_backend_names_are_canonicalised_on_load(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("DUANHUI_MOCK", raising=False)
    for var in ("DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "llm_backend: DeepSeek\nimage_backend: Tongyi-Wanxiang\n", encoding="utf-8"
    )
    cfg = Config.load(path=cfg_path)
    assert cfg.llm_backend == "deepseek"
    assert cfg.image_backend == "tongyi-wanxiang"
    # no keys: the keyless path still degrades to mock
    assert cfg.uses_mock_llm() and cfg.uses_mock_image()


# --------------------------------------------------------------------------- #
# fix-annotated-md-duplicate-title
# --------------------------------------------------------------------------- #


def _export(tmp_path: Path, text: str, title: str, name: str) -> tuple[list[Segment], ExportBundle]:
    segs = segment_article(text)
    style = load_style_pack()
    plan = plan_article(segs, MockLLMBackend(), article_title=title)
    styled = build_styled_spots(plan, style)
    rendered = MockImageBackend().render_batch(styled, tmp_path / name / "images")
    bundle = export_bundle(
        segs, styled, rendered, style, tmp_path / name, article_title=title
    )
    return segs, bundle


def test_annotated_md_prints_title_once_for_h1_article(tmp_path) -> None:
    text = SAMPLE.read_text(encoding="utf-8")
    title = _derive_title(text, SAMPLE)
    segs, bundle = _export(tmp_path, text, title, "h1")
    assert segs[0].is_heading and segs[0].text == title
    md = bundle.annotated_md_path.read_text(encoding="utf-8")
    assert md.count(title) == 1, md
    assert md.startswith(f"# {title}\n")


def test_annotated_md_keeps_derived_title_for_plain_text(tmp_path) -> None:
    text = "这是开头段落，介绍主题。\n\n比如说，这里有一个具体例子来解释概念。"
    _, bundle = _export(tmp_path, text, "笔记", "plain")
    md = bundle.annotated_md_path.read_text(encoding="utf-8")
    assert md.startswith("# 笔记\n"), md
    assert md.count("笔记") == 1
