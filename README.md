# GoldChat (in progress)

Terminal messenger for seeded, in-memory chat rooms. Peers who enter
the same seed join the same room. Nothing is written to disk.

## How it works
- Relay: threaded TCP server forwarding newline-delimited JSON packets
  between clients in a room; keeps no history
- Client: per-user background daemon (fork + setsid) that holds the
  relay connection and the last 50 messages in memory, reachable over
  a user-only Unix socket
- Terminal UI: toggleable chat drawer (raw mode + ANSI), inline "ghost"
  reply, and an unread badge for the zsh prompt
- Seed -> room ID and key via SHA-256

## Status and limitations
Prototype. The custom cipher is for learning and is NOT secure: no
authentication, no nonce, no TLS, and weak seeds can be guessed. Do not
use it for sensitive conversations. Planned: authenticated encryption
(AES-GCM or ChaCha20-Poly1305), TLS, and an asyncio relay.
Messages live only in memory (last 50); there is no timed expiry yet.
macOS/Linux, zsh only.

## Run
python3 relay.py
python3 goldchat.py join
(the zsh hotkeys call `gc`; create an alias such as
 alias gc='python3 /full/path/to/goldchat.py', then run `gc install`)
