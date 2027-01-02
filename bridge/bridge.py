#!/usr/bin/env python3
"""Bale bridge: poll up to 3 Bale bots, queue messages on disk, send replies from outbox.
State (offsets) and queue live on disk so VM restarts lose nothing:
Bale keeps updates server-side until acknowledged by offset, and this
process resumes from the saved offset after any restart."""
import json, shutil, os, time, urllib.request, urllib.parse, pathlib, sys, threading, mimetypes, uuid

BASE = pathlib.Path(__file__).resolve().parent
STATE = BASE / "state"; QUEUE = BASE / "queue"; OUTBOX = BASE / "outbox"
for d in (STATE, QUEUE, OUTBOX): d.mkdir(exist_ok=True)

HOSTS = {1: "tapi.bale.ai", 2: "tapi.bale.ai", 3: "tapi.bale.ai", 4: "api.splus.ir", 7: "api.splus.ir"}

def tokens():
    out = []
    for i in (1, 2, 3, 4, 5, 6, 7):
        p = BASE / f"token{i}.txt"
        if p.exists():
            t = p.read_text().strip()
            if t: out.append((i, t))
    return out

def api(bot, token, method, params=None, timeout=35):
    if bot in (5, 6):  # Rubika
        url = f"https://botapi.rubika.ir/v3/{token}/{method}"
        req = urllib.request.Request(url, data=json.dumps(params or {}).encode(),
                                     headers={"Content-Type": "application/json"})
    else:
        url = f"https://{HOSTS[bot]}/bot{token}/{method}"
        req = urllib.request.Request(url, data=urllib.parse.urlencode(params or {}).encode())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def queue_rec(rec):
    with open(QUEUE / "inbox.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

HELP = "کاپیتان، من اینجام ✈️\n\nهر چی خواستی همینجا بنویس: درس، اخبار، سؤال، یا فقط حرف بزنیم.\nعکس و فایل و ویس هم می‌تونی بفرستی.\n\nدستورها:\nوضعیت — تست زنده بودن پل\nراهنما — همین پیام"

def ack(i, token, chat_id, text):
    if chat_id and text and text.strip() in ("/status", "وضعیت", "زنده‌ای؟", "زنده ای؟"):
        try: api(i, token, "sendMessage", {"chat_id": chat_id, "text": "زنده‌م کاپیتان ✅ این ربات وصله و پل کار می‌کنه."}, timeout=15)
        except Exception: pass
        return
    if chat_id and text and text.strip() in ("/help", "راهنما", "/start"):
        try:
            params = {"chat_id": chat_id, "text": HELP}
            if i not in (5, 6):
                params["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": "اخبار رو بگو", "callback_data": "اخبار رو بگو"}, {"text": "وضعیت پل", "callback_data": "وضعیت"}], [{"text": "درس بخونیم", "callback_data": "درس بخونیم"}, {"text": "فقط حرف بزنیم", "callback_data": "فقط حرف بزنیم"}]]})
            api(i, token, "sendMessage", params, timeout=15)
        except Exception: pass
        return
    if chat_id and text and not text.startswith("/start"):
        try: api(i, token, "sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
        except Exception: pass
        try: api(i, token, "sendMessage", {"chat_id": chat_id, "text": "رسید کاپیتان ✅ تو صفه، الان جواب می‌دم."}, timeout=15)
        except Exception: pass

def poll_rubika(i, token):
    p = STATE / f"offset{i}.json"
    off = json.loads(p.read_text()).get("offset_id") if p.exists() else None
    params = {"limit": 50}
    if off: params["offset_id"] = off
    res = api(i, token, "getUpdates", params, timeout=20)
    data = res.get("data") or {}
    for upd in data.get("updates", []):
        msg = upd.get("new_message") or upd.get("updated_message") or {}
        rec = {"bot": i, "update_id": upd.get("message_id") or msg.get("message_id"),
               "chat_id": upd.get("chat_id"), "from": msg.get("sender_id"),
               "text": msg.get("text", "") or ("[رسانه روبیکا]" if msg.get("file_inline") else ""), "date": msg.get("time"), "raw": upd}
        queue_rec(rec); ack(i, token, rec["chat_id"], rec["text"])
    if data.get("next_offset_id"):
        p.write_text(json.dumps({"offset_id": data["next_offset_id"]}))

def load_offset(i):
    p = STATE / f"offset{i}.json"
    return json.loads(p.read_text())["offset"] if p.exists() else 0

def save_offset(i, off):
    (STATE / f"offset{i}.json").write_text(json.dumps({"offset": off}))

def poll(i, token):
    if i in (5, 6): return poll_rubika(i, token)
    off = load_offset(i)
    res = api(i, token, "getUpdates", {"offset": off, "timeout": 10})
    for upd in res.get("result", []):
        off = max(off, upd["update_id"] + 1)
        msg = upd.get("message") or {}
        cb = upd.get("callback_query") or {}
        if cb:
            msg = cb.get("message") or {}
            msg = dict(msg); msg["text"] = "[دکمه: " + str(cb.get("data","")) + "]"
            msg["from"] = cb.get("from") or {}
        media = {}
        for k in ("photo","document","voice","video","audio","animation","sticker"):
            if msg.get(k): media[k] = msg[k]
        if msg.get("caption") and not msg.get("text"): msg = dict(msg); msg["text"] = msg["caption"]
        if media and not msg.get("text"): msg = dict(msg); msg["text"] = "[رسانه: " + ",".join(media) + "]"
        rec = {"bot": i, "update_id": upd["update_id"], "media": media,
               "chat_id": (msg.get("chat") or {}).get("id"),
               "from": (msg.get("from") or {}).get("id"),
               "text": msg.get("text", ""), "date": msg.get("date"),
               "raw": upd}
        queue_rec(rec); ack(i, token, rec["chat_id"], rec["text"])
    save_offset(i, off)

def send_file(bot, token, chat_id, path, caption=""):
    path = pathlib.Path(path); data = path.read_bytes()
    ext = path.suffix.lower()
    kind = "photo" if ext in (".jpg",".jpeg",".png",".webp") else "voice" if ext in (".ogg",".oga") else "video" if ext in (".mp4",".mov") else "audio" if ext in (".mp3",".m4a") else "document"
    if bot in (5, 6):  # Rubika three-step upload
        ftype = {"photo":"Image","video":"Video","voice":"Voice","audio":"Music","document":"File"}[kind]
        up = api(bot, token, "requestSendFile", {"type": ftype}, timeout=30)
        url = (up.get("data") or {}).get("upload_url")
        boundary = uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\nContent-Type: {mimetypes.guess_type(path.name)[0] or 'application/octet-stream'}\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=120) as r: uploaded = json.loads(r.read().decode())
        fid = (uploaded.get("data") or {}).get("file_id") or uploaded.get("file_id")
        return api(bot, token, "sendFile", {"chat_id": chat_id, "file_id": fid, "text": caption}, timeout=60)
    method = {"photo":"sendPhoto","voice":"sendVoice","video":"sendVideo","audio":"sendAudio","document":"sendDocument"}[kind]
    boundary = uuid.uuid4().hex
    parts = []
    for name, val in (("chat_id", str(chat_id)), ("caption", caption)):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{val}\r\n".encode())
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{kind}\"; filename=\"{path.name}\"\r\nContent-Type: {mimetypes.guess_type(path.name)[0] or 'application/octet-stream'}\r\n\r\n".encode() + data + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"https://{HOSTS[bot]}/bot{token}/{method}", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=120) as r: return json.loads(r.read().decode())

