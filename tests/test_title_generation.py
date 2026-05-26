import asyncio
import tempfile
import unittest
from pathlib import Path

from app import state
from app.db import HistoryStore
from app.realtime import maybe_generate_dialogue_title


def _run(coro):
    return asyncio.run(coro)


class TitleGenerationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "voice_agent.db"

    def tearDown(self):
        state.set_store(None)  # type: ignore[arg-type]
        state.set_debug_log(None)  # type: ignore[arg-type]
        self.tmpdir.cleanup()

    def test_first_user_message_marks_title_loading_then_saves_generated_title(self):
        async def run():
            store = await HistoryStore.create(self.db_path)
            state.set_store(store)
            try:
                conversation = await store.new()
                conversation_id = conversation["id"]

                sent: list[dict] = []

                async def fake_send(payload):
                    sent.append(payload)

                async def fake_title_func(text):
                    self.assertEqual(text, "Find me sushi near old town")
                    return "Old Town Sushi"

                await store.upsert_message(conversation_id, "user", "Find me sushi near old town")
                await maybe_generate_dialogue_title(
                    conversation_id,
                    "Find me sushi near old town",
                    fake_send,
                    title_func=fake_title_func,
                )

                saved = await store.get(conversation_id)
                self.assertEqual(saved["title"], "Old Town Sushi")
                self.assertEqual(saved["title_status"], "ready")
                self.assertEqual([e["type"] for e in sent], ["title_loading", "title_update"])
            finally:
                await store.close()
        _run(run())

    def test_title_generation_does_not_run_for_already_ready_title(self):
        async def run():
            store = await HistoryStore.create(self.db_path)
            state.set_store(store)
            try:
                conversation = await store.new()
                conversation_id = conversation["id"]
                await store.set_title(conversation_id, "Existing Title", status="ready")

                sent: list[dict] = []

                async def fake_send(payload):
                    sent.append(payload)

                async def fake_title_func(text):
                    raise AssertionError("title function should not be called")

                await maybe_generate_dialogue_title(
                    conversation_id,
                    "hello",
                    fake_send,
                    title_func=fake_title_func,
                )

                saved = await store.get(conversation_id)
                self.assertEqual(saved["title"], "Existing Title")
                self.assertEqual(sent, [])
            finally:
                await store.close()
        _run(run())


if __name__ == "__main__":
    unittest.main()
