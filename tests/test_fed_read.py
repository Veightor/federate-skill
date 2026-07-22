import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "fed_read.py"
NONCE = "FED-12345678-profile-test"


def create_state_db(path, answer):
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute(
            "CREATE TABLE messages ("
            "id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, active INTEGER)"
        )
        con.execute(
            "INSERT INTO messages VALUES (?, ?, ?, ?, ?)",
            (1, "session-1", "user", "[[%s]]\n\nReview this" % NONCE, 1),
        )
        con.execute(
            "INSERT INTO messages VALUES (?, ?, ?, ?, ?)",
            (2, "session-1", "assistant", answer, 1),
        )
        con.commit()
    finally:
        con.close()


class ProfileScopedHermesReadTests(unittest.TestCase):
    def test_kimi_peer_reads_only_its_profile_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            create_state_db(home / ".hermes" / "profiles" / "other" / "state.db", "WRONG")
            create_state_db(home / ".hermes" / "profiles" / "kimi-ux" / "state.db", "RIGHT")
            env = os.environ.copy()
            env["HOME"] = str(home)

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "kimi-ux", "--nonce", NONCE],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "RIGHT")
        self.assertIn("profiles/kimi-ux/state.db", result.stderr)
        self.assertNotIn("profiles/other/state.db", result.stderr)

    def test_kimi_profile_ignores_generic_hermes_database_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            wrong_db = home / "wrong.db"
            create_state_db(home / ".hermes" / "profiles" / "kimi-ux" / "state.db", "RIGHT")
            create_state_db(wrong_db, "WRONG")
            env = os.environ.copy()
            env["HOME"] = str(home)
            env["FED_HERMES_STATE_DB"] = str(wrong_db)

            result = subprocess.run(
                [sys.executable, str(SCRIPT), "kimi-ux", "--nonce", NONCE],
                cwd=ROOT,
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "RIGHT")
        self.assertNotIn(str(wrong_db), result.stderr)

    def test_unknown_peer_is_rejected_before_transcript_search(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "not-real", "--nonce", NONCE],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown peer", result.stderr)


if __name__ == "__main__":
    unittest.main()
