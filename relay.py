import socket
import threading
import json

HOST = "0.0.0.0"
PORT = 5555

# Maps room_hash -> set of connected client sockets
rooms = {}
lock = threading.Lock()

def handle_client(conn):
    room_hash = None
    try:
        buffer = ""
        while True:
            data = conn.recv(4096)
            if not data:
                break
            buffer += data.decode("utf-8", errors="ignore")
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                if not line.strip():
                    continue
                packet = json.loads(line)
                msg_type = packet.get("type")

                if msg_type == "JOIN":
                    room_hash = packet.get("room")
                    with lock:
                        rooms.setdefault(room_hash, set()).add(conn)
                    broadcast(room_hash, line + "\n", sender=conn)

                elif msg_type == "MSG" and room_hash:
                    broadcast(room_hash, line + "\n", sender=conn)

    except Exception:
        pass
    finally:
        if room_hash:
            with lock:
                if room_hash in rooms and conn in rooms[room_hash]:
                    rooms[room_hash].remove(conn)
                    if not rooms[room_hash]:
                        del rooms[room_hash]
            # Notify peers that a session vanished
            leave_notice = json.dumps({"type": "LEAVE"}) + "\n"
            broadcast(room_hash, leave_notice, sender=conn)
        conn.close()

def broadcast(room_hash, raw_line, sender):
    with lock:
        peers = list(rooms.get(room_hash, []))
    for peer in peers:
        if peer != sender:
            try:
                peer.sendall(raw_line.encode("utf-8"))
            except Exception:
                pass

def main():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, PORT))
    server.listen()
    print(f"\033[38;5;220m[RELAY ACTIVE]\033[0m Listening on {HOST}:{PORT} (Zero-persistence mode)")
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle_client, args=(conn,), daemon=True).start()

if __name__ == "__main__":
    main()
