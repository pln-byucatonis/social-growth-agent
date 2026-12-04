"""Branded end card: ~1.5 s in the brand's colours (name + call to action, the logo when there is one) added to the
end of a finished render, only when the platform's length limit leaves room.

Kits are in config/brand_kits.json. Switch all end cards off with the settings switch `endcards:on` = 0, or one
brand with `enabled: false` in its kit. A failed end card never fails the render: the post goes out without it."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from .config import CONFIG_DIR, ROOT
from .db import DB

SWITCH = "endcards:on"
FPS = 30


def kits() -> dict:
    try:
        return json.loads((CONFIG_DIR / "brand_kits.json").read_text())
    except FileNotFoundError:
        return {"defaults": {}, "brands": {}}


def kit_for(brand_id: str) -> dict:
    k = kits()
    out = {"primary": "#0B1F3A", "secondary": "#F5C518", "text": "#FFFFFF", "logo_key": "", "cta": "Follow for more",
           "seconds": 1.5, "enabled": True, **(k.get("defaults") or {}), **((k.get("brands") or {}).get(brand_id) or {})}
    if not out.get("name"):
        from .accounts import load_brands
        out["name"] = next((b["name"] for b in load_brands() if b["brand_id"] == brand_id), brand_id or "")
    return out


def switched_on(db: DB) -> bool:
    if os.environ.get("PLN_ENDCARDS_DISABLED") == "1":  # tests that measure render length opt out
        return False
    try:
        return (db.kv_get(SWITCH, "1") or "1").strip().lower() not in ("0", "off", "false", "no")
    except Exception:  # noqa: BLE001
        return True


def _hex(c: str) -> str:
    c = (c or "").strip().lstrip("#")
    return "0x" + (c if len(c) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in c) else "000000")


def _logo(key: str) -> str | None:
    if not key:
        return None
    if key.startswith("s3://"):
        from .media import resolve_media
        try:
            return resolve_media(key)
        except Exception:  # noqa: BLE001
            return None
    p = Path(key) if Path(key).is_absolute() else ROOT / key
    return str(p) if p.exists() else None


def plan(db: DB, v: dict, duration: float, max_s: float | None, font: str | None) -> tuple[dict | None, str]:
    """(kit, "") when an end card should be added, else (None, why not)."""
    if not switched_on(db):
        return None, f"end cards switched off ({SWITCH})"
    kit = kit_for(v.get("brand_id") or "")
    if not kit.get("enabled", True):
        return None, "end card off for this brand"
    if not font:
        return None, "no font for the end card text"
    secs = float(kit.get("seconds") or 1.5)
    if max_s and duration + secs > float(max_s):
        return None, f"no room: {duration:.1f}s + {secs:g}s end card is over the {float(max_s):g}s limit"
    return kit, ""


def append(db: DB, video: Path, v: dict, out: dict, has_audio: bool, duration: float, outdir: Path,
           font: str | None) -> dict:
    """Add the end card to `video` in place. Returns what happened (recorded with the render)."""
    max_s = ((v.get("validation") or {}).get("spec") or {}).get("max_s")
    kit, why = plan(db, v, duration, max_s, font)
    if not kit:
        return {"added": False, "why": why}
    W, H, secs = int(out["w"]), int(out["h"]), float(kit.get("seconds") or 1.5)
    name_f, cta_f = outdir / "endcard_name.txt", outdir / "endcard_cta.txt"
    name_f.write_text(kit["name"])
    cta_f.write_text(kit.get("cta") or "")
    inputs = ["-i", str(video), "-f", "lavfi", "-i", f"color=c={_hex(kit['primary'])}:s={W}x{H}:r={FPS}:d={secs}"]
    n = 2
    if has_audio:
        inputs += ["-f", "lavfi", "-t", f"{secs}", "-i", "anullsrc=r=48000:cl=stereo"]
        a_in, n = n, n + 1
    logo = _logo(kit.get("logo_key") or "")
    if logo:
        inputs += ["-loop", "1", "-t", f"{secs}", "-i", logo]
        l_in, n = n, n + 1
    card = (f"[1:v]drawbox=x=iw*0.2:y=ih*0.585:w=iw*0.6:h=ih*0.008:color={_hex(kit['secondary'])}:t=fill,"
            f"drawtext=fontfile={font}:textfile={name_f}:fontsize={int(W * 0.075)}:fontcolor={_hex(kit['text'])}:"
            f"x=(w-text_w)/2:y=h*0.5-text_h,"
            f"drawtext=fontfile={font}:textfile={cta_f}:fontsize={int(W * 0.048)}:fontcolor={_hex(kit['secondary'])}:"
            f"x=(w-text_w)/2:y=h*0.62,fade=t=in:st=0:d=0.25")
    parts = [card + ("[ecb]" if logo else ",format=yuv420p,setsar=1[ec]")]
    if logo:
        parts.append(f"[{l_in}:v]scale={int(W * 0.34)}:-1[lg]")
        parts.append("[ecb][lg]overlay=(W-w)/2:H*0.22,format=yuv420p,setsar=1[ec]")
    parts.append(f"[0:v]fps={FPS},format=yuv420p,setsar=1[mv]")
    if has_audio:
        parts.append("[0:a]aformat=sample_rates=48000:channel_layouts=stereo[a0]")
        parts.append(f"[{a_in}:a]aformat=sample_rates=48000:channel_layouts=stereo[a1]")
        parts.append("[mv][a0][ec][a1]concat=n=2:v=1:a=1[v][a]")
    else:
        parts.append("[mv][ec]concat=n=2:v=1:a=0[v]")
    tmp = outdir / "video_endcard.mp4"
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", ";".join(parts), "-map", "[v]"]
    if has_audio:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "160k"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(tmp)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except (subprocess.TimeoutExpired, OSError) as e:
        return {"added": False, "why": f"end card failed: {str(e)[:160]}"}
    finally:
        for f in (name_f, cta_f):
            f.unlink(missing_ok=True)
    if proc.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        return {"added": False, "why": "end card failed: " + (proc.stderr or "")[-200:]}
    os.replace(tmp, video)
    return {"added": True, "seconds": secs, "brand_id": v.get("brand_id") or "", "cta": kit.get("cta") or "",
            "logo": bool(logo), "total_s": round(duration + secs, 2)}
