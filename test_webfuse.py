# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for the Webfuse computer environment.

These exercise the pure action-translation logic (how each Computer method maps
onto Session MCP Server tool calls, the client-side history stack, key/scroll
mapping) with the MCP transport stubbed out, so no live session is required.
"""

import os
import unittest
from unittest.mock import MagicMock, patch

from computers import EnvState, WebfuseComputer


class TestWebfuseComputer(unittest.TestCase):
    def setUp(self):
        self._env = patch.dict(
            os.environ, {"WEBFUSE_AUTOMATION_KEY": "ak_test"}, clear=False
        )
        self._env.start()
        self.computer = WebfuseComputer(screen_size=(1440, 900))
        # Stub the MCP transport: record tool calls and avoid any real I/O.
        self.computer._tool = MagicMock(name="_tool")
        self.computer.current_state = MagicMock(
            side_effect=lambda: EnvState(screenshot=b"", url=self._current_url())
        )

    def tearDown(self):
        self._env.stop()

    def _current_url(self):
        c = self.computer
        if 0 <= c._hist_idx < len(c._history):
            return c._history[c._hist_idx]
        return ""

    # -- key / scroll / coordinate mapping ----------------------------------

    def test_map_key(self):
        self.assertEqual(WebfuseComputer._map_key("a"), "a")
        self.assertEqual(WebfuseComputer._map_key("B"), "B")  # case preserved
        self.assertEqual(WebfuseComputer._map_key("enter"), "Enter")
        self.assertEqual(WebfuseComputer._map_key("space"), " ")
        self.assertEqual(WebfuseComputer._map_key("f5"), "F5")
        self.assertEqual(WebfuseComputer._map_key("ArrowUp"), "ArrowUp")

    def test_scroll_axis_amount(self):
        self.assertEqual(WebfuseComputer._scroll_axis_amount("up", 800), ("vertical", -800))
        self.assertEqual(WebfuseComputer._scroll_axis_amount("down", 800), ("vertical", 800))
        self.assertEqual(WebfuseComputer._scroll_axis_amount("left", 50), ("horizontal", -50))
        self.assertEqual(WebfuseComputer._scroll_axis_amount("right", 50), ("horizontal", 50))
        with self.assertRaises(ValueError):
            WebfuseComputer._scroll_axis_amount("sideways", 10)

    def test_point_format(self):
        self.assertEqual(WebfuseComputer._point(3, 4), "[3,4]")

    # -- pointer actions -----------------------------------------------------

    def test_click_at(self):
        self.computer.click_at(3, 4)
        self.computer._tool.assert_called_once_with("act_click", target="[3,4]")

    def test_right_click_at(self):
        self.computer.right_click_at(3, 4)
        self.computer._tool.assert_called_once_with(
            "act_click", target="[3,4]", options={"button": "right"}
        )

    def test_middle_click_at(self):
        self.computer.middle_click_at(3, 4)
        self.computer._tool.assert_called_once_with(
            "act_click", target="[3,4]", options={"button": "middle"}
        )

    def test_double_click_emits_two_clicks(self):
        self.computer.double_click_at(1, 1)
        self.assertEqual(self.computer._tool.call_count, 2)

    def test_triple_click_emits_three_clicks(self):
        self.computer.triple_click_at(1, 1)
        self.assertEqual(self.computer._tool.call_count, 3)

    def test_hover_at(self):
        self.computer.hover_at(7, 8)
        self.computer._tool.assert_called_once_with("act_mouseMove", target="[7,8]")

    # -- typing --------------------------------------------------------------

    def test_type_text_at_with_clear_and_enter(self):
        self.computer.type_text_at(5, 6, "hi", press_enter=True, clear_before_typing=True)
        self.assertEqual(
            self.computer._tool.call_args_list[0].args, ("act_type",)
        )
        self.assertEqual(
            self.computer._tool.call_args_list[0].kwargs,
            {"target": "[5,6]", "text": "hi", "options": {"overwrite": True, "followFocus": True}},
        )
        # Enter is pressed at the same coordinate, not via an (unsupported) :focus.
        self.assertEqual(
            self.computer._tool.call_args_list[1].kwargs,
            {"target": "[5,6]", "key": "Enter"},
        )

    def test_type_text_targets_body_when_nothing_clicked(self):
        self.computer.type_text("hello", press_enter=False)
        self.computer._tool.assert_called_once_with(
            "act_type", target="body", text="hello",
            options={"overwrite": False, "followFocus": True},
        )

    def test_type_text_targets_last_clicked_point(self):
        # The model clicks a field, then issues a coordinate-free type.
        self.computer.click_at(12, 34)
        self.computer._tool.reset_mock()
        self.computer.type_text("hello", press_enter=True)
        self.assertEqual(
            self.computer._tool.call_args_list[0].kwargs,
            {"target": "[12,34]", "text": "hello",
             "options": {"overwrite": False, "followFocus": True}},
        )
        self.assertEqual(
            self.computer._tool.call_args_list[1].kwargs,
            {"target": "[12,34]", "key": "Enter"},
        )

    # -- keyboard ------------------------------------------------------------

    def test_key_combination_with_modifier(self):
        self.computer.key_combination(["control", "a"])
        self.computer._tool.assert_called_once_with(
            "act_keyPress", target="body", key="a", options={"ctrlKey": True}
        )

    def test_modifier_only_combination_is_noop(self):
        self.computer.key_combination(["shift"])
        self.computer._tool.assert_not_called()

    # -- scrolling -----------------------------------------------------------

    def test_scroll_at(self):
        self.computer.scroll_at(10, 20, "down", 300)
        self.computer._tool.assert_called_once_with(
            "act_scroll", target="[10,20]", amount=300, options={"direction": "vertical"}
        )

    def test_scroll_document_uses_html_and_viewport(self):
        # screen_size defaults to the configured size until a screenshot is taken.
        self.computer.scroll_document("down")
        self.computer._tool.assert_called_once_with(
            "act_scroll", target="html", amount=int(900 * 0.9),
            options={"direction": "vertical"},
        )

    # -- navigation & history -----------------------------------------------

    def test_navigate_normalizes_scheme(self):
        self.computer.navigate("example.com")
        self.computer._tool.assert_called_once_with("navigate", url="https://example.com")

    def test_go_back_and_forward(self):
        for url in ("http://a", "http://b", "http://c"):
            self.computer._record_url(url)
        self.assertEqual(self.computer._hist_idx, 2)

        self.computer.go_back()
        self.computer._tool.assert_called_with("navigate", url="http://b")
        self.assertEqual(self.computer._hist_idx, 1)

        self.computer.go_forward()
        self.computer._tool.assert_called_with("navigate", url="http://c")
        self.assertEqual(self.computer._hist_idx, 2)

    def test_new_navigation_truncates_forward_history(self):
        for url in ("http://a", "http://b", "http://c"):
            self.computer._record_url(url)
        self.computer.go_back()  # now at index 1 (http://b)
        self.computer._record_url("http://d")  # branch off
        self.assertEqual(self.computer._history, ["http://a", "http://b", "http://d"])
        self.assertEqual(self.computer._hist_idx, 2)

    # -- misc ----------------------------------------------------------------

    def test_screen_size_defaults_to_configured(self):
        self.assertEqual(self.computer.screen_size(), (1440, 900))

    def test_fetch_screen_size_from_custom_tool(self):
        result = MagicMock()
        with patch.object(
            WebfuseComputer, "_text", return_value='{"width": 1920, "height": 1080}'
        ):
            self.computer._tool = MagicMock(return_value=result)
            self.computer._fetch_screen_size()
        self.computer._tool.assert_called_once_with("get_screen_size")
        self.assertEqual(self.computer.screen_size(), (1920, 1080))

    def test_fetch_screen_size_falls_back_when_tool_missing(self):
        # Tool not installed -> _tool raises -> keep the prior (configured) size.
        self.computer._tool = MagicMock(side_effect=RuntimeError("unknown tool"))
        self.computer._fetch_screen_size()
        self.assertEqual(self.computer.screen_size(), (1440, 900))

    def test_unsupported_drag_is_best_effort(self):
        self.computer.drag_and_drop(1, 2, 3, 4)
        names = [call.args[0] for call in self.computer._tool.call_args_list]
        self.assertEqual(names, ["act_mouseMove", "act_mouseMove"])


class TestMainWebfuse(unittest.TestCase):
    @patch("main.argparse.ArgumentParser")
    @patch("main.WebfuseComputer")
    @patch("main.BrowserAgent")
    def test_main_webfuse(self, mock_browser_agent, mock_webfuse_computer, mock_arg_parser):
        mock_args = MagicMock()
        mock_args.env = "webfuse"
        mock_args.query = "test_query"
        mock_args.model = "test_model"
        mock_args.initial_url = "test_url"
        mock_args.highlight_mouse = False
        mock_args.session_id = "test_session"
        mock_arg_parser.return_value.parse_args.return_value = mock_args

        import main

        main.main()

        mock_webfuse_computer.assert_called_once_with(
            screen_size=main.PLAYWRIGHT_SCREEN_SIZE,
            initial_url="test_url",
            session_id="test_session",
        )
        mock_browser_agent.assert_called_once()
        mock_browser_agent.return_value.agent_loop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
