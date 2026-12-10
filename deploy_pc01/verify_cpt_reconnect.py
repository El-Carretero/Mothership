"""Read-only PC01 CPT recovery verification; never writes EPICS or equipment commands."""
import json, math, os, time, urllib.request, sys
from pathlib import Path
root=Path(r"C:\Users\oh_intern\Documents\Mothership_EPICS")
sys.path.insert(0,str(root))
from app_core import INIT_TRACE
from epics_server.monitor import DG_QUERIES
os.environ.update(EPICS_CA_ADDR_LIST="127.0.0.1:6064",EPICS_CA_AUTO_ADDR_LIST="NO",EPICS_CA_SERVER_PORT="6064",EPICS_CA_REPEATER_PORT="6065")
from caproto.threading.client import Context
def get(url):
    with urllib.request.urlopen(url,timeout=5) as f:return json.load(f)
baseline=json.loads((root/"monitor-data/before_cpt_reconnect.json").read_text(encoding="utf-8-sig"))
ctx=Context(timeout=5)
rows=[]
try:
    names=[f"CH{i}:CPT:{field}"for i in(1,2) for field in("P","AGE","VALID")]
    pvs=dict(zip(names,ctx.get_pvs(*["MS:P01:"+n for n in names])))
    for pv in pvs.values():
        pv.wait_for_connection(timeout=5)
        assert int(pv.access_rights)==1
    for index in range(61):
        s=get("http://127.0.0.1:8765/api/state")
        assert s["read_only"] and not s["hardware_enabled"] and not s["simulated"]
        row={"time":s["time"],"channels":{}}
        for i in(1,2):
            d=s["devices"][f"cpt{i}"]
            ca={field:float(pvs[f"CH{i}:CPT:{field}"].read(timeout=5).data[0])for field in("P","AGE","VALID")}
            row["channels"][str(i)]={"status":d["status"],"http_pressure":s["channels"][str(i)]["pressure"],
                "http_age":s["channels"][str(i)]["pressure_age"],"ca":ca,"sample_count":d["sample_count"],
                "initialization_attempts":d.get("initialization_attempts",0),"connection_count":d.get("connection_count",0)}
        rows.append(row)
        if index%30==0:print(json.dumps(row),flush=True)
        if index<60:time.sleep(2)
finally:ctx.disconnect()
entries=[]
for p in (root/"monitor-data").glob("read_only_wire.jsonl*"):
    for line in p.open(encoding="utf-8"):
        try:r=json.loads(line)
        except ValueError:continue
        if r["time"]>=baseline["time"]:entries.append(r)
entries.sort(key=lambda r:r["time"])
violations=[]; tx_count=0; init_count={"cpt1":0,"cpt2":0}
for r in entries:
    direction=r["direction"]
    if not direction.startswith("TX"):continue
    tx_count+=1
    if direction=="TX":ok=r["data"]["ascii"]=="#RF1\r"
    elif direction=="TX_QUERY":ok=r["data"] in DG_QUERIES
    elif direction=="TX_DISCOVERY":ok=r["data"]=="4211000200000001"
    elif direction=="TX_CPT_INIT":
        d=r["data"];i=d["index"]
        ok=r["device"] in init_count and 0<=i<len(INIT_TRACE) and d["baud"]==4800 and d["hex"]==bytes.fromhex(INIT_TRACE[i][1]).hex() and d["serial"]==s["devices"][r["device"]]["serial"]
        if r["device"] in init_count:init_count[r["device"]]+=1
    else:ok=False
    if not ok:violations.append(r)
summary={}
for i in("1","2"):
    values=[r["channels"][i]for r in rows]
    valid=[v for v in values if v["http_pressure"] is not None and v["http_age"] is not None and v["http_age"]<1 and v["ca"]["VALID"]==1 and v["ca"]["AGE"]<1 and math.isfinite(v["ca"]["P"])]
    summary[i]={"observations":len(values),"valid":len(valid),"all_valid":len(valid)==len(values),"sample_delta":values[-1]["sample_count"]-values[0]["sample_count"],"last":values[-1],
        "pressure_range":[min(v["http_pressure"]for v in valid),max(v["http_pressure"]for v in valid)]if valid else None}
efento=get("http://127.0.0.1:5080/api/status")
report={"time":time.time(),"duration_seconds":rows[-1]["time"]-rows[0]["time"],"summary":summary,
    "audit":{"allowed_tx":tx_count,"init_commands":init_count,"violations":violations},
    "dg_readback_unchanged":s["devices"]["dg645"].get("readback")==baseline["before"]["devices"]["dg645"].get("readback"),
    "efento_same_run":efento["health"]["run_id"]==baseline["efento_run_id"],"efento_samples_before":baseline["efento_samples"],"efento_samples_after":efento["counts"]["samples"],
    "last_state":s,"observations":rows}
(root/"monitor-data/cpt_reconnect_verification.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
print(json.dumps({k:v for k,v in report.items()if k not in("last_state","observations")}),flush=True)
assert not violations
