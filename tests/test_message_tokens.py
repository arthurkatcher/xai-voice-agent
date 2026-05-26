import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from app.db import HistoryStore
from app.debug_log import DebugLogger
from app.utils import extract_usage_details


def _run(coro):
    return asyncio.run(coro)


class DebugLoggerJsonlTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.jsonl_path = Path(self.tmpdir.name) / "debug_events.jsonl"

    def tearDown(self):
        self.tmpdir.cleanup()

    def _count_lines(self) -> int:
        if not self.jsonl_path.exists():
            return 0
        with self.jsonl_path.open("r", encoding="utf-8") as f:
            return sum(1 for _ in f)

    def test_io_events_dropped_by_default(self):
        async def run():
            logger = DebugLogger(self.jsonl_path, log_io_events=False)
            event_id = await logger.write(
                conversation_id="conv",
                message_id="",
                direction="browser->server",
                event_type="user_transcript",
                payload={"text": "hi"},
                io=True,
            )
            await logger.close()
            self.assertIsNone(event_id)
        _run(run())
        self.assertEqual(self._count_lines(), 0)

    def test_io_events_persisted_when_enabled(self):
        async def run():
            logger = DebugLogger(self.jsonl_path, log_io_events=True)
            event_id = await logger.write(
                conversation_id="conv",
                message_id="",
                direction="server->browser",
                event_type="assistant_delta",
                payload={"text": "hello"},
                io=True,
            )
            await logger.close()
            self.assertIsNotNone(event_id)
        _run(run())
        self.assertEqual(self._count_lines(), 1)

    def test_verbose_audio_events_dropped_even_when_io_enabled(self):
        async def run():
            logger = DebugLogger(self.jsonl_path, log_io_events=True, log_full_audio=False)
            event_id = await logger.write(
                conversation_id="conv",
                message_id="",
                direction="browser->server",
                event_type="input_audio_buffer.append",
                payload={"audio": "AAAA"},
            )
            await logger.close()
            self.assertIsNone(event_id)
        _run(run())
        self.assertEqual(self._count_lines(), 0)

    def test_non_io_events_always_persisted(self):
        async def run():
            logger = DebugLogger(self.jsonl_path, log_io_events=False)
            event_id = await logger.write(
                conversation_id="conv",
                message_id="msg_1",
                direction="server",
                event_type="message_saved",
                payload={"role": "user", "text_chars": 5},
            )
            await logger.close()
            self.assertIsNotNone(event_id)
        _run(run())
        self.assertEqual(self._count_lines(), 1)
        record = json.loads(self.jsonl_path.read_text().splitlines()[0])
        self.assertEqual(record["event_type"], "message_saved")
        self.assertEqual(record["message_id"], "msg_1")


class HistoryStoreUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "voice_agent.db"

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_response_usage_is_saved_on_conversation_and_messages(self):
        async def run():
            store = await HistoryStore.create(self.db_path)
            try:
                conversation = await store.new()
                conversation_id = conversation["id"]

                user_message = await store.upsert_message(
                    conversation_id, "user", "count these input tokens"
                )
                assistant_message = await store.upsert_message(
                    conversation_id,
                    "assistant",
                    "these are output tokens",
                    replace_same_role=False,
                )

                result = await store.add_usage(
                    conversation_id,
                    {"input_tokens": 5, "output_tokens": 7, "total_tokens": 12},
                    "resp_tokens_1",
                    user_message_id=user_message["id"],
                    assistant_message_id=assistant_message["id"],
                )

                self.assertEqual(result["usage"], {
                    "input_tokens": 5,
                    "output_tokens": 7,
                    "total_tokens": 12,
                })
                self.assertNotIn(user_message["id"], result["message_usage"])
                self.assertEqual(result["message_usage"][assistant_message["id"]]["input_tokens"], 5)
                self.assertEqual(result["message_usage"][assistant_message["id"]]["input_tokens_estimated"], 0)
                self.assertEqual(result["message_usage"][assistant_message["id"]]["output_tokens"], 7)
                self.assertEqual(result["usage_details"], {"cached_tokens": 0})

                saved = await store.get(conversation_id)
                saved_messages = {m["id"]: m for m in saved["messages"]}
                self.assertEqual(saved["usage"]["output_tokens"], 7)
                self.assertEqual(saved_messages[user_message["id"]]["input_tokens"], 5)
                self.assertEqual(saved_messages[user_message["id"]]["input_tokens_estimated"], 0)
                self.assertEqual(saved_messages[user_message["id"]]["total_tokens"], 5)
                self.assertEqual(saved_messages[assistant_message["id"]]["input_tokens"], 5)
                self.assertEqual(saved_messages[assistant_message["id"]]["output_tokens"], 7)
                self.assertEqual(saved_messages[assistant_message["id"]]["total_tokens"], 12)
            finally:
                await store.close()
        _run(run())

    def test_usage_details_extract_cache_and_cost_fields(self):
        details = extract_usage_details({
            "input_tokens": 20,
            "output_tokens": 3,
            "total_tokens": 23,
            "input_tokens_details": {"cached_tokens": 11, "audio_tokens": 4},
            "output_tokens_details": {"reasoning_tokens": 2},
            "cost_in_usd_ticks": 12345,
        })
        self.assertEqual(details["cached_tokens"], 11)
        self.assertEqual(details["cost_in_usd_ticks"], 12345)
        self.assertEqual(details["cost_usd"], 0.0000012345)
        self.assertEqual(details["input_tokens_details"]["audio_tokens"], 4)

    def test_existing_unassigned_input_tokens_are_backfilled_to_user_messages(self):
        async def run():
            store = await HistoryStore.create(self.db_path)
            try:
                conversation = await store.new()
                conversation_id = conversation["id"]
                first_user = await store.upsert_message(conversation_id, "user", "short prompt")
                await store.upsert_message(
                    conversation_id, "assistant", "first answer", replace_same_role=False
                )
                second_user = await store.upsert_message(
                    conversation_id,
                    "user",
                    "a much longer second prompt that should receive more of the backfill",
                    replace_same_role=False,
                )
                await store.conn.execute(
                    "UPDATE conversations SET input_tokens = ?, total_tokens = ? WHERE id = ?",
                    (100, 100, conversation_id),
                )
            finally:
                await store.close()

            repaired = await HistoryStore.create(self.db_path)
            try:
                saved = await repaired.get(conversation_id)
            finally:
                await repaired.close()

            saved_messages = {m["id"]: m for m in saved["messages"]}
            self.assertEqual(
                saved_messages[first_user["id"]]["input_tokens"]
                + saved_messages[second_user["id"]]["input_tokens"],
                100,
            )
            self.assertGreater(
                saved_messages[second_user["id"]]["input_tokens"],
                saved_messages[first_user["id"]]["input_tokens"],
            )
            self.assertEqual(saved_messages[first_user["id"]]["input_tokens_estimated"], 1)
            self.assertEqual(saved_messages[second_user["id"]]["input_tokens_estimated"], 1)
        _run(run())


if __name__ == "__main__":
    unittest.main()
