"""Auto-clipper: full episodes and event footage become ranked 9:16 clips, then drafts, without a person scrubbing.

1. Masters. Long-form footage is registered in `clip_masters`: a media-inbox sidecar with `"kind": "master"` (or a video
   longer than config/clipper.json `master_min_duration_s`), an episode sidecar that names its full master
   (`media.master`, `master_path`, or an s3:// `master`), or the "Clip this" form on the Clipper page. Every master
   has its own asset (flagged `probe.clip_master`, never drafted whole) that carries the rights the children inherit.
2. Detector (runner step). A master in S3 is downloaded once to a temp file (streamed to disk, capped by config
   `master_download_max_gb`, removed afterwards) and every pass below reads that local copy; if the download fails or
   the master is too big for the cap or the free disk, the passes read the presigned URL instead, as before.
   Cheap signals first, read from the master once each: momentary loudness (FFmpeg ebur128:
   crowd and commentary spikes above the master's median), scene-cut density (ingest.detect_scenes) and transcript
   keywords (the brand's scout taxonomy plus config `keywords`: KO, tap, ace, hole-in-one, crash, record...). Those make
   a per-second curve; its peaks become windows of 8-45 s with a lead-in, never overlapping each other or a moment
   already cut or turned down. Then one vision look (moment_finder.survey: contact sheets of frames -> readable,
   strength, payoff_t, what) at the best ~20. Each window gets a 0-100 score, a weighted blend (config `weights`) of
   loudness, scene density, keywords, vision, scout's duration fit / personality / learned lift, with scout's safety
   multiplier for injury-adjacent words. Saved to `clip_candidates`.
3. Cutter. The best `cut_top` candidates of a rights-clear master (scored at least `min_score_to_cut`, seen and found
   readable by the vision pass) are cut to a 9:16 MP4 (crop centred on the motion, media.subject_x), uploaded next to
   the other renders, and made a child asset: parent_asset_id = the master's asset, brand / event / rights from the
   master, its people named but unverified, the transcript slice, one payoff moment with intensity score/100,
   provenance 'clipper'. Then generate_pack drafts it like any other clip (and the editor and the critic look at the
   Reel before Approvals). A blocked master gets candidates but no cuts or drafts until its rights are recorded.

Every external call (ffmpeg, ffprobe, S3, the vision model, drafting) is a parameter, so tests feed canned output.
A failure marks that master failed with the error; it never stops the runner.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import statistics
import subprocess
import tempfile
import urllib.request
from pathlib import Path

from .config import CONFIG_DIR
from .db import DB, now_iso

PROVENANCE = "clipper"
VERTICAL = {"w": 1080, "h": 1920}


class ClipperError(ValueError):
    pass


def policy() -> dict:
    return json.loads((CONFIG_DIR / "clipper.json").read_text())


def master_id_for(path: str) -> str:
    return "cm-" + hashlib.sha1(path.strip().encode()).hexdigest()[:12]


def is_master(asset: dict) -> bool:
    """A long-form master: its clips are drafted, never the master itself."""
    return bool((asset.get("probe") or {}).get("clip_master"))


def is_master_sidecar(meta: dict, pol: dict | None = None) -> bool:
    pol = pol or policy()
    if str(meta.get("kind") or "").lower() == "master":
        return True
    d = meta.get("duration_s")
    return isinstance(d, (int, float)) and d > float(pol.get("master_min_duration_s", 300))


def _fmt(t: float) -> str:
    t = max(0, int(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


# ---------------------------------------------------------------- masters -----------------------------------------

def _rights_fields(rights: dict, people: list[dict], who: str) -> dict:
    from .media_inbox import policy as inbox_policy
    owned = bool(rights.get("pln_owned"))
    licensed = bool((rights.get("license") or "").strip() and (rights.get("owner") or "").strip())
    pol = inbox_policy()
    return {
        "owner": (pol.get("owner") if owned else rights.get("owner")) or "",
        "license": rights.get("license") or (f"PLN-owned (confirmed by {who})" if owned else ""),
        "territory": rights.get("territory") or (pol.get("territory") if owned else []) or [],
        "rights_expires_at": rights.get("expires_at"), "rights_verified": owned or licensed,
        # PLN-owned footage with nobody named: PLN athletes sign likeness releases, so there is no one to verify
        "people_verified": all(p.get("verified") for p in people) if people else owned,
        "music_cleared": bool(rights.get("music_cleared", owned)),
    }


def master_asset_row(master_id: str, path: str, brand: str, event_name: str, event_date: str | None, rights: dict,
                     people: list[dict], duration: float | None, source: str, who: str, title: str = "") -> dict:
    from .accounts import canonical_brand_id
    from .ai_inbox import brand_for
    b = brand_for(brand or "pln")
    title = (title or event_name or Path(path).stem)[:120]
    return {
        "asset_id": f"master-{master_id[3:]}", "brand_id": canonical_brand_id(b), "source_brand_name": b["name"],
        "title": f"{title} (full master)", "description": f"Long-form master registered for the auto-clipper ({source}).",
        "media_path": path, "media_present": path.startswith("s3://") or Path(path).exists(), "sha256": "",
        "content_id": master_id, "parent_asset_id": "",
        "provenance": f"clip master from {source}, registered by {who} at {now_iso()}",
        **_rights_fields(rights, people, who),
        "sponsors": [], "sponsor_approved": False, "people": people, "facts": [], "moments": [], "flags": {},
        "series": event_name or "", "event_name": event_name or "", "event_date": event_date or None, "duration_s": duration,
        "width": None, "height": None, "has_audio": True,
        "probe": {"clip_master": master_id}, "transcript": [], "is_sample": False, "ingested_at": now_iso(),
    }


def _people(raw) -> list[dict]:
    if isinstance(raw, str):
        raw = [{"name": n} for n in raw.split(",")]
    out = []
    for p in raw or []:
        p = p if isinstance(p, dict) else {"name": str(p)}
        name = str(p.get("name") or "").strip()[:80]
        if name:
            out.append({"name": name, "verified": bool(p.get("verified"))})
    return out


def register(db: DB, path: str, brand: str, event_name: str = "", event_date: str | None = None, rights: dict | None = None,
             people=None, source: str = "manual", actor: str = "clipper", asset_id: str = "", duration: float | None = None,
             transcript_path: str = "", title: str = "") -> dict:
    """Register (or find) the master at `path`. With `asset_id`, that asset becomes the master's asset (an inbox
    import); otherwise one is made from the rights given. Idempotent on the path."""
    path = (path or "").strip()
    if not path:
        raise ClipperError("give the master's path (s3://bucket/key or a local file)")
    if not (path.startswith("s3://") or Path(path).exists()):
        raise ClipperError(f"no such file: {path}")
    mid = master_id_for(path)
    have = db.get("clip_masters", "master_id", mid)
    if have:
        return have
    rights, people = dict(rights or {}), _people(people)
    if asset_id:
        a = db.get("assets", "asset_id", asset_id)
        if not a:
            raise ClipperError(f"no asset {asset_id}")
        # the inbox asset is the master: never drafted whole (worker.plan_new_clear_assets skips clip masters)
        db.update("assets", "asset_id", asset_id, {"probe": {**(a.get("probe") or {}), "clip_master": mid}, "moments": []})
        brand = a["brand_id"]
        event_name, event_date = event_name or a.get("event_name") or "", event_date or a.get("event_date")
        duration = duration or a.get("duration_s")
        people = people or _people(a.get("people"))
        rights = rights or {"license": a.get("license"), "owner": a.get("owner"), "territory": a.get("territory"),
                            "music_cleared": a.get("music_cleared"), "rights_verified": a.get("rights_verified")}
    else:
        row = master_asset_row(mid, path, brand, event_name, event_date, rights, people, duration, source, actor, title)
        if not db.get("assets", "asset_id", row["asset_id"]):
            db.insert("assets", row, upsert_key="asset_id")
        asset_id, brand = row["asset_id"], row["brand_id"]
    m = {"master_id": mid, "asset_id": asset_id, "path": path, "brand_id": brand, "event_name": event_name or "",
         "event_date": event_date or "", "duration_s": duration, "rights": rights, "people": people,
         "transcript_path": transcript_path or "", "source": source, "status": "pending", "error": "", "created_by": actor,
         "created_at": now_iso(), "analysed_at": None, "stats": {}}
    db.insert("clip_masters", m, upsert_key="master_id")
    db.audit(actor, "clip_master_registered", "clip_masters", mid, {"path": path, "source": source, "asset_id": asset_id})
    return db.get("clip_masters", "master_id", mid)


def register_from_inbox(db: DB, meta: dict, asset_id: str, path: str, actor: str = "media-inbox") -> dict | None:
    """media_inbox hook: a sidecar marked as a master (or a long video) is clipped instead of drafted whole."""
    if not is_master_sidecar(meta):
        return None
    return register(db, path, str(meta.get("brand") or "pln"), source=f"media-inbox/{meta.get('source') or ''}".rstrip("/"),
                    actor=actor, asset_id=asset_id, transcript_path=str(meta.get("transcript_path") or ""))


def episode_master_path(meta: dict, bucket: str, pol: dict | None = None) -> str:
    """The full master an episode sidecar points at, if it names a file: media.master / master_path (s3:// or a key in
    the inbox bucket) or an s3:// `master`. The pipeline's bare `master` key ("PLNstudio/...mp4") only counts when
    config/clipper.json `episode_master_bucket` says which bucket it lives in."""
    video = (".mp4", ".mov", ".m4v", ".mkv", ".mxf", ".webm", ".ts")
    mb = str((pol or policy()).get("episode_master_bucket") or "")
    for v, b in (((meta.get("media") or {}).get("master"), bucket), (meta.get("master_path"), bucket), (meta.get("master"), mb)):
        v = str(v or "").strip()
        if v.startswith("s3://"):
            return v
        if b and v and v.lower().endswith(video):
            return f"s3://{b}/{v.lstrip('/')}"
    return ""


def register_from_episode(db: DB, meta: dict, bucket: str, pol: dict, actor: str = "episode-inbox") -> dict | None:
    path = episode_master_path(meta, bucket)
    if not path:
        return None
    if db.get("clip_masters", "master_id", master_id_for(path)):
        return None
    srt = str((meta.get("media") or {}).get("master_srt") or "")
    return register(db, path, str(meta.get("property") or "pln"), str(meta.get("episode_title") or ""), meta.get("aired") or None,
                    rights={"pln_owned": True, "license": "PLN-owned master (PLN owns all rights)",
                            "owner": pol.get("owner", "Pro League Network"), "territory": pol.get("territory", ["WORLDWIDE"]),
                            "music_cleared": True},
                    source="episode-inbox", actor=actor, transcript_path=(f"s3://{bucket}/{srt}" if srt and not srt.startswith("s3://") else srt),
                    title=str(meta.get("episode_title") or meta.get("master") or ""))


def rights_for(db: DB, master: dict):
    from .rights import evaluate
    return evaluate(db.get("assets", "asset_id", master.get("asset_id") or "") or {})


# ---------------------------------------------------------------- signals -----------------------------------------

_EBUR_LOG = re.compile(r"\bt:\s*([0-9.]+)\s+TARGET:.*?\bM:\s*(-?[0-9.]+|-?inf|nan)", re.I)
_META_T = re.compile(r"pts_time:([0-9.]+)")
_META_M = re.compile(r"lavfi\.r128\.M=(-?[0-9.]+|-?inf|nan)", re.I)


def parse_loudness(text: str) -> list[tuple[float, float]]:
    """Momentary loudness [(t, LUFS)] from FFmpeg: `ametadata=print` lines (pts_time / lavfi.r128.M) or the ebur128
    verbose log (`t: 1.2 TARGET:-23 LUFS M: -18.4 ...`). Silence (-inf / nan) is left out."""
    out: list[tuple[float, float]] = []
    for m in _EBUR_LOG.finditer(text or ""):
        try:
            v = float(m.group(2))
        except ValueError:
            continue
        if v == v and abs(v) != float("inf"):
            out.append((float(m.group(1)), v))
    if out:
        return out
    t = None
    for line in (text or "").splitlines():
        mt = _META_T.search(line)
        if mt:
            t = float(mt.group(1))
            continue
        mm = _META_M.search(line)
        if mm and t is not None:
            try:
                v = float(mm.group(1))
            except ValueError:
                continue
            if v == v and abs(v) != float("inf"):
                out.append((t, v))
    return out


def loudness(src: str, run=subprocess.run, timeout: int = 1800) -> list[tuple[float, float]]:
    """Read the master's audio once: momentary (400 ms) loudness ten times a second."""
    proc = run(["ffmpeg", "-hide_banner", "-nostats", "-i", src, "-vn", "-af",
                "ebur128=metadata=1,ametadata=print:key=lavfi.r128.M:file=-", "-f", "null", "-"],
               capture_output=True, text=True, timeout=timeout)
    return parse_loudness((proc.stdout or "") + "\n" + (proc.stderr or ""))


