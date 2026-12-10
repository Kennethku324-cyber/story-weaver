"""story_weaver.gameui.round_runner — RoundRunner：回合引擎（spec §2.4，整合版）。

同 spec 嘅差異（drift 決策）：GM 同注入唔係外部系統——直接調
GMDirector（gm-director）同 RecapService（story-recap），冇 contracts.py 雙軌。
pending 決策由 gm_state.json 持有；本類只管狀態機 + 線程 + 全局鎖。

全局單線程推演：GenerativeAgentsMap 係全局單例（modules/game.py），
一個進程同一時間只可以有一個 simulate 線程（class-level lock）。
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import nullcontext
import json
import logging
import os
import re
import threading

from pydantic import BaseModel

from story_weaver.gm import GMDirector, load_gm_config
from story_weaver.gm.director import _build_recent_history
from story_weaver.gm.models import PlayerChoice
from story_weaver.recap import RecapService

from .incremental import FrameBuffer, load_maze
from .models import UIStatus
from .state_store import GameUIStateStore, create_initial_state

logger = logging.getLogger(__name__)

SIMULATE_FILE_RE = re.compile(r"^simulate-\d{8}-\d{4}\.json$")

# [story-weaver:debug] 寫 debug log 去 story folder + stderr
def _debug_log(folder: str, msg: str) -> None:
    import datetime as _dt, sys
    line = f"{_dt.datetime.now().isoformat()} {msg}"
    print(line, file=sys.stderr, flush=True)
    try:
        with open(os.path.join(folder, "_debug.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass  # simulate-YYYYMMDD-HHMM.json（start.py 寫檔格式）


class RoundBusyError(RuntimeError):
    """已有推演線程 / status 唔啱（route 轉 409）。"""


class RecoveryInfo(BaseModel):
    recovered: bool = False
    last_complete_step: int = 0
    skipped_files: list[str] = []
    message: str = ""


def scan_checkpoints(checkpoints_folder: str) -> tuple[int, list[str], dict | None]:
    """容忍爛檔嘅 checkpoint 掃描。返 (last_complete_step, skipped_files, latest_config)。"""
    last_step = 0
    skipped: list[str] = []
    latest_config: dict | None = None
    try:
        files = sorted(f for f in os.listdir(checkpoints_folder) if SIMULATE_FILE_RE.match(f))
    except OSError:
        return 0, [], None
    for file_name in files:
        try:
            with open(os.path.join(checkpoints_folder, file_name), "r", encoding="utf-8") as f:
                data = json.load(f)
            step = int(data.get("step", 0))
        except Exception:
            skipped.append(file_name)
            continue
        if step >= last_step:
            last_step = step
            latest_config = data
    return last_step, skipped, latest_config


MAX_CONCURRENT_SIMS = max(1, int(os.environ.get("STORY_WEAVER_MAX_CONCURRENT_SIMS", "6")))
MAX_CACHED_SERVERS = max(1, int(os.environ.get("STORY_WEAVER_MAX_CACHED_SERVERS", "6")))


class RoundRunner:
    """包裝 SimulateServer + GMDirector + RecapService + FrameBuffer。

    支援多故事並發推演（預設最多 6 路並行，超出自動排隊，唔會彈 409），
    配合 ContextVar 隔離每局 game/timer，並以 LRU 控管活躍 SimulateServer 數量以保護 2GB 記憶體。
    """

    _sim_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_SIMS)
    _max_concurrent_sims = MAX_CONCURRENT_SIMS
    _max_cached_servers = MAX_CACHED_SERVERS
    _queue_lock = threading.Lock()
    _waiting_queue: list[str] = []
    _active_sessions: set[str] = set()
    _cache_lock = threading.Lock()
    _cached_server_runners: "OrderedDict[str, RoundRunner]" = OrderedDict()

    @classmethod
    def configure_concurrency(cls, max_concurrent: int, max_cached: int | None = None) -> None:
        """調整全局並發推演上限與 server 緩存上限（測試或調優用）。"""
        cls._max_concurrent_sims = max(1, int(max_concurrent))
        cls._sim_semaphore = threading.BoundedSemaphore(cls._max_concurrent_sims)
        if max_cached is not None:
            cls._max_cached_servers = max(1, int(max_cached))
        with cls._queue_lock:
            cls._waiting_queue.clear()
            cls._active_sessions.clear()
        with cls._cache_lock:
            cls._cached_server_runners.clear()

    @classmethod
    def queue_position(cls, session: str) -> int:
        """返回 session 喺等待隊列嘅 1-based 位置；0 代表冇排隊（已執行緊或待命）。"""
        with cls._queue_lock:
            try:
                return cls._waiting_queue.index(session) + 1
            except ValueError:
                return 0

    @classmethod
    def active_count(cls) -> int:
        with cls._queue_lock:
            return len(cls._active_sessions)

    @classmethod
    def _touch_server_cache(cls, runner: "RoundRunner") -> None:
        to_evict: list[RoundRunner] = []
        with cls._cache_lock:
            cls._cached_server_runners[runner.session] = runner
            cls._cached_server_runners.move_to_end(runner.session)
            if len(cls._cached_server_runners) > cls._max_cached_servers:
                for sess, cand in list(cls._cached_server_runners.items()):
                    if len(cls._cached_server_runners) <= cls._max_cached_servers:
                        break
                    if cand is runner or cand._sim_lock.locked():
                        continue
                    cls._cached_server_runners.pop(sess, None)
                    to_evict.append(cand)
        for cand in to_evict:
            if cand._server_lock.acquire(blocking=False):
                try:
                    if not cand._sim_lock.locked():
                        cand._server = None
                        logger.info("round_runner: 釋放閒置故事「%s」嘅 server 記憶體", cand.session)
                finally:
                    cand._server_lock.release()

    def __init__(
        self,
        session: str,
        checkpoints_folder: str,
        static_root: str = "frontend/static",
        gm: GMDirector | None = None,
        recap: RecapService | None = None,
        maze=None,
        server_factory=None,
    ) -> None:
        self.session = session
        self.folder = checkpoints_folder
        self.static_root = static_root
        self.store = GameUIStateStore(checkpoints_folder)
        self.maze = maze if maze is not None else load_maze(static_root)
        self.frames = FrameBuffer(checkpoints_folder, self.maze)
        self._gm = gm
        self._recap = recap
        self._server = None
        self._server_lock = threading.Lock()
        self._sim_lock = threading.Lock()  # 單故事防重入鎖（同一個故事唔可同時跑兩回合）
        self._server_factory = server_factory  # 測試注入用
        self._thread: threading.Thread | None = None
        self._narrator = None
        self._narrating = False  # 同一時間最多一個旁白 thread

    # ---------------------------------------------------------------- 懶加載

    def _read_agent_positions(self) -> dict[str, list]:
        """讀取每個 agent 嘅初始坐標（由 agent config json）。"""
        positions: dict[str, list] = {}
        try:
            sim_config = self._load_sim_config()
        except Exception:
            return positions
        for agent_name, agent_cfg in (sim_config.get("agents") or {}).items():
            config_path = agent_cfg.get("config_path", "")
            if not config_path:
                continue
            full_path = os.path.join(self.static_root, config_path)
            try:
                with open(full_path, "r", encoding="utf-8") as f:
                    coord = json.load(f).get("coord")
                    if coord:
                        positions[agent_name] = coord
            except Exception:
                pass
        return positions

    def _load_story_meta(self) -> dict:
        try:
            with open(os.path.join(self.folder, "story.json"), "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _load_sim_config(self) -> dict:
        path = os.path.join(self.folder, "sim_config.json")
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            logger.warning("round_runner: sim_config.json 損毀（%s）", path, exc_info=True)
            return {"agents": {}, "time": {"start": "20240213-09:30"}, "stride": 10}

    def init_if_needed(self) -> None:
        """首次見到 session：建 game_ui_state + gm_state + story_recap（全部冪等）。"""
        meta = self._load_story_meta()
        agents = meta.get("characters") or list((self._load_sim_config().get("agents") or {}).keys())
        state = create_initial_state(self.folder, self.session, agents)
        opening = meta.get("story_opening", "")
        gm = self._get_gm()
        if opening:
            gm.state.init_new(opening, agents)
            if self._get_recap() is not None:
                from story_weaver.recap.models import AgentProfile

                profiles = [AgentProfile(name=n) for n in agents]
                try:
                    self._get_recap().init_story(self.session, opening, profiles)
                except Exception:
                    logger.warning("round_runner: recap init 失敗", exc_info=True)
        if not state.agents and agents:
            with self.store.mutate() as s:
                s.agents = agents

    def _get_gm(self) -> GMDirector:
        if self._gm is None:
            gm_config = load_gm_config()
            self._gm = GMDirector.resume(
                sim_name=self.session,
                checkpoints_folder=self.folder,
                llm_config=gm_config.get("llm", {}),
                gm_config=gm_config,
            )
        return self._gm

    def _get_narrator(self):
        """即時劇情旁白（用 GM 嘅 LLM 配置，獨立實例）。"""
        if self._narrator is None:
            try:
                from modules.model.llm_model import create_llm_model

                from .narrator import StepNarrator

                llm = create_llm_model(load_gm_config().get("llm", {}))
                self._narrator = StepNarrator(llm)
            except Exception:
                logger.warning("round_runner: narrator 初始化失敗，旁白停用", exc_info=True)
                from .narrator import StepNarrator

                self._narrator = StepNarrator(None)
        return self._narrator

    def steps_per_round(self) -> int:
        """每回合步數：gm_config.json 優先（即改即生效），fallback 返 state 預設。"""
        try:
            cfg = load_gm_config()
            value = int(cfg.get("steps_per_round", 0))
            if 1 <= value <= 20:
                return value
        except Exception:
            pass
        return self.store.load().steps_per_round

    def max_rounds(self) -> int:
        """總回合數：gm_config.json 優先（即改即生效），fallback 返 state 預設。"""
        try:
            cfg = load_gm_config()
            value = int(cfg.get("max_rounds", 0))
            if 2 <= value <= 50:
                return value
        except Exception:
            pass
        return self.store.load().max_rounds

    def _get_recap(self) -> RecapService | None:
        if self._recap is None:
            try:
                self._recap = RecapService(
                    checkpoints_root=os.path.dirname(self.folder.rstrip("/")) or ".",
                )
            except Exception:
                logger.warning("round_runner: RecapService 初始化失敗", exc_info=True)
        return self._recap

    # ---------------------------------------------------------------- 清理

    def _cleanup_corrupt_files(self) -> None:
        """[story-weaver:cleanup] 每次啟動／重玩時清走空檔同損毀 storage，
        防止 Ctrl+C 留低嘅 empty JSON 令 llama_index crash。"""
        import glob as _glob
        import shutil as _shutil
        # 清空檔
        for pattern in ["simulate-*.json", "conversation.json"]:
            for f in _glob.glob(os.path.join(self.folder, pattern)):
                try:
                    if os.path.getsize(f) == 0:
                        os.remove(f)
                        logger.info("round_runner: 清走空檔 %s", os.path.basename(f))
                except OSError:
                    pass
        # 清損毀嘅 llama_index storage — 與其續個 file check，
        # 索性成個 storage dir 剷走等佢重建（file 唔見咗嘅話 llama_index 唔識自己 create）
        storage_dir = os.path.join(self.folder, "storage")
        if os.path.isdir(storage_dir):
            try:
                _shutil.rmtree(storage_dir)
                logger.info("round_runner: 清走 storage 目錄（將會重建）")
            except OSError:
                logger.warning("round_runner: 清走 storage 失敗", exc_info=True)

    # ---------------------------------------------------------------- 恢復

    def recover(self) -> RecoveryInfo:
        """server 啟動 / 首次訪問時調：掃 checkpoint、清 corrupt 檔、回滾死喺中途嘅狀態、重建 FrameBuffer。"""
        info = RecoveryInfo()
        # [story-weaver:cleanup] 清走空嘅 / 損毀嘅 checkpoint 同 conversation 檔
        self._cleanup_corrupt_files()
        last_step, skipped, _config = scan_checkpoints(self.folder)
        info.last_complete_step = last_step
        info.skipped_files = skipped
        try:
            state = self.store.load()
        except Exception:
            return info
        if state.status == UIStatus.SIMULATING:
            # 上次進程死喺推演中途：回滾
            with self.store.mutate() as s:
                s.status = UIStatus.IDLE
                s.sim_step_cursor = last_step
                s.error = f"已恢復至第 {s.round + 1} 回合（{last_step} 步），部分進度遺失"
            info.recovered = True
            info.message = f"已恢復至第 {state.round + 1} 回合（{last_step} 步），部分進度遺失"
        # 重建 FrameBuffer（全量掃一次；memory-only）
        self.frames.scan(processed_steps=[])
        # [story-weaver:idle-fix] 唔再生 idle frames — 會同 checkpoint frame keys
        # 碰撞導致 sinceFrame 提前 advance → checkpoint data 永遠 invisible。
        # 角色 spawn 位置由 Phaser create() 用 template data 設定，
        # checkpoint data 到咗之後先開始郁。
        if skipped:
            logger.warning("round_runner: 跳過損毀 checkpoint：%s", skipped)
        return info

    # ---------------------------------------------------------------- 推演

    def _build_server(self):
        if self._server_factory is not None:
            return self._server_factory(self)
        from start import SimulateServer

        # [story-weaver:start-step] 用 game_ui_state.sim_step_cursor 做 start_step，
        # 確保跨回合唔會 re-simulate 相同 steps
        state = self.store.load()
        start_step = state.sim_step_cursor

        # config 永遠由 sim_config.json 讀（唔用 get_config_from_log，
        # 因為佢會改寫 agent config_path → 指錯 location → agent 冇 config → 唔郁）
        config = self._load_sim_config()

        # 如果有 checkpoint，續接遊戲時間 + agent 位置
        _last, _skip, latest = scan_checkpoints(self.folder)
        if latest is not None:
            ckpt_time = latest.get("time", "")
            if ckpt_time and isinstance(ckpt_time, str):
                # [story-weaver:time-advance] 防止 checkpoint filename collision：
                # 唔 advance 嘅話下回合第一個 checkpoint 會同上一回合最後一個撞名
                import datetime as _dt
                stride = int(config.get("stride", 10))
                t = _dt.datetime.strptime(ckpt_time, "%Y%m%d-%H:%M")
                t += _dt.timedelta(minutes=stride)
                config["time"] = {"start": t.strftime("%Y%m%d-%H:%M")}
            # [story-weaver:gm-walk] 續接 agent 位置（GM teleport 之後唔會彈返原位）
            ckpt_agents = latest.get("agents") or {}
            for name in config.get("agents", {}):
                if name in ckpt_agents and "coord" in ckpt_agents[name]:
                    config["agents"][name]["coord"] = ckpt_agents[name]["coord"]

        return SimulateServer(
            self.session, self.static_root, self.folder, config,
            start_step=start_step, verbose="warn",
        )

    def _get_server(self):
        # 每個 SimulateServer 都有自己獨立嘅 ContextVar 空間，支援多故事並行
        _debug_log(self.folder, "_get_server: waiting for _server_lock...")
        with self._server_lock:
            _debug_log(self.folder, f"_get_server: lock acquired, _server is None = {self._server is None}")
            if self._server is None:
                _debug_log(self.folder, "_get_server: building server...")
                self._server = self._build_server()
                _debug_log(self.folder, "_get_server: server built")
            server = self._server
        self._touch_server_cache(self)
        return server

    @staticmethod
    def _server_context(server):
        ctx_fn = getattr(server, "context", None)
        return ctx_fn() if callable(ctx_fn) else nullcontext()

    def prewarm(self) -> None:
        """背景預建 SimulateServer：暫時停用（debug 中，prewarm lock 問題）。"""
        _debug_log(self.folder, "prewarm: DISABLED")
        return

    def start_round(self) -> int:
        """開下一回合。同一個故事重入 / status 唔啱 → RoundBusyError。
        多故事並發時會自動進入 6 路並行隊列，唔會因為隔離故事推演緊而報 409。"""
        state = self.store.load()
        if state.status == UIStatus.FINISHED:
            raise RoundBusyError("故事已完結")
        if state.status == UIStatus.WAITING_DECISION:
            raise RoundBusyError("等待玩家決策")
        if state.status == UIStatus.SIMULATING:
            raise RoundBusyError("推演進行中")
        if not self._sim_lock.acquire(blocking=False):
            raise RoundBusyError("推演進行中")

        round_no = state.round + 1
        try:
            with self.store.mutate() as s:
                s.status = UIStatus.SIMULATING
                s.error = None
            with RoundRunner._queue_lock:
                if self.session not in RoundRunner._waiting_queue:
                    RoundRunner._waiting_queue.append(self.session)
            _debug_log(self.folder, f"start_round: creating thread for round {round_no}")
            self._thread = threading.Thread(
                target=self._run_round, args=(round_no,), daemon=True
            )
            self._thread.start()
            _debug_log(self.folder, f"start_round: thread started, id={self._thread.ident}")
            return round_no
        except Exception:
            with RoundRunner._queue_lock:
                if self.session in RoundRunner._waiting_queue:
                    RoundRunner._waiting_queue.remove(self.session)
            self._sim_lock.release()
            raise

    def _run_round(self, round_no: int) -> None:
        _debug_log(self.folder, f"_run_round: ENTER round={round_no} thread={threading.current_thread().ident}")
        try:
            self._run_round_inner(round_no)
            _debug_log(self.folder, f"_run_round: EXIT round={round_no}")
        except Exception as e:
            # [story-weaver:crash-guard] catch 所有漏網 exception，
            # 確保 server process 唔會死（之前有 crash 令成個 server 斷線）
            import traceback as _tb
            logger.critical(
                "round_runner: 回合 %d 致命錯誤，server 繼續運行\n%s",
                round_no, _tb.format_exc()
            )
            try:
                with self.store.mutate() as s:
                    s.status = UIStatus.ERROR
                    s.error = f"致命錯誤：{e}"
            except Exception:
                pass
            # lock 已喺 _run_round_inner 嘅 finally 釋放，唔使再 release

    def _can_reuse_server(self) -> bool:
        """若本故事 server 仍在緩存中（未因 LRU 釋放），直接安全重用。"""
        if self._server is None:
            return False
        if self._server_factory is not None or hasattr(self._server, "context"):
            return True
        try:
            from modules.game import get_game
            return get_game() is self._server.game
        except Exception:
            return False

    def _run_round_inner(self, round_no: int) -> None:
        _debug_log(self.folder, f"_run_round_inner: ENTER round={round_no}")
        sem = RoundRunner._sim_semaphore
        acquired_sem = False
        try:
            sem.acquire()
            acquired_sem = True
            with RoundRunner._queue_lock:
                if self.session in RoundRunner._waiting_queue:
                    RoundRunner._waiting_queue.remove(self.session)
                RoundRunner._active_sessions.add(self.session)

            state = self.store.load()
            with self._server_lock:
                if self._server is not None and not self._can_reuse_server():
                    self._server = None
            logger.info(
                "round_runner: 第 %d 回合開始 — session=%s, sim_step_cursor=%d, steps=%d (active=%d)",
                round_no, self.session, state.sim_step_cursor, self.steps_per_round(),
                RoundRunner.active_count(),
            )
            server = self._get_server()
            server.start_step = state.sim_step_cursor
            logger.info(
                "round_runner: server ready — start_step=%d, config_step=%d",
                server.start_step, server.config.get("step", -1)
            )
            with self._server_context(server):
                gm = self._get_gm()
                try:
                    gm.on_round_start(server)
                except Exception:
                    logger.error("round_runner: gm.on_round_start 失敗", exc_info=True)
                    raise
                steps = self.steps_per_round()
                # [story-weaver:streaming] 背景 scanner：simulation 每生成一個 checkpoint
                # 就即刻 scan 入 FrameBuffer，等 frontend poll 到最新 movement frames
                _scan_stop = threading.Event()
                def _bg_scan():
                    while not _scan_stop.is_set():
                        try:
                            self.frames.scan(state.processed_steps)
                        except Exception:
                            pass
                        _scan_stop.wait(1.0)  # 每秒 scan 一次
                _scan_thread = threading.Thread(target=_bg_scan, daemon=True)
                _scan_thread.start()
                try:
                    server.simulate(steps, state.stride)
                finally:
                    _scan_stop.set()
                    _scan_thread.join(timeout=2)
                logger.info("round_runner: simulate 完成 — %d steps", steps)
                try:
                    self._on_round_complete(server, round_no, steps)
                except Exception:
                    logger.error("round_runner: _on_round_complete 失敗", exc_info=True)
                    raise
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            logger.error("round_runner: 回合 %d 推演失敗\n%s", round_no, tb)
            try:
                with self.store.mutate() as s:
                    s.status = UIStatus.ERROR
                    s.error = f"推演失敗：{e}"
            except Exception:
                pass
        finally:
            with RoundRunner._queue_lock:
                if self.session in RoundRunner._waiting_queue:
                    RoundRunner._waiting_queue.remove(self.session)
                RoundRunner._active_sessions.discard(self.session)
            if acquired_sem:
                sem.release()
            self._sim_lock.release()

    def _on_round_complete(self, server, round_no: int, steps: int | None = None) -> None:
        state = self.store.load()
        steps = steps or state.steps_per_round
        # 1. 壓縮新 checkpoint → frame + feed
        self.frames.scan(state.processed_steps)
        # 2. story-recap 提取（背景生成敘事）
        recap = self._get_recap()
        if recap is not None:
            prev_cursor = state.sim_step_cursor
            try:
                recap.on_round_end(
                    self.session,
                    round_no,
                    (prev_cursor + 1, prev_cursor + steps),
                    background=True,
                )
            except Exception:
                logger.warning("round_runner: recap on_round_end 失敗", exc_info=True)
        # 3. GM 分析 → pending 決策（持久化喺 gm_state）
        gm = self._get_gm()
        gm.on_round_end(server, round_no)
        # 4. 狀態推進
        with self.store.mutate() as s:
            s.sim_step_cursor += steps
            s.processed_steps = list(
                set(s.processed_steps) | set(range(s.sim_step_cursor - steps + 1,
                                                   s.sim_step_cursor + 1))
            )
            s.status = UIStatus.WAITING_DECISION

    # ---------------------------------------------------------------- 旁白

    def poll_scan(self) -> None:
        """輪詢時即場掃新 checkpoint（角色即時郁，唔使等回合完）。"""
        try:
            self.frames.scan(self.store.load().processed_steps)
        except Exception:
            logger.warning("round_runner: poll scan 失敗", exc_info=True)

    def maybe_narrate(self, new_feed: list) -> None:
        """有新事件/對話 → 背景 thread 寫一句劇情旁白入 feed（同一時間最多一個）。"""
        items = [f for f in new_feed if getattr(f, "kind", None) and f.kind.value in ("event", "chat")]
        if not items or self._narrating:
            return
        events = [f"{f.actor}喺{f.location}：{f.text}" for f in items if f.kind.value == "event"]
        dialogues = [f"{d.speaker}：「{d.line}」" for f in items if f.kind.value == "chat" for d in f.dialogue]
        sim_time = items[-1].sim_time

        def _run():
            self._narrating = True
            try:
                gm = self._get_gm()
                timeline = gm.state.build_story_timeline()
                story_context = "\n".join(
                    f"第{entry.round}回合：{entry.summary}"
                    + (f"（未解分支：{entry.branch_point}）" if entry.branch_point else "")
                    for entry in timeline[-3:]
                )
                story_context = _build_recent_history(timeline)
                text = self._get_narrator().narrate(
                    sim_time,
                    events[-12:],
                    dialogues[-12:],
                    story_context=story_context,
                )
                if text:
                    self.frames.add_narrative_feed(text, sim_time)
            finally:
                self._narrating = False

        threading.Thread(target=_run, daemon=True).start()

    # ---------------------------------------------------------------- 決策

    def apply_decision(self, choice: PlayerChoice):
        """玩家確認決策。返 (InjectionReport, new_status)。"""
        state = self.store.load()
        if state.status != UIStatus.WAITING_DECISION:
            raise RoundBusyError("而家唔係決策時間")
        round_no = state.round + 1
        server = self._get_server()
        gm = self._get_gm()

        with self._server_context(server):
            report = gm.apply_player_choice(server, round_no, choice)
        if not report.ok:
            return report, state.status  # 邊界 6：拒絕唔消耗回合

        # 好感度變動 → 系統 feed
        for change in report.affinity_changes:
            self.frames.add_system_feed(
                f"好感度變化：{change.from_agent} 對 {change.to_agent} "
                f"{change.delta:+d}（{change.reason}）"
            )
        # 玩家決定 → recap 記錄（驅動下一回合）
        decision_text = choice.text or ""
        if not decision_text and choice.option_id:
            pending = gm.get_pending_decision()
            # pending 已清；由 report.injected 攞內容
            if report.injected:
                decision_text = report.injected[0].content
        recap = self._get_recap()
        if recap is not None and decision_text:
            try:
                from story_weaver.recap.models import PlayerDecision
                from story_weaver.recap.service import _now_iso

                recap.record_player_decision(
                    self.session,
                    round_no + 1,
                    PlayerDecision(
                        type="custom" if choice.type == "custom" else "option",
                        text=decision_text,
                        chosen_at=_now_iso(),
                    ),
                )
            except Exception:
                logger.warning("round_runner: recap 記錄決策失敗", exc_info=True)

        finished = choice.type == "finish" or (round_no >= self.max_rounds())
        with self.store.mutate() as s:
            s.round = round_no
            s.status = UIStatus.FINISHED if finished else UIStatus.IDLE
            s.error = None
        if finished:
            try:
                with self._server_context(server):
                    gm.generate_finale(server)
            except Exception:
                logger.warning("round_runner: finale 生成失敗", exc_info=True)
        return report, UIStatus.FINISHED if finished else UIStatus.IDLE

    # ---------------------------------------------------------------- 查詢

    def status(self) -> UIStatus:
        return self.store.load().status

    def latest_agents_meta(self) -> tuple[str, dict, dict]:
        """由最新完整 checkpoint 讀 sim_time / agents_meta / affinity。"""
        _step, _skipped, config = scan_checkpoints(self.folder)
        if config is None:
            try:
                config = self._load_sim_config()
            except Exception:
                config = {}
        sim_time = config.get("time", "")
        if isinstance(sim_time, dict):
            sim_time = sim_time.get("start", "")
        agents_meta = {}
        for name, data in (config.get("agents") or {}).items():
            event = ((data or {}).get("action") or {}).get("event") or {}
            agents_meta[name] = {
                "currently": (data or {}).get("currently", ""),
                "action": event.get("describe", ""),
                "location": "，".join((event.get("address") or [])[1:]),
            }
        affinity = config.get("affinity", {})
        return sim_time, agents_meta, affinity
