import tempfile
import threading
import unittest
from pathlib import Path

from workspace_store import ConflictError, LockedError, ValidationError, WorkspaceStore, validate_path


class WorkspaceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "workspace.db"
        self.store = WorkspaceStore(self.database)

    def tearDown(self):
        self.store.close()
        self.temp_dir.cleanup()

    def test_validate_path_rejects_paths_that_can_escape_the_workspace(self):
        for path in ("", "/main.py", "../main.py", "src/../main.py", "src//main.py", "src\\main.py"):
            with self.subTest(path=path), self.assertRaises(ValidationError):
                validate_path(path)
        self.assertEqual(validate_path("src/main.py"), "src/main.py")

    def test_import_persists_files_folders_and_revisions_after_reopen(self):
        self.store.import_entries(
            "ROOM1",
            "Python Lab",
            "Khang",
            [
                {"path": "src/main.py", "content": "print('hello')"},
                {"path": "README.txt", "content": "Notes"},
            ],
        )
        self.store.close()

        self.store = WorkspaceStore(self.database)
        project = self.store.project("ROOM1")
        self.assertEqual(project["name"], "Python Lab")
        self.assertEqual(
            [(entry["path"], entry["kind"]) for entry in project["entries"]],
            [("README.txt", "file"), ("src", "folder"), ("src/main.py", "file")],
        )
        self.assertEqual(self.store.get_file("ROOM1", "src/main.py")["revision"], 0)

    def test_import_is_atomic_when_any_entry_is_invalid_or_duplicated(self):
        with self.assertRaises(ValidationError):
            self.store.import_entries(
                "ROOM1",
                "Bad import",
                "Khang",
                [
                    {"path": "main.py", "content": "ok"},
                    {"path": "../secret.txt", "content": "no"},
                ],
            )
        self.assertEqual(self.store.project("ROOM1")["entries"], [])

        with self.assertRaises(ValidationError):
            self.store.import_entries(
                "ROOM1",
                "Duplicate import",
                "Khang",
                [
                    {"path": "main.py", "content": "one"},
                    {"path": "main.py", "content": "two"},
                ],
            )
        self.assertEqual(self.store.project("ROOM1")["entries"], [])

    def test_create_entry_builds_parent_folders_and_rejects_existing_path(self):
        created = self.store.create_entry("ROOM1", "src/utils/helpers.py", "file", "Khang")
        self.assertEqual(created, {"path": "src/utils/helpers.py", "kind": "file", "revision": 0})
        paths = [entry["path"] for entry in self.store.project("ROOM1")["entries"]]
        self.assertEqual(paths, ["src", "src/utils", "src/utils/helpers.py"])
        with self.assertRaises(ConflictError):
            self.store.create_entry("ROOM1", "src/utils/helpers.py", "file", "Khang")

    def test_save_rejects_stale_revision_and_force_save_increments_revision(self):
        self.store.create_entry("ROOM1", "main.py", "file", "Khang")
        saved = self.store.save_file("ROOM1", "main.py", "print(1)", 0, "member-1", "Khang")
        self.assertEqual(saved["revision"], 1)
        with self.assertRaises(ConflictError) as context:
            self.store.save_file("ROOM1", "main.py", "print(2)", 0, "member-1", "Khang")
        self.assertEqual(context.exception.current_revision, 1)
        forced = self.store.save_file("ROOM1", "main.py", "print(2)", 0, "member-1", "Khang", force=True)
        self.assertEqual(forced["revision"], 2)

    def test_concurrent_saves_from_same_revision_cannot_both_win(self):
        self.store.create_entry("ROOM1", "main.py", "file", "Khang")
        barrier = threading.Barrier(2)
        outcomes = []

        def save(content):
            barrier.wait()
            try:
                outcomes.append(self.store.save_file("ROOM1", "main.py", content, 0, "one", "Khang"))
            except ConflictError:
                outcomes.append("conflict")

        workers = [threading.Thread(target=save, args=(content,)) for content in ("one", "two")]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        self.assertEqual(sum(item == "conflict" for item in outcomes), 1)
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)

    def test_reimport_advances_existing_file_revision(self):
        self.store.import_entries("ROOM1", "Lab", "Khang", [{"path": "main.py", "content": "old"}])
        project = self.store.import_entries("ROOM1", "Lab", "Khang", [{"path": "main.py", "content": "new"}])
        self.assertEqual(project["entries"][0]["revision"], 1)
        with self.assertRaises(ConflictError):
            self.store.save_file("ROOM1", "main.py", "stale", 0, "one", "Khang")

    def test_file_cannot_also_be_a_parent_path(self):
        with self.assertRaises(ValidationError):
            self.store.import_entries("ROOM1", "Lab", "Khang", [
                {"path": "src", "content": "file"},
                {"path": "src/main.py", "content": "child"},
            ])
        self.store.create_entry("ROOM1", "src", "file", "Khang")
        with self.assertRaises(ConflictError):
            self.store.create_entry("ROOM1", "src/main.py", "file", "Khang")

    def test_soft_lock_expires_and_can_be_taken_over(self):
        self.store.create_entry("ROOM1", "main.py", "file", "Khang")
        first = self.store.update_lock("ROOM1", "main.py", "acquire", "one", "Khang", now=100)
        self.assertEqual(first["member_id"], "one")
        with self.assertRaises(LockedError):
            self.store.update_lock("ROOM1", "main.py", "acquire", "two", "Phat", now=110)

        expired = self.store.update_lock("ROOM1", "main.py", "acquire", "two", "Phat", now=131)
        self.assertEqual(expired["member_id"], "two")
        takeover = self.store.update_lock("ROOM1", "main.py", "takeover", "one", "Khang", now=132)
        self.assertEqual(takeover["member_id"], "one")
        self.assertIsNone(self.store.update_lock("ROOM1", "main.py", "release", "one", "Khang", now=133))

    def test_project_lists_active_editor_and_room_can_be_deleted(self):
        self.store.create_entry("ROOM1", "main.py", "file", "Khang")
        self.store.update_lock("ROOM1", "main.py", "acquire", "one", "Khang", now=100)
        project = self.store.project("ROOM1", now=110)
        self.assertEqual(project["locks"][0]["member_name"], "Khang")
        self.assertEqual(project["locks"][0]["path"], "main.py")
        self.assertTrue(self.store.delete_room("ROOM1"))
        self.assertEqual(self.store.project("ROOM1")["entries"], [])
        self.assertFalse(self.store.delete_room("ROOM1"))

    def test_activity_keeps_latest_200_and_pages_newest_first(self):
        for index in range(205):
            self.store.create_entry("ROOM1", f"file-{index}.txt", "file", "Khang")

        first_page = self.store.activity("ROOM1", limit=20)
        self.assertEqual(len(first_page), 20)
        self.assertEqual(first_page[0]["path"], "file-204.txt")
        second_page = self.store.activity("ROOM1", before=first_page[-1]["id"], limit=20)
        self.assertEqual(second_page[0]["path"], "file-184.txt")

        all_rows = self.store.activity("ROOM1", limit=200)
        self.assertEqual(len(all_rows), 200)
        self.assertEqual(all_rows[-1]["path"], "file-5.txt")


if __name__ == "__main__":
    unittest.main()