def scenes(src: str, pol: dict) -> list[float]:
    from .ingest import detect_scenes
    return detect_scenes(src, float(pol.get("scene_threshold", 0.35)), limit=None, width=int(pol.get("scene_width", 320)),
                         timeout=3600)


def duration_of(src: str, run=subprocess.run) -> float:
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", src],
              capture_output=True, text=True, timeout=120).stdout
    try:
        return float((out or "").strip().splitlines()[0])
    except (ValueError, IndexError):
        return 0.0


def read_transcript(db: DB, master: dict, reader=None) -> list[dict]:
    """The master's transcript: its asset's, else its .srt/.vtt (local, or s3:// through `reader`)."""
    a = db.get("assets", "asset_id", master.get("asset_id") or "") or {}
    if a.get("transcript"):
        return a["transcript"]
    p = master.get("transcript_path") or ""
    if not p:
        return []
    if p.startswith("s3://"):
        from .episode_inbox import srt_cues
        if reader is None:
            from .ai_inbox import _s3_read as reader
        b, _, k = p[5:].partition("/")
        return srt_cues(reader(b, k).decode("utf-8", "replace"))
    from .ingest import parse_caption_file
    return parse_caption_file(Path(p))


def keyword_hits(brand_id: str, cues: list[dict], pol: dict) -> list[dict]:
    """Transcript cues naming a payoff: the brand's scout taxonomy and the clipper's own keywords."""
    from .scout import match_categories
    out = []
    for c in cues or []:
        text = c.get("text") or ""
        best = None
        for k in pol.get("keywords") or []:
            m = re.search(k["pattern"], text, re.I)
            if m and (best is None or k["weight"] > best["weight"]):
                best = {"weight": float(k["weight"]), "label": k["label"], "matched": m.group(0), "content_type": "highlight"}
        cats = match_categories(brand_id, text)
        if cats and (best is None or cats[0]["weight"] > best["weight"]):
            best = {"weight": float(cats[0]["weight"]), "label": cats[0]["label"], "matched": cats[0]["matched"],
                    "content_type": cats[0]["content_type"]}
        if best:
            out.append({"start": float(c["start"]), "end": float(c["end"]), **best})
    return out


