import argparse
import difflib
import hashlib
import re
import sys
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

from common import Point, tracked_run, write_points

BACKUPS = Path(__file__).resolve().parent.parent / "backups"

# SAR-8_Tour_87_2026-11-23_0954.cfg -> routeur, date, heure
FILE_RE = re.compile(r"^(?P<router>.+)_(?P<date>\d{4}-\d{2}-\d{2})_(?P<hm>\d{4})\.cfg$")

# En-têtes qui changent à chaque génération du fichier : sans ça, tous les jours
# auraient une fausse différence. Estimation à vérifier avec --raw sur de vrais
# fichiers, et à compléter si besoin.
IGNORE_RE = re.compile(r"^\s*#\s*(Generated|Finished|Last modified|Last saved|Saved|Built on)\b", re.I)

# Lignes pouvant contenir un secret : comparées (un changement de mot de passe
# doit être détecté). Avec --mask, leur contenu est remplacé par un texte neutre
# dans ce qui est STOCKÉ ; à l'écran et dans les logs, il est TOUJOURS masqué.
SECRET_RE = re.compile(
    r"(password|community|authentication-key|privacy-key|secret|hash2?|\bkey\b|psk|passphrase|token|credential)", re.I)

# MODE DE MASQUAGE DES DONNÉES STOCKÉES (InfluxDB / Grafana).
# False par défaut : tout est stocké en clair. --mask le passe à True.
MASK = False

# Pour le détail par section : lignes sans intérêt (commentaires, echo, exit)
COMMENT_RE = re.compile(r"^\s*(#|echo\b)")
EXIT_RE = re.compile(r"^\s*exit(\s+all)?\s*$")

MIN_BYTES = 1000      # en dessous, le fichier est considéré vide/tronqué
DROP_RATIO = 0.5      # une config qui perd plus de la moitié de sa taille est suspecte
MAX_CHARS = 8000      # taille max du diff stocké dans InfluxDB
MAX_PRINT = 40        # nombre de lignes de diff affichées à l'écran
MAX_CHANGES = 300     # nombre max de lignes détaillées (section + ligne) écrites par jour et par routeur
MAX_LINES = 20000     # nombre max de lignes du fichier complet écrites par jour et par routeur (--lines)
LINE_TEXT_MAX = 400   # longueur max d'une ligne stockée (le reste est coupé)

# Texte long qui ressemble à une clé/un jeton : signalé pour relecture (--lines sans --write, avec --mask)
SUSPECT_RE = re.compile(r"[A-Za-z0-9+/=_\-]{24,}")


# ---------------------------------------------------------------------------
# Lecture des sauvegardes
# ---------------------------------------------------------------------------

def day_refs(router_dir):
    """Une sauvegarde de référence par jour : (jour, heure du fichier, chemin).

    On prend le dernier fichier du jour dont la taille est normale ; si aucun ne
    l'est, le dernier fichier tout court (il sera marqué suspect).
    """
    by_day = {}
    for path in router_dir.iterdir():
        m = FILE_RE.match(path.name)
        if not m:
            continue
        ts = datetime.strptime(f"{m['date']} {m['hm']}", "%Y-%m-%d %H%M")
        by_day.setdefault(ts.date(), []).append((ts, path))

    refs = []
    for day in sorted(by_day):
        files = sorted(by_day[day])
        valid = [f for f in files if f[1].stat().st_size >= MIN_BYTES]
        ts, path = (valid or files)[-1]
        refs.append((day, ts, path))
    return refs


def read_lines(path, ignore=True):
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = [line.rstrip() for line in f]
    if ignore:
        lines = [line for line in lines if not IGNORE_RE.match(line)]
    return lines


# ---------------------------------------------------------------------------
# Masquage
# ---------------------------------------------------------------------------

def _hide(text):
    """Masquage TOUJOURS actif (écran, logs) : ne garde que le mot-clé repéré."""
    m = SECRET_RE.search(text)
    if m:
        return f"{m.group(1)} *** (valeur masquée)"
    return text


def _mask_line(line):
    """Ligne de diff (signe + texte) masquée, pour l'écran et les logs."""
    if line and line[0] in "+- " and SECRET_RE.search(line[1:]):
        return line[0] + " [ligne masquée : secret]"
    return line


def hide(text):
    """Valeur STOCKÉE : masquée seulement avec --mask."""
    return _hide(text) if MASK else text


def mask(line):
    """Ligne de diff stockée : garde le signe +/-/espace ; contenu caché seulement avec --mask."""
    if MASK:
        return _mask_line(line)
    return line


