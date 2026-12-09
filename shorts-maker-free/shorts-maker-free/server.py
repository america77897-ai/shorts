import os, json, uuid, glob, subprocess, threading
from flask import Flask, request, jsonify, send_from_directory, send_file

app = Flask(__name__)
JOBS, BASE = {}, "/tmp/jobs"
os.makedirs(BASE, exist_ok=True)
if os.environ.get("COOKIES"):
    open("/tmp/cookies.txt", "w").write(os.environ["COOKIES"])

def ts(x):
    h, m, s = int(x // 3600), int(x % 3600 // 60), x % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")

def parse_subs(path):
    ev = []
    for e in json.load(open(path)).get("events", []):
        if "segs" not in e: continue
        t = "".join(s.get("utf8", "") for s in e["segs"]).replace("\n", " ").strip()
        if t:
            s = e["tStartMs"] / 1000
            ev.append([s, s + e.get("dDurationMs", 2000) / 1000, t])
    for i in range(len(ev) - 1):
        ev[i][1] = min(ev[i][1], ev[i + 1][0])
    return ev

def duration(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", p], capture_output=True, text=True)
    return float(r.stdout.strip())

def run(jid, url, L, n, lang):
    j, d = JOBS[jid], f"{BASE}/{jid}"
    os.makedirs(d)
    try:
        j["status"] = "Скачиваю видео…"
        cmd = ["yt-dlp", "-f", "bv*[height<=720]+ba/b[height<=720]/b", "--merge-output-format", "mp4",
               "--write-subs", "--write-auto-subs", "--sub-langs", f"{lang}.*", "--sub-format", "json3",
               "--no-playlist", "-o", d + "/src.%(ext)s", url]
        if os.path.exists("/tmp/cookies.txt"):
            cmd += ["--cookies", "/tmp/cookies.txt"]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise Exception((r.stderr.strip().splitlines() or ["yt-dlp error"])[-1])
        subs_f = glob.glob(d + "/src*.json3")
        if not subs_f:
            raise Exception("У этого видео нет субтитров на выбранном языке")
        subs = parse_subs(subs_f[0])
        D = duration(d + "/src.mp4")
        L = min(L, D)
        step = max(L, (D - L) / max(n - 1, 1))
        for i in range(n):
            cs = min(i * step, D - L)
            if cs + 1 > D: break
            near = [x for x in subs if abs(x[1] - (cs + L)) < 5]
            ce = min(min(near, key=lambda x: abs(x[1] - cs - L))[1] if near else cs + L, cs + 59, D)
            j["status"] = f"Делаю шортс {i + 1} из {n}…"
            with open(f"{d}/c{i}.srt", "w") as f:
                k = 1
                for s, e, t in subs:
                    if e > cs and s < ce:
                        f.write(f"{k}\n{ts(max(s, cs) - cs)} --> {ts(min(e, ce) - cs)}\n{t}\n\n")
                        k += 1
            vf = ("split[a][b];[a]scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,boxblur=25[bg];"
                  "[b]scale=720:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,"
                  f"subtitles=c{i}.srt:force_style='FontName=DejaVu Sans,Bold=1,FontSize=11,Outline=2,Alignment=2,MarginV=45'")
            r = subprocess.run(["ffmpeg", "-y", "-ss", str(cs), "-t", str(ce - cs), "-i", "src.mp4", "-vf", vf,
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-c:a", "aac",
                                f"short{i + 1}.mp4"], cwd=d, capture_output=True, text=True)
            if r.returncode != 0:
                raise Exception("ffmpeg: " + r.stderr.strip().splitlines()[-1])
            j["clips"].append({"name": f"short{i + 1}.mp4", "start": round(cs), "end": round(ce)})
        j["status"], j["done"] = "Готово", True
    except Exception as e:
        j["error"] = str(e)

@app.get("/")
def home():
    return send_file("/app/index.html")

@app.post("/api/jobs")
def create():
    b = request.get_json()
    jid = uuid.uuid4().hex[:10]
    JOBS[jid] = {"status": "В очереди…", "clips": [], "done": False, "error": None}
    threading.Thread(target=run, daemon=True, args=(
        jid, b["url"], int(b.get("len", 30)), min(int(b.get("count", 3)), 8), b.get("lang", "ru"))).start()
    return jsonify(id=jid)

@app.get("/api/jobs/<jid>")
def status(jid):
    return jsonify(JOBS.get(jid, {"error": "Задача не найдена (контейнер мог перезапуститься)"}))

@app.get("/api/files/<jid>/<name>")
def files(jid, name):
    return send_from_directory(f"{BASE}/{jid}", name, as_attachment=request.args.get("dl") == "1")

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080, threaded=True)
