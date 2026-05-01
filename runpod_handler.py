"""
RunPod FaceSwap Handler
=======================
Worker qui tourne à l'intérieur du container Docker RunPod Serverless.
Même pipeline que modal_processor.py mais adapté pour RunPod.

Entrée (job["input"]) :
    job_id      : str
    folder_id   : str    (ID Drive du dossier job)
    chat_id     : str
    image_ext   : str    (jpg / png)
    quality     : str    (rp_v1 / rp_v2 / rp_v3)
    face_index  : int    (0-3, ou -1 = tous)
"""

import os
import runpod

# ── Helpers Drive ─────────────────────────────────────────────────────────────

def _build_drive(token_b64: str):
    import base64, json
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    token_json = base64.b64decode(token_b64).decode()
    creds = Credentials.from_authorized_user_info(json.loads(token_json))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _download(drive_svc, name: str, folder_id: str, local_path: str):
    from googleapiclient.http import MediaIoBaseDownload
    import io
    q = f"name='{name}' and '{folder_id}' in parents and trashed=false"
    res = drive_svc.files().list(q=q, fields="files(id)").execute()
    files = res.get("files", [])
    if not files:
        raise FileNotFoundError(f"{name} introuvable dans Drive (folder {folder_id})")
    fid = files[0]["id"]
    req = drive_svc.files().get_media(fileId=fid)
    with open(local_path, "wb") as f:
        dl = MediaIoBaseDownload(f, req)
        done = False
        while not done:
            _, done = dl.next_chunk()


def _upload(drive_svc, local_path: str, name: str, folder_id: str) -> str:
    from googleapiclient.http import MediaFileUpload
    media = MediaFileUpload(local_path, resumable=True)
    f = drive_svc.files().create(
        body={"name": name, "parents": [folder_id]},
        media_body=media, fields="id",
    ).execute()
    return f["id"]


def _share(drive_svc, file_id: str) -> str:
    drive_svc.permissions().create(
        fileId=file_id, body={"role": "reader", "type": "anyone"},
    ).execute()
    return f"https://drive.google.com/file/d/{file_id}/view"


def _tg(token: str, chat_id: str, text: str):
    import requests
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text, "parse_mode": "Markdown"},
            timeout=10,
        )
    except Exception as e:
        print(f"Telegram error: {e}")


def _tg_video(token: str, chat_id: str, path: str, caption: str):
    import requests
    size_mb = os.path.getsize(path) / (1024 * 1024)
    if size_mb >= 50:
        _tg(token, chat_id, caption + f"\n\n⚠️ Vidéo {size_mb:.0f} MB > 50 MB — télécharge depuis Drive.")
        return
    try:
        with open(path, "rb") as f:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendVideo",
                data={"chat_id": chat_id, "caption": caption, "parse_mode": "Markdown"},
                files={"video": f}, timeout=300,
            )
        if not resp.ok:
            _tg(token, chat_id, caption)
    except Exception as e:
        print(f"Telegram video error: {e}")
        _tg(token, chat_id, caption)


def _tg_delete_prompt(token: str, chat_id: str, drive_file_id: str):
    import requests, json as _json
    keyboard = {"inline_keyboard": [[
        {"text": "🗑 Supprimer de Drive", "callback_data": f"del_drive_{drive_file_id}"},
        {"text": "💾 Garder",             "callback_data": "del_drive_keep"},
    ]]}
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={
                "chat_id": chat_id,
                "text": "🗂 *Fichier sur Google Drive*\n\nSouhaites-tu supprimer la vidéo de Drive ?",
                "parse_mode": "Markdown",
                "reply_markup": _json.dumps(keyboard),
            }, timeout=10,
        )
    except Exception as e:
        print(f"[RunPod] delete prompt error: {e}")


def _fmt(seconds: int) -> str:
    s = int(seconds)
    return f"{s}s" if s < 60 else f"{s//60}m {s%60}s"