def send_outbox(toks):
    by_id = dict(toks)
    for p in sorted(OUTBOX.glob("*.json")):
        try:
            job = json.loads(p.read_text())
            if job.get("file"):
                send_file(job["bot"], by_id[job["bot"]], job["chat_id"], job["file"], job.get("text",""))
            else:
                chunks = [job["text"][k:k+3500] for k in range(0, len(job["text"]), 3500)] or [""]
                for chunk in chunks[:-1]:
                    api(job["bot"], by_id[job["bot"]], "sendMessage", {"chat_id": job["chat_id"], "text": chunk}, timeout=20)
                params = {"chat_id": job["chat_id"], "text": chunks[-1]}
                if job.get("buttons") and job["bot"] not in (5, 6):
                    params["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": b, "callback_data": b} for b in row] for row in job["buttons"]]})
                api(job["bot"], by_id[job["bot"]], "sendMessage", params, timeout=20)
            p.unlink()
        except Exception as e:
            print("outbox", p.name, e, flush=True)

def _safe_poll(i, t):
    try: poll(i, t)
    except Exception as e: print("poll", i, e, flush=True)

def main():
    while True:
        toks = tokens()
        if not toks:
            time.sleep(10); continue
        threads=[]
        for i, t in toks:
            th=threading.Thread(target=lambda i=i,t=t: _safe_poll(i,t), daemon=True)
            th.start(); threads.append(th)
        for th in threads: th.join()
        try: send_outbox(toks)
        except Exception as e: print("send", e, flush=True)
        try:
            (STATE / "heartbeat.txt").write_text(str(int(time.time())))
            src = QUEUE / "inbox.jsonl"
            if src.exists(): shutil.copy(src, QUEUE / "inbox.backup.jsonl")
        except Exception: pass
        time.sleep(2)

if __name__ == "__main__":
    main()
