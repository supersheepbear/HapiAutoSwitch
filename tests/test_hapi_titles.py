#!/usr/bin/env python3
"""Unit tests for permanent HAPI / Claude session title & agent-name syncing."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sqlite3
import tempfile
import time
import unittest

CLAUDE_DIR = pathlib.Path(__file__).resolve().parent.parent / "scripts"


def _load_script(name: str, filename: str):
    path = CLAUDE_DIR / filename
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ensure_mod = _load_script("test_hapi_ensure_settings", "hapi-ensure-settings")
swap_mod = _load_script("test_hapi_swap", "hapi-swap")


def _make_hapi_db(db_path: pathlib.Path, rows: list[tuple[str, int, dict]]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE sessions (id TEXT PRIMARY KEY, updated_at INTEGER NOT NULL, active INTEGER DEFAULT 0, metadata TEXT)"
    )
    for sid, updated_ms, meta in rows:
        conn.execute(
            "INSERT INTO sessions (id, updated_at, active, metadata) VALUES (?, ?, 0, ?)",
            (sid, updated_ms, json.dumps(meta, ensure_ascii=False)),
        )
    conn.commit()
    conn.close()


class TestHapiSessionTitleSync(unittest.TestCase):
    def test_derived_name_detection_avoids_false_positives(self) -> None:
        self.assertTrue(ensure_mod.is_derived_session_name("projecta-50", cwd="/tmp/example/repos/ProjectA"))
        self.assertTrue(ensure_mod.is_derived_session_name("myrepo-ab", cwd="/tmp/myrepo"))
        self.assertTrue(ensure_mod.is_derived_session_name("custom-name", name_source="derived"))
        self.assertFalse(ensure_mod.is_derived_session_name("fix-12", cwd="/tmp/example/repos/ProjectA"))
        self.assertFalse(ensure_mod.is_derived_session_name("milestone_4_ibkr", cwd="/tmp/example/repos/ProjectA"))

    def test_forked_large_jsonl_without_agent_name_gets_synced_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            proj = root / "projects" / "-repo"
            proj.mkdir(parents=True)
            locks = root / "locks"
            sid = "1af5b223-ee0c-436b-a13b-7eab3f91d3d4"
            jsonl = proj / f"{sid}.jsonl"

            filler = json.dumps({"type": "user", "message": {"role": "user", "content": "x" * 512}})
            lines = [
                json.dumps({"type": "history-suppression", "cause": "fork_inherit"}),
                json.dumps({"type": "custom-title", "customTitle": "milestone_4_ibkr", "sessionId": sid}),
            ] + [filler] * 400
            jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.assertGreater(jsonl.stat().st_size, ensure_mod._TAIL_READ_BYTES)

            res = ensure_mod.sync_session_title(sid, claude_projects=root / "projects", locks_dir=locks)
            self.assertEqual(res, "milestone_4_ibkr")
            ct, an = ensure_mod.read_jsonl_title_state(jsonl)
            self.assertEqual(ct, "milestone_4_ibkr")
            self.assertEqual(an, "milestone_4_ibkr")
            ct_json = json.loads((proj / sid / "custom-title.json").read_text(encoding="utf-8"))
            self.assertEqual(ct_json["customTitle"], "milestone_4_ibkr")

            # Idempotent on second run (no extra lines appended)
            before_size = jsonl.stat().st_size
            res2 = ensure_mod.sync_session_title(sid, claude_projects=root / "projects", locks_dir=locks)
            self.assertEqual(res2, "milestone_4_ibkr")
            self.assertEqual(jsonl.stat().st_size, before_size)

    def test_hapi_db_locked_rename_and_claude_rename_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            proj = root / "projects" / "-repo"
            proj.mkdir(parents=True)
            locks = root / "locks"
            db = root / "hapi.db"
            sid = "53885635-15bc-4195-8b1a-b1afcfe7bce3"
            jsonl = proj / f"{sid}.jsonl"
            jsonl.write_text(
                json.dumps({"type": "custom-title", "customTitle": "old_title", "sessionId": sid})
                + "\n"
                + json.dumps({"type": "agent-name", "agentName": "old_title", "sessionId": sid})
                + "\n",
                encoding="utf-8",
            )
            ct_file = proj / sid / "custom-title.json"
            ct_file.parent.mkdir(parents=True)
            ct_file.write_text(json.dumps({"customTitle": "old_title"}), encoding="utf-8")
            old_t = time.time() - 100.0
            os.utime(ct_file, (old_t, old_t))

            # Newer titleLocked rename in WAL-mode hapi.db (via agentSessionId) wins
            _make_hapi_db(
                db,
                [
                    (
                        "hapi-1",
                        int((time.time() - 5.0) * 1000),
                        {
                            "name": "web_renamed_title",
                            "titleLocked": True,
                            "agentSessionId": sid,
                            "path": "/tmp/example/repos/ProjectA",
                        },
                    )
                ],
            )
            db_titles = ensure_mod.load_hapi_db_titles(db)
            res = ensure_mod.sync_session_title(
                sid, claude_projects=root / "projects", locks_dir=locks, db_titles=db_titles
            )
            self.assertEqual(res, "web_renamed_title")
            self.assertEqual(ensure_mod.read_jsonl_title_state(jsonl), ("web_renamed_title", "web_renamed_title"))

            # Newer local /rename (custom-title.json newer than db updated_at) wins over stale DB entry
            ct_file.write_text(json.dumps({"customTitle": "local_renamed_title"}), encoding="utf-8")
            future_t = time.time() + 10.0
            os.utime(ct_file, (future_t, future_t))
            res2 = ensure_mod.sync_session_title(
                sid, claude_projects=root / "projects", locks_dir=locks, db_titles=db_titles
            )
            self.assertEqual(res2, "local_renamed_title")

    def test_sync_active_session_titles_and_hapi_swap_load_titles_map(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            projects = root / "projects"
            proj = projects / "-repo"
            proj.mkdir(parents=True)
            sessions_dir = root / "sessions"
            sessions_dir.mkdir()
            locks = root / "locks"
            db = root / "hapi.db"
            boot = root / "boot-resume-sessions.json"

            sid_active = "8d7c6a35-7300-4d88-9faa-553eea889618"
            sid_boot = "aaaa1111-2222-3333-4444-555566667777"
            (proj / f"{sid_active}.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")
            (proj / f"{sid_boot}.jsonl").write_text('{"type":"user"}\n', encoding="utf-8")

            (sessions_dir / "12345.json").write_text(
                json.dumps({"pid": 12345, "sessionId": sid_active, "cwd": "/tmp/example/ProjectB"}),
                encoding="utf-8",
            )
            boot.write_text(
                json.dumps(
                    {
                        "sessions": [
                            {"claude_sid": sid_boot, "title": "boot_target", "cwd": "/tmp/example/repos/ProjectA"}
                        ]
                    }
                ),
                encoding="utf-8",
            )
            _make_hapi_db(
                db,
                [
                    (
                        "hapi-active",
                        int(time.time() * 1000),
                        {
                            "name": "project_b",
                            "titleLocked": True,
                            "agentSessionId": sid_active,
                            "path": "/tmp/example/ProjectB",
                        },
                    )
                ],
            )

            synced = ensure_mod.sync_active_session_titles(
                claude_projects=projects,
                claude_sessions=sessions_dir,
                hapi_db=db,
                boot_resume_path=boot,
                locks_dir=locks,
            )
            self.assertEqual(synced[sid_active], "project_b")
            self.assertEqual(synced[sid_boot], "boot_target")

            orig_db, orig_proj, orig_boot = swap_mod.HAPI_DB, swap_mod.CLAUDE_PROJECTS, swap_mod.BOOT_RESUME_PATH
            try:
                swap_mod.HAPI_DB = db
                swap_mod.CLAUDE_PROJECTS = projects
                swap_mod.BOOT_RESUME_PATH = boot
                titles = swap_mod.load_titles_map()
                self.assertEqual(titles[sid_active], "project_b")
                self.assertEqual(titles[sid_boot], "boot_target")
            finally:
                swap_mod.HAPI_DB = orig_db
                swap_mod.CLAUDE_PROJECTS = orig_proj
                swap_mod.BOOT_RESUME_PATH = orig_boot

    def test_find_new_claude_pid_requires_registered_name_and_socket(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            sess_dir = root / "sessions"
            sess_dir.mkdir()
            sock = root / "live.sock"
            sock.write_text("", encoding="utf-8")
            pid = os.getpid()
            sid = "1af5b223-ee0c-436b-a13b-7eab3f91d3d4"
            meta_file = sess_dir / f"{pid}.json"

            orig_dir = swap_mod.CLAUDE_SESSIONS
            try:
                swap_mod.CLAUDE_SESSIONS = sess_dir
                meta_file.write_text(
                    json.dumps({"pid": pid, "sessionId": sid, "messagingSocketPath": str(sock), "name": ""}),
                    encoding="utf-8",
                )
                self.assertIsNone(swap_mod._find_new_claude_pid(sid, set()))

                meta_file.write_text(
                    json.dumps(
                        {"pid": pid, "sessionId": sid, "messagingSocketPath": str(sock), "name": "milestone_4_ibkr"}
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(swap_mod._find_new_claude_pid(sid, set()), pid)
            finally:
                swap_mod.CLAUDE_SESSIONS = orig_dir

    def test_launch_in_zellij_passes_hapi_starting_mode_remote_by_default(self) -> None:
        recorded: list[tuple[str, ...]] = []
        orig_ensure = swap_mod.ensure_zellij_session
        orig_list = swap_mod._list_zellij_panes
        orig_dump = swap_mod._dump_pane_screen
        orig_run = swap_mod._run_zellij
        try:
            swap_mod.ensure_zellij_session = lambda session_name="main": None
            swap_mod._list_zellij_panes = lambda session_name="main": [{"id": 7, "tab_name": "tab1"}]
            swap_mod._dump_pane_screen = lambda pane_id, session_name="main": "washme@host:$ "
            swap_mod._run_zellij = lambda *args, **kwargs: recorded.append(args)

            pane = swap_mod.launch_in_zellij("tab1", "/tmp/work", "account_a", "53885635-15bc-4195-8b1a-b1afcfe7bce3")
            self.assertEqual(pane, "terminal_7")
            cmds = [a[3] for a in recorded if a[0] == "write-chars"]
            self.assertEqual(len(cmds), 1)
            self.assertIn("--yolo --hapi-starting-mode remote --resume", cmds[0])

            recorded.clear()
            swap_mod.launch_in_zellij(
                "tab1", "/tmp/work", "account_a", "53885635-15bc-4195-8b1a-b1afcfe7bce3", starting_mode="local"
            )
            cmds2 = [a[3] for a in recorded if a[0] == "write-chars"]
            self.assertIn("--yolo --hapi-starting-mode local --resume", cmds2[0])
        finally:
            swap_mod.ensure_zellij_session = orig_ensure
            swap_mod._list_zellij_panes = orig_list
            swap_mod._dump_pane_screen = orig_dump
            swap_mod._run_zellij = orig_run

    def test_remote_readiness_and_send_continue_message(self) -> None:
        orig_dump = swap_mod._dump_pane_screen
        orig_find_hapi = swap_mod.find_active_hapi_session_id
        orig_post = swap_mod._post_hub_message_with_receipt
        orig_find_jsonl = swap_mod.find_claude_jsonl_path
        orig_has_prompt = swap_mod._jsonl_has_prompt_after
        try:
            screens = {
                "terminal_1": "📱 Press space to switch to local mode • Ctrl-C to exit",
                "terminal_2": "⏸️  Press space again to switch to local mode",
                "terminal_3": "Waiting to run: claude",
            }
            swap_mod._dump_pane_screen = lambda pane_id, session_name="main": screens.get(pane_id, "")
            self.assertTrue(swap_mod._pane_shows_remote_ready("terminal_1"))
            self.assertTrue(swap_mod._pane_shows_remote_ready("terminal_2"))
            self.assertFalse(swap_mod._pane_shows_remote_ready("terminal_3"))

            swap_mod.find_active_hapi_session_id = lambda jwt, csid: "hapi-1" if csid == "sid-a" else None
            res = swap_mod.wait_for_batch_ready(
                [("sid-a", "terminal_1"), ("sid-b", "terminal_2")],
                known_pids=set(),
                timeout_s=0.3,
                starting_mode="remote",
                jwt="tok",
            )
            self.assertEqual(res["sid-a"], 0)
            self.assertIsNone(res["sid-b"])

            posted: list[tuple[str, str]] = []
            swap_mod.find_active_hapi_session_id = lambda jwt, csid: "hapi-2"
            swap_mod._post_hub_message_with_receipt = (
                lambda jwt, hsid, msg, lid: (posted.append((hsid, msg)) or True)
            )
            swap_mod.find_claude_jsonl_path = lambda csid: None
            swap_mod._jsonl_has_prompt_after = lambda *args, **kwargs: True
            ok = swap_mod.send_continue_message("tok", "terminal_2", "sid-b", "继续", new_pid=0)
            self.assertTrue(ok)
            self.assertEqual(posted, [("hapi-2", "继续")])
        finally:
            swap_mod._dump_pane_screen = orig_dump
            swap_mod.find_active_hapi_session_id = orig_find_hapi
            swap_mod._post_hub_message_with_receipt = orig_post
            swap_mod.find_claude_jsonl_path = orig_find_jsonl
            swap_mod._jsonl_has_prompt_after = orig_has_prompt

    def test_reap_orphan_duplicate_claude_children_only_kills_detached_older_twin(self) -> None:
        now = 2000.0
        procs = [
            (100, 1, "/.../hapi-linux-x64/bin/hapi claude --yolo --resume 53885635-1111", 1000.0),
            # Older ghost twin (started 1000s ago, stdin disconnected)
            (101, 100, "/tmp/example/.local/bin/claude --resume 53885635-1111", 1010.0),
            (102, 101, "/bin/bash -c tail --pid=103 -f /dev/null", 1500.0),
            # Active newer twin (started 60s ago, stdin connected)
            (103, 100, "/tmp/example/.local/bin/claude --model opus --resume 53885635-1111", 1940.0),
            # Different hapi parent with single claude child -> untouched
            (200, 1, "/.../hapi-linux-x64/bin/hapi claude --yolo --resume 1af5b223-2222", 1000.0),
            (201, 200, "/tmp/example/.local/bin/claude --resume 1af5b223-2222", 1020.0),
            # Third hapi parent whose newer child is still within 15s grace window -> untouched
            (300, 1, "/.../hapi-linux-x64/bin/hapi claude --yolo --resume 8d7c6a35-3333", 1000.0),
            (301, 300, "/tmp/example/.local/bin/claude --resume 8d7c6a35-3333", 1030.0),
            (302, 300, "/tmp/example/.local/bin/claude --resume 8d7c6a35-3333", 1995.0),
        ]
        killed: list[tuple[int, list[tuple[int, str]]]] = []
        reaped = ensure_mod.reap_orphan_duplicate_claude_children(
            _now_epoch=now,
            _procs_override=procs,
            _stdin_disconnected_fn=lambda pid: pid == 101,
            _kill_fn=lambda pid, kids: killed.append((pid, kids)),
        )
        self.assertEqual(len(reaped), 1)
        self.assertEqual(reaped[0]["hapi_pid"], 100)
        self.assertEqual(reaped[0]["killed_pid"], 101)
        self.assertEqual(reaped[0]["kept_pid"], 103)
        self.assertEqual(reaped[0]["reason"], "stdin_closed")
        self.assertEqual(len(killed), 1)
        self.assertEqual(killed[0][0], 101)
        self.assertEqual(killed[0][1][0][0], 102)


if __name__ == "__main__":
    unittest.main()
