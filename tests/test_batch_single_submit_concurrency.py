# -*- coding: utf-8 -*-
from src.api.routes.testing import _resolve_submit_concurrency


def test_single_submit_concurrency_defaults():
    """单个执行默认提交并发：线上 10、PC 20"""
    assert _resolve_submit_concurrency({}, "online") == 10
    assert _resolve_submit_concurrency({}, "pc") == 20


def test_submit_concurrency_prefers_explicit_and_clamps():
    """显式 submit_concurrency 优先于兼容字段，且限制在 1~20"""
    assert _resolve_submit_concurrency({"submit_concurrency": 10, "analysis_concurrency": 5}, "online") == 10
    assert _resolve_submit_concurrency({"analysis_concurrency": 8}, "online") == 8
    assert _resolve_submit_concurrency({"submit_concurrency": 99}, "pc") == 20
    assert _resolve_submit_concurrency({"submit_concurrency": 0}, "online") == 1
    assert _resolve_submit_concurrency({"submit_concurrency": "bad"}, "pc") == 20
