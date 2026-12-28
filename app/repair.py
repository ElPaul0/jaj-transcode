"""Suppression des fichiers vides et reconstruction des sources illisibles."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.scanner import _probe_one, repaired_output_path

MIN_JPEG_BYTES = 800
MIN_FRAMES = 2
DEFAULT_FPS = 15
READ_CHUNK = 1024 * 1024


def classify_file(path: Path) -> dict[str, Any]:
    """Classe un fichier : empty | readable | reconstruct."""
    rec: dict[str, Any] = {
        "path": str(path),
        "name": path.name,
        "size": 0,
        "kind": "missing",
        "probe_error": "",
        "repaired_exists": False,
    }
    if not path.is_file():
        return rec
    try:
        rec["size"] = path.stat().st_size
    except OSError as e:
        rec["kind"] = "error"
        rec["probe_error"] = str(e)
        return rec
    rec["repaired_exists"] = repaired_output_path(path).is_file()
    if rec["size"] == 0:
        rec["kind"] = "empty"
        return rec
    probe = _probe_one(path)
    if probe.get("error"):
        rec["kind"] = "reconstruct"
        rec["probe_error"] = str(probe["error"])
        return rec
    has_video = any(
        (s.get("codec_type") == "video") for s in (probe.get("streams") or [])
    )
    if not has_video:
        rec["kind"] = "reconstruct"
        rec["probe_error"] = "aucune piste vidéo lisible"
        return rec
    fmt = probe.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        rec["kind"] = "reconstruct"
        rec["probe_error"] = "durée nulle ou aucune image exploitable"
        return rec
    rec["kind"] = "readable"
    return rec


def inspect_paths(paths: list[Path]) -> dict[str, Any]:
    items = [classify_file(p) for p in paths]
    return {
        "files": items,
        "empty": [i for i in items if i["kind"] == "empty"],
        "reconstruct": [i for i in items if i["kind"] == "reconstruct"],
        "readable": [i for i in items if i["kind"] == "readable"],
    }


def delete_empty_files(paths: list[Path]) -> list[dict[str, Any]]:
    """Supprime uniquement les fichiers encore à 0 octet."""
    out: list[dict[str, Any]] = []
    for path in paths:
        rec: dict[str, Any] = {
            "path": str(path),
            "ok": False,
            "deleted": False,
            "message": "",
        }
        try:
            if not path.is_file():
                rec["message"] = "Fichier introuvable"
                out.append(rec)
                continue
            size = path.stat().st_size
            if size != 0:
                rec["message"] = f"Fichier non vide ({size} octets) — conservé"
                out.append(rec)
                continue
            path.unlink()
            rec["ok"] = True
            rec["deleted"] = True
            rec["message"] = "Fichier vide supprimé définitivement"
        except OSError as e:
            rec["message"] = str(e)
        out.append(rec)
    return out


def _has_valid_repair(path: Path) -> tuple[bool, str]:
    dest = repaired_output_path(path)
    if not dest.is_file():
        return False, "aucune reconstruction valide à côté"
    return _output_has_video(dest)


def delete_reconstructed_originals(paths: list[Path]) -> list[dict[str, Any]]:
    """Supprime l'original uniquement si un .repaired.mp4 lisible existe."""
    out: list[dict[str, Any]] = []
    for path in paths:
        rec: dict[str, Any] = {
            "path": str(path),
            "ok": False,
            "deleted": False,
            "output": str(repaired_output_path(path)),
            "message": "",
        }
        try:
            if path.name.endswith(".repaired.mp4"):
                rec["message"] = "Fichier de reconstruction — conservé"
                out.append(rec)
                continue
            if not path.is_file():
                rec["ok"] = True
                rec["message"] = "Original déjà absent"
                out.append(rec)
                continue
            ok, why = _has_valid_repair(path)
            if not ok:
                rec["message"] = f"Reconstruction absente ou illisible ({why}) — original conservé"
                out.append(rec)
                continue
            path.unlink()
            rec["ok"] = True
            rec["deleted"] = True
            rec["message"] = f"Original supprimé — reste {repaired_output_path(path).name}"
        except OSError as e:
            rec["message"] = str(e)
        out.append(rec)
    return out


def delete_unrecoverable_files(paths: list[Path]) -> list[dict[str, Any]]:
    """Supprime des sources non vides dont la reconstruction a échoué."""
    out: list[dict[str, Any]] = []
    for path in paths:
        rec: dict[str, Any] = {
            "path": str(path),
            "ok": False,
            "deleted": False,
            "message": "",
        }
        try:
            if path.name.endswith(".repaired.mp4"):
                rec["message"] = "Fichier de reconstruction — conservé"
                out.append(rec)
                continue
            if not path.is_file():
                rec["message"] = "Fichier introuvable"
                out.append(rec)
                continue
            if path.stat().st_size == 0:
                rec["message"] = "Fichier vide — utiliser la suppression des fichiers vides"
                out.append(rec)
                continue
            ok_repair, _why = _has_valid_repair(path)
            if ok_repair:
                rec["message"] = "Une reconstruction valide existe — original à supprimer via cette action"
                out.append(rec)
                continue
            info = classify_file(path)
            if info["kind"] == "readable":
                rec["message"] = "Fichier lisible — conservé"
                out.append(rec)
                continue
            if info["kind"] != "reconstruct":
                rec["message"] = "Fichier non éligible — conservé"
                out.append(rec)
                continue
            path.unlink()
            rec["ok"] = True
            rec["deleted"] = True
            rec["message"] = "Fichier non reconstruit supprimé définitivement"
        except OSError as e:
            rec["message"] = str(e)
        out.append(rec)
    return out


