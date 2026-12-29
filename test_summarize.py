import io
import json
import unittest
import urllib.error
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

import summarize

SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <yt:videoId>newest123</yt:videoId>
    <title>Newest Video</title>
  </entry>
  <entry>
    <yt:videoId>oldest456</yt:videoId>
    <title>Oldest Video</title>
  </entry>
</feed>
"""


def make_response(data: bytes) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = data
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def make_http_error(code: int, msg: str = "Error") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://www.youtube.com/feeds/videos.xml?channel_id=UC123",
        code=code,
        msg=msg,
        hdrs=None,
        fp=None,
    )


class TestFetchRssEntries(unittest.TestCase):
    @patch("summarize.urllib.request.urlopen")
    def test_returns_entries_oldest_first(self, mock_urlopen: MagicMock) -> None:
        mock_urlopen.return_value = make_response(SAMPLE_RSS)

        entries = summarize.fetch_rss_entries("UC123")

        self.assertEqual(
            entries,
            [
                {
                    "id": "oldest456",
                    "title": "Oldest Video",
                    "url": "https://www.youtube.com/watch?v=oldest456",
                },
                {
                    "id": "newest123",
                    "title": "Newest Video",
                    "url": "https://www.youtube.com/watch?v=newest123",
                },
            ],
        )
        self.assertEqual(mock_urlopen.call_count, 1)

    @patch("summarize.time.sleep")
    @patch("summarize.urllib.request.urlopen")
    def test_retries_transient_503_then_succeeds(
        self, mock_urlopen: MagicMock, mock_sleep: MagicMock
    ) -> None:
        mock_urlopen.side_effect = [
            make_http_error(503, "Service Unavailable"),
            make_http_error(503, "Service Unavailable"),
            make_response(SAMPLE_RSS),
        ]

        entries = summarize.fetch_rss_entries("UC123", max_attempts=3, base_delay=5.0)

        self.assertEqual(len(entries), 2)
        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual(mock_sleep.call_args_list, [((5.0,),), ((10.0,),)])

    @patch("summarize.time.sleep")
    @patch("summarize.urllib.request.urlopen")
    def test_retries_url_error_then_succeeds(
        self, mock_urlopen: MagicMock, mock_sleep: MagicMock
    ) -> None:
        mock_urlopen.side_effect = [
            urllib.error.URLError("temporary failure"),
            make_response(SAMPLE_RSS),
        ]

        entries = summarize.fetch_rss_entries("UC123", max_attempts=3, base_delay=2.0)

        self.assertEqual(len(entries), 2)
        self.assertEqual(mock_urlopen.call_count, 2)
        mock_sleep.assert_called_once_with(2.0)

    @patch("summarize.time.sleep")
    @patch("summarize.urllib.request.urlopen")
    def test_does_not_retry_404(
        self, mock_urlopen: MagicMock, mock_sleep: MagicMock
    ) -> None:
        mock_urlopen.side_effect = make_http_error(404, "Not Found")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            summarize.fetch_rss_entries("UC123", max_attempts=3, base_delay=5.0)

        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(mock_urlopen.call_count, 1)
        mock_sleep.assert_not_called()

    @patch("summarize.time.sleep")
    @patch("summarize.urllib.request.urlopen")
    def test_raises_after_exhausting_retries(
        self, mock_urlopen: MagicMock, mock_sleep: MagicMock
    ) -> None:
        mock_urlopen.side_effect = make_http_error(503, "Service Unavailable")

        with self.assertRaises(urllib.error.HTTPError) as ctx:
            summarize.fetch_rss_entries("UC123", max_attempts=3, base_delay=5.0)

        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(mock_urlopen.call_count, 3)
        self.assertEqual(mock_sleep.call_args_list, [((5.0,),), ((10.0,),)])


class TestMainRssFailure(unittest.TestCase):
    @patch("summarize.save_seen_videos")
    @patch("summarize.fetch_rss_entries")
    @patch("summarize.load_seen_videos", return_value={"UC123": ["already_seen"]})
    @patch("summarize.load_dotenv")
    @patch(
        "summarize.os.environ",
        {
            "YOUTUBE_CHANNEL_ID": "UC123",
            "GEMINI_API_KEY": "fake-key",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/fake",
        },
    )
    @patch("sys.argv", ["summarize.py"])
    def test_main_exits_cleanly_on_rss_failure(
        self,
        _mock_dotenv: MagicMock,
        _mock_load_seen: MagicMock,
        mock_fetch_rss: MagicMock,
        mock_save_seen: MagicMock,
    ) -> None:
        mock_fetch_rss.side_effect = make_http_error(503, "Service Unavailable")

        buf = io.StringIO()
        with redirect_stdout(buf):
            summarize.main()

        self.assertIn("Failed to fetch RSS feed for UC123 after retries", buf.getvalue())
        mock_save_seen.assert_not_called()


class TestMultiChannel(unittest.TestCase):
    @patch(
        "summarize.os.environ",
        {
            "YOUTUBE_CHANNEL_ID": "UC1",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1",
            "YOUTUBE_CHANNEL_ID_2": "UC2",
            "DISCORD_WEBHOOK_URL_2": "https://discord.com/api/webhooks/2",
        },
    )
    def test_load_channels_reads_numbered_pairs(self) -> None:
        self.assertEqual(
            summarize.load_channels(),
            [
                ("UC1", "https://discord.com/api/webhooks/1"),
                ("UC2", "https://discord.com/api/webhooks/2"),
            ],
        )

    @patch(
        "summarize.os.environ",
        {
            "YOUTUBE_CHANNEL_ID": "UC1",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1",
            "YOUTUBE_CHANNEL_ID_2": "UC2",
        },
    )
    def test_load_channels_requires_matching_webhook(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            summarize.load_channels()
        self.assertIn("DISCORD_WEBHOOK_URL_2", str(ctx.exception))

    def test_load_seen_videos_migrates_legacy_list(self) -> None:
        with (
            patch("summarize.os.path.exists", return_value=True),
            patch("builtins.open", return_value=io.StringIO('["old1", "old2"]')),
        ):
            migrated = summarize.load_seen_videos("UC1")
        self.assertEqual(migrated, {"UC1": ["old1", "old2"]})

    @patch("summarize.save_seen_videos")
    @patch("summarize.send_discord_message")
    @patch("summarize.summarize_video", return_value="summary text")
    @patch("summarize.fetch_rss_entries")
    @patch("summarize.load_seen_videos", return_value={"UC1": ["vid_old"]})
    @patch("summarize.load_dotenv")
    @patch(
        "summarize.os.environ",
        {
            "YOUTUBE_CHANNEL_ID": "UC1",
            "DISCORD_WEBHOOK_URL": "https://discord.com/api/webhooks/1",
            "YOUTUBE_CHANNEL_ID_2": "UC2",
            "DISCORD_WEBHOOK_URL_2": "https://discord.com/api/webhooks/2",
            "GEMINI_API_KEY": "fake-key",
        },
    )
    @patch("sys.argv", ["summarize.py"])
    def test_main_summarizes_new_and_seeds_second_channel(
        self,
        _mock_dotenv: MagicMock,
        _mock_load_seen: MagicMock,
        mock_fetch_rss: MagicMock,
        mock_summarize: MagicMock,
        mock_discord: MagicMock,
        mock_save_seen: MagicMock,
    ) -> None:
        mock_fetch_rss.side_effect = [
            [
                {"id": "vid_old", "title": "Old", "url": "https://youtube.com/watch?v=vid_old"},
                {"id": "vid_new", "title": "New", "url": "https://youtube.com/watch?v=vid_new"},
            ],
            [
                {"id": "c2_v1", "title": "C2 Old", "url": "https://youtube.com/watch?v=c2_v1"},
            ],
        ]

        summarize.main()

        mock_summarize.assert_called_once_with(
            "https://youtube.com/watch?v=vid_new", "fake-key", model=None
        )
        mock_discord.assert_called_once_with(
            "New",
            "https://youtube.com/watch?v=vid_new",
            "summary text",
            "https://discord.com/api/webhooks/1",
        )
        self.assertEqual(mock_save_seen.call_count, 2)
        final_state = mock_save_seen.call_args.args[0]
        self.assertEqual(final_state, {"UC1": ["vid_old", "vid_new"], "UC2": ["c2_v1"]})


class TestDiscordChunking(unittest.TestCase):
    def test_short_text_single_chunk(self) -> None:
        self.assertEqual(summarize.split_for_discord("hello", max_len=100), ["hello"])

    def test_splits_on_newline_boundaries_without_losing_lines(self) -> None:
        lines = [f"- Player {i}: reason" for i in range(10)]
        text = "\n".join(lines)

        chunks = summarize.split_for_discord(text, max_len=55)

        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 55)
        self.assertEqual("\n".join(chunks), text)

    def test_hard_splits_oversized_single_line(self) -> None:
        text = "x" * 120
        chunks = summarize.split_for_discord(text, max_len=50)
        self.assertEqual([len(c) for c in chunks], [50, 50, 20])

    @patch("summarize.urllib.request.urlopen")
    def test_send_discord_message_posts_multiple_parts(
        self, mock_urlopen: MagicMock
    ) -> None:
        resp = MagicMock()
        resp.status = 204
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        mock_urlopen.return_value = resp

        long_summary = "\n".join([f"- **[ADD] Player {i}** — *Reason text here*" for i in range(120)])
        summarize.send_discord_message(
            "Big Recap", "https://youtube.com/watch?v=abc", long_summary, "https://discord.com/api/webhooks/test"
        )

        self.assertEqual(mock_urlopen.call_count, 2)
        first_payload = json.loads(mock_urlopen.call_args_list[0].args[0].data.decode("utf-8"))
        second_payload = json.loads(mock_urlopen.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertEqual(first_payload["embeds"][0]["title"], "Big Recap (Part 1/2)")
        self.assertEqual(second_payload["embeds"][0]["title"], "Big Recap (Part 2/2)")
        self.assertLessEqual(len(first_payload["embeds"][0]["description"]), 3900)
        self.assertLessEqual(len(second_payload["embeds"][0]["description"]), 3900)


if __name__ == "__main__":
    unittest.main()