def curves(duration: float, loud: list[tuple[float, float]], cuts: list[float], hits: list[dict], pol: dict) -> dict:
    """Per-second signals, each 0..1: L (loudness above the master's median, 3 s smoothed), S (scene cuts within 5 s),
    K (strongest keyword spoken in that second), and P, their weighted blend that windows are cut around."""
    n = max(1, int(duration + 0.999))
    per = [-70.0] * n
    for t, v in loud:
        i = int(t)
        if 0 <= i < n:
            per[i] = max(per[i], max(-70.0, v))
    voiced = [v for v in per if v > -70.0]
    rng = float(pol.get("loudness_range_lu", 10))
    raw = [0.0] * n
    if voiced:
        med = statistics.median(voiced)
        raw = [min(1.0, max(0.0, (v - med) / rng)) if v > -70.0 else 0.0 for v in per]
    L = [sum(raw[max(0, i - 1):i + 2]) / len(raw[max(0, i - 1):i + 2]) for i in range(n)]
    full = float(pol.get("scene_density_full", 3))
    S = [0.0] * n
    sc = sorted(cuts)
    j0 = 0
    for i in range(n):
        while j0 < len(sc) and sc[j0] < i - 5:
            j0 += 1
        j = j0
        while j < len(sc) and sc[j] < i + 5:
            j += 1
        S[i] = min(1.0, (j - j0) / full)
    K = [0.0] * n
    for h in hits:
        for i in range(max(0, int(h["start"])), min(n, int(h["end"]) + 1)):
            K[i] = max(K[i], h["weight"])
    pw = pol.get("prescore_weights") or {"loudness": 0.55, "scene": 0.2, "keywords": 0.25}
    tot = sum(pw.values()) or 1.0
    P = [(pw["loudness"] * L[i] + pw["scene"] * S[i] + pw["keywords"] * K[i]) / tot for i in range(n)]
    return {"n": n, "L": L, "S": S, "K": K, "P": P}


