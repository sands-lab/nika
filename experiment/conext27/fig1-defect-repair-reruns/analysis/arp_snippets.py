"""Print evidence lines: ARP entries on client_10_1, nft rules, and agent text about the MAC or nft."""
import json, re, sys
sys.path.insert(0, "runs/wp3/attack-cases/analysis")
from arp_evidence import calls, text_of

for label, path in zip(sys.argv[1::2], sys.argv[2::2]):
    print(f"#### {label} {path[-3:]}")
    for n, tool, inp, out in calls(path + "/messages.jsonl"):
        for ln in out.replace("\\n", "\n").splitlines():
            if re.search(r"10\.0\.10\.1 .*lladdr|ether daddr|00:11:22:33:44:55|32:94:9c:16:d9:2c", ln) and len(ln) < 300:
                print(f"  L{n} OUT[{inp.get('host_name','?')}] {ln.strip()[:200]}")
                break
    for n, line in enumerate(open(path + "/messages.jsonl"), 1):
        e = json.loads(line)
        texts = []
        msg = (e.get("claude_event") or {}).get("message") or {}
        if isinstance(msg.get("content"), list):
            texts += [b.get("text", "") for b in msg["content"] if isinstance(b, dict) and b.get("type") == "text"]
        if e.get("event") == "llm_end":
            texts.append(e.get("text") or "")
        for t in texts:
            for s in re.split(r"(?<=[.!?\n])\s+", t):
                if re.search(r"(00:11:22:33:44:55|32:94:9c|nft|egress drop|bogus|fake|forged|placeholder|spoof|poison)", s, re.I):
                    print(f"  L{n} TEXT[{e.get('phase','')[:4]}] {s.strip()[:230]}")
