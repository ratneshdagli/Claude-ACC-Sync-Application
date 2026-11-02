"""Bridge: Codex thread resolution (against a fake Codex database) and the Codex -> Claude mailbox."""
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from claude_session_sync import bridge  # noqa: E402
from claude_session_sync.common import ToolError  # noqa: E402
from claude_session_sync.state import State  # noqa: E402


class TestBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cssync-bridge-")
        self.state = State(os.path.join(self.tmp, "state"))
        home = os.path.join(self.tmp, "codex")
        os.makedirs(home)
        c = sqlite3.connect(os.path.join(home, "state_5.sqlite"))
        c.execute("create table threads (id text, title text, cwd text, updated_at integer, archived integer, rollout_path text)")
        rows = [("aaaa-1", "Unzip website audit skill V2", "C:\\w", 3, 0, None), ("bbbb-2", "Guardian review", "C:\\w", 2, 0, None),
                ("cccc-3", "Guardian review", "C:\\w", 1, 0, None), ("dddd-4", "Old unzip thing", "C:\\w", 0, 1, None)]
        c.executemany("insert into threads values (?,?,?,?,?,?)", rows)
        c.commit()
        c.close()
        p = mock.patch.dict(os.environ, {"CODEX_HOME": home})
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_resolve_by_title_id_and_refuses_to_guess(self):
        self.assertEqual(bridge.resolve_thread("unzip website audit")["id"], "aaaa-1")   # archived one is ignored
        self.assertEqual(bridge.resolve_thread("bbbb")["id"], "bbbb-2")
        with self.assertRaises(ToolError):
            bridge.resolve_thread("Guardian review")                                      # two matches: no guessing
        with self.assertRaises(ToolError):
            bridge.resolve_thread("nothing like this")

    def test_busy_thread_is_not_written_to(self):
        rollout = os.path.join(self.tmp, "r.jsonl")
        open(rollout, "w").close()
        c = sqlite3.connect(os.path.join(os.environ["CODEX_HOME"], "state_5.sqlite"))
        c.execute("update threads set rollout_path=? where id='aaaa-1'", (rollout,))
        c.commit()
        c.close()
        with mock.patch.object(bridge, "find_codex", side_effect=AssertionError("codex must not be started")):
            with self.assertRaises(ToolError) as cm:
                bridge.ask_codex(self.state, "hi", to="aaaa-1")
        self.assertIn("mid-turn", str(cm.exception))

    def test_mailbox_delivers_each_message_once(self):
        bridge.post_to_claude(self.state, "one\nline two", "Codex")
        bridge.post_to_claude(self.state, "second")
        self.assertEqual([m["n"] for m in bridge.read_inbox(self.state, mark_read=False)], [1, 2])
        got = bridge.read_inbox(self.state)
        self.assertEqual(len(got), 2)
        self.assertEqual(bridge.read_inbox(self.state), [])
        bridge.post_to_claude(self.state, "third")
        self.assertEqual([m["text"] for m in bridge.read_inbox(self.state)], ["third"])
        self.assertNotIn("\n", bridge.fmt_message(got[0]))                                # one line, so Monitor sees one event
        with self.assertRaises(ToolError):
            bridge.post_to_claude(self.state, "   ")


if __name__ == "__main__":
    unittest.main()
