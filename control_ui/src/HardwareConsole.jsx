import React,{useEffect,useRef,useState} from 'react';
import {Aperture,ArrowUpRight,Camera,CircleStop,Gauge,KeyRound,Power,Radio,Zap} from 'lucide-react';
import {EnvironmentPanel} from './EnvironmentPanel';
import {newId} from './id';
import './hardware.css';

const terminal=new Set(['completed','rejected','failed','stopped','interrupted']);
const fmt=(v,n=2)=>typeof v==='number'&&Number.isFinite(v)?v.toFixed(n):'—';
const initialShot={name:'압력 · 동기 촬영',targets_mbar:[200,500],fps:50,duration_s:1,valve_delay_ms:50,valve2_delay_ms:50,valve_width_ms:100,valve2_width_ms:100};
function Trace({history}){
  const rows=history.slice(-120), max=Math.max(10,...rows.flatMap(r=>[r['1']?.pressure||0,r['2']?.pressure||0]))*1.12;
  return <div className="hw-trace"><div className="hw-trace-scale">{fmt(max,0)} mbar <span>최근 60초 · CPT 실측</span></div><svg viewBox="0 0 1000 145" role="img" aria-label="두 CPT 압력 추이">
    {[25,70,115].map(y=><line key={y} x1="0" x2="1000" y1={y} y2={y} stroke="#d5d7d0"/>)}
    {['1','2'].map((ch,j)=>{let gap=true;const d=rows.map((r,i)=>{const p=r[ch]?.pressure;if(p==null){gap=true;return ''}const s=`${gap?'M':'L'}${i/119*1000},${140-p/max*125}`;gap=false;return s}).join(' ');return <path key={ch} d={d} fill="none" stroke={j?'#b76c2b':'#086b62'} strokeWidth="2.5"/>})}
  </svg><div className="hw-legend"><b>● CH1</b><b>● CH2</b><span>통신 공백은 연결해서 그리지 않습니다.</span></div></div>
}
export function HardwareConsole({state,online,history}){
  const client=useRef(newId()).current;
  const [key,setKey]=useState(''),[entry,setEntry]=useState(''),[message,setMessage]=useState(''),[busy,setBusy]=useState(false);
  const [pending,setPending]=useState(null),[confirm,setConfirm]=useState(null),[checked,setChecked]=useState(false),[tab,setTab]=useState('control');
  const [settings,setSettings]=useState({'1':{mode:'MANUAL',manual:0,target:200},'2':{mode:'MANUAL',manual:0,target:500}});
  const [shot,setShot]=useState(initialShot),[records,setRecords]=useState([]);
  const viewer=state.gateway_read_only,own=state.owner===client,armed=state.armed;
  const active=state.run?.status==='running',editable=online&&own&&!!key&&!viewer&&!busy;
  const ready=editable&&armed&&!active;
  async function api(path,body,secret=key){
    const response=await fetch('/api'+path,{method:body===undefined?'GET':'POST',headers:{'Content-Type':'application/json',...(secret?{Authorization:'Bearer '+secret}:{})},...(body===undefined?{}:{body:JSON.stringify(body)}),signal:AbortSignal.timeout(10000)});
    const text=await response.text();let result;try{result=JSON.parse(text)}catch{result={detail:text}}
    if(!response.ok)throw new Error(typeof result.detail==='string'?result.detail:JSON.stringify(result.detail));return result;
  }
  useEffect(()=>{if(!own||!key||viewer)return;const timer=setInterval(()=>{api('/commands',{id:newId(),client,action:'renew'}).catch(()=>{})},4000);return()=>clearInterval(timer)},[own,key,viewer]);
  useEffect(()=>{if(!pending)return;let closed=false;async function poll(){try{const r=await api('/commands/'+pending);if(closed)return;if(terminal.has(r.status)){setMessage(`${r.status} · ${r.message}`);setPending(null);return}}catch{}if(!closed)setTimeout(poll,500)}poll();return()=>{closed=true}},[pending,key]);
  useEffect(()=>{if(tab!=='records'||viewer)return;api('/hardware-runs').then(setRecords).catch(e=>setMessage(e.message))},[tab,state.run?.status]);
  async function command(action,fields={}){
    const id=newId();setBusy(true);
    try{
      let result;try{result=await api('/commands',{id,client,action,...fields})}
      catch(error){result=await api('/commands/'+id).catch(()=>null);if(!result?.id)throw new Error(`${error.message} · 접수 불명: 자동 재전송하지 않습니다.`)}
      setMessage(`${result.status} · ${result.message}`);
      if(!terminal.has(result.status))setPending(id);
    }catch(error){setMessage(error.message)}finally{setBusy(false)}
  }
  async function authenticate(event){event.preventDefault();try{await api('/auth',{},entry);setKey(entry);setEntry('');setMessage('운영자 인증 완료. 제어권을 가져온 뒤 장비를 연결하세요.')}catch(error){setMessage(error.message)}}
  function ask(action,fields,title,description){setChecked(false);setConfirm({action,fields,title,description})}
  function change(ch,name,value){setSettings(s=>({...s,[ch]:{...s[ch],[name]:value}}))}
  function shotNumber(name,label,min,max,step=1){return <label>{label}<input type="number" min={min} max={max} step={step} value={shot[name]} disabled={!ready} onChange={e=>setShot(s=>({...s,[name]:Number(e.target.value)}))}/></label>}
  const fresh=online&&[1,2].every(i=>{const c=state.channels[String(i)];return c?.pressure!=null&&c.pressure_age!=null&&c.pressure_age<=1&&c.flow_actual!=null&&c.flow_age!=null&&c.flow_age<=1.5});
  return <div className="hardware-console">
    <header className="hw-header"><div className="hw-brand"><Aperture size={32}/><div>MOTHERSHIP<small>LABORATORY CONTROL / PC01</small></div></div><div className="hw-live"><i className={online?'on':''}/>{online?'EPICS LIVE':'CONNECTION LOST'}</div><button className="hw-stop" disabled={!key||viewer} onClick={()=>command('stop')}><CircleStop/>전체 중단 <span>0 / OFF 요청</span></button></header>
    <main className="hw-main">
      <div className="hw-title"><div><p className="hw-eyebrow">INSTRUMENT PANEL / 01</p><h1>실험 제어실<span>실측. 설정. 실행.</span></h1></div><div className="hw-mode"><i className={armed?'on':''}/><strong>{armed?'OUTPUT ENABLED':'OUTPUT DISARMED'}</strong><small>{state.phase} · {viewer?'관찰 전용':own?'내가 제어 중':'관찰 중'}</small></div></div>
      {!online&&<div className="hw-alert" role="alert">연결 끊김 — 표시값은 마지막 수신 값입니다. 새 동작을 실행할 수 없습니다.</div>}
      {state.fault&&<div className="hw-alert" role="alert">{state.fault}</div>}
      {message&&<div className="hw-notice" role="status">{message}<button onClick={()=>setMessage('')} aria-label="알림 닫기">×</button></div>}
      <section className="hw-access">
        <div><KeyRound size={19}/><strong>운영자</strong><span>{own?`제어권 ${fmt(state.lease_remaining,0)}s`:state.owner?'다른 운영자가 제어 중':'제어권 대기'}</span></div>
        {viewer?<a className="hw-link" href={state.operator_url}>제어 화면 열기 <ArrowUpRight size={16}/></a>:!key?<form onSubmit={authenticate}><input aria-label="운영자 키" type="password" autoComplete="off" placeholder="운영자 키" value={entry} onChange={e=>setEntry(e.target.value)}/><button disabled={!entry||!online}>인증</button></form>:<div className="hw-actions"><button disabled={!online||busy} onClick={()=>command(own?'release':'claim')}>{own?'제어권 반납':'제어권 가져오기'}</button><button className="hw-primary" disabled={!editable||armed||active} onClick={()=>ask('arm',{confirmed:true},'장비 연결 · 출력 권한 켜기','MFC 0/OFF 응답과 CPT 통신을 검사합니다. 현장의 가스·배기·밸브 상태와 수동 정지 수단을 확인하세요. 유량 시작은 다음 단계에서 별도로 실행합니다.')}><Power size={16}/>장비 연결</button><button disabled={!editable||state.phase==='OBSERVING'} onClick={()=>command('disarm')}>출력 권한 끄기</button></div>}
      </section>
      <nav className="hw-tabs"><button className={tab==='control'?'selected':''} onClick={()=>setTab('control')}>01 / 제어 패널</button><button className={tab==='records'?'selected':''} onClick={()=>setTab('records')}>02 / 실행 기록</button><span><Radio size={14}/>MS:P01: · 실제 장비</span></nav>
      {tab==='control'?<>
        <div className="hw-channels">{['1','2'].map(ch=>{const c=state.channels[ch]||{},limit=state.limits[ch],s=settings[ch],mapped=!!c.map_points?.length;return <section className="hw-panel" key={ch}>
          <div className="hw-panel-head"><h2><Gauge size={19}/>PRESSURE / {ch.padStart(2,'0')}</h2><span className="hw-tag">{c.state||'UNAVAILABLE'}</span></div>
          <div className={'hw-display '+(!online?'stale':'')}><div><small>CPT · 실제 압력</small><strong>{fmt(c.pressure)}<em>mbar</em></strong></div><div><small>MFC · 실제 유량</small><strong>{fmt(c.flow_actual,1)}<em>SCCM</em></strong></div></div>
          <div className="hw-readback"><span>요청 {fmt(c.flow_requested,1)}</span><span>ACK {fmt(c.flow_acknowledged,1)}</span><b>{c.stop_confirmed?'0/OFF 확인':'정지 확인 없음'}</b></div>
          <div className="hw-fields"><label>제어 방식<select aria-label={`CH${ch} 제어 방식`} value={s.mode} disabled={!ready} onChange={e=>change(ch,'mode',e.target.value)}><option value="MANUAL">MANUAL · 유량</option><option value="AUTO" disabled={!mapped}>AUTO · 압력{mapped?'':' (보정맵 필요)'}</option></select></label><label>{s.mode==='MANUAL'?'설정 유량 / SCCM':'목표 압력 / mbar'}<input aria-label={`CH${ch} 설정값`} type="number" min="0" max={s.mode==='MANUAL'?limit.flow_max:limit.pressure_trip-.01} step="0.1" disabled={!ready} value={s.mode==='MANUAL'?s.manual:s.target} onChange={e=>change(ch,s.mode==='MANUAL'?'manual':'target',Number(e.target.value))}/></label></div>
          <div className="hw-actions"><button disabled={!ready} onClick={()=>command('apply',{channel:Number(ch),settings:s})}>설정 적용</button><button className="hw-primary" disabled={!ready||!fresh||c.state!=='IDLE'} onClick={()=>ask('start',{channel:Number(ch)},`CH${ch} 유량 출력 시작`,`서버에 적용된 ${c.mode||'MANUAL'} 설정으로 출력을 시작합니다. 현재 적용: ${c.mode==='AUTO'?fmt(c.configured_target)+' mbar':fmt(c.manual,1)+' SCCM'}.`)}>출력 시작</button><button disabled={!editable||!armed} onClick={()=>command('stop_channel',{channel:Number(ch)})}>채널 정지</button></div>
          {c.message&&<p className="hw-channel-message">{c.message}</p>}
          <div className="hw-limits"><span>상한 {limit.flow_max} SCCM / 차단 {limit.pressure_trip} mbar</span><span>{mapped?`보정맵 ${c.map_points.length}점`:'AUTO 보정맵 없음'}</span></div>
          <details><summary>보정 · 오류 복구</summary><p>압력 스캔은 실제 가스를 출력하며 보정맵을 생성합니다.</p><button disabled={!ready||!fresh||c.state!=='IDLE'} onClick={()=>ask('scan',{channel:Number(ch)},`CH${ch} 보정 스캔 시작`,'저장된 스캔 범위에서 유량을 단계적으로 출력하여 압력 보정 데이터를 측정합니다. 현장 조건을 확인하세요.')}>보정 스캔</button> <button disabled={!editable||c.state!=='FAULT'} onClick={()=>command('clear_fault',{channel:Number(ch)})}>오류 해제</button></details>
        </section>})}</div>
        <section className="hw-panel hw-history"><div className="hw-panel-head"><h2>PRESSURE TRACE</h2><span>CH1 + CH2</span></div><Trace history={history}/></section>
        <section className="hw-panel hw-sequence"><div className="hw-panel-head"><h2><Zap size={19}/>DG645 / MANTA × 2</h2><span className="hw-tag">SINGLE TRIGGER</span></div><div className="hw-sequence-body"><div>
          <div className="hw-wiring"><span><b>AB</b>밸브 1</span><span><b>CD</b>밸브 2</span><span><b>EF / GH</b>Manta × 2</span><small>카메라 시작 펄스 20 μs · 5 V</small></div>
          <div className="hw-fields hw-four">{shotNumber('valve_delay_ms','밸브 1 지연 / ms',6,1000)}{shotNumber('valve_width_ms','밸브 1 폭 / ms',.01,100,.01)}{shotNumber('valve2_delay_ms','밸브 2 지연 / ms',6,1000)}{shotNumber('valve2_width_ms','밸브 2 폭 / ms',.01,100,.01)}</div>
          <div className="hw-fields hw-four">{shotNumber('fps','카메라 / FPS',1,50)}{shotNumber('duration_s','촬영 / s',.1,10,.1)}{[0,1].map(i=><label key={i}>CH{i+1} 트리거 허용 압력 / mbar<input type="number" min="0" max={state.limits[String(i+1)].pressure_trip-.01} step=".1" value={shot.targets_mbar[i]} disabled={!ready} onChange={e=>setShot(s=>({...s,targets_mbar:s.targets_mbar.map((v,j)=>i===j?Number(e.target.value):v)}))}/></label>)}</div>
          <p className="hw-hint">트리거 전: CPT 두 채널이 허용 압력 ±{state.trigger_tolerance_mbar} mbar 안에서 {state.trigger_hold_seconds}초 유지되어야 합니다. 압력 보호 차단은 계속 적용됩니다.</p>
        </div><div className="hw-shot"><label>실험 이름<input value={shot.name} maxLength="80" disabled={!ready} onChange={e=>setShot(s=>({...s,name:e.target.value}))}/></label><p><b>{fmt(state.pressure_history_seconds,0)} s</b> / {state.trigger_hold_seconds} s 유효 압력 기록<small>목표 범위 충족 여부는 실행 직전 다시 검사합니다.</small></p><button disabled={!ready||!fresh} onClick={()=>command('configure_dg',{shot})}>DG 설정 · 읽기값 검증</button><button disabled={!ready||!fresh} onClick={()=>ask('trigger',{shot,confirmed:true},'DG 단일 트리거','AB/CD 밸브와 EF/GH 카메라 시작 신호를 한 번 출력합니다. 이번 명령은 영상을 저장하지 않습니다. 끝나면 MFC를 0/OFF로 돌립니다.')}>트리거 1회</button><button className="hw-primary" disabled={!ready||!fresh} onClick={()=>ask('capture',{shot,confirmed:true},'트리거 + 두 카메라 촬영',`${shot.fps} FPS · ${shot.duration_s}초 촬영. 카메라 준비 확인 후 DG를 한 번 실행하고 원본과 CPT 이력을 저장합니다. 종료 또는 오류 시 MFC를 0/OFF로 돌립니다.`)}><Camera size={17}/>트리거 + 촬영</button></div></div></section>
        <EnvironmentPanel environment={state.environment} online={online}/>
      </>:<section className="hw-panel hw-records"><div className="hw-panel-head"><h2>RUN LOG / 저장된 실행</h2></div><p>압력·유량은 제어 세션의 SQLite에, 원본 TIFF와 트리거 결과는 실행별 폴더에 저장됩니다.</p>{viewer?<p>실행 기록은 인증용 HTTPS 화면에서 확인하세요.</p>:records.length?records.map(r=><article key={r.id}><h3>{r.name}<span>{r.status}</span></h3><p>{new Date(r.created*1000).toLocaleString('ko-KR')} · {r.action} · {r.id}</p>{r.error&&<div className="hw-alert">{r.error}</div>}{r.capture_path&&<div className="hw-previews">{['nomarski','mach_zehnder'].map(role=><figure key={role}><img src={`/api/hardware-runs/${r.id}/preview/${role}`} alt={`${role} 마지막 저장 프레임`}/><figcaption>{role} · {r.captured_frames_by_role?.[role]??'—'} frames</figcaption></figure>)}</div>}<details><summary>설정 · 트리거 응답</summary><pre>{JSON.stringify(r,null,2)}</pre></details></article>):<p>아직 실행 기록이 없습니다.</p>}</section>}
      <footer className="hw-footer"><span>출력은 재시작 후 자동 재개되지 않습니다.</span><span>전체 중단은 소프트웨어 요청입니다. 이미 예약된 DG 펄스는 취소되지 않습니다.</span></footer>
    </main>
    {confirm&&<div className="hw-modal-backdrop"><section className="hw-modal" role="dialog" aria-modal="true" aria-labelledby="confirm-title"><p className="hw-eyebrow">REAL HARDWARE</p><h2 id="confirm-title">{confirm.title}</h2><p>{confirm.description}</p><label className="hw-check"><input type="checkbox" checked={checked} onChange={e=>setChecked(e.target.checked)}/>현장 조건과 실행 내용을 확인했습니다.</label><div className="hw-actions"><button autoFocus onClick={()=>setConfirm(null)}>취소</button><button className="hw-primary" disabled={!checked||!editable} onClick={()=>{command(confirm.action,confirm.fields);setConfirm(null)}}>확인 · 실행</button></div></section></div>}
  </div>
}
