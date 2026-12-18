import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import assistant
import server


class RouterGuardAssistantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_patch = patch.object(server, "DB_PATH", Path(self.temp.name) / "assistant.sqlite3")
        self.db_patch.start()
        server.initialize()

    def tearDown(self):
        self.db_patch.stop()
        self.temp.cleanup()

    @staticmethod
    def embeddings(config, texts):
        vectors = []
        for text in texts:
            value = text.lower()
            vectors.append([1.0, float("dns" in value), float("ping" in value)])
        return vectors

    def test_chunking_overlap_and_html_cleanup(self):
        text = "a " * 2000
        chunks = assistant.chunk_text(text, size=300, overlap=40)
        self.assertGreater(len(chunks), 1)
        self.assertIn(chunks[0][-30:], chunks[1])
        _, plain = assistant._clean_source("guide.html", "<h1>DNS guide</h1><script>ignore this</script><p>" + "Useful text " * 8 + "</p>")
        self.assertIn("DNS guide", plain)
        self.assertNotIn("ignore this", plain)

    def test_ingest_search_and_delete_document(self):
        content = "DNS troubleshooting guide. " + ("Check resolver configuration and compare independent IP connectivity. " * 35)
        result = assistant.ingest_document(server.connect, "dns-guide.md", content, embed_fn=self.embeddings)
        self.assertGreater(result["chunks"], 1)
        matches = assistant.search_documents(server.connect, "DNS resolver troubleshooting", embed_fn=self.embeddings)
        self.assertEqual(matches[0]["title"], "dns-guide.md")
        self.assertTrue(assistant.delete_document(server.connect, result["id"]))
        self.assertEqual(assistant.list_documents(server.connect), [])

    def test_chat_combines_documents_and_actual_structured_records(self):
        content = "DNS troubleshooting guide. " + ("Check resolver configuration and compare independent IP connectivity. " * 20)
        assistant.ingest_document(server.connect, "dns-guide.md", content, embed_fn=self.embeddings)
        with server.connect() as db:
            target = dict(db.execute("SELECT * FROM targets WHERE type='ip' LIMIT 1").fetchone())
        server.record(target, server.now(), True, 12.5, None)
        tags = {"models": [{"name": assistant.DEFAULT_CHAT_MODEL}, {"name": assistant.DEFAULT_EMBED_MODEL}]}
        captured = {}

        def chat(config, system, prompt):
            captured["prompt"] = prompt
            captured["system"] = system
            return "The latest probe succeeded [O1]. Check resolver configuration [D1]."

        with patch.object(assistant, "_request_json", return_value=tags):
            result = assistant.answer(server.connect, [{"role": "user", "content": "How is the Cloudflare public endpoint doing and what about DNS?"}], embed_fn=self.embeddings, chat_fn=chat)
        self.assertIn("[D1]", captured["prompt"])
        self.assertIn("success, latency 12.5 ms", captured["prompt"])
        self.assertTrue(any(source["type"] == "operations" for source in result["sources"]))
        self.assertTrue(any(source["type"] == "document" for source in result["sources"]))

    def test_missing_local_model_returns_clear_error(self):
        with patch.object(assistant, "_request_json", side_effect=assistant.AssistantError("Ollama is unavailable at the configured local address.")):
            with self.assertRaisesRegex(assistant.AssistantError, "Ollama is unavailable"):
                assistant.answer(server.connect, [{"role": "user", "content": "What happened?"}], embed_fn=self.embeddings)

    def test_document_extension_validation(self):
        with self.assertRaises(assistant.AssistantError):
            assistant._clean_source("bad.pdf", "Readable document text " * 5)


if __name__ == "__main__":
    unittest.main()