def _drop_original_after_repair(path: Path, dest: Path, rec: dict[str, Any]) -> None:
    ok, why = _output_has_video(dest)
    if not ok:
        rec["ok"] = False
        rec["original_deleted"] = False
        rec["message"] = f"Sortie de reconstruction invalide ({why}) — original conservé"
        return
    try:
        path.unlink()
        rec["original_deleted"] = True
        rec["message"] = rec["message"].replace("original conservé", "original supprimé")
        if "original supprimé" not in rec["message"]:
            rec["message"] += " — original supprimé"
    except OSError as e:
        rec["original_deleted"] = False
        rec["message"] += f" — original conservé ({e})"


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < MIN_JPEG_BYTES or data[:2] != b"\xff\xd8":
        return None
    i = 2
    n = len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or marker == 0x01 or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if i + 4 > n:
            return None
        seglen = int.from_bytes(data[i + 2 : i + 4], "big")
        if seglen < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3):
            if i + 9 > n:
                return None
            height = int.from_bytes(data[i + 5 : i + 7], "big")
            width = int.from_bytes(data[i + 7 : i + 9], "big")
            if 160 <= width <= 4096 and 120 <= height <= 2160:
                return width, height
            return None
        i += 2 + seglen
    return None


def extract_mjpeg_frames(path: Path) -> list[tuple[int, int, bytes]]:
    """Extrait des JPEG complets et cohérents (même largeur/hauteur)."""
    frames: list[tuple[int, int, bytes]] = []
    buf = bytearray()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(READ_CHUNK)
            if chunk:
                buf.extend(chunk)
            start = 0
            while True:
                soi = buf.find(b"\xff\xd8\xff", start)
                if soi < 0:
                    if len(buf) > 2:
                        del buf[:-2]
                    break
                eoi = buf.find(b"\xff\xd9", soi + 3)
                if eoi < 0:
                    if soi > 0:
                        del buf[:soi]
                    break
                blob = bytes(buf[soi : eoi + 2])
                dims = _jpeg_dimensions(blob)
                if dims:
                    frames.append((dims[0], dims[1], blob))
                start = eoi + 2
            if not chunk:
                break
    if len(frames) < MIN_FRAMES:
        return []
    counts: dict[tuple[int, int], int] = {}
    for w, h, _blob in frames:
        counts[(w, h)] = counts.get((w, h), 0) + 1
    best, best_n = max(counts.items(), key=lambda kv: kv[1])
    if best_n < MIN_FRAMES or best_n < (len(frames) * 0.8):
        return []
    return [fr for fr in frames if (fr[0], fr[1]) == best]


