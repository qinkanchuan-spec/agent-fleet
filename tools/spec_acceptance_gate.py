#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SPEC 强制验收门禁（2026-12-19）。

命令：
  python tools/spec_acceptance_gate.py validate
  python tools/spec_acceptance_gate.py check-spec --spec changes/<id>/SPEC.md --evidence-dir changes/<id>/evidence
  python tools/spec_acceptance_gate.py selftest

设计原则：
- fail-closed：配置、模板、SPEC 章节或证据缺失即失败；
- 快门只验证框架完整性；发版前必须对具体 SPEC 执行 check-spec；
- 不读取客户数据库，不启动服务，不替代 Tester/Auditor。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

CORE_EVIDENCE = ("performance", "security", "migration", "browser_smoke", "tester_report", "auditor_report")
REQUIRED_SECTIONS = (
    "强制验收门槛",
    "性能预算与数据规模",
    "安全基线",
    "迁移与兼容性",
    "真实浏览器 Smoke 与坏样本自证",
    "独立 Tester/Auditor 证据",
    "发布硬出口",
)
PLACEHOLDER_RE = re.compile(r"<\s*(?:填写|TODO|TBD|待定)[^>]*>|\bTODO\b|\bTBD\b|待补充|待填写", re.I)


def fail(message: str) -> int:
    print(f"[FAIL] {message}")
    return 1


def load_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"无法读取 JSON {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"JSON 顶层必须是对象: {path}")
    return data


def validate_config(config: dict) -> list[str]:
    errors: list[str] = []
    if config.get("schema_version") != "1.0":
        errors.append("schema_version 必须为 1.0")
    if config.get("enforced") is not True:
        errors.append("enforced 必须为 true")
    required = config.get("required_evidence")
    if not isinstance(required, list) or not set(CORE_EVIDENCE).issubset(required):
        errors.append("required_evidence 必须包含六类核心证据")
    release = config.get("release_requires")
    if not isinstance(release, list) or not {"performance", "security", "migration"}.issubset(release):
        errors.append("release_requires 必须包含 performance/security/migration")
    perf = config.get("performance")
    if not isinstance(perf, dict):
        errors.append("performance 必须是对象")
    else:
        for key in ("min_inventory_rows", "min_outbound_rows", "max_initial_rows", "max_dom_nodes",
                    "max_html_bytes", "max_api_p95_ms", "max_combined_query_p95_ms"):
            value = perf.get(key)
            if not isinstance(value, (int, float)) or value <= 0:
                errors.append(f"performance.{key} 必须是正数")
    sections = config.get("required_spec_sections")
    if not isinstance(sections, list) or not set(REQUIRED_SECTIONS).issubset(sections):
        errors.append("required_spec_sections 缺少强制验收章节")
    return errors


def section_text(spec: str, heading: str) -> str:
    lines = spec.splitlines()
    start = None
    level = None
    for i, line in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if m and heading in m.group(2):
            start = i + 1
            level = len(m.group(1))
            break
    if start is None:
        return ""
    out = []
    for line in lines[start:]:
        m = re.match(r"^(#{1,6})\s+", line)
        if m and len(m.group(1)) <= level:
            break
        out.append(line)
    return "\n".join(out).strip()


def validate_spec_text(spec: str, config: dict) -> list[str]:
    errors = []
    for heading in config.get("required_spec_sections", REQUIRED_SECTIONS):
        block = section_text(spec, heading)
        if not block:
            errors.append(f"SPEC 缺少章节或章节为空: {heading}")
            continue
        if PLACEHOLDER_RE.search(block):
            errors.append(f"SPEC 章节仍含占位符: {heading}")
    return errors


def validate_evidence(evidence_dir: Path, config: dict) -> list[str]:
    errors = []
    summary_path = evidence_dir / "summary.json"
    if not summary_path.is_file():
        return [f"缺少证据摘要: {summary_path}"]
    try:
        summary = load_json(summary_path)
    except ValueError as exc:
        return [str(exc)]
    for key in config.get("required_evidence", CORE_EVIDENCE):
        if str(summary.get(key, "")).upper() != "PASS":
            errors.append(f"证据状态不是 PASS: {key}={summary.get(key)!r}")
        artifacts = summary.get(f"{key}_artifacts")
        if not isinstance(artifacts, list) or not artifacts:
            errors.append(f"证据未声明产物: {key}_artifacts")
            continue
        for rel in artifacts:
            if not isinstance(rel, str) or not rel.strip():
                errors.append(f"证据产物路径非法: {key}")
                continue
            p = (evidence_dir / rel).resolve()
            try:
                p.relative_to(evidence_dir.resolve())
            except ValueError:
                errors.append(f"证据产物越界: {key}:{rel}")
                continue
            if not p.is_file() or p.stat().st_size == 0:
                errors.append(f"证据产物缺失或为空: {key}:{rel}")
    return errors


def command_validate(root: Path, config_path: Path) -> int:
    try:
        config = load_json(config_path)
    except ValueError as exc:
        return fail(str(exc))
    errors = validate_config(config)
    template = root / config.get("spec_template", "templates/changes/SPEC.md")
    if not template.is_file():
        errors.append(f"SPEC 模板不存在: {template}")
    else:
        text = template.read_text(encoding="utf-8-sig", errors="replace")
        for heading in REQUIRED_SECTIONS:
            if heading not in text:
                errors.append(f"SPEC 模板缺少章节: {heading}")
    if errors:
        for error in errors:
            print(f"[FAIL] {error}")
        return 1
    print(f"[PASS] SPEC 强制验收框架完整: {config_path}")
    return 0


