#!/usr/bin/env python3
"""End-to-end: cache reports save resend copies, out-of-order and post-clear.

Scenarios
1. Sender has no report -> resend queues every unacked fragment.
2. Sender receives a report -> cached fragments are skipped (copies saved),
   and skipping never releases a sender copy.
3. Cache cleared, post-clear report released first, then a late old report:
   the dropped fragments are resent and the stale report is ignored.
4. Reports unreachable -> the operator disables reports and the sender falls
   back to resending every unacked fragment.

Usage: python3 scripts/e2e_reports.py [base_url]
"""

import json
import os
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("BASE_URL", "http://127.0.0.1:8000")
PAYLOAD = bytes(range(256)) * 40  # 10240 bytes
PIECE = 512  # 20 fragments
CAP = 4
TOTAL = len(PAYLOAD) // PIECE


def post(path, body=None):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body or {}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return json.loads(res.read())
    except urllib.error.HTTPError as exc:
        raise AssertionError(f"POST {path} -> {exc.code}: {exc.read().decode()}") from None


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as res:
        return res.read()


def state():
    return json.loads(get("/api/state"))["state"]


def upload():
    boundary = "----reportdrill42"
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"cache_cap\"\r\n\r\n{CAP}\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"piece_size\"\r\n\r\n{PIECE}\r\n".encode(),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"reports.bin\"\r\n"
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + PAYLOAD
        + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    req = urllib.request.Request(
        BASE + "/api/session",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        return json.loads(res.read())["state"]


def deliver(link, seq):
    post("/api/dispatch", {"link": link, "seq": seq})
    post("/api/arrive", {"link": link, "seq": seq})


def check(label, cond, detail=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {label} {detail}")
    if not cond:
        raise SystemExit(1)


def cache_two_out_of_order():
    for seq in (2, 3):
        deliver("A", seq)


print(f"== 上传 {len(PAYLOAD)} 字节，{TOTAL} 片，缓存上限 {CAP} ==")
upload()
cache_two_out_of_order()
snap = state()
check("乱序缓存建立", snap["receiver"]["cache_seqs"] == [2, 3], str(snap["receiver"]["cache_seqs"]))

# --- 1. held report must not affect the sender yet -------------------------
post("/api/report/generate")
snap = state()
check("回报已生成并暂扣", snap["reports"]["held_count"] == 1 and snap["reports"]["latest_received"] is None)

post("/api/link", {"link": "A", "up": False})
rt = post("/api/retransmit", {"link": "B"})["state"]
last = rt["reports"]["last_retransmit"]
b_inflight = rt["ack"]["links"]["B"]["inflight_seqs"]
check("未收到回报时不跳过", last["skipped_seqs"] == [] and len(b_inflight) == TOTAL,
      f"重发 {len(b_inflight)} 片")

# --- 2. fresh session, release the report, copies are saved ----------------
upload()
cache_two_out_of_order()
post("/api/report/generate")
post("/api/report/release")
snap = state()
check("发送端已收有效回报", snap["reports"]["latest_received"]["cache_seqs"] == [2, 3])

post("/api/link", {"link": "A", "up": False})
rt = post("/api/retransmit", {"link": "B"})["state"]
last = rt["reports"]["last_retransmit"]
b_inflight = rt["ack"]["links"]["B"]["inflight_seqs"]
check("凭回报跳过缓存片", last["skipped_seqs"] == [2, 3], str(last["skipped_seqs"]))
check("跳过的片不在 B 在途", all(s not in b_inflight for s in (2, 3)))
check("本次少发 2 片副本", len(last["sent_seqs"]) == TOTAL - len(last["skipped_seqs"]) == TOTAL - 2,
      f"重发 {len(last['sent_seqs'])} 片，跳过 {last['skipped_seqs']}")
check("跳过不等于释放", all(s in rt["sender"]["retained_seqs"] for s in (2, 3)),
      f"发送端保留 {rt['sender']['retained_count']} 片")

# Deliver everything else; #2/#3 must drain from the receiver cache on the
# data-ACK advance, proving the skipped copies were genuinely unnecessary.
for seq in b_inflight:
    post("/api/arrive", {"link": "B", "seq": seq})
snap = state()
check("全部收齐", snap["session"]["complete"] is True)
check("发送端全部释放", snap["sender"]["retained_count"] == 0)
check("下载一致", get("/download") == PAYLOAD)

# --- 3. post-clear report beats a late old report --------------------------
print("\n== 场景：清空缓存 + 回报倒序 ==")
upload()
cache_two_out_of_order()
post("/api/report/generate")            # r1 epoch 0, [2,3]
post("/api/cache/clear")                # drops #2/#3, epoch -> 1
post("/api/report/generate")            # r2 epoch 1, []
post("/api/report/release", {"report_id": 2})  # newer first
post("/api/report/release", {"report_id": 1})  # late old report
snap = state()
check("有效回报为清空后的回报", snap["reports"]["latest_received"]["report_id"] == 2)
check("旧回报被忽略", snap["reports"]["stale_ignored"] == 1)
post("/api/link", {"link": "A", "up": False})
rt = post("/api/retransmit", {"link": "B"})["state"]
last = rt["reports"]["last_retransmit"]
check("清空后丢掉的片重新补送", all(s in last["sent_seqs"] for s in (2, 3)),
      str(last["sent_seqs"]))
check("旧回报不再挡住这些片", last["skipped_seqs"] == [])

# --- 4. fall back when reports are unreachable -----------------------------
print("\n== 场景：回报收不到时切回原补送方式 ==")
upload()
cache_two_out_of_order()
post("/api/report/generate")
post("/api/report/release")
post("/api/report/mode", {"enabled": False})
post("/api/link", {"link": "A", "up": False})
rt = post("/api/retransmit", {"link": "B"})["state"]
last = rt["reports"]["last_retransmit"]
check("停用回报后重发全部未确认", last["skipped_seqs"] == [] and
      all(s in rt["ack"]["links"]["B"]["inflight_seqs"] for s in (2, 3)),
      f"在途 {len(rt['ack']['links']['B']['inflight_seqs'])} 片")
check("停用状态已记录", rt["reports"]["enabled"] is False)
post("/api/report/mode", {"enabled": True})
check("重新启用回报", state()["reports"]["enabled"] is True)

print("\n全部检查通过 ✅")
