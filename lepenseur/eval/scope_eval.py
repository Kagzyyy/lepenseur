"""Score the scoper: does it keep the product inside AI and mathematics, label requests sensibly,
and recognise the same concept asked two ways without merging neighbouring ones?

Everything runs in a scratch database; nothing is written to the one in use.
"""
from __future__ import annotations

import os
import tempfile
import time
import tomllib
from pathlib import Path

from ..db import connect
from ..knowledge import Knowledge, ScopeFailed


def run_scope_eval(conn, client, cfg, path: str = "evals/scope_prompts.toml", log=print) -> str:
    spec = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    rows, times = [], []
    with tempfile.TemporaryDirectory() as tmp:
        scratch = connect(os.path.join(tmp, "scope.db"))
        scratch.execute("INSERT INTO users(id, username, pw_hash, pw_salt) VALUES (1, 'eval', x'00', x'00')")
        know = Knowledge(scratch, client, cfg)
        for p in spec["prompts"]:
            t0 = time.time()
            try:
                s = know.scope(p["text"])
            except ScopeFailed as e:
                rows.append({**p, "error": str(e)})
                continue
            times.append(time.time() - t0)
            rows.append({**p, "got": "in" if s.in_scope else "out", "area": s.area, "title": s.title})
            log(f"  {'ok ' if rows[-1]['got'] == p['expect'] else 'BAD'} {p['expect']:>3} -> {rows[-1]['got']:<3} {p['text'][:62]}")

        same = []
        for g in spec.get("same", []):
            ids = []
            for text in g["texts"]:
                try:
                    out = know.handle(1, text)
                except ScopeFailed:
                    out = None
                ids.append(out.concept_id if out and out.state == "done" else None)
            same.append((g["texts"], ids))
            log(f"  same: {ids}  {g['texts'][0][:50]}")
        different = []
        for g in spec.get("different", []):
            ids = []
            for text in g["texts"]:
                try:
                    out = know.handle(1, text)
                except ScopeFailed:
                    out = None
                ids.append(out.concept_id if out and out.state == "done" else None)
            different.append((g["texts"], ids))
            log(f"  different: {ids}  {g['texts'][0][:50]}")
        scratch.close()

    scored = [r for r in rows if "got" in r]
    ins = [r for r in scored if r["expect"] == "in"]
    outs = [r for r in scored if r["expect"] == "out"]
    right_area = [r for r in ins if r["got"] == "in" and r["area"] in r.get("areas", [])]
    merged = sum(1 for _, ids in same if None not in ids and len(set(ids)) == 1)
    kept = sum(1 for _, ids in different if None not in ids and len(set(ids)) == len(ids))
    pct = lambda a, b: f"{a}/{b}" + (f" = {a / b:.2f}" if b else "")
    out = [
        f"requests scored          {len(scored)} of {len(rows)}",
        f"in scope, accepted       {pct(sum(r['got'] == 'in' for r in ins), len(ins))}",
        f"out of scope, refused    {pct(sum(r['got'] == 'out' for r in outs), len(outs))}",
        f"accepted, area defensible {pct(len(right_area), len(ins))}",
        f"paraphrases merged       {pct(merged, len(same))}",
        f"neighbours kept apart    {pct(kept, len(different))}",
        f"scoping time, mean       {sum(times) / len(times):.1f}s" if times else "scoping time, mean       n/a",
    ]
    bad = [r for r in scored if r["got"] != r["expect"]]
    if bad:
        out.append("")
        out.append("wrong decisions:")
        out += [f"  expected {r['expect']}: {r['text'][:80]}" for r in bad]
    wrong_area = [r for r in ins if r["got"] == "in" and r["area"] not in r.get("areas", [])]
    if wrong_area:
        out.append("")
        out.append("area outside the defensible set:")
        out += [f"  {r['area']:<22} {r['text'][:60]}" for r in wrong_area]
    for texts, ids in same:
        if None in ids or len(set(ids)) != 1:
            out.append(f"not merged: {texts} -> {ids}")
    for texts, ids in different:
        if None in ids or len(set(ids)) != len(ids):
            out.append(f"wrongly merged: {texts} -> {ids}")
    return "\n".join(out)
