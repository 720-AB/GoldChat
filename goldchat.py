#!/usr/bin/env python3
import os
import sys
import json
import time
import socket
import signal
import base64
import hashlib
import termios
import tty
import select
import threading

# --- Gold / Yellow Enterprise ANSI Palette ---
GOLD_BRIGHT = "\033[38;5;220m"   # Primary gold input & active text
GOLD_AMBER  = "\033[38;5;214m"   # Sender tags & drawer borders
GOLD_GHOST  = "\033[38;5;178m"   # Muted gold for inline "ghost" recall
GOLD_BG     = "\033[48;5;234m"   # Subtle dark charcoal tint for toggle drawer
BOLD        = "\033[1m"
ITALIC      = "\033[3m"
RESET       = "\033[0m"

RELAY_HOST  = os.environ.get("GOLDCHAT_HOST", "127.0.0.1")
RELAY_PORT  = int(os.environ.get("GOLDCHAT_PORT", "5555"))
SOCK_PATH   = f"/tmp/goldchat_{os.getuid()}.sock"

# --- ZSH_HOOK + Functions ---

ZSH_HOOK_TEMPLATE = """# >>> goldchat zsh integration >>>
_gc_toggle_widget() {
  gc toggle </dev/tty
  zle reset-prompt
}
zle -N _gc_toggle_widget
bindkey '^G' _gc_toggle_widget

_gc_ghost_widget() {
  echo ""
  gc ghost </dev/tty
  zle reset-prompt
}
zle -N _gc_ghost_widget
bindkey '^Y' _gc_ghost_widget

setopt PROMPT_SUBST
if [[ "$RPROMPT" != *"gc badge"* ]]; then
  RPROMPT='$(gc badge 2>/dev/null) '"${RPROMPT}"
fi
# <<< goldchat zsh integration <<<"""


def cmd_init(shell: str = "zsh"):
    """Outputs shell-specific ZLE widgets and prompt hooks for `eval "$(gc init zsh)"`."""
    if shell == "zsh":
        print(ZSH_HOOK_TEMPLATE)
    else:
        print(f"{GOLD_GHOST}Unsupported shell '{shell}'. Currently supports: zsh{RESET}", file=sys.stderr)
        sys.exit(1)


def cmd_install():
    """Idempotently installs the `eval` hook into ~/.zshrc."""
    zshrc_path = os.path.expanduser("~/.zshrc")
    eval_line = 'eval "$(gc init zsh)"'

    existing = ""
    if os.path.exists(zshrc_path):
        with open(zshrc_path, "r", encoding="utf-8") as f:
            existing = f.read()

    if eval_line in existing:
        print(f"{GOLD_GHOST}✦ GoldChat Zsh integration is already installed in {zshrc_path}.{RESET}")
        return

    with open(zshrc_path, "a", encoding="utf-8") as f:
        f.write(f"\n# GoldChat CLI hotkeys (Ctrl+G drawer, Ctrl+Y ghost reply)\n{eval_line}\n")

    print(f"{GOLD_BRIGHT}✦ Installed Zsh hotkeys into {zshrc_path}.{RESET}")
    print(f"{GOLD_GHOST}Run `source ~/.zshrc` or open a new terminal tab to activate Ctrl+G and Ctrl+Y.{RESET}")


# --- Cryptography (Seed -> Room ID + Stream Key) ---
def derive_room_and_key(seed: str):
    room_id = hashlib.sha256(f"room:{seed}".encode()).hexdigest()[:24]
    key = hashlib.sha256(f"cipher:{seed}".encode()).digest()
    return room_id, key