def _overlap(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def windows(duration: float, cv: dict, pol: dict, taken: list[tuple[float, float]] | None = None) -> list[dict]:
    """Non-overlapping windows around the curve's peaks, best first: a lead-in before the peak, a tail after it,
    stretched while the moment stays hot, 8-45 s, never overlapping each other or `taken`."""
    w = pol.get("window") or {}
    lo, hi = float(w.get("min_s", 8)), float(w.get("max_s", 45))
    lead, tail, ratio = float(w.get("lead_in_s", 7)), float(w.get("tail_s", 5)), float(w.get("extend_ratio", 0.5))
    limit = int(pol.get("max_windows", 40))
    P, n = cv["P"], cv["n"]
    busy = list(taken or [])
    out: list[dict] = []
    if duration <= 0:
        return out
    if duration <= lo:
        if not any(_overlap((0.0, duration), t) for t in busy):
            pk = max(range(n), key=lambda i: P[i])
            out.append({"start": 0.0, "end": round(duration, 2), "peak": min(duration, pk + 0.5), "pre": round(P[pk], 4)})
        return out
    for s in sorted(range(n), key=lambda i: (-P[i], i)):
        if P[s] <= 0.02 or len(out) >= limit:
            break
        peak = min(duration, s + 0.5)
        if any(a <= peak < b for a, b in busy):
            continue
        start, end = peak - lead, peak + tail
        k = s + 1
        while k < n and P[k] >= ratio * P[s] and (k + 0.5 + tail) - start <= hi:  # the crowd is still going
            end = max(end, k + 0.5 + tail)
            k += 1
        if end - start < lo:
            end = start + lo
        start, end = max(0.0, start), min(duration, end)
        if end - start < lo:  # at the edge of the master: grow the other way
            start, end = (0.0, min(duration, lo)) if start == 0.0 else (max(0.0, duration - lo), duration)
        for a, b in sorted(busy):
            if _overlap((start, end), (a, b)):
                if b <= peak:
                    start = max(start, b)
                elif a > peak:
                    end = min(end, a)
        if end - start < lo or not (start <= peak <= end) or any(_overlap((start, end), t) for t in busy):
            continue
        out.append({"start": round(start, 2), "end": round(end, 2), "peak": round(peak, 2), "pre": round(P[s], 4)})
        busy.append((start, end))
    if not out:  # nothing stands out (no audio, no cuts, no words): spread windows evenly, the vision pass judges them
        size = max(lo, min(hi, 20.0))
        step = max(size, duration / max(1, int(pol.get("survey_top", 20))))
        t = 0.0
        while t + lo <= duration and len(out) < limit:
            win = (t, min(duration, t + size))
            if not any(_overlap(win, b) for b in busy):
                out.append({"start": round(win[0], 2), "end": round(win[1], 2), "peak": round((win[0] + win[1]) / 2, 2), "pre": 0.0})
            t += step
    return out


def score(db: DB | None, brand_id: str, win: dict, cv: dict, hits: list[dict], vision: dict | None, people: list,
          pol: dict, lift_cache: dict | None = None) -> tuple[float, dict]:
    """0-100, a weighted blend (config `weights`) of the window's signals and scout's duration fit, personality and
    learned lift. Without a vision look the vision weight is left out (weights renormalised)."""
    from .scout import _duration_fit, learned_lift, taxonomy
    W = pol["weights"]
    a, b = int(win["start"]), max(int(win["start"]) + 1, int(win["end"] + 0.999))
    sl = slice(max(0, a), min(cv["n"], b))
    mine = [h for h in hits if h["start"] < win["end"] and h["end"] > win["start"]]
    top = max(mine, key=lambda h: h["weight"]) if mine else None
    ctype = (top or {}).get("content_type") or "highlight"
    lift_cache = lift_cache if lift_cache is not None else {}
    if db is not None and (brand_id, ctype) not in lift_cache:
        lift_cache[(brand_id, ctype)] = learned_lift(db, brand_id, ctype)
    learned = lift_cache.get((brand_id, ctype), (0.5, "neutral"))
    parts = {"loudness": (max(cv["L"][sl] or [0.0]), "crowd/commentary above the master's usual level"),
             "scene": (max(cv["S"][sl] or [0.0]), "scene cuts around it"),
             "keywords": (top["weight"] if top else 0.0, f"{top['label']} ('{top['matched']}')" if top else "no keyword"),
             "duration_fit": (_duration_fit(win["end"] - win["start"]), f"{win['end'] - win['start']:.0f}s"),
             "personality": (0.9 if people else 0.3, "named people in the master" if people else "nobody named"),
             "learned": (learned[0], learned[1])}
    if vision is not None:
        st = max(0, min(10, int(vision.get("strength") or 0))) / 10
        parts["vision"] = (st if vision.get("readable") else st * 0.3,
                           f"{vision.get('strength')}/10, {'readable' if vision.get('readable') else 'hard to follow'}")
    tot_w = sum(W[k] for k in parts)
    total = 100 * sum(W[k] * v for k, (v, _) in parts.items()) / (tot_w or 1)
    notes = []
    if vision and vision.get("wrong_sport"):
        total *= 0.3
        notes.append(f"not {brand_id} footage")
    safety = taxonomy().get("safety") or {}
    text = " ".join(h.get("matched", "") for h in mine)
    if safety.get("pattern") and re.search(safety["pattern"], text, re.I):
        total *= float(safety.get("multiplier", 0.6))
        notes.append("injury-adjacent: ranked down, never the hook")
    return round(min(100.0, total), 1), {"parts": {k: {"score": round(v, 3), "why": why, "weight": W[k]} for k, (v, why) in parts.items()},
                                          "content_type": ctype, "notes": notes}


# ---------------------------------------------------------------- detector ----------------------------------------

def _survey(db: DB, brand_id: str, src: str, cands: list[dict]) -> list[dict]:
    from .moment_finder import survey
    return survey(db, brand_id, src, cands)


DOWNLOAD_CHUNK = 8 * 1024 * 1024
DISK_HEADROOM = 512 * 1024 * 1024  # leave this much free beside the downloaded master


def _is_url(src: str) -> bool:
    return src.startswith(("http://", "https://"))


def download_master(url: str, max_bytes: int, dest_dir: str | None = None, opener=None, timeout: int = 60) -> Path:
    """Stream the master at url into a fresh temp directory (one sequential read) and return the file's path.

    Raises ClipperError, leaving nothing behind, when it is (or turns out to be) larger than max_bytes or than the free
    disk allows. The caller removes the file's directory when done."""
    work = Path(tempfile.mkdtemp(prefix="pln-master-", dir=dest_dir))
    out = work / "master"
    try:
        with (opener or urllib.request.urlopen)(url, timeout=timeout) as r:
            size = int(r.headers.get("Content-Length") or 0)
            if size > max_bytes:
                raise ClipperError(f"master is {size / 1e9:.1f} GB, over the {max_bytes / 1e9:.1f} GB download cap")
            free = shutil.disk_usage(work).free
            if size and size + DISK_HEADROOM > free:
                raise ClipperError(f"master is {size / 1e9:.1f} GB but only {free / 1e9:.1f} GB of disk is free")
            got = 0
            with out.open("wb") as f:
                while chunk := r.read(DOWNLOAD_CHUNK):
                    got += len(chunk)
                    if got > max_bytes:
                        raise ClipperError(f"master passed the {max_bytes / 1e9:.1f} GB download cap mid-download")
                    f.write(chunk)
            if size and got != size:
                raise ClipperError(f"master download was cut short ({got} of {size} bytes)")
        return out
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise


def _local_copy(src: str, pol: dict, fetch=None) -> tuple[str, Path | None, str]:
    """(what the passes should read, temp dir to remove or None, note for stats). URL mode when the download fails."""
    if not _is_url(src) or not pol.get("master_download", True):
        return src, None, ""
    cap = int(float(pol.get("master_download_max_gb", 20)) * 1024 ** 3)
    try:
        path = (fetch or download_master)(src, cap, pol.get("master_download_dir") or None)
    except Exception as e:  # noqa: BLE001 — too big / network / disk: read the URL directly, as before
        return src, None, f"url (download failed: {str(e)[:140]})"
    return str(path), Path(path).parent, "local copy"


def analyse(db: DB, master_id: str, resolve=None, probe_fn=None, loud_fn=None, scene_fn=None, survey_fn=None, reader=None,
            actor: str = "clipper", fetch=None) -> dict:
    """Find, look at and rank the master's moments; queue the best for cutting when its rights are clear.

    A master behind a URL is read once into a temp file (fetch, default download_master) and every pass reads that."""
    from .media import resolve_media
    pol = policy()
    m = db.get("clip_masters", "master_id", master_id)
    if not m:
        raise ClipperError(f"no master {master_id}")
    db.update("clip_masters", "master_id", master_id, {"status": "analysing", "error": ""})
    src, tmp, read_note = _local_copy((resolve or resolve_media)(m["path"]), pol, fetch)
    try:
        return _analyse(db, m, src, pol, read_note, probe_fn, loud_fn, scene_fn, survey_fn, reader, actor)
    finally:
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)


