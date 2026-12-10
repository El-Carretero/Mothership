import React from 'react';
import {Thermometer, Droplets, Radio} from 'lucide-react';
import './environment.css';

const fmt = (value,d=1) => typeof value==='number' && Number.isFinite(value) ? value.toFixed(d) : '—';
const when = stamp => stamp ? new Date(stamp*1000).toLocaleString('ko-KR',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit'}) : '수신 없음';
const statuses={OK:'정상',WARNING:'확인 필요',SOURCE_UNAVAILABLE:'Efento 연결 끊김',COLLECTOR_OFFLINE:'수집기 중단',WAITING:'수신 대기',STORAGE_ERROR:'저장 오류',OFFLINE:'센서 통신 끊김',STALE:'측정 지연',UNVERIFIED:'검증되지 않은 측정',SENSOR_ERROR:'측정 오류'};

export function EnvironmentPanel({environment:env,online}){
  if(!env?.enabled) return null;
  const status=online?env.status:'SOURCE_UNAVAILABLE';
  return <section className="panel environment-panel" aria-labelledby="environment-title">
    <div className="panel-title"><h2 id="environment-title">환경 · Efento Monitor</h2><span className={'badge '+(status==='OK'?'green':'amber')}>{statuses[status]||status}</span></div>
    <div className="environment-summary"><span>v{env.version||'2.2.2'} · 읽기 전용</span><span><Radio size={13}/>{online&&env.collector_alive?'수집 중':'수집 상태 확인 필요'}</span><span>기존 저장 기록 {(env.records??0).toLocaleString()}개</span><span>최근 저장 {when(env.last_commit)}</span></div>
    <div className="environment-grid">{(env.sensors||[]).map(sensor=>{
      const available=online&&env.connected;
      const currentStatus=online?sensor.status:'SOURCE_UNAVAILABLE';
      return <article className="environment-sensor" key={sensor.id} data-testid={'environment-'+sensor.id}>
        <div className="environment-sensor-title"><h3>{sensor.label}</h3><span className={'badge '+(currentStatus==='OK'?'green':'amber')}>{statuses[currentStatus]||currentStatus}</span></div>
        <div className="environment-values"><div><span><Thermometer size={16}/>온도</span><strong data-testid="temperature">{fmt(available&&sensor.temperature_valid?sensor.temperature:null,2)}<small>°C</small></strong></div><div><span><Droplets size={16}/>습도</span><strong data-testid="humidity">{fmt(available&&sensor.humidity_valid?sensor.humidity:null)}<small>% RH</small></strong></div></div>
        <div className="environment-times"><span>최근 측정 {when(sensor.sample_time)}</span><span>측정 경과 {fmt(sensor.sample_age==null?null:sensor.sample_age/60)}분 · 주기 {fmt(sensor.period_s/60,0)}분</span></div>
        <div className="environment-meta"><span>배터리 {sensor.battery_ok===true?'정상':sensor.battery_ok===false?'부족':'미확인'}</span><span>신호 {fmt(sensor.rssi,0)} dBm</span></div>
      </article>;
    })}</div>
    <p className="muted">Efento의 기존 수집·저장을 유지합니다. 측정 시각은 Efento 기록 기준이며, 화면 조회 시각과 다릅니다. 통신 단절·측정 지연·수집 중단 시 유효하지 않은 값은 —로 표시합니다.</p>
  </section>;
}