def cipher_text(text: str, key: bytes) -> str:
    raw = text.encode("utf-8")
    out = bytearray()
    for i, b in enumerate(raw):
        block = hashlib.sha256(key + (i // 32).to_bytes(4, "big")).digest()
        out.append(b ^ block[i % 32])
    return base64.b64encode(bytes(out)).decode("ascii")


def decipher_text(b64_data: str, key: bytes) -> str:
    raw = base64.b64decode(b64_data.encode("ascii"))
    out = bytearray()
    for i, b in enumerate(raw):
        block = hashlib.sha256(key + (i // 32).to_bytes(4, "big")).digest()
        out.append(b ^ block[i % 32])
    return bytes(out).decode("utf-8", errors="replace")


# --- Background Session Daemon (Volatile RAM Only) ---
class SessionDaemon:
    def __init__(self, seed: str, username: str):
        self.room_id, self.key = derive_room_and_key(seed)
        self.username = username
        self.running = True
        self.history = []          # Volatile in-memory ring buffer (max 50 msgs)
        self.last_ghost = None     # Most recent incoming message for `gc ghost`
        self.unread_count = 0
        self.subscribers = []      # Active drawer UI sockets
        self.lock = threading.Lock()

        self.relay_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.relay_sock.connect((RELAY_HOST, RELAY_PORT))

        join_pkt = json.dumps({
            "type": "JOIN",
            "room": self.room_id,
            "user": cipher_text(self.username, self.key)
        }) + "\n"
        self.relay_sock.sendall(join_pkt.encode("utf-8"))

    def start(self):
        if os.path.exists(SOCK_PATH):
            os.unlink(SOCK_PATH)

        local_srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        local_srv.bind(SOCK_PATH)
        os.chmod(SOCK_PATH, 0o600)  # Restrict socket to current OS user only
        local_srv.listen(5)

        threading.Thread(target=self._relay_listener, daemon=True).start()

        while self.running:
            try:
                conn, _ = local_srv.accept()
                threading.Thread(target=self._handle_cli_client, args=(conn,), daemon=True).start()
            except Exception:
                break

        local_srv.close()
        if os.path.exists(SOCK_PATH):
            os.unlink(SOCK_PATH)

    def _relay_listener(self):
        buf = ""
        while self.running:
            try:
                data = self.relay_sock.recv(4096)
                if not data:
                    break
                buf += data.decode("utf-8", errors="ignore")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if not line.strip():
                        continue
                    pkt = json.loads(line)
                    ptype = pkt.get("type")

                    event = None
                    if ptype == "JOIN":
                        peer = decipher_text(pkt["user"], self.key)
                        event = {"kind": "SYS", "text": f"✦ {peer} entered the seeded channel."}
                    elif ptype == "LEAVE":
                        event = {"kind": "SYS", "text": "✦ A peer disconnected. Their identity vanished."}
                    elif ptype == "MSG":
                        sender = decipher_text(pkt["user"], self.key)
                        body = decipher_text(pkt["body"], self.key)
                        event = {"kind": "MSG", "user": sender, "text": body}
                        with self.lock:
                            self.last_ghost = event
                            self.unread_count += 1

                    if event:
                        with self.lock:
                            self.history.append(event)
                            if len(self.history) > 50:
                                self.history.pop(0)
                            dead = []
                            for sub in self.subscribers:
                                try:
                                    sub.sendall((json.dumps(event) + "\n").encode("utf-8"))
                                except Exception:
                                    dead.append(sub)
                            for d in dead:
                                self.subscribers.remove(d)
            except Exception:
                break

    def _handle_cli_client(self, conn):
        try:
            raw = conn.recv(4096).decode("utf-8").strip()
            if not raw:
                return
            req = json.loads(raw)
            cmd = req.get("cmd")

            if cmd == "STATUS":
                with self.lock:
                    resp = {
                        "user": self.username,
                        "room": self.room_id[:8],
                        "unread": self.unread_count
                    }
                conn.sendall(json.dumps(resp).encode("utf-8"))

            elif cmd == "GHOST":
                with self.lock:
                    ghost = self.last_ghost
                    self.unread_count = 0
                conn.sendall(json.dumps({"ghost": ghost}).encode("utf-8"))

            elif cmd == "SEND":
                text = req.get("text", "").strip()
                if text:
                    pkt = json.dumps({
                        "type": "MSG",
                        "room": self.room_id,
                        "user": cipher_text(self.username, self.key),
                        "body": cipher_text(text, self.key)
                    }) + "\n"
                    self.relay_sock.sendall(pkt.encode("utf-8"))
                    with self.lock:
                        self.history.append({"kind": "SELF", "user": self.username, "text": text})
                conn.sendall(b'{"ok":true}')

            elif cmd == "STREAM":
                with self.lock:
                    self.unread_count = 0
                    init_payload = {
                        "user": self.username,
                        "room": self.room_id[:8],
                        "history": self.history[-15:]
                    }
                    self.subscribers.append(conn)
                conn.sendall((json.dumps(init_payload) + "\n").encode("utf-8"))
                # Keep socket open until drawer closes
                while self.running:
                    data = conn.recv(1024)
                    if not data:
                        break
                with self.lock:
                    if conn in self.subscribers:
                        self.subscribers.remove(conn)
                return

            elif cmd == "QUIT":
                self.running = False
                self.username = None
                self.key = None
                self.history.clear()
                self.last_ghost = None
                self.relay_sock.close()
                conn.sendall(b'{"ok":true}')
                os._exit(0)
        finally:
            try:
                conn.close()
            except Exception:
                pass


def daemon_request(payload: dict):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(SOCK_PATH)
    s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
    resp = s.recv(16384).decode("utf-8")
    s.close()
    return json.loads(resp) if resp else {}


# --- CLI Commands ---
def cmd_join():
    if os.path.exists(SOCK_PATH):
        print(f"{GOLD_GHOST}Active session already running. Run `gc toggle` or `gc quit` first.{RESET}")
        return

    sys.stdout.write(f"{GOLD_AMBER}Enter channel seed: {GOLD_BRIGHT}")
    sys.stdout.flush()
    seed = input().strip()
    if not seed:
        return

    sys.stdout.write(f"{GOLD_AMBER}Commit to session username: {GOLD_BRIGHT}")
    sys.stdout.flush()
    username = input().strip() or "anon"

    # Fork background daemon so user immediately gets their terminal prompt back
    pid = os.fork()
    if pid > 0:
        time.sleep(0.2)
        print(f"{GOLD_GHOST}✦ Connected in background as {BOLD}{username}{RESET}{GOLD_GHOST}. Use `gc ghost` or `Ctrl+G` anytime.{RESET}")
        return

    os.setsid()
    daemon = SessionDaemon(seed, username)
    seed = None  # Purge seed from memory
    daemon.start()


def cmd_ghost(quick_reply=None):
    """Prints the last message inline as a 'ghost' above your prompt and lets you reply immediately."""
    if not os.path.exists(SOCK_PATH):
        print(f"{GOLD_GHOST}No active session. Run `gc join` first.{RESET}")
        return

    res = daemon_request({"cmd": "GHOST"})
    ghost = res.get("ghost")

    if not ghost:
        print(f"{GOLD_GHOST}👻 No incoming messages in ghost buffer yet.{RESET}")
    else:
        print(f"{GOLD_GHOST}{ITALIC}👻 [{ghost['user']}]: \"{ghost['text']}\"{RESET}")

    if quick_reply:
        daemon_request({"cmd": "SEND", "text": quick_reply})
        print(f"{GOLD_BRIGHT}↳ Sent: {quick_reply}{RESET}")
        return

    # Inline single-line reply prompt that disappears cleanly back into normal shell
    try:
        sys.stdout.write(f"{GOLD_AMBER}↳ Reply (Enter to dismiss): {GOLD_BRIGHT}")
        sys.stdout.flush()
        reply = input()
        sys.stdout.write(RESET)
        if reply.strip():
            daemon_request({"cmd": "SEND", "text": reply.strip()})
            # Overwrite input line with clean sent confirmation
            sys.stdout.write(f"\033[1A\033[2K{GOLD_BRIGHT}↳ You: {reply.strip()}{RESET}\n")
        else:
            # Erase the reply prompt completely if dismissed
            sys.stdout.write("\033[1A\033[2K")
        sys.stdout.flush()
    except (KeyboardInterrupt, EOFError):
        sys.stdout.write(f"\r\033[2K{RESET}")
        sys.stdout.flush()


def cmd_toggle():
    """Neovim-style toggleable bottom drawer overlay that preserves your existing terminal buffer."""
    if not os.path.exists(SOCK_PATH):
        print(f"{GOLD_GHOST}No active session. Run `gc join` first.{RESET}")
        return

    stream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stream.connect(SOCK_PATH)
    stream.sendall(b'{"cmd":"STREAM"}\n')
    init_line = stream.recv(16384).decode("utf-8").split("\n", 1)[0]
    state = json.loads(init_line)

    username = state["user"]
    room = state["room"]
    messages = state["history"]
    input_buf = ""

    # Enter Alternate Screen Buffer or Save Cursor + Draw Bottom Split (12 rows high)
    rows, cols = os.get_terminal_size()
    drawer_height = min(12, max(6, rows // 3))
    start_row = rows - drawer_height + 1

    # Save cursor position, scroll terminal up to make room without destroying scrollback
    sys.stdout.write("\0337")
    sys.stdout.write("\n" * drawer_height)
    sys.stdout.write(f"\033[{start_row};1H")

    def render_drawer():
        out = []
        # Top border of toggleable drawer
        header = f" ✦ GOLDCHAT [{room}] ({username}) — Esc or Ctrl+G to close "
        bar = "═" * max(0, cols - len(header))
        out.append(f"\033[{start_row};1H{GOLD_BG}{GOLD_AMBER}{BOLD}{header}{bar}{RESET}")

        visible_count = drawer_height - 2
        recent = messages[-visible_count:]
        for idx in range(visible_count):
            r = start_row + 1 + idx
            out.append(f"\033[{r};1H{GOLD_BG}\033[2K")
            if idx < len(recent):
                m = recent[idx]
                if m["kind"] == "SYS":
                    out.append(f" {GOLD_GHOST}{ITALIC}{m['text'][:cols-2]}{RESET}")
                elif m["kind"] == "SELF":
                    out.append(f" {GOLD_BRIGHT}{BOLD}[{m['user']}]:{RESET}{GOLD_BG} {GOLD_BRIGHT}{m['text'][:cols-len(m['user'])-6]}{RESET}")
                else:
                    out.append(f" {GOLD_AMBER}{BOLD}[{m['user']}]:{RESET}{GOLD_BG} {GOLD_BRIGHT}{m['text'][:cols-len(m['user'])-6]}{RESET}")

        # Input row at bottom of drawer
        input_row = rows
        prompt = f" {GOLD_AMBER}{BOLD}{username} > {RESET}{GOLD_BG}{GOLD_BRIGHT}{input_buf}"
        out.append(f"\033[{input_row};1H{GOLD_BG}\033[2K{prompt}{RESET}")
        sys.stdout.write("".join(out))
        sys.stdout.flush()

    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        render_drawer()
        while True:
            rlist, _, _ = select.select([fd, stream], [], [])
            if stream in rlist:
                chunk = stream.recv(4096).decode("utf-8", errors="ignore")
                if not chunk:
                    break
                for line in chunk.strip().split("\n"):
                    if line:
                        messages.append(json.loads(line))
                render_drawer()

            if fd in rlist:
                ch = os.read(fd, 1)
                # Ctrl+G (0x07) or Esc (0x1b) closes the drawer cleanly
                if ch in (b"\x07", b"\x1b", b"\x03"):
                    break
                elif ch in (b"\r", b"\n"):
                    if input_buf.strip():
                        daemon_request({"cmd": "SEND", "text": input_buf.strip()})
                        messages.append({"kind": "SELF", "user": username, "text": input_buf.strip()})
                        input_buf = ""
                    render_drawer()
                elif ch in (b"\x7f", b"\x08"):  # Backspace
                    input_buf = input_buf[:-1]
                    render_drawer()
                elif 32 <= ch[0] <= 126:
                    input_buf += ch.decode("utf-8")
                    render_drawer()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
        # Wipe only the drawer lines and restore cursor to exact prior working spot
        clear_seq = "".join(f"\033[{start_row + i};1H\033[2K" for i in range(drawer_height))
        sys.stdout.write(f"{clear_seq}\0338{RESET}")
        sys.stdout.flush()
        stream.close()


def cmd_badge():
    """Outputs a tiny gold unread indicator for Zsh/Starship/Powerlevel10k prompts."""
    if not os.path.exists(SOCK_PATH):
        return
    try:
        res = daemon_request({"cmd": "STATUS"})
        unread = res.get("unread", 0)
        if unread > 0:
            print(f"%F{{220}}[✦ {unread}]%f")
        else:
            print(f"%F{{178}}[✦]%f")
    except Exception:
        pass


def cmd_quit():
    if os.path.exists(SOCK_PATH):
        daemon_request({"cmd": "QUIT"})
    print(f"{GOLD_GHOST}✦ Session purged. Username and keys wiped from RAM.{RESET}")


def main():
    args = sys.argv[1:]
    cmd = args[0].lower() if args else "toggle"

    if cmd == "join":
        cmd_join()
    elif cmd in ("ghost", "g", "r"):
        reply = " ".join(args[1:]) if len(args) > 1 else None
        cmd_ghost(reply)
    elif cmd in ("toggle", "t"):
        cmd_toggle()
    elif cmd == "badge":
        cmd_badge()
    elif cmd == "init":
        shell = args[1].lower() if len(args) > 1 else "zsh" 
        cmd_init(shell)
    elif cmd == "install":
        cmd_install()
    elif cmd in ("quit", "exit", "wipe"):
        cmd_quit()
    else:
        print(f"{GOLD_AMBER}Usage:{RESET} gc [join | ghost | toggle | quit]")


if __name__ == "__main__":
    main()