# ---------------------------------------------------------------------------
# Comparaison
# ---------------------------------------------------------------------------

def compare(old_path, new_path, ignore=True):
    """Retourne (ajoutées, supprimées, lignes sensibles modifiées, texte, tronqué)."""
    diff = list(difflib.unified_diff(
        read_lines(old_path, ignore), read_lines(new_path, ignore), lineterm="", n=2))
    body = diff[2:]  # on saute les deux lignes d'en-tête ---/+++
    changed = [line for line in body if line[:1] in ("+", "-")]
    added = sum(1 for line in changed if line.startswith("+"))
    removed = len(changed) - added
    secrets = sum(1 for line in changed if SECRET_RE.search(line[1:]))

    text = "\n".join(mask(line) if line and line[0] in "+- " else line for line in body)
    truncated = 0
    if len(text) > MAX_CHARS:
        cut = text[:MAX_CHARS].rsplit("\n", 1)[0]
        text = f"{cut}\n... (tronqué : {added + removed} lignes modifiées au total)"
        truncated = 1
    return added, removed, secrets, text, truncated


def sections(lines):
    """Pour chaque ligne, le chemin des sections parentes d'après l'indentation.

    Exemple : 'configure > router Base > interface "to-pe1"'.
    Les commentaires, les 'echo' et les 'exit' ne changent pas le chemin.
    """
    stack = []   # [(indentation, texte)]
    paths = []
    for raw in lines:
        if not raw.strip() or COMMENT_RE.match(raw):
            paths.append("")
            continue
        expanded = raw.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip())
        while stack and stack[-1][0] >= indent:
            stack.pop()
        paths.append(" > ".join(txt for _, txt in stack))
        if not EXIT_RE.match(raw):
            stack.append((indent, hide(raw.strip())))
    return paths


def changes(old_path, new_path, ignore=True):
    """Liste (signe, section, ligne) des lignes ajoutées/supprimées.

    Même découpage que unified_diff (SequenceMatcher par défaut), donc les mêmes
    lignes modifiées, moins les lignes vides, commentaires, echo et exit.
    """
    old = read_lines(old_path, ignore)
    new = read_lines(new_path, ignore)
    p_old, p_new = sections(old), sections(new)

    rows = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if tag == "equal":
            continue
        for i in range(i1, i2):
            rows.append(("-", p_old[i], old[i]))
        for j in range(j1, j2):
            rows.append(("+", p_new[j], new[j]))

    details = []
    for sign, section, line in rows:
        if not line.strip() or COMMENT_RE.match(line) or EXIT_RE.match(line):
            continue
        details.append((sign, section or "(racine)", hide(line.strip())))

    if len(details) > MAX_CHANGES:
        extra = len(details) - MAX_CHANGES
        details = details[:MAX_CHANGES]
        details.append(("*", "(suite)", f"... {extra} autre(s) ligne(s) modifiée(s) non détaillée(s)"))
    return details


def load_raw(path):
    """Toutes les lignes du fichier, sans rien ignorer (pour l'affichage du fichier complet)."""
    with open(path, encoding="utf-8", errors="replace") as f:
        return [line.rstrip() for line in f]


def mask_full(line):
    """Ligne prête à être stockée : indentation conservée (espaces insécables, pour que
    Grafana ne les écrase pas). Contenu des lignes sensibles remplacé seulement avec --mask."""
    expanded = line.expandtabs(4)
    stripped = expanded.strip()
    if not stripped:
        return "\u00a0"
    indent = len(expanded) - len(expanded.lstrip())
    text = hide(stripped)
    return ("\u00a0" * min(indent, 60)) + text


def line_meta(raw_lines):
    """Pour chaque ligne du fichier : (section, chemin, clé de comparaison).

    La clé = chemin hiérarchique (d'après l'indentation) + numéro d'occurrence.
    Elle permet à Grafana de comparer deux dates QUELCONQUES, même si des lignes ont été
    insérées entre les deux (les numéros de ligne, eux, se décalent).
    Les en-têtes variables (IGNORE_RE) ont une clé commune : jamais signalés comme changés.
    Avec --mask, la clé d'une ligne sensible contient une empreinte (pas le secret).
    """
    metas, stack, seen = [], [], {}
    section = "En-tete"
    for raw in raw_lines:
        expanded = raw.expandtabs(4)
        s = expanded.strip()
        indent = len(expanded) - len(expanded.lstrip())
        if s.startswith('echo "') and s.count('"') >= 2:
            section = s.split('"')[1]
            stack = []

        piece = s
        if MASK and s and SECRET_RE.search(s):
            piece = _hide(s) + "~" + hashlib.sha1(s.encode("utf-8", "replace")).hexdigest()[:8]

        if not s:
            path = f"{section} | (ligne vide)"
        elif IGNORE_RE.match(raw):
            path = f"{section} | (en-tete variable)"
        elif s.startswith("#"):
            path = f"{section} | {piece}"
        else:
            while stack and stack[-1][0] >= indent:
                stack.pop()
            stack.append((indent, piece))
            path = " > ".join(t for _, t in stack)

        n = seen.get(path, 0) + 1
        seen[path] = n
        metas.append((section, path, f"{path}#{n}"))
    return metas


