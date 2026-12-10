// Synthetic status only: browser tests never need a PC01 capture or connection.
export function monitorFixture() {
  const time=Date.now()/1000;
  const state={simulated:false,read_only:true,hardware_enabled:false,mode:'hardware_monitor',
    time,prefix:'MS:P01:',channels:{},devices:{},disk_free:100e9,environment:{enabled:false}};
  for(const i of [1,2]) {
    state.channels[String(i)]={state:'READ_ONLY',pressure:100*i,pressure_age:.05,flow_actual:0};
    state.devices['mfc'+i]={status:'QUERY_OK',connected:true,serial:'TEST-MFC-'+i,port:'COM'+(i+3),time};
    state.devices['cpt'+i]={status:'RECEIVING',connected:true,serial:'TEST-CPT-'+i,port:'COM'+(i+5),time,sample_count:400,rx_bytes:2400};
    state.devices['DEV_TEST_'+i]={status:'DISCOVERED',connected:true,model:'Manta test fixture',serial:'TEST-CAMERA-'+i,ip:'192.0.2.'+(10+i),time};
  }
  state.devices.dg645={status:'QUERY_OK',connected:true,ip:'192.0.2.20',time,readback:{'*IDN?':'DG645 TEST FIXTURE'}};
  return state;
}