def _update_job_json(drive_svc, folder_id: str, fields: dict):
    import json, tempfile
    from pathlib import Path
    from googleapiclient.http import MediaFileUpload
    q = f"name='job.json' and '{folder_id}' in parents and trashed=false"
    res = drive_svc.files().list(q=q, fields="files(id)").execute()
    files = res.get("files", [])
    if not files:
        return
    file_id = files[0]["id"]
    content = drive_svc.files().get_media(fileId=file_id).execute()
    meta = json.loads(content)
    meta.update(fields)
    fd, tmp_path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    tmp = Path(tmp_path)
    tmp.write_text(json.dumps(meta, indent=2))
    drive_svc.files().update(
        fileId=file_id,
        media_body=MediaFileUpload(str(tmp), mimetype="application/json"),
    ).execute()
    tmp.unlink(missing_ok=True)


def _get_done_folder_id(drive_svc, job_folder_id: str) -> str:
    try:
        res1 = drive_svc.files().get(fileId=job_folder_id, fields="parents").execute()
        parents1 = res1.get("parents", [])
        if not parents1:
            return None
        res2 = drive_svc.files().get(fileId=parents1[0], fields="parents").execute()
        root_ids = res2.get("parents", [])
        if not root_ids:
            return None
        root_id = root_ids[0]
        q = (f"name='done' and '{root_id}' in parents and "
             f"mimeType='application/vnd.google-apps.folder' and trashed=false")
        res = drive_svc.files().list(q=q, fields="files(id)").execute()
        files = res.get("files", [])
        return files[0]["id"] if files else None
    except Exception as e:
        print(f"[RunPod] _get_done_folder_id error: {e}")
        return None


def _move_folder_to_done(drive_svc, job_folder_id: str):
    try:
        done_id = _get_done_folder_id(drive_svc, job_folder_id)
        if not done_id:
            return
        res = drive_svc.files().get(fileId=job_folder_id, fields="parents").execute()
        current_parents = ",".join(res.get("parents", []))
        drive_svc.files().update(
            fileId=job_folder_id,
            addParents=done_id,
            removeParents=current_parents,
            fields="id",
        ).execute()
        print(f"[RunPod] folder {job_folder_id} moved to done/")
    except Exception as e:
        print(f"[RunPod] _move_folder_to_done error: {e}")


def _delete_input_files(drive_svc, folder_id: str, image_ext: str):
    for name in [f"source.{image_ext}", "target.mp4"]:
        try:
            q = f"name='{name}' and '{folder_id}' in parents and trashed=false"
            res = drive_svc.files().list(q=q, fields="files(id)").execute()
            for f in res.get("files", []):
                drive_svc.files().delete(fileId=f["id"]).execute()
                print(f"[RunPod] {name} supprimé du Drive")
        except Exception as e:
            print(f"[RunPod] Erreur suppression {name}: {e}")


def _update_progress(drive_svc, folder_id: str, pct: int, elapsed: float,
                     frames: str = "", quality: str = ""):
    try:
        fields = {"status": "processing", "progress_pct": pct, "elapsed_sec": int(elapsed)}
        if frames:
            fields["frames_info"] = frames
        if quality:
            fields["quality"] = quality
        _update_job_json(drive_svc, folder_id, fields)
    except Exception as e:
        print(f"[RunPod] progress update error: {e}")


# ── Helpers V2 ────────────────────────────────────────────────────────────────

