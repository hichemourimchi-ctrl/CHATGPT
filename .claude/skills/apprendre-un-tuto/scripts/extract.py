#!/usr/bin/env python3
"""Prépare une vidéo tuto pour que Claude puisse la « regarder ».

Usage :
    python3 extract.py <fichier.mp4 | URL> --out <dossier> [--interval S] [--max-frames N]

Produit dans <dossier> :
    video.*          la vidéo (copiée ou téléchargée avec yt-dlp)
    frames/fNNN.jpg  une image toutes les S secondes
    sheets/sNN.jpg   planches 3x3 de ces images (à lire dans l'ordre)
    transcript.txt   la parole, si une source est disponible
    gemini.md        l'analyse image + son de Gemini, si GEMINI_API_KEY est défini
    manifest.json    le résumé de tout ça (durée, horodatage de chaque image, sources)

Dépendances : ffmpeg/ffprobe. Optionnel : yt-dlp (URL), GEMINI_API_KEY (son + image),
faster-whisper ou openai-whisper (transcription locale).
"""
import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

GEMINI_BASE = "https://generativelanguage.googleapis.com"
GEMINI_PROMPT = """Tu regardes un tutoriel vidéo. Réponds en français, en Markdown, avec :
1. **Transcription** : tout ce qui est dit, horodaté [mm:ss].
2. **Texte à l'écran** : titres, commandes, prompts, réglages, URLs visibles, horodatés.
3. **Étapes** : la liste ordonnée des actions montrées, avec les valeurs exactes (commandes, boutons, paramètres).
4. **Objectif et prérequis** : ce que le tuto permet de faire et ce qu'il faut avant de commencer.
N'invente rien : écris « inaudible » ou « illisible » quand tu n'es pas sûr."""


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, text=True, capture_output=True, **kw)


def is_url(s):
    return s.startswith(("http://", "https://"))


def fetch_video(source, out):
    """Copie le fichier local ou télécharge l'URL. Renvoie (chemin vidéo, chemin sous-titres|None)."""
    if not is_url(source):
        src = Path(source).expanduser()
        if not src.is_file():
            sys.exit(f"Fichier introuvable : {src}")
        dst = out / f"video{src.suffix or '.mp4'}"
        shutil.copyfile(src, dst)
        return dst, None
    if not shutil.which("yt-dlp"):
        sys.exit("yt-dlp n'est pas installé : `pip install yt-dlp` (ou fournis le fichier vidéo).")
    subprocess.run(
        ["yt-dlp", "--no-playlist", "-f", "mp4/bv*+ba/b", "--merge-output-format", "mp4",
         "--write-subs", "--write-auto-subs", "--sub-langs", "fr.*,en.*", "--convert-subs", "srt",
         "-o", str(out / "video.%(ext)s"), source],
        check=True,
    )
    videos = [p for p in out.glob("video.*") if p.suffix in (".mp4", ".mkv", ".webm", ".mov")]
    if not videos:
        sys.exit("Téléchargement échoué : aucune vidéo trouvée.")
    subs = sorted(out.glob("video*.srt"))
    return videos[0], (subs[0] if subs else None)


def duration_of(video):
    r = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)])
    return float(r.stdout.strip() or 0)


def has_audio(video):
    r = run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
             "-of", "csv=p=0", str(video)])
    return bool(r.stdout.strip())


def extract_frames(video, out, interval):
    frames = out / "frames"
    sheets = out / "sheets"
    frames.mkdir(exist_ok=True)
    sheets.mkdir(exist_ok=True)
    run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vf", f"fps=1/{interval},scale=540:-2",
         "-q:v", "3", str(frames / "f%03d.jpg")])
    run(["ffmpeg", "-v", "error", "-y", "-i", str(frames / "f%03d.jpg"),
         "-vf", "scale=320:-2,tile=3x3:padding=6:color=white", "-q:v", "3", str(sheets / "s%02d.jpg")])
    return sorted(frames.glob("f*.jpg")), sorted(sheets.glob("s*.jpg"))


def srt_to_text(srt):
    lines, last, stamp = [], None, "00:00:00"
    for line in srt.read_text(errors="ignore").splitlines():
        line = line.strip()
        if not line or line.isdigit():
            continue
        if "-->" in line:
            stamp = line.split(",")[0]
            continue
        if line != last:
            lines.append(f"[{stamp}] {line}")
            last = line
    return "\n".join(lines)


def whisper_transcribe(audio):
    try:
        from faster_whisper import WhisperModel
        model = WhisperModel("small", compute_type="int8")
        segs, _ = model.transcribe(str(audio))
        return "\n".join(f"[{int(s.start)//60:02d}:{int(s.start)%60:02d}] {s.text.strip()}" for s in segs)
    except ImportError:
        pass
    try:
        import whisper
        res = whisper.load_model("small").transcribe(str(audio))
        return "\n".join(f"[{int(s['start'])//60:02d}:{int(s['start'])%60:02d}] {s['text'].strip()}"
                         for s in res["segments"])
    except ImportError:
        return None


