"""內建範本故事（data/story_templates）自動補齊 + 防刪除保護測試。"""

import json
import os
from pathlib import Path

import pytest

from story_weaver.builder import is_builtin_story, seed_builtin_stories
from story_weaver.gameui import game_server
from story_weaver.paths import GEN_ROOT, STORY_TEMPLATES_ROOT

EXPECTED_BUILTINS = [
    "拒絕吸毒",
    "提防詐騙",
    "當四位角色都發現心上人既暗戀對像係自己朋友時會係點呢……",
    "貓貓鬥一番",
]


def test_bundled_story_templates_are_complete():
    for name in EXPECTED_BUILTINS:
        tdir = STORY_TEMPLATES_ROOT / name
        story_path = tdir / "story.json"
        sim_path = tdir / "sim_config.json"
        assert story_path.is_file(), f"missing {story_path}"
        assert sim_path.is_file(), f"missing {sim_path}"

        meta = json.loads(story_path.read_text(encoding="utf-8"))
        sim_cfg = json.loads(sim_path.read_text(encoding="utf-8"))

        assert meta["story_name"] == name
        assert meta["builtin"] is True
        assert len(meta["characters"]) == 4

        for char_name in meta["characters"]:
            agent_cfg = sim_cfg["agents"][char_name]
            rel_cfg = agent_cfg["config_path"]
            # Static asset exists for Fly [[statics]] edge serving
            static_agent_dir = GEN_ROOT / "frontend" / "static" / Path(rel_cfg).parent
            for fname in ("agent.json", "portrait.png", "texture.png"):
                assert (static_agent_dir / fname).is_file(), f"missing static {static_agent_dir / fname}"
                backup_file = tdir / "agent_assets" / char_name.replace(" ", "_") / fname
                assert backup_file.is_file(), f"missing backup {backup_file}"


def test_seed_builtin_stories_preserves_progress(tmp_path):
    cp_root = tmp_path / "checkpoints"
    seeded = seed_builtin_stories(str(cp_root))
    assert sorted(seeded) == sorted(EXPECTED_BUILTINS)

    # Simulate an in-progress save on one built-in story
    progress_file = cp_root / "拒絕吸毒" / "game_ui_state.json"
    progress_file.write_text(json.dumps({"round": 3, "status": "waiting_decision"}), encoding="utf-8")

    # Running seed again must not overwrite existing progress
    seeded_again = seed_builtin_stories(str(cp_root))
    assert seeded_again == []
    assert json.loads(progress_file.read_text(encoding="utf-8"))["round"] == 3


def test_builtin_stories_listed_and_protected_from_delete(tmp_path, monkeypatch):
    cp_root = str(tmp_path / "checkpoints")
    monkeypatch.setenv("STORY_WEAVER_CHECKPOINTS", cp_root)
    game_server.reset_runners()
    app = game_server.create_app(seed_builtins=True)
    app.testing = True
    client = app.test_client()

    resp = client.get("/api/stories")
    assert resp.status_code == 200
    stories = resp.get_json()["stories"]
    names = [s["name"] for s in stories]
    assert sorted(names) == sorted(EXPECTED_BUILTINS)
    assert all(s["builtin"] is True for s in stories)

    # Delete must be blocked with 403
    del_resp = client.post("/api/story/delete", json={"name": "拒絕吸毒"})
    assert del_resp.status_code == 403
    assert os.path.isdir(os.path.join(cp_root, "拒絕吸毒"))
    assert is_builtin_story("拒絕吸毒", cp_root) is True

    # Reset (重玩) must still work on built-in stories
    reset_resp = client.post("/api/story/reset", json={"name": "拒絕吸毒"})
    assert reset_resp.status_code == 200
    assert reset_resp.get_json()["ok"] is True

    # Homepage renders
    home_resp = client.get("/")
    assert home_resp.status_code == 200
    assert "範本故事" in home_resp.get_data(as_text=True)

    # Every built-in story renders /game cleanly
    for story_name in EXPECTED_BUILTINS:
        game_resp = client.get(f"/game?name={story_name}")
        assert game_resp.status_code == 200, f"/game failed for {story_name}"

    game_server.reset_runners()


def test_classroom_mode_locks_settings_and_delete(tmp_path, monkeypatch):
    from test_gameui import make_session

    cp_root = str(tmp_path / "checkpoints")
    monkeypatch.setenv("STORY_WEAVER_CHECKPOINTS", cp_root)
    monkeypatch.setenv("CLASSROOM_MODE", "1")
    game_server.reset_runners()
    make_session(tmp_path / "checkpoints", "同學故事")
    app = game_server.create_app(seed_builtins=False)
    app.testing = True
    client = app.test_client()

    # Home hides /settings link
    home_html = client.get("/").get_data(as_text=True)
    assert "/settings" not in home_html
    assert "CLASSROOM_MODE = true" in home_html

    # /settings and /api/settings/llm* return 403
    assert client.get("/settings").status_code == 403
    assert client.get("/api/settings/llm").status_code == 403
    assert client.post("/api/settings/llm", json={}).status_code == 403
    assert client.post("/api/settings/llm/test", json={}).status_code == 403

    # Story delete is blocked even for non-builtin stories in classroom mode
    del_resp = client.post("/api/story/delete", json={"name": "同學故事"})
    assert del_resp.status_code == 403
    assert os.path.isdir(os.path.join(cp_root, "同學故事"))

    game_server.reset_runners()