def _short_ffmpeg_error(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    interesting = [
        ln
        for ln in lines
        if any(
            key in ln.lower()
            for key in (
                "moov atom not found",
                "invalid data",
                "no packets",
                "nothing was written",
                "conversion failed",
                "error opening",
                "does not contain",
            )
        )
    ]
    picked = interesting[-2:] if interesting else lines[-2:]
    return " | ".join(picked)[:240] or "échec FFmpeg"


def _run_ffmpeg(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess[str]:
    settings = get_settings()
    cmd = [settings.ffmpeg, "-hide_banner", "-y", *args]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=settings.ffmpeg_env(),
        timeout=timeout,
    )


def _output_has_video(path: Path) -> tuple[bool, str]:
    if not path.is_file() or path.stat().st_size < 1024:
        return False, "sortie trop petite ou absente"
    probe = _probe_one(path)
    if probe.get("error"):
        return False, str(probe["error"])
    has_video = any(
        (s.get("codec_type") == "video") for s in (probe.get("streams") or [])
    )
    if not has_video:
        return False, "aucune piste vidéo dans la sortie"
    fmt = probe.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        # image2 / certains conteneurs : durée parfois absente, on accepte si flux vidéo
        nb = 0
        for stream in probe.get("streams") or []:
            if stream.get("codec_type") == "video":
                try:
                    nb = int(stream.get("nb_frames") or 0)
                except (TypeError, ValueError):
                    nb = 0
        if nb <= 0:
            return True, "vidéo reconstruite (durée inconnue)"
    return True, "vidéo reconstruite"


def _encode_frames_to_mp4(frame_dir: Path, dest: Path, fps: int) -> tuple[bool, str]:
    pattern = str(frame_dir / "frame_%05d.jpg")
    attempts = [
        [
            "-framerate",
            str(fps),
            "-i",
            pattern,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(dest),
        ],
        [
            "-framerate",
            str(fps),
            "-i",
            pattern,
            "-c:v",
            "mpeg4",
            "-q:v",
            "3",
            "-pix_fmt",
            "yuv420p",
            str(dest),
        ],
    ]
    last_err = "encodage des images impossible"
    for args in attempts:
        if dest.exists():
            dest.unlink()
        proc = _run_ffmpeg(args, timeout=300)
        ok, why = _output_has_video(dest)
        if proc.returncode == 0 and ok:
            return True, why
        last_err = _short_ffmpeg_error(proc.stderr or why or last_err)
    return False, last_err


def _salvage_with_ffmpeg(source: Path, dest: Path) -> tuple[bool, str]:
    attempts = [
        [
            "-err_detect",
            "ignore_err",
            "-fflags",
            "+genpts+discardcorrupt",
            "-i",
            str(source),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(dest),
        ],
        [
            "-err_detect",
            "ignore_err",
            "-fflags",
            "+genpts+discardcorrupt",
            "-i",
            str(source),
            "-c:v",
            "mpeg4",
            "-q:v",
            "3",
            "-an",
            str(dest),
        ],
    ]
    last_err = "FFmpeg n'a pas pu relire le fichier"
    for args in attempts:
        if dest.exists():
            dest.unlink()
        try:
            proc = _run_ffmpeg(args, timeout=900)
        except subprocess.TimeoutExpired:
            last_err = "délai FFmpeg dépassé"
            continue
        ok, why = _output_has_video(dest)
        if proc.returncode == 0 and ok:
            return True, why
        last_err = _short_ffmpeg_error(proc.stderr or why or last_err)
    if dest.exists():
        try:
            dest.unlink()
        except OSError:
            pass
    return False, last_err


def reconstruct_file(path: Path, fps: int = DEFAULT_FPS) -> dict[str, Any]:
    """Tente de reconstruire un fichier non vide. En cas de succès, l'original est supprimé."""
    fps = max(1, min(int(fps or DEFAULT_FPS), 60))
    rec: dict[str, Any] = {
        "path": str(path),
        "ok": False,
        "method": "",
        "output": "",
        "frames": 0,
        "width": 0,
        "height": 0,
        "original_deleted": False,
        "message": "",
    }
    if not path.is_file():
        rec["message"] = "Fichier introuvable"
        return rec
    try:
        size = path.stat().st_size
    except OSError as e:
        rec["message"] = str(e)
        return rec
    if size == 0:
        rec["message"] = "Fichier vide — reconstruction impossible, suppression proposée"
        return rec

    info = classify_file(path)
    if info["kind"] == "readable":
        rec["ok"] = True
        rec["method"] = "already_readable"
        rec["message"] = "Fichier déjà lisible — reconstruction inutile"
        return rec

    dest = repaired_output_path(path)
    frames = extract_mjpeg_frames(path)
    if frames:
        rec["frames"] = len(frames)
        rec["width"] = frames[0][0]
        rec["height"] = frames[0][1]
        with tempfile.TemporaryDirectory(prefix="jaj-repair-") as td:
            frame_dir = Path(td)
            for idx, (_w, _h, blob) in enumerate(frames, start=1):
                (frame_dir / f"frame_{idx:05d}.jpg").write_bytes(blob)
            ok, why = _encode_frames_to_mp4(frame_dir, dest, fps)
        if ok:
            rec["ok"] = True
            rec["method"] = "mjpeg_carve"
            rec["output"] = str(dest)
            rec["message"] = (
                f"{len(frames)} image(s) {frames[0][0]}×{frames[0][1]} récupérée(s), "
                f"cadence supposée {fps} i/s — résultat : {dest.name}"
            )
            _drop_original_after_repair(path, dest, rec)
            return rec
        rec["message"] = f"Images trouvées mais encodage impossible : {why}"

    ok, why = _salvage_with_ffmpeg(path, dest)
    if ok:
        rec["ok"] = True
        rec["method"] = "ffmpeg_salvage"
        rec["output"] = str(dest)
        rec["message"] = f"Relecture FFmpeg réussie — résultat : {dest.name}"
        _drop_original_after_repair(path, dest, rec)
        return rec

    reason = why or info.get("probe_error") or "aucune image exploitable"
    if frames:
        prefix = rec["message"] + " ; " if rec["message"] else ""
        rec["message"] = prefix + f"Reconstruction impossible : {reason}"
    elif "moov atom not found" in (info.get("probe_error") or ""):
        rec["message"] = (
            "Reconstruction impossible : index manquant et aucune séquence d'images récupérable"
        )
    elif "durée nulle" in (info.get("probe_error") or ""):
        rec["message"] = "Reconstruction impossible : aucune image exploitable dans le fichier"
    else:
        rec["message"] = f"Reconstruction impossible : {reason}"
    return rec


def reconstruct_files(paths: list[Path], fps: int = DEFAULT_FPS) -> list[dict[str, Any]]:
    return [reconstruct_file(p, fps=fps) for p in paths]
