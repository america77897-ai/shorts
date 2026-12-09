import os, re, uuid, time, shutil, subprocess, threading
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import Flask, request, jsonify, send_file, send_from_directory, abort

BASE = Path(__file__).parent
WORK = Path(os.environ.get("WORK_DIR", "/tmp/shorts"))
WORK.mkdir(parents=True, exist_ok=True)
MAX_MIN = int(os.environ.get("MAX_MINUTES", "8"))
MODEL_NAME = os.environ.get("WHISPER_MODEL", "tiny")
MAX_UPLOAD_MB = 300
VIDEO_EXT = (".mp4", ".mov", ".webm", ".mkv", ".m4v", ".avi")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

JOBS = {}
QUEUE = threading.Semaphore(1)  # по одному видео за раз (экономим память)
_model = None
_model_lock = threading.Lock()


class UserError(Exception):
    pass


# ---------- утилиты ----------
def run(cmd, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or "")[-800:])
    return p.stdout


def probe_duration(path):
    try:
        out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                   "-of", "csv=p=0", str(path)])
        return float(out.strip())
    except Exception:
        raise UserError("Не удалось прочитать видео. Проверьте, что это настоящий видеофайл.")


def has_video(path):
    try:
        out = run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                   "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)])
        return "video" in out
    except Exception:
        return False


def upd(job, pct, msg):
    job["progress"] = pct
    job["message"] = msg


def cleanup_old():
    now = time.time()
    for d in WORK.iterdir():
        try:
            if d.is_dir() and now - d.stat().st_mtime > 3600:
                shutil.rmtree(d, ignore_errors=True)
                JOBS.pop(d.name, None)
        except Exception:
            pass


# ---------- загрузка ----------
def download_direct(url, dest):
    with requests.get(url, stream=True, timeout=30, headers={"User-Agent": "Mozilla/5.0"}) as r:
        r.raise_for_status()
        if "text/html" in r.headers.get("content-type", ""):
            raise UserError("Ссылка ведёт на веб-страницу, а не на видеофайл.")
        size = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1024 * 512):
                size += len(chunk)
                if size > MAX_UPLOAD_MB * 1024 * 1024:
                    raise UserError(f"Файл больше {MAX_UPLOAD_MB} МБ.")
                f.write(chunk)


def download_ytdlp(url, d):
    out_tpl = str(d / "source.%(ext)s")
    last_err = ""
    for client in (None, "ios", "tv", "mweb"):
        cmd = ["yt-dlp", "--no-playlist", "--no-warnings",
               "-f", "bv*[height<=720]+ba/b[height<=720]/b",
               "--merge-output-format", "mp4", "--max-filesize", "400M",
               "-o", out_tpl]
        if client:
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
        cmd.append(url)
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        files = [f for f in d.glob("source.*") if f.suffix != ".part"]
        if p.returncode == 0 and files:
            return files[0]
        last_err = p.stderr or p.stdout or ""
        for f in d.glob("source.*"):
            f.unlink(missing_ok=True)
    low = last_err.lower()
    if "sign in" in low or "bot" in low or "cookies" in low:
        raise UserError("YouTube заблокировал загрузку с этого сервера (просит подтвердить, что вы не бот). "
                        "Скачайте видео себе и загрузите его во вкладке «Файл» или вставьте прямую ссылку на MP4.")
    if "private" in low or "unavailable" in low:
        raise UserError("Видео недоступно (приватное или удалено).")
    raise UserError("Не удалось скачать видео по ссылке. Попробуйте загрузить файл напрямую.")


def fetch_source(job, d, url, upload_path):
    if upload_path:
        return upload_path
    path = urlparse(url).path.lower()
    if path.endswith(VIDEO_EXT):
        upd(job, 5, "Скачиваю видео по прямой ссылке…")
        dest = d / ("source" + Path(path).suffix)
        try:
            download_direct(url, dest)
            return dest
        except UserError:
            raise
        except Exception:
            dest.unlink(missing_ok=True)  # пробуем yt-dlp
    upd(job, 5, "Скачиваю видео…")
    return download_ytdlp(url, d)


# ---------- распознавание речи ----------
def get_model():
    global _model
    with _model_lock:
        if _model is None:
            from faster_whisper import WhisperModel
            _model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8")
        return _model


