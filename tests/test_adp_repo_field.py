"""ADP「所属仓库」提取单测"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.services.adp_ops import _extract_repo_from_html


def _write(tmp_path, content):
    p = os.path.join(str(tmp_path), "report.html")
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    return p


def test_standard_repo_tag(tmp_path):
    """标准写法：<strong>所属仓库：</strong>值<br>"""
    html = ('<div class="root-box"><strong>断点模块：</strong>'
            'com.patac.hmi.settings-WLANLocalDataSource（pid 4417）<br>'
            '<strong>所属仓库：</strong>PATACSettings<br>'
            '<strong>根因模块：</strong>xxx<br></div>')
    assert _extract_repo_from_html(_write(tmp_path, html)) == "PATACSettings"


def test_repo_tag_with_needs_review(tmp_path):
    """带说明的写法：<strong>所属仓库（需复核）：</strong>值<br>"""
    html = ('<strong>所属仓库（需复核）：</strong>'
            'PATACSettings / SGMOnlineMusicService（多候选，不能收敛）<br>')
    assert _extract_repo_from_html(_write(tmp_path, html)) == \
        "PATACSettings / SGMOnlineMusicService（多候选，不能收敛）"


def test_plain_text_repo(tmp_path):
    """纯文本降级匹配"""
    html = "现象级归因\n所属仓库：PATACGallery\n根因模块：xxx"
    assert _extract_repo_from_html(_write(tmp_path, html)) == "PATACGallery"


def test_repo_not_in_report(tmp_path):
    """报告里没有该字段时返回空"""
    html = '<div class="root-box"><strong>断点模块：</strong>xxx<br></div>'
    assert _extract_repo_from_html(_write(tmp_path, html)) == ""


def test_missing_file_returns_empty():
    """文件不存在时返回空，不抛异常"""
    assert _extract_repo_from_html("") == ""
    assert _extract_repo_from_html("不存在的路径.html") == ""