def line_marks(old_path, new_path, ignore=True):
    """Numéros de lignes (indices dans le fichier d'origine) supprimées côté ancien fichier
    et ajoutées côté nouveau. Même découpage que unified_diff : mêmes lignes modifiées."""
    def load(path):
        raw = load_raw(path)
        keep = [i for i, line in enumerate(raw) if not (ignore and IGNORE_RE.match(line))]
        return raw, keep

    old_raw, old_keep = load(old_path)
    new_raw, new_keep = load(new_path)
    old = [old_raw[i] for i in old_keep]
    new = [new_raw[i] for i in new_keep]
    removed, added = set(), set()
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new).get_opcodes():
        if tag == "equal":
            continue
        removed.update(old_keep[i] for i in range(i1, i2))
        added.update(new_keep[j] for j in range(j1, j2))
    return removed, added


def analyse(router, refs, ignore=True):
    """Compare chaque jour avec la dernière sauvegarde de référence valide."""
    results = []
    last_good = None  # (jour, chemin, taille) du dernier fichier utilisable comme référence
    for day, _ts, path in refs:
        size = path.stat().st_size
        too_small = size < MIN_BYTES
        res = {
            "router": router, "day": day, "status": "first",
            "file_new": path.name, "file_old": "-", "size_new": size, "size_old": 0,
            "days_between": 0.0, "added": 0, "removed": 0, "secrets": 0,
            "text": "", "truncated": 0, "details": [],
            "path": path, "old_path": None, "old_day": None,
            "added_idx": set(), "removed_idx": set(), "lines_total": len(load_raw(path)),
        }
        if last_good is None:
            if too_small:
                res["status"] = "suspect"
        else:
            old_day, old_path, old_size = last_good
            added, removed, secrets, text, truncated = compare(old_path, path, ignore)
            res.update(
                file_old=old_path.name, size_old=old_size,
                days_between=float((day - old_day).days),
                added=added, removed=removed, secrets=secrets, text=text, truncated=truncated,
                old_path=old_path, old_day=old_day,
            )
            if too_small or size < old_size * DROP_RATIO:
                res["status"] = "suspect"
            elif added or removed:
                res["status"] = "changed"
                # détail par section : seulement pour un vrai changement
                # (pas pour une sauvegarde suspecte ni une première sauvegarde)
                res["details"] = changes(old_path, path, ignore)
                # marquage ligne par ligne pour l'affichage du fichier complet (--lines)
                res["removed_idx"], res["added_idx"] = line_marks(old_path, path, ignore)
            else:
                res["status"] = "unchanged"

        # un fichier vide ne sert jamais de référence pour le lendemain
        if not too_small:
            last_good = (day, path, size)
        results.append(res)
    return results


# ---------------------------------------------------------------------------
# InfluxDB
# ---------------------------------------------------------------------------

def day_time(day):
    # Midi heure locale : .astimezone() sur une date sans fuseau = heure du serveur
    return datetime.combine(day, dtime(12, 0)).astimezone()


def build_point(res, test):
    when = day_time(res["day"])
    p = (
        Point("config_diff")
        .tag("router", res["router"])
        .field("status", res["status"])
        .field("changed", 1 if (res["status"] != "first" and (res["added"] or res["removed"])) else 0)
        .field("lines_added", res["added"])
        .field("lines_removed", res["removed"])
        .field("secret_changes", res["secrets"])
        .field("size_new", res["size_new"])
        .field("size_old", res["size_old"])
        .field("days_between", res["days_between"])
        .field("truncated", res["truncated"])
        .field("lines_total", res["lines_total"])
        .field("file_new", res["file_new"])
        .field("file_old", res["file_old"])
        .field("diff_text", res["text"] if res["text"] else "Aucun changement")
        .time(when)
    )
    if test:
        p = p.tag("test", "true")
    return p


