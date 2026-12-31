"""内置技能安装：config/default_skills/<name>/SKILL.md 目录式布局必须被装进 SKILLS_DIR。

回归事故（2026-12-31）：install_default_skills 只 glob("*.md") 平铺文件，而仓库里的内置
技能全是 <name>/SKILL.md 目录 → 一个都没装进 ~/.lamix/memory/skills/；prompt_builder 的
技能清单只扫 SKILLS_DIR，于是 restart-daemon（重启前必须写 boot task 的硬规则）等内置技能
从来不出现在 agent 的技能清单里。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


def _mk(src: Path, name: str, body: str = "body") -> None:
    d = src / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} 描述\n---\n{body}\n", encoding="utf-8")


def test_dir_layout_installed(tmp_path, monkeypatch):
    from src.skills import manager
    src = tmp_path / "default_skills"
    _mk(src, "restart-daemon")
    dest = tmp_path / "skills"
    monkeypatch.setattr(manager, "SKILLS_DIR", dest)
    manager.install_default_skills(src)
    assert (dest / "restart-daemon.md").is_file()
    assert "name: restart-daemon" in (dest / "restart-daemon.md").read_text(encoding="utf-8")


def test_flat_md_still_installed(tmp_path, monkeypatch):
    from src.skills import manager
    src = tmp_path / "default_skills"
    src.mkdir()
    (src / "flat.md").write_text("---\nname: flat\n---\nx\n", encoding="utf-8")
    dest = tmp_path / "skills"
    monkeypatch.setattr(manager, "SKILLS_DIR", dest)
    manager.install_default_skills(src)
    assert (dest / "flat.md").is_file()


def test_existing_not_overwritten(tmp_path, monkeypatch):
    from src.skills import manager
    src = tmp_path / "default_skills"
    _mk(src, "code-writing", body="base")
    dest = tmp_path / "skills"
    dest.mkdir()
    (dest / "code-writing.md").write_text("user 版本", encoding="utf-8")
    monkeypatch.setattr(manager, "SKILLS_DIR", dest)
    manager.install_default_skills(src)
    assert (dest / "code-writing.md").read_text(encoding="utf-8") == "user 版本"


def test_hidden_dirs_skipped(tmp_path, monkeypatch):
    from src.skills import manager
    src = tmp_path / "default_skills"
    _mk(src, ".hidden")
    dest = tmp_path / "skills"
    monkeypatch.setattr(manager, "SKILLS_DIR", dest)
    manager.install_default_skills(src)
    assert not (dest / ".hidden.md").exists()