def transcribe(audio, lang):
    model = get_model()
    segs, _ = model.transcribe(str(audio), language=None if lang == "auto" else lang,
                               vad_filter=True, beam_size=1)
    out = []
    for s in segs:
        t = s.text.strip()
        if t:
            out.append({"start": s.start, "end": s.end, "text": t})
    return out


# ---------- выбор моментов ----------
def even_clips(dur, L, n):
    res, t = [], 0.0
    while len(res) < n and t < dur - 3:
        res.append((t, min(t + L, dur)))
        t += L
    return res


def pick_clips(segs, dur, L, n):
    cands = []
    for i, s in enumerate(segs):
        start = s["start"]
        sel = [x for x in segs[i:] if x["end"] <= start + L + 4]
        if not sel:
            continue
        end = sel[-1]["end"]
        span = end - start
        if span < min(L * 0.5, dur - start):
            continue
        text = " ".join(x["text"] for x in sel)
        words = len(text.split())
        score = words / max(span, 1) + 0.15 * (text.count("?") + text.count("!"))
        if s["text"].endswith("?"):
            score += 0.3
        cands.append((score, start, end))
    cands.sort(reverse=True)
    chosen = []
    for _, s, e in cands:
        if all(e <= cs or s >= ce for cs, ce in chosen):
            chosen.append((s, e))
        if len(chosen) >= n:
            break
    if not chosen:
        return even_clips(dur, L, n)
    return sorted(chosen)