def build_change_points(res, test):
    """Un point 'config_change' par ligne modifiée : section + ligne.

    Le tag idx (9999 - n) rend chaque point unique (sinon InfluxDB écraserait les
    points de même routeur/jour/signe) et permet de retrouver l'ordre du fichier
    avec un tri décroissant dans Grafana.
    """
    when = day_time(res["day"])
    points = []
    for n, (sign, section, line) in enumerate(res["details"]):
        p = (
            Point("config_change")
            .tag("router", res["router"])
            .tag("sign", sign)
            .tag("idx", f"{9999 - n:04d}")
            .field("section", section[:500])
            .field("line", line[:500])
            .time(when)
        )
        if test:
            p = p.tag("test", "true")
        points.append(p)
    return points


def build_line_points(res, test):
    """Fichier complet : un point 'config_line' par ligne.

    Champs : n (numéro), text (indentation conservée), added (0/1 par rapport à la veille),
    key / section / path (pour comparer deux dates quelconques dans Grafana).
    Les lignes de la sauvegarde précédente qui ont disparu reçoivent removed=1 : même série et
    même horodatage, InfluxDB fusionne les champs.
    Chaque ligne a son propre horodatage (midi + n millisecondes), donc aucun point n'en écrase un autre.
    """
    router = res["router"]
    points = []

    def make(day, i):
        n = i + 1
        p = (
            Point("config_line")
            .tag("router", router)
            .tag("day", day.isoformat())
        )
        return p, day_time(day) + timedelta(milliseconds=n), n

    raw = load_raw(res["path"])
    metas = line_meta(raw)
    for i, line in enumerate(raw[:MAX_LINES]):
        section, path, key = metas[i]
        p, when, n = make(res["day"], i)
        p = (
            p.field("n", n)
            .field("text", mask_full(line)[:LINE_TEXT_MAX])
            .field("added", 1 if i in res["added_idx"] else 0)
            .field("key", key[:1000])
            .field("section", section[:200])
            .field("path", path[:1000])
            .time(when)
        )
        if test:
            p = p.tag("test", "true")
        points.append(p)

    if res["old_day"] is not None:
        for i in sorted(res["removed_idx"]):
            if i >= MAX_LINES:
                continue
            p, when, _n = make(res["old_day"], i)
            p = p.field("removed", 1).time(when)
            if test:
                p = p.tag("test", "true")
            points.append(p)
    return points


# ---------------------------------------------------------------------------
# Programme principal
# ---------------------------------------------------------------------------

def show(res):
    if res["status"] == "first":
        detail = "première sauvegarde connue"
    elif res["status"] == "unchanged":
        detail = "aucun changement"
    else:
        detail = f"+{res['added']} -{res['removed']}"
        if res["secrets"]:
            detail += f" (dont {res['secrets']} ligne(s) sensible(s))"
    ecart = f", {int(res['days_between'])} jour(s) d'écart" if res["days_between"] > 1 else ""
    print(f"{res['router']} {res['day']} [{res['status']}] {res['file_old']} -> {res['file_new']} : {detail}{ecart}")
    if res["status"] == "suspect":
        print(f"    /!\\ taille {res['size_old']} -> {res['size_new']} octets : récupération à vérifier")
    if res["status"] == "changed" and res["details"]:
        # affichage par section ; l'écran et les logs sont TOUJOURS masqués
        last_section = None
        for sign, section, line in res["details"][:MAX_PRINT]:
            if section != last_section:
                print(f"    [{_hide(section)}]")
                last_section = section
            print(f"      {sign} {_hide(line)}")
        if len(res["details"]) > MAX_PRINT:
            print(f"      ... ({len(res['details']) - MAX_PRINT} ligne(s) de plus, non affichées ici)")
    elif res["status"] in ("changed", "suspect") and res["text"]:
        for line in res["text"].splitlines()[:MAX_PRINT]:
            print(f"    {_mask_line(line)}")


