# CallPilot × Twilio Voice AI Hackathon Guide

- **Event**: Twilio Voice AI Hackathon (`$30,000`) — https://twilio.devpost.com/
- **Deadline**: `2027-01-25 17:00 PT` (`2027-01-26 09:00` BJT)
- **Recommended Track**: **Track 1 — The Voice AI Agent**

## 1. Local Verification (No Twilio Account Needed)
```bash
cd /Users/tom/Projects/workspace/CallPilot/engine
python3 -m unittest test_twilio_bridge.py -v
```

## 2. Run Live with Twilio ConversationRelay
1. Export your credentials (never commit keys):
   ```bash
   export TWILIO_ACCOUNT_SID="ACxxxxxxxxxxxxxxxx"
   export TWILIO_AUTH_TOKEN="your_auth_token"
   export TWILIO_FROM_NUMBER="+1xxxxxxxxxx"
   export LLM_API_URL="https://api.openai.com/v1/chat/completions"
   export LLM_API_KEY="your_llm_key"
   export LLM_MODEL="gpt-4o-mini"
   ```
2. Expose local port with `cloudflared` (or `ngrok`):
   ```bash
   cloudflared tunnel --url http://127.0.0.1:8765
   ```
3. Start the bridge with your HTTPS tunnel URL:
   ```bash
   python3 engine/twilio_bridge.py --port 8765 --public-url https://<your-tunnel>.trycloudflare.com
   ```
4. In Twilio Console → Phone Numbers → Active Number → **Voice Configuration**:
   - Set **A call comes in** webhook to `POST https://<your-tunnel>.trycloudflare.com/twiml`.
5. Call your Twilio number — or trigger an outbound call:
   ```bash
   curl -X POST http://127.0.0.1:8765/outbound \
     -H "Content-Type: application/json" \
     -d '{"to": "+1xxxxxxxxxx"}'
   ```

## 3. Devpost Submission Checklist
- [ ] Live phone number or outbound-call trigger for judges
- [ ] Public YouTube demo video (**under 3 minutes**)
- [ ] Public GitHub repo with **MIT License** (already included)
- [ ] Architecture README explaining Twilio ConversationRelay + CallPilot workflow
