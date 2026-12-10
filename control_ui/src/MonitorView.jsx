import React from 'react';
import {Aperture, Activity, Gauge, LockKeyhole, Radio, Settings2} from 'lucide-react';
import {EnvironmentPanel} from './EnvironmentPanel';

const fmt = value => typeof value==='number' && Number.isFinite(value) ? value.toFixed(2) : '—';
const age = value => value ? new Date(value*1000).toLocaleTimeString('ko-KR') : '수신 없음';

export function MonitorView({state,online}) {
  const devices=state.devices||{};
  const dg=devices.dg645||{};
  return <div className="shell"><aside>
    <div className="brand"><Aperture size={30}/><div>MOTHERSHIP<small>EXPERIMENT CONTROL</small></div></div>
    <div className="station"><span className="dot"/>PC01 · DEVICE MONITOR<small>실제 장비 · 상태 조회</small></div>
    <nav><button className="selected"><Activity size={19}/>장비 연결 현황<span className="nav-mark"/></button></nav>
    <div className="aside-bottom"><Radio size={17}/><div>EPICS Channel Access<small>MS:P01: · loopback only</small></div></div>
    <div className="build">Mothership / Read-only monitor 0.2</div>
  </aside><div className="workspace"><header><div className="breadcrumb">제어실 <span>/</span> PC01 장비 현황</div>
    <div className="header-actions"><span className="badge amber">READ ONLY</span><span className={'connection '+(online?'':'offline')}><i/>{online?'IOC 연결됨':'IOC 연결 끊김'}</span></div>
  </header><main><div className="page-title"><div className="eyebrow">MOTHERSHIP / PC01</div><div className="title-row"><div><h1>장비 연결 현황</h1><p>USB 장비, DG645, 두 Manta의 실제 통신 상태를 확인합니다.</p></div><span className="badge"><LockKeyhole size={15}/>읽기 전용</span></div></div>
  {!online&&<div role="alert" className="notice error">IOC 연결이 끊겼습니다. 아래 값은 마지막 수신 기록입니다.</div>}
  <div className="simulation-note"><LockKeyhole size={16}/><span>상태 조회만 활성화 · 유량 설정, 출력, 트리거, 카메라 촬영은 비활성화</span></div>
  <div className="metrics">{['1','2'].flatMap(ch=>[
    <section className="metric" key={'p'+ch}><div>CH{ch} CPT 압력<Gauge size={17}/></div><strong data-testid={'pressure-'+ch}>{fmt(state.channels[ch]?.pressure)}<span>mbar</span></strong><small>{devices['cpt'+ch]?.status} · {fmt(state.channels[ch]?.pressure_age)}초 전{devices['cpt'+ch]?.quality==='legacy_zero_status'?' · 영점 상태 해석':''}</small></section>,
    <section className="metric" key={'f'+ch}><div>CH{ch} MFC 실측 유량<Activity size={17}/></div><strong>{fmt(state.channels[ch]?.flow_actual)}<span>sccm</span></strong><small>{devices['mfc'+ch]?.status} · 출력 상태는 확인하지 않음</small></section>
  ])}</div>
  <EnvironmentPanel environment={state.environment} online={online}/>
  <section className="panel"><div className="panel-title"><h2>USB 장비</h2><span>장치 고유번호로 채널을 식별합니다</span></div><div className="table-wrap"><table><thead><tr><th>장비</th><th>고유번호</th><th>COM 포트</th><th>연결 상태</th><th>최근 측정</th></tr></thead><tbody>{['mfc1','cpt1','mfc2','cpt2'].map(key=>{const d=devices[key]||{};return <tr key={key}><td><strong>{key.toUpperCase()}</strong></td><td className="mono">{d.serial}</td><td>{d.port||'—'}</td><td><span className={'badge '+(d.connected?'green':'amber')}>{d.status}</span><small>{d.error||''}</small></td><td>{age(d.time)}{d.sample_count!==undefined&&<small>{d.sample_count.toLocaleString()} samples</small>}{d.rx_bytes!==undefined&&<small>{d.rx_bytes.toLocaleString()} bytes 수신</small>}</td></tr>})}</tbody></table></div><p className="muted">CPT는 승인된 초기화 후 압력값을 수신합니다. 기존 변환식과 영점 상태 해석을 사용하며, 별도 교정 검증은 하지 않았습니다. 오래되거나 유효하지 않은 측정은 —로 표시합니다. 0 유량만으로 출력 OFF를 판정하지 않습니다.</p></section>
  <div className="recipe-grid"><section className="panel"><div className="panel-title"><h2>DG645</h2><span className={'badge '+(dg.connected?'green':'amber')}>{dg.status}</span></div><dl><dt>장비 식별</dt><dd>{dg.readback?.['*IDN?']||'—'}</dd><dt>주소</dt><dd>{dg.ip||'169.254.162.187'}:5025</dd><dt>최근 응답</dt><dd>{age(dg.time)}</dd></dl><details><summary>현재 설정 조회 결과</summary><pre>{JSON.stringify(dg.readback||{error:dg.error},null,2)}</pre></details><p className="muted">설정 조회만 수행합니다. 트리거와 설정 변경은 전송하지 않습니다.</p></section>
  <section className="panel"><div className="panel-title"><h2>Manta 카메라</h2><Aperture size={20}/></div>{Object.entries(devices).filter(([key])=>key.startsWith('DEV_')).map(([key,d])=><div key={key}><h3>{d.model||'Manta'} <span className={'badge '+(d.connected?'green':'amber')}>{d.status}</span></h3><dl><dt>장비 ID</dt><dd className="mono">{key}</dd><dt>주소</dt><dd>{d.ip||'—'}</dd><dt>시리얼</dt><dd>{d.serial||'—'}</dd><dt>최근 발견</dt><dd>{age(d.time)}</dd></dl></div>)}<p className="muted">GigE 네트워크 검색만 확인했습니다. 촬영·프레임 전송 성능은 시험하지 않았습니다.</p></section></div>
  <section className="panel"><div className="panel-title"><h2>진단</h2><Settings2 size={18}/></div><dl><dt>데이터 경로</dt><dd>실제 장비 → EPICS IOC → Channel Access → 제어 화면</dd><dt>EPICS PV</dt><dd className="mono">MS:P01:SYS:READ_ONLY = 1 / MS:P01:SYS:SIMULATED = 0</dd><dt>저장 여유</dt><dd>{fmt(state.disk_free/1e9)} GB</dd></dl><details><summary>원본 상태 보기</summary><pre>{JSON.stringify(state,null,2)}</pre></details></section>
  <footer><span>PC01 실제 장비 · 읽기 전용 모니터</span><span>{age(state.time)}</span></footer>
  </main></div></div>;
}
