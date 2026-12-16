"""Allure 测试结果渲染：把 allure-pytest 标准结果渲染为静态 HTML 报告

背景：本机无 Java 运行时（tools/jre17.zip 为 Windows 版，无法在 Linux 执行），
官方 allure CLI 不可用，因此内置轻量渲染器：直接读取 allure-results 下的
JSON 结果文件，生成可离线打开的 HTML 报告。

产出目录约定：reports/allure-report/<任务名>/<时间戳>/index.html
"""
from __future__ import annotations

import glob
import html
import json
import os

# 各状态对应的展示色（克制配色，仅用于状态区分）
_STATUS_COLOR = {
    "passed": "#00b42a",
    "failed": "#f53f3f",
    "broken": "#f53f3f",
    "skipped": "#ff7d00",
    "unknown": "#8f959e",
}

_PAGE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
:root{{--bg:#f7f8fa;--card:#fff;--line:#e6e8eb;--text:#1f2329;--sub:#646a73}}
*{{box-sizing:border-box}}
body{{margin:0;padding:32px;background:var(--bg);color:var(--text);
font-family:-apple-system,"PingFang SC","Microsoft YaHei",Segoe UI,sans-serif}}
.wrap{{max-width:1120px;margin:0 auto}}
h1{{font-size:22px;font-weight:600;margin:0 0 4px}}
.sub{{color:var(--sub);font-size:13px;margin-bottom:20px}}
.cards{{display:flex;gap:12px;margin-bottom:20px}}
.card{{flex:1;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:16px 18px}}
.card .n{{font-size:26px;font-weight:600;line-height:1.2}}
.card .l{{color:var(--sub);font-size:12px;margin-top:2px}}
table{{width:100%;border-collapse:collapse;background:var(--card);
border:1px solid var(--line);border-radius:8px;overflow:hidden}}
th,td{{text-align:left;padding:10px 14px;font-size:13px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{background:#fafbfc;color:var(--sub);font-weight:500}}
tr:last-child td{{border-bottom:none}}
.st{{font-size:12px;font-weight:600}}
.steps{{color:var(--sub);font-size:12px;line-height:1.8}}
.step .sname{{margin-right:8px}}
.empty{{padding:28px;text-align:center;color:var(--sub);font-size:13px}}
</style></head><body><div class="wrap">
<h1>{title}</h1>
<div class="sub">生成时间 {generated_at} · 用例 {total} 条</div>
<div class="cards">
<div class="card"><div class="n" style="color:{c_passed}">{passed}</div><div class="l">通过 passed</div></div>
<div class="card"><div class="n" style="color:{c_failed}">{failed}</div><div class="l">失败 failed</div></div>
<div class="card"><div class="n" style="color:{c_broken}">{broken}</div><div class="l">异常 broken</div></div>
<div class="card"><div class="n" style="color:{c_skipped}">{skipped}</div><div class="l">跳过 skipped</div></div>
</div>
{body}
</div></body></html>"""


def load_cases(results_dir: str) -> list:
    """读取 allure 结果文件，按开始时间排序返回用例列表"""
    cases = []
    for path in glob.glob(os.path.join(results_dir, "*-result.json")):
        try:
            with open(path, encoding="utf-8") as fh:
                cases.append(json.load(fh))
        except (OSError, ValueError):
            continue
    cases.sort(key=lambda c: c.get("start", 0))
    return cases


def _render_rows(cases: list) -> str:
    """把用例列表渲染成表格行"""
    rows = []
    for case in cases:
        status = case.get("status", "unknown")
        color = _STATUS_COLOR.get(status, _STATUS_COLOR["unknown"])
        steps = "".join(
            "<div class='step'><span class='sname'>{}</span>"
            "<span class='st' style='color:{}'>{}</span></div>".format(
                html.escape(str(step.get("name", ""))),
                _STATUS_COLOR.get(step.get("status", "unknown"), _STATUS_COLOR["unknown"]),
                html.escape(str(step.get("status", ""))))
            for step in case.get("steps", []))
        duration = (case.get("stop", 0) - case.get("start", 0)) / 1000.0
        rows.append(
            "<tr><td>{}</td><td class='st' style='color:{}'>{}</td>"
            "<td>{:.3f}s</td><td class='steps'>{}</td></tr>".format(
                html.escape(str(case.get("name", ""))), color, html.escape(status),
                duration, steps or "-"))
    return "".join(rows)


def render_allure_report(results_dir: str, output_dir: str, title: str = "测试报告") -> str:
    """渲染 allure 结果为静态 HTML，返回 index.html 路径。

    :param results_dir: allure 标准结果目录（--alluredir 产出）
    :param output_dir: HTML 输出目录
    :param title: 报告标题
    """
    import time

    cases = load_cases(results_dir)
    counts = {"passed": 0, "failed": 0, "broken": 0, "skipped": 0}
    for case in cases:
        status = case.get("status", "unknown")
        if status in counts:
            counts[status] += 1
    rows = _render_rows(cases)
    body = ("<table><thead><tr><th style='width:38%'>用例</th><th style='width:9%'>状态</th>"
            "<th style='width:9%'>耗时</th><th>步骤</th></tr></thead>"
            "<tbody>{}</tbody></table>".format(rows)) if rows else \
           "<div class='card empty'>本次未采集到用例结果</div>"
    page = _PAGE_TEMPLATE.format(
        title=html.escape(title),
        generated_at=time.strftime("%Y-%m-%d %H:%M:%S"),
        total=len(cases),
        passed=counts["passed"], failed=counts["failed"],
        broken=counts["broken"], skipped=counts["skipped"],
        c_passed=_STATUS_COLOR["passed"], c_failed=_STATUS_COLOR["failed"],
        c_broken=_STATUS_COLOR["broken"], c_skipped=_STATUS_COLOR["skipped"],
        body=body)
    os.makedirs(output_dir, exist_ok=True)
    index_path = os.path.join(output_dir, "index.html")
    with open(index_path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return index_path
