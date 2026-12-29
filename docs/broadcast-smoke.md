# Manual Smoke Test — Multi-Agent Broadcast

End-to-end test plan to verify the broadcast channel between two Inaki instances
on the same LAN. Run manually before greenlighting a new production deployment or
after any change in `inaki/channels/telegram/broadcast/` or the Telegram handler.

---

## Required Setup

- **Two Raspberry Pis** on the same local network (or two processes on the same machine
  with different IPs/ports).
- **Two separate Telegram bots** with their tokens (obtained from @BotFather).
  Let's call them `inaki_a_bot` and `inaki_b_bot`; the agents that run them are
  `inaki_a` and `inaki_b`.
- **A Telegram group** with both bots added as administrators.
- Both Pis with active NTP (`timedatectl status` shows `NTP service: active`).
- Your Telegram account linked to a user on both instances: run
  `inaki users add <id> --operator` on each one and, once the daemon is up, send
  the printed token to that instance's bot in a private chat. `/chatid`
  (Scenario D) ignores unlinked senders.
- Two processes on one machine need one instance home each (`--home`).

---

## Clean-Rebuild Steps (before the first test, on test instances only)

1. Stop the daemon on both Pis:
   ```bash
   sudo systemctl stop inaki
   ```

2. Delete the history and memory DBs on both Pis:
   ```bash
   rm ~/.inaki/data/history.db ~/.inaki/data/inaki.db
   ```
   **This permanently erases all conversations and memories.** It only serves to
   start the test from an empty state; never run it on an instance whose data you
   want to keep.

3. Configure `~/.inaki/agents/main/<id>/config.yaml` on the **server Pi** (inaki_a):
   ```yaml
   channels:
     telegram:
       enabled: true
       token: "<inaki_a_bot token>"  # required when enabled
       allowed_chat_ids: []          # will be filled after Scenario D
       groups:
         behavior: mention
         bot_username: "inaki_a_bot"
         rate_limiter: 5
       broadcast:
         auth: "shared-secret-between-agents"
         server:
           port: 1234
   ```

4. Configure `~/.inaki/agents/main/<id>/config.yaml` on the **client Pi** (inaki_b):
   ```yaml
   channels:
     telegram:
       enabled: true
       token: "<inaki_b_bot token>"
       allowed_chat_ids: []
       groups:
         behavior: mention
         bot_username: "inaki_b_bot"
         rate_limiter: 5
       broadcast:
         auth: "shared-secret-between-agents"   # must match the server's auth
         client:
           host: "192.0.2.10"                   # Server Pi IP (replace with yours)
           port: 1234
   ```
   The `auth` secret **must be identical** on both sides.

5. Start the daemon on both Pis (server first, then client):
   ```bash
   sudo systemctl start inaki
   ```

6. Verify no startup errors:
   ```bash
   journalctl -u inaki -n 50 --no-pager
   ```
   Expected: no `ERROR` or `CRITICAL`. Both sides log `[startup] broadcast` with
   their `role`; the client logs `broadcast.client.connected` when the TCP
   connection is established, and the server `broadcast.server.client_connected`.

---

**Run Scenario D first.** With an empty `allowed_chat_ids` the bots ignore every
group, so the other scenarios need the group's id in that list.

---

## Scenario A — `listen` mode

**Objective:** no bot responds. Both store the group's messages in their history.

**Preparation:** set `behavior: listen` on both sides. Restart both daemons.

**Steps:**

1. From your own account, send a message in the group.
2. **Expected:** no bot responds in Telegram.
3. On Pi_A, check the stored history:
   ```bash
   inaki history last --chat-id=<chat_id>
   ```
   **Expected:** your message is there, with no assistant reply.
4. On Pi_B, run the same command.
   **Expected:** same. Each bot receives your message directly from Telegram;
   nothing travels over the broadcast, because no bot produced an event.
5. Send a second message in the group.
6. **Expected:** still no response in Telegram. The history grows.

---

## Scenario B — `mention` mode

**Objective:** a bot responds only when mentioned. The other absorbs the response
into its buffer.

**Preparation:** `behavior: mention` on both sides (this is the default). Restart daemons.

**Steps:**

1. Send a message without mentions in the group.
   **Expected:** no bot responds.
2. Send `@inaki_a_bot hola` in the group.
   **Expected:** only `inaki_a_bot` responds. `inaki_b_bot` does not respond.
3. In the Pi_B logs verify that A's response arrived via broadcast:
   **Expected:** log entry with `broadcast.message.received` with `from_agent_id=inaki_a`.
4. Send `@inaki_b_bot hola` in the group.
   **Expected:** only `inaki_b_bot` responds. B's response appears in A's buffer.
5. Verify in Pi_A logs that it received B's response.

---

## Scenario C — `autonomous` mode with rate limiter

**Objective:** bots respond on their own. The rate limiter caps how many times a bot
may answer *in a row* in a chat without a human speaking: after `rate_limiter`
of its own responses it enters a `rate_limiter_window`-second cooldown, counted
from that last response. A human message, native or received via broadcast
(voice/photo), resets the counter and lifts the cooldown at once — so the budget
only runs out on bot-to-bot traffic.

**Preparation:** `behavior: autonomous`, `rate_limiter: 3` and
`rate_limiter_window: 300` on both sides. Restart.

**Steps:**

1. Send a message in the group.
   **Expected:** one or both bots may respond (the LLM decides). If the LLM responds
   `__SKIP__` internally, nothing appears in Telegram.