# ---------- субтитры ----------
def ass_time(t):
    t = max(t, 0)
    h, m, s = int(t // 3600), int(t % 3600 // 60), t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def chunks(seg, maxw=5):
    words = seg["text"].split()
    if not words:
        return []
    n = len(words)
    dur = seg["end"] - seg["start"]
    t, out = seg["start"], []
    for i in range(0, n, maxw):
        part = words[i:i + maxw]
        d = dur * len(part) / n
        out.append((t, t + d, " ".join(part)))
        t += d
    return out


def write_ass(path, segs, cs, ce):
    lines = ["[Script Info]", "ScriptType: v4.00+", "PlayResX: 720", "PlayResY: 1280",
             "WrapStyle: 0", "", "[V4+ Styles]",
             "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
             "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
             "Alignment,MarginL,MarginR,MarginV,Encoding",
             "Style: Default,DejaVu Sans,50,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
             "-1,0,0,0,100,100,0,0,1,4,1,2,50,50,260,1",
             "", "[Events]", "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text"]
    for seg in segs:
        if seg["end"] < cs or seg["start"] > ce:
            continue
        for t0, t1, txt in chunks(seg):
            a, b = max(t0, cs) - cs, min(t1, ce) - cs
            if b - a < 0.1:
                continue
            txt = txt.replace("{", "(").replace("}", ")").replace("\\", "")
            lines.append(f"Dialogue: 0,{ass_time(a)},{ass_time(b)},Default,,0,0,0,,{txt}")
    path.write_text("\n".join(lines), encoding="utf-8")


# ---------- рендер ----------
def render_clip(src, d, idx, cs, ce, segs, subs, fit):
    out = d / f"clip_{idx}.mp4"
    base = ("[0:v]split=2[a][b];[a]scale=720:1280:force_original_aspect_ratio=increase,"
            "crop=720:1280,boxblur=20:5[bg];[b]scale=720:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2[v0]"
            if fit else
            "[0:v]scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280[v0]")
    if subs and segs:
        ass = f"clip_{idx}.ass"
        write_ass(d / ass, segs, cs, ce)
        fc = base + f";[v0]subtitles={ass}[v]"
    else:
        fc = base + ";[v0]null[v]"
    cmd = ["ffmpeg", "-y", "-ss", f"{cs:.2f}", "-t", f"{ce - cs:.2f}", "-i", str(src),
           "-filter_complex", fc, "-map", "[v]", "-map", "0:a?",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
           "-r", "30", "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out.name]
    run(cmd, cwd=str(d))
    return out


def process(jid, url, upload_path, opts):
    job = JOBS[jid]
    d = WORK / jid
    try:
        upd(job, 1, "В очереди…")
        with QUEUE:
            src = fetch_source(job, d, url, upload_path)
            upd(job, 15, "Проверяю видео…")
            if not has_video(src):
                raise UserError("В файле нет видео.")
            full = probe_duration(src)
            dur = min(full, MAX_MIN * 60)
            note = f" (анализирую первые {MAX_MIN} мин)" if full > dur else ""
            L = opts["length"]
            segs = []
            if opts["subs"]:
                upd(job, 20, "Распознаю речь…" + note)
                audio = d / "audio.wav"
                run(["ffmpeg", "-y", "-i", str(src), "-t", str(dur), "-vn", "-ac", "1",
                     "-ar", "16000", str(audio)])
                segs = transcribe(audio, opts["lang"])
                if not segs:
                    upd(job, 55, "Речь не найдена — режу на равные части…")
            upd(job, 58, "Выбираю лучшие моменты…")
            ranges = pick_clips(segs, dur, L, opts["clips"]) if segs else even_clips(dur, L, opts["clips"])
            if not ranges:
                raise UserError("Видео слишком короткое.")
            clips = []
            for i, (s, e) in enumerate(ranges, 1):
                upd(job, 60 + int(38 * (i - 1) / len(ranges)), f"Делаю шорт {i} из {len(ranges)}…")
                cs, ce = max(0, s - 0.3), min(dur, e + 0.5)
                render_clip(src, d, i, cs, ce, segs, opts["subs"], opts["fit"])
                text = " ".join(x["text"] for x in segs if x["start"] >= cs and x["end"] <= ce)[:140]
                clips.append({"name": f"clip_{i}.mp4", "start": round(cs), "end": round(ce), "text": text})
            job["clips"] = clips
            for f in d.glob("source.*"):
                f.unlink(missing_ok=True)
            (d / "audio.wav").unlink(missing_ok=True)
            upd(job, 100, "Готово!")
            job["status"] = "done"
    except UserError as e:
        job["status"], job["error"] = "error", str(e)
    except Exception as e:
        job["status"], job["error"] = "error", "Ошибка обработки: " + str(e)[-300:]


# ---------- маршруты ----------
@app.get("/")
def index():
    return send_from_directory(BASE, "index.html")


@app.get("/health")
def health():
    return "ok"


@app.post("/api/jobs")
def create_job():
    cleanup_old()
    url = (request.form.get("url") or "").strip()
    f = request.files.get("file")
    if not url and not f:
        return jsonify(error="Вставьте ссылку или выберите файл."), 400
    if url and not re.match(r"^https?://", url):
        return jsonify(error="Ссылка должна начинаться с http:// или https://"), 400
    try:
        opts = {
            "clips": min(max(int(request.form.get("clips", 3)), 1), 5),
            "length": min(max(int(request.form.get("length", 30)), 10), 90),
            "subs": request.form.get("subs", "1") == "1",
            "fit": request.form.get("fit", "fill") == "fit",
            "lang": request.form.get("lang", "auto") if re.match(r"^[a-z]{2,4}$", request.form.get("lang", "auto")) else "auto",
        }
    except ValueError:
        return jsonify(error="Неверные настройки."), 400
    jid = uuid.uuid4().hex[:12]
    d = WORK / jid
    d.mkdir(parents=True)
    upload_path = None
    if f:
        ext = Path(f.filename or "").suffix.lower()
        if ext not in VIDEO_EXT:
            shutil.rmtree(d, ignore_errors=True)
            return jsonify(error="Поддерживаются файлы: " + ", ".join(VIDEO_EXT)), 400
        upload_path = d / ("source" + ext)
        f.save(upload_path)
    JOBS[jid] = {"id": jid, "status": "running", "progress": 0, "message": "Запуск…", "clips": [], "error": None}
    threading.Thread(target=process, args=(jid, url, upload_path, opts), daemon=True).start()
    return jsonify(id=jid)


@app.get("/api/jobs/<jid>")
def job_status(jid):
    job = JOBS.get(jid)
    if not job:
        return jsonify(error="Задача не найдена (возможно, сервер перезапускался). Попробуйте снова."), 404
    return jsonify(job)


@app.get("/files/<jid>/<name>")
def get_file(jid, name):
    if not re.fullmatch(r"[0-9a-f]{12}", jid) or not re.fullmatch(r"clip_\d+\.mp4", name):
        abort(404)
    p = WORK / jid / name
    if not p.exists():
        abort(404)
    return send_file(p, mimetype="video/mp4", as_attachment=request.args.get("dl") == "1",
                     download_name=f"short_{name[5:]}")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), threaded=True)