def _preprocess_source_v2(source_path: str):
    try:
        from PIL import Image, ImageFilter
        img = Image.open(source_path).convert("RGB")
        w, h = img.size
        if min(w, h) < 512:
            scale = 512 / min(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        img = img.filter(ImageFilter.UnsharpMask(radius=1.5, percent=120, threshold=2))
        img.save(source_path, "JPEG", quality=97, subsampling=0)
        print(f"[V2] source préparée : {img.size[0]}×{img.size[1]} px")
    except Exception as e:
        print(f"[V2] preprocess source ignoré : {e}")


def _postprocess_v2(input_path: str, output_path: str) -> bool:
    import subprocess
    try:
        cmd = [
            "ffmpeg", "-y", "-i", input_path,
            "-vf", "hqdn3d=2:2:8:8,unsharp=3:3:0.6:3:3:0.0",
            "-c:v", "libx264", "-crf", "16", "-preset", "slow",
            "-c:a", "copy", output_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            print(f"[V2] FFmpeg erreur:\n{result.stderr[-300:]}")
            return False
        print(f"[V2] post-process OK → {os.path.getsize(output_path)/(1024*1024):.1f} MB")
        return True
    except Exception as e:
        print(f"[V2] post-process ignoré : {e}")
        return False


# ── Helpers V3 ────────────────────────────────────────────────────────────────

def _preprocess_source_v3(source_path: str):
    try:
        from PIL import Image, ImageFilter
        img = Image.open(source_path).convert("RGB")
        w, h = img.size
        if min(w, h) < 1024:
            scale = 1024 / min(w, h)
            img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
        img = img.filter(ImageFilter.UnsharpMask(radius=2.0, percent=150, threshold=2))
        img.save(source_path, "JPEG", quality=99, subsampling=0)
        print(f"[V3] source préparée : {img.size[0]}×{img.size[1]} px")
    except Exception as e:
        print(f"[V3] preprocess source ignoré : {e}")


def _color_transfer_lab(source, target):
    import cv2
    import numpy as np
    src = cv2.cvtColor(source, cv2.COLOR_BGR2LAB).astype(float)
    tgt = cv2.cvtColor(target,  cv2.COLOR_BGR2LAB).astype(float)
    for ch in range(3):
        src_m, src_s = src[:,:,ch].mean(), src[:,:,ch].std() + 1e-6
        tgt_m, tgt_s = tgt[:,:,ch].mean(), tgt[:,:,ch].std() + 1e-6
        src[:,:,ch] = (src[:,:,ch] - src_m) / src_s * tgt_s + tgt_m
    return cv2.cvtColor(np.clip(src, 0, 255).astype("uint8"), cv2.COLOR_LAB2BGR)


def _postprocess_v3(original_path: str, swapped_path: str, output_path: str) -> bool:
    try:
        import cv2
        import numpy as np
        import subprocess

        cap_o = cv2.VideoCapture(original_path)
        cap_s = cv2.VideoCapture(swapped_path)
        fps    = cap_s.get(cv2.CAP_PROP_FPS) or 25.0
        width  = int(cap_s.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap_s.get(cv2.CAP_PROP_FRAME_HEIGHT))

        tmp_avi = output_path + "_tmp.avi"
        writer  = cv2.VideoWriter(tmp_avi, cv2.VideoWriter_fourcc(*"MJPG"), fps, (width, height))
        face_cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")

        frame_n, last_faces = 0, []
        while True:
            ret_o, orig = cap_o.read()
            ret_s, swap = cap_s.read()
            if not ret_o or not ret_s:
                break
            if frame_n % 3 == 0:
                gray  = cv2.cvtColor(swap, cv2.COLOR_BGR2GRAY)
                faces = face_cascade.detectMultiScale(gray, 1.1, 5, minSize=(80,80),
                    maxSize=(min(width,height)*9//10, min(width,height)*9//10))
                if len(faces) > 0:
                    last_faces = faces
            result = swap.copy()
            for (fx, fy, fw, fh) in last_faces:
                pad_x = int(fw * 0.22); pad_y = int(fh * 0.28)
                x1 = max(0, fx-pad_x); y1 = max(0, fy-pad_y)
                x2 = min(width, fx+fw+pad_x); y2 = min(height, fy+fh+pad_y)
                rw, rh = x2-x1, y2-y1
                if rw < 20 or rh < 20:
                    continue
                swap_roi = swap[y1:y2, x1:x2].copy()
                orig_roi = orig[y1:y2, x1:x2].copy()
                corrected = _color_transfer_lab(swap_roi, orig_roi)
                mask = np.zeros((rh, rw), dtype=float)
                cx, cy = rw//2, rh//2
                ax, ay = int(rw*0.43), int(rh*0.46)
                cv2.ellipse(mask, (cx,cy), (ax,ay), 0, 0, 360, 1.0, -1)
                fk = max(int(min(ax,ay)*0.35), 5) | 1
                mask = cv2.GaussianBlur(mask.astype("float32"), (fk*2+1, fk*2+1), fk//2+1)
                mask = np.clip(mask, 0, 1)[:,:,np.newaxis]
                blended = (corrected.astype(float)*mask + orig_roi.astype(float)*(1-mask)).astype("uint8")
                result[y1:y2, x1:x2] = blended
            writer.write(result)
            frame_n += 1
            if frame_n % 100 == 0:
                print(f"[V3] frame {frame_n}")
        cap_o.release(); cap_s.release(); writer.release()

        cmd = ["ffmpeg", "-y", "-i", tmp_avi, "-i", swapped_path,
               "-map", "0:v", "-map", "1:a?", "-c:v", "libx264", "-crf", "14",
               "-preset", "slow", "-vf", "unsharp=3:3:0.5:3:3:0.0",
               "-c:a", "copy", "-movflags", "+faststart", output_path]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        try: os.remove(tmp_avi)
        except: pass
        if r.returncode != 0:
            print(f"[V3] FFmpeg erreur:\n{r.stderr[-300:]}")
            return False
        print(f"[V3] post-process OK — {frame_n} frames, {os.path.getsize(output_path)/(1024*1024):.1f} MB")
        return True
    except Exception as e:
        import traceback
        print(f"[V3] post-process erreur : {e}\n{traceback.format_exc()}")
        return False


# ── Config qualité ────────────────────────────────────────────────────────────

QUALITY_PARAMS = {
    "rp_v1": {
        "threads": "4", "out_q": "1", "tmp_q": "1",
        "processors": ["face_swapper", "face_enhancer"],
        "label": "🟣 RunPod T4 — V1 Enhancer",
    },
    "rp_v2": {
        "threads": "4", "out_q": "18", "tmp_q": "100",
        "processors": ["face_swapper", "face_enhancer"],
        "label": "🟣 RunPod T4 — V2 Pipeline",
        "post_process": True,
    },
    "rp_v3": {
        "threads": "4", "out_q": "18", "tmp_q": "100",
        "processors": ["face_swapper", "face_enhancer"],
        "label": "🟣 RunPod T4 — V3 Nano-réaliste",
        "post_process_v3": True,
    },
}

GPU_COST_PER_SEC = {"T4": 0.000054}   # RunPod Community T4 ~$0.195/h
GPU_COST_PER_MIN = {"T4": 0.00325}


# ── Logique principale ────────────────────────────────────────────────────────

def _run_faceswap(job_id: str, folder_id: str, chat_id: str,
                  image_ext: str, quality: str, face_index: int = 0):
    import subprocess, time, re, threading, shutil, traceback
    from pathlib import Path

    BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
    TOKEN_B64 = os.environ["GOOGLE_TOKEN_B64"]

    def tg(text):
        _tg(BOT_TOKEN, chat_id, text)

    print(f"[RunPod] Job {job_id} démarré — quality={quality} folder={folder_id}")
    tg(f"🟣 *Job `{job_id}` démarré sur RunPod T4 !*\n\n📥 Téléchargement depuis Drive...")

    drive = _build_drive(TOKEN_B64)
    tmpdir = Path(f"/tmp/{job_id}")
    tmpdir.mkdir(exist_ok=True)

    source = str(tmpdir / f"source.{image_ext}")
    target = str(tmpdir / "target.mp4")
    output = str(tmpdir / "output.mp4")

    try:
        _download(drive, f"source.{image_ext}", folder_id, source)
        _download(drive, "target.mp4", folder_id, target)
    except FileNotFoundError as e:
        tg(f"❌ *Erreur job `{job_id}`*\n\n`{e}`")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return

    try:
        vid_mb = os.path.getsize(target) / (1024 * 1024)
        img_mb = os.path.getsize(source) / (1024 * 1024)
        qp     = QUALITY_PARAMS.get(quality, QUALITY_PARAMS["rp_v1"])
        procs  = qp.get("processors", ["face_swapper"])
        qlabel = qp.get("label", quality)
        is_v2  = qp.get("post_process", False)
        is_v3  = qp.get("post_process_v3", False)
        face_label = "👥 Tous les visages" if face_index == -1 else "👤 Visage principal"

        if is_v3:
            tg(f"🔬 *Mode V3 — Préparation source 1024px...*\n🆔 `{job_id}`")
            _preprocess_source_v3(source)
        elif is_v2:
            tg(f"✨ *Mode V2 — Préparation source...*\n🆔 `{job_id}`")
            _preprocess_source_v2(source)

        tg(
            f"⚙️ *Traitement en cours...*\n\n"
            f"🖼 Image  : {img_mb:.1f} MB\n"
            f"🎥 Vidéo  : {vid_mb:.1f} MB\n"
            f"🎚 Mode   : {qlabel}\n"
            f"👥 Visage : {face_label}\n"
            f"🖥️ RunPod T4 | threads={qp['threads']}\n\n"
            f"📊 Notifications : 25% → 50% → 75% → fin"
        )

        face_index_args = (
            ["--target-face-index", "all"] if face_index == -1
            else ["--target-face-index", str(face_index)]
        ) if face_index != 0 else []

        cmd = [
            "python", "/roop/run.py",
            "--source",     source,
            "--target",     target,
            "--output",     output,
            "--execution-provider", "cuda",
            "--frame-processor", *procs,
            "--output-video-quality", qp["out_q"],
            "--temp-frame-quality",   qp["tmp_q"],
            "--execution-threads",    qp["threads"],
            "--headless",
        ] + face_index_args

        start_time    = time.time()
        elapsed_total = 0.0
        all_output    = []
        last_pct      = [0]
        cost_usd      = 0.0

        # Thread de suivi progression
        frame_re = re.compile(r"(\d+)%\|.*?(\d+)/(\d+)")
        notified = set()

        def _reader(proc):
            for line in proc.stdout:
                line = line.rstrip()
                all_output.append(line)
                print(f"[roop] {line}")
                m = frame_re.search(line)
                if m:
                    pct   = int(m.group(1))
                    last_pct[0] = pct
                    elapsed = time.time() - start_time
                    for threshold in [25, 50, 75]:
                        if pct >= threshold and threshold not in notified:
                            notified.add(threshold)
                            cost_so_far = elapsed * GPU_COST_PER_SEC["T4"]
                            _update_progress(drive, folder_id, pct, elapsed, f"{m.group(2)}/{m.group(3)}", quality)
                            tg(f"📊 *Progression `{job_id}`*\n\n"
                               f"{'▓' * (threshold//10)}{'░' * (10-threshold//10)} {threshold}%\n"
                               f"⏱ {_fmt(int(elapsed))} | 💰 ~${cost_so_far:.4f}")

        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        t = threading.Thread(target=_reader, args=(proc,), daemon=True)
        t.start()
        try:
            proc.wait(timeout=7200)
        except subprocess.TimeoutExpired:
            proc.kill()
            t.join(timeout=5)
            elapsed_total = time.time() - start_time
            tg(f"⏰ *Job `{job_id}` timeout (2h)* — roop bloqué ou trop lent")
            _update_job_json(drive, folder_id, {
                "status": "error", "elapsed_sec": elapsed_total,
                "gpu_type": "RunPod_T4", "error": "timeout 2h",
            })
            _move_folder_to_done(drive, folder_id)
            return
        t.join(timeout=5)
        elapsed_total = time.time() - start_time
        cost_usd      = elapsed_total * GPU_COST_PER_SEC["T4"]

        final_output = output

        # ── V3 post-traitement ────────────────────────────────────────────────
        if is_v3 and os.path.exists(output) and os.path.getsize(output) > 1000:
            tg(f"🔬 *V3 — Post-traitement frame-by-frame...*\n🆔 `{job_id}`\n_Color transfer LAB + masque feathered..._")
            v3_out = str(tmpdir / "output_v3.mp4")
            if _postprocess_v3(target, output, v3_out):
                final_output = v3_out
            else:
                print("[V3] post-process échoué, on garde output original")

        # ── V2 post-traitement ────────────────────────────────────────────────
        elif is_v2 and os.path.exists(output) and os.path.getsize(output) > 1000:
            tg(f"✨ *V2 — Post-traitement FFmpeg...*\n🆔 `{job_id}`")
            v2_out = str(tmpdir / "output_v2.mp4")
            if _postprocess_v2(output, v2_out):
                final_output = v2_out

        if proc.returncode == 0 and os.path.exists(final_output) and os.path.getsize(final_output) > 1000:
            size_mb    = os.path.getsize(final_output) / (1024 * 1024)
            fid        = _upload(drive, final_output, "output.mp4", folder_id)
            drive_link = _share(drive, fid)
            procs_done = " + ".join(qp.get("processors", ["face_swapper"]))
            cost_min   = elapsed_total / 60 * GPU_COST_PER_MIN["T4"]

            if is_v3:
                extra = "\n🔬 _V3 : color transfer LAB + masque feathered + CRF14_"
            elif is_v2:
                extra = "\n✨ _Post-traitement V2 appliqué_"
            else:
                extra = ""

            caption = (
                f"✅ *Face Swap terminé !*\n\n"
                f"🆔 Job     : `{job_id}`\n"
                f"📦 Taille  : {size_mb:.1f} MB\n"
                f"⏱ Durée   : {_fmt(elapsed_total)}\n"
                f"🎚 Mode    : {qlabel}\n"
                f"🔧 Proc.   : `{procs_done}`\n"
                f"🖥️ GPU     : RunPod T4\n"
                f"{extra}\n"
                f"💰 *Prix job : ~${cost_usd:.4f}* (${cost_min:.4f}/min)\n"
                f"🔗 [Voir sur Drive]({drive_link})"
            )
            _tg_video(BOT_TOKEN, chat_id, final_output, caption)
            _tg_delete_prompt(BOT_TOKEN, chat_id, fid)

            try:
                _update_job_json(drive, folder_id, {
                    "status": "done", "progress_pct": 100,
                    "elapsed_sec": elapsed_total, "gpu_type": "RunPod_T4",
                    "quality": quality,
                })
                _move_folder_to_done(drive, folder_id)
                _delete_input_files(drive, folder_id, image_ext)
            except Exception as e:
                print(f"[RunPod] erreur mark done: {e}")
            print(f"[RunPod] ✅ Job {job_id} OK | {_fmt(elapsed_total)} | ${cost_usd:.4f}")
        else:
            err_lines = [l for l in all_output if any(
                kw in l.lower() for kw in ["error", "exception", "traceback", "failed", "cuda", "no face"]
            )]
            err = "\n".join(err_lines[-10:]) if err_lines else "\n".join(all_output[-15:])
            err = err[-500:]
            tg(
                f"❌ *Job `{job_id}` échoué* ({_fmt(elapsed_total)})\n\n"
                f"*Erreur :*\n```\n{err}\n```\n\n"
                f"💡 Relance avec `/retry {job_id}`"
            )
            try:
                _update_job_json(drive, folder_id, {
                    "status": "error", "progress_pct": last_pct[0],
                    "elapsed_sec": elapsed_total, "gpu_type": "RunPod_T4",
                    "error": err[-300:],
                })
                _move_folder_to_done(drive, folder_id)
                _delete_input_files(drive, folder_id, image_ext)
            except Exception as e:
                print(f"[RunPod] erreur mark error: {e}")
            print(f"[RunPod] Job {job_id} échoué: {err[:200]}")

    except Exception as exc:
        tb = traceback.format_exc()
        print(f"[RunPod] Exception inattendue job {job_id}: {exc}\n{tb}")
        try:
            tg(f"❌ *Job `{job_id}` — erreur inattendue*\n```\n{str(exc)[:300]}\n```")
            _update_job_json(drive, folder_id, {"status": "error", "error": str(exc)[:300]})
            _move_folder_to_done(drive, folder_id)
        except Exception:
            pass
        raise

    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        print(f"[RunPod] tmpdir {tmpdir} nettoyé")


# ── RunPod entrypoint ─────────────────────────────────────────────────────────

def handler(job):
    job_input = job["input"]
    try:
        _run_faceswap(
            job_id     = job_input["job_id"],
            folder_id  = job_input["folder_id"],
            chat_id    = job_input["chat_id"],
            image_ext  = job_input.get("image_ext", "jpg"),
            quality    = job_input.get("quality", "rp_v1"),
            face_index = int(job_input.get("face_index", 0)),
        )
        return {"status": "done"}
    except Exception as e:
        return {"status": "error", "error": str(e)}


runpod.serverless.start({"handler": handler})