def gemini_analyze(video, key, model):
    """Envoie la vidéo à Gemini (File API) et renvoie son analyse en Markdown."""
    data = video.read_bytes()
    mime = "video/mp4" if video.suffix == ".mp4" else f"video/{video.suffix.lstrip('.')}"
    start = urllib.request.Request(
        f"{GEMINI_BASE}/upload/v1beta/files", method="POST",
        data=json.dumps({"file": {"display_name": video.name}}).encode(),
        headers={"x-goog-api-key": key, "Content-Type": "application/json",
                 "X-Goog-Upload-Protocol": "resumable", "X-Goog-Upload-Command": "start",
                 "X-Goog-Upload-Header-Content-Length": str(len(data)),
                 "X-Goog-Upload-Header-Content-Type": mime})
    with urllib.request.urlopen(start, timeout=60) as r:
        upload_url = r.headers["x-goog-upload-url"]
    up = urllib.request.Request(upload_url, method="POST", data=data, headers={
        "Content-Length": str(len(data)), "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize"})
    with urllib.request.urlopen(up, timeout=600) as r:
        f = json.load(r)["file"]
    for _ in range(60):  # la vidéo doit être ACTIVE avant d'être analysée
        if f.get("state") == "ACTIVE":
            break
        if f.get("state") == "FAILED":
            raise RuntimeError("Gemini n'a pas pu traiter la vidéo.")
        time.sleep(5)
        req = urllib.request.Request(f"{GEMINI_BASE}/v1beta/{f['name']}", headers={"x-goog-api-key": key})
        with urllib.request.urlopen(req, timeout=60) as r:
            f = json.load(r)
    body = {"contents": [{"parts": [{"file_data": {"mime_type": mime, "file_uri": f["uri"]}},
                                    {"text": GEMINI_PROMPT}]}]}
    gen = urllib.request.Request(
        f"{GEMINI_BASE}/v1beta/models/{model}:generateContent", method="POST",
        data=json.dumps(body).encode(),
        headers={"x-goog-api-key": key, "Content-Type": "application/json"})
    with urllib.request.urlopen(gen, timeout=600) as r:
        res = json.load(r)
    return "\n".join(p.get("text", "") for p in res["candidates"][0]["content"]["parts"])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="fichier vidéo ou URL (YouTube, Instagram, TikTok…)")
    ap.add_argument("--out", required=True, help="dossier de travail (créé s'il n'existe pas)")
    ap.add_argument("--interval", type=float, help="secondes entre deux images (auto par défaut)")
    ap.add_argument("--max-frames", type=int, default=45, help="nombre d'images visé en mode auto")
    args = ap.parse_args()

    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg est requis (apt-get install -y ffmpeg / brew install ffmpeg).")
    out = Path(args.out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)

    video, subs = fetch_video(args.source, out)
    dur = duration_of(video)
    interval = args.interval or max(1.0, math.ceil(dur / args.max_frames))
    frames, sheets = extract_frames(video, out, interval)

    manifest = {"source": args.source, "video": str(video), "duration_s": round(dur, 1),
                "interval_s": interval,
                "frames": [{"file": str(p), "t_approx_s": round(i * interval, 1)} for i, p in enumerate(frames)],
                "sheets": [str(p) for p in sheets], "transcript": None, "transcript_source": None,
                "gemini": None, "notes": []}

    audio = has_audio(video)
    text = None
    if subs:
        text, manifest["transcript_source"] = srt_to_text(subs), "sous-titres"
    elif audio:
        wav = out / "audio.wav"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
        text = whisper_transcribe(wav)
        if text:
            manifest["transcript_source"] = "whisper local"
    if text:
        (out / "transcript.txt").write_text(text)
        manifest["transcript"] = str(out / "transcript.txt")

    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if key:
        try:
            g = gemini_analyze(video, key, os.environ.get("GEMINI_MODEL", "gemini-2.5-flash"))
            (out / "gemini.md").write_text(g)
            manifest["gemini"] = str(out / "gemini.md")
        except Exception as e:  # on continue avec les images seules
            manifest["notes"].append(f"Gemini a échoué : {e}")
    if audio and not text and not manifest["gemini"]:
        manifest["notes"].append(
            "La vidéo a du son mais rien ne l'a transcrit : définis GEMINI_API_KEY "
            "(clé gratuite sur aistudio.google.com) ou installe faster-whisper.")
    if not audio:
        manifest["notes"].append("La vidéo n'a pas de piste audio.")

    (out / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    print(f"Durée : {dur:.0f} s · {len(frames)} images (1 toutes les {interval:g} s) · {len(sheets)} planches")
    print(f"Transcription : {manifest['transcript_source'] or 'aucune'} · Gemini : {'oui' if manifest['gemini'] else 'non'}")
    for n in manifest["notes"]:
        print(f"Note : {n}")
    print(f"Manifeste : {out / 'manifest.json'}")


if __name__ == "__main__":
    main()
