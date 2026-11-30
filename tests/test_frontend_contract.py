import unittest
from pathlib import Path


HTML = Path(__file__).parents[1].joinpath("editor.html").read_text(encoding="utf-8")


class FrontendContractTests(unittest.TestCase):
    def test_workspace_shell_exposes_project_controls(self):
        for element_id in (
            "welcomeView",
            "explorer",
            "projectTree",
            "openFolder",
            "uploadFiles",
            "newFile",
            "newFolder",
            "editorTabs",
            "activityList",
            "loadOlderActivity",
        ):
            self.assertIn(f'id="{element_id}"', HTML)

    def test_conflict_and_lock_controls_are_available(self):
        for element_id in ("lockBanner", "takeoverLock", "conflictDialog", "reloadFile", "overwriteFile"):
            self.assertIn(f'id="{element_id}"', HTML)

    def test_existing_collaboration_and_python_controls_remain(self):
        for element_id in ("members", "revision", "runPython", "terminalOutput", "terminalResizer", "roomCode"):
            self.assertIn(f'id="{element_id}"', HTML)

    def test_restored_editor_runtime_and_room_controls_exist(self):
        for element_id in ("stopPython", "closeRoom", "closeRoomDialog", "confirmCloseRoom"):
            self.assertIn(f'id="{element_id}"', HTML)
        self.assertIn("event.key === 'Tab'", HTML)
        self.assertIn("editing ", HTML)

    def test_room_details_live_in_sidebar_and_close_action_lives_in_toolbar(self):
        roombar = HTML[HTML.index('<div class="roombar">'):HTML.index('<div class="workarea">')]
        room_information = HTML[HTML.index('<div class="section-title">Room information</div>'):HTML.index('<div class="section-title">Members</div>')]

        self.assertIn('id="closeRoom"', roombar)
        self.assertNotIn('id="copyCode"', HTML)
        self.assertNotIn('class="roomname"', roombar)
        self.assertNotIn('id="roomCode"', roombar)
        self.assertIn('class="roomname"', room_information)
        self.assertIn('id="roomCode"', room_information)

    def test_explorer_uses_the_room_name_not_the_room_code(self):
        self.assertIn("$('#projectTitle').textContent = entries.length ? (session.roomName || project.name || session.room) : 'No folder opened';", HTML)


if __name__ == "__main__":
    unittest.main()