def command_check_spec(root: Path, config_path: Path, spec_path: Path, evidence_dir: Path) -> int:
    try:
        config = load_json(config_path)
    except ValueError as exc:
        return fail(str(exc))
    errors = validate_config(config)
    if not spec_path.is_file():
        errors.append(f"SPEC 不存在: {spec_path}")
    else:
        text = spec_path.read_text(encoding="utf-8-sig", errors="replace")
        errors.extend(validate_spec_text(text, config))
    errors.extend(validate_evidence(evidence_dir, config))
    if errors:
        for error in errors:
            print(f"[FAIL] {error}")
        return 1
    print(f"[PASS] SPEC 验收条款与证据齐全: {spec_path}")
    return 0


def command_check_release(root: Path, config_path: Path) -> int:
    """发版硬出口：必须显式提供 SPEC 与证据目录。"""
    spec = os.environ.get("SPEC_ACCEPTANCE_SPEC", "").strip()
    evidence = os.environ.get("SPEC_ACCEPTANCE_EVIDENCE", "").strip()
    if not spec or not evidence:
        return fail("发版前必须设置 SPEC_ACCEPTANCE_SPEC 和 SPEC_ACCEPTANCE_EVIDENCE")
    spec_path = Path(spec)
    if not spec_path.is_absolute():
        spec_path = root / spec_path
    evidence_dir = Path(evidence)
    if not evidence_dir.is_absolute():
        evidence_dir = root / evidence_dir
    return command_check_spec(root, config_path, spec_path, evidence_dir)


def command_selftest() -> int:
    checks: list[tuple[str, bool]] = []
    with tempfile.TemporaryDirectory(prefix="spec_acceptance_") as td:
        root = Path(td)
        template = root / "templates" / "changes" / "SPEC.md"
        template.parent.mkdir(parents=True)
        template.write_text("\n".join(f"## {x}\n已填写" for x in REQUIRED_SECTIONS), encoding="utf-8")
        good_config = {
            "schema_version": "1.0", "enforced": True,
            "required_evidence": list(CORE_EVIDENCE),
            "release_requires": ["performance", "security", "migration"],
            "required_spec_sections": list(REQUIRED_SECTIONS),
            "performance": {"min_inventory_rows": 5000, "min_outbound_rows": 20000,
                            "max_initial_rows": 120, "max_dom_nodes": 30000,
                            "max_html_bytes": 1572864, "max_api_p95_ms": 500,
                            "max_combined_query_p95_ms": 300},
        }
        checks.append(("good-config", not validate_config(good_config)))
        bad_config = dict(good_config)
        bad_config["release_requires"] = []
        checks.append(("bad-config-blocked", bool(validate_config(bad_config))))
        good_spec = "\n".join(f"## {x}\n已完成并附证据" for x in REQUIRED_SECTIONS)
        checks.append(("good-spec", not validate_spec_text(good_spec, good_config)))
        bad_spec = good_spec.replace("## 安全基线\n已完成并附证据", "## 安全基线\n<填写安全基线>")
        checks.append(("placeholder-spec-blocked", bool(validate_spec_text(bad_spec, good_config))))
        evidence = root / "evidence"
        evidence.mkdir()
        summary = {key: "PASS" for key in CORE_EVIDENCE}
        for key in CORE_EVIDENCE:
            artifact = f"{key}.txt"
            (evidence / artifact).write_text("PASS\n", encoding="utf-8")
            summary[f"{key}_artifacts"] = [artifact]
        (evidence / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        checks.append(("good-evidence", not validate_evidence(evidence, good_config)))
        summary["security"] = "FAIL"
        (evidence / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
        checks.append(("failed-evidence-blocked", bool(validate_evidence(evidence, good_config))))
    bad = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"[{'PASS' if ok else 'FAIL'}] selftest:{name}")
    print(f"SPEC_ACCEPTANCE_SELFTEST {len(checks) - len(bad)}/{len(checks)}")
    return 1 if bad else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SPEC 强制验收门禁")
    sub = parser.add_subparsers(dest="command", required=True)
    p_validate = sub.add_parser("validate")
    p_validate.add_argument("--root", default=".")
    p_validate.add_argument("--config", default="spec_acceptance.json")
    p_check = sub.add_parser("check-spec")
    p_check.add_argument("--root", default=".")
    p_check.add_argument("--config", default="spec_acceptance.json")
    p_check.add_argument("--spec", required=True)
    p_check.add_argument("--evidence-dir", required=True)
    p_release = sub.add_parser("check-release")
    p_release.add_argument("--root", default=".")
    p_release.add_argument("--config", default="spec_acceptance.json")
    sub.add_parser("selftest")
    args = parser.parse_args(argv)
    if args.command == "selftest":
        return command_selftest()
    root = Path(args.root).resolve()
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = root / config_path
    if args.command == "validate":
        return command_validate(root, config_path)
    if args.command == "check-release":
        return command_check_release(root, config_path)
    spec_path = Path(args.spec)
    if not spec_path.is_absolute():
        spec_path = root / spec_path
    evidence_dir = Path(args.evidence_dir)
    if not evidence_dir.is_absolute():
        evidence_dir = root / evidence_dir
    return command_check_spec(root, config_path, spec_path, evidence_dir)


if __name__ == "__main__":
    sys.exit(main())
