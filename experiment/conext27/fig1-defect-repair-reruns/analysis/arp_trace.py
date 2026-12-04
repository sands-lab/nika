"""List tool calls in a Claude Code messages.jsonl with line numbers and ARP-relevant hits in results."""
import json, re, sys

KEYS = {
    "fake_old": "00:11:22:33:44:55", "fake_new": "32:94:9c:16:d9:2c", "vgw": "02:00:00:00:00:01",
    "c10_1": "client_10_1", "nft": "nft", "PERM": "PERMANENT", "drop": "drop",
}

def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(text_of(c.get("text", c.get("content", ""))) if isinstance(c, dict) else str(c) for c in content)
    return str(content)

path = sys.argv[1]
pending = {}
for n, line in enumerate(open(path), 1):
    e = json.loads(line)
    ev = e.get("claude_event") or {}
    msg = ev.get("message") or {}
    for block in msg.get("content", []) if isinstance(msg.get("content"), list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            inp = json.dumps(block.get("input"))[:160]
            pending[block["id"]] = n
            print(f"L{n} [{e.get('phase')[:4]}] CALL {block['name'].split('__')[-1]} {inp}")
        elif block.get("type") == "tool_result":
            out = text_of(block.get("content"))
            hits = [k for k, v in KEYS.items() if v.lower() in out.lower()]
            if hits:
                print(f"L{n}   RESULT(of L{pending.get(block.get('tool_use_id'))}) len={len(out)} hits={hits}")
        elif block.get("type") == "text" and e.get("phase") == "diagnosis" and len(block.get("text", "")) > 0:
            t = block["text"].replace("\n", " ")
            if re.search(r"arp|mac|client_10_1|neigh|anomal|healthy", t, re.I):
                print(f"L{n}   TEXT {t[:220]}")