def show_lines(res):
    """Aperçu de ce qui sera écrit avec --lines. Ne montre jamais de secret à l'écran."""
    raw = load_raw(res["path"])
    sens = [i + 1 for i, line in enumerate(raw) if line.strip() and SECRET_RE.search(line)]
    print(f"    [fichier complet] {len(raw)} ligne(s), {min(len(raw), MAX_LINES)} à écrire"
          f" ; marquées ajoutées : {len(res['added_idx'])} ; supprimées côté veille : {len(res['removed_idx'])}")
    if len(raw) > MAX_LINES:
        print(f"    /!\\ fichier plus long que {MAX_LINES} lignes : seules les {MAX_LINES} premières seront écrites")
    if not MASK:
        print(f"    /!\\ MODE NON MASQUÉ : {len(sens)} ligne(s) sensibles seront lisibles dans InfluxDB et Grafana"
              f" (lignes {', '.join(map(str, sens[:20]))}{'...' if len(sens) > 20 else ''})")
        return
    print(f"    lignes MASQUÉES ({len(sens)}) : numéros {', '.join(map(str, sens[:MAX_PRINT]))}")
    suspects = []
    for i, line in enumerate(raw):
        if not line.strip() or SECRET_RE.search(line):
            continue
        for tok in SUSPECT_RE.findall(line):
            if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok):
                suspects.append(i + 1)
                break
    print(f"    lignes NON masquées à vérifier ({len(suspects)}) : texte long qui ressemble à une clé ou un jeton")
    if suspects:
        print(f"      numéros : {', '.join(map(str, suspects[:MAX_PRINT]))}")
        print("    /!\\ si l'une de ces lignes contient un secret, N'ÉCRIS PAS (--write) : ajoute son mot-clé à SECRET_RE")


def main():
    global MASK
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true", help="écrire dans InfluxDB (sinon affichage seul)")
    ap.add_argument("--test", action="store_true", help="ajoute le tag test=true (pour nettoyer ensuite)")
    ap.add_argument("--all", action="store_true", help="tout l'historique (sinon seulement le dernier jour)")
    ap.add_argument("--raw", action="store_true", help="diagnostic : diff des 2 dernières sauvegardes sans rien ignorer")
    ap.add_argument("--lines", action="store_true",
                    help="écrire aussi le fichier complet ligne par ligne (config_line) pour les panneaux de comparaison")
    ap.add_argument("--mask", action="store_true",
                    help="masque password/community/clés dans ce qui est STOCKÉ (par défaut : tout en clair)")
    ap.add_argument("--last", type=int, default=1, metavar="N",
                    help="traiter les N derniers jours au lieu d'un seul (ex. --last 2 : veille et aujourd'hui)")
    args = ap.parse_args()
    if args.last < 1:
        sys.exit("--last doit être au moins 1")
    MASK = args.mask

    if args.raw and args.write:
        sys.exit("--raw sert uniquement à regarder : ne le combine pas avec --write")
    if not BACKUPS.is_dir():
        sys.exit(f"Dossier introuvable : {BACKUPS}")
    router_dirs = sorted(d for d in BACKUPS.iterdir() if d.is_dir())
    if not router_dirs:
        sys.exit(f"Aucun sous-dossier de routeur dans {BACKUPS}")

    points = []
    days_done = 0
    counts = {"changed": 0, "suspect": 0}
    failed = []
    with tracked_run("config_diff.py", test=args.test, enabled=args.write) as run:
        for router_dir in router_dirs:
            router = router_dir.name
            try:
                refs = day_refs(router_dir)
                if not refs:
                    print(f"{router} : aucune sauvegarde reconnue dans {router_dir}")
                    continue
                results = analyse(router, refs, ignore=not args.raw)
            except Exception as exc:  # un routeur en erreur ne bloque pas les autres
                print(f"[ERREUR] {router} : {exc}")
                failed.append(router)
                continue

            if args.raw:
                if len(refs) < 2:
                    print(f"{router} : moins de 2 jours de sauvegarde, rien à comparer")
                else:
                    print(f"=== {router} : {refs[-2][2].name} -> {refs[-1][2].name} (rien d'ignoré) ===")
                    show(results[-1])
                continue

            selected = results if args.all else results[-args.last:]
            for res in selected:
                show(res)
                if args.lines:
                    show_lines(res)
                if res["status"] in counts:
                    counts[res["status"]] += 1
                days_done += 1
                points.append(build_point(res, args.test))
                points.extend(build_change_points(res, args.test))
                if args.lines:
                    points.extend(build_line_points(res, args.test))

        if args.raw:
            return
        if not args.write:
            print("\nMode affichage : rien n'a été écrit (ajoute --write pour écrire).")
        else:
            if not MASK:
                print("\n/!\\ Mode NON masqué : mots de passe et community stockés en clair (ajoute --mask pour les cacher).")
            if points:
                for k in range(0, len(points), 5000):  # par paquets : fichier complet = beaucoup de points
                    write_points(points[k:k + 5000])
                print(f"\n{len(points)} point(s) écrit(s) dans InfluxDB.")
            else:
                print("\nAucun point à écrire : rien n'est envoyé.")
            run["message"] = (f"{days_done} jour(s) analysé(s), {counts['changed']} changé(s), "
                              f"{counts['suspect']} suspect(s)")
            if failed:
                run["ok"] = False

    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()