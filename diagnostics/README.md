# Diagnostics WhisperWriter

Copies **nettoyees** des logs du `2026-12-06` (dossier `run-2026-12-06/`), destinees au partage / au debogage.

## Ce qui a ete retire

| Element | Traitement |
|---|---|
| Textes dictees (`Transcription: ...`, `Post-processed line: ...`) | remplaces par `[masque : N caracteres]` |
| Textes traites par le LLM (`Processed text from Groq: ...`, etc.) | idem |
| Contenu du presse-papiers, prompts systeme | idem |
| Octets audio bruts dans les requetes HTTP DEBUG (~3,5 Ko/ligne) | remplaces par `<donnees audio omises>` |

Ce qui est conserve : erreurs, warnings, timings, devices, changements d'etat, appels API (URL, statut).

## Verification

- 0 occurrence de texte dicte reel
- 0 octet audio brut
- 0 cle API / email dans les fichiers

## Regenerer

```bat
python tools\redact_logs.py --dry-run      :: apercu
python tools\redact_logs.py               :: masque logs\*.log* en place
python tools\redact_logs.py --errors-only :: ne garde que WARNING/ERROR/CRITICAL
```

Les vrais logs restent dans `logs/` (ignore par git) : seules ces copies `.txt` sont versionnees.