def _analyse(db: DB, m: dict, src: str, pol: dict, read_note: str, probe_fn, loud_fn, scene_fn, survey_fn, reader,
             actor: str) -> dict:
    master_id = m["master_id"]
    dur = float((probe_fn or duration_of)(src) or m.get("duration_s") or 0)
    if dur <= 0:
        raise ClipperError("couldn't read the master's duration (missing or unreadable file)")
    stats: dict = {"duration_s": round(dur, 2)}
    if read_note:
        stats["read_from"] = read_note
    try:
        loud = (loud_fn or loudness)(src)
    except Exception as e:  # noqa: BLE001 — a master with no audio track still has pictures
        loud, stats["loudness_error"] = [], str(e)[:160]
    try:
        cuts = (scene_fn or (lambda s: scenes(s, pol)))(src)
    except Exception as e:  # noqa: BLE001
        cuts, stats["scene_error"] = [], str(e)[:160]
    try:
        cues = read_transcript(db, m, reader)
    except Exception as e:  # noqa: BLE001
        cues, stats["transcript_error"] = [], str(e)[:160]
    hits = keyword_hits(m["brand_id"], cues, pol)
    cv = curves(dur, loud, cuts, hits, pol)
    kept = db.all("clip_candidates", "master_id=? AND status<>'candidate'", [master_id])
    wins = windows(dur, cv, pol, [(float(c["start_s"]), float(c["end_s"])) for c in kept])
    stats.update({"loudness_points": len(loud), "scene_cuts": len(cuts), "transcript_cues": len(cues), "keyword_hits": len(hits),
                  "windows": len(wins)})
    people = m.get("people") or []
    lift: dict = {}
    for w in wins:
        w["score"], w["detail"] = score(db, m["brand_id"], w, cv, hits, None, people, pol, lift)
    wins.sort(key=lambda w: -w["score"])
    look = wins[:int(pol.get("survey_top", 20))]
    seen: dict[int, dict] = {}
    if look:
        try:
            res = (survey_fn or _survey)(db, m["brand_id"], src, [{"start": w["start"], "end": w["end"], "i": i} for i, w in enumerate(look)])
            seen = {int(r["i"]): r for r in res if "i" in r}
            stats["vision"] = f"looked at {len(seen)} of {len(look)}"
        except Exception as e:  # noqa: BLE001 — no vision (throttled, unreadable frames): signals only, nothing auto-cut
            stats["vision"] = f"skipped: {str(e)[:160]}"
    rows = []
    for i, w in enumerate(wins):
        v = seen.get(i) if i < len(look) else None
        payoff = w["peak"]
        if v is not None:
            try:
                pt = float(v.get("payoff_t")) if v.get("payoff_t") is not None else None
            except (TypeError, ValueError):
                pt = None
            if pt is not None and w["start"] <= pt <= w["end"]:
                payoff = round(pt, 2)
            w["score"], w["detail"] = score(db, m["brand_id"], w, cv, hits, v, people, pol, lift)
        words = " ".join(c["text"] for c in cues if c["end"] > w["start"] and c["start"] < w["end"])[:300]
        sig = {"loudness": round(max(cv["L"][int(w["start"]):int(w["end"]) + 1] or [0]), 3),
               "scene": round(max(cv["S"][int(w["start"]):int(w["end"]) + 1] or [0]), 3),
               "keywords": [h["label"] for h in hits if h["start"] < w["end"] and h["end"] > w["start"]][:5],
               "peak_s": w["peak"], "pre": w["pre"], "words": words, **w["detail"]}
        if v is not None:
            sig["vision"] = {k: v.get(k) for k in ("readable", "strength", "payoff_t", "clear_frame", "wrong_sport", "what")}
        rows.append({"candidate_id": f"cc-{master_id[3:]}-{int(round(w['start'] * 1000))}", "master_id": master_id,
                     "start_s": w["start"], "end_s": w["end"], "payoff_s": payoff, "signals": sig, "score": w["score"],
                     "what": ((v or {}).get("what") or (f"{sig['keywords'][0]} around {_fmt(payoff)}" if sig["keywords"] else ""))[:200],
                     "status": "candidate", "asset_id": "", "thumb_path": "", "error": "", "created_at": now_iso(),
                     "updated_at": now_iso()})
    db.execute("DELETE FROM clip_candidates WHERE master_id=? AND status='candidate'", [master_id])
    if rows:
        db.insert_many("clip_candidates", rows, upsert_key="candidate_id")
    r = rights_for(db, m)
    stats["rights"] = r.as_dict()
    stats["queued"] = queue_best(db, master_id, pol, vision_ran=bool(seen)) if r.ok else []
    if not r.ok:
        stats["note"] = "rights blocked: candidates only, no drafts (" + "; ".join(r.blockers) + ")"
    db.update("clip_masters", "master_id", master_id, {"status": "done", "error": "", "analysed_at": now_iso(),
                                                       "duration_s": round(dur, 2), "stats": stats})
    db.audit(actor, "clip_master_analysed", "clip_masters", master_id,
             {"windows": len(rows), "queued": len(stats["queued"]), "vision": stats.get("vision", "")})
    return {"master_id": master_id, "candidates": len(rows), **stats}


