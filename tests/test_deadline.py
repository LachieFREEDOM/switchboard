import json, os, shutil, tempfile, time, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sb.core import Store, load_policy
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import sbfixture
from sb import deadline as DL
def test_chase_then_fail():
    root = tempfile.mkdtemp(); shutil.copy(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agents.example.json"), os.path.join(root, "agents.json")); sbfixture.write(root)
    s = Store(root); pol = load_policy(root)
    jid = s.submit("research", "x" * 200, agent="relay:research"); m = s.read(jid)
    m.update(status="dispatched", agent_now="relay:research", created=time.time() - 200 * 60); s.write(m)
    sent = []
    a = DL.check(s, pol, sender=lambda argv: (sent.append(argv) or (0, {"http_status": 202}, "")), send_ok=True)
    assert a[0][0] == "chase" and s.read(jid)["chase"] and os.path.exists(f"{root}/jobs/{jid}/outbox/chase.json")
    assert DL.check(s, pol, send_ok=False) == []          # only ONE chase
    a = DL.check(s, pol, now=time.time() + 3600, send_ok=False)
    assert a[0][0] == "failed" and s.read(jid)["status"] == "failed"
    al = [json.loads(l) for l in open(f"{root}/state/alerts.jsonl")]
    assert [x["level"] for x in al] == ["CHASE", "FAILED"]
    print("ok", jid, [x["level"] for x in al])
if __name__ == "__main__": test_chase_then_fail()