2. Let the bots talk to each other without intervening.
   **Expected:** after 3 responses of its own on a Pi, that bot goes quiet for
   the whole cooldown: incoming `assistant_response` messages are persisted but
   not answered, and a `broadcast.trigger.skip.cooldown` line appears in its
   logs. A turn answered with `__SKIP__` does not consume budget.
3. Send a message yourself (text, voice note or photo; the last two also reach
   the other Pi as broadcast events when the matching `emit` flag is on).
   **Expected:** the counter resets on every bot that saw the human, and the
   silenced bot is enabled to respond again without waiting out the cooldown.

## Scenario D — `chat_id` bootstrap with `/chatid`

**Objective:** obtain the group's `chat_id` to populate `allowed_chat_ids`.

**Preparation:** leave `allowed_chat_ids: []` (empty list) in both agents' config.
Restart daemons.

**Steps:**

1. From your account, send `/chatid` in the group.
   **Expected:** the bot replies with the group's numeric `chat_id`
   (a large negative integer, e.g., `-1001234567890`).
2. Verify the command works even though `allowed_chat_ids` is empty — this
   confirms that `/chatid` bypasses group validation.
3. Try sending a normal message (without mentions) in the group.
   **Expected (if the group is not in `allowed_chat_ids`):** the bot ignores the message.
   In logs: `Mensaje rechazado de chat_id=... (grupo no permitido)` (WARNING). In
   `autonomous` mode, a broadcast message from an unauthorized chat is dropped with
   `broadcast.trigger.skip.unauthorized_chat`.
4. Add the `chat_id` to `allowed_chat_ids` in both sides' config and restart.
5. Run the other scenarios — now group messages pass the filter.

---

## Scenario E — Incorrect HMAC (auth mismatch)

**Objective:** verify that a message with incorrect auth is discarded.

**Preparation:** change Pi_B's `auth` to a different value (without restarting Pi_A).
Restart only Pi_B's daemon.

**Steps:**

1. Send `@inaki_b_bot hola` in the group, so Pi_B answers and broadcasts its
   response with the wrong auth.
2. In Pi_A's logs verify:
   **Expected:** log entry with event `broadcast.message.dropped.hmac_mismatch`.
   Pi_A does not process the message.
3. Restore the correct `auth` on Pi_B and restart. Communication works again.

---

## Scenario F — NTP drift (desynchronized clocks)

**Objective:** verify that messages with timestamps outside the 60s window are discarded.

**Preparation:** on Pi_B, advance the clock 2 minutes manually (requires temporarily
disabling NTP):

```bash
sudo systemctl stop systemd-timesyncd
sudo date -s "+2 minutes"
```

**Steps:**

1. Send `@inaki_b_bot hola` in the group.
2. Pi_B answers and broadcasts its response with a timestamp 2 minutes in the future.
3. In Pi_A's logs verify:
   **Expected:** log entry with event `broadcast.message.dropped.stale_timestamp`.
   Pi_A silently discards the message (it does not appear in the buffer or in the LLM context).
4. Restore the clock on Pi_B:
   ```bash
   sudo systemctl start systemd-timesyncd
   ```
   Wait a few seconds for NTP to resync. Broadcast works again.

---

## Scenario G — Typed Events — `user_input_voice` and `user_input_photo`

**Additional setup**: on Pi_A enable `channels.telegram.broadcast.emit.user_input_voice: true`
and `channels.telegram.broadcast.emit.user_input_photo: true`. On Pi_B leave them at
`false` (default). On both, set `channels.telegram.reactions: true` (for the 👀
reaction) and `groups.behavior: autonomous`. Pi_A needs transcription enabled
(`transcription.enabled: true`) and photo processing configured (the `photos:` section);
on Pi_B leave transcription off and set `photos.enabled: false`. Restart both daemons.

### G1 — Audio: Pi_A transcribes and shares the transcription

**Objective:** have Pi_B receive the audio transcription that only Pi_A processed.

1. From your human account, send a voice message to the group.
2. Pi_A reacts with 👀, transcribes the audio and triggers its normal pipeline.
3. **Expected in Pi_B logs** (the receiver; a Pi drops its own messages): a
   `broadcast.message.received` entry with `from_agent_id` and `chat_id` — the log
   carries no content. The message itself is a `user_input_voice` event with the
   transcription in `content` and the human username in `sender`.
4. **Expected in Pi_B's buffer**: the context injected into Pi_B's next turns in the
   group (for up to 5 minutes) includes `- [HH:MM:SS] {sender} (audio): {transcription}`.
5. Pi_B does not transcribe the raw audio (it doesn't have the capability active) but sees the result.

### G2 — Photo: Pi_A describes and shares the description

**Objective:** have Pi_B receive the scene description of a photo that only Pi_A processed.

1. Send a photo to the group.
2. Pi_A reacts with 👀, runs `process_photo` and triggers the normal pipeline.
3. **Expected in Pi_B logs**: a `broadcast.message.received` entry (`from_agent_id`,
   `chat_id`) for a `user_input_photo` event carrying the description in
   `content`. The event is emitted **before** the `assistant_response`.
4. **Expected in Pi_B's buffer**: line `- [HH:MM:SS] {sender} (foto): {description}`.
5. **Edge case `!` mode**: if the photo has caption `!transcribí esto`, Pi_A writes
   the scene description directly to the chat without running an agent turn, and emits
   **only** `user_input_photo` (not `assistant_response`). Pi_B sees the photo event but not an agent response.

### G3 — Mismatched versions

The wire format is not versioned. An instance running a version with a different format
discards the messages it receives (`broadcast.message.dropped.malformed` or
`broadcast.message.dropped.hmac_mismatch`).

**Mitigation**: upgrade all instances at once — stop the daemon on ALL Pis in the LAN,
update the code and restart.