def queue_best(db: DB, master_id: str, pol: dict | None = None, vision_ran: bool = True) -> list[str]:
    """The best `cut_top` candidates, scored at least `min_score_to_cut`, readable to the vision pass."""
    pol = pol or policy()
    if pol.get("require_vision", True) and not vision_ran:
        return []
    have = db.one("SELECT COUNT(*) AS n FROM clip_candidates WHERE master_id=? AND status IN ('queued','cut','promoted')", [master_id])
    room = int(pol.get("cut_top", 6)) - int((have or {}).get("n") or 0)
    out = []
    for c in db.all("clip_candidates", "master_id=? AND status='candidate'", [master_id], order="score DESC"):
        if len(out) >= room:
            break
        v = (c.get("signals") or {}).get("vision")
        if c["score"] < float(pol.get("min_score_to_cut", 45)):
            break
        if pol.get("require_vision", True) and not (v and v.get("readable") and not v.get("wrong_sport")):
            continue
        db.update("clip_candidates", "candidate_id", c["candidate_id"], {"status": "queued", "updated_at": now_iso()})
        out.append(c["candidate_id"])
    return out


# ---------------------------------------------------------------- cutter ------------------------------------------

def _store(f: Path, bucket: str | None, key: str, ctype: str, settings, put=None) -> str:
    if bucket:
        if put is None:
            from .predct import _put as put
        return put(f, bucket, key, ctype)
    dest = Path(settings.render_dir) / key  # local / dev: next to the other renders
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(f, dest)
    return str(dest)


