import json, re, sys

src, dst = sys.argv[1], sys.argv[2]
d = json.load(open(src, encoding="utf-8"))

HEADER = '''names = from(bucket: "network")
  |> range(start: -30d)
  |> filter(fn: (r) => r._measurement == "router" and r._field == "uptime")
  |> group(columns: ["router"])
  |> last()
  |> keep(columns: ["router", "sysname"])
  |> filter(fn: (r) => r.sysname =~ /^${router:regex}$/)
  |> group(columns: ["router"])

withName = (tables=<-) => join(tables: {d: tables |> group(columns: ["router"]), n: names}, on: ["router"])
  |> map(fn: (r) => ({r with router: r.sysname}))
  |> drop(columns: ["sysname"])
  |> group(columns: ["router", "ifName"])

'''

FILTER = '  |> filter(fn: (r) => r.router =~ /^${router:regex}$/)\n'
DEBIT_END = 'debit: if r.ifHCInOctets > r.ifHCOutOctets then r.ifHCInOctets else r.ifHCOutOctets}))'
CAP_END = 'cap: float(v: r._value) * ${f_speed_mult}.0}))\n  |> group(columns: ["router", "ifName"])'
VAR_Q = ('import "influxdata/influxdb/schema"\n'
         'schema.measurementTagValues(bucket: "network", measurement: "interface", tag: "router")')
NEW_VAR_Q = ('from(bucket: "network")\n'
             '  |> range(start: -30d)\n'
             '  |> filter(fn: (r) => r._measurement == "router" and r._field == "uptime")\n'
             '  |> keep(columns: ["sysname"])\n'
             '  |> group()\n'
             '  |> distinct(column: "sysname")')

nq = 0
for p in d["panels"]:
    for t in p["targets"]:
        q = t["query"]
        assert FILTER in q, p["title"]
        q = q.replace(FILTER, "")
        assert q.count(DEBIT_END) == 1, p["title"]
        q = q.replace(DEBIT_END, DEBIT_END + "\n  |> withName()")
        q = q.replace(CAP_END, 'cap: float(v: r._value) * ${f_speed_mult}.0}))\n  |> withName()')
        lines = q.split("\n")
        last_imp = max((i for i, l in enumerate(lines) if l.startswith("import ")), default=-1)
        lines.insert(last_imp + 1, HEADER)
        t["query"] = "\n".join(lines)
        nq += 1

for v in d["templating"]["list"]:
    if v["name"] == "router":
        assert v["query"] == VAR_Q
        v["query"] = NEW_VAR_Q
        v["definition"] = NEW_VAR_Q

d["id"] = None
d["uid"] = "noc-capacity-trends-v2"
d["title"] = "7- NOC - Capacité & Tendances v2"
d["version"] = 1
json.dump(d, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print(nq, "requêtes modifiées")