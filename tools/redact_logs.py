#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nettoie les transcripts et textes dictees presents dans les logs de WhisperWriter.

Deux modes :

  * masquage (par defaut) : tout le texte qui suit les prefixes sensibles
    ("Transcription: ", "Post-processed line: ", textes traites par le LLM,
    contenu presse-papiers, prompts systeme) est remplace par
    "[masque : N caracteres]" ; le reste du log (erreurs, timings, devices)
    est conserve tel quel.

  * --errors-only : ne garde que les lignes WARNING / ERROR / CRITICAL
    (plus les lignes de traceback qui les suivent). Utile pour partager un
    log court sans aucune dictee.

Exemples :

    python tools/redact_logs.py --dry-run          # apercu, aucune ecriture
    python tools/redact_logs.py                    # masque les logs existants
    python tools/redact_logs.py --errors-only      # ne garde que les erreurs

Le script ecrit de facon atomique (fichier temporaire puis remplacement),
conserve les fins de ligne CRLF et peut tourner pendant que l'app est fermee.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from pathlib import Path

# Marqueurs apres lesquels tout le contenu est une dictee / du texte utilisateur.
# Ils peuvent apparaitre en debut de message ou au milieu
# (ex. "Transcription completed in 2.22 seconds. Post-processed line: ...").
SENSITIVE_PATTERNS = tuple(
    re.compile(p) for p in (
        r"Transcription: ",
        r"Post-processed line: ",
        r"Processed text from [^:\n]{1,40}: ",   # "... from Groq: ...", "... from ChatGPT: ..."
        r"Processing clipboard text: ",
        r"Using system message: ",
        r"base message from settings: ",
        r"Base cleanup system message: ",
        r"Final system message being sent to LLM: ",
        r"Final cleanup system message: ",
    )
)

# En-tete d'une ligne de log : "2026-11-25 13:05:26 | INFO     | root | message"
LINE_RE = re.compile(
    r"^(?P<head>\d{4}-\d{2}-\d{2} [\d:,]+ \| (?P<level>[A-Z]+)\s*\| [^|]+ \| )"
    r"(?P<body>.*?)(?P<eol>\r?\n)?$",
    re.DOTALL,
)

MASK = "[masque : {n} caracteres]"
KEEP_LEVELS = {"WARNING", "ERROR", "CRITICAL"}

# Les requetes HTTP DEBUG contiennent jusqu'a ~3,5 Ko d'echantillons audio
# (repr de b'RIFF...') : inutile et sensible, on coupe.
AUDIO_MARKER = "('audio.wav', b'"
AUDIO_PLACEHOLDER = "('audio.wav', b'<donnees audio omises>')]} [tronque]"


def redact_audio(body: str) -> tuple[str, bool]:
    """Retire les octets audio bruts d'une ligne de log. Retourne (body, modifie)."""
    if "donnees audio omises" in body:
        return body, False
    idx = body.find(AUDIO_MARKER)
    if idx == -1:
        return body, False
    return body[:idx] + AUDIO_PLACEHOLDER, True


def redact_body(body: str) -> tuple[str, bool]:
    """Masque la partie sensible d'un message. Retourne (nouveau_body, modifie)."""
    body, audio_changed = redact_audio(body)

    best: re.Match[str] | None = None
    for pattern in SENSITIVE_PATTERNS:
        m = pattern.search(body)
        if m is not None and (best is None or m.start() < best.start()):
            best = m
    if best is None:
        return body, audio_changed

    text = body[best.end():].strip()
    if not text or text.startswith("[masque"):
        return body, audio_changed
    return f"{body[:best.end()]}{MASK.format(n=len(text))}", True


def process_lines(lines: list[str], errors_only: bool) -> tuple[list[str], int, int]:
    """Retourne (lignes resultat, nb lignes masquees, nb lignes supprimees)."""
    out: list[str] = []
    masked = 0
    dropped = 0
    keep_continuation = False

    for raw in lines:
        m = LINE_RE.match(raw)
        if not m:
            # Ligne de continuation (traceback, message multi-lignes).
            if errors_only:
                if keep_continuation:
                    out.append(raw)
                else:
                    dropped += 1
            else:
                out.append(raw)
            continue

        body, changed = redact_body(m.group("body"))
        if changed:
            masked += 1

        if errors_only and m.group("level") not in KEEP_LEVELS:
            dropped += 1
            keep_continuation = False
            continue

        keep_continuation = errors_only
        eol = m.group("eol") or ""
        out.append(f"{m.group('head')}{body}{eol}")

    return out, masked, dropped


def read_text(path: Path) -> str:
    # errors="replace" : les vieux logs peuvent contenir des octets non UTF-8.
    with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
        return fh.read()


def write_atomic(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".redact-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def find_logs(log_dir: Path) -> list[Path]:
    return sorted(p for p in log_dir.glob("*.log*") if p.is_file())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Masque les dictees dans les logs WhisperWriter.")
    parser.add_argument("--dir", default="logs", help="Dossier des logs (defaut : logs)")
    parser.add_argument("--errors-only", action="store_true",
                        help="Ne garde que WARNING/ERROR/CRITICAL (et leurs tracebacks)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Affiche ce qui serait fait sans rien ecrire")
    args = parser.parse_args(argv)

    log_dir = Path(args.dir)
    if not log_dir.is_dir():
        print(f"Dossier introuvable : {log_dir}", file=sys.stderr)
        return 2

    files = find_logs(log_dir)
    if not files:
        print(f"Aucun fichier de log dans {log_dir}")
        return 0

    total_masked = total_dropped = 0
    for path in files:
        text = read_text(path)
        lines = text.splitlines(keepends=True)
        result, masked, dropped = process_lines(lines, args.errors_only)
        total_masked += masked
        total_dropped += dropped
        detail = f"{masked} ligne(s) masquee(s)"
        if args.errors_only:
            detail += f", {dropped} ligne(s) supprimee(s)"
        action = "apercu" if args.dry_run else "ecrit"
        print(f"{path.name}: {detail} [{action}]")

        if args.dry_run:
            changed = [l for l in result if "[masque" in l]
            for sample in changed[:2]:
                print("   ex. " + sample.strip()[:120])
            continue

        if masked or dropped:
            write_atomic(path, "".join(result))

    verb = "seraient" if args.dry_run else "ont ete"
    print(f"\nBilan : {total_masked} ligne(s) {verb} masquee(s)", end="")
    if args.errors_only:
        print(f", {total_dropped} ligne(s) supprimee(s)")
    else:
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