def child_asset_row(master: dict, master_asset: dict, c: dict, media_path: str, info: dict, thumb: str = "") -> dict:
    from .ops_sources import clip_moments
    start, end = float(c["start_s"]), float(c["end_s"])
    dur = round(float(info.get("duration") or (end - start)), 2)
    payoff = float(c.get("payoff_s") if c.get("payoff_s") is not None else (start + end) / 2)
    what = c.get("what") or "The moment."
    intensity = round(max(0.05, min(1.0, float(c["score"]) / 100)), 2)
    moments = clip_moments(0.0, dur, payoff - start, (c.get("signals") or {}).get("keywords") or [], intensity, what, True)
    for mo in moments:
        if mo["kind"] in ("payoff", "finish"):
            mo.update({"t": round(payoff - start, 2), "what": what})
    people = [{"name": p["name"], "verified": False, "detected_by": "clipper: named for the master, not checked in this clip"}
              for p in master.get("people") or [] if p.get("name")]
    ev = master.get("event_name") or master_asset.get("event_name") or ""
    return {
        "asset_id": f"clip-{c['candidate_id'][3:]}", "brand_id": master_asset.get("brand_id") or master["brand_id"],
        "source_brand_name": master_asset.get("source_brand_name") or "",
        "title": f"{ev or master_asset.get('title') or 'Master'} — {what}"[:120], "description": what,
        "media_path": media_path, "media_present": True, "sha256": "", "content_id": c["candidate_id"],
        "parent_asset_id": master_asset.get("asset_id") or master.get("asset_id") or "",
        "provenance": f"{PROVENANCE}: {master['path']} {_fmt(start)}–{_fmt(end)} (score {c['score']:.0f})",
        "owner": master_asset.get("owner") or "", "license": master_asset.get("license") or "",
        "territory": master_asset.get("territory") or [], "rights_expires_at": master_asset.get("rights_expires_at"),
        "rights_verified": bool(master_asset.get("rights_verified")),
        "people_verified": False if people else bool(master_asset.get("people_verified")),
        "music_cleared": bool(master_asset.get("music_cleared")),
        "sponsors": master_asset.get("sponsors") or [], "sponsor_approved": bool(master_asset.get("sponsor_approved")),
        "people": people, "facts": [], "moments": moments, "flags": master_asset.get("flags") or {},
        "series": master_asset.get("series") or ev, "event_name": ev,
        "event_date": master.get("event_date") or master_asset.get("event_date") or None, "duration_s": dur,
        "width": info.get("width") or VERTICAL["w"], "height": info.get("height") or VERTICAL["h"],
        "has_audio": info.get("has_audio", True),
        "probe": {"clipper": {"master_id": master["master_id"], "candidate_id": c["candidate_id"], "window": [start, end],
                              "payoff_s": payoff, "score": c["score"], "thumb": thumb or None,
                              "signals": {k: (c.get("signals") or {}).get(k) for k in ("loudness", "scene", "keywords", "vision")}}},
        "transcript": [{**t, "start": round(max(0.0, t["start"] - start), 3), "end": round(min(end, t["end"]) - start, 3)}
                       for t in (master_asset.get("transcript") or []) if t["end"] > start and t["start"] < end],
        "is_sample": bool(master_asset.get("is_sample")), "ingested_at": now_iso(),
    }


def cut(db: DB, candidate_id: str, settings, bucket: str | None = None, resolve=None, put=None, crop_fn=None, draft_fn=None,
        actor: str = "clipper") -> dict:
    """Cut one candidate to 9:16, make it a child asset and draft it (when its rights are clear)."""
    from .media import _dims, _reframe, resolve_media, subject_x
    from .predct import _ff, _probe
    from .rights import evaluate
    c = db.get("clip_candidates", "candidate_id", candidate_id)
    m = db.get("clip_masters", "master_id", c["master_id"])
    ma = db.get("assets", "asset_id", m.get("asset_id") or "") or {}
    start, end = float(c["start_s"]), float(c["end_s"])
    src = (resolve or resolve_media)(m["path"])
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        out, thumb = work / "clip.mp4", work / "thumb.jpg"
        fx, framing = (crop_fn or subject_x)(src, [{"source_in": start, "source_out": end}])
        w, h = _dims(src)
        _ff("-ss", f"{start:.3f}", "-i", src, "-t", f"{end - start:.3f}", "-vf", _reframe(VERTICAL, w or 1920, h or 1080, fx),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out))
        info = _probe(str(out))
        at = max(0.0, min(info["duration"] - 0.1, float(c.get("payoff_s") or start) - start))
        _ff("-ss", f"{at:.3f}", "-i", str(out), "-frames:v", "1", "-vf", "scale=360:-2", str(thumb))
        base = f"social-agent/clipper/{m['master_id']}/{candidate_id}"
        media_path = _store(out, bucket, f"{base}.mp4", "video/mp4", settings, put)
        thumb_path = _store(thumb, bucket, f"{base}.jpg", "image/jpeg", settings, put) if thumb.exists() else ""
    row = child_asset_row(m, ma, c, media_path, info, thumb_path)
    row["probe"]["clipper"]["framing"] = framing
    db.insert("assets", row, upsert_key="asset_id")
    upd = {"asset_id": row["asset_id"], "thumb_path": thumb_path, "status": "cut", "error": "", "updated_at": now_iso()}
    r = evaluate(row)
    pack = None
    if r.ok:
        if draft_fn is None:
            from .editorial import generate_pack

            def draft_fn(aid):
                return generate_pack(db, aid, settings, actor=actor)
        pack = draft_fn(row["asset_id"])
        upd["status"] = "promoted"
    else:
        upd["error"] = "rights blocked, not drafted: " + "; ".join(r.blockers)
    db.update("clip_candidates", "candidate_id", candidate_id, upd)
    db.audit(actor, "clip_cut", "clip_candidates", candidate_id, {"asset_id": row["asset_id"], "drafted": r.ok, "framing": framing})
    return {"candidate_id": candidate_id, "asset_id": row["asset_id"], "status": upd["status"],
            "pack": (pack or {}).get("pack_id") if isinstance(pack, dict) else pack}


