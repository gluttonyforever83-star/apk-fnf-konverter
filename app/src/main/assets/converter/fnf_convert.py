#!/usr/bin/env python3
"""fnf_convert.py — конвертер модов FNF (Psych Engine -> V-Slice) + оптимизация под телефоны.

Что делает:
  1. Скачивает мод (прямая ссылка или страница GameBanana) либо берёт локальный файл/папку.
  2. Определяет движок (psych / vslice / unknown).
  3. Psych -> V-Slice: чарты, метаданные, персонажи, недели (levels), аудио.
  4. Оптимизация по профилю: уменьшение атласов персонажей и перекодирование .ogg.
  5. Пишет report.md (что сконвертировано, что нужно доделать руками) и собирает zip.

Использование:
  python fnf_convert.py --input <url|zip|папка> --profile potato --name MyMod --out out
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

# Профили: scale — множитель размера атласов персонажей, bitrate — битрейт ogg (None = не трогать)
PROFILES: dict[str, dict[str, Any]] = {
    "potato": {"scale": 0.5, "bitrate": "64k"},
    "mid": {"scale": 0.75, "bitrate": "96k"},
    "beefy": {"scale": 1.0, "bitrate": None},
}

MOD_ROOT_MARKERS = {"data", "images", "songs", "weeks", "characters", "sounds", "music", "stages"}
UA = {"User-Agent": "Mozilla/5.0 (fnf-convert)"}


class Report:
    """Накопитель сообщений для report.md."""

    def __init__(self) -> None:
        self.done: list[str] = []
        self.todo: list[str] = []

    def ok(self, msg: str) -> None:
        print("[ok]  ", msg)
        self.done.append(msg)

    def warn(self, msg: str) -> None:
        print("[todo]", msg)
        self.todo.append(msg)

    def render(self, engine: str, profile: str) -> str:
        lines = [f"# Отчёт конвертации\n", f"- Исходный движок: **{engine}**", f"- Профиль: **{profile}**\n",
                 "## Сделано"]
        lines += [f"- {m}" for m in self.done] or ["- ничего"]
        lines += ["", "## Нужно проверить / доделать руками"]
        lines += [f"- {m}" for m in self.todo] or ["- всё сконвертировалось автоматически"]
        return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------- загрузка

def slug(text: str) -> str:
    """Превращает название песни в id: нижний регистр, пробелы -> дефисы."""
    return re.sub(r"[^a-z0-9\-_]", "", text.strip().lower().replace(" ", "-"))


def resolve_gamebanana(url: str) -> str:
    """Страница gamebanana.com/mods/<id> -> прямая ссылка на первый файл через API."""
    m = re.search(r"gamebanana\.com/mods/(\d+)", url)
    if not m:
        return url
    api = f"https://gamebanana.com/apiv11/Mod/{m.group(1)}?_csvProperties=_aFiles"
    req = urllib.request.Request(api, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.load(r)
    files = data.get("_aFiles") or []
    if not files:
        raise SystemExit("GameBanana: у мода нет файлов (или API изменился). Дайте прямую ссылку на архив.")
    return files[0]["_sDownloadUrl"]


def fetch(src: str, work: Path) -> Path:
    """Возвращает путь к скачанному файлу или к локальной папке/файлу."""
    if not src.startswith(("http://", "https://")):
        return Path(src)
    url = resolve_gamebanana(src)
    dest = work / "download.bin"
    req = urllib.request.Request(url, headers=UA)
    print("Скачиваю:", url)
    with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    return dest


def extract(archive: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest)
        return
    for cmd in (["unar", "-q", "-o", str(dest), str(archive)], ["7z", "x", "-y", f"-o{dest}", str(archive)]):
        if shutil.which(cmd[0]) and subprocess.run(cmd, capture_output=True).returncode == 0:
            return
    raise SystemExit("Не удалось распаковать архив (нужен zip/rar/7z, установите unar или p7zip).")


def find_mod_root(p: Path) -> Path:
    """Спускается во вложенные папки, пока не найдёт корень мода."""
    for _ in range(6):
        entries = [e for e in p.iterdir() if not e.name.startswith(".") and e.name != "__MACOSX"]
        if any(e.name.lower() in MOD_ROOT_MARKERS for e in entries):
            return p
        dirs = [e for e in entries if e.is_dir()]
        if len(dirs) == 1:
            p = dirs[0]
        else:
            break
    return p


def detect_engine(root: Path) -> str:
    if any(root.glob("data/songs/*/*-chart.json")) or (root / "_polymod_meta.json").exists() \
            or (root / "_polymod_metadata.json").exists():
        return "vslice"
    if (root / "weeks").exists() or any(root.glob("data/*/*.json")):
        return "psych"
    return "unknown"


# ----------------------------------------------------------------------------- чарты

def load_psych_song(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    return data["song"] if isinstance(data.get("song"), dict) else data


def section_timing(sections: list[dict], bpm0: float) -> tuple[list[float], list[dict]]:
    """Старт каждой секции в мс + список timeChanges для V-Slice."""
    t, beat, bpm = 0.0, 0.0, float(bpm0)
    starts: list[float] = []
    changes: list[dict] = [{"t": 0, "b": 0, "bpm": bpm, "n": 4, "d": 4, "bt": [4, 4, 4, 4]}]
    for i, s in enumerate(sections):
        if i > 0 and s.get("changeBPM") and s.get("bpm"):
            bpm = float(s["bpm"])
            changes.append({"t": round(t), "b": beat, "bpm": bpm, "n": 4, "d": 4, "bt": [4, 4, 4, 4]})
        starts.append(t)
        beats = float(s.get("sectionBeats", 4))
        t += beats * 60000.0 / bpm
        beat += beats
    return starts, changes


def convert_events(raw: list, rep: Report) -> list[dict]:
    out: list[dict] = []
    skipped: set[str] = set()
    for ev in raw or []:
        t = float(ev[0])
        for name, v1, v2 in ([*e, "", ""][:3] for e in ev[1]):
            if name == "Camera Follow Pos":
                try:
                    out.append({"t": round(t), "e": "FocusCamera", "v": {"char": -1, "x": float(v1 or 0), "y": float(v2 or 0)}})
                except ValueError:
                    pass
            elif name == "Hey!":
                out.append({"t": round(t), "e": "PlayAnimation", "v": {"target": "bf", "anim": "hey", "force": True}})
            elif name == "Play Animation":
                target = {"boyfriend": "bf", "bf": "bf", "dad": "dad", "gf": "gf", "girlfriend": "gf"}.get(str(v2).lower(), "bf")
                out.append({"t": round(t), "e": "PlayAnimation", "v": {"target": target, "anim": str(v1), "force": True}})
            else:
                skipped.add(str(name))
    if skipped:
        rep.warn("События без аналога в V-Slice пропущены: " + ", ".join(sorted(skipped)))
    return out


def convert_notes(sections: list[dict], starts: list[float]) -> tuple[list[dict], list[dict]]:
    notes: list[dict] = []
    cams: list[dict] = []
    last_focus = None
    for s, start in zip(sections, starts):
        must = bool(s.get("mustHitSection"))
        focus = 2 if s.get("gfSection") else (0 if must else 1)
        if focus != last_focus:
            cams.append({"t": round(start), "e": "FocusCamera", "v": {"char": focus}})
            last_focus = focus
        for n in s.get("sectionNotes", []):
            d = int(n[1])
            if d < 0:
                continue
            is_player = (d < 4) == must
            note: dict[str, Any] = {
                "t": round(float(n[0])),
                "d": d % 4 if is_player else d % 4 + 4,
                "l": round(float(n[2])) if len(n) > 2 and isinstance(n[2], (int, float)) and n[2] > 0 else 0,
            }
            if len(n) > 3 and isinstance(n[3], str) and n[3]:
                note["k"] = n[3]
            notes.append(note)
    notes.sort(key=lambda x: (x["t"], x["d"]))
    return notes, cams


def find_song_dirs(root: Path) -> list[Path]:
    res = []
    data = root / "data"
    if not data.is_dir():
        return res
    for d in sorted(p for p in data.iterdir() if p.is_dir()):
        if any(f.suffix == ".json" and f.stem.lower().startswith(d.name.lower()) for f in d.iterdir()):
            res.append(d)
    return res


def convert_song(src_root: Path, song_dir: Path, out: Path, rep: Report, vocals_ok: bool = True) -> str | None:
    name = song_dir.name
    sid = slug(name)
    charts: dict[str, dict] = {}
    for f in sorted(song_dir.glob("*.json")):
        stem = f.stem.lower()
        if not stem.startswith(name.lower()) or stem == "events":
            continue
        diff = stem[len(name):].lstrip("-_") or "normal"
        try:
            charts[diff] = load_psych_song(f)
        except (ValueError, KeyError) as e:
            rep.warn(f"{name}: не удалось прочитать {f.name} ({e})")
    if not charts:
        return None

    extra_events: list = []
    ev_file = song_dir / "events.json"
    if ev_file.exists():
        try:
            extra_events = load_psych_song(ev_file).get("events", [])
        except (ValueError, KeyError):
            pass

    first = next(iter(charts.values()))
    p1, p2, gf = first.get("player1", "bf"), first.get("player2", "dad"), first.get("gfVersion") or first.get("player3", "gf")
    chart: dict[str, Any] = {"version": "2.0.0", "scrollSpeed": {}, "events": [], "notes": {}, "generatedBy": "fnf_convert"}
    time_changes: list[dict] = []
    for diff, song in charts.items():
        sections = song.get("notes", [])
        starts, changes = section_timing(sections, song.get("bpm", 100))
        notes, cams = convert_notes(sections, starts)
        chart["notes"][diff] = notes
        chart["scrollSpeed"][diff] = float(song.get("speed", 1.0))
        if not time_changes:
            time_changes = changes
            chart["events"] = sorted(cams + convert_events(list(song.get("events", [])) + extra_events, rep),
                                     key=lambda e: e["t"])

    # Аудио
    sdir_src = src_root / "songs" / name
    sdir_out = out / "songs" / sid
    sdir_out.mkdir(parents=True, exist_ok=True)
    opp_voices, plr_voices = [], []
    if (sdir_src / "Inst.ogg").exists():
        shutil.copy2(sdir_src / "Inst.ogg", sdir_out / "Inst.ogg")
    else:
        rep.warn(f"{name}: нет songs/{name}/Inst.ogg")
    if (sdir_src / "Voices-Player.ogg").exists() or (sdir_src / "Voices-Opponent.ogg").exists():
        for src_n, cid, bucket in (("Voices-Player.ogg", p1, plr_voices), ("Voices-Opponent.ogg", p2, opp_voices)):
            if (sdir_src / src_n).exists():
                shutil.copy2(sdir_src / src_n, sdir_out / f"Voices-{cid}.ogg")
                bucket.append(cid)
    elif (sdir_src / "Voices.ogg").exists():
        shutil.copy2(sdir_src / "Voices.ogg", sdir_out / f"Voices-{p1}.ogg")
        plr_voices.append(p1)
        rep.warn(f"{name}: один общий Voices.ogg назначен игроку ({p1}); голос оппонента не разделён")

    meta = {
        "version": "2.2.4", "songName": first.get("song", name), "artist": "Unknown", "charter": "fnf_convert",
        "timeFormat": "ms", "divisions": 96, "looped": False, "generatedBy": "fnf_convert",
        "offsets": {"instrumental": 0, "altInstrumentals": {}, "vocals": {}},
        "playData": {
            "songVariations": [], "difficulties": list(charts), "stage": first.get("stage", "mainStage"),
            "noteStyle": "funkin", "album": "volume1", "previewStart": 0, "previewEnd": 15000,
            "ratings": {d: 1 for d in charts},
            "characters": {"player": p1, "girlfriend": gf, "opponent": p2, "instrumental": "",
                           "altInstrumentals": [], "opponentVocals": opp_voices, "playerVocals": plr_voices},
        },
        "timeChanges": time_changes,
    }
    ddir = out / "data" / "songs" / sid
    ddir.mkdir(parents=True, exist_ok=True)
    (ddir / f"{sid}-chart.json").write_text(json.dumps(chart, ensure_ascii=False), encoding="utf-8")
    (ddir / f"{sid}-metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    rep.ok(f"Песня «{name}»: сложности {', '.join(charts)}, нот на {next(iter(chart['notes']))}: {len(next(iter(chart['notes'].values())))}")
    if meta["playData"]["stage"] not in ("mainStage", "stage"):
        rep.warn(f"{name}: сцена «{meta['playData']['stage']}» — сцены Psych не конвертируются, нужна V-Slice сцена")
    return sid


# ----------------------------------------------------------------------------- персонажи / недели

def convert_character(cid: str, pj: dict, atlas_factor: dict[str, float], invert: bool) -> dict:
    sign = -1 if invert else 1
    image = str(pj.get("image", f"characters/{cid}"))
    f = atlas_factor.get(image, 1.0)
    anims = []
    for a in pj.get("animations", []):
        off = a.get("offsets", [0, 0])
        anims.append({
            "name": a["anim"], "prefix": a["name"], "offsets": [sign * off[0], sign * off[1]],
            "looped": bool(a.get("loop", False)), "frameRate": a.get("fps", 24), "frameIndices": a.get("indices", []),
        })
    icon = str(pj.get("healthicon", "face"))
    return {
        "version": "1.0.0", "name": cid, "renderType": "sparrow", "assetPath": image,
        "scale": round(float(pj.get("scale", 1)) / f, 4),
        "healthIcon": {"id": icon, "isPixel": icon.endswith("-pixel"), "flipX": False, "scale": 1,
                       "offsets": [0, 0]},
        "offsets": list(pj.get("position", [0, 0])), "cameraOffsets": list(pj.get("camera_position", [0, 0])),
        "isPixel": bool(pj.get("no_antialiasing", False)),
        "danceEvery": 1 if any(a["name"].startswith("danceLeft") for a in anims) else 2,
        "singTime": pj.get("sing_duration", 4) * 2, "flipX": bool(pj.get("flip_x", False)),
        "animations": anims,
    }


def convert_characters(root: Path, out: Path, factors: dict[str, float], invert: bool, rep: Report) -> None:
    cdir = root / "characters"
    if not cdir.is_dir():
        return
    n = 0
    (out / "data" / "characters").mkdir(parents=True, exist_ok=True)
    for f in sorted(cdir.glob("*.json")):
        try:
            conv = convert_character(f.stem, json.loads(f.read_text(encoding="utf-8-sig")), factors, invert)
        except (ValueError, KeyError) as e:
            rep.warn(f"Персонаж {f.stem}: не сконвертирован ({e})")
            continue
        (out / "data" / "characters" / f"{f.stem}.json").write_text(json.dumps(conv, ensure_ascii=False, indent=2),
                                                                    encoding="utf-8")
        n += 1
    if n:
        rep.ok(f"Персонажей сконвертировано: {n}")
        rep.warn("Персонажи: проверьте смещения анимаций в игре (если спрайты «уехали» — перезапустите с --invert-offsets), "
                 "иконки здоровья V-Slice лежат в другом месте/формате, цвет healthbar не переносится")


def convert_weeks(root: Path, out: Path, rep: Report) -> None:
    wdir = root / "weeks"
    if not wdir.is_dir():
        return
    (out / "data" / "levels").mkdir(parents=True, exist_ok=True)
    n = 0
    for f in sorted(wdir.glob("*.json")):
        try:
            w = json.loads(f.read_text(encoding="utf-8-sig"))
            songs = [slug(s[0]) for s in w.get("songs", [])]
        except (ValueError, IndexError, TypeError):
            rep.warn(f"Неделя {f.name}: не удалось прочитать")
            continue
        level = {"version": "1.0.0", "name": w.get("storyName", f.stem), "titleAsset": f"storymenu/titles/{f.stem}",
                 "background": "#F9CF51", "props": [], "songs": songs}
        (out / "data" / "levels" / f"{f.stem}.json").write_text(json.dumps(level, ensure_ascii=False, indent=2),
                                                                encoding="utf-8")
        src_img = root / "images" / "storymenu" / f"{f.stem}.png"
        if src_img.exists():
            (out / "images" / "storymenu" / "titles").mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_img, out / "images" / "storymenu" / "titles" / f"{f.stem}.png")
        n += 1
    if n:
        rep.ok(f"Недель (levels) создано: {n}")
        rep.warn("Недели: фон и персонажи-пропы story-меню заполнены по умолчанию")


# ----------------------------------------------------------------------------- оптимизация

def downscale_atlas(png: Path, xml: Path, f: float) -> bool:
    """Уменьшает PNG-атлас и пересчитывает координаты в Sparrow XML."""
    try:
        from PIL import Image
    except ImportError:
        return False
    img = Image.open(png)
    new_size = (max(1, round(img.width * f)), max(1, round(img.height * f)))
    img.resize(new_size, Image.LANCZOS).save(png, optimize=True)

    def fix_tag(m: re.Match) -> str:
        tag = m.group(0)
        for attr in ("x", "y", "width", "height", "frameX", "frameY", "frameWidth", "frameHeight"):
            tag = re.sub(rf'(?<![A-Za-z]){attr}="(-?\d+(?:\.\d+)?)"',
                         lambda a, at=attr: f'{at}="{round(float(a.group(1)) * f)}"', tag)
        return tag

    xml.write_text(re.sub(r"<SubTexture[^>]*>", fix_tag, xml.read_text(encoding="utf-8", errors="ignore")),
                   encoding="utf-8")
    return True


def optimize_images(out: Path, factor: float, rep: Report) -> dict[str, float]:
    """Уменьшает атласы персонажей. Возвращает {путь без расширения относительно images/: множитель}."""
    factors: dict[str, float] = {}
    if factor >= 1.0:
        return factors
    cdir = out / "images" / "characters"
    for png in sorted(cdir.rglob("*.png")) if cdir.is_dir() else []:
        xml = png.with_suffix(".xml")
        if xml.exists() and downscale_atlas(png, xml, factor):
            factors[png.relative_to(out / "images").with_suffix("").as_posix()] = factor
    if factors:
        rep.ok(f"Атласов персонажей уменьшено x{factor}: {len(factors)}")
    return factors


def patch_vslice_characters(out: Path, factors: dict[str, float]) -> None:
    for f in (out / "data" / "characters").glob("*.json") if (out / "data" / "characters").is_dir() else []:
        try:
            j = json.loads(f.read_text(encoding="utf-8-sig"))
            k = factors.get(str(j.get("assetPath", "")))
            if k:
                j["scale"] = round(float(j.get("scale", 1)) / k, 4)
                f.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8")
        except (ValueError, OSError):
            continue


def optimize_audio(out: Path, bitrate: str | None, rep: Report) -> None:
    if not bitrate:
        return
    if not shutil.which("ffmpeg"):
        rep.warn("ffmpeg не найден — аудио не перекодировано")
        return
    n = 0
    for ogg in list((out / "songs").rglob("*.ogg")) + list((out / "music").rglob("*.ogg")):
        tmp = ogg.with_suffix(".tmp.ogg")
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(ogg), "-c:a", "libvorbis", "-b:a", bitrate,
                            str(tmp)])
        if r.returncode == 0:
            tmp.replace(ogg)
            n += 1
        else:
            tmp.unlink(missing_ok=True)
    rep.ok(f"Аудио перекодировано в {bitrate}: {n} файлов")


# ----------------------------------------------------------------------------- копирование

PSYCH_ONLY_DIRS = {"weeks", "scripts", "custom_events", "custom_notetypes", "stages"}


def copy_tree(src: Path, dst: Path, skip) -> None:
    for p in src.rglob("*"):
        rel = p.relative_to(src)
        if p.is_dir() or skip(rel):
            continue
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dst / rel)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True, help="ссылка / zip / папка с модом")
    ap.add_argument("--profile", choices=list(PROFILES), default="potato")
    ap.add_argument("--name", default="", help="имя мода (по умолчанию из ввода)")
    ap.add_argument("--out", default="out")
    ap.add_argument("--invert-offsets", action="store_true", help="инвертировать знак смещений анимаций персонажей")
    args = ap.parse_args()

    prof = PROFILES[args.profile]
    rep = Report()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        src = fetch(args.input, work)
        if src.is_file():
            extract(src, work / "src")
            src = work / "src"
        root = find_mod_root(src)
        engine = detect_engine(root)
        name = slug(args.name) or slug(root.name) or "mod"
        print(f"Движок: {engine}, корень: {root}")
        if engine == "unknown":
            raise SystemExit("Не похоже на мод FNF (нет data/, weeks/ или songs/).")

        mod_out = out_dir / name
        if mod_out.exists():
            shutil.rmtree(mod_out)
        mod_out.mkdir(parents=True)

        if engine == "psych":
            song_dirs = find_song_dirs(root)
            song_names = {d.name for d in song_dirs}

            def skip(rel: Path) -> bool:
                parts = rel.parts
                if parts[0] in PSYCH_ONLY_DIRS or rel.name == "pack.json":
                    return True
                if parts[0] == "data" and len(parts) > 1 and parts[1] in song_names:
                    return True
                if parts[0] == "songs" and len(parts) > 1 and parts[1] in song_names:
                    return True
                if parts[0] == "characters":
                    return True
                return False

            copy_tree(root, mod_out, skip)
            for d in song_dirs:
                convert_song(root, d, mod_out, rep)
            factors = optimize_images(mod_out, prof["scale"], rep)
            convert_characters(root, mod_out, factors, args.invert_offsets, rep)
            convert_weeks(root, mod_out, rep)
            for lua in list(root.glob("scripts/**/*.lua")) + list(root.glob("stages/*.lua")) + list(root.glob("custom_events/*")):
                rep.warn(f"Lua/скрипт не переносится: {lua.relative_to(root).as_posix()}")
            if (root / "stages").is_dir():
                rep.warn("Сцены Psych (stages/*.json) не конвертируются — нужны V-Slice сцены")
            (mod_out / "_polymod_meta.json").write_text(json.dumps({
                "title": name, "description": f"Converted from Psych by fnf_convert ({args.profile})",
                "contributors": [{"name": "unknown"}], "api_version": "0.1.0", "mod_version": "1.0.0",
                "license": "All Rights Reserved"}, indent=2), encoding="utf-8")
        else:
            copy_tree(root, mod_out, lambda rel: False)
            factors = optimize_images(mod_out, prof["scale"], rep)
            patch_vslice_characters(mod_out, factors)
            rep.ok("Мод уже V-Slice — выполнена только оптимизация под профиль")

        optimize_audio(mod_out, prof["bitrate"], rep)
        if list(mod_out.rglob("*.mp4")) or list(mod_out.rglob("*.webm")):
            rep.warn("В моде есть видео — на слабых телефонах они сильно лагают, удалите по возможности")

        (out_dir / "report.md").write_text(rep.render(engine, args.profile), encoding="utf-8")
        zip_base = out_dir / f"{name}-vslice-{args.profile}"
        shutil.make_archive(str(zip_base), "zip", out_dir, name)
        print("Готово:", f"{zip_base}.zip")
    return 0


if __name__ == "__main__":
    sys.exit(main())
