import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quimera.storage import (
    CURRENT_SESSION_SCHEMA_VERSION,
    SessionStorage,
    _migrate_session_snapshot,
)


class SessionStorageTests(unittest.TestCase):
    def test_save_history_writes_versioned_payload_atomically(self):
        """Snapshot novo inclui schema_version e usa tmp no mesmo diretório + fsync."""
        with tempfile.TemporaryDirectory() as tmp:
            storage = SessionStorage(Path(tmp))
            history = [{"role": "user", "content": "olá"}]
            real_mkstemp = tempfile.mkstemp
            created = {}

            def recording_mkstemp(*args, **kwargs):
                result = real_mkstemp(*args, **kwargs)
                created["path"] = result[1]
                created["dir"] = kwargs.get("dir")
                return result

            with patch("quimera.storage.tempfile.mkstemp", side_effect=recording_mkstemp) as mkstemp, \
                    patch("quimera.storage.os.fsync", wraps=os.fsync) as fsync, \
                    patch("quimera.storage.os.replace", wraps=os.replace) as replace:
                storage.save_history(history, {"next": "continuar"})

            mkstemp.assert_called_once()
            self.assertEqual(created["dir"], storage.history_file.parent)
            fsync.assert_called_once()
            replace.assert_called_once_with(
                created["path"], storage.history_file
            )
            payload = json.loads(storage.history_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], CURRENT_SESSION_SCHEMA_VERSION)
            self.assertEqual(payload["messages"], history)
            self.assertEqual(payload["shared_state"], {"next": "continuar"})
            self.assertEqual(payload["session_id"], storage.history_file.stem)
            self.assertFalse(list(storage.history_file.parent.glob(".*.tmp")))

    def test_save_history_preserves_old_snapshot_when_replace_fails(self):
        """Falha no replace atômico mantém o snapshot anterior e remove o temporário."""
        with tempfile.TemporaryDirectory() as tmp:
            storage = SessionStorage(Path(tmp))
            storage.save_history([{"role": "user", "content": "antigo"}])
            previous = storage.history_file.read_bytes()

            with patch("quimera.storage.os.replace", side_effect=OSError("disco cheio")):
                with self.assertRaises(OSError):
                    storage.save_history([{"role": "user", "content": "novo"}])

            self.assertEqual(storage.history_file.read_bytes(), previous)
            self.assertEqual(
                sorted(p.name for p in storage.history_file.parent.iterdir()),
                [storage.history_file.name],
            )

    def test_save_history_preserves_old_snapshot_when_serialization_fails(self):
        """Erro de serialização não deixa snapshot parcial nem temporário."""
        with tempfile.TemporaryDirectory() as tmp:
            storage = SessionStorage(Path(tmp))
            storage.save_history([{"role": "user", "content": "antigo"}])
            previous = storage.history_file.read_bytes()

            with self.assertRaises(TypeError):
                storage.save_history([{"role": "user", "content": object()}])

            self.assertEqual(storage.history_file.read_bytes(), previous)
            self.assertEqual(
                sorted(p.name for p in storage.history_file.parent.iterdir()),
                [storage.history_file.name],
            )

    def test_legacy_snapshot_without_schema_version_migrates_deterministically(self):
        """Snapshot sem schema_version é tratado como v0 e migrado sem mutar origem."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            day_dir = logs_dir / now.strftime("%Y-%m-%d")
            day_dir.mkdir()
            snapshot = day_dir / f"sessao-{now.strftime('%Y-%m-%d-%H%M%S')}.json"
            legacy = {
                "session_id": snapshot.stem,
                "saved_at": (now - timedelta(minutes=1)).isoformat(timespec="seconds"),
                "messages": [{"role": "human", "content": "oi"}],
                "shared_state": {"next_step": "continuar"},
            }
            snapshot.write_text(json.dumps(legacy), encoding="utf-8")

            migrated = _migrate_session_snapshot(legacy)
            migrated_again = _migrate_session_snapshot(migrated)
            self.assertEqual(migrated, migrated_again)
            self.assertEqual(migrated["schema_version"], CURRENT_SESSION_SCHEMA_VERSION)
            self.assertNotIn("schema_version", legacy)

            restored = SessionStorage(logs_dir).load_last_session()
            self.assertEqual(restored["messages"], legacy["messages"])
            self.assertEqual(restored["shared_state"], legacy["shared_state"])

    def test_load_last_session_preserves_corrupt_and_future_snapshots_and_falls_back(self):
        """Snapshots corrompidos/futuros são ignorados sem apagar e o válido anterior restaura."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            day_dir = logs_dir / now.strftime("%Y-%m-%d")
            day_dir.mkdir()
            valid = day_dir / f"sessao-{(now - timedelta(minutes=3)).strftime('%Y-%m-%d-%H%M%S')}.json"
            valid.write_text(
                json.dumps(
                    {
                        "session_id": valid.stem,
                        "schema_version": CURRENT_SESSION_SCHEMA_VERSION,
                        "saved_at": (now - timedelta(minutes=3)).isoformat(timespec="seconds"),
                        "messages": [{"role": "human", "content": "válido"}],
                        "shared_state": {},
                    }
                ),
                encoding="utf-8",
            )
            future = day_dir / f"sessao-{(now - timedelta(minutes=2)).strftime('%Y-%m-%d-%H%M%S')}.json"
            future_payload = {
                "session_id": future.stem,
                "schema_version": CURRENT_SESSION_SCHEMA_VERSION + 1,
                "saved_at": (now - timedelta(minutes=2)).isoformat(timespec="seconds"),
                "messages": [{"role": "human", "content": "futuro"}],
                "shared_state": {},
            }
            future.write_text(json.dumps(future_payload), encoding="utf-8")
            corrupt = day_dir / f"sessao-{(now - timedelta(minutes=1)).strftime('%Y-%m-%d-%H%M%S')}.json"
            corrupt.write_text("{nao-e-json", encoding="utf-8")

            restored = SessionStorage(logs_dir).load_last_session()

            self.assertEqual(restored["messages"], [{"role": "human", "content": "válido"}])
            self.assertTrue(corrupt.exists())
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{nao-e-json")
            self.assertTrue(future.exists())
            self.assertEqual(json.loads(future.read_text(encoding="utf-8")), future_payload)

    def test_load_last_session_defers_restore_notice_until_consumed(self):
        """Verifica que o aviso de restauro é adiado até ser consumido pelo caller."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            day_dir = logs_dir / date_str
            day_dir.mkdir()
            snapshot = day_dir / f"sessao-{now.strftime('%Y-%m-%d-%H%M%S')}.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "session_id": snapshot.stem,
                        "saved_at": (now - timedelta(minutes=10)).isoformat(timespec="seconds"),
                        "messages": [{"role": "human", "content": "oi"}],
                        "shared_state": {},
                    }
                ),
                encoding="utf-8",
            )

            storage = SessionStorage(logs_dir)

            restored = storage.load_last_session()

            self.assertEqual(restored["messages"], [{"role": "human", "content": "oi"}])
            notice = storage.pop_restore_notice()
            self.assertIn("[memória] histórico restaurado de", notice)
            self.assertIsNone(storage.pop_restore_notice())

    def test_load_last_session_discards_dict_snapshot_without_saved_at(self):
        """Verifica que snapshots sem saved_at são descartados."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            day_dir = logs_dir / date_str
            day_dir.mkdir()
            snapshot = day_dir / f"sessao-{now.strftime('%Y-%m-%d-%H%M%S')}.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "session_id": snapshot.stem,
                        "messages": [{"role": "human", "content": "oi"}],
                        "shared_state": {"next_step": "stale"},
                    }
                ),
                encoding="utf-8",
            )

            storage = SessionStorage(logs_dir)

            restored = storage.load_last_session()

            self.assertEqual(restored["messages"], [])
            self.assertEqual(restored["shared_state"], {})

    def test_load_last_session_discards_shared_state_when_saved_at_is_invalid(self):
        """Verifica que shared_state é descartado quando saved_at é inválido."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            day_dir = logs_dir / date_str
            day_dir.mkdir()
            snapshot = day_dir / f"sessao-{now.strftime('%Y-%m-%d-%H%M%S')}.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "session_id": snapshot.stem,
                        "saved_at": "not-a-date",
                        "messages": [{"role": "human", "content": "oi"}],
                        "shared_state": {"next_step": "stale"},
                    }
                ),
                encoding="utf-8",
            )

            storage = SessionStorage(logs_dir)

            restored = storage.load_last_session()

            self.assertEqual(restored["messages"], [])
            self.assertEqual(restored["shared_state"], {})

    def test_load_last_session_keeps_recent_shared_state(self):
        """Verifica que shared_state recente é preservado durante o restauro."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            day_dir = logs_dir / date_str
            day_dir.mkdir()
            snapshot = day_dir / f"sessao-{now.strftime('%Y-%m-%d-%H%M%S')}.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "session_id": snapshot.stem,
                        "saved_at": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
                        "messages": [{"role": "human", "content": "oi"}],
                        "shared_state": {"next_step": "continuar"},
                    }
                ),
                encoding="utf-8",
            )

            storage = SessionStorage(logs_dir)

            restored = storage.load_last_session()

            self.assertEqual(restored["shared_state"], {"next_step": "continuar"})

    def test_load_last_session_discards_old_history_by_ttl(self):
        """Verifica que histórico antigo além do TTL é descartado."""
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp)
            now = datetime.now()
            date_str = now.strftime("%Y-%m-%d")
            day_dir = logs_dir / date_str
            day_dir.mkdir()
            snapshot = day_dir / f"sessao-{now.strftime('%Y-%m-%d-%H%M%S')}.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "session_id": snapshot.stem,
                        "saved_at": (now - timedelta(hours=120)).isoformat(timespec="seconds"),
                        "messages": [{"role": "human", "content": "não deveria restaurar"}],
                        "shared_state": {"next_step": "stale"},
                    }
                ),
                encoding="utf-8",
            )

            storage = SessionStorage(logs_dir)
            restored = storage.load_last_session()

            self.assertEqual(restored["messages"], [])
            self.assertEqual(restored["shared_state"], {})


if __name__ == "__main__":
    unittest.main()
