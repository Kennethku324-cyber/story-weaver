"""22 人課堂並發壓力測試：ContextVar 隔離 + 範本獨立複製 + 6 路並行自動排隊 + LRU 記憶體控管。"""

import contextvars
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from modules import utils
from modules.utils.namespace import GenerativeAgentsKey, GenerativeAgentsMap
from story_weaver.gameui import game_server
from story_weaver.gameui.models import UIStatus
from story_weaver.gameui.round_runner import RoundRunner
from story_weaver.gm import GMDirector
from story_weaver.gm.models import GMOption, GMRoundAnalysis
from test_gameui import FakeMaze, FakeSimServer


class _FastFakeLLM:
    def is_available(self):
        return True

    def completion(self, prompt, retry=10, failsafe=None, caller="", **kwargs):
        time.sleep(0.02)
        return GMRoundAnalysis(
            summary="本回合角色順利互動。",
            branch_point="下一步點決定？",
            options=[
                GMOption(id="A", title="正面揭穿", predicted="拆穿騙局"),
                GMOption(id="B", title="報警處理", predicted="警方介入"),
            ],
        )


def test_contextvar_isolates_game_and_timer_across_threads_and_child_pools():
    """兩條並發推演線程同佢哋嘅子線程池互唔干擾各自嘅 GAME 同 TIMER。"""
    barrier = threading.Barrier(2)
    observed = {}

    def run_sim(sim_id: str, start_time: str):
        ctx_store = {}
        with GenerativeAgentsMap.use_context(ctx_store):
            utils.set_timer(start=start_time)
            GenerativeAgentsMap.set(GenerativeAgentsKey.GAME, f"game-{sim_id}")
            barrier.wait()
            # Advance only sim-A's timer
            if sim_id == "A":
                utils.get_timer().forward(30)
            barrier.wait()

            def child_worker():
                return (
                    GenerativeAgentsMap.get(GenerativeAgentsKey.GAME),
                    utils.get_timer().get_date("%Y%m%d-%H:%M"),
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [
                    pool.submit(contextvars.copy_context().run, child_worker)
                    for _ in range(2)
                ]
                observed[sim_id] = [f.result() for f in futs]

    with ThreadPoolExecutor(max_workers=2) as outer:
        f1 = outer.submit(run_sim, "A", "20240213-09:00")
        f2 = outer.submit(run_sim, "B", "20240213-15:00")
        f1.result()
        f2.result()

    assert observed["A"] == [("game-A", "20240213-09:30"), ("game-A", "20240213-09:30")]
    assert observed["B"] == [("game-B", "20240213-15:00"), ("game-B", "20240213-15:00")]


def test_clone_template_creates_independent_copy_and_resumes(tmp_path, monkeypatch):
    cp_root = str(tmp_path / "checkpoints")
    monkeypatch.setenv("STORY_WEAVER_CHECKPOINTS", cp_root)
    monkeypatch.setenv("CLASSROOM_MODE", "1")
    game_server.reset_runners()
    app = game_server.create_app(seed_builtins=True)
    app.testing = True
    client = app.test_client()

    # First clone creates a new personal story copy
    r1 = client.post("/api/story/clone", json={"template": "提防詐騙", "player_name": "小明"})
    assert r1.status_code == 201
    b1 = r1.get_json()
    assert b1["ok"] is True
    assert b1["name"] == "提防詐騙-小明"
    assert b1["resumed"] is False

    # Game page for cloned story renders 200 OK
    g1 = client.get(b1["redirect"])
    assert g1.status_code == 200

    # Same student entering name again resumes cleanly (200)
    r2 = client.post("/api/story/clone", json={"template": "提防詐騙", "player_name": "小明"})
    assert r2.status_code == 200
    assert r2.get_json()["resumed"] is True

    # Invalid inputs rejected
    assert client.post("/api/story/clone", json={"template": "提防詐騙", "player_name": ""}).status_code == 400
    assert client.post("/api/story/clone", json={"template": "提防詐騙", "player_name": "../x"}).status_code == 400
    assert client.post("/api/story/clone", json={"template": "唔存在", "player_name": "小明"}).status_code == 404

    game_server.reset_runners()


def test_22_students_simultaneous_play_with_6_way_queue_and_lru_cap(tmp_path, monkeypatch):
    """完整模擬 22 位同學同一毫秒撳「開始推演」：
    - 全部 22 人各自克隆獨立故事、各自拎到控制權（0 人唯讀）
    - 全部 22 人 start_round 返回 200（0 人 409 報錯）
    - 並行上限嚴格 <= 6，且實際並行數 >= 2（真並發）
    - 全部 22 人順利完成第 1 回合進入 WAITING_DECISION
    - 活躍 SimulateServer 緩存不超過 LRU 上限 6（保護 2GB RAM）
    """
    cp_root = str(tmp_path / "checkpoints")
    monkeypatch.setenv("STORY_WEAVER_CHECKPOINTS", cp_root)
    monkeypatch.setenv("CLASSROOM_MODE", "1")
    game_server.reset_runners()
    game_server._rate_store.clear()
    RoundRunner.configure_concurrency(max_concurrent=6, max_cached=6)

    concurrency_lock = threading.Lock()
    current_active = 0
    peak_active = 0

    class _TrackedSimServer(FakeSimServer):
        def __init__(self, folder):
            super().__init__(folder)
            self._ctx_map = {}

        def context(self):
            return GenerativeAgentsMap.use_context(self._ctx_map)

        def simulate(self, steps, stride):
            nonlocal current_active, peak_active
            with concurrency_lock:
                current_active += 1
                peak_active = max(peak_active, current_active)
            try:
                time.sleep(0.08)
                super().simulate(steps, stride)
            finally:
                with concurrency_lock:
                    current_active -= 1

    def factory(session, folder):
        gm = GMDirector(
            sim_name=session,
            checkpoints_folder=folder,
            llm_config={},
            agent_names=["阿珍", "阿強", "小美", "阿明"],
            llm=_FastFakeLLM(),
        )
        return RoundRunner(
            session,
            folder,
            gm=gm,
            maze=FakeMaze(),
            server_factory=lambda _r: _TrackedSimServer(folder),
        )

    game_server.set_runner_factory(factory)
    try:
        app = game_server.create_app(seed_builtins=True)
        app.testing = True

        # 1) 22 students clone their own personal copy from "提防詐騙"
        student_stories = []
        setup_client = app.test_client()
        for i in range(1, 23):
            resp = setup_client.post(
                "/api/story/clone",
                json={"template": "提防詐騙", "player_name": f"同學{i:02d}"},
            )
            assert resp.status_code == 201
            student_stories.append((f"student-{i:02d}", resp.get_json()["name"]))

        # 2) All 22 students simultaneously claim heartbeat & click start_round
        barrier = threading.Barrier(22)
        results = []
        res_lock = threading.Lock()

        def student_go(cid: str, sname: str):
            c = app.test_client()
            hb = c.post("/api/heartbeat", json={"name": sname, "client_id": cid}).get_json()
            barrier.wait()
            r = c.post("/api/round/start", json={"name": sname, "client_id": cid})
            with res_lock:
                results.append((sname, hb, r.status_code, r.get_json()))

        with ThreadPoolExecutor(max_workers=22) as pool:
            futs = [pool.submit(student_go, cid, sname) for cid, sname in student_stories]
            for f in futs:
                f.result()

        # Verify zero readonly conflicts and zero 409 rejections!
        assert all(hb["is_owner"] is True and hb["readonly"] is False for _, hb, _, _ in results)
        assert all(code == 200 and body["accepted"] is True for _, _, code, body in results)

        # 3) Wait for all 22 students to complete round 1
        deadline = time.time() + 15
        while time.time() < deadline:
            done = sum(
                1
                for _, sname in student_stories
                if game_server.get_runner(sname).status() == UIStatus.WAITING_DECISION
            )
            if done == 22:
                break
            time.sleep(0.05)

        statuses = {sname: game_server.get_runner(sname).status() for _, sname in student_stories}
        assert all(st == UIStatus.WAITING_DECISION for st in statuses.values()), statuses
        assert 2 <= peak_active <= 6, f"expected 2..6 concurrent sims, got {peak_active}"

        # 4) Verify LRU cache evicted idle servers so <= 6 remain in memory
        live_servers = sum(
            1 for _, sname in student_stories if game_server.get_runner(sname)._server is not None
        )
        assert live_servers <= 6, f"expected <= 6 cached servers in RAM, got {live_servers}"
    finally:
        game_server.set_runner_factory(None)
        game_server.reset_runners()
        RoundRunner.configure_concurrency(max_concurrent=6, max_cached=6)