# ---------------------------------------------------------------- runner / page actions ---------------------------

def pending(db: DB) -> bool:
    return bool(db.one("SELECT master_id FROM clip_masters WHERE status='pending'")
                or db.one("SELECT candidate_id FROM clip_candidates WHERE status='queued'"))


def run_pending(db: DB, settings, bucket: str | None = None, limit: int = 1, actor: str = "clipper", **inject) -> list[dict]:
    """Runner step: analyse a pending master or two, then cut what is queued. Never raises."""
    out = []
    cut_kw = {k: inject[k] for k in ("resolve", "put", "crop_fn", "draft_fn") if k in inject}
    an_kw = {k: inject[k] for k in ("resolve", "probe_fn", "loud_fn", "scene_fn", "survey_fn", "reader", "fetch") if k in inject}
    try:
        todo = db.all("clip_masters", "status='pending'", order="created_at", limit=limit)
    except Exception:  # noqa: BLE001 — an older database without the table
        return out
    for m in todo:
        try:
            r = analyse(db, m["master_id"], actor=actor, **an_kw)
            out.append({"master_id": m["master_id"], "status": "done", "candidates": r["candidates"], "queued": len(r["queued"])})
        except Exception as e:  # noqa: BLE001 — one master failing never stops the runner
            db.update("clip_masters", "master_id", m["master_id"], {"status": "failed", "error": str(e)[:300], "analysed_at": now_iso()})
            out.append({"master_id": m["master_id"], "status": "failed", "error": str(e)[:120]})
    for c in db.all("clip_candidates", "status='queued'", order="score DESC", limit=12):
        try:
            out.append(cut(db, c["candidate_id"], settings, bucket, actor=actor, **cut_kw))
        except Exception as e:  # noqa: BLE001
            db.update("clip_candidates", "candidate_id", c["candidate_id"], {"status": "candidate", "error": f"cut failed: {str(e)[:280]}",
                                                                              "updated_at": now_iso()})
            out.append({"candidate_id": c["candidate_id"], "status": "failed", "error": str(e)[:120]})
    return out


def promote(db: DB, candidate_id: str, actor: str) -> None:
    """A person wants this one: cut and draft it on the next runner pass (its master's rights still apply)."""
    c = db.get("clip_candidates", "candidate_id", candidate_id)
    if not c:
        raise ClipperError("no such candidate")
    if c["status"] in ("queued", "cut", "promoted"):
        raise ClipperError("already cut or on its way")
    r = rights_for(db, db.get("clip_masters", "master_id", c["master_id"]) or {})
    if not r.ok:
        raise ClipperError("the master's rights are blocked: " + "; ".join(r.blockers) + ". Record them in Assets & rights first.")
    db.update("clip_candidates", "candidate_id", candidate_id, {"status": "queued", "error": "", "updated_at": now_iso()})
    db.audit(actor, "clip_promoted", "clip_candidates", candidate_id, {})


def reject(db: DB, candidate_id: str, actor: str, reason: str = "") -> None:
    c = db.get("clip_candidates", "candidate_id", candidate_id)
    if not c:
        raise ClipperError("no such candidate")
    db.update("clip_candidates", "candidate_id", candidate_id, {"status": "rejected", "updated_at": now_iso()})
    db.audit(actor, "clip_rejected", "clip_candidates", candidate_id, {"reason": reason})


def rerun(db: DB, master_id: str, actor: str) -> None:
    """Look again: open candidates are replaced; cut, queued and rejected ones stay (and are not suggested again)."""
    if not db.get("clip_masters", "master_id", master_id):
        raise ClipperError("no such master")
    db.update("clip_masters", "master_id", master_id, {"status": "pending", "error": ""})
    db.audit(actor, "clip_master_rerun", "clip_masters", master_id, {})


def overview(db: DB) -> list[dict]:
    """Masters newest first, with candidate counts by status and their ranked candidates."""
    out = []
    for m in db.all("clip_masters", order="created_at DESC", limit=100):
        cands = db.all("clip_candidates", "master_id=?", [m["master_id"]], order="score DESC")
        counts: dict[str, int] = {}
        for c in cands:
            counts[c["status"]] = counts.get(c["status"], 0) + 1
            c["start_fmt"], c["end_fmt"], c["payoff_fmt"] = _fmt(c["start_s"]), _fmt(c["end_s"]), _fmt(c.get("payoff_s") or c["start_s"])
        out.append({**m, "counts": counts, "candidates": cands, "duration_fmt": _fmt(m.get("duration_s") or 0)})
    return out
