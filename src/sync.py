import hashlib
import json
import os
from pathlib import Path
import signal
import sys
from urllib.parse import quote_plus
from uuid import uuid4

import pymupdf as pdf
from dptrp1.dptrp1 import DigitalPaper, find_auth_files, LookUpDPT


class Stop(Exception):
    pass


def connect():
    addr = LookUpDPT(quiet=True).find(None, timeout=12)
    if not addr:
        raise Stop("QUADERNOを起こして同じネットワークに接続してください。")
    paper = DigitalPaper(addr=addr, quiet=True)
    client, key = find_auth_files()
    paper.authenticate(Path(client).read_text().splitlines()[0].strip(), Path(key).read_text())
    return paper


def digest(data):
    return hashlib.sha256(data).hexdigest()


def save(path, data):
    tmp = path.with_suffix(".tmp")
    with tmp.open("wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def pages(doc):
    return [(tuple(p.mediabox), tuple(p.cropbox), p.rotation) for p in doc]


def index(doc, ids):
    found = {}
    for page in doc:
        for a in page.annots():
            key = a.info["id"]
            if key in ids:
                if key in found or a.type[0] != pdf.PDF_ANNOT_INK:
                    raise Stop("線の識別情報が重複しているか、形式が変わりました。")
                found[key] = (page.number, a.xref, a.vertices, a.border["width"], a.colors["stroke"])
    return found


def equivalent(a, b):
    if not a or not b or a[0] != b[0] or abs(a[3]-b[3]) > .01:
        return False
    def close(xs, ys, eps):
        return len(xs) == len(ys) and all(abs(x-y) <= eps for x, y in zip(xs, ys))
    return (close(a[4], b[4], .005) and len(a[2]) == len(b[2])
            and all(len(s) == len(t) and all(close(x, y, .1) for x, y in zip(s, t))
                    for s, t in zip(a[2], b[2])))


def remove(doc, item):
    page = doc[item[0]]
    page.delete_annot(page.load_annot(item[1]))


def merge(base, remote, donor, old, active, suppressed):
    with pdf.open(stream=base) as before, pdf.open(stream=remote) as doc, pdf.open(stream=donor) as pc:
        if not pages(before) == pages(doc) == pages(pc):
            raise Stop("ページの構成が変わったため、同期を中止しました。")
        prev = index(before, old)
        now = index(doc, old | active)
        additions = index(pc, active - old - suppressed)
        dirty = False
        for key in old - suppressed:
            if equivalent(prev.get(key), now.get(key)):
                if key not in active:
                    remove(doc, now[key])
                    dirty = True
            elif key in active:
                suppressed.add(key)
            elif key in now:
                raise Stop("PCで取り消した線が端末で編集されています。PCでやり直してから同期してください。")
        for key, item in additions.items():
            if key in now:
                if not equivalent(item, now[key]):
                    raise Stop("同じ線に異なる変更があります。")
                continue
            number, ref, points, width, color = item
            page = doc[number]
            a = page.add_ink_annot(points)
            a.set_border(width=width)
            a.set_colors(stroke=color)
            a.update()
            for field in ("NM", "SonyCustom"):
                kind, value = pc.xref_get_key(ref, field)
                if kind != "string":
                    raise Stop("PDFペンの端末情報がありません。")
                doc.xref_set_key(a.xref, field, pdf.get_pdf_str(value))
            dirty = True
        return doc.tobytes() if dirty else remote


def make_view(data, managed):
    if not managed:
        return data
    with pdf.open(stream=data) as doc:
        items = index(doc, managed)
        if items.keys() != managed:
            raise Stop("書き出した線を確認できませんでした。")
        for item in items.values():
            remove(doc, item)
        return doc.tobytes()


def sync(root, source, work):
    os.umask(0o077)
    root.mkdir(exist_ok=True)
    state = root / "state.json"
    pending = root / "pending.json"
    original = digest(source.read_bytes())
    donor = (work / "pc.pdf").read_bytes()
    active = set(json.loads((work / "ids.json").read_text()))
    record = pending if pending.exists() else state
    info = json.loads(record.read_text()) if record.exists() else {}
    if info and info["original"] != original:
        raise Stop("元のPDFが変わったため、同期を中止しました。")
    paper = connect()
    folder = "Document/PC-Exchange"
    if not info:
        name = "BookMap-" + uuid4().hex[:12] + ".pdf"
        r = paper._post_endpoint("/documents2", data={
            "file_name": name, "parent_folder_id": paper._get_object_id(folder), "document_source": ""})
        r.raise_for_status()
        info = dict(name=name, document=r.json()["document_id"], original=original)
    name = info["name"]
    if state.exists() and paper._get_object_id(folder + "/" + name) != info["document"]:
        raise Stop("同期先の文書が移動または置換されています。")
    url = "/documents/" + info["document"] + "/file"

    def read():
        response = paper._get_endpoint(url)
        response.raise_for_status()
        return response.content

    def publish(data):
        response = paper._put_endpoint(url, files={"file": (quote_plus(name), data, "rb")})
        response.raise_for_status()
        if read() != data:
            raise Stop("送信後のPDFが一致しません。同期を保留しました。")

    if pending.exists():
        data = (root / info["base"]).read_bytes()
        if digest(data) + ".pdf" != info["base"]:
            raise Stop("送信待ちのPDFが破損しています。")
        current = read()
        if current != data:
            if digest(current) != info["previous"]:
                raise Stop("前回の送信中に端末の文書が変わりました。両方のPDFを保管しています。")
            publish(data)
        pending.replace(state)

    suppressed = set(info.get("suppressed", []))
    if "base" in info:
        remote = read()
        base = (root / info["base"]).read_bytes()
        if digest(base) + ".pdf" != info["base"]:
            raise Stop("前回の同期データが破損しています。")
        merged = merge(base, remote, donor, set(info["active"]), active, suppressed)
    else:
        remote = b""
        merged = donor
    if ("base" in info and digest(merged) + ".pdf" == info["base"]
            and active == set(info["active"]) and suppressed == set(info["suppressed"])):
        return
    view = make_view(merged, active - suppressed)

    def snapshot(data):
        path = root / (digest(data) + ".pdf")
        if not path.exists():
            save(path, data)
        return path.name

    # Keep one rollback generation and the last device copy before an upload.
    rollback = [info[k] for k in ("base", "view") if k in info]
    if remote and remote != merged:
        info["backup"] = snapshot(remote)
    info["rollback"] = rollback
    info.update(base=snapshot(merged), view=snapshot(view), active=sorted(active),
                suppressed=sorted(suppressed), previous=digest(remote))
    if merged != remote:
        if remote and read() != remote:
            raise Stop("同期中に端末の文書が変わりました。閉じてから再度同期してください。")
        save(pending, json.dumps(info).encode())
        publish(merged)
        pending.replace(state)
    else:
        save(state, json.dumps(info).encode())

    keep = {info["base"], info["view"], info.get("backup"), *rollback}
    for path in root.glob("*.pdf"):
        if path.name not in keep and len(path.stem) == 64 and all(c in "0123456789abcdef" for c in path.stem):
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    signal.alarm(120)
    try:
        sync(*map(Path, sys.argv[1:]))
    except Stop as e:
        (Path(sys.argv[3]) / "error").write_text(str(e))
        sys.exit(1)
    except (Exception, SystemExit):
        sys.exit(1)
