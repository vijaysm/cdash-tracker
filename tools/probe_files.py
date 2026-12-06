#!/usr/bin/env python3
"""Probe how a CDash server exposes the files uploaded with a build, and what they contain.

Writes OUT/probe.json (schema findings, file lists, sizes, formats, archive members)
and OUT/files/<buildid>/... (raw downloads, within --max-mb), for offline study.
Standard library only.
"""
import argparse
import gzip
import io
import json
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

UA = "cdash-tracker-probe/0.1"


def post(base, q):
    req = urllib.request.Request(f"{base}/graphql", data=json.dumps({"query": q}).encode(), method="POST",
                                 headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.loads(r.read())


def get(url, limit=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read(limit + 1 if limit else -1)
        return data, dict(r.headers), r.geturl()


TREF = "type { name kind ofType { name kind ofType { name kind ofType { name } } } }"


def leaf(t):
    while t and not t.get("name"):
        t = t.get("ofType")
    return (t or {}).get("name")


def fields_of(base, tname):
    d = post(base, '{ __type(name: "%s") { name kind fields { name args { name %s } %s } } }' % (tname, TREF, TREF))
    t = (d.get("data") or {}).get("__type") or {}
    return [{"name": f["name"], "type": leaf(f["type"]), "args": [a["name"] for a in f.get("args") or []]}
            for f in t.get("fields") or []]


def magic(b):
    if b[:2] == b"\x1f\x8b":
        return "gzip"
    if b[:4] == b"PK\x03\x04":
        return "zip"
    if len(b) > 262 and b[257:262] == b"ustar":
        return "tar"
    if b[:3] == b"BZh":
        return "bzip2"
    if b[:6] == b"\xfd7zXZ\x00":
        return "xz"
    try:
        b[:4096].decode("utf-8")
        return "text"
    except UnicodeDecodeError:
        return "binary"


def members(data, kind):
    """List archive members (name, size) without extracting to disk."""
    out = []
    try:
        if kind == "gzip":
            raw = gzip.decompress(data)
            k2 = magic(raw)
            if k2 == "tar":
                with tarfile.open(fileobj=io.BytesIO(raw)) as t:
                    out = [(m.name, m.size) for m in t.getmembers() if m.isfile()]
            else:
                out = [("<gunzipped " + k2 + ">", len(raw))]
        elif kind == "tar":
            with tarfile.open(fileobj=io.BytesIO(data)) as t:
                out = [(m.name, m.size) for m in t.getmembers() if m.isfile()]
        elif kind == "zip":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                out = [(i.filename, i.file_size) for i in z.infolist()]
    except Exception as e:  # noqa: BLE001
        out = [(f"<error {e}>", 0)]
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cdash", default="https://my.cdash.org")
    ap.add_argument("--builds", required=True, help="comma-separated build ids")
    ap.add_argument("--out", default="probe-out")
    ap.add_argument("--max-mb", type=float, default=400, help="total download cap")
    ap.add_argument("--max-file-mb", type=float, default=80)
    a = ap.parse_args()
    out = Path(a.out)
    (out / "files").mkdir(parents=True, exist_ok=True)
    rep = {"schema": {}, "builds": {}, "notes": []}

    # 1. what the schema offers on builds and tests
    for t in ("Build", "Test", "Query"):
        try:
            rep["schema"][t] = fields_of(a.cdash, t)
        except Exception as e:  # noqa: BLE001
            rep["schema"][t] = f"error: {e}"
    cand = [f for f in rep["schema"].get("Build", []) if isinstance(f, dict)
            and re.search(r"file|upload|attach|measure|artifact", f["name"], re.I)]
    rep["schema"]["file_fields"] = cand
    for f in cand:
        tname = f["type"]
        for _ in range(2):  # follow connection -> edge -> node
            fl = fields_of(a.cdash, tname) if tname else []
            rep["schema"][tname] = fl
            nxt = next((x["type"] for x in fl if x["name"] in ("edges", "node")), None)
            if not nxt:
                break
            tname = nxt
    tcand = [f for f in rep["schema"].get("Test", []) if isinstance(f, dict)
             and re.search(r"file|upload|attach|measure|image", f["name"], re.I)]
    rep["schema"]["test_file_fields"] = tcand
    for f in tcand:
        tname = f["type"]
        for _ in range(2):
            fl = fields_of(a.cdash, tname) if tname else []
            rep["schema"][tname] = fl
            nxt = next((x["type"] for x in fl if x["name"] in ("edges", "node")), None)
            if not nxt:
                break
            tname = nxt

    # 2. per build: list files through every interface that answers
    budget = a.max_mb * 1e6
    for bid in [int(x) for x in a.builds.split(",") if x.strip()]:
        b = rep["builds"][bid] = {"lists": {}, "files": []}
        for f in cand:
            node = rep["schema"].get(f["type"]) or []
            # connection or list of objects: ask for every scalar-looking field of the node type
            ntype = f["type"]
            nf = rep["schema"].get(ntype) or []
            if any(x["name"] == "edges" for x in nf):
                et = next(x["type"] for x in nf if x["name"] == "edges")
                ntype = next((x["type"] for x in rep["schema"].get(et, []) if x["name"] == "node"), None)
                nf = rep["schema"].get(ntype) or fields_of(a.cdash, ntype)
                scal = " ".join(x["name"] for x in nf if x["type"] in ("String", "ID", "Int", "Float", "Boolean", "DateTimeTz", "DateTime"))
                q = '{ build(id: "%d") { %s(first: 100) { edges { node { %s } } } } }' % (bid, f["name"], scal)
            else:
                scal = " ".join(x["name"] for x in nf if x["type"] in ("String", "ID", "Int", "Float", "Boolean", "DateTimeTz", "DateTime"))
                q = '{ build(id: "%d") { %s { %s } } }' % (bid, f["name"], scal) if scal else '{ build(id: "%d") { %s } }' % (bid, f["name"])
            try:
                b["lists"][f"graphql:{f['name']}"] = {"query": q, "result": post(a.cdash, q)}
            except Exception as e:  # noqa: BLE001
                b["lists"][f"graphql:{f['name']}"] = {"query": q, "error": str(e)}
        for url in (f"{a.cdash}/api/v1/viewFiles.php?buildid={bid}", f"{a.cdash}/viewFiles.php?buildid={bid}&format=json"):
            try:
                data, hdr, final = get(url, 2_000_000)
                txt = data.decode("utf-8", "replace")
                b["lists"][url] = {"content_type": hdr.get("Content-Type"), "final": final, "head": txt[:3000]}
            except Exception as e:  # noqa: BLE001
                b["lists"][url] = {"error": str(e)}

        # collect file entries (name, size, sha1/md5, id, url) from whatever answered
        entries = []

        def walk(o):
            if isinstance(o, dict):
                keys = {k.lower(): v for k, v in o.items()}
                if any(k in keys for k in ("filename", "name")) and any(k in keys for k in ("sha1sum", "sha1", "md5", "filesize", "size", "url", "href", "id")):
                    entries.append(o)
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        for v in b["lists"].values():
            walk(v.get("result"))
            if v.get("head", "").lstrip().startswith(("{", "[")):
                try:
                    walk(json.loads(v["head"]))
                except ValueError:
                    pass
        b["entries"] = entries[:200]

        # 3. try to download each entry
        for e in entries[:60]:
            ek = {k.lower(): v for k, v in e.items()}
            name = str(ek.get("filename") or ek.get("name") or "file")
            sha = ek.get("sha1sum") or ek.get("sha1")
            urls = [u for u in (ek.get("url"), ek.get("href")) if u]
            urls = [u if u.startswith("http") else f"{a.cdash}/{u.lstrip('/')}" for u in urls]
            if sha:
                urls += [f"{a.cdash}/upload/{sha}/{urllib.parse.quote(name)}", f"{a.cdash}/api/v1/upload/{sha}"]
            if ek.get("id"):
                urls += [f"{a.cdash}/builds/{bid}/files/{ek['id']}", f"{a.cdash}/api/v1/buildFile.php?id={ek['id']}"]
            rec = {"name": name, "listed_size": ek.get("filesize") or ek.get("size"), "tried": []}
            for u in urls:
                if budget <= 0:
                    rec["skipped"] = "download budget used up"
                    break
                try:
                    t0 = time.time()
                    data, hdr, final = get(u, int(a.max_file_mb * 1e6))
                    rec["tried"].append({"url": u, "ok": True, "bytes": len(data), "type": hdr.get("Content-Type"),
                                         "seconds": round(time.time() - t0, 2)})
                    if (hdr.get("Content-Type") or "").startswith("text/html") and b"<html" in data[:2000].lower():
                        continue  # a web page, not the file
                    budget -= len(data)
                    kind = magic(data)
                    rec.update(url=u, bytes=len(data), truncated=len(data) > a.max_file_mb * 1e6, format=kind,
                               members=members(data, kind)[:300])
                    dest = out / "files" / str(bid) / re.sub(r"[^\w.\-]+", "_", name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                    break
                except urllib.error.HTTPError as ex:
                    rec["tried"].append({"url": u, "ok": False, "status": ex.code})
                except Exception as ex:  # noqa: BLE001
                    rec["tried"].append({"url": u, "ok": False, "error": str(ex)[:200]})
            b["files"].append(rec)
        print(f"build {bid}: {len(entries)} listed, {sum(1 for f in b['files'] if f.get('bytes'))} downloaded", file=sys.stderr)
    (out / "probe.json").write_text(json.dumps(rep, indent=1, default=str))
    tot = sum(f.get("bytes", 0) for b in rep["builds"].values() for f in b["files"])
    print(f"downloaded {tot/1e6:.1f} MB in total", file=sys.stderr)


if __name__ == "__main__":
    main()
