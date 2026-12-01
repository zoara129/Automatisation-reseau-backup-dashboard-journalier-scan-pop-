import base64
import getpass
import json
import sys
import urllib.error
import urllib.request

GRAFANA = "http://localhost:13000"
DS_UID = "fg2h4oo9wupdsa"      # source de données InfluxDB
FOLDER_TITLE = "noc"
GROUP = "noc-1m"
USER = "admin"

Q_PING = '''from(bucket: "network")
  |> range(start: -15m)
  |> filter(fn: (r) => r._measurement == "ping" and r._field == "packets_received")
  |> group(columns: ["router"])
  |> sort(columns: ["_time"])'''

# Fenêtre de 7 jours : un routeur muet depuis plus de 24 h reste visible
Q_COLLECTE = '''from(bucket: "network")
  |> range(start: -7d)
  |> filter(fn: (r) => r._measurement == "interface")
  |> last()
  |> keep(columns: ["_time", "router"])
  |> group(columns: ["router"])
  |> max(column: "_time")
  |> map(fn: (r) => ({router: r.router, _time: now(), _value: float(v: int(v: now()) - int(v: r._time)) / 60000000000.0}))'''

Q_SCRIPTS = '''from(bucket: "network")
  |> range(start: -7d)
  |> filter(fn: (r) => r._measurement == "script_run" and r._field == "duration_s")
  |> filter(fn: (r) => not exists r.test or r.test != "true")
  |> group(columns: ["script"])
  |> last()
  |> map(fn: (r) => ({script: r.script, _time: now(), _value: if r.status == "fail" or float(v: int(v: now()) - int(v: r._time)) / 1000000000.0 > (if r.script == "hardware.py" then 900.0 else 93600.0) then 1.0 else 0.0}))'''

Q_CONFIG = '''from(bucket: "network")
  |> range(start: -3d)
  |> filter(fn: (r) => r._measurement == "config_diff" and r._field == "status")
  |> filter(fn: (r) => not exists r.test or r.test != "true")
  |> group(columns: ["router"])
  |> last()
  |> map(fn: (r) => ({router: r.router, _time: now(), _value: if r._value == "suspect" then 1.0 else 0.0}))'''


def make_rule(folder_uid, title, query, seconds, op, threshold, pending, summary, severity):
    expr_ds = {"type": "__expr__", "uid": "__expr__"}
    return {
        "orgID": 1,
        "folderUID": folder_uid,
        "ruleGroup": GROUP,
        "title": title,
        "condition": "C",
        "for": pending,
        "noDataState": "Alerting",
        "execErrState": "Error",
        "isPaused": False,
        "annotations": {"summary": summary},
        "labels": {"severity": severity},
        "data": [
            {
                "refId": "A",
                "relativeTimeRange": {"from": seconds, "to": 0},
                "datasourceUid": DS_UID,
                "model": {
                    "refId": "A",
                    "query": query,
                    "intervalMs": 1000,
                    "maxDataPoints": 43200,
                    "datasource": {"type": "influxdb", "uid": DS_UID},
                },
            },
            {
                "refId": "B",
                "relativeTimeRange": {"from": 0, "to": 0},
                "datasourceUid": "__expr__",
                "model": {
                    "refId": "B",
                    "type": "reduce",
                    "expression": "A",
                    "reducer": "last",
                    "settings": {"mode": "dropNN"},
                    "datasource": expr_ds,
                },
            },
            {
                "refId": "C",
                "relativeTimeRange": {"from": 0, "to": 0},
                "datasourceUid": "__expr__",
                "model": {
                    "refId": "C",
                    "type": "threshold",
                    "expression": "B",
                    "conditions": [{"evaluator": {"type": op, "params": [threshold]}}],
                    "datasource": expr_ds,
                },
            },
        ],
    }


def build_rules(folder_uid):
    return [
        make_rule(
            folder_uid, "Routeur injoignable", Q_PING, 900, "lt", 1, "3m",
            "Routeur {{ $labels.router }} injoignable au ping", "critical",
        ),
        make_rule(
            folder_uid, "Collecte SNMP arrêtée", Q_COLLECTE, 604800, "gt", 10, "2m",
            "Plus de données SNMP du routeur {{ $labels.router }} depuis plus de 10 min", "critical",
        ),
        make_rule(
            folder_uid, "Script en échec ou en retard", Q_SCRIPTS, 604800, "gt", 0, "5m",
            "Script {{ $labels.script }} en échec ou en retard", "warning",
        ),
        make_rule(
            folder_uid, "Configuration suspecte", Q_CONFIG, 259200, "gt", 0, "1m",
            "Sauvegarde de config suspecte (vide ou tronquée) sur {{ $labels.router }}", "warning",
        ),
    ]


def api(method, path, auth, body=None):
    req = urllib.request.Request(
        GRAFANA + path,
        data=None if body is None else json.dumps(body).encode("utf-8"),
        method=method,
    )
    req.add_header("Authorization", "Basic " + auth)
    req.add_header("Content-Type", "application/json")
    # Garde les règles modifiables depuis l'interface Grafana
    req.add_header("X-Disable-Provenance", "true")
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8") or "null")


def http_error(e):
    return f"{e.code} : {e.read().decode('utf-8', 'replace')}"


def main():
    args = set(sys.argv[1:])
    if "--dry-run" in args:
        for r in build_rules("FOLDER_UID"):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        return 0

    password = getpass.getpass(f"Mot de passe Grafana ({USER}) : ")
    auth = base64.b64encode(f"{USER}:{password}".encode("utf-8")).decode("ascii")

    try:
        folders = api("GET", "/api/folders", auth)
        folder = next((f for f in folders if f["title"] == FOLDER_TITLE), None)
        if folder is None:
            print(f"Dossier '{FOLDER_TITLE}' introuvable.")
            return 1
        existing = {r["title"]: r for r in api("GET", "/api/v1/provisioning/alert-rules", auth)}
    except urllib.error.HTTPError as e:
        print("Erreur " + http_error(e))
        return 1
    except urllib.error.URLError as e:
        print(f"Grafana injoignable sur {GRAFANA} : {e.reason}")
        return 1

    rules = build_rules(folder["uid"])

    if "--remove" in args:
        found = [r["title"] for r in rules if r["title"] in existing]
        if not found:
            print("Aucune de ces règles n'existe : rien à supprimer.")
            return 0
        print("Règles qui vont être supprimées :")
        for t in found:
            print(f"  - {t}")
        if input("Taper 'oui' pour confirmer : ").strip().lower() != "oui":
            print("Annulé.")
            return 0
        for t in found:
            try:
                api("DELETE", f"/api/v1/provisioning/alert-rules/{existing[t]['uid']}", auth)
                print(f"x supprimée : {t}")
            except urllib.error.HTTPError as e:
                print(f"! échec suppression '{t}' ({http_error(e)})")
        return 0

    update = "--update" in args
    for rule in rules:
        title = rule["title"]
        try:
            if title in existing:
                if not update:
                    print(f"- déjà présente, ignorée : {title} (--update pour l'écraser)")
                    continue
                rule["uid"] = existing[title]["uid"]
                api("PUT", f"/api/v1/provisioning/alert-rules/{rule['uid']}", auth, rule)
                print(f"~ mise à jour : {title}")
            else:
                api("POST", "/api/v1/provisioning/alert-rules", auth, rule)
                print(f"+ créée : {title}")
        except urllib.error.HTTPError as e:
            print(f"! échec '{title}' ({http_error(e)})")
    return 0


if __name__ == "__main__":
    sys.exit(main())