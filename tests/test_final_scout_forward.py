from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import interactions as ipy

from elo_bot.core.finals import FINAL_DISTRICTS
from tests._match_commands_case import MatchCommandsCase


class TestFinalScoutForward(MatchCommandsCase):
    async def test_forward_rechecks_access_and_requires_all_seven_views(self):
        bases = [SimpleNamespace(image=f"https://example.test/{i}", scout_view=True) for i in range(6)]
        match = SimpleNamespace(
            thread="777", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id="123"), SimpleNamespace(user_id="456", bases=bases)])
        for side, opens in ((1, 0), (0, None), (0, 0)):
            with self.subTest(side=side, opens=opens):
                ctx = MagicMock()
                ctx.custom_id = f"finalscout|123|0123456789abcdef01234567|forward|{side}"
                ctx.author.id = 123
                ctx.author.has_role.return_value = False
                ctx.author.send = AsyncMock()
                ctx.channel.id = 777
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock()
                match.final_scouting_paused_sides = []
                with (patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
                      patch("elo_bot.extensions.match.bases.EloFinal.get", AsyncMock(return_value=None)),
                      patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
                      patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=opens),
                      patch("elo_bot.extensions.match.bases.download_file", new_callable=AsyncMock) as download):
                    await self.cog.final_scout_forward.callback.func(self.cog, ctx)
                ctx.author.send.assert_not_awaited()
                download.assert_not_awaited()
                self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])

    async def test_forward_failure_never_reports_success_or_leaves_files(self):
        bases = [SimpleNamespace(image=f"https://example.test/{i}", scout_view=True) for i in range(7)]
        match = SimpleNamespace(
            thread="777", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id="123"), SimpleNamespace(user_id="456", bases=bases)])
        for failure in ("download", "upload", "oversized", "rejected_size"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory:
                ctx = MagicMock()
                ctx.custom_id = "finalscout|123|0123456789abcdef01234567|forward|0"
                ctx.author.id = 123
                ctx.author.has_role.return_value = False
                ctx.author.send = AsyncMock()
                if failure in ("upload", "rejected_size"):
                    ctx.author.send.side_effect = ipy.errors.HTTPException(
                        MagicMock(status=413 if failure == "rejected_size" else 500, reason="Upload failed"))
                ctx.channel.id = 777
                ctx.defer = AsyncMock()
                ctx.send = AsyncMock()

                async def download(url, filename):
                    if failure == "oversized" and url.endswith("/2"):
                        with open(filename, "wb") as file:
                            file.truncate(20 * 1024 * 1024 + 1)
                        return True
                    Path(filename).write_bytes(b"image")
                    return failure != "download" or not url.endswith("/2")

                with (patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
                      patch("elo_bot.extensions.match.bases.EloFinal.get", AsyncMock(return_value=None)),
                      patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
                      patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=0),
                      patch("elo_bot.extensions.match.bases.download_file", side_effect=download),
                      patch("tempfile.tempdir", directory)):
                    await self.cog.final_scout_forward.callback.func(self.cog, ctx)
                self.assertEqual(list(Path(directory).iterdir()), [])
                self.assertNotIn("https://example.test/", ctx.send.await_args.args[0])
                self.assertNotIn("sent to your DMs", ctx.send.await_args.args[0])
                if failure in ("download", "oversized"):
                    ctx.author.send.assert_not_awaited()
                if failure in ("oversized", "rejected_size"):
                    self.assertIn("too large", ctx.send.await_args.args[0])

    async def test_forward_accepts_an_image_at_the_default_size_limit(self):
        bases = [SimpleNamespace(image=f"https://example.test/{i}", scout_view=True) for i in range(7)]
        match = SimpleNamespace(
            thread="777", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id="123"), SimpleNamespace(user_id="456", bases=bases)])
        ctx = MagicMock()
        ctx.custom_id = "finalscout|123|0123456789abcdef01234567|forward|0"
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.author.send = AsyncMock()
        ctx.channel.id = 777
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        async def download(url, filename):
            with open(filename, "wb") as file:
                file.truncate(20 * 1024 * 1024 if url.endswith("/0") else 1)
            return True

        with (patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
              patch("elo_bot.extensions.match.bases.EloFinal.get", AsyncMock(return_value=None)),
              patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
              patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=0),
              patch("elo_bot.extensions.match.bases.download_file", side_effect=download)):
            await self.cog.final_scout_forward.callback.func(self.cog, ctx)

        self.assertEqual(len(ctx.author.send.await_args.kwargs["files"]), 7)
        self.assertIn("sent to your DMs", ctx.send.await_args.args[0])

    async def test_forward_can_retry_after_discord_rejects_upload_size(self):
        bases = [SimpleNamespace(image=f"https://example.test/{i}", scout_view=True) for i in range(7)]
        match = SimpleNamespace(
            thread="777", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id="123"), SimpleNamespace(user_id="456", bases=bases)])
        ctx = MagicMock()
        ctx.custom_id = "finalscout|123|0123456789abcdef01234567|forward|0"
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.author.send = AsyncMock(side_effect=[
            ipy.errors.HTTPException(MagicMock(status=413, reason="Too large")), None])
        ctx.channel.id = 777
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        async def download(url, filename):
            Path(filename).write_bytes(b"image")
            return True

        with (TemporaryDirectory() as directory,
              patch("tempfile.tempdir", directory),
              patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
              patch("elo_bot.extensions.match.bases.EloFinal.get", AsyncMock(return_value=None)),
              patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
              patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=0),
              patch("elo_bot.extensions.match.bases.download_file", side_effect=download)):
            await self.cog.final_scout_forward.callback.func(self.cog, ctx)
            self.assertIn("too large", ctx.send.await_args.args[0])
            self.assertEqual(list(Path(directory).iterdir()), [])
            await self.cog.final_scout_forward.callback.func(self.cog, ctx)
            self.assertEqual(list(Path(directory).iterdir()), [])

        self.assertEqual(ctx.author.send.await_count, 2)
        self.assertIn("sent to your DMs", ctx.send.await_args.args[0])

    async def test_forward_sends_all_district_files_and_cleans_up(self):
        bases = [SimpleNamespace(image=f"https://example.test/{i}", scout_view=True) for i in range(7)]
        match = SimpleNamespace(
            thread="777", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id="123"), SimpleNamespace(user_id="456", bases=bases)])
        ctx = MagicMock()
        ctx.custom_id = "finalscout|123|0123456789abcdef01234567|forward|0"
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.author.send = AsyncMock()
        ctx.channel.id = 777
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()
        downloaded = []
        uploaded = []
        embeds = []
        messages = []

        async def download(url, filename):
            downloaded.append(Path(filename))
            Path(filename).write_bytes(url.encode())
            return True

        async def send(*args, **kwargs):
            uploaded.extend((file.file_name, Path(file.file).read_bytes()) for file in kwargs.get("files", []))
            embeds.extend(kwargs.get("embeds", []))
            messages.append(args[0])

        ctx.author.send.side_effect = send
        with (patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
              patch("elo_bot.extensions.match.bases.EloFinal.get", AsyncMock(return_value=None)),
              patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
              patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=0),
              patch("elo_bot.extensions.match.bases.download_file", side_effect=download)):
            await self.cog.final_scout_forward.callback.func(self.cog, ctx)

        self.assertEqual(len(uploaded), 7)
        self.assertEqual([content for _, content in uploaded], [base.image.encode() for base in bases])
        for district, (filename, _) in zip(FINAL_DISTRICTS, uploaded, strict=True):
            self.assertIn(district.replace(" ", "_").replace("'", "").lower(), filename.lower())
        self.assertEqual(embeds, [])
        self.assertTrue(all(district in messages[0] for district in FINAL_DISTRICTS))
        self.assertTrue(all(not path.exists() for path in downloaded))

    async def test_forward_does_not_disclose_links_when_dms_are_forbidden(self):
        bases = [SimpleNamespace(image=f"https://example.test/{i}", scout_view=True) for i in range(7)]
        match = SimpleNamespace(
            thread="777", final_superseded=False, final_id="0123456789abcdef01234567",
            participants=[SimpleNamespace(user_id="123"), SimpleNamespace(user_id="456", bases=bases)])
        ctx = MagicMock()
        ctx.custom_id = "finalscout|123|0123456789abcdef01234567|forward|0"
        ctx.author.id = 123
        ctx.author.has_role.return_value = False
        ctx.author.send = AsyncMock(side_effect=ipy.errors.Forbidden(MagicMock(status=403, reason="Forbidden")))
        ctx.channel.id = 777
        ctx.defer = AsyncMock()
        ctx.send = AsyncMock()

        async def download(url, filename):
            Path(filename).write_bytes(b"image")
            return True

        with (patch("elo_bot.extensions.match.bases.Match.get", AsyncMock(return_value=match)),
              patch("elo_bot.extensions.match.bases.EloFinal.get", AsyncMock(return_value=None)),
              patch("elo_bot.extensions.match.bases.is_final_match", return_value=True),
              patch("elo_bot.extensions.match.bases.scout_opens_at", return_value=0),
              patch("elo_bot.extensions.match.bases.download_file", side_effect=download),
              TemporaryDirectory() as directory,
              patch("tempfile.tempdir", directory)):
            await self.cog.final_scout_forward.callback.func(self.cog, ctx)
            self.assertEqual(list(Path(directory).iterdir()), [])

        response = ctx.send.await_args.args[0]
        self.assertNotIn("https://example.test/", response)
        self.assertIn("DM", response)
        self.assertTrue(ctx.send.await_args.kwargs["ephemeral"])
