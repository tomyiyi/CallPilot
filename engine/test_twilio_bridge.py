import unittest
import xml.etree.ElementTree as ET

from aiohttp.test_utils import AioHTTPTestCase, unittest_run_loop

from twilio_bridge import build_twiml, create_app


async def _fake_llm(messages):
    last = messages[-1]["content"]
    if "goodbye" in last.lower():
        return "Thanks for calling, goodbye! [END_CALL]"
    return f"Mock reply to: {last}"


class TestTwilioBridge(AioHTTPTestCase):
    async def get_application(self):
        return create_app(public_url="https://demo.example.com", llm_fn=_fake_llm)

    @unittest_run_loop
    async def test_health(self):
        resp = await self.client.get("/health")
        self.assertEqual(resp.status, 200)
        data = await resp.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["mode"], "conversation_relay")

    @unittest_run_loop
    async def test_twiml_valid_xml(self):
        resp = await self.client.post("/twiml")
        self.assertEqual(resp.status, 200)
        text = await resp.text()
        root = ET.fromstring(text)
        relay = root.find("./Connect/ConversationRelay")
        self.assertIsNotNone(relay)
        self.assertEqual(relay.attrib["url"], "wss://demo.example.com/ws/relay")

    def test_twiml_escapes_quotes(self):
        xml = build_twiml("wss://x.example/ws", welcome_greeting='Hi "Tom" & team')
        root = ET.fromstring(xml)
        relay = root.find("./Connect/ConversationRelay")
        self.assertEqual(relay.attrib["welcomeGreeting"], 'Hi "Tom" & team')

    @unittest_run_loop
    async def test_ws_relay_roundtrip(self):
        async with self.client.ws_connect("/ws/relay") as ws:
            await ws.send_json({"type": "setup", "callSid": "CA123", "from": "+14155550100"})
            await ws.send_json({"type": "prompt", "voicePrompt": "Book a table for two"})
            msg = await ws.receive_json()
            self.assertEqual(msg["type"], "text")
            self.assertIn("Book a table for two", msg["token"])
            self.assertTrue(msg["last"])

            await ws.send_json({"type": "interrupt", "utteranceUntilInterrupt": "Mock reply"})
            await ws.send_json({"type": "dtmf", "digit": "0"})
            dtmf_msg = await ws.receive_json()
            self.assertIn("operator", dtmf_msg["token"])

            await ws.send_json({"type": "prompt", "voicePrompt": "goodbye"})
            final_text = await ws.receive_json()
            self.assertEqual(final_text["type"], "text")
            self.assertNotIn("[END_CALL]", final_text["token"])
            end_msg = await ws.receive_json()
            self.assertEqual(end_msg["type"], "end")

    @unittest_run_loop
    async def test_outbound_missing_env_returns_400(self):
        resp = await self.client.post("/outbound", json={"to": "+14155550199"})
        self.assertEqual(resp.status, 400)
        data = await resp.json()
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main()
