# -*- coding: utf-8 -*-
"""Tests for attachment store persistence and public hydration."""

import tempfile
from pathlib import Path
from unittest.async_case import IsolatedAsyncioTestCase

from agentscope.app._service._attachment_store import AttachmentStore
from agentscope.message import AssistantMsg, DataBlock, URLSource


class AttachmentStoreTest(IsolatedAsyncioTestCase):
    """Verify attachment storage deduplicates repeated local-file persistence."""

    async def test_repeated_local_file_persistence_reuses_existing_attachment(self) -> None:
        """Persisting the same local file for one message should not duplicate files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            local_file = Path(tmpdir) / "retdata-home.png"
            local_file.write_bytes(b"fake-image-payload")
            store = AttachmentStore(root_dir=str(Path(tmpdir) / ".attachments"))
            message = AssistantMsg(
                name="Friday",
                id="message-1",
                content=[
                    DataBlock(
                        name="retdata-home.png",
                        source=URLSource(
                            url=local_file.as_uri(),
                            media_type="image/png",
                        ),
                    ),
                ],
            )

            first = await store.persist_message_attachments(
                message,
                session_id="session-1",
            )
            with self.assertLogs(
                "agentscope.app._service._attachment_store",
                level="WARNING",
            ) as captured_logs:
                second = await store.persist_message_attachments(
                    message,
                    session_id="session-1",
                )

            first_block = first.content[0]
            second_block = second.content[0]
            assert isinstance(first_block, DataBlock)
            assert isinstance(second_block, DataBlock)
            self.assertEqual(
                str(first_block.source.url),
                "attachment://session-1/message-1/retdata-home.png",
            )
            self.assertEqual(
                str(second_block.source.url),
                str(first_block.source.url),
            )

            attachment_dir = Path(tmpdir) / ".attachments" / "session-1" / "attachments" / "message-1"
            self.assertEqual(
                sorted(path.name for path in attachment_dir.iterdir()),
                ["retdata-home.png"],
            )
            self.assertEqual(len(captured_logs.records), 1)
            self.assertIn(
                "Reused existing attachment during persistence fallback",
                captured_logs.records[0].getMessage(),
            )
            self.assertEqual(
                captured_logs.records[0].session_id,
                "session-1",
            )
            self.assertEqual(
                captured_logs.records[0].message_id,
                "message-1",
            )
            self.assertEqual(
                captured_logs.records[0].source_kind,
                "local_file",
            )
            self.assertEqual(
                captured_logs.records[0].preferred_name,
                "retdata-home.png",
            )
            self.assertEqual(
                captured_logs.records[0].reused_name,
                "retdata-home.png",
            )
