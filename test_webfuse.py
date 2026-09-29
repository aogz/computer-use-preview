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

from PIL import Image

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

    # -- transient tool errors ----------------------------------------------

    @staticmethod
    def _result(is_error, text=""):
        item = MagicMock()
        item.type = "text"
        item.text = text
        result = MagicMock()
        result.isError = is_error
        result.content = [item]
        return result

    def _call_real_tool(self, name="act_click", **kwargs):
        # setUp stubs the _tool attribute, so go through the class to exercise
        # the real implementation.
        return WebfuseComputer._tool(self.computer, name, **kwargs)

    def test_tool_retries_a_navigation_race(self):
        reload_err = self._result(
            True, "Automation command failed: the page reloaded while the "
                  "command was running; please retry."
        )
        ok = self._result(False)
        self.computer._request = MagicMock(side_effect=[reload_err, ok])
        with patch("computers.webfuse.webfuse.time.sleep"):
            self.assertIs(self._call_real_tool(), ok)
        self.assertEqual(self.computer._request.call_count, 2)

    def test_tool_does_not_retry_a_real_failure(self):
        err = self._result(True, "Target must resolve to editable element")
        self.computer._request = MagicMock(return_value=err)
        with patch("computers.webfuse.webfuse.time.sleep"):
            with self.assertRaises(RuntimeError):
                self._call_real_tool("act_type")
        self.assertEqual(self.computer._request.call_count, 1)

    def test_tool_gives_up_on_a_persistent_transient_error(self):
        err = self._result(True, "the page reloaded while the command was running")
        self.computer._request = MagicMock(return_value=err)
        with patch("computers.webfuse.webfuse.time.sleep"):
            with self.assertRaises(RuntimeError):
                self._call_real_tool()
        self.assertEqual(self.computer._request.call_count, 4)  # 1 try + 3 retries

    # -- snapshot -> page coordinate frame ----------------------------------

    def test_to_page_frame_is_identity_without_a_known_viewport(self):
        # No get_screen_size tool -> nothing can be derived, so leave the frame
        # untouched rather than guessing.
        image = Image.new("RGB", (2268, 1268))
        self.assertIsNone(self.computer._viewport_size)
        self.assertEqual(self.computer._to_page_frame(image).size, (2268, 1268))

    def test_to_page_frame_removes_dpr_and_chrome(self):
        # Real measured session: 1815x975 viewport, 40 CSS px topbar, dpr 1.25.
        self.computer._viewport_size = (1815, 975)
        image = Image.new("RGB", (2268, 1268))
        self.assertEqual(self.computer._to_page_frame(image).size, (1815, 975))

    def test_to_page_frame_crops_chrome_from_the_top(self):
        # Page origin sits below the chrome, so the chrome rows must be the ones
        # discarded. Paint the top band distinctly and check it is gone.
        self.computer._viewport_size = (100, 100)
        image = Image.new("RGB", (200, 300), color=(0, 0, 0))
        # dpr = 200/100 = 2, so chrome = 300 - 100*2 = 100px at the top.
        for y in range(100):
            for x in range(200):
                image.putpixel((x, y), (255, 0, 0))
        out = self.computer._to_page_frame(image)
        self.assertEqual(out.size, (100, 100))
        self.assertEqual(out.getpixel((50, 2)), (0, 0, 0))

    def test_chrome_tracks_the_viewport_at_a_fixed_snapshot_size(self):
        # Opening a second tab shows the session UI topbar, which shrinks the
        # page viewport WITHOUT changing the snapshot dimensions. The crop has
        # to follow the viewport, not the snapshot size.
        def frame_with_red_top_band(rows):
            image = Image.new("RGB", (2268, 1268), color=(0, 0, 0))
            for y in range(rows):
                for x in range(0, 2268, 4):  # sparse is enough to tint the band
                    for xx in range(x, min(x + 4, 2268)):
                        image.putpixel((xx, y), (255, 0, 0))
            return image

        # No topbar: viewport fills the frame, so nothing may be cropped.
        self.computer._viewport_size = (1815, 1015)
        out = self.computer._to_page_frame(frame_with_red_top_band(50))
        self.assertEqual(out.size, (1815, 1015))
        self.assertGreater(out.getpixel((900, 10))[0], 100, "band must survive")

        # Topbar present at the very same snapshot size: 50px must come off.
        self.computer._viewport_size = (1815, 975)
        out = self.computer._to_page_frame(frame_with_red_top_band(50))
        self.assertEqual(out.size, (1815, 975))
        self.assertLess(out.getpixel((900, 10))[0], 100, "band must be cropped")

    def test_fetch_screen_size_stops_probing_a_missing_tool(self):
        self.computer._tool = MagicMock(side_effect=RuntimeError("unknown tool"))
        self.computer._fetch_screen_size()
        self.computer._fetch_screen_size()
        self.computer._fetch_screen_size()
        self.assertEqual(self.computer._tool.call_count, 1)

    def test_to_page_frame_scales_when_there_is_no_chrome(self):
        self.computer._viewport_size = (1000, 500)
        image = Image.new("RGB", (2000, 1000))
        self.assertEqual(self.computer._to_page_frame(image).size, (1000, 500))

    def test_to_page_frame_ignores_absurd_chrome_height(self):
        # A bogus viewport reading must not crop the page away entirely.
        self.computer._viewport_size = (100, 10)
        image = Image.new("RGB", (100, 300), color=(1, 2, 3))
        out = self.computer._to_page_frame(image)
        self.assertEqual(out.size, (100, 10))
        # Resized from the full frame, not from a sliver above the page.
        self.assertEqual(out.getpixel((50, 5)), (1, 2, 3))

    # -- extra (non-vision) tools -------------------------------------------

    def _extra(self, name):
        return {fn.__name__: fn for fn in self.computer.extra_functions()}[name]

    def test_extra_functions_exposed(self):
        names = sorted(fn.__name__ for fn in self.computer.extra_functions())
        self.assertEqual(
            names,
            [
                "click_element",
                "inspect_accessibility_tree",
                "inspect_dom",
                "read_selected_text",
                "select_option",
                "select_text",
                "type_into_element",
            ],
        )

    def test_every_extra_function_is_documented(self):
        # The docstring IS the instruction the model gets, so an undocumented
        # tool is an unusable one.
        for fn in self.computer.extra_functions():
            self.assertTrue((fn.__doc__ or "").strip(), fn.__name__)

    def test_inspect_dom_requests_webfuse_ids(self):
        with patch.object(WebfuseComputer, "_text", return_value="<dom/>"):
            out = self._extra("inspect_dom")(interactive_only=False, root="#main")
        name, kwargs = (
            self.computer._tool.call_args.args[0],
            self.computer._tool.call_args.kwargs,
        )
        self.assertEqual(name, "see_domSnapshot")
        self.assertTrue(kwargs["options"]["webfuseIDs"])
        self.assertFalse(kwargs["options"]["interactiveOnly"])
        self.assertEqual(kwargs["options"]["root"], "#main")
        self.assertEqual(out, {"dom": "<dom/>"})

    def test_click_element_targets_by_id_and_returns_state(self):
        out = self._extra("click_element")("wf-42")
        self.computer._tool.assert_called_once_with(
            "act_click", target="wf-42", options={"waitForTarget": True}
        )
        self.assertIn("screenshot", out)
        self.assertIn("url", out)

    def test_type_into_element_presses_enter_on_the_same_target(self):
        self._extra("type_into_element")("wf-9", "hi", press_enter=True)
        calls = self.computer._tool.call_args_list
        self.assertEqual([c.args[0] for c in calls], ["act_type", "act_keyPress"])
        self.assertEqual(calls[0].kwargs["target"], "wf-9")
        self.assertEqual(calls[1].kwargs["target"], "wf-9")
        self.assertEqual(calls[1].kwargs["key"], "Enter")

    def test_select_option_uses_act_select(self):
        self._extra("select_option")("select#country", "de")
        self.computer._tool.assert_called_once_with(
            "act_select",
            target="select#country",
            value="de",
            options={"waitForTarget": True},
        )

    def test_read_selected_text(self):
        with patch.object(WebfuseComputer, "_text", return_value="highlighted"):
            out = self._extra("read_selected_text")()
        self.assertEqual(out, {"selected_text": "highlighted"})
        self.assertEqual(self.computer._tool.call_args.args[0], "see_textSelection")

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